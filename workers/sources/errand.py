"""Worker source `errand`: work one of Alan's errands in its own visible session.

The store is `app/errands.py`; the chat tools that fill it are
`agent_mcp/errands.py`. This source only moves an errand that is due:

* `enqueue_if_due` puts one queue row per due errand (`dedup_key errand:<id>`, so
  a row already live coalesces), and sends the one reminder a `blocked` errand
  gets after `remind_after_seconds`.
* `execute` claims the errand, runs ONE turn through `run_prompt_in_session` in
  the errand's own session — minted on the first run, reused by every later run,
  so the transcript and the TodoWrite list (`session.todos`, re-anchored by the
  chat path) carry over a block, a resume and a timeout — and records the
  verdict: `done`, `blocked` (with the exact ask) or `failed`.

The verdict comes from `RunOptions.final_schema` (`VERDICT_SCHEMA`), with the
`ERRAND:` block parsed by regex as the fallback, like every other worker verdict.
A grant refusal in the run's own session (the denial journal, guard `grant`) that
the model did not turn into a `blocked` is turned into one here, naming the tool
and the grant line scoped to this errand alone (`worker:errand:<id>`).

A run that ends without a verdict because it ran out of iterations or wall clock,
or because the engine never answered, is re-queued to continue in the same
session — at most `max_attempts` runs without new input from Alan, then `failed`.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Optional

from app import errands as store
from workers.queue import QueueItem, WorkQueue
from workers.sources._common import (
    DrainActive, TurnTimeout, new_source_session, run_prompt_in_session,
)

logger = logging.getLogger("lloyd-workers.errand")

NAME = "errand"
# Alan's own work, ahead of the self-modification loop (autocode 40) and of
# low/background autonomy work; behind critical/high scheduled tasks (10/20).
DEFAULT_PRIORITY = 25
# Not KV-gated: this is work a person asked for and is waiting on; the gate is
# for the loop's own long turns, which can wait for the engine to cool.
LONG_LIVED = False

INFRA_DEFER_SECONDS = 900
#: The errand tools are the chat's; an errand's own run may not start or answer errands.
ERRAND_TOOLS = ("errand_start", "errand_list", "errand_status", "errand_resume",
                "errand_cancel")

VERDICT_SCHEMA: dict = {
    "type": "object",
    "title": "errand_verdict",
    "properties": {
        "status": {"type": "string", "enum": list(store.VERDICTS)},
        "summary": {"type": "string", "maxLength": 600,
                    "description": "What was done, or how far the work got."},
        "blocker": {"type": "string", "maxLength": 800,
                    "description": "When blocked: exactly what Alan must do. Otherwise ''."},
        "artifacts": {"type": "array", "items": {"type": "string", "maxLength": 400},
                      "description": "Paths or URLs produced."},
    },
    "required": ["status", "summary", "blocker", "artifacts"],
    "additionalProperties": False,
}

FINAL_SCHEMA_PROMPT = (
    "Restate the ERRAND block above as a single JSON object matching the schema. "
    "Same status, same blocker — this is a transcription, not a re-decision.")

VERDICT_BLOCK = """\
End your final message with this block, exactly:
ERRAND: done | blocked | failed
SUMMARY: one or two sentences — what was done, or how far you got
BLOCKER: exactly what Alan must do (only when blocked; otherwise none)
ARTIFACTS: paths or URLs you produced, separated by ' | ', or none"""

FIRST_PROMPT = """\
You are working errand #{id} for Alan. This session is the errand's own: if you
stop to ask Alan something, his answer arrives here as the next message, and your
todo list will still be here.

Goal: {goal}

What Alan said / links:
{context}

Started from chat session {created_from} (`session_read` it if you need more of what
Alan said there).

How to work:
1. Plan first with TodoWrite: break the goal into concrete steps.
2. Work through them until the goal is done, keeping the todo list current.
3. When a step needs Alan — a sign-in in the browser tab, a decision only he can
   make, a grant (a `Tool call denied` whose reason starts `grant:`), a sudo
   command, a file or password only he has — STOP. Do not retry around it and do
   not reach for another tool to get the same effect. Report `blocked` with the
   precise ask: what he must do, where, and what you will do once he has. For a
   refused tool, name the tool and give the grant line from the refusal; its scope
   is this errand's alone, `{scope}`.
4. Do only what the goal asks: no extra mail, posts, uploads or purchases.

{verdict_block}
"""

RESUME_PROMPT = """\
Alan answered errand #{id}:

{note}

Pick up where you stopped: check your todo list, continue the work, and stop again
the same way if you need him.

{verdict_block}
"""

CONTINUE_PROMPT = """\
Errand #{id}, run {attempt}: the previous run ended before it reported ({why}).
Check your todo list and continue from the first open step.

{verdict_block}
"""

_FIELD_RE = re.compile(r"^\s*(ERRAND|SUMMARY|BLOCKER|ARTIFACTS)\s*:\s*(.*)$", re.I)
_NONE = ("", "none", "n/a", "-", "null")


# ── prompts ──────────────────────────────────────────────────────────────

def build_prompt(errand: dict, note: str = "", why: str = "") -> str:
    """First run, a resume with Alan's note, or a continuation after a cut-off run."""
    eid = errand["id"]
    if not errand.get("briefed"):
        return FIRST_PROMPT.format(
            id=eid, goal=errand.get("goal", ""),
            context=(errand.get("context") or "(nothing beyond the goal)")
                    + (f"\n\nAlan added: {note}" if note else ""),
            created_from=errand.get("created_from") or "(unknown)",
            scope=store.scope_for(eid), verdict_block=VERDICT_BLOCK)
    if note:
        return RESUME_PROMPT.format(id=eid, note=note, verdict_block=VERDICT_BLOCK)
    return CONTINUE_PROMPT.format(id=eid, attempt=errand.get("attempts", "?"),
                                  why=why or "no verdict", verdict_block=VERDICT_BLOCK)


# ── verdicts ─────────────────────────────────────────────────────────────

def _clean(value: Any) -> str:
    text = " ".join(str(value or "").split()).strip().strip("`'\"")
    return "" if text.lower() in _NONE else text


def _shape(status: Any, summary: Any, blocker: Any, artifacts: Any) -> dict:
    st = _clean(status).lower().split()
    st = st[0].strip(".,;") if st else ""
    if isinstance(artifacts, str):
        artifacts = artifacts.split("|")
    arts = [a for a in (_clean(x) for x in (artifacts or [])) if a][:store.ARTIFACTS_MAX]
    return {"status": st if st in store.VERDICTS else None, "summary": _clean(summary),
            "blocker": _clean(blocker), "artifacts": arts}


def parse_block(text: str) -> Optional[dict]:
    """The LAST `ERRAND:` block of the turn's final text, or None."""
    lines = (text or "")[-6000:].splitlines()
    start = None
    for i, line in enumerate(lines):
        if line.strip().upper().startswith("ERRAND:"):
            start = i
    if start is None:
        return None
    fields: dict[str, list[str]] = {}
    current = None
    for line in lines[start:]:
        m = _FIELD_RE.match(line)
        if m:
            current = m.group(1).upper()
            fields[current] = [m.group(2)]
        elif current and line.strip():
            fields[current].append(line)
    get = lambda k: " ".join(fields.get(k, []))  # noqa: E731
    return _shape(get("ERRAND"), get("SUMMARY"), get("BLOCKER"), get("ARTIFACTS"))


def parse_verdict(text: str, structured: Optional[dict] = None) -> Optional[dict]:
    """The finalizer's object when it carries a known status, else the text block."""
    if isinstance(structured, dict):
        shaped = _shape(structured.get("status"), structured.get("summary"),
                        structured.get("blocker"), structured.get("artifacts"))
        if shaped["status"]:
            return {**shaped, "source": "structured"}
    parsed = parse_block(text)
    if parsed and parsed["status"]:
        return {**parsed, "source": "regex"}
    return None


def grant_refusals(session_id: str, since: float) -> list[str]:
    """Tools the grant gate refused in this session since `since`, first-seen order."""
    if not session_id:
        return []
    try:
        from app.harness import denial_journal
        rows = denial_journal.rows(since=since)
    except Exception:  # noqa: BLE001 — a lost journal costs the backstop, never the run
        return []
    tools: list[str] = []
    for r in rows:
        if r.get("session") != session_id:
            continue
        if r.get("guard") == "grant" or str(r.get("reason") or "").startswith("grant:"):
            tool = str(r.get("tool") or "").strip()
            if tool and tool not in tools:
                tools.append(tool)
    return tools


def grant_ask(errand_id: Any, tools: list[str]) -> str:
    """The blocker text for refused tools: what to approve, as one line each."""
    from app.harness.policy import grant_shape
    scope = store.scope_for(errand_id)
    lines = [f"Approve {t!r} for this errand only: "
             + grant_shape(scope=scope, tool=t, tool_input={}) for t in tools]
    return "A tool needs your approval. " + " ".join(lines)


def apply_refusals(verdict: Optional[dict], errand_id: Any, refused: list[str]) -> Optional[dict]:
    """A grant refusal the model did not turn into a precise `blocked` becomes one.

    `done` stands (the work found another permitted way, or did not need it). A
    `blocked` that already names every refused tool stands. Anything else —
    `failed`, no verdict, or a blocker that does not name the tool — is `blocked`
    with the grant line appended."""
    if not refused:
        return verdict
    if verdict and verdict["status"] == "done":
        return verdict
    blocker = (verdict or {}).get("blocker", "")
    missing = [t for t in refused if t not in blocker]
    if verdict and verdict["status"] == "blocked" and not missing:
        return verdict
    ask = grant_ask(errand_id, missing or refused)
    base = dict(verdict or {"summary": "", "artifacts": [], "source": "denial-journal"})
    base["status"] = "blocked"
    base["blocker"] = (blocker + " " + ask).strip() if blocker else ask
    return base


# ── delivery ─────────────────────────────────────────────────────────────

def _short(text: str, n: int = 80) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


async def announce(errand: dict, *, reminder: bool = False) -> None:
    """Tell Alan about a transition. Never raises."""
    from app.delivery import deliver_async
    eid, goal, status = errand["id"], _short(errand.get("goal", "")), errand.get("status")
    how = (f"Answer in chat (\"resume errand {eid}: …\"); the errand's work is in "
           f"session {errand.get('session_id') or '(none yet)'}.")
    if status == "done":
        title, body, urgency = f"Errand done: {goal}", errand.get("result", ""), "normal"
        arts = errand.get("artifacts") or []
        if arts:
            body += "\n" + "\n".join(arts[:5])
    elif status == "blocked":
        title = (f"Still waiting on you — errand #{eid}: {goal}" if reminder
                 else f"Errand #{eid} needs you: {goal}")
        body = f"{errand.get('blocker', '')}\n\n{how}"
        urgency = "normal" if reminder else "high"
    elif status == "failed":
        title, body, urgency = (f"Errand failed: {goal}",
                                f"{errand.get('result', '')}\n\n{how}", "normal")
    else:
        return
    try:
        await deliver_async(title, body, source="errand", urgency=urgency,
                            key=f"errand:{eid}:{status}:{'r' if reminder else errand.get('attempts')}")
    except Exception:  # noqa: BLE001 — a lost delivery is journaled by deliver itself
        logger.exception("errand #%s: delivery failed", eid)


# ── the source contract ──────────────────────────────────────────────────

async def enqueue_if_due(queue: WorkQueue, src_cfg: dict) -> None:
    priority = int(src_cfg.get("priority", DEFAULT_PRIORITY))
    # A `running` errand with no live queue row lost its run to something that
    # never returned to `execute` (a backend restart, the pool's own cancel):
    # continue it in the same session rather than leave it running forever.
    for e in await asyncio.to_thread(store.running):
        live = await asyncio.to_thread(queue.has_live, f"{NAME}:{e['id']}")
        if not live:
            after = await asyncio.to_thread(store.requeue, e["id"],
                                            "the run was interrupted before it reported")
            if after and after["status"] == "failed":
                await announce(after)
    for e in await asyncio.to_thread(store.due):
        new_id = await asyncio.to_thread(
            lambda e=e: queue.enqueue(source=NAME, kind="errand",
                                      payload={"errand_id": e["id"]},
                                      priority=priority, dedup_key=f"{NAME}:{e['id']}"))
        if new_id is not None:
            logger.info("Enqueued errand #%s: %s", e["id"], _short(e.get("goal", ""), 60))
    for e in await asyncio.to_thread(store.stale_blocked):
        await announce(e, reminder=True)


async def execute(item: QueueItem) -> dict[str, Any]:
    from workers.sources import get_sources_config

    src_cfg = get_sources_config().get(NAME, {}) or {}
    errand_id = (item.payload or {}).get("errand_id")
    if errand_id is None:
        return {"status": "failed", "summary": "queue item carries no errand_id"}
    errand = await asyncio.to_thread(store.claim, errand_id)
    if errand is None:
        return {"status": "skipped", "summary": f"errand #{errand_id} is no longer queued"}
    meta: dict[str, Any] = {"errand_id": errand["id"], "attempt": errand["attempts"]}
    note = str(errand.get("pending_note") or "")
    why_prev = next((ev.get("text", "") for ev in reversed(errand.get("events") or [])
                     if ev.get("kind") == "requeued"), "")
    prompt = build_prompt(errand, note=note, why=why_prev)

    session_id = errand.get("session_id") or ""
    if not session_id:
        try:
            session_id = await asyncio.to_thread(
                new_source_session, title=f"Errand #{errand['id']}: {_short(errand['goal'], 60)}",
                source=NAME)
            await asyncio.to_thread(store.set_session, errand["id"], session_id)
        except Exception as exc:  # noqa: BLE001 — retried by the pool; the run is not spent
            await asyncio.to_thread(store.release, errand["id"],
                                    f"could not create its session: {exc}", note=note)
            raise
    meta["session_id"] = session_id

    started = time.time()
    try:
        run = await run_prompt_in_session(
            prompt, title=f"Errand #{errand['id']}", source=NAME,
            max_turns=int(src_cfg.get("max_turns", 200)), priority=1,
            extra_disallowed=list(ERRAND_TOOLS),
            final_schema=VERDICT_SCHEMA, final_schema_prompt=FINAL_SCHEMA_PROMPT,
            session_id=session_id)
    except DrainActive as exc:
        await asyncio.to_thread(store.release, errand["id"], f"landing in progress: {exc}",
                                note=note)
        return {"status": "skipped", "summary": f"errand #{errand['id']}: landing in progress",
                "meta": {**meta, "drain_active": True}}
    except TurnTimeout as exc:
        await asyncio.to_thread(store.mark_briefed, errand["id"])
        e = await asyncio.to_thread(store.requeue, errand["id"], "the run hit its wall clock")
        if e and e["status"] == "failed":
            await announce(e)
        now = e["status"] if e else "cancelled"
        return {"status": "failed" if now == "failed" else "success",
                "summary": f"errand #{errand['id']}: {_short(str(exc), 200)}; now {now}",
                "meta": {**meta, "turn_timeout": True}}

    await asyncio.to_thread(store.mark_briefed, errand["id"])
    text = run.get("text") or ""
    stop_reason = run.get("stop_reason")
    meta.update(stop_reason=stop_reason, num_turns=run.get("num_turns"),
                structured_error=str(run.get("structured_error") or ""))
    verdict = parse_verdict(text, run.get("structured"))
    refused = await asyncio.to_thread(grant_refusals, session_id, started)
    verdict = apply_refusals(verdict, errand["id"], refused)
    meta.update(verdict_source=(verdict or {}).get("source", "none"), grant_refusals=refused)

    if verdict is None:
        # No verdict: the engine never answered, the turn ran out of iterations,
        # or it stopped without the block. Continue in the same session, spaced
        # when it looks like infrastructure, until the attempts cap fails it.
        infra = not text.strip() and stop_reason is None
        why = ("the engine produced nothing" if infra else
               "it ran out of iterations" if stop_reason == "max_turns" else
               f"it stopped ({stop_reason}) without the ERRAND block")
        e = await asyncio.to_thread(store.requeue, errand["id"], why,
                                    delay_s=INFRA_DEFER_SECONDS if infra else 0.0)
        if e is None:
            return {"status": "skipped", "summary": f"errand #{errand['id']} was cancelled mid-run",
                    "meta": meta}
        if e["status"] == "failed":
            await announce(e)
        return {"status": "failed" if e["status"] == "failed" else "success",
                "summary": f"errand #{errand['id']}: {why}; now {e['status']}",
                "response": text, "meta": meta}

    e = await asyncio.to_thread(
        store.finish, errand["id"], verdict["status"], summary=verdict["summary"],
        blocker=verdict["blocker"] or ("(the run reported blocked without saying on what; "
                                       f"read session {session_id})"),
        artifacts=verdict["artifacts"])
    if e is None:
        return {"status": "skipped", "summary": f"errand #{errand['id']} was cancelled mid-run",
                "response": text, "meta": meta}
    await announce(e)
    summary = f"errand #{e['id']} {e['status']}: {_short(e['blocker'] or e['result'], 240)}"
    return {"status": "failed" if e["status"] == "failed" else "success",
            "summary": summary, "response": text, "meta": meta}
