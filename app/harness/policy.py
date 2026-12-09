"""Scope-bound expiring authority grants (#534).

A third state between allow and deny that the harness did not have: a
pre-authorized, expiring, quota-bound **grant**, minted by a human before
the action is known, checked mechanically at dispatch.

Why this exists. `app/harness/safety.py` gates catastrophic Bash and returns
`{}` for every other tool, and the non-interactive turn paths — worker
sources via `_worker_run_options`, and `autonomy.run_task` — ran with
`hooks=None` entirely. So `email_send`, `calendar_delete_event`,
`contacts_delete`, `email_empty_trash` and the rest of the durable-external
surface were ungated on exactly the turns where no human is watching. A
static policy has only two exits there: keep the denylist so narrow it never
bites, or deny and burn the run. A grant is the exit that lets the gate be
tight AND still unblock real work — authority issued ahead of time, by the
human, in reviewable batches, with a death date.

What a grant is: `{scope, tool_pattern, arg_predicate, quota, issued_by,
issued_at, expires_at, consumed, revoked_at}`. A worker that wants to mail
three named addresses this week runs against a row saying exactly that, and
the row dies on its date.

Deliberate limits, each of which is a decision rather than an omission:

* **No cryptographic layer.** No SD-JWT, no VC, no signing. There is no
  untrusted counterparty in a single-owner local system; a row plus a
  stdlib expiry check is the whole portable part of the source design.
* **No evidence layer.** That is #525/#527. This module records `grant_id`
  on a dispatch ledger row so the join exists and nothing more.
* **No renewal path.** Renewing means the human minting a new row (or
  editing the date in the task file). A `renew()` here would be a self-mint
  with better letterhead.
* **Expiry is evaluated at every dispatch, including mid-run.** A grant that
  dies while its task is running denies the next call. That is the honest
  reading of "a human authorized this until Thursday": Thursday ended. It
  also means a long-running task must be issued a grant that outlives it,
  which is visible at issuance time rather than discovered at 03:00.
* **Nothing here bounds judgment**, only scope. It proves a human said so in
  advance for a bounded thing; it cannot prove the thing was sensible.

Enforcement is not prompt-dependent, and that is testable rather than a
claim: this module imports no prompt builder, no session state, no inner
voice and no model client. `check_grants` is a pure function of (store,
scope, tool, args, now). `tests/unit/test_grant_policy.py` pins it.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from app.harness.hooks import HookRegistry

logger = logging.getLogger("lloyd-harness-policy")

# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------

GRANT_TABLE = "authority_grants"
DISPATCH_TABLE = "grant_dispatch"


def _apply_grant_ddl(conn: sqlite3.Connection) -> None:
    """Create-or-migrate the grant tables, through `workers/queue.py` — the
    module that owns the DB — rather than a copy of its DDL kept here. Two
    definitions of a table whose NOT-NULL `expires_at` is the whole safety
    property is how one of them stops being true.

    The queue's migrator and not the DDL text: `CREATE TABLE IF NOT EXISTS` is
    not a migration, and every live database has held `authority_grants` since
    #534, so a store that ran the DDL text alone would keep the pre-#628 shape
    forever while every freshly-created database had the new one.

    Function-local import on purpose: `workers/__init__` pulls in the pool, so
    a module-level import would tie `app.harness` to the worker package at
    import time and open a cycle whichever side loads first.
    """
    from workers.queue import apply_grant_ddl
    apply_grant_ddl(conn)


# Default lifetime a deny suggests when it renders the grant shape, so the
# human's answer to a denial is a one-line edit rather than a decision.
SUGGESTED_TTL_DAYS = 7


class GrantError(ValueError):
    """A grant that cannot be understood is never written."""


def _utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def _iso(value: dt.datetime) -> str:
    return _utc(value).isoformat()


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _parse_expiry(value: Any) -> dt.datetime:
    """Parse a grant's expiry. No default: a grant with no expiry is the
    defect this whole design exists to prevent, so absence is an error and
    never `datetime.max`."""
    if value is None or (isinstance(value, str) and not value.strip()):
        raise GrantError("expires_at is required — a grant with no expiry is not a grant")
    if isinstance(value, dt.datetime):
        return _utc(value)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            parsed = dt.datetime.fromisoformat(text + "T23:59:59+00:00")
        else:
            raise GrantError(f"expires_at {value!r} is not an ISO date or datetime")
    return _utc(parsed)


# ---------------------------------------------------------------------------
# Argument predicates — a two-form mini-language, never `eval`
#
#   len(field)<=N     length of the named argument
#   field<=N          numeric argument (falls back to length when non-numeric)
#
# with the operator in <= < >= > == . Parsed by regex, evaluated by a fixed
# interpreter. Anything else is rejected at mint, so a grant can never carry
# an executable expression.
# ---------------------------------------------------------------------------

_PREDICATE_RE = re.compile(
    r"^(?:(?P<fn>len)\(\s*)?(?P<field>[A-Za-z_][A-Za-z0-9_]*)(?P<closer>\s*\))?"
    r"\s*(?P<op><=|>=|==|<|>)\s*(?P<num>\d{1,9})$"
)


def validate_predicate(text: Any) -> str:
    """Return the normalized predicate, or raise. Empty string = any args."""
    if text is None:
        return ""
    if not isinstance(text, str):
        raise GrantError(f"arg_predicate must be a string, got {type(text).__name__}")
    text = text.strip()
    if not text:
        return ""
    m = _PREDICATE_RE.match(text)
    if not m:
        raise GrantError(
            f"unparsable predicate {text!r}; accepted forms are "
            "'len(field)<=N' and 'field<=N' with N an integer"
        )
    if (m.group("fn") == "len") != bool(m.group("closer")):
        raise GrantError(f"unbalanced predicate {text!r}")
    return f"{m.group('fn') or ''}({m.group('field')}){m.group('op')}{m.group('num')}" \
        if m.group("fn") else f"{m.group('field')}{m.group('op')}{m.group('num')}"


def _arg_value(tool_input: dict, field: str) -> Any:
    if not isinstance(tool_input, dict):
        return None
    if field in tool_input:
        return tool_input[field]
    # MCP wrappers nest the real arguments under one key (`{"args": {...}}`);
    # a predicate naming a business field means that field wherever it sits.
    for v in tool_input.values():
        if isinstance(v, dict) and field in v:
            return v[field]
    return None


def predicate_matches(predicate: str, tool_input: dict) -> bool:
    if not predicate:
        return True
    m = _PREDICATE_RE.match(predicate)
    if not m:  # unreachable: mint validates, and rows only arrive from mint
        return False
    field, op, num = m.group("field"), m.group("op"), int(m.group("num"))
    value = _arg_value(tool_input or {}, field)
    if m.group("fn") == "len":
        try:
            left = len(value) if value is not None else 0
        except TypeError:
            return False
    else:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            try:
                left = len(value)
            except (TypeError, AttributeError):
                return False
        else:
            left = value
    return {
        "<=": left <= num, "<": left < num,
        ">=": left >= num, ">": left > num,
        "==": left == num,
    }[op]


# ---------------------------------------------------------------------------
# Reversibility tiers
# ---------------------------------------------------------------------------
#
# Tiering is by how hard the action is to undo, not by category. Tier 1 is
# the default and is deliberately the empty case: an unclassified tool is
# not gated, because a gate that guesses wrong denies real work and a worker
# that cannot write its output burns a run.
#
# Bash is in neither list and stays out of both: it is durable-external and
# hard-to-reverse in the same breath depending on the string, so gating the
# NAME would deny every worker for running `ls`. What it does instead, from
# #740, is resolve per command STRING — `tool_tier` asks
# `app.harness.safety.bash_command_tier`, whose durable-external table beside
# `_HARD_DENY_PATTERNS` is the one place that reasoning lives, because a shape
# is a `safety.py` question and a tier number is a ladder question. Omit the
# command and Bash answers tier 1, which is the same honest empty default the
# rest of this section uses, and what the name-level side-effect census
# reports for it.

TIER2_TOOLS = frozenset({
    # Durable-external: the counterparty is outside this machine, or the
    # effect is visible to someone else, but the record still exists.
    "email_send", "email_reply", "email_forward",
    "email_update", "email_move_folder",
    "email_create_folder", "email_rename_folder",
    "email_create_filter", "email_update_filter", "email_reorder_filters",
    "email_apply_filters",
    "calendar_create", "calendar_update_event",
    "contacts_create", "contacts_update",
    "tasks_create", "tasks_update",
    # Scheduler state (#724). Tiered by NAME, gated per call — see
    # `effective_tier`. The sibling that deletes a task is tier 3 above; this one
    # rewrites whether and when every task in the fleet runs, and was tier 1.
    "autonomy_write_task",
})

TIER3_TOOLS = frozenset({
    # Hard-to-reverse: after the call the thing is gone, or the bulk of it is.
    "email_delete", "email_empty_trash", "email_empty_junk",
    "email_delete_folder",
    "calendar_delete_event",
    "contacts_delete",
    "email_delete_filter",
    "autonomy_delete_task",
})


def normalize_tool_name(name: Any) -> str:
    """Strip the legacy `mcp__<server>__` prefix; the advertised form is bare
    but old config and old transcripts carry the qualified one."""
    text = str(name or "")
    if text.startswith("mcp__"):
        rest = text[len("mcp__"):]
        if "__" in rest:
            return rest.split("__", 1)[1]
    return text


# ---------------------------------------------------------------------------
# Scheduler-state writes (#724)
# ---------------------------------------------------------------------------
#
# `autonomy_write_task` is in TIER2_TOOLS above, but a NAME cannot express what
# needs gating here, and the difference is the whole design.
#
# The tool rewrites the fields the scheduler reads to decide WHETHER and WHEN a
# task runs. Before this change it was tier 1, so every unattended turn could
# arm, park or re-point any task in the fleet. #724 counted 17 dispatches from
# unattended sessions in the retained event window; this round re-ran that count
# and got 17 again, 7 of them moving a dispatch-affecting field, none from a
# turn whose contract authorised a scheduler change: a backlog-triage turn armed
# task #84, automod implement rounds parked and re-armed #85, and nightly task
# #40 armed #68 and #85. That is #534's forbidden state arriving by a different
# door — an unattended scope issuing itself authority, over the schedule instead
# of over a grant.
#
# But ten of those seventeen carried only `activity_note`/`activity`, the
# run-record habit every skill prescribes, mostly against the writer's OWN task.
# Gating the name outright would deny the fleet's ordinary bookkeeping on the
# first nightly while still naming the wrong predicate — the writes that moved
# dispatch were the cross-task ones. So `effective_tier` demotes a call that
# moves no dispatch-affecting field back to 1, and the gate asks one question of
# the calls that do: may this turn change what runs?
#
# Which fields answer it is exactly the set below, and the two lines marked
# `IN the set:` and `NOT in the set:` above it enumerate its membership in both
# directions. `tests/test_vault_write_schedule_guard.py` parses those two lines
# against `SCHEDULE_STATE_FIELDS` and fails on a disagreement either way, so
# this prose can no longer drift from the set it introduces. It is worth a
# machine: the sentence here is the one every future turn reads and trusts
# about which writes are refused, and until #3578 it contradicted the set
# twelve lines below it.
SCHEDULE_STATE_TOOL = "autonomy_write_task"

# The six fields the acceptance names, plus `preferred_hours`: the nightly
# chain's ORDER lives nowhere but in each task's own `preferred_hours` (the
# `pipeline:` key is read by display code and by no gate), so editing one
# window silently re-sequences #38 -> #42 -> #39 -> #40. Leaving it out would
# keep the hazard this item was filed about standing.
#
# IN the set: `status`, `scheduled_at`, `depends_on`, `auto_advance`,
# `frequency`, `skill_name`, `preferred_hours`.
#
# NOT in the set: `model` changes how a run behaves once dispatched, not
# whether it dispatches — a parked task stays parked with a new model.
# `next_run`/`last_run`, `max_retries`, `failure_count` and `runs_per_day` are
# scheduler OUTPUT; the scheduler writes them itself, and gating them would
# deny every completion stamp. There is no interactive fallback on the worker
# path, so an over-broad predicate here ends every nightly parked behind a
# human.
SCHEDULE_STATE_FIELDS = frozenset({
    "status", "scheduled_at", "depends_on", "auto_advance", "frequency",
    "skill_name", "preferred_hours",
})

#: The one status the queue will actually dispatch (`DISPATCHING_STATUS` mirrors
#: the comment "Only up_next dispatches" in `autonomy._is_task_due`).
#: `in_progress` and `failed` are in `RUNNABLE_STATUSES` for dependency lookups,
#: not because either can start a run.
DISPATCHING_STATUS = "up_next"


def schedule_fields_changed(tool_input: Any) -> list[str]:
    """Dispatch-affecting fields this call proposes to move, sorted.

    Two shapes, because a create and an update do not carry the same risk:

    * **Update** (`id` present): every non-empty dispatch-affecting field counts.
      A key alone is not enough — the measured benign case is an update that
      passes a *falsy* value for a field it does not mean to change
      (`status: ""`), and `_handle_write` (`agent_mcp/autonomy.py`) drops
      empty/None updates, so such a call changes nothing. What it cannot see is
      whether the value differs from the field's current value: a write that
      resends `up_next` to an already-armed task is denied. That is deliberate —
      the gate reads the call, not the disk, so a decision never depends on the
      vault being readable, and no measured unattended write does that
      (of 17, the 6 self-targeted ones carried only `activity_note`).
    * **Create** (`id` absent or 0): only `status: up_next` dispatches anything.
      A new task with `skill_name`/`frequency` and the default `draft` is inert
      until something arms it, so gating creates on those fields would deny the
      documented dispatch route (`skills/pipeline-dispatch`) to buy no safety.
    """
    if not isinstance(tool_input, dict):
        return []
    new_task = tool_input.get("id") in (None, "", 0)
    if new_task:
        if str(tool_input.get("status") or "").strip() == DISPATCHING_STATUS:
            return ["status"]
        return []
    return sorted(
        field for field in SCHEDULE_STATE_FIELDS
        if tool_input.get(field) not in (None, "", [])
    )


def changes_schedule_state(name: Any, tool_input: Any) -> bool:
    """True when this call would move a field the scheduler reads to dispatch."""
    if normalize_tool_name(name) != SCHEDULE_STATE_TOOL:
        return False
    return bool(schedule_fields_changed(tool_input))


# ── the same rule over a TASK FILE's front matter (#2190, #2362) ────────────
# `changes_schedule_state` above answers a TOOL CALL: it reads the arguments and
# never the disk, so it must deny even a resend of an armed task's own `up_next`.
# The lanes that hold the FILE — the vault-round landing route (#2190) and
# `vault_write` (#2362) — can read what is already on disk, so they ask a
# different question: does the value MOVE? These four helpers are the one answer
# to that question, imported by both lanes and copied by neither; a field added
# to `SCHEDULE_STATE_FIELDS` above is refused by every lane with no edit to the
# lane's own module, which is what tests/test_vault_write_schedule_guard.py
# parametrises over the frozenset itself to pin.

#: The frozenset lives in this module; every consumer imports it, none restates it.
#: (This block sits below the frozenset's own definition and below
#: `changes_schedule_state` on purpose: `architecture/autonomy.md` cites
#: `app/harness/policy.py:313` for the set, and
#: tests/test_prompt_surface_budget.py fails a diff that moves a cited line.)


def front_matter_map(text: str) -> dict | None:
    """The front matter of `text` as a mapping, or None (never raises).

    #2190: the dispatch-field check needs the parsed VALUES, where a
    "does this parse" answer is not enough. Recovery is the scheduler's own
    (`parse_frontmatter_text`, which is what `app.autonomy._parse_task_file`
    calls), so a file whose YAML is corrupt but field-recoverable is judged on
    the fields the scheduler would actually read instead of being waved through
    as "unparseable, not my business". None means this reader could not get a
    mapping at all — which a caller must treat as a refusal, not a pass.
    """
    if not text.startswith("---"):
        return None
    lines = text.splitlines()
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return None
    try:
        from agent_mcp._shared import AUTONOMY_TASK_FIELDS, parse_frontmatter_text
        fm = parse_frontmatter_text("\n".join(lines[1:end]),
                                    fallback_fields=AUTONOMY_TASK_FIELDS,
                                    log_label="schedule_rail:#2190")
    except Exception:  # noqa: BLE001 - a reader that cannot read is not a pass
        return None
    return fm if isinstance(fm, dict) else None


def same_schedule_value(old, new) -> bool:
    """Whether two front-matter values are the same value, YAML spellings aside.

    PyYAML resolves an unquoted ISO timestamp to `datetime`, so quoting a
    `scheduled_at` that HEAD holds unquoted is a reformat, not a schedule change.
    Comparing serialized YAML instead of values is exactly what the owed-after-
    landing measurement on #2190 watches for: it would refuse the nightly writer's
    own rewrites.
    """
    import datetime  # local: a top-of-file import would shift a cited line

    if old == new:
        return True
    # `datetime.date` on purpose: `datetime.datetime` is its subclass, and a
    # `scheduled_at` of `2026-10-06` resolves to the date, not the datetime.
    for a, b in ((old, new), (new, old)):
        if isinstance(a, (datetime.date, datetime.time)) and isinstance(b, str):
            if a.isoformat() == b.strip():
                return True
    return False


def shown_schedule_value(value) -> str:
    """A value as it appears in a refusal. Total: a `datetime` front matter value
    (`scheduled_at` unquoted) must not raise on the way to being refused."""
    import json

    return "absent" if value is None else (
        value if isinstance(value, str)
        else json.dumps(value, sort_keys=True, default=str))


def schedule_value_moves(old_map: dict | None,
                         new_map: dict | None) -> list[tuple[str, object, object]]:
    """Every dispatch field whose VALUE differs, as `(field, old, new)`, sorted.

    Empty means nothing this rule cares about moved: a body rewrite, a new
    Activity Log line, a re-quoted timestamp and a reordered front matter all
    return nothing here. Absent on one side is a move (`status` added to a file
    that never had one can arm a task), which is why this does not skip `None`.
    """
    old_map = old_map or {}
    new_map = new_map or {}
    return [(field, old_map.get(field), new_map.get(field))
            for field in sorted(SCHEDULE_STATE_FIELDS)
            if not same_schedule_value(old_map.get(field), new_map.get(field))]


def create_arms_a_task(new_map: dict | None) -> bool:
    """True when a CREATED task file would be dispatchable the moment it lands.

    Mirrors `schedule_fields_changed`'s create branch: of the dispatch fields,
    only `status: up_next` dispatches anything, so a new task written `draft`
    with its `skill_name` and window set is the nightly chain's documented
    hand-down shape and must stay accepted.
    """
    return str((new_map or {}).get("status") or "").strip() == DISPATCHING_STATUS


# ── a task file's `grants:` block (#4155) ────────────────────────────────────
#
# `grants:` is correctly absent from `SCHEDULE_STATE_FIELDS`: moving `status`
# dispatches a run, while declaring a grant does not. What declaring
# one does is worth more than a dispatch. `app/autonomy.py` sets
# `grant_scope = f"autonomy-task:{task_id}"` and calls `sync_task_grants`
# unconditionally BEFORE the run, so a block that lands in a task file becomes a live
# `authority_grants` row in `workers.db` scoped `autonomy-task:<id>` the next time that
# task fires — authority the file's author may then spend on the very dispatch fields
# the four helpers above hold from it.
#
# The escalation is not hypothetical. `validate_task_grants` refuses exactly one tool
# name (`grant_create`, "a task may not grant itself the mint tool"), so
# `autonomy_write_task` — the tool the #724 rail refuses an unattended scope for
# `preferred_hours` — is declarable; and `issued_by` is free text that reaches
# `store.mint()` past nothing but `_is_worker_identity`, so a round can sign a human's
# name. Vault `60b3f2c3` (2026-10-23, #3193) put a five-line `grants:` block into eight
# task files, `authority_grants` rows 2-9 are what it produced, and row 1 is
# `autonomy-task:40` / `autonomy_write_task` — the field-moving tool itself.
#
# So the declaration joins the dispatch fields as something a FILE LANE may not write,
# under the same four properties those helpers already hold to: values and never bytes
# (`_update_task_field` and `_write_run_record` re-emit the whole front matter with
# `yaml.dump` on every status or `failure_count` write, so the eight blocks are
# re-quoted constantly), one definition that all three lanes import and none restates,
# an asymmetry the caller cannot argue with, and a refusal that names the scope the
# row lives under and the two routes still open to the caller.

#: The front-matter key this rail guards, named once so the lanes carry the word in a
#: refusal by import rather than by spelling it out four times.
GRANTS_FIELD = "grants"


def grants_task_scope(path: Any) -> str:
    """The scope a task file's declared block is materialised into.

    `autonomy-task:<id>`, the id being the basename's leading number — the same read
    `first_arm_allowed` makes through `_AUTONOMY_TASK_PATH`, which is why this is a
    lookup and not a second rule. A refusal has to name it: the authority is not in the
    file, it is a row in `workers.db` under this scope, and the two tools that may
    legitimately write such a row (`grant_create`, `grant_revoke`) take it as an
    argument. The `<id>` placeholder means the path is not a numbered task file; the
    refusal still says which store the row would land in.
    """
    match = _AUTONOMY_TASK_PATH.search(str(path or ""))
    return f"autonomy-task:{match.group(1)}" if match else "autonomy-task:<id>"


def _grant_entries(value: Any) -> list[dict]:
    """A declared `grants:` value as comparable entries. Never raises, never compares bytes.

    An entry's identity is `(tool, predicate, issued_by)`: the tool, the argument
    predicate and the human whose name signs it are what a grant IS. `issued_by` belongs
    to the identity rather than being ignored because it is free text on this route and
    reaches `store.mint()` unchecked, so an entry whose issuer was rewritten is a
    DIFFERENT grant, and a file lane is not the place where a writer acquires a human's
    signature. `expires_at` and `quota` are compared apart from the identity because
    both are ORDERED — only an increase is an escalation, and #2313's withdrawal pass
    and a human's expiry pull-back both move them the other way.

    `expires_at` normalises through `_parse_expiry`, the grant store's own parser, so
    `2027-01-31` unquoted (a `date` after PyYAML), the same date quoted, and a full
    datetime naming that instant all compare as one value. `expiry_raw` is what is left
    when even that parser cannot read it, and equal raw values on both sides is equality:
    a lane must not refuse an unrelated body edit because HEAD's block is unreadable.
    """
    out: list[dict] = []
    for item in (value if isinstance(value, (list, tuple)) else []):
        if not isinstance(item, dict):
            out.append({"key": ("?", repr(item), ""), "tool": "?", "predicate": "",
                        "issued": "", "quota": "invalid", "quota_raw": repr(item),
                        "expiry": None, "expiry_raw": repr(item),
                        "label": "a non-map entry"})
            continue
        raw_expiry = item.get("expires_at")
        try:
            expiry: "dt.datetime | None" = _parse_expiry(raw_expiry)
            expiry_raw: "str | None" = None
        except GrantError:
            expiry, expiry_raw = None, str(raw_expiry)
        raw_quota = item.get("quota")
        try:
            quota: Any = None if raw_quota is None else int(raw_quota)
            quota_raw: "str | None" = None
        except (TypeError, ValueError):
            quota, quota_raw = "invalid", str(raw_quota)
        tool = normalize_tool_name(item.get("tool")) or "?"
        predicate = str(item.get("predicate") or "").strip()
        issued = str(item.get("issued_by") or "").strip()
        out.append({"key": (tool, predicate, issued), "tool": tool,
                    "predicate": predicate, "issued": issued, "quota": quota,
                    "quota_raw": quota_raw, "expiry": expiry, "expiry_raw": expiry_raw,
                    "label": f"`{tool}`" + (f" predicate {predicate!r}" if predicate
                                            else "")})
    return out


def grants_widenings(old_map: dict | None, new_map: dict | None) -> list[str]:
    """Every way `new_map`'s `grants:` block ADDS to or WIDENS `old_map`'s, as reasons.

    Empty means the authority stayed the same or shrank. This is deliberately not
    `schedule_value_moves` with one more field in the set: that predicate is symmetric —
    absent-on-one-side is a move — and the asymmetry is the whole design here. Deleting a
    licence is a visible act of withdrawal that a file lane must be able to carry
    (#2313's pass is exactly a round deleting a block, and a lane that refused it would
    make a revocation undeletable), while writing one is the act this rail exists to
    stop. So:

    * no block on either side, `grants: []`, or the block deleted or narrowed — accepted;
    * a block where HEAD has none — refused. `old_map` being None is refused on the same
      grounds the lanes already treat an unreadable pre-image: a rail that cannot read
      what HEAD declared cannot say nothing was added;
    * an entry whose identity is not in HEAD's set — a genuinely added entry, or one
      whose `issued_by` was rewritten — is refused;
    * a matched entry whose `quota` differs AT ALL is refused in both directions: a
      spent declared quota suppresses every later re-mint whatever the file says next, so
      a "smaller" number here is not a smaller licence in the store;
    * a matched entry whose `expires_at` parses strictly LATER than HEAD's is refused;
      equal or earlier is the human's own renewal and lands.

    Sorted and total. The returned strings are what every lane puts in its refusal, so
    each one names the tool, the entry and the field that moved.
    """
    new_value = (new_map or {}).get(GRANTS_FIELD)
    old_value = (old_map or {}).get(GRANTS_FIELD)
    if new_value is None or (isinstance(new_value, (list, tuple)) and not new_value):
        return []           # absent, empty, or deleted: nothing was added
    if old_map is None:
        return [f"`{GRANTS_FIELD}` cannot be compared: this task file's HEAD front matter "
                f"could not be read, so nothing here can say the declared block is not "
                f"new authority"]
    if old_value is None:
        return [f"`{GRANTS_FIELD}` block added, declaring "
                f"{len(_grant_entries(new_value))} grant(s)"]
    if not (isinstance(old_value, (list, tuple))
            and isinstance(new_value, (list, tuple))):
        # One side holds something that is not a list of maps. `validate_task_grants`
        # fails such a task closed at LOAD, so it cannot escalate — but a file lane is
        # not where a malformed authority gets retyped, and the shapes cannot be matched
        # entry to entry, which is the only evidence this predicate accepts.
        return [f"`{GRANTS_FIELD}` block rewritten into a shape that cannot be compared "
                f"entry to entry (HEAD: {type(old_value).__name__}, now: "
                f"{type(new_value).__name__})"]
    old_entries = _grant_entries(old_value)
    new_entries = _grant_entries(new_value)
    old_by_key = {e["key"]: e for e in old_entries}
    reasons: list[str] = []
    for entry in new_entries:
        head = old_by_key.get(entry["key"])
        if head is None:
            reasons.append(f"entry {entry['label']} added, issued_by "
                           f"{entry['issued']!r}")
            continue
        if (entry["quota"], entry["quota_raw"]) != (head["quota"], head["quota_raw"]):
            reasons.append(f"{entry['label']}: `quota` changed "
                           f"{head['quota_raw'] or head['quota']} -> "
                           f"{entry['quota_raw'] or entry['quota']}")
        if entry["expiry_raw"] is not None or head["expiry_raw"] is not None:
            if entry["expiry_raw"] != head["expiry_raw"]:
                reasons.append(f"{entry['label']}: `expires_at` changed "
                               f"{head['expiry_raw'] or head['expiry']} -> "
                               f"{entry['expiry_raw'] or entry['expiry']}")
        elif entry["expiry"] and head["expiry"] and entry["expiry"] > head["expiry"]:
            reasons.append(f"{entry['label']}: `expires_at` extended "
                           f"{_iso(head['expiry'])} -> {_iso(entry['expiry'])}")
    return sorted(reasons)


def create_declares_grants(new_map: dict | None) -> bool:
    """True when a CREATED task file declares authority of its own.

    A block cannot be diffed on a create, so this is the whole question a create may
    answer: does it declare a grant? `grants: []` does not and is accepted — that is a
    new task saying it wants none, which is the shape a hand-down takes. A scalar or a
    map under the key is True: `grants_widenings` cannot compare such a shape entry to
    entry and neither can a reviewer, so the create is refused rather than assumed
    benign. This is the create arm the dispatch rail has in `create_arms_a_task`, and
    like that one it is asked BEFORE any first-arm exemption: one commit that arms a
    never-run task and writes itself the licence for it is the exact shape a rule that
    tests only `status` waves through.
    """
    value = (new_map or {}).get(GRANTS_FIELD)
    if value is None:
        return False
    if isinstance(value, (list, tuple, dict)):
        return bool(value)
    return True


#: The reason a CREATE is refused, phrased once. A created file has no HEAD to diff
#: against, so this is not a measurement the predicate can compute — it is the one
#: sentence all three lanes must say identically, which is why it is a constant here and
#: not a string in each of them.
GRANTS_CREATE_REASON = f"`{GRANTS_FIELD}` block declared on a created task file"


def grants_rail_refusal(path: Any, widens: list[str]) -> str:
    """The refusal every file lane says, composed from the reasons it was handed.

    One sentence, spoken by the round's landing route, by `vault_write` and by
    `Write`/`Edit` alike, so a caller cannot shop between three lanes for the message it
    can argue with. It names the key, the scope the row would live under, BOTH routes
    still open — a human editing this task file, or an explicit `grant_create` mint — and
    then, last, why this particular write is one of the refused shapes: a refusal that
    names only the prohibition reads as a bug in the rail, and a refusal whose remedy is
    cut off reads the same way. Nothing on this path takes an acknowledgement:
    `grants_widenings` accepts two front-matter maps and answers, and a lane that could
    pass an `ack` is a lane that has already been widened.
    """
    # Ordered with the remedy FIRST and the reasons LAST, deliberately. `agent_mcp/
    # _shared._err` caps a tool error at 500 chars — the first draft of this sentence
    # explained the escalation up front and reached ``needs a hum`` at 502, so the caller
    # got the prohibition and not the way out, which is exactly the failure mode
    # `agent_mcp/vault.py`'s body-rail comment warns about two functions away. There is no
    # acknowledgement parameter on this path anywhere: `grants_widenings` takes two
    # front-matter maps and answers, and a lane that could pass an `ack` is a lane that has
    # already been widened.
    # The tail is bounded by COUNT and by width, and what falls off is detail about which
    # entry widened — never the remedy, which is why the remedy is at the FRONT.
    # `agent_mcp/_shared._err` caps a tool error at 500 characters and every lane prefixes
    # this sentence with its own verb and path, so an unbounded reason list is the one thing
    # that can push it over. The first draft of this message did exactly that: at 544
    # characters the caller received ``needs a hum`` and no way out.
    shown = "; ".join(r if len(r) <= 70 else r[:69] + "…" for r in widens[:2])
    if len(widens) > 2:
        shown += f" (+{len(widens) - 2} more)"
    return (f"a `{GRANTS_FIELD}` block is authority, not metadata: `sync_task_grants` "
            f"mints it into `authority_grants` scoped `{grants_task_scope(path)}`. Only a "
            f"human adds or widens one — hand-edit the task file, or mint with "
            f"`{GRANT_MINT_TOOL}`. Narrowing or deleting it still lands. "
            f"Refused because: {shown}")


#: The one tool whose reversibility is not a property of its name. Every other
#: name in the ladder means the same thing whatever it is handed; this one is
#: `ls` in one call and a service restart in the next.
BASH_TOOL = "Bash"


def bash_command_of(tool_input: Any) -> str:
    """The command string inside a Bash call's arguments, or '' if there is none.

    A bare string is accepted too, for a caller that already holds the command:
    `tool_tier("Bash", "git push origin main")` is the tier of that command.
    """
    if isinstance(tool_input, str):
        return tool_input
    if isinstance(tool_input, dict):
        command = tool_input.get("command")
        if isinstance(command, str):
            return command
    return ""


def tool_tier(name: Any, tool_input: Any = None) -> int:
    """Tier of a call, optionally of a specific call.

    `tool_input` is consulted by exactly one tool — `Bash`, whose shape lives in
    the command string — and its answer comes from `app.harness.safety`, which
    owns the durable-external pattern set. Nothing here pattern-matches a
    command: the shape table and the tier ladder would otherwise drift, and the
    ladder has no business re-deciding what a `git push` is.

    Omit `tool_input` and Bash is tier 1. That is not a hole, it is the ladder's
    own rule applied to a name no table names: the callers that enumerate tools
    by name — the side-effect census above all — get the name-level answer, and
    the callers that gate a real call pass the arguments and get the real tier.
    Callers that gate a call must pass `tool_input`; `effective_tier` is the
    spelling they should reach for.

    The import is deferred for the reason every other cross-module check in this
    file defers one: `safety.py` imports `outbound_content`, which imports this
    module, so a top-level import here would close the cycle in the wrong
    direction at boot.
    """
    tool = normalize_tool_name(name)
    if tool == BASH_TOOL:
        from app.harness.safety import bash_command_tier
        return bash_command_tier(bash_command_of(tool_input))
    if tool in TIER3_TOOLS:
        return 3
    if tool in TIER2_TOOLS:
        return 2
    return 1


def effective_tier(name: Any, tool_input: Any = None) -> int:
    """The tier that governs THIS call, not the tier of the tool's name.

    Two tools need the arguments to answer, and both are the same failure of
    naming: `Bash`, whose shape is the command string (#740), and
    `autonomy_write_task`, which has two shapes with opposite risk — an update
    that appends a run record to its own task, and an update that re-arms another
    task — so the benign shape is demoted back to 1. Everything else answers with
    its name. Both reuses of the existing tier machinery (the `check_grants`
    check, the denial ledger, the `grants:` materialisation) rather than opening a
    parallel authority system, which is why this is a tier function and not a
    second gate.
    """
    tier = tool_tier(name, tool_input)
    if tier == 2 and normalize_tool_name(name) == SCHEDULE_STATE_TOOL:
        if not changes_schedule_state(name, tool_input):
            return 1
    return tier


# ---------------------------------------------------------------------------
# Scopes
# ---------------------------------------------------------------------------

GRANT_MINT_TOOL = "grant_create"
INTERACTIVE_SCOPE = "interactive"
NON_INTERACTIVE_PREFIXES = ("worker", "autonomy-task", "scheduled-task", "background")

#: Set by the worker pool around a job so the hook knows whose authority it is
#: checking. Defaults to the most restrictive reading, so a path that forgets
#: to set it is gated rather than waved through.
current_scope: contextvars.ContextVar[str] = contextvars.ContextVar(
    "lloyd_grant_scope", default="worker")

#: Set by the worker pool around a job for #544 and forwarded to the aggregator
#: in `_meta`. It names the thing whose effects must not happen twice — the queue
#: item — so a retried attempt is recognised as the same run rather than a new
#: one. It sits beside `current_scope` because the pool binds both, per job, for
#: the same reason (only the pool knows what it claimed), but they bound
#: different things and must never be conflated: `current_scope` bounds
#: AUTHORITY and is deliberately coarse (`autonomy-task:39`), which is right for
#: a grant and wrong here — keying an effect ledger on it would suppress a
#: legitimate second effect forever, across every future run of that task. An
#: empty scope means "no ledger", which is what an interactive turn gets.
current_effect_scope: contextvars.ContextVar[str] = contextvars.ContextVar(
    "lloyd_effect_scope", default="")


def is_interactive_scope(scope: Any) -> bool:
    text = str(scope or "").strip()
    if not text:
        return False
    if text == INTERACTIVE_SCOPE or text.startswith(INTERACTIVE_SCOPE + ":"):
        return True
    return text.split(":")[0] not in NON_INTERACTIVE_PREFIXES


def grant_scope_for_source(source: str, payload: dict | None = None) -> str:
    """The authority scope a queue row of this `source` runs under (#534).

    An autonomy task gets its own scope rather than sharing `worker:scheduled-task`
    with every other task, because that is the difference between a human
    granting `email_send` to the nightly mail job and granting it to whatever
    runs on that source next. An errand is `worker:errand:<id>`; anything else is its source.

    This is the one mapping. `workers.pool.grant_scope_for` delegates here, and
    so does `agent_mcp.egress.scope_context` on the aggregator side — which
    cannot call the pool's version because it has no `QueueItem`, only the
    `item:<source>:<id>` effect scope that crosses the `_meta` seam. Two copies
    of "whose authority is this turn borrowing" is how a grant minted against
    one side stops being readable by the gate on the other.
    """
    payload = payload if isinstance(payload, dict) else {}
    if str(source or "") == "scheduled-task" and payload.get("task_id") is not None:
        return f"autonomy-task:{payload.get('task_id')}"
    if str(source or "") == "errand" and str(payload.get("errand_id") or "").isdigit():
        return f"worker:errand:{payload['errand_id']}"  # one errand, one scope (app/errands.py)
    return f"worker:{source}"


def _is_worker_identity(text: str) -> bool:
    return str(text or "").strip().split(":")[0] in NON_INTERACTIVE_PREFIXES


# ---------------------------------------------------------------------------
# GrantStore
# ---------------------------------------------------------------------------


class GrantStore:
    """The grant rows. Lives in the worker job-queue SQLite DB — inspectable
    with one `sqlite3` command, no new service.

    Connections are opened per call, like the queue itself: the backend, the
    MCP aggregator and the pool are separate processes over one WAL file.
    """

    def __init__(self, db_path: str | Path):
        # Deliberately does not mkdir or connect: a store that cannot be
        # opened must fail at check time (closed), not at construction time,
        # because construction happens once at import on the dispatch path.
        self.db_path = Path(str(db_path)).expanduser()
        self._schema_applied = False

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        # Every path, reads included, once per store. Only the writers used to
        # apply it, so `live()`/`candidates()` against a database the pool had
        # not initialised raised "no such table" — which the egress guard reads
        # as a closed door, denying every unattended fetch on that box — and
        # against a pre-#628 table they would read rows with no `destination`.
        if not self._schema_applied:
            _apply_grant_ddl(conn)
            self._schema_applied = True
        return conn

    def ensure_schema(self) -> None:
        with self._connect() as conn:
            _apply_grant_ddl(conn)

    # ── mint ───────────────────────────────────────────────────────────────

    def mint(self, *, scope: str, tool_pattern: str,
             arg_predicate: str = "", quota: int | None = None,
             issued_by: str, expires_at: Any, note: str = "",
             minted_by: str = "human", now: dt.datetime | None = None,
             destination: str | None = None) -> dict:
        """Write one grant. The only write path that creates authority.

        Validates rather than defaults: expiry is mandatory, an issuer is
        mandatory, a predicate outside the mini-language is refused, and a
        `minted_by` that identifies a worker scope is refused outright — a
        turn subject to this gate must not be able to write its way out of it.

        `destination` (#628) is validated at mint and never defaulted: an empty
        string would authorize every host through `destination_covers`, so a
        caller that means "no destination" passes None and a caller that means
        "this host" passes the host. A malformed one raises like any other bad
        field rather than being stored and read loosely later.
        """
        scope = str(scope or "").strip()
        tool = normalize_tool_name(tool_pattern)
        issued_by = str(issued_by or "").strip()
        if not scope:
            raise GrantError("scope is required")
        if not tool:
            raise GrantError("tool is required")
        if tool == GRANT_MINT_TOOL:
            raise GrantError("a grant may not authorize minting a grant")
        if not issued_by:
            raise GrantError("issued_by is required — every grant names a human")
        if _is_worker_identity(issued_by) or _is_worker_identity(minted_by):
            raise GrantError(
                f"grant may not be minted by a non-interactive identity "
                f"(minted_by={minted_by!r}, issued_by={issued_by!r})")
        if quota is not None:
            quota = int(quota)
            if quota < 1:
                raise GrantError("quota must be >= 1 when set")
        predicate = validate_predicate(arg_predicate)
        expiry = _parse_expiry(expires_at)
        dest = (normalize_destination(destination)
                if destination is not None else None)
        issued = _iso(now or _now())
        with self._connect() as conn:
            _apply_grant_ddl(conn)
            cur = conn.execute(
                f"INSERT INTO {GRANT_TABLE} (scope, tool_pattern, arg_predicate,"
                " quota, issued_by, minted_by, note, issued_at, expires_at,"
                " destination)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (scope, tool, predicate, quota, issued_by,
                 str(minted_by or "human"), note or None, issued, _iso(expiry),
                 dest),
            )
            row = self._row(conn, cur.lastrowid)
        logger.info(
            "[grants] minted id=%s scope=%s tool=%s destination=%s predicate=%r "
            "quota=%s expires=%s issued_by=%s", row["id"], scope, tool, dest,
            predicate, quota, row["expires_at"], issued_by)
        return row

    # ── read ───────────────────────────────────────────────────────────────

    @staticmethod
    def _row(conn: sqlite3.Connection, grant_id: int) -> dict:
        r = conn.execute(
            f"SELECT * FROM {GRANT_TABLE} WHERE id=?", (grant_id,)).fetchone()
        return dict(r) if r else {}

    @staticmethod
    def _as_dict(r: sqlite3.Row) -> dict:
        return dict(r)

    def get(self, grant_id: int) -> dict | None:
        with self._connect() as conn:
            r = conn.execute(
                f"SELECT * FROM {GRANT_TABLE} WHERE id=?", (grant_id,)).fetchone()
        return dict(r) if r else None

    def live(self, *, scope: str | None = None,
             now: dt.datetime | None = None) -> list[dict]:
        at = _iso(now or _now())
        sql = (f"SELECT * FROM {GRANT_TABLE} WHERE revoked_at IS NULL"
               " AND expires_at > ?")
        args: list[Any] = [at]
        if scope is not None:
            sql += " AND scope=?"
            args.append(scope)
        sql += " ORDER BY expires_at ASC"
        with self._connect() as conn:
            return [self._as_dict(r) for r in conn.execute(sql, args)]

    def candidates(self, *, scope: str, tool: str,
                   now: dt.datetime | None = None) -> list[dict]:
        """Rows for this (scope, tool) regardless of life — used to turn a
        bare deny into a reason that says *which* condition failed."""
        with self._connect() as conn:
            return [self._as_dict(r) for r in conn.execute(
                f"SELECT * FROM {GRANT_TABLE} WHERE scope=? AND tool_pattern=?"
                " ORDER BY expires_at DESC", (scope, tool))]

    # ── mutate ─────────────────────────────────────────────────────────────

    def consume(self, grant_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                f"UPDATE {GRANT_TABLE} SET consumed = consumed + 1 WHERE id=?",
                (grant_id,))

    def revoke(self, grant_id: int, *, now: dt.datetime | None = None) -> bool:
        """Revoke takes effect at the next dispatch, including a dispatch
        inside the run that already consumed this grant."""
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE {GRANT_TABLE} SET revoked_at=? "
                "WHERE id=? AND revoked_at IS NULL",
                (_iso(now or _now()), grant_id))
            return cur.rowcount > 0

    # ── dispatch ledger ────────────────────────────────────────────────────

    def record_dispatch(self, *, scope: str, tool: str, decision: str,
                        grant_id: int | None = None, reason: str = "",
                        now: dt.datetime | None = None) -> None:
        with self._connect() as conn:
            _apply_grant_ddl(conn)
            conn.execute(
                f"INSERT INTO {DISPATCH_TABLE} (at, scope, tool, grant_id,"
                " decision, reason) VALUES (?,?,?,?,?,?)",
                (_iso(now or _now()), scope, tool, grant_id, decision,
                 reason or None))

    def dispatch_rows(self, *, limit: int = 200) -> list[dict]:
        with self._connect() as conn:
            return [self._as_dict(r) for r in conn.execute(
                f"SELECT * FROM {DISPATCH_TABLE} ORDER BY id DESC LIMIT ?",
                (limit,))]

    def count_worker_minted(self) -> int:
        """Acceptance counter: grants minted by a worker scope must be zero,
        forever. Queryable rather than asserted."""
        n = 0
        with self._connect() as conn:
            for r in conn.execute(f"SELECT minted_by FROM {GRANT_TABLE}"):
                if _is_worker_identity(r["minted_by"]) or _is_worker_identity(r["issued_by"]):
                    n += 1
        return n


_STORE_CACHE: dict[str, GrantStore] = {}


def default_store() -> GrantStore:
    """The store the hook uses when none was handed to it.

    `LLOYD_GRANT_DB` overrides so a canary boot, or a test, can point the
    gate at a file without touching config.
    """
    raw = os.environ.get("LLOYD_GRANT_DB")
    if not raw:
        from workers.queue import configured_db_path
        raw = str(configured_db_path())
    key = str(raw)
    store = _STORE_CACHE.get(key)
    if store is None:
        store = GrantStore(key)
        _STORE_CACHE[key] = store
    return store


# ---------------------------------------------------------------------------
# The check — pure, stdlib, synchronous
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    allowed: bool
    grant_id: int | None = None
    reason: str = ""


def grant_shape(*, scope: str, tool: str, tool_input: dict,
                now: dt.datetime | None = None,
                destination: str | None = None) -> str:
    """Render the exact grant that would authorize this call.

    This is the issuance UI. The denial that interrupts a live run is the
    thing this design replaces; the denial that names the row to mint turns
    it into a batched renewal the human can action in one line.

    `destination` (#628) is rendered as the grant's own field rather than
    folded into the predicate, because `validate_predicate` accepts only
    `len(k)<=N` and `k==<integer>` — a hostname cannot be expressed there,
    which is exactly why this axis needed a column. The rendered row is what a
    human pastes, so it must be the row the gate actually reads.
    """
    predicate = _suggested_predicate(tool_input)
    expiry = _iso((_utc(now or _now())) + dt.timedelta(days=SUGGESTED_TTL_DAYS))
    bits = [f"scope='{scope}'", f"tool='{tool}'"]
    if destination:
        bits.append(f"destination='{destination}'")
    if predicate:
        bits.append(f"predicate='{predicate}'")
    bits += [f"expires_at='{expiry}'", "issued_by='alan'"]
    return f"{GRANT_MINT_TOOL}(" + ", ".join(bits) + ")"


def _suggested_predicate(tool_input: dict) -> str:
    """Bound the suggestion by the collection the call is actually carrying,
    so the smallest grant that clears this call is the one offered."""
    if not isinstance(tool_input, dict):
        return ""
    for key, value in tool_input.items():
        if isinstance(value, (list, tuple)) and value:
            return f"len({key})<={max(1, len(value))}"
    return ""


#: A registrable hostname, or an IP literal (checked separately in
#: `normalize_destination`). Labels may not be empty and may not start or end with
#: a hyphen, which is what stops `a..com` and `-evil.com` reading as hosts.
_HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9]([a-z0-9-]*[a-z0-9])?"
                          r"(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")


def normalize_destination(text: Any) -> str:
    """Normalize one destination to a bare lowercase host, or raise `GrantError`.

    Deliberately narrow, and the narrowness is the security property: a host, not
    a URL, not a port, not a glob. The empty string and a wildcard are refused
    because `destination_covers` matches on a dot-anchored suffix, so an entry
    with no dot would authorize the world and `*` would be silently permissive.
    Validating at mint time is the only place a bad destination can be caught
    before it becomes authority.
    """
    from ipaddress import ip_address

    if text is None or (isinstance(text, str) and not text.strip()):
        raise GrantError("destination is required — an empty destination would "
                         "authorize every host")
    if not isinstance(text, str):
        raise GrantError(f"destination must be a string, got {type(text).__name__}")
    raw = text.strip().lower()
    try:
        # An IP literal first: an IPv6 address is all colons, and the URL/port
        # filter below would otherwise refuse `::1` as "not a bare host".
        return str(ip_address(raw))
    except ValueError:
        pass
    if any(ch in raw for ch in ("*", "/", ":", " ")) or raw.startswith("."):
        raise GrantError(f"destination {text!r} must be a bare host "
                         "(example.com), not a URL, a port, or a wildcard")
    if raw.rsplit(".", 1)[-1].isdigit():
        # `256.1.1.1` is not an address, and no real hostname ends in an
        # all-numeric label, so it must not fall through to the hostname grammar
        # (which it satisfies) and be stored as a host nothing can resolve.
        raise GrantError(f"destination {text!r} looks like an IPv4 address but "
                         "is not a valid one")
    if "." not in raw:
        raise GrantError(f"destination {text!r} has no dot; a single label would "
                         "authorize every domain under that suffix")
    if not _HOSTNAME_RE.match(raw):
        raise GrantError(f"destination {text!r} is not a valid hostname")
    return raw


def destination_covers(entry: Any, host: Any) -> bool:
    """Does the grant's destination `entry` authorize the host `host`?

    Exact, or a proper subdomain: `duckduckgo.com` covers `html.duckduckgo.com`
    and must NOT cover `evil-duckduckgo.com`, which is why the suffix test is
    anchored on a dot rather than `str.endswith`. An empty entry covers nothing:
    a grant minted before #628, or minted for the tool as a whole, is not a
    network licence. One definition lives here because `check_grants` must stay
    pure and stdlib, and `agent_mcp.egress` imports it from here.
    """
    entry = str(entry or "").strip().lower()
    host = str(host or "").strip().lower()
    if not entry or not host:
        return False
    return host == entry or host.endswith("." + entry)


def _explain_missing(scope: str, tool: str, rows: Iterable[dict],
                     now: dt.datetime, *,
                     destination: str | None = None) -> str:
    return _explain_missing_row(scope, tool, rows, now,
                                destination=destination)[0]


def _explain_missing_row(scope: str, tool: str, rows: Iterable[dict],
                         now: dt.datetime, *,
                         destination: str | None = None
                         ) -> tuple[str, dict | None, str]:
    """`(sentence, row, kind)` for the row that explains a deny; kind is
    `revoked`, `expired`, `spent` or `''`. The row is what lets the remedy
    depend on who minted it (#2021)."""
    at = _utc(now)
    for row in rows:
        if destination is not None and not destination_covers(
                row.get("destination"), destination):
            continue
        if row.get("revoked_at"):
            return (f"grant #{row['id']} for '{tool}' from scope '{scope}' was "
                    f"revoked at {row['revoked_at']}", row, "revoked")
        if str(row.get("expires_at") or "") <= _iso(at):
            return (f"grant #{row['id']} for '{tool}' from scope '{scope}' "
                    f"expired at {row['expires_at']}", row, "expired")
        quota, consumed = row.get("quota"), row.get("consumed") or 0
        if quota is not None and consumed >= quota:
            return (f"grant #{row['id']} for '{tool}' from scope '{scope}' is "
                    f"over quota ({consumed}/{quota})", row, "spent")
        if not predicate_matches(row.get("arg_predicate") or "", {}):
            continue
    return "", None, ""


#: `minted_by` prefix of a row `sync_task_grants` wrote from a task's own
#: `grants:` block; the task id follows the colon.
FRONTMATTER_MINTER = "frontmatter:"


def spent_frontmatter_remedy(row: dict) -> str:
    """What restores a spent grant that a task's own `grants:` block minted.

    One sentence, shared by the sync warning and the denial (#2021), because
    the obvious edits do not work and both readers need to hear that: a spent,
    unrevoked, unexpired row still *covers* its (scope, tool, predicate), so
    `sync_task_grants` mints nothing over it whatever `quota:` or `expires_at:`
    the file now says. The route that does re-mint is the #1949 one — revoke
    the row, then declare an `expires_at:` later than the row's.
    """
    task = str(row.get("minted_by") or "")[len(FRONTMATTER_MINTER):]
    return (f"Grant #{row['id']} was minted from autonomy task #{task}'s own "
            f"`grants:` block (the `{task}-*.md` file under the vault's "
            f"`autonomy/` folder), and it covers the pair until "
            f"{row['expires_at']}: editing `quota:` or `expires_at:` in that "
            f"file alone mints nothing over it. To restore the declared "
            f"authority a human runs grant_revoke(grant_id={row['id']}) and "
            f"sets that entry's `expires_at:` later than {row['expires_at']} "
            f"(with the `quota:` wanted); the next run mints the fresh row.")


def _is_spent_frontmatter(row: dict | None, kind: str) -> bool:
    return bool(row is not None and kind == "spent" and str(
        row.get("minted_by") or "").startswith(FRONTMATTER_MINTER))


#: The closing rule of a shadow, as one string. `_shadow_sentence` puts it
#: after the ids, so whoever reads the mint echo (#1834) and whoever reads the
#: denial a week later are reading the same words about the same mechanism —
#: two paraphrases of a rule drift, and the drifted half is the one that stops
#: telling anyone to widen or revoke.
_SHADOW_RULE = (
    "the predicate governs the pair, so a grant with no predicate cannot pay "
    "for a call it refuses. Widen or revoke the bounded grant to restore that "
    "— minting another predicate-less row leaves the shadow standing.")


def _shadow_sentence(*, scope: str, tool: str, bounded: list[dict],
                     broad: list[dict],
                     reasons: dict[int, str] | None = None) -> str:
    """One (scope, tool) pair's shadow, rendered as the sentence its reader sees.

    Two callers, one sentence (#1834): `_explain_shadow` renders it for a call
    that was just refused and has a per-row reason — it knows *why* the bounded
    row did not pay — while `shadow_warning_for` renders it at mint time, where
    no call exists yet and naming the rows is the whole of what can be said. A
    caller without a reason passes none and gets the same ids, the same
    predicates and the same rule, minus the parenthetical.

    Both lists must already hold only live, unexpired, destination-less rows for
    this pair. The sentence names ids and says one narrows the other, which a
    #628 destination row explicitly does not do.
    """
    if not bounded or not broad:
        return ""
    given = reasons or {}
    bits = []
    for row in bounded:
        predicate = str(row.get("arg_predicate") or "").strip()
        reason = str(given.get(row["id"]) or "").strip()
        # The predicate travels with the row in both branches: whoever reads
        # this has to know what the bound is to change it, and a quota line
        # alone makes them go look the row up.
        named = f"#{row['id']} predicate={predicate!r}"
        bits.append(f"{named} {reason}" if reason else named)
    broad_ids = ", ".join(f"#{row['id']}" for row in broad)
    return (f"the bounded grant(s) for '{tool}' in scope '{scope}' "
            f"[{'; '.join(bits)}] shadow the predicate-less grant(s) "
            f"{broad_ids} for the same scope and tool: {_SHADOW_RULE}")


def _explain_shadow(*, scope: str, tool: str, bounded: list[dict],
                    broad: list[dict], args: dict) -> str:
    """Why a live predicate-less grant did not pay for this call (#1636).

    Under most-specific-wins a predicate-bearing grant for the same (scope,
    tool) makes its predicate the governing condition for that pair, so a call
    the predicate refuses is denied while the broad grant is still live. Read
    straight off `_explain_missing` that denial says "no grant", which is both
    untrue and an instruction to mint the broader row that is already standing
    there — so this names the bounded row, its predicate, and the row it
    shadows. Whoever has to decide then edits the bounded grant or revokes it,
    which is the visible act the design asks for.

    Both lists hold only live, unexpired, destination-less rows for this pair,
    because `check_grants` builds them from `store.live()`; the only reasons a
    bounded row there did not pay are a predicate this call does not satisfy and
    a spent quota, and both are said here.

    What it contributes over `_shadow_sentence` is exactly that per-row reason,
    which only a call can supply. The sentence itself lives there, so the mint
    echo and this denial cannot diverge (#1834).
    """
    reasons: dict[int, str] = {}
    for row in bounded:
        predicate = str(row.get("arg_predicate") or "").strip()
        quota, consumed = row.get("quota"), row.get("consumed") or 0
        if quota is not None and consumed >= quota:
            reasons[row["id"]] = f"is over quota ({consumed}/{quota})"
        elif not predicate_matches(predicate, args):
            reasons[row["id"]] = "does not match this call"
    if not reasons:
        # Every bounded row could have paid and none did — a state the match
        # loop cannot reach. Say nothing and let the caller keep its own
        # explanation rather than assert a reason that is not true.
        return ""
    return _shadow_sentence(scope=scope, tool=tool,
                            bounded=[r for r in bounded if r["id"] in reasons],
                            broad=broad, reasons=reasons)


def shadow_warning_for(store: GrantStore, *, scope: str, tool_pattern: str,
                       now: dt.datetime | None = None) -> str:
    """The shadow standing over one (scope, tool) pair right now — or ''.

    Ask it *after* a mint, from the two surfaces where a human is present to
    read it: `grant_create` echoes the answer into the same result that says
    `granted: true`, and `sync_task_grants` logs it with the task id. Minting is
    the only moment anyone is there to hear that a predicate now governs a pair,
    because the denial that would otherwise say it may not come for a week, or
    may never come — a broad row minted on the strength of a shadow denial
    changes nothing, and nothing about its own result says so (#1834).

    It is a warning and nothing else: the mint is not refused, the pair is not
    made unique, and no existing row is touched. Widening or revoking stays the
    human's visible act, exactly as `_explain_shadow` says.

    Eligibility is `check_grants`' own filter, re-applied rather than trusted:
    `store.live()` selects on revocation and expiry only, so without the
    destination check below a #628 destination row would be named here as
    narrowing a tool that the shipped rule says it does not narrow. Asking after
    the write is what makes the two directions one condition — a pair holding
    both a bounded row and a predicate-less one is shadowed whichever of the two
    was written last, and a pair holding only one side is not shadowed at all.
    """
    tool = normalize_tool_name(tool_pattern)
    bounded: list[dict] = []
    broad: list[dict] = []
    for row in store.live(scope=scope, now=now):
        if row["tool_pattern"] != tool:
            continue
        if str(row.get("destination") or "").strip():
            continue
        target = bounded if str(row.get("arg_predicate") or "").strip() else broad
        target.append(row)
    return _shadow_sentence(scope=scope, tool=tool, bounded=bounded,
                            broad=broad)


def _decide_destination(store: GrantStore, *, scope: str, tool: str,
                        live: list[dict], destination: Any,
                        at: dt.datetime, now: dt.datetime | None,
                        record: bool) -> Decision:
    """Answer a call that names a destination, on the destination axis alone.

    Deliberately not folded into the `match` loop below, because the two
    questions differ in kind. Tier-2 matching asks "does this scope hold a
    licence for this tool, bounded by an argument predicate"; the destination
    answer is "may this scope contact *this host*", and no predicate in
    `validate_predicate`'s mini-language can say so (it accepts only
    `len(k)<=N` and `k==<integer>` — `url==example.com` raises, which is the
    fact that forced a column). Two consequences a reader should expect:

    * a grant with **no** destination never qualifies here — it predates the
      axis, and reading NULL as "any host" would make every pre-#628 grant a
      network licence for the tool it names;
    * a grant whose destination is a different host never qualifies — a grant
      for `api.example.com` must not pay for a fetch to `attacker.tld`. That
      non-transferability is the clause #628 exists to pin.

    Quota works as it does for tier 2: a destination grant with `quota=20`
    bounds how many calls it pays for, not just which host.
    """
    host = normalize_destination(destination)
    for row in live:
        if row["tool_pattern"] != tool:
            continue
        if not destination_covers(row.get("destination"), host):
            continue
        quota, consumed = row.get("quota"), row.get("consumed") or 0
        if quota is not None and consumed >= quota:
            continue
        store.consume(row["id"])
        if record:
            store.record_dispatch(scope=scope, tool=tool, decision="allow",
                                  grant_id=row["id"], now=at)
        return Decision(True, row["id"], "")

    why = _explain_missing(scope, tool,
                           store.candidates(scope=scope, tool=tool, now=at), at,
                           destination=host)
    reason = (f"grant: {'no grant' if not why else why} — '{tool}' to "
              f"'{host}' is a network egress to a destination scope '{scope}' "
              f"has not been given.")
    reason += " " + grant_shape(scope=scope, tool=tool, tool_input={}, now=at,
                                destination=host)
    if record:
        store.record_dispatch(scope=scope, tool=tool, decision="deny",
                              reason=reason, now=at)
    logger.warning("[grants] denied egress tool=%s scope=%s host=%s", tool,
                   scope, host)
    return Decision(False, None, reason)


def check_grants(store: GrantStore, *, scope: str, tool_name: Any,
                 tool_input: dict | None = None,
                 now: dt.datetime | None = None,
                 record: bool = True,
                 destination: str | None = None,
                 class_arm: bool | None = None) -> Decision:
    """May this call proceed? The only question the dispatch hook asks.

    Tier 1 returns before the store is opened — that is what makes a dead
    store a denial for the tools that matter and a non-event for the rest.
    An allowed call consumes one unit of quota, so a grant bounds volume as
    well as reach.

    Resolution among several live grants for one (scope, tool) pair is
    most-specific-wins (#1636): the rows carrying an argument predicate govern
    the pair, and a predicate-less row for that pair cannot pay for a call they
    refuse. A pair holding no predicate is answered exactly as it always was.
    The rule is per (scope, tool) and per axis — see the `bounded`/`broad`
    split in the match loop.

    `destination` (#628) is the host a network call is about to contact. It is
    the one input that defeats the tier-1 early return, and deliberately so:
    the egress tools are tier 1 by the ladder's own definition (reading a page
    is not hard to reverse), so if the ladder short-circuited them the
    destination axis could never refuse an exfiltration. Pass a destination and
    only a destination-scoped grant covering that host can pay for the call;
    omit it and a destination-scoped grant cannot pay for anything (see
    `_decide_destination` and the `match` loop).

    `class_arm` (#4048) is the outcome-keyed action-class arm. None reads
    `harness.action_class_arm.enabled`, which ships off and which nothing in the
    tree sets; disarmed, nothing below the mint branch changes by a byte (pinned
    against a pre-arm golden in `tests/unit/test_grant_policy.py`). Armed, an
    unattended call to a class's terminal tool is withheld while the class is on
    probation — consulted before the tier-1 return on #628's precedent, since
    `automod_vault_land` is tier 1 and no later line would ever see it.
    """
    at = _utc(now or _now())
    tool = normalize_tool_name(tool_name)
    args = tool_input if isinstance(tool_input, dict) else {}
    scope = str(scope or "").strip() or "worker"

    if tool == GRANT_MINT_TOOL:
        if is_interactive_scope(scope):
            return Decision(True, None, "interactive scope may mint")
        return Decision(False, None,
                        f"grant: a non-interactive scope may not mint authority — "
                        f"'{GRANT_MINT_TOOL}' is not callable from scope '{scope}'. "
                        "Authority is issued ahead of time by a human: "
                        + grant_shape(scope=scope, tool="<the tool you need>",
                                      tool_input={}, now=at))

    if class_arm is None:
        class_arm = _class_arm_armed()
    if class_arm and not is_interactive_scope(scope):
        withheld = _decide_action_class(store, scope=scope, tool=tool, at=at,
                                        record=record)
        if withheld is not None:
            return withheld

    tier = effective_tier(tool, args)
    if tier == 1 and destination is None:
        return Decision(True, None, "")

    if is_interactive_scope(scope):
        # A human is present on this turn; the pre-send review dialogs are
        # the control there. Gating chat would be per-write review friction,
        # which is the thing this design exists to avoid.
        return Decision(True, None, "")

    try:
        live = store.live(scope=scope, now=at)
    except Exception as exc:
        raise GrantError(f"grant store unreadable ({exc.__class__.__name__}: {exc})")

    if destination is not None:
        # #628: the destination axis, consulted even for a tier-1 tool. The
        # egress tools are tier 1 — reading a page the operator named is not
        # hard to reverse, which is exactly why the ladder cannot be what stops
        # an exfiltration POST — so a call that names a destination is answered
        # by the destination rows and nothing else.
        return _decide_destination(store, scope=scope, tool=tool, live=live,
                                   destination=destination, at=at, now=now,
                                   record=record)

    # Candidates for this (scope, tool), off #628's destination axis. A grant
    # minted *for a destination* is not a licence for every other tier-2 call
    # that tool can make — `email_send` to api.example.com does not authorize a
    # vault write under the same tool pattern — and by the same token it is not
    # a narrowing of them either, so a destination row neither pays here nor
    # shadows anything: those rows are answered by `_decide_destination`.
    eligible = [row for row in live
                if row["tool_pattern"] == tool
                and not str(row.get("destination") or "").strip()]
    bounded: list[dict] = []
    broad: list[dict] = []
    for row in eligible:
        target = bounded if str(row.get("arg_predicate") or "").strip() else broad
        target.append(row)

    # #1636 — most-specific-wins. `mint()` puts no uniqueness on the (scope,
    # tool) pair and `sync_task_grants` matches on (scope, tool, predicate), so
    # a pair can hold several rows; before this rule resolution was first-match
    # in `live()`'s `ORDER BY expires_at ASC`, which meant a predicate could
    # never narrow a capability — the loop simply fell through the mismatch to
    # the predicate-less row, and which quota an in-bounds call consumed was
    # decided by expiry date rather than by specificity. So the predicate-
    # bearing rows for a pair govern it: they are what the human minted to
    # bound the tool, and a call they refuse is denied even while the broad
    # grant is live. A pair holding no predicate pays as it always has.
    #
    # Quota does not lift a shadow. A bounded row that is spent cannot pay, but
    # it still stands, and handing the pair back to the broad grant at that
    # moment would let *spending a quota widen a capability* — the opposite of
    # what a bounded grant is for. A human who wants the broad capability back
    # revokes or edits the bounded row, which is the visible act.
    #
    # Among several bounded rows for one pair the existing tie-break is kept:
    # first row in expiry order whose predicate the call satisfies.
    match = None
    for row in (bounded or broad):
        quota, consumed = row.get("quota"), row.get("consumed") or 0
        if quota is not None and consumed >= quota:
            continue
        if not predicate_matches(row.get("arg_predicate") or "", args):
            continue
        match = row
        break

    if match is not None:
        store.consume(match["id"])
        if record:
            store.record_dispatch(scope=scope, tool=tool, decision="allow",
                                  grant_id=match["id"], now=at)
        return Decision(True, match["id"], "")

    why, why_row, why_kind = _explain_missing_row(
        scope, tool, store.candidates(scope=scope, tool=tool, now=at), at,
        destination=destination)
    spent_declared = _is_spent_frontmatter(why_row, why_kind)
    if bounded and broad:
        # The pair does hold a live grant, so "no grant" would be untrue, and
        # the mintable row appended below would be an invitation to mint past
        # the narrowing somebody already asked for. Name the row that refused.
        why = _explain_shadow(scope=scope, tool=tool, bounded=bounded,
                              broad=broad, args=args) or why
    reason = (f"grant: {'no grant' if not why else why} — '{tool}' is a "
              f"tier-{tier} (hard-to-reverse) action and scope '{scope}' is "
              f"unattended.")
    if tool == BASH_TOOL:
        # Name-level tools are gated on a name, so `tool` alone says what is
        # being asked. For Bash it does not: the same name ran `ls` a call ago.
        # Whoever has to decide has to see which shape this call is, or the
        # grant they mint on the strength of one denial is issued blind.
        from app.harness.safety import match_durable_external
        shape = match_durable_external(bash_command_of(args)) or "unclassified"
        reason += (f" The durable-external shape this call matched is "
                   f"'{shape}'. One live `tool='{BASH_TOOL}'` grant authorises "
                   f"EVERY Bash command in scope '{scope}' — the argument "
                   f"predicate bounds lengths and integers, not a command "
                   f"string — so the line below is a decision about all the "
                   f"Bash this scope runs, not only this shape.")
    if tool == SCHEDULE_STATE_TOOL:
        # The scope and tool alone are not actionable here: the same tool call
        # either appends a run record or re-arms a nightly, and whoever has to
        # decide needs to see which one was proposed.
        changed = ", ".join(schedule_fields_changed(args))
        target = args.get("id") or "new (this call creates the task)"
        reason += (f" This call would change dispatch-affecting field(s) "
                   f"[{changed}] on target #{target}, which decides whether and "
                   f"when that task runs.")
        if not spent_declared:
            reason += (" To authorise it, a human either adds a "
                       "`grants:` block to the calling task's frontmatter "
                       "(scope `autonomy-task:*` only) or runs the line below.")
    if spent_declared:
        # #2021: the file already HAS the block — it minted the row that is
        # refusing — so "add a `grants:` block" sends the reader to do what is
        # already done. Name the row's origin and the edit that works; the
        # mint line below stays, as the one-off that does not wait for a run.
        reason += (" " + spent_frontmatter_remedy(why_row)
                   + " For a one-off instead, the line below mints a separate "
                     "row.")
    reason += (" " + grant_shape(scope=scope, tool=tool, tool_input=args, now=at,
                                 destination=destination))
    if record:
        store.record_dispatch(scope=scope, tool=tool, decision="deny",
                              reason=reason, now=at)
    logger.warning("[grants] denied tool=%s scope=%s — %s", tool, scope, reason)
    return Decision(False, None, reason)


# ---------------------------------------------------------------------------
# Hook wiring
# ---------------------------------------------------------------------------


def _deny(reason: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def install_policy_hook(hooks: HookRegistry, *, store: GrantStore | None = None,
                        scope: str | None = None,
                        now: dt.datetime | None = None) -> None:
    """Gate tier-2/tier-3 tools on a live grant, for one turn.

    `scope` names whose authority this turn is borrowing (`worker:<source>`,
    `autonomy-task:<id>`); omit it and the hook reads `current_scope` when it
    fires, which the worker pool sets per job.

    `now` is the instant the expiry check runs against, and it is forwarded to
    `check_grants`, which has always taken one. Production omits it, and the
    default is `None` — *not* `_now()` — so the clock is read fresh inside
    `check_grants` on every call: this callback is installed once and fires for
    the life of the turn, so an instant captured at install time would let a
    long unattended turn keep spending a grant that expired mid-run. The seam
    exists for the test, and for the trap a missing one sets: a hook-path test
    that cannot name a time has to mint its fixtures against the wall clock to
    stay green, which is how `test_hook_allows_granted_call` came to be red
    forever from 2026-09-11T12:00Z and cost two automod rounds their review
    attempts (#848/#853, closed at the test layer only; #973 is this parameter).

    The callback denies rather than raises. `HookRegistry.fire_pre_tool_use`
    treats a raising callback as a pass — correct for observers, exactly wrong
    here, since a store that cannot be opened would otherwise open the gate.
    """

    async def _policy_pretool_cb(input_data: dict[str, Any],
                                _tool_use_id: str | None, _ctx: Any) -> dict:
        tool_name = input_data.get("tool_name", "")
        tool_input = input_data.get("tool_input") or {}
        # Per-call, not per-name, and the difference is #740: a name-level read
        # here answered tier 1 for `Bash` and returned before `check_grants`
        # could look at the command, so the short-circuit in this callback — not
        # the ladder — was the half that left a service restart ungated. It has
        # to be the same number `check_grants` computes below, or the two gates
        # on one registry disagree about the same call.
        if (effective_tier(tool_name, tool_input) == 1
                and tool_name != GRANT_MINT_TOOL
                and not _class_arm_reaches(tool_name)):
            return {}
        active = store
        try:
            if active is None:
                active = default_store()
            decision = check_grants(
                active,
                scope=scope or current_scope.get(),
                tool_name=tool_name,
                tool_input=tool_input,
                now=now,
            )
        except Exception as exc:
            reason = (f"grant: authority gate could not be evaluated "
                      f"({exc.__class__.__name__}: {exc}); '{tool_name}' from "
                      f"scope '{scope or current_scope.get()}' is denied while "
                      "the grant store is unreadable")
            logger.warning("[grants] %s", reason)
            return _deny(reason)
        if decision.allowed:
            return {}
        return _deny(decision.reason)

    hooks.add_pre_tool_use(None, _policy_pretool_cb, fail_closed=True)


# ---------------------------------------------------------------------------
# Autonomy task frontmatter — the second mint path
# ---------------------------------------------------------------------------
#
# `grants:` on a task file is a declarative mint: the human wrote it, so the
# human is the issuer. It is validated at LOAD, and a block that cannot be
# understood fails the task closed rather than being ignored — an unreadable
# authorization is not an absent one, and running anyway is fail-open with a
# log line attached.


def validate_task_grants(grants: Any) -> tuple[list[dict], list[str]]:
    """`(normalized specs, errors)`. Never partially accepts: any error means
    the caller must not run the task.

    An omitted `quota:` stays `None`, i.e. unbounded until `expires_at` — the
    #1946 ruling. `grant_create` defaults an omitted quota to one action because
    its row is a human's paste approving the call in front of them; a
    frontmatter grant is declared once for a task that fires every night, and
    `sync_task_grants` never re-mints over a covering row, so a default of one
    here would be spent on the first run and deny every later run for the rest
    of the declared expiry. A bounded frontmatter grant is the file saying so.
    """
    if grants is None:
        return [], []
    if not isinstance(grants, list):
        return [], [f"grants: must be a list of grant maps, got "
                    f"{type(grants).__name__}"]
    errors: list[str] = []
    specs: list[dict] = []
    for i, item in enumerate(grants):
        if not isinstance(item, dict):
            errors.append(f"grants[{i}]: must be a map, got {type(item).__name__}")
            continue
        unknown = set(item) - {"tool", "predicate", "quota", "expires_at",
                               "issued_by", "note"}
        if unknown:
            errors.append(f"grants[{i}]: unknown key(s) {sorted(unknown)}")
        tool = normalize_tool_name(item.get("tool"))
        if not tool:
            errors.append(f"grants[{i}]: 'tool' is required")
        elif tool == GRANT_MINT_TOOL:
            errors.append(f"grants[{i}]: a task may not grant itself the mint tool")
        try:
            predicate = validate_predicate(item.get("predicate") or "")
        except GrantError as exc:
            errors.append(f"grants[{i}]: {exc}")
            predicate = ""
        try:
            expiry = _parse_expiry(item.get("expires_at"))
        except GrantError as exc:
            errors.append(f"grants[{i}]: {exc}")
            expiry = None
        quota = item.get("quota")
        if quota is not None:
            try:
                quota = int(quota)
                if quota < 1:
                    raise ValueError
            except (TypeError, ValueError):
                errors.append(f"grants[{i}]: quota must be an integer >= 1")
                quota = None
        issued_by = str(item.get("issued_by") or "").strip()
        if not issued_by:
            errors.append(f"grants[{i}]: 'issued_by' is required — a grant "
                          "names the human who issued it")
        if not errors:
            specs.append({"tool": tool, "predicate": predicate, "quota": quota,
                          "expires_at": expiry, "issued_by": issued_by,
                          "note": str(item.get("note") or "")})
    return specs, errors


def sync_task_grants(store: GrantStore, *, task_id: Any, scope: str,
                     grants: Any, now: dt.datetime | None = None) -> int:
    """Materialize a task's declared `grants:` block into grant rows.

    Idempotent and never renewing: a row already covering this
    (scope, tool, predicate) is left exactly as it is, so a task that runs
    every night cannot extend its own expiry by running. Renewal is the human
    editing the file, which is the visible act the design asks for.

    "Already covering" cannot mean `store.live()`, whose `revoked_at IS NULL`
    filter hides a withdrawn row: the next dispatch would then re-derive the
    authority from the task file that declared it, on that file's own unchanged
    expiry, and a human's `grant_revoke` would hold only until the next re-fire
    (#1949). So the dedupe reads every row for the pair that is still inside its
    expiry — revocation included — and a revoked one of those suppresses the
    re-mint unless the file now declares a strictly later `expires_at`, which is
    a fresh, visible act of approval and the only way back — and that revival
    is logged as loudly as the decline, naming both grant ids (#2023). A row past its
    expiry covers nothing, revoked or not: that is what keeps expiry and
    revocation distinguishable in both directions, and what leaves a nightly
    re-armable without deleting a row.

    Quota (#1946 ruling, #2021): an omitted `quota:` is minted as `None` —
    unbounded until expiry — and is deliberately not given `grant_create`'s
    one-action default, because a spent row still covers its pair here. That
    same fact is the hazard for a *declared* quota: once spent, the row
    suppresses every re-mint until it expires, whatever the file is edited to
    say. That case mints 0 and warns, naming the row and the route that works
    (`spent_frontmatter_remedy`).

    It also withdraws (#2313): after the mint loop, a live row this file minted
    whose (`tool_pattern`, `arg_predicate`) the call's specs no longer contain
    is revoked, one loud line per row. A `grants:` block is the only place this
    authority is written down, so a row that outlives its declaration is a
    licence with no author — and `grants: []`, or no block at all, is the file
    saying it wants none. Idempotence holds in that direction too: a second
    sync with nothing declared revokes nothing twice, and a row the specs still
    declare is left alone in any state.
    """
    specs, errors = validate_task_grants(grants)
    if errors:
        raise GrantError("; ".join(errors))
    at = _utc(now or _now())
    minted = 0
    for spec in specs:
        expiry = spec["expires_at"]
        if expiry is None or expiry <= at:
            logger.warning(
                "[grants] task #%s declares a grant for '%s' that is not live "
                "at %s; not materialized — the task runs without it",
                task_id, spec["tool"], _iso(at))
            continue
        # Rows for this pair that are still inside their expiry, revocation
        # included — `candidates()` rather than `live()`, because the whole
        # point of #1949 is that the withdrawn row is the one `live()` cannot
        # see. Lexicographic expiry compares are the store's own convention:
        # every expiry is written through `_iso`, so UTC isoformat sorts as
        # written, which is exactly what `live()`'s `expires_at > ?` relies on.
        at_iso = _iso(at)
        unexpired = [
            r for r in store.candidates(scope=scope, tool=spec["tool"], now=at)
            if (r["arg_predicate"] or "") == spec["predicate"]
            and str(r["expires_at"]) > at_iso]
        covering = [r for r in unexpired if not r["revoked_at"]]
        if covering:
            # #2021: a covering row that is spent still covers, so a re-sync
            # mints nothing and the task runs denied for the rest of that row's
            # expiry. That is the ruling, not an open question, and the reason
            # is this function's own contract: it is idempotent and never
            # renewing, so a nightly must not replenish its own authority by
            # running. A task file is a vault path a turn can write (#2023),
            # and re-minting a spent row would turn a declared bounded `quota:`
            # into exactly the standing licence #1946 refused. Until #2021 this
            # was the one branch here that said nothing about the spent row, so
            # the warning below is the only change; the route back out is the
            # one it prints (`spent_frontmatter_remedy`) — a human runs
            # grant_revoke(grant_id=<that row>), sets the entry's
            # `expires_at:` later than the row's with the `quota:` wanted, and
            # the next run mints the fresh row.
            spent = [r for r in covering if r["quota"] is not None
                     and (r["consumed"] or 0) >= r["quota"]]
            if len(spent) == len(covering):
                row = max(spent, key=lambda r: str(r["expires_at"]))
                logger.warning(
                    "[grants] task #%s declares a grant for '%s' that is "
                    "covered only by a spent row: grant #%s for scope '%s' is "
                    "over quota (%s/%s), so nothing is minted and the task "
                    "runs without it. %s Do not mint a duplicate to stand in "
                    "for the declared one.",
                    task_id, spec["tool"], row["id"], scope,
                    row["consumed"] or 0, row["quota"],
                    spent_frontmatter_remedy(row)
                    if str(row.get("minted_by") or "").startswith(
                        FRONTMATTER_MINTER)
                    else f"Grant #{row['id']} was minted by "
                         f"{row.get('minted_by')!r}, not by this file; it "
                         f"covers the pair until {row['expires_at']}, and "
                         f"grant_revoke(grant_id={row['id']}) plus an "
                         f"`expires_at:` later than that in the task's file "
                         f"is what lets the declared grant mint.")
            continue
        withdrawn = [r for r in unexpired if r["revoked_at"]]
        blocking = max(withdrawn, key=lambda r: str(r["expires_at"]),
                       default=None)
        if blocking is not None and str(blocking["expires_at"]) >= _iso(expiry):
            logger.warning(
                "[grants] task #%s declares a grant for '%s' that is not "
                "materialized: grant #%s for scope '%s' was revoked at %s and "
                "runs to %s, at or after the declared %s — a revocation is not "
                "renewed by re-running the task, so the task runs without it. "
                "Restore it by editing the file's expires_at past %s or by an "
                "explicit grant_create.",
                task_id, spec["tool"], blocking["id"], scope,
                blocking["revoked_at"], blocking["expires_at"], _iso(expiry),
                blocking["expires_at"])
            continue
        row = store.mint(scope=scope, tool_pattern=spec["tool"],
                         arg_predicate=spec["predicate"], quota=spec["quota"],
                         issued_by=spec["issued_by"], expires_at=expiry,
                         note=spec["note"] or f"autonomy task #{task_id}",
                         minted_by=f"frontmatter:{task_id}", now=at)
        # #2023: reaching here with a `blocking` row means this mint supersedes
        # a human's revocation, on the strength of a later `expires_at` in the
        # task file. The decline above is loud; the revival was silent, and a
        # task file is a vault path a turn can write, so a silent revival reads
        # in the log exactly like a self-approval. Said once, after the mint,
        # so both grant ids are in the line. An expired-unrevoked re-arm has no
        # `blocking` row and stays quiet: expiry is not revocation.
        if blocking is not None:
            logger.warning(
                "[grants] task #%s minted grant #%s for '%s' in scope '%s' over "
                "a revocation: grant #%s was revoked at %s and ran to %s; the "
                "file now declares the later %s, which supersedes it. If that "
                "edit was not a human's, revoke grant #%s.",
                task_id, row["id"], spec["tool"], scope, blocking["id"],
                blocking["revoked_at"], blocking["expires_at"], _iso(expiry),
                row["id"])
        # #1834: the frontmatter path is where nobody is standing there. A task
        # that declares a broad `grants:` entry while a bounded row for the same
        # pair is live has just written a row that changes nothing — the
        # predicate governs the pair — and the `not live` warning above is the
        # only other thing this function ever says. Same sentence the mint echo
        # says, on this logger, so it reaches server.err with the task id.
        warn = shadow_warning_for(store, scope=scope,
                                  tool_pattern=spec["tool"], now=at)
        if warn:
            logger.warning("[grants] task #%s minted grant #%s for '%s' under a "
                           "standing shadow: %s", task_id, row["id"],
                           spec["tool"], warn)
        minted += 1
    # ── withdrawal: a pair the file stopped declaring loses its row (#2313) ──
    #
    # Everything above mints, and until now nothing here ever took a row back, so
    # deleting a `grants:` block left the row it had minted live to its own
    # expiry. That is measured, not hypothetical: the block #724 clause 4 put in
    # `40-nightly-reflection-config.md` was deleted for #2093 (vault `420a60b5`),
    # and `authority_grants` id 1 — scope `autonomy-task:40`, tool
    # `autonomy_write_task`, `quota NULL`, expiring 2026-12-31, `minted_by
    # frontmatter:40` — went on answering `check_grants` for
    # `{"id": 68, "status": "up_next"}`: the re-arm of the task Alan's 2026-09-17
    # ruling keeps parked. A declaration is a human act; withdrawing it is the
    # same act pointing the other way, and a mint that outlives its declaration is
    # authority nobody is standing behind.
    #
    # Three things this pass must not do:
    #   * Match `minted_by` by prefix. The key is EQUALITY with
    #     `f"{FRONTMATTER_MINTER}{task_id}"` — `frontmatter:4` is a prefix of
    #     `frontmatter:40`, so `startswith(FRONTMATTER_MINTER)` would let task 4's
    #     run withdraw task 40's row.
    #   * Touch anyone else's row. A human's `grant_create` writes
    #     `minted_by='human'` and a worker identity is refused at mint time;
    #     neither is this file's to take back, whatever its scope and tool.
    #   * Spend a row the file still stands behind. The comparison is the pair
    #     this function mints on — (`tool_pattern`, `arg_predicate`) — and a
    #     declared pair is skipped whatever state its row is in, which is what
    #     leaves #2021's spent-row ruling and #1949's covering-row dedupe exactly
    #     as the tests above pin them.
    #
    # `store.live()` rather than `candidates()`: an expired row is not withdrawn
    # because expiry is not revocation — the same distinction the dedupe reads, and
    # revoking an expired row would hand #1949's decline rule a revoked row where
    # the truth is a finished one. And this whole block sits BELOW the `errors`
    # raise, so a `grants:` block the loader could not read costs no row: that path
    # already refuses the run, and withdrawing from a block it could not parse
    # would spend the human's authority on a parse error.
    declared = {(s["tool"], s["predicate"]) for s in specs}
    minter = f"{FRONTMATTER_MINTER}{task_id}"
    for row in store.live(scope=scope, now=at):
        if str(row.get("minted_by") or "") != minter:
            continue
        if (str(row["tool_pattern"]),
                str(row.get("arg_predicate") or "")) in declared:
            continue
        if store.revoke(row["id"], now=at):
            logger.warning(
                "[grants] task #%s WITHDREW grant #%s for '%s' in scope '%s': "
                "its `grants:` block no longer declares that pair, so the row "
                "the block minted is revoked (it ran to %s). This is the file "
                "withdrawing its own authority, not a human's grant_revoke. To "
                "restore it, re-add the entry with an `expires_at:` LATER than "
                "%s — the same or an earlier one is declined by the rule that a "
                "revocation is not renewed by re-running the task — or have a "
                "human `grant_create` it.",
                task_id, row["id"], row["tool_pattern"], scope,
                row["expires_at"], row["expires_at"])
    return minted


# ─────────── the first arm: the one dispatch move a file lane may land (#3464) ───────────
#
# Everything above this line refuses a dispatch-field move, and for the file lanes that
# meant NO dispatch move at all: a round could build a scheduled series end to end — write
# the task file with its `skill_name`, its window and `status: draft` — and could never
# start it. `vault_round.py`'s create branch still says so out loud ("create it `status:
# draft` and let a human, or a granted call, arm it"), and that call never came: eight
# items (#2219→#96, #2586→#97, #2897→#98, #2797→#99, #2865→#101, #3308, #3458, #3464)
# existed to make a one-line status edit, and every arm that happened was an attended
# commit — one of them (`~/obsidian` a01fa34f) landed as "unattributed dirty state".
#
# The exception is deliberately the narrowest thing that is still useful: the FIRST arm of
# a task that has never run and has never been parked on purpose. It cannot start anything
# twice (a task with a run record is refused), it cannot un-park anything (a file that
# declares a park — including the OLD bytes, so the same write cannot delete the ruling and
# arm over it — is refused), and it cannot re-arm or park anything (`up_next -> draft` and
# every other status move are not this shape). Re-arm and downgrade keep going through a
# human or a granted call exactly as they do today, and the CREATE branch is untouched on
# purpose: on a create both guards below are vacuously true, which is why
# `create_arms_a_task` exists (`vault` commit e66bc6e1 records it refusing 101's own create).
#: The task files this rule can speak about: `autonomy/<numeric id>-<slug>.md`, written
#: vault-relative (`autonomy/100-eval-instrument-index-daily.md`) or absolute. The `autonomy`
#: segment is required, so a `backlog/<n>-*.md` item — whose basename has the same
#: `<digits>-<slug>` shape and whose `status` is a different field read by different code —
#: can never reach the True side from this pattern.
_AUTONOMY_TASK_PATH = re.compile(r"(?:^|/)autonomy/(\d+)-[^/]+\.md$")


def autonomy_runs_root() -> Path:
    """`${LLOYD_DATA:-~/lloyd-data}/autonomy-runs`, resolved PER CALL.

    The same rule the sweeper that deletes these records uses
    (`scripts/groundskeeper/retention-sweep.py`) and the one
    `scripts/skill_run_citation.autonomy_runs_dir` documents, restated here without an
    import across a scripts/ boundary for the reason that module itself gives.

    Per call is the whole point. `app.paths.AUTONOMY_RUNS_DIR` is a module constant frozen
    at import, and `app.paths.DATA_ROOT` resolves a worktree's data root by TREE, not by
    `LLOYD_DATA` — so a predicate reading either would answer about a directory no test can
    build and no test could see it change. Honouring the variable is what makes both sides
    of the runs-dir rule testable, which is what `autonomy_runs_dir`'s own docstring calls
    "what makes the branch testable at all".
    """
    env = os.environ.get("LLOYD_DATA")
    root = Path(env) if env else Path.home() / "lloyd-data"
    return root / "autonomy-runs"


def _run_record_ids() -> set[str] | None:
    """Task ids that have a run-record directory, or None when that cannot be answered.

    A run-record directory is the account of a dispatch that a vault sweep cannot undo
    (`app/autonomy.py`'s own note on the gitignored `autonomy-runs/` tree, #1296), which is
    why this measures "has it run" and the task's `last_run:` front matter does not: that
    field is vault bytes, and a reverted commit can put it back or clear it. An id with no
    directory has never dispatched.

    A MISSING root is an empty set — a box where nothing has ever run has no runs, and
    refusing there would deny the first arm forever. An UNREADABLE one is None, and None is
    a refusal: a rail that cannot see whether a task has run before cannot call this the
    FIRST arm. `FileNotFoundError` from `scandir` is the missing root; `NotADirectoryError`
    and anything else the OS objects to are the unreadable case.
    """
    root = autonomy_runs_root()
    try:
        return {entry.name for entry in os.scandir(root) if entry.is_dir()}
    except FileNotFoundError:
        return set()
    except OSError:
        return None


def first_arm_allowed(path: Any, old_fm: dict | None, new_fm: dict | None,
                      now: dt.datetime | None = None) -> bool:
    """Whether a FILE LANE may land `status: draft` -> `up_next` as the task's first arm.

    True only when all of these hold, and every lane asks this one helper rather than
    restating any part of it:

    * `path` is an `autonomy/<id>-*.md` task file (`_AUTONOMY_TASK_PATH`);
    * both front-matter maps are readable — None on either side is a rail that cannot see
      the values it protects, so it is False, exactly as the lanes already treat it;
    * the ONLY dispatch-affecting move `schedule_value_moves` reports is `status`, and it
      goes `draft` -> `up_next` by spelling. A file with no `status:` at all is not this
      shape (absent -> `up_next` is arming something whose draft state nobody wrote), and a
      move that also carries `frequency`/`preferred_hours`/`skill_name`/`depends_on`/
      `auto_advance`/`scheduled_at` is refused as a cadence move, not split into the half
      this helper would allow;
    * neither side declares a park, judged by `app.autonomy.parked_declaration` — the rule
      that already says a missing key and `parked: false` are NOT a park while a reason
      string or `parked: true` IS. Reading the OLD bytes too is what stops one write from
      deleting `parked: <#68's ruling>` and arming over it;
    * no `<runs-root>/<id>/` directory exists (`_run_record_ids`), so this is the task's
      first dispatch and not a restart of one that already has a history.

    `now` is not part of any condition — no rule here reads the clock. It is accepted
    because the arms this helper authorises were historically unattributed (`~/obsidian`
    a01fa34f is one), so the True side stamps the event it is permitting, and a caller
    holding a clock is believed rather than re-clocked.

    False means "this lane refuses it as it always did": the caller keeps its own refusal
    wording, which names the field, the values and the #724 rail.
    """
    match = _AUTONOMY_TASK_PATH.search(str(path or ""))
    if match is None or old_fm is None or new_fm is None:
        return False
    if [field for field, _, _ in schedule_value_moves(old_fm, new_fm)] != ["status"]:
        return False
    if str(old_fm.get("status") or "").strip() != "draft":
        return False
    if str(new_fm.get("status") or "").strip() != DISPATCHING_STATUS:
        return False
    try:
        from app.autonomy import parked_declaration
    except Exception:  # noqa: BLE001 — a predicate that cannot ask is not a pass
        return False
    if parked_declaration(old_fm) or parked_declaration(new_fm):
        return False
    run_ids = _run_record_ids()
    if run_ids is None:
        return False
    task_id = match.group(1)
    if task_id in run_ids:
        return False
    logger.info(
        "[schedule-rail] #3464 first arm of autonomy task %s allowed on %s at %s: never "
        "run, no park declared, and the only dispatch move is status draft -> up_next",
        task_id, path, (now or dt.datetime.now(dt.timezone.utc)).isoformat())
    return True


#: The three front-matter fields a run stamps when it COMPLETES (`app/autonomy.py` writes
#: all three in one `_update_task_field` breath, beside the re-arm), and so the only
#: evidence that a task note's `status` reading `in_progress` at HEAD and `up_next` in the
#: working tree is the ENGINE finishing a job rather than a round arming one. `next_run` is
#: deliberately NOT here: `_next_run_after` derives it from `last_run`, so it moves whenever
#: anything else does and proves nothing on its own. This set belongs to this predicate and
#: is not `scripts/automod/vault_round.py:RUN_STAMP_FIELDS` (a 4-tuple, `next_run` included,
#: serving the REVERT-preserve path): `app` never imports `scripts`, and the two reads answer
#: different questions — one asks "may a reverted file keep a newer stamp", the other asks
#: "did a run complete between HEAD and this write".
ENGINE_COMPLETION_STAMPS: tuple[str, ...] = ("last_run", "last_attempt", "updated")

#: The status the engine puts on a task file while its job is in flight, and the only HEAD
#: value this rail reads as "a run was happening" — never as an intent somebody typed. It is
#: in `app/autonomy.py:RUNNABLE_STATUSES` for dependency lookups and `recover_stuck_tasks`
#: resets one left past `timeout_seconds`, so the engine both writes and repairs it.
RUNNING_STATUS = "in_progress"

#: Fields whose movement means the write is NOT purely an engine completion: the dispatch
#: set minus `status` itself, plus `model`, which `SCHEDULE_STATE_FIELDS` deliberately
#: excludes (a model change alters how a run behaves once dispatched, not whether it
#: dispatches) but which no completion ever writes — the fleet re-arms with its model
#: unchanged, so a moved `model` beside a re-arm is a round editing the task.
COMPLETION_BARRED_FIELDS = frozenset(
    (SCHEDULE_STATE_FIELDS - {"status"}) | {"model"})


def _completion_stamp_advanced(old_value: Any, new_value: Any) -> bool:
    """True only when `new_value` is a stamp PROVED strictly later than `old_value`'s.

    Total, and it never assumes a timezone: a naive value stays naive and an aware one is
    not ordered against it, which is the same rule the land route applies to the stamps it
    PRESERVES across a refusal (`scripts/automod/vault_round.py::_stamp_advanced`, #2437) —
    clocking a writer's timezone-less stamp as UTC is exactly how a stale value would be
    read as an advanced one. A field missing on either side, or spelled so it cannot parse,
    gives no proof either. Not sharing that function is the layering rule, not an accident:
    `app` imports no `scripts`.
    """
    def instant(value: Any) -> "dt.datetime | None":
        if isinstance(value, dt.datetime):
            return value
        if not isinstance(value, str):
            return None
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return dt.datetime.fromisoformat(text)
        except ValueError:
            return None

    old, new = instant(old_value), instant(new_value)
    if old is None or new is None:
        return False
    try:
        return new > old
    except TypeError:  # naive beside timezone-aware: no order, so no proof
        return False


def engine_completion_allowed(path: Any, old_fm: dict | None,
                              new_fm: dict | None) -> bool:
    """Whether a FILE LANE may land `status: in_progress` -> `up_next` as the ENGINE's re-arm.

    The #2190 rail holds every dispatch-affecting field against a round on the HEAD
    baseline, and one of them is a lie: `app/autonomy.py` sets `RUNNING_STATUS` when a job
    starts and re-arms it to `DISPATCHING_STATUS` when the job COMPLETES. So a task that
    commits the vault during its own run (the data pipeline does, six times a day) leaves
    HEAD holding a mid-run `in_progress`, and for the whole gap until the next run nothing
    can be landed on that note at all — #4692, measured twice on 2026-11-29 on
    `autonomy/24-data-pipeline.md` and `autonomy/79-retention-sweep.md`. The exemption is
    narrow because the value pair is not self-proving; what proves it is the stamps.

    True only when all of these hold, and every lane asks this one helper rather than
    restating any part of it:

    * `path` is an `autonomy/<id>-*.md` task file, and both front-matter maps are readable
      — a rail that cannot see the values it protects refuses, as the lanes already treat
      a `None` map;
    * the ONLY dispatch-affecting move `schedule_value_moves` reports is `status`, and it
      goes `in_progress` -> `up_next` by spelling. Anything else in that list — a
      `frequency`, `scheduled_at`, `depends_on`, `auto_advance`, `skill_name` or
      `preferred_hours` move riding along — refuses the whole write, exactly as
      `first_arm_allowed` refuses a cadence move;
    * nothing in `COMPLETION_BARRED_FIELDS` moved either, which is how a `model` change
      beside a re-arm is refused even though `model` is not a dispatch field and so never
      appears in the list above;
    * at least one of `ENGINE_COMPLETION_STAMPS` is PROVED strictly later in `new_fm` than
      in `old_fm` (`_completion_stamp_advanced`). Equal or earlier, missing, unparseable or
      naive-beside-aware are no evidence, and no evidence is a refusal.

    A round can add a field to a task note in the run that completed it, and cannot arm
    anything with this: `status` is the one key whose working-tree value here is already the
    value the scheduler dispatches from, which is what the guard's own docstring means by
    "landing the file with that value unchanged moves nothing and passes" — while
    `_restore_run_stamps` on the same route already treats that HEAD -> tree movement of the
    engine's stamps as drift to PRESERVE. `parked:` is not a condition, because a park stops
    a dispatch whatever the status says and `parked` is not a field a completion writes.

    False means "this lane refuses it as it always did", with the caller's own wording.
    """
    if _AUTONOMY_TASK_PATH.search(str(path or "")) is None:
        return False
    if old_fm is None or new_fm is None:
        return False
    if [field for field, _, _ in schedule_value_moves(old_fm, new_fm)] != ["status"]:
        return False
    if str(old_fm.get("status") or "").strip() != RUNNING_STATUS:
        return False
    if str(new_fm.get("status") or "").strip() != DISPATCHING_STATUS:
        return False
    for field in sorted(COMPLETION_BARRED_FIELDS):
        if not same_schedule_value(old_fm.get(field), new_fm.get(field)):
            return False
    advanced = [field for field in ENGINE_COMPLETION_STAMPS
                if _completion_stamp_advanced(old_fm.get(field), new_fm.get(field))]
    if not advanced:
        return False
    logger.info(
        "[schedule-rail] #4692 engine completion re-arm of autonomy task %s allowed on %s: "
        "the only dispatch move is status %s -> %s and %s advanced past HEAD's stamp, so "
        "this is a run that finished after the last commit, not a round arming a task",
        _AUTONOMY_TASK_PATH.search(str(path)).group(1), path, RUNNING_STATUS,
        DISPATCHING_STATUS, "/".join(advanced))
    return True


# ---------------------------------------------------------------------------
# #4048 — the action-class arm (`app/harness/action_outcomes.py`)
# ---------------------------------------------------------------------------


def _class_arm_armed() -> bool:
    """#4048's switch, read per call so an edit to config is not cached past a
    restart; False on any failure. Function-local import, as `_apply_grant_ddl`."""
    from app.harness.action_outcomes import class_arm_armed
    return class_arm_armed()


def _class_arm_reaches(tool_name: Any) -> bool:
    """Would an armed class arm answer this tool? Only the hook's own tier-1
    short-circuit asks, so that it does not return before `check_grants` can.
    Disarmed it is False for every tool, which keeps the short-circuit as it was."""
    if not _class_arm_armed():
        return False
    from app.harness.action_outcomes import class_for_tool
    return class_for_tool(normalize_tool_name(tool_name)) is not None


def _decide_action_class(store: GrantStore, *, scope: str, tool: str,
                         at: dt.datetime, record: bool) -> Decision | None:
    """The class arm (#4048): a probation Decision for a class's terminal tool,
    or None to fall through to the rest of the check unchanged.

    A store that cannot be read raises like `store.live` does, so the hook
    denies — an armed arm with no readable evidence has no track record."""
    from app.harness import action_outcomes as AO
    if AO.class_for_tool(tool) is None:
        return None
    try:
        standing = AO.withheld(store, tool=tool, now=at)
    except Exception as exc:
        raise GrantError(f"action-outcome store unreadable "
                         f"({exc.__class__.__name__}: {exc})")
    if standing is None:
        return None
    reason = AO.denial_reason(standing, tool=tool, scope=scope)
    if record:
        store.record_dispatch(scope=scope, tool=tool, decision="deny",
                              reason=reason, now=at)
    logger.warning("[grants] withheld tool=%s scope=%s class=%s — %s", tool, scope,
                   standing.action_class, standing.why)
    return Decision(False, None, reason)
