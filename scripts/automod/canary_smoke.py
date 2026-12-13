"""Drive one real agent turn through a canary, end to end.

Purpose-built rather than repointing `tests/integration/smoke_observer_e2e.py`:
that script hardcodes the live LLOYD_HOME and backend URL, writes a session
file into the *live* sessions dir, and asserts on Inner Voice observations,
which adds LLM calls and a 30s poll loop the gate does not want. Its
SSE-draining shape is worth copying; its assertions are not.

The sentinel round-trip is the entire point. Asserting merely that "a tool was
called" would pass on a build whose dispatch is broken. Requiring a unique
string to travel user message → harness → MCP dispatch → real `Bash` execution
→ tool result → model → SSE `done` payload exercises the whole chain, over
HTTP, through the router stack, the session queue and the lazily-opened
`MCPPool`.

Runs at vLLM `priority: 1` so a real user's chat preempts the gate.
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

# The one session shape and the one clock, shared with `create_session` (#5162).
# Importable at module scope here, unlike in `review.py`, because this module is
# only ever reached as `scripts.automod.canary_smoke` from `gate.py`, which has
# already imported the app package by the time it gets here.
from app.session_shape import session_record


def _post_stream(url: str, payload: dict, timeout: float):
    """Yield parsed SSE events from POST `url`."""
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        event_type = None
        for raw in resp:
            line = raw.decode("utf-8", "replace").rstrip("\n")
            if line.startswith("event:"):
                event_type = line[6:].strip()
            elif line.startswith("data:"):
                blob = line[5:].strip()
                if not blob:
                    continue
                try:
                    data = json.loads(blob)
                except ValueError:
                    data = {"raw": blob}
                yield (event_type or data.get("type") or "message"), data
            elif not line:
                event_type = None


def mint_canary_session(sessions_dir: Path, *, model: str) -> str:
    """Write the canary's session record and return its id.

    A function of its own for the same reason `scripts/automod/review.py::
    write_session` is one: it lets `tests/test_background_inner_voice.py` run
    the real mint and compare the record it ships against the declared source
    and against `create_session`'s shape, instead of pattern-matching this
    module's text (#5162).

    The record is the shared builder's (`app/session_shape.py`) — the same shape
    `app.sessions_io.create_session` writes, which `create_session` itself does
    not import (see that module's docstring for why) and which
    `tests/test_session_platform_checks.py` compares record-to-record — so this
    shape cannot drift from the real one again, and with it comes the clock.
    `created_at` used to be `time.strftime("%Y-%m-%dT%H:%M:%SZ")`: a naive local
    wall clock wearing a `Z` it did not earn, and a naive stamp in a
    machine-facing payload is read as UTC by whoever parses it — so on a box at
    UTC-8 every canary session was filed eight hours in its own past for the
    retention and age maths that reads the field. #1154 is what made session
    stamps offset-bearing in the first place (`app/sessions_io.py::
    session_now_iso`); this mint had simply never joined it.

    `source` is deliberately not passed, and that is the one key here not
    shared with `create_session`'s callers: `_session_identity` feeds a
    session's `source` to the grant gate, and this probe POSTs with no
    `grant_scope` on purpose, so inventing a producer string there would be a
    policy change to the rung rather than a label on it.
    """
    # The id shape is the census's business as well as the runtime's:
    # `tests/test_session_platform_checks.py` identifies a minter by the id
    # literal written inside it, so splitting this mint out of `run` had to bring
    # the literal with it or the census would report the minter as gone.
    session_id = f"canary_{int(time.time())}_{secrets.token_hex(3)}"
    sessions_dir = Path(sessions_dir)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    (sessions_dir / f"{session_id}.json").write_text(json.dumps(
        session_record(
            session_id=session_id,
            title="automod canary smoke",
            model=model,
            platform="canary",
            # Deliberately unobserved, and NOT a hole in the "rounds run under
            # Inner Voice" rule. This is a gate rung, not an automod job: it drives
            # one synthetic turn to prove a build can dispatch a tool. The observer
            # adds LLM calls and non-determinism to a check whose entire value is
            # that it fails if and only if code under test is broken. Declared as
            # the shipped state in `app/background_sources.py` and compared
            # against this record by `tests/test_background_inner_voice.py`.
        ), indent=2), encoding="utf-8")
    return session_id


def run(*, backend: str, sessions_dir: Path, timeout: float = 150.0,
        model: str = "primary") -> dict:
    sentinel = f"LLOYD_CANARY_{secrets.token_hex(4)}"
    session_id = mint_canary_session(sessions_dir, model=model)

    prompt = (f"Run `echo {sentinel}` via the Bash tool and tell me exactly "
              f"what it printed.")
    report: dict = {
        "ok": False, "sentinel": sentinel, "session_id": session_id,
        "tool_called": False, "tool_result_ok": False, "sentinel_in_response": False,
        "errors": [], "events": [],
    }

    started = time.time()
    try:
        for name, data in _post_stream(
            f"{backend}/api/message/stream",
            {"session_id": session_id, "text": prompt, "model": model, "priority": 1},
            timeout,
        ):
            report["events"].append(name)
            if name == "error":
                report["errors"].append(str(data)[:400])
            elif name == "tool_start" and data.get("name") == "Bash":
                report["tool_called"] = True
            elif name == "tool_complete":
                blob = json.dumps(data)
                if sentinel in blob:
                    report["tool_result_ok"] = True
                    if data.get("is_error"):
                        report["errors"].append("Bash tool_complete reported is_error")
            elif name == "done":
                report["done"] = True
                report["response_chars"] = len(str(data.get("response") or ""))
                report["turns"] = (data.get("stats") or {}).get("num_turns")
                if sentinel in json.dumps(data):
                    report["sentinel_in_response"] = True
                break
            if time.time() - started > timeout:
                report["errors"].append(f"smoke exceeded {timeout}s")
                break
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        report["errors"].append(f"HTTP {e.code}: {body}")
    except Exception as e:
        report["errors"].append(f"{type(e).__name__}: {str(e)[:300]}")

    report["duration_s"] = round(time.time() - started, 1)

    # Deterministic assertions only. Each of these fails if and only if code
    # under test is broken.
    if not report["tool_called"]:
        report["errors"].append("no Bash tool_start event — the model never dispatched a tool")
    if not report["tool_result_ok"]:
        report["errors"].append("sentinel never appeared in a tool result — harness → MCP "
                                "dispatch or execution is broken")
    if not report.get("done"):
        report["errors"].append("turn never produced a `done` event — the loop did not terminate")
    elif not report.get("response_chars"):
        report["errors"].append("`done` carried an empty response")

    # NOT an assertion: whether the model repeats the sentinel back in prose is
    # model behaviour, not code correctness. A build can be perfectly healthy
    # and answer "it printed the string you asked for". Gating on it would make
    # promotions fail at the whim of sampling. Recorded for the round log only.
    report["ok"] = not report["errors"]
    return report


# ── the structural trace (#828) ────────────────────────────────────────────
# The turn above already records every SSE event name, the turn count and the
# response length; until #828 the gate kept none of it, so nothing could say
# whether THIS build's turn looks like the last one's. What follows is data
# only: no function here returns a verdict, and nothing here may fail a rung.
#
# THE RULING, made on #828 (2026-10-04, re-ruled 2026-10-20) and written down
# here by #3055: trace agreement NEVER gates a promotion. The comparison below
# is informational, and permanently so — no per-feature agreement floor is
# armed, here or in `gate.py`, and arming one is a person's decision, not this
# file's. The question is closed; it is recorded rather than left open because
# #828 is `done` and a closed item carries no instruction to the next reader.
#
# The numbers that closed it, and the denominator they are out of. The
# committed artifact eval/canary_trace_samples.json holds ten repeats of the
# canary turn against one canary build (a3a9baf687a0865d6c5e7279010f465a887f0c34,
# measured_at 2026-09-24T20:39:04Z); ten consecutive samples compared pairwise
# are NINE comparisons, and every figure below is out of those nine — #828's
# ruling quotes 0/45, which is the same ten samples over all pairs rather than
# consecutive ones. Re-derive them with `compare_traces` over `samples[i]` vs
# `samples[i-1]`; tests/test_canary_trace_diff.py does exactly that and fails
# if these drift:
#     events_equal=0/9          response_chars_equal=0/9
#     turns_equal=9/9           shape_equal=7/9  (the collapsed event sequence)
# Strict event-sequence agreement on a healthy same build is zero. Token
# streaming puts one `text_delta` per chunk, so the raw list's length follows
# sampling and a floor on it would fail every healthy build; `turns` is the
# only feature that agrees at all, and one integer says nothing about whether
# a tool was dispatched — which the four assertions above already prove.

# The rung-data keys that make up a trace; a reused rung strips them.
TRACE_KEYS = ("events", "event_count", "turns", "response_chars")


def trace_of(report: dict) -> dict:
    """The four structural features of one smoke report."""
    events = [str(e) for e in (report.get("events") or [])]
    return {"events": events, "event_count": len(events),
            "turns": report.get("turns"),
            "response_chars": report.get("response_chars")}


def _collapse(events: list[str]) -> list[str]:
    """Runs of one event name folded to one entry. Token streaming makes the
    raw list's length follow sampling (one `text_delta` per chunk), so the
    collapsed shape is reported beside strict equality."""
    out: list[str] = []
    for e in events:
        if not out or out[-1] != e:
            out.append(e)
    return out


def _num(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _scalar(candidate, baseline) -> dict:
    c, b = _num(candidate), _num(baseline)
    return {"candidate": c, "baseline": b,
            "delta": (c - b) if c is not None and b is not None else None}


def compare_traces(candidate: dict, baseline: dict | None) -> dict:
    """Per-feature agreement between two traces, as data.

    `events`: strict equality of the ordered list, equality of its collapsed
    shape, and the multiset difference both ways (`missing` = in the baseline
    and not the candidate, `extra` = the reverse). `event_count`, `turns`,
    `response_chars`: candidate, baseline, delta. With no baseline every
    comparison is None and `has_baseline` is False.

    POLICY, not a design note (#3055, on #828's ruling): this comparison is
    informational and must never fail a rung. It carries no `ok`, `pass` or
    `verdict` key *because* of that policy, and the key-shape is not the
    guard — a caller deriving `ok: false` from `events["equal"] == False` one
    layer up would satisfy this signature and break the ruling.
    `gate.rung_canary_smoke` is that caller, and the four deterministic
    assertions in `run` stay the only thing that fails the rung however far
    the trace moves."""
    cand = candidate or {}
    ce = [str(e) for e in (cand.get("events") or [])]
    if not (isinstance(baseline, dict) and isinstance(baseline.get("events"), list)):
        return {
            "has_baseline": False,
            "events": {"equal": None, "shape_equal": None, "missing": {}, "extra": {}},
            "event_count": _scalar(len(ce), None),
            "turns": _scalar(cand.get("turns"), None),
            "response_chars": _scalar(cand.get("response_chars"), None),
        }
    be = [str(e) for e in baseline["events"]]
    cc, bc = Counter(ce), Counter(be)
    return {
        "has_baseline": True,
        "events": {"equal": ce == be,
                   "shape_equal": _collapse(ce) == _collapse(be),
                   "missing": dict(sorted((bc - cc).items())),
                   "extra": dict(sorted((cc - bc).items()))},
        "event_count": _scalar(len(ce), len(be)),
        "turns": _scalar(cand.get("turns"), baseline.get("turns")),
        "response_chars": _scalar(cand.get("response_chars"),
                                  baseline.get("response_chars")),
    }


def format_comparison(cmp: dict) -> str:
    """One line naming each feature's number, for the rung's detail."""
    def yn(v):
        return "n/a" if v is None else ("yes" if v else "no")

    def scalar(key):
        f = cmp.get(key) or {}
        d = f.get("delta")
        return f"{key} {f.get('candidate')} ({'no baseline' if d is None else f'delta {d:+d}'})"

    ev = cmp.get("events") or {}
    diff = [f"-{n} {k}" for k, n in (ev.get("missing") or {}).items()]
    diff += [f"+{n} {k}" for k, n in (ev.get("extra") or {}).items()]
    events = f"events equal={yn(ev.get('equal'))} shape_equal={yn(ev.get('shape_equal'))}"
    if diff:
        events += f" [{', '.join(diff[:6])}{', ...' if len(diff) > 6 else ''}]"
    return "; ".join([events, scalar("event_count"), scalar("turns"),
                      scalar("response_chars")])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="One real agent turn against a canary")
    ap.add_argument("--backend", default="http://127.0.0.1:18080")
    ap.add_argument("--sessions-dir", required=True)
    ap.add_argument("--timeout", type=float, default=150.0)
    ap.add_argument("--model", default="primary")
    args = ap.parse_args(argv)

    report = run(backend=args.backend, sessions_dir=Path(args.sessions_dir),
                 timeout=args.timeout, model=args.model)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
