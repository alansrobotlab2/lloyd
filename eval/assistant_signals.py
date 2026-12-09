#!/usr/bin/env python3
"""How well is Lloyd serving Alan? Weekly signals from his own chat sessions.

Offline and read-only: session transcripts under `app.paths.SESSIONS_DIR` and
`usage.db` (through `app.usage_store`'s read-only readers — `eval/` never opens a
store with sqlite3 itself). Only HUMAN chat sessions count: a session is in when
`sessions_io.is_user_session(data)` (the deny-list: never `autonomy`/`worker`) AND
`sessions_io.is_conversation_session(name, data)` (the allow-list: a chat-shaped id
on `mission-control` or the `browser` side panel, which keeps the bench, canary and
e2e sessions out). No platform literal is restated here
(`tests/test_session_platform_checks.py`).

Per ISO week (local time) it reports:

- `sessions`        human chat sessions whose first user turn fell in the week
- `user_turns`      user rows Alan typed or spoke (`source` absent, `user`, `voice`
                    or `steer`); Inner Voice injections and task notifications are
                    user-ROLE rows that he did not write, and are not counted
- `thumbs_up/down`  his ratings of replies (`usage.db` `reply_feedback`, the chat
                    UI's thumbs), by the week the rating was last set
- `cancelled_turns` `usage` rows of those sessions with `stop_reason` `cancelled`
                    or `abort` — a turn he stopped
- `iv_injects`      `inner_voice_observations` rows with action `inject` on those
                    sessions, and `iv_injects_per_user_turn` beside it
- `reopened`        sessions that reopen a task: the title or the first message
                    (URLs removed) shares at least `REOPEN_JACCARD` of its content
                    words with a session started in the previous 3 days, or both
                    name the same URL; two first messages that name DIFFERENT URLs
                    are two tasks however alike the words ("pull the youtube
                    transcript and give me the highlights <url>" is the side panel's
                    every turn). A heuristic: the pairs are listed for a reader.

`reply_approval` is the fitness value: up / rated over the window, `rate` null
(never 0) when nothing was rated — `scripts/automod/fitness.py` records that as
`no-value`.

    python eval/assistant_signals.py [--since YYYY-MM-DD] [--out FILE] [--include-gz]

Writes `--out`, or `$DATA_ROOT/eval/assistant-signals/signals-<date>.json`.
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping

LLOYD_HOME = Path(__file__).resolve().parent.parent
if str(LLOYD_HOME) not in sys.path:
    sys.path.insert(0, str(LLOYD_HOME))

#: `source` values on a user-role row that Alan himself produced.
HUMAN_SOURCES = frozenset({None, "", "user", "voice", "steer"})
CANCELLED_STOPS = frozenset({"cancelled", "abort"})
REOPEN_WINDOW = timedelta(days=3)
REOPEN_JACCARD = 0.5
_URL_RE = re.compile(r"https?://\S+")
_WORD_RE = re.compile(r"[a-z0-9]+")
_STOP = frozenset("""a an and are as at be but by can do for from get give go got have hey
how i if in into is it its just lets let me my of ok okay on or our please so that the
their them this to up us we what whats when where which will with ya you your yes""".split())


# ── pure pieces ──────────────────────────────────────────────────────────────

def week_of(ts: str | None) -> str | None:
    """ISO week `YYYY-Www` of an ISO timestamp, or None when it will not parse."""
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
    return ""


def human_user_rows(messages: Iterable[Mapping[str, Any]]) -> list[dict]:
    return [dict(m) for m in messages or [] if m.get("role") == "user"
            and m.get("source") in HUMAN_SOURCES and _text(m.get("content")).strip()]


def urls(text: str) -> set[str]:
    return {u.rstrip(").,>]") for u in _URL_RE.findall(text or "")}


def words(text: str) -> set[str]:
    out = set()
    for w in _WORD_RE.findall(_URL_RE.sub(" ", (text or "").lower())):
        if w in _STOP or len(w) < 2:
            continue
        out.add(w[:-1] if len(w) > 3 and w.endswith("s") else w)
    return out


def jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def same_task(a: Mapping[str, Any], b: Mapping[str, Any]) -> tuple[bool, str]:
    """Whether two sessions are one task, and why. Pure over `{title, first}`."""
    ua, ub = urls(a.get("first", "")), urls(b.get("first", ""))
    if ua and ub:
        if ua & ub:
            return True, f"same url {sorted(ua & ub)[0]}"
        return False, "different urls"
    title = jaccard(words(a.get("title", "")), words(b.get("title", "")))
    first = jaccard(words(a.get("first", "")), words(b.get("first", "")))
    best = max(title, first)
    return best >= REOPEN_JACCARD, f"title {title:.2f} / first message {first:.2f}"


def reopened(sessions: list[dict]) -> list[dict]:
    """`{session, reopens, why}` for every session that reopens an earlier one
    started within `REOPEN_WINDOW` before it. `sessions` carry `id`, `start`
    (datetime), `title`, `first`."""
    ordered = sorted((s for s in sessions if s.get("start")), key=lambda s: s["start"])
    out = []
    for i, s in enumerate(ordered):
        for prev in reversed(ordered[:i]):
            if s["start"] - prev["start"] > REOPEN_WINDOW:
                break
            hit, why = same_task(s, prev)
            if hit:
                out.append({"session": s["id"], "reopens": prev["id"], "why": why,
                            "week": week_of(s["start"].isoformat())})
                break
    return out


def approval(ratings: Iterable[Mapping[str, Any]]) -> dict:
    rated = [r for r in ratings if r.get("rating") in ("up", "down")]
    up = sum(1 for r in rated if r["rating"] == "up")
    return {"rated": len(rated), "up": up, "down": len(rated) - up,
            "rate": round(up / len(rated), 6) if rated else None}


def build_report(sessions: list[dict], usage_rows: list[dict], iv_rows: list[dict],
                 ratings: list[dict], *, since: str) -> dict:
    """The report from already-read stores. Pure.

    `sessions`: `{id, start, title, first, user_turns: [timestamps]}` for the human
    chat sessions only. The store rows are filtered to those ids here."""
    ids = {s["id"] for s in sessions}
    weeks: dict[str, dict[str, Any]] = {}

    def cell(week: str | None) -> dict | None:
        if not week:
            return None
        return weeks.setdefault(week, {"week": week, "sessions": 0, "user_turns": 0,
                                       "thumbs_up": 0, "thumbs_down": 0,
                                       "cancelled_turns": 0, "iv_injects": 0,
                                       "reopened": 0})
    for s in sessions:
        c = cell(week_of(s["start"].isoformat()) if s.get("start") else None)
        if c:
            c["sessions"] += 1
        for ts in s.get("user_turns") or []:
            c2 = cell(week_of(ts))
            if c2:
                c2["user_turns"] += 1
    for r in usage_rows:
        if r.get("session_id") in ids and r.get("stop_reason") in CANCELLED_STOPS:
            c = cell(week_of(r.get("ts")))
            if c:
                c["cancelled_turns"] += 1
    for r in iv_rows:
        if r.get("session_id") in ids:
            c = cell(week_of(r.get("created_at")))
            if c:
                c["iv_injects"] += 1
    mine = [r for r in ratings if r.get("session_id") in ids]
    for r in mine:
        c = cell(week_of(r.get("updated_at")))
        if c:
            c["thumbs_up" if r.get("rating") == "up" else "thumbs_down"] += 1
    pairs = reopened(sessions)
    for p in pairs:
        c = cell(p["week"])
        if c:
            c["reopened"] += 1
    rows = sorted(weeks.values(), key=lambda w: w["week"])
    for w in rows:
        w["iv_injects_per_user_turn"] = (round(w["iv_injects"] / w["user_turns"], 4)
                                         if w["user_turns"] else None)
    keys = ("sessions", "user_turns", "thumbs_up", "thumbs_down", "cancelled_turns",
            "iv_injects", "reopened")
    totals: dict[str, Any] = {k: sum(w[k] for w in rows) for k in keys}
    totals["iv_injects_per_user_turn"] = (round(totals["iv_injects"] / totals["user_turns"], 4)
                                          if totals["user_turns"] else None)
    return {"since": since, "generated_at": datetime.now().isoformat(timespec="seconds"),
            "weeks": rows, "totals": totals, "reply_approval": approval(mine),
            "reopened_pairs": pairs,
            "rows": [{k: r.get(k) for k in ("session_id", "message_id", "turn_id",
                                            "message_index", "rating", "note", "updated_at")}
                     for r in mine]}


# ── the reads ────────────────────────────────────────────────────────────────

def _load(path: Path) -> dict | None:
    try:
        if path.name.endswith(".gz"):
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                data = json.load(fh)
        else:
            data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, EOFError):
        return None
    return data if isinstance(data, dict) else None


def human_sessions(sessions_dir: Path, since: str, *, include_gz: bool = False) -> list[dict]:
    """The human chat sessions with a user turn at or after `since` (YYYY-MM-DD)."""
    from app.sessions_io import is_conversation_session, is_user_session
    patterns = ["*.json"] + (["*.json.gz"] if include_gz else [])
    cutoff = since
    out = []
    for pattern in patterns:
        for path in sorted(Path(sessions_dir).glob(pattern)):
            name = path.name[:-3] if path.name.endswith(".gz") else path.name
            if name[:8].isdigit() and name[:8] < cutoff.replace("-", "")[:8]:
                # Ids open with their creation date; a session made before the
                # window can still hold a turn inside it only if it ran on, so
                # its mtime decides rather than its name.
                try:
                    if datetime.fromtimestamp(path.stat().st_mtime).date().isoformat() < cutoff:
                        continue
                except OSError:
                    continue
            data = _load(path)
            if data is None:
                continue
            if not (is_user_session(data) and is_conversation_session(name, data)):
                continue
            turns = human_user_rows(data.get("messages") or [])
            stamps = [str(m.get("timestamp") or "") for m in turns]
            stamps = [t for t in stamps if t[:10] >= cutoff]
            if not stamps:
                continue
            try:
                start = datetime.fromisoformat(min(stamps))
            except ValueError:
                start = None
            first = _text(turns[0].get("content")) if turns else ""
            out.append({"id": name[:-5] if name.endswith(".json") else name,
                        "start": start, "title": str(data.get("title") or ""),
                        "first": first[:500], "user_turns": stamps})
    return out


def collect(since: str, *, include_gz: bool = False,
            sessions_dir: Path | None = None, db_path: Path | None = None) -> dict:
    from app import usage_store
    from app.paths import SESSIONS_DIR, USAGE_DB
    db = db_path or USAGE_DB
    sessions = human_sessions(sessions_dir or SESSIONS_DIR, since, include_gz=include_gz)
    try:
        usage_rows = usage_store.read_rows_readonly(db, ["ts", "session_id", "stop_reason"], since)
    except Exception:  # noqa: BLE001 — an unreadable store is reported, not a zero
        usage_rows = []
    iv_rows = usage_store.read_inner_voice_actions_readonly(db, since, "inject")
    ratings = usage_store.read_reply_feedback_readonly(db, since)
    return build_report(sessions, usage_rows, iv_rows, ratings, since=since)


def render(report: Mapping[str, Any]) -> str:
    head = (f"{'week':<9} {'sess':>5} {'turns':>6} {'up':>4} {'down':>5} {'cancel':>7} "
            f"{'iv inj':>7} {'inj/turn':>9} {'reopen':>7}")
    lines = [head, "-" * len(head)]
    for w in list(report["weeks"]) + [{"week": "total", **report["totals"]}]:
        per = w.get("iv_injects_per_user_turn")
        lines.append(f"{w['week']:<9} {w['sessions']:>5} {w['user_turns']:>6} {w['thumbs_up']:>4} "
                     f"{w['thumbs_down']:>5} {w['cancelled_turns']:>7} {w['iv_injects']:>7} "
                     f"{'—' if per is None else f'{per:.3f}':>9} {w['reopened']:>7}")
    ra = report["reply_approval"]
    lines.append(f"reply approval: {ra['up']}/{ra['rated']} rated up"
                 + ("" if ra["rate"] is None else f" ({ra['rate']:.0%})"))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--since", default=(date.today() - timedelta(days=30)).isoformat(),
                    help="first day (YYYY-MM-DD) of the window; default 30 days ago")
    ap.add_argument("--out", help="where to write the JSON report")
    ap.add_argument("--include-gz", action="store_true",
                    help="also read archived `*.json.gz` transcripts")
    args = ap.parse_args(argv)
    report = collect(args.since, include_gz=args.include_gz)
    if args.out:
        out = Path(args.out)
    else:
        from app.paths import ASSISTANT_SIGNALS_DIR
        out = ASSISTANT_SIGNALS_DIR / f"signals-{date.today().isoformat()}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(render(report))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
