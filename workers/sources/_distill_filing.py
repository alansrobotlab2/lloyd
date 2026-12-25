"""Session-distill findings from Alan's chats → draft backlog items with an objective.

The improvement loop works almost entirely on its own tests and ledgers: triage
classed 387 items between 2026-11-22 and 2026-12-09 and none as `improvement`,
because no bench measured how well Lloyd serves Alan and no item came from his
sessions. `workers/sources/session_distill.py` already reads those sessions and
writes a `## Struggles` / `## Gaps` distillation to a staging note nobody reads
past day three. This module turns ONE finding from a distilled HUMAN chat session
into a draft backlog item that names the bench that would show it fixed:

- `class: improvement`, `metric: errand` — the errand bench
  (`eval/run_errand_bench.py`, fitness bench `errand`); or `metric: reply_approval`
  when Alan rated a reply in that session thumbs-down (`usage.db` `reply_feedback`).
- written through `backlog_write_task`'s own handler (`agent_mcp.backlog._handle_write`,
  in-process, off the event loop): the write-time dedupe folds it into an open item
  that already covers the finding and refuses one a closed item settled, and the
  blocker evidence check and the tags default apply as on every create.
- tagged `spawned-by-distill`: the `spawned-by-` prefix gives it the 30-day spawn
  expiry and the scorecard's self-spawned gauge (`backlog.loop_spawn_tag`). Like
  `spawned-by-fitness` / `-owed` / `-review` it is NOT in `quarantine_tags()`: the
  finding comes from Alan's session, not from the loop reading its own output, and
  single triage is the pass that should decide whether it is worth a round.

Bounds, each a way this could become one more unbounded inflow:

- at most ONE item per distill run (the run is one session; the loop's `SPAWN_CAP` 1);
- at most `file_improvements_per_day` (default 1) items per rolling 24 h, counted
  off this module's own journal;
- none while `file_improvements_max_open` (default 3) items carrying the tag are open;
- only for a human chat session (`sessions_io.is_user_session` AND
  `is_conversation_session` — the distill source's own gate is the deny-list alone),
  and only for a finding that is a substantive bullet, not `none`/`N/A`.

Every decision is one JSONL row in `app.paths.DISTILL_FILINGS_LOG`. The switch is
`workers.sources.session-distill.file_improvements`, default ON as a code default
(no config.yaml line: the file's line numbers are cited). `decide` and `render_item`
are pure; `maybe_file` is the one impure entry, and never raises.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

logger = logging.getLogger("lloyd-workers.distill_filing")

SPAWN_TAG = "spawned-by-distill"
BOARD = "lloyd"
DEFAULT_PER_DAY = 1
DEFAULT_MAX_OPEN = 3
DAY_S = 86400.0
MIN_FINDING_CHARS = 30
FINDING_MAX_CHARS = 400
#: The sections of the distill reply a finding is taken from, in preference order:
#: a struggle is something that went wrong for Alan; a gap is something Lloyd
#: could not answer. Skill candidates and durable facts are not defects.
SECTIONS = ("Struggles", "Gaps")
_NONE = re.compile(r"^\s*(none|n/?a|nothing|no (struggles|gaps)|-)\b[\s.:-]*$", re.IGNORECASE)
_ABSENCE_PREFIX = re.compile(
    r"^\s*(?:\*\*)?(?:none\s+(?:unresolved|from\s+the\s+user|visible)\b|"
    r"no\s+(?:repeated\s+)?(?:user\s+)?(?:struggles?|gaps?)\b)",
    re.IGNORECASE,
)
_CONTRAST = re.compile(r"\b(?:but|however|yet|although|though)\b", re.IGNORECASE)
_DEFECT = re.compile(
    r"\b(?:failed|failure|error|spill|spilled|exposed|blocked|could not|couldn't|"
    r"unanswered|missing|corrupt|crash)\b",
    re.IGNORECASE,
)
_NEGATED_DEFECT = re.compile(
    r"\b(?:no|not|never|without)\s+(?:\w+\s+){0,3}?"
    r"(?:failed|failure|error|spill|exposed|blocked|missing|corrupt|crash)\b",
    re.IGNORECASE,
)


# ── pure ─────────────────────────────────────────────────────────────────────

def settings(cfg: Mapping[str, Any] | None) -> dict:
    cfg = cfg or {}
    return {"enabled": bool(cfg.get("file_improvements", True)),
            "per_day": int(cfg.get("file_improvements_per_day", DEFAULT_PER_DAY)),
            "max_open": int(cfg.get("file_improvements_max_open", DEFAULT_MAX_OPEN))}


def _parse_candidates(text: str) -> tuple[list[tuple[str, str]], bool]:
    """Return substantive findings and whether only absence claims were screened."""
    out: list[tuple[str, str]] = []
    screened_absence = False
    current = None
    for line in (text or "").splitlines():
        head = re.match(r"^\s*#{1,6}\s*(.+?)\s*$", line)
        if head:
            name = head.group(1).strip().rstrip(":")
            current = next((s for s in SECTIONS if name.lower().startswith(s.lower())), None)
            continue
        if current is None:
            continue
        bullet = re.match(r"^\s*(?:[-*•]|\d+[.)])\s+(.*\S)\s*$", line)
        if not bullet:
            continue
        body = bullet.group(1).strip()
        if _NONE.match(body) or len(body) < MIN_FINDING_CHARS:
            continue
        absence = (_ABSENCE_PREFIX.match(body) is not None
                   and _CONTRAST.search(body) is None
                   and (_DEFECT.search(body) is None
                        or _NEGATED_DEFECT.search(body) is not None))
        if absence:
            screened_absence = True
            continue
        out.append((current, body))
    ordered = sorted(out, key=lambda f: SECTIONS.index(f[0]))
    return ordered, screened_absence and not ordered


def findings(text: str) -> list[tuple[str, str]]:
    """Substantive bullets, excluding prose that asserts absence of the defect."""
    return _parse_candidates(text)[0]


def decide(*, enabled: bool, human: bool, found: list[tuple[str, str]],
           filed_last_day: int, per_day: int, open_count: int, max_open: int,
           absence_only: bool = False) -> dict:
    """File or hold, and why. Pure."""
    if not enabled:
        return {"decision": "held", "why": "file_improvements is off"}
    if not human:
        return {"decision": "held", "why": "not a human chat session"}
    if absence_only:
        return {"decision": "held",
                "why": "absence-of-defect: candidates assert no struggle or gap"}
    if not found:
        return {"decision": "held", "why": "no substantive struggle or gap"}
    if filed_last_day >= per_day:
        return {"decision": "held",
                "why": f"{filed_last_day} filed in the last 24 h (cap {per_day})"}
    if open_count >= max_open:
        return {"decision": "held",
                "why": f"{open_count} open `{SPAWN_TAG}` items (cap {max_open})"}
    section, bullet = found[0]
    return {"decision": "file", "section": section, "finding": bullet[:FINDING_MAX_CHARS]}


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def render_item(*, session_id: str, title: str, section: str, finding: str,
                metric: str) -> tuple[str, str]:
    """`(name, description)` for the draft. Pure."""
    short = _clean(re.sub(r"[*`_]", "", finding))
    name = f"Alan's errand: {short[:90].rstrip(' ,.;:')}"
    bench = ("the errand bench (`python eval/run_errand_bench.py run`, fitness bench `errand`)"
             if metric == "errand" else
             "reply approval (`eval/assistant_signals.py`, fitness bench `reply_approval`: "
             "the share of replies Alan rates up)")
    why = ("Alan rated a reply in this session thumbs-down, so the measure is " + bench
           if metric == "reply_approval" else "The measure is " + bench)
    lines = [
        f"From session-distill of Alan's chat session `{session_id}`"
        + (f" (\"{_clean(title)[:80]}\")" if title else "") + f", under `## {section}`:",
        "", f"> {_clean(finding)}", "",
        f"{why}. If no errand in `eval/errand_bench/tasks.yaml` reproduces this shape, "
        "adding one (fixture + checks, `run_errand_bench.py dry` green) is the first step, "
        "so the change can be shown to move the number rather than asserted.",
        "", "## Acceptance clauses", "",
        "1. An errand task reproducing this finding is in `eval/errand_bench/tasks.yaml` "
        "and `python eval/run_errand_bench.py dry` passes.",
        f"2. `{metric}` on a `fitness run` after landing is not below its value before.",
        "", f"Filed by `workers/sources/_distill_filing.py` (`{SPAWN_TAG}`).",
    ]
    return name, "\n".join(lines)


def filed_since(rows: Iterable[Mapping[str, Any]], since: float) -> int:
    return sum(1 for r in rows if r.get("decision") == "filed"
               and isinstance(r.get("ts"), (int, float)) and r["ts"] >= since)


# ── impure, each step injectable ─────────────────────────────────────────────

def journal_path() -> Path:
    from app.paths import DISTILL_FILINGS_LOG
    return DISTILL_FILINGS_LOG


def read_journal(path: Path | None = None) -> list[dict]:
    p = path or journal_path()
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for ln in lines[-2000:]:
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return out


def append_journal(row: Mapping[str, Any], path: Path | None = None) -> None:
    p = path or journal_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(dict(row), ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("distill filing: could not journal a decision: %s", exc)


def read_session(session_path: str) -> tuple[bool, str, str]:
    """(is a human chat session, session id, title)."""
    from app.sessions_io import is_conversation_session, is_user_session
    p = Path(session_path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, p.stem, ""
    if not isinstance(data, dict):
        return False, p.stem, ""
    human = is_user_session(data) and is_conversation_session(p.name, data)
    return human, p.stem, str(data.get("title") or "")


def metric_for(session_id: str) -> str:
    """`reply_approval` when Alan rated a reply in this session down, else `errand`."""
    try:
        from app import usage_store
        rows = usage_store.reply_feedback_for_session(session_id)
    except Exception:  # noqa: BLE001 — no ratings readable is no thumbs-down seen
        return "errand"
    return "reply_approval" if any(r.get("rating") == "down" for r in rows.values()) else "errand"


def open_tagged() -> int:
    from scripts.automod import backlog as B
    n = 0
    for item in B.open_items(None):
        tags = (B.front_matter_of(item.path) or {}).get("tags") or []
        if SPAWN_TAG in (tags if isinstance(tags, list) else [tags]):
            n += 1
    return n


def write_item(name: str, description: str, *, metric: str, session_id: str) -> dict:
    """Create the draft through `backlog_write_task`'s handler, then stamp the class
    keys on a created item (a merge keeps the target's own class)."""
    from agent_mcp import backlog as BL
    out = json.loads(BL._handle_write({
        "name": name, "description": description, "board": BOARD, "status": "draft",
        "priority": "low", "tags": [SPAWN_TAG],
        "activity": f"filed from session-distill of {session_id}"}))
    if out.get("success") and out.get("created") and out.get("task_id"):
        from app import backlog_write as BW
        from scripts.automod import backlog as B
        path = BW.resolve_backlog_id_file(BL.BACKLOG_DIR, int(out["task_id"]))
        if path is not None:
            B.update_frontmatter(path, {"class": "improvement", "metric": metric,
                                        "distill_session": session_id})
    return out


def file_sync(session_path: str, distill_text: str, cfg: Mapping[str, Any] | None, *,
              now: float | None = None,
              session_reader: Callable[[str], tuple[bool, str, str]] = read_session,
              journal: Callable[[], list[dict]] = read_journal,
              append: Callable[[Mapping[str, Any]], None] = append_journal,
              open_count: Callable[[], int] = open_tagged,
              metric: Callable[[str], str] = metric_for,
              writer: Callable[..., dict] = write_item) -> dict:
    """Decide, write at most one item, journal the decision. Returns the journal row.
    Blocking (file reads, the board, the qmd dedupe): call through `maybe_file`."""
    now = time.time() if now is None else float(now)
    opts = settings(cfg)
    row: dict[str, Any] = {"ts": now, "session_path": session_path}
    try:
        human, session_id, title = session_reader(session_path)
        row["session_id"] = session_id
        found, absence_only = (_parse_candidates(distill_text)
                               if opts["enabled"] and human else ([], False))
        choice = decide(enabled=opts["enabled"], human=human, found=found,
                        filed_last_day=filed_since(journal(), now - DAY_S) if found else 0,
                        per_day=opts["per_day"],
                        open_count=open_count() if found else 0, max_open=opts["max_open"],
                        absence_only=absence_only)
        row["decision"] = choice["decision"]
        if choice["decision"] != "file":
            row["why"] = choice["why"]
        else:
            m = metric(session_id)
            name, body = render_item(session_id=session_id, title=title,
                                     section=choice["section"], finding=choice["finding"],
                                     metric=m)
            out = writer(name, body, metric=m, session_id=session_id)
            row.update(metric=m, name=name)
            if out.get("merged_into"):
                row.update(decision="merged", item_id=out["merged_into"])
            elif out.get("success") and out.get("created"):
                row.update(decision="filed", item_id=out.get("task_id"))
            else:
                row.update(decision="refused",
                           why=str(out.get("error") or out.get("message") or "write refused")[:300])
    except Exception as exc:  # noqa: BLE001 — a filing never costs the distill
        row.update(decision="error", why=f"{type(exc).__name__}: {exc}"[:300])
        logger.warning("distill filing for %s failed: %s", session_path, exc)
    if opts["enabled"] or row.get("decision") == "error":
        append(row)
    return row


async def maybe_file(session_path: str, distill_text: str) -> dict:
    """The distill source's hook: read the switch, run `file_sync` off the event loop."""
    try:
        from app.config import CONFIG
        cfg = (((CONFIG or {}).get("workers") or {}).get("sources") or {}).get("session-distill") or {}
    except Exception:  # noqa: BLE001
        cfg = {}
    try:
        return await asyncio.to_thread(file_sync, session_path, distill_text, cfg)
    except Exception as exc:  # noqa: BLE001
        return {"decision": "error", "why": f"{type(exc).__name__}: {exc}"[:300]}
