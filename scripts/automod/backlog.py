"""Treat a backlog item as a hypothesis, not an instruction.

The Lloyd backlog holds 50-odd open items going back to February. Many were
written against a system that has since changed: the bug was fixed, the module
was rewritten, the upstream issue closed, the approach was superseded. Acting
on those blind produces the worst possible outcome — a confident, tested,
gated change that solves a problem nobody has.

So nothing here implements anything until the item's *premise* has been
re-checked against the system as it is today. Four verdicts:

  confirmed     the premise still holds; there is real work here
  already_done  the premise held once and something has since fixed it
  stale         the premise no longer describes this system
  unverifiable  the item states no claim that can be checked

**`stale` and `already_done` are successes.** For a backlog this age, retiring
items with evidence is worth more than implementing them, and it is the
outcome most items should reach. A pipeline that "succeeds" only by writing
code will quietly convert a stale backlog into a pile of unnecessary changes.

The premise check does double duty. When it confirms a problem, that same
check becomes the acceptance test: after the fix lands it must now fail to
reproduce. An item whose premise cannot be turned into a check is not ready to
be implemented automatically — that is what `unverifiable` means, and it is a
request for a human to sharpen the item, not a failure.
"""

from __future__ import annotations

import json
import logging
import time
import re
import threading
from dataclasses import dataclass, field, replace as _dc_replace
from datetime import datetime, timezone
from pathlib import Path

import yaml

# `app/kg_store.py:48` shape; the reason and the 15.1x measurement are written
# out at `app/routers/dashboard.py`. `_split_frontmatter` is the hot one of the
# three readers: `all_items`, `load_item` and every save path funnel through it,
# and `board_health` walks the whole board with it. `yaml.safe_load` names the
# pure-Python `SafeLoader` in its own signature, so the swap has to happen at
# the call site — `tests/test_dashboard_yaml_loader.py` proves it by counting
# loader constructions, not by reading this attribute.
try:  # ~15x faster than the pure-Python loader; all input is our own files
    from yaml import CSafeLoader as _YamlLoader  # type: ignore
except ImportError:  # pragma: no cover
    from yaml import SafeLoader as _YamlLoader  # type: ignore

from app.backlog_boards import DEFAULT_BOARD, check_board
from app.backlog_move import now_stamp, utc_instant
from app.backlog_status import (
    CLOSED_ALIASES,
    CLOSED_STATUSES,
    OPEN_STATUSES,
    PIPELINE_STATUSES,
    canonical_status,
    is_off_vocabulary,
)
from app.backlog_move import record_status_move
from app.backlog_tags import BLOCKER_TAG, NEEDS_HUMAN_TAG, is_spawn_tag, new_task_tags, normalize_tags
# Standard-library-only by design (see its docstring): this module is the light
# one the automod CLI loads, so the shared fence rule must not drag in `mcp`.
# `app.backlog_write` and `app.atomic_io` hold to the same rule (#3036).
from app import backlog_write as BW, frontmatter as FM
from app.atomic_io import commit_lock
from app.data_root import PRODUCTION_DATA_ROOT, PRODUCTION_VAULT, vault_root

BACKLOG_DIR = vault_root() / "backlog"

# The module had no logger, which is why a writer that refused a file left no
# trace of why: `False` from `update_frontmatter` was indistinguishable from
# `False` meaning "nothing to change" (#1020). Every refusal below names the
# file here.
logger = logging.getLogger(__name__)

# Tags `backlog_write_task` puts on items this loop files for itself —
# `spawned-by-triage` from a verdict turn, `spawned-by-autocode` from an
# implement round. They are how a self-filed item is told from a human one,
# and `draft` alone cannot do it: that is the status of half the board.
# Both spellings: ~100 items on the board carry the pre-rename tag, and
# quarantine that stopped recognising them would re-admit every one of them
# to the triage pool at once. New items get the new tag.
# Two renames of the implement source (selfmod → autoimplement on 2026-09-09,
# autoimplement → autocode the same day) left their tags on the board. Read all
# three; write the newest. Quarantine that stopped recognising an old tag would
# re-admit every item carrying it to the triage pool at once.
SPAWN_TAGS = frozenset({"spawned-by-triage", "spawned-by-autocode",
                        "spawned-by-autoimplement", "spawned-by-selfmod"})

# The architecture reviewer (`workers/sources/arch_review.py`) files findings
# the same way, and they are loop output by every measure that matters for the
# board's size — so expiry bounds them and the scorecard gauge counts them.
# They are NOT quarantined, and that asymmetry is the point of keeping two
# names rather than widening one.
REVIEW_SPAWN_TAGS = frozenset({"spawned-by-review"})

# The YouTube channel digest (`workers/sources/youtube_digest.py`) files its
# evaluations tagged `youtube-eval` and no `spawned-by-*` tag, so until
# 2026-09-14 they read as a human's items: never quarantined, never expired,
# never merged at write time. A one-day backfill filed 125 in the week to
# 09-14 and 101 were still open. Alan's ruling that day: they are loop output.
# Quarantined as well as expired — a confirmed eval item becomes
# `confirmed-held`, which expiry exempts, so bounding only expiry would leave
# the pass free to confirm them into a pile nothing drains. Kill switch
# `workers.sources.youtube-digest.loop_spawned` (see `eval_items_loop_spawned`).
EVAL_SPAWN_TAGS = frozenset({"youtube-eval"})

# Three readers, three different rules, and they disagree on purpose:
#
#   merge at write time   `spawned-by-` prefix   (agent_mcp/backlog.py)
#                         + `youtube-eval`
#   quarantine            quarantine_tags()      (is_quarantined, below)
#   expiry and the gauge  LOOP_SPAWN_TAGS        (this union)
#                         + the `spawned-by-` prefix
#
# Quarantine asks "can this item answer the staleness question?" — an item
# triage filed from a check it just ran cannot, by construction, and neither
# can an evaluation written against today's profile of the system. A review
# finding can: it describes the tree as of one commit a month ago, and single
# triage is exactly the pass that should decide whether it still holds. Expiry
# asks the other question — "did anything ever pick this up?" — and the answer
# is no for all three, so the bound applies to all three. Both unions are the
# shape with the eval switch on; readers go through `quarantine_tags()` and
# `loop_spawn_tags()`, which honour it.
#
# The prefix belongs to the expiry/gauge rule and not to quarantine, and the
# asymmetry is the point: `backlog_write_task` stamps `spawned-by-<whatever the
# session was>`, so the exact set here was only ever the subset of mints someone
# thought of in advance. Measured through the production loader on 2026-09-17,
# 43 of 412 open loop-tagged items were rejected by the enumeration — 23
# distinct minters — and the scorecard gauge read 369 against a true 412, a 10 %
# undercount of the loop's own output. #1160 was among them, which is why every
# triage of it was told "a human's item, or a writer outside the loop".
# Quarantine stays exact on purpose: widening it would hold out of single-item
# triage every `spawned-by-review` item whose comment says it should be
# re-checked, and would re-admit nothing the enumeration had already held.
LOOP_SPAWN_TAGS = SPAWN_TAGS | REVIEW_SPAWN_TAGS | EVAL_SPAWN_TAGS
# (Quarantine has no exact-set constant: its one reader is `quarantine_tags()`.)


def eval_items_loop_spawned() -> bool:
    """`workers.sources.youtube-digest.loop_spawned`, default on. Lazy, and
    fail-open to the ruling, so the automod CLI does not need a config."""
    try:
        from app.config import CONFIG
        cfg = (((CONFIG or {}).get("workers") or {}).get("sources") or {}).get("youtube-digest") or {}
        return bool(cfg.get("loop_spawned", True))
    except Exception:  # noqa: BLE001
        return True


def quarantine_tags() -> frozenset[str]:
    """The tags that hold an item out of single-item triage, right now."""
    return SPAWN_TAGS | (EVAL_SPAWN_TAGS if eval_items_loop_spawned() else frozenset())


def loop_spawn_tags() -> frozenset[str]:
    """The *enumerated* tags expiry bounds and the scorecard gauge counts, right
    now — the exact half of the rule. A mint named after its own session is loop
    output too, so nothing asks this directly: go through `loop_spawn_tag()`,
    which adds the `spawned-by-` prefix this returns alongside.
    """
    return (SPAWN_TAGS | REVIEW_SPAWN_TAGS
            | (EVAL_SPAWN_TAGS if eval_items_loop_spawned() else frozenset()))


def loop_spawn_tag(tags) -> str:
    """Which tag says a loop session wrote this item — or "" if none does.

    The one test for "is this the board's own output?", used by expiry, by the
    scorecard's open self-spawned gauge, and by `board_health`. It answers in
    two ways, because the board is written two ways: an exact hit on the
    enumerated set (which is also how the `youtube-eval` kill switch
    `workers.sources.youtube-digest.loop_spawned` takes effect), or the
    `spawned-by-` prefix that `backlog_write_task` actually stamps — the same
    test the writer applies when it decides a create may be merged into an
    existing item (`app.backlog_tags.is_spawn_tag`). Before that second half
    existed, a mint named after its own session (`spawned-by-task-24`,
    `spawned-by-data-pipeline`, 23 distinct ones on the board on 2026-09-17) was
    merged at write as loop output and read as a human's item ever after, so it
    was neither bounded by expiry nor counted by the gauge (#1160).

    Returns the tag rather than a bool so the expiry ledger row can name which
    minter produced the item it closed.
    """
    spawn_tags = loop_spawn_tags()
    for tag in tags:
        if tag in spawn_tags or is_spawn_tag(tag):
            return tag
    return ""

# How long a self-filed draft may sit untouched before `expire_stale_spawns`
# closes it. The constant is the fallback; the live value is
# `spawn_expiry_days()`, which reads
# `workers.sources.autocode.expire_spawns_after_days`. Every reader — expiry,
# autotriage's skip summary, the scorecard gauge — goes through that function,
# or `over_bound` reports against one bound while expiry runs at another.
# Expiry had never fired by 2026-09-13: the oldest self-spawn was six days old
# against a 30-day bound while 400 open self-spawned items accrued.
SPAWN_EXPIRY_DAYS = 30
# (`SPAWN_TRIAGE_MIN_AGE_DAYS`, the pre-knob alias of this number from when it
# was a quarantine age, is gone since 2026-11-22: nothing read it. The reader
# is `spawn_expiry_days()`.)


def spawn_expiry_days() -> int:
    """The expiry bound in days: config over `SPAWN_EXPIRY_DAYS`. Lazy, and
    fail-open to the constant, so the automod CLI does not need a config."""
    try:
        from app.config import CONFIG
        cfg = (((CONFIG or {}).get("workers") or {}).get("sources") or {}).get("autocode") or {}
        v = int(cfg.get("expire_spawns_after_days") or 0)
        return v if v > 0 else SPAWN_EXPIRY_DAYS
    except Exception:  # noqa: BLE001
        return SPAWN_EXPIRY_DAYS

# Only Lloyd's own board. The backlog is shared: of 52 open items, 3 are Alfie
# (robot firmware) and 1 is on an Architecture board. Those are legitimately
# out of scope for a self-modification pass, and the `board` field says so for
# free — filtering here rather than spending an LLM turn per item to rediscover
# it. Verified against #38 "Alfie — Fix mecanum wheels behavior": triage burned
# a full turn to correctly conclude `not_code`, which the board already knew.
DEFAULT_BOARDS = (DEFAULT_BOARD,)

VERDICTS = ("confirmed", "already_done", "stale", "unverifiable", "not_code")

# Which part of the system a fix would touch. Decides the implementer's route:
# `code` and `frontend` go through a worktree round and the gate; `vault`
# goes through `vault_round` (validate → commit only those paths → revert on
# failure), because the vault is a live tree with no worktree; `mixed` does
# the vault half first. `external` is hardware, robots and third-party
# services — the only things `not_code` still means.
SURFACES = ("code", "frontend", "vault", "mixed", "external")

# An acceptance that opens with this is a contract only a human can execute:
# the fix needs a path the loop may never touch (config.yaml, data/**, .env*,
# pytest.ini, .gitignore, the frontend's build inputs; a comment-only
# config.yaml edit is landable, `spec.comment_only_change`). `select_confirmed`
# skips it rather than spending an implement round discovering it — which is
# exactly what #278 spent nine iterations on before web/src was allowed.
HUMAN_ONLY_PREFIX = "human-only:"

# Backtick and quote characters: the wrapper a markdown code span puts around
# the marker. The triage prompt renders the marker as a code span in its own
# instruction ("begin ACCEPTANCE with `human-only:` and name the path",
# `workers/sources/autotriage.py`), and the model copies the backticks. Two
# live rows arrived that way — #1376 and #1693, both recorded as
# "`human-only: …` (siblings)" — so the skip above never fired for them, and
# #1693 spent its one unattended attempt on a fix that is one shell command
# over runtime data. Only wrapper characters come off, never a word: an
# acceptance that reaches the marker after other leading text stays the
# round's contract (#1698).
HUMAN_ONLY_WRAPPERS = "\"'`\u2018\u2019\u201c\u201d"


# What the marker may say where it names no path. The prompt tells triage to
# "name the path" (`workers/sources/autotriage.py`), and a model that decides no
# path is needed still writes the prefix: #1881's row is
# `human-only: not required. Done when step-2a-ter-curation.md §1 and §5 …`, a
# vault-prose contract the loop can land, and #527's is `human-only: none. Done
# when …`. Reading the prefix alone parked both at `draft` with a `decide` owed
# entry reading "its contract needs a path the loop may not write: human-only:
# not required" (#1909). Compared against the value's HEAD segment only — see
# `_human_only_head` — so a contract that names a path anywhere in its first
# segment (`config.yaml`, `.gitignore`, `~/.cache/qmd/index.sqlite`) stays
# guarded. It used to say `~/lloyd-data/x.jsonl` here; #3027 removed that
# example because the loop's own runtime data root is NOT a guard — see
# `_RUNTIME_DATA_ROOTS`.
HUMAN_ONLY_NO_PATH = frozenset({
    "", "-", "\u2013", "\u2014", "none", "none required", "nothing",
    "nothing required", "no", "nope", "nil", "n/a", "na", "no path",
    "no path required", "no path needed", "no path named", "no guarded path",
    "no protected path", "not a path", "not a protected path", "not required",
    "not needed", "not applicable",
})

# Segment terminators: where the value's first claim ends. A value is written as
# "``<what is guarded> — <what is done when>``" or "``<no-path word>. Done when
# …``", so the head is what states the guard and the tail is the contract.
_HUMAN_ONLY_SEGMENTS = (". ", " \u2014 ", " - ", ": ", "; ", "\n")


def _human_only_head(acceptance) -> str | None:
    """The marker's value up to its first segment terminator, lowercased and
    stripped of wrappers and trailing punctuation — or None if the acceptance
    does not open with the marker at all. The wrapper tolerance of #1698 happens
    here, so every reader still agrees through `is_human_only`."""
    text = str(acceptance or "").strip().strip(HUMAN_ONLY_WRAPPERS).strip()
    low = text.lower()
    if not low.startswith(HUMAN_ONLY_PREFIX):
        return None
    value = low[len(HUMAN_ONLY_PREFIX):].strip()
    for sep in _HUMAN_ONLY_SEGMENTS:
        head, _, _rest = value.partition(sep)
        value = head
    return value.strip().strip(HUMAN_ONLY_WRAPPERS).strip().rstrip(" .:;\u2014-")


def is_human_only(acceptance) -> bool:
    """Does this acceptance open with the human-only marker *and name a guard*?

    Tolerates the markdown wrapping the prompt documents the marker in (see
    `HUMAN_ONLY_WRAPPERS`). Normalising here rather than at the call sites is
    what makes every reader agree: the dispatch skip in `select_confirmed`,
    the ledger's `human_only_ids`, `acceptance_clauses_of`' clause splitting,
    `record_verdict`'s parking decision and the autotriage hold-on gate all
    ask this one question (#1698).

    A marker whose value names no path is not a guard (#1909): it is triage
    answering "name the path" with "there is none", and treating it as one parks
    a landable item with a decision no one asked for. The false-False risk — a
    value whose head says `none` and whose tail then names a protected path — is
    the cheap direction: the gate's `check_scope` over `DENIED_GLOBS` is what
    actually stops those bytes landing (`architecture/authority-surfaces.md`
    §Human-only paths), and a round that runs into one reports it in
    `human_paths` and the owed entry is written then, authored instead of
    invented. The false-True risk is an item nothing ever comes back for.
    """
    head = _human_only_head(acceptance)
    if head is None or head in HUMAN_ONLY_NO_PATH:
        return False
    return _names_a_guard(acceptance)


# 2026-10-05, Alan: "empower automod to go with its own recommendations and not
# wait for me, unless there's something physical that i need to do." Fourteen
# days of ledger said where the waiting came from: 48 confirmed contracts opened
# with the marker, and the path they named was landable in most of them — 12
# named `scripts/automod/**` or a service unit, which `spec.py` calls PROTECTED
# ("Lloyd may edit these, but the change must additionally survive a live
# rollback drill") and never denied, and about half of the 22 naming
# `config.yaml` wanted a comment reworded, landable since 8098fa33. The marker
# was honoured on any path at all, so a wrong belief about a rail parked the
# item: #2205, #2211 and #2214 each read `human-only: scripts/automod/gate.py`
# while the fix sat finished on a branch. So the value is checked against the
# rail it cites. A guard stands only where the gate would really refuse the
# bytes, or where the head asks for hands.

#: Words that mean a person's hands, an account or money: `outside`, not a round.
_PHYSICAL_WORDS = re.compile(
    r"\b(sudo|hardware|usb|drive|plug|cable|secret|password|passphrase|credential|"
    r"api key|account|log ?in|oauth|purchase|pay|money|licen[cs]e)\b")

#: A path-shaped token in a marker's head: something with a slash, a dotfile, or
#: a bare name with an extension.
_PATH_TOKEN = re.compile(r"[~\w.*\-]*[/][\w.*/\-]*|\.[a-z]\w+(?:\.\w+)*|\b[\w\-]+\.[a-z]{1,5}\b",
                         re.IGNORECASE)

#: A dotted config key path written in prose: `harness.finalizer.max_tokens`,
#: `mcp_servers.lloyd-mcp.disabled_tools`, `knowledge_graph.write_gate`. Read out
#: of the head rather than out of `_PATH_TOKEN`, because that tokeniser's
#: `\.[a-z]\w+(?:\.\w+)*` alternative EATS THE LEADING DOT: over the head
#: `config.yaml (harness.finalizer.max_tokens raised)` it answers
#: `['config.yaml', '.finalizer.max_tokens']`, and the fragment it hands on is
#: what made a plain tunable look like a guard (#3391 clause 2). This one keeps
#: the path whole.
_CONFIG_KEY_PATH = re.compile(r"[A-Za-z_][\w\-]*(?:\.[A-Za-z_][\w\-]*)+")

#: A config key written as a bare identifier: `mcp_servers`, `api_key`. Only a
#: name carrying an UNDERSCORE counts, and that is a deliberate narrowing:
#: `CONFIG_DENIED_KEYS` also holds `models`, `model`, `subagents`, `server`,
#: `services` and `guardian`, which are ordinary English words, and bare-word
#: scanning the table would park the landable contracts `0e6d8af5` exists to
#: dispatch. The accepted cost, recorded because it is real: a head whose ONLY
#: fence is one of those prose words (`config.yaml (the model name is stale)`)
#: stays dispatchable and is caught by rung 0, not here.
_CONFIG_BARE_KEY = re.compile(r"[A-Za-z][\w]*_[\w]*")

#: Vault subtrees a vault round may not write, whatever the contract says: the
#: app's own state, and `autonomy/` because a task's dispatch fields are the #724
#: grant rail's (`vault_round.validate`).
_VAULT_GUARDED = (".obsidian/", ".git/", ".trash/", "autonomy/", "lloyd/soul.md")

#: The loop's own runtime data root, in the two spellings a triage row writes it
#: in. `app/data_root.py::PRODUCTION_DATA_ROOT` answers the absolute one whatever
#: `$HOME` or `$LLOYD_DATA` say, which is why deriving it is safe here.
#:
#: NOT a guard, for two reasons that pull opposite ways and therefore belong in
#: one comment:
#:
#:   * It is not a DENIAL rail, so naming it must not park a contract. Nothing
#:     refuses bytes there: `spec.DENIED_GLOBS` has no runtime-data entry, and
#:     `spec.normalize` returns None for any `/`-leading path, so `classify` never
#:     even sees one — `check_scope` is structurally blind to it, because a diff is
#:     repo-relative. Counting it as a guard parked #2983 and #3021, whose heads
#:     name nothing but `_pipeline/` paths under this root (#3027).
#:   * Nor is it a surface a round can WRITE. `worktree.py::HOME_LINK_SKIP`
#:     (`{"lloyd", "lloyd-data"}`) keeps the account's data root out of the round's
#:     symlink farm, and `round_data_root()` gives every rung that executes
#:     candidate code its own `<round>/home/lloyd-data` through `$LLOYD_DATA`. A
#:     clause ordering the round to EMIT a file there writes the throwaway copy and
#:     passes its own in-sandbox test.
#:
#: Together they mean a contract whose unlandable half is a RUN or an emit over
#: runtime data belongs under `HUMAN_CLAUSES`/`owed` — which is what #3023's
#: triage did at 13:25Z — and never in the acceptance head, where it would only
#: park the half a round really can land.
_RUNTIME_DATA_ROOTS = ("~/lloyd-data", str(PRODUCTION_DATA_ROOT).lower())


def _under_runtime_data_root(low: str) -> bool:
    """Whether an already-lowercased path token names the loop's runtime root.

    A token equal to the root counts, so `human-only: ~/lloyd-data` cannot slip
    past the trailing-slash form."""
    return any(low == root or low.startswith(root + "/") for root in _RUNTIME_DATA_ROOTS)


def _head_text(acceptance) -> str:
    """`_human_only_head`'s segment, in the acceptance's own case (paths are
    case-sensitive: `CLAUDE.md` is allowed and `claude.md` is unlisted)."""
    text = str(acceptance or "").strip().strip(HUMAN_ONLY_WRAPPERS).strip()
    value = text[len(HUMAN_ONLY_PREFIX):].strip()
    for sep in _HUMAN_ONLY_SEGMENTS:
        value = value.partition(sep)[0]
    return value


def _names_a_fenced_config_key(text: str) -> bool:
    """Would rung 0 refuse a VALUE change to the config key this text names?

    The two tests `spec.config_value_change` applies to every changed path, run
    over prose instead of a diff: a path under a `CONFIG_DENIED_KEYS` prefix (by
    `spec._config_denied_prefix`, which also covers the
    `workers.sources.<source>.<control leaf>` fence), or a `CONFIG_DENIED_LEAVES`
    leaf name — the latter judged on the last segment, exactly as rung 0 judges it.
    No key name is written here: the tables ARE the verdict, so a prefix added to
    `CONFIG_DENIED_KEYS` tomorrow is a guard here the same day, which is the
    property #3391 clause 4 pins.

    Detection is `_CONFIG_KEY_PATH` plus `_CONFIG_BARE_KEY`, so only a dotted path
    or an underscore-bearing identifier is ever put to the table — never a prose
    word, which is what keeps `config.yaml (the model name is stale)` in the pool
    even though `model` is itself a denied prefix.
    """
    from scripts.automod import spec

    def denied(path: str) -> bool:
        return (spec._config_denied_prefix(path) is not None
                or path.rsplit(".", 1)[-1] in spec.CONFIG_DENIED_LEAVES)

    return (any(denied(p) for p in _CONFIG_KEY_PATH.findall(text))
            or any(denied(w) for w in _CONFIG_BARE_KEY.findall(text)))


def _names_a_guard(acceptance) -> bool:
    """Would the gate refuse what this marker names, or does it ask for hands?

    Each path in the head is put to the rail that owns it: a repo path to
    `spec.classify` (allowed and protected both land — protected buys the drill),
    `config.yaml` to the content lanes `check_scope` runs at rung 0 (comment-only,
    and a value change outside `spec.CONFIG_DENIED_KEYS`), a vault path to the
    vault round. Anything else — a denied or unlisted path, a file outside the
    repo and the vault — is a guard. A head naming no path is a guard only when
    it names something physical: a decision is the loop's to make now.

    `config.yaml` is therefore judged BOTH ways, which is #3391. It used to be an
    unconditional skip, so the classifier had no representation of the 2026-10-05
    fence and could not see the residual `spec.py` states plainly — that
    `mcp_servers.*.disabled_tools` "is a denied prefix, and so stays exactly as
    unreachable as before". A head naming a key under `CONFIG_DENIED_KEYS` or a
    `CONFIG_DENIED_LEAVES` leaf now returns True through
    `_names_a_fenced_config_key`, and a head naming a tunable stays dispatchable
    because the TABLE answers, not the key's spelling: `harness.finalizer.
    max_tokens` and `workers.sources.autoresearch.max_duration_seconds` are two of
    the thirteen the 2026-10-05 ruling freed and neither is denied. What the
    narrowing in `_CONFIG_BARE_KEY` (underscore-bearing identifiers only) keeps
    landable is the other shape: a bare-word scan of the table would park
    `config.yaml (the model name is stale)`, because `model`, `models`, `server`
    and `services` are denied prefixes that read as English. The gap that
    narrowing leaves — a head whose only fence is one of those prose words — is
    accepted, and lands on rung 0, which reads the actual diff.

    Three shapes are skipped. The loop's runtime data root and an application's
    data directory (`_RUNTIME_DATA_ROOTS`, `_APP_DATA_ROOTS` — `~/.local/share`,
    `~/.local/state`) are not guards though absolute: no rail refuses those
    bytes and `check_scope` cannot see an absolute path, so a token under one is
    DISCARDED, never re-rooted to a remainder `spec.classify` calls unlisted
    (#3027). #4683 is measured: #4627→#4630→#4637→#4644, four rows parked on
    2026-11-27 for a rename under `~/.local/share`, where a `<video_id>`
    placeholder splits the path and `-> .measured-off` is a rename target, not a
    source (both read in `_paths_to_judge`, at the module's end); a trailing-
    slash token names no file. Neither root is writable by a round
    (`HOME_LINK_SKIP`, `round_data_root()`): `HUMAN_CLAUSES`/`owed`, not head.

    The cheap direction is still false-False (#3027). The one exception is #4230 and
    it is not a path verdict: read `_runtime_root_assertion_holds` below."""
    from scripts.automod import spec
    head = _head_text(acceptance)
    physical = bool(_PHYSICAL_WORDS.search(head.lower()))
    def paths_in(text: str) -> list[str]:
        # The one tokeniser, below the witness block (#4683). A TAIL is read whole:
        # the rename-arrow reading is a head reading, and #2219 rules on a tail.
        return _paths_to_judge(text, split_arrow=False)

    tokens = _paths_to_judge(head)
    scope = head
    if not tokens:
        # "the dispatch half of this item — `~/obsidian/autonomy/96-….md`": the
        # head describes and the path follows the dash (#2219's row). Read on a
        # little; the no-path words were already answered by the caller.
        text = str(acceptance or "")
        start = text.lower().find(HUMAN_ONLY_PREFIX) + len(HUMAN_ONLY_PREFIX)
        scope = text[start:start + 400]
        tokens = paths_in(scope)[:3]
    if not tokens:
        return physical
    # A head naming `config.yaml` is judged by the CONTENT fence, so every
    # dot-leading fragment in it is a key path, not a repo path: `_PATH_TOKEN`
    # eats the leading dot, so `harness.finalizer.max_tokens` reaches this loop as
    # `.finalizer.max_tokens`, which `spec.classify` calls unlisted. Judging that
    # fragment as a path is what parked the tunable class #3391 clause 2 pins.
    in_config_head = any(tok == "config.yaml" for tok in tokens)
    for tok in tokens:
        low = tok.lower()
        if _under_judged_data_root(low):
            # Data, not a rail: the loop's runtime root and an application's data
            # directory both. The token is DISCARDED, not re-rooted — stripping the
            # root and judging the remainder would hand `spec.classify` an unlisted
            # path, the exact guard these two skips remove (#3027, #4683).
            continue
        for root in ("~/lloyd/", "/home/alansrobotlab/lloyd/"):
            if low.startswith(root):
                tok, low = tok[len(root):], low[len(root):]
        for root in ("~/obsidian/", "/home/alansrobotlab/obsidian/"):
            if low.startswith(root):
                if low[len(root):].startswith(_VAULT_GUARDED):
                    return True
                break
        else:
            if tok.startswith(("~", "/")):
                return True            # outside the repo and the vault
            if tok.endswith("/"):
                continue               # "…and its store-backups/": prose, not a path
            if tok == "config.yaml":
                # Rung 0 judges this file by CONTENT, so triage judges it by the
                # SAME table (#3391). The blanket `continue` that stood here was
                # right for the tunables that motivated 0e6d8af5 and wrong for
                # everything under the fence it cannot see: #3388's head names
                # `mcp_servers`, rung 0 refused its diff twice in under half a
                # second (`denied paths in diff: ['config.yaml'] … under the
                # denied key `mcp_servers``), and three sessions stood in the gap.
                if _names_a_fenced_config_key(scope):
                    return True
                continue               # outside the fence: landable, as before
            if in_config_head and tok.startswith(".") and "/" not in tok:
                # A dot-leading token with no slash inside a `config.yaml` head is
                # a KEY PATH the tokeniser chopped in half: `_PATH_TOKEN` eats the
                # leading dot, so `knowledge_graph.write_enabled` arrives here as
                # `.write_enabled` and `agent.max_turns` as `.max_turns`. Put it to
                # the fence, not to `spec.classify`, whose `unlisted` verdict on
                # such a fragment is what parked the tunable class (#3391 clause 2).
                # A rail that really DENIES the name (`.gitignore`, `.env*`) still
                # parks, because that refusal is about the file, not the tokeniser.
                if _names_a_fenced_config_key(tok) or spec.classify(tok) == "denied":
                    return True
                continue
            if spec.classify(tok) not in ("allowed", "protected"):
                return True
    return physical or _runtime_root_assertion_holds(acceptance)


#: The words a model writes when it means "no value". #1843's implementer
#: reported `{"path": "None", "reason": "None"}` — the *word*, not JSON null — so
#: the `str(hp.get("path") or "").strip()` guard was satisfied by a four-character
#: truthy string, the item's `human_paths` front matter gained
#: `{"path": "None", "reason": "None"}`, and the board has carried an owed entry of
#: kind `path` reading "apply `None`: None" since 2026-09-29T18:20:20Z: an entry
#: naming no file, that no one can rule on and no owed-check can settle (#1909).
NO_PATH_VALUES = frozenset({
    "", "-", "\u2013", "\u2014", "?", "none", "none.", "no path", "no file",
    "nothing", "null", "nil", "nan", "undefined", "n/a", "na", "not applicable",
    "unknown", "tbd", "todo",
})


def usable_path(value) -> str:
    """The path a reported entry claims, or "" when it names none.

    Empty, whitespace, JSON null and the literal placeholder words a decoder
    produces for an absent value all come back "", so no writer downstream can
    mint an entry from them. A real path is returned with its wrappers off and
    nothing else touched: this is a placeholder filter, not a path validator, and
    a path that does not exist is a different problem with its own reporter.
    """
    text = str(value or "").strip().strip(HUMAN_ONLY_WRAPPERS).strip()
    return "" if text.lower().rstrip(" .:;,") in NO_PATH_VALUES else text


def human_paths_owed(human_paths) -> list[str]:
    """The `apply \\`<path>\\`: <reason>` owed lines for a round's report of paths
    the loop may never write, with anything that names no path dropped.

    Both producers of this debt — the landing sweep reading a finished round's
    outcome, and `record_human_paths` writing the item's front matter — render
    through here, so the same path produces the same entry text and `add_owed`'s
    dedupe collapses the two writes instead of stacking a near-duplicate."""
    out: list[str] = []
    seen: set[str] = set()
    for hp in (human_paths or []):
        raw_path = hp.get("path") if isinstance(hp, dict) else hp
        reason = str(hp.get("reason") or "") if isinstance(hp, dict) else ""
        rel = usable_path(raw_path)
        if not rel or rel in seen:
            continue
        seen.add(rel)
        out.append(f"apply `{rel}`: {reason.strip()[:300].strip() or 'no reason given'}")
    return out

# Verdicts that retire an item rather than producing work. Both are wins.
RETIRING = {"already_done", "stale"}

# Not a verdict: the triage turn ran out of iteration budget before reaching
# one. Recorded so the attempt is visible, but it is NOT terminal — the item
# comes back for another pass with more room. Before this existed, running out
# of budget produced no verdict block, which was recorded as `unverifiable`,
# and `unverifiable` is terminal: the hardest items on the board were being
# retired permanently on first contact, for a reason indistinguishable from
# "states no checkable claim". The three triages driven by hand used 45, 65 and
# 76 iterations against the worker's budget of 30; all three would have been.
INCOMPLETE = "incomplete"
MAX_INCOMPLETE_ATTEMPTS = 2

# A triage turn that ended with no verdict block at all is not a verdict. It is
# a MISSING MEASUREMENT, and the field that says so is `verdict_source`:
# "structured"/"regex" means a model rendered a judgement and this file may act
# on it, "none" means nothing was rendered and there is nothing to act on.
# Before #2394 the finalizer wrote such a turn as a terminal `unverifiable`, and
# `triaged_ids` — which read only `verdict` — then held the item out of promotion
# as though triage had judged it: too "triaged" to re-triage, triaged-out for the
# loop, forever. #2378 is the live case: verdict never rendered, route dead.
NO_MEASUREMENT = "no_measurement"
NO_MEASUREMENT_SOURCE = "none"
MAX_NO_MEASUREMENT_ATTEMPTS = 1   # one retry: the SECOND occurrence is terminal

# When the retries run out the item IS held out, but the row says what it is:
# the source is `retry_cap`, not `none`, because `triaged_ids` ignores "none" and
# a cap the reader also ignored would be a bound that bound nothing — the item
# would be re-triaged every pass forever, which is what this cap exists to stop.
# `unverifiable` is still the honest word for what it holds out on: nobody ever
# established a checkable claim.
NO_MEASUREMENT_CAP_SOURCE = "retry_cap"


# The same verdict, as a machine contract. Built from VERDICTS/SURFACES rather
# than restated, so a new verdict cannot be added in one place and forgotten in
# the other — the grammar and the validator have to be the same list.
#
# Every string leaf of the schemas below carries a `maxLength` (#2444), and the
# Python clamps in the readers stay, because each cap sits strictly ABOVE the
# `[:N]` its reader applies: the grammar never trims a value the reader had room
# for, and the decoder's mid-sentence stop is left to do what it is for — end a
# field that has run away. What the old absolute ban bought was the false lead
# #1706 named: an open `{"type": "string"}` makes `app.harness.finalizer` report
# every cut as a budget problem. INCOMPLETE is deliberately absent:
# it is not a verdict, it is the record of a turn that ran out of budget, and
# the finalizer never runs on such a turn anyway.
# What an implement round says about the acceptance check when its turn ends.
# `met` closes the item once the promotion settles; `not_met` and `deferred`
# leave it open and say why; `unnecessary` and `rejected` close it with no
# landing. Built from this tuple, not restated, for the reason the triage
# schema is: one list, or a new value lands in the grammar and not in the
# validator.
#
# `rejected` (2026-09-16, Alan's rule): every backlog item is a proposal for
# research and eval, and deployment happens only when the measurement says it
# improves things. Before this the loop had no honest exit for "built it,
# measured it, no gain" — a round either forced a landing or spent its
# attempts as `not_met`, was re-triaged, and finally parked for a human. A
# rejection with evidence closes the item cleanly; the loop is judged on items
# *resolved*, not items landed.
ACCEPTANCE_OUTCOMES = ("met", "not_met", "deferred", "unnecessary", "rejected")
# Verdicts on the ITEM, kept as stated whatever the clauses say.
ITEM_VERDICT_OUTCOMES = ("unnecessary", "rejected")
# Per clause. No `unnecessary`/`rejected`: those are verdicts on the item.
CLAUSE_OUTCOMES = ("met", "not_met", "deferred")

# ── grammar caps on the verdict strings (#2444) ─────────────────────────────
#
# Every string leaf of the schemas this rule touches carries a positive
# `maxLength`, and each cap sits STRICTLY ABOVE the `[:N]` its reader already
# applies — a cap at or below the slice would cut silently where the Python cut is
# visible. That relation is pinned per field, with its own can-fail node, by
# `test_every_cap_of_the_eight_schemas_sits_above_the_slice_its_parser_applies` and
# `test_a_cap_below_a_parses_slice_is_detected` in `tests/
# test_automod_schema_bounds.py` (the second proof is what stops the first reading
# as decoration).
#
# Each figure is a field's longest on-record value, measured 2026-10-08 over the live
# ledger the `~/.local/state/lloyd-automod` promotions ledger (22,493 rows, 31,604,542
# bytes) — over the byte ceiling on a rule's witness, so nothing is extracted from it
# and the maxima are re-derived in place. "hit" is rows at that maximum, the ratio
# owed-check #2444/1 re-sizes by.
#
# The extract for the 300-character fields is committed, so its ratio no longer needs a
# pass over the store: the vault witness `backlog/data/2026-10-11.2444-lloyd-automod-
# promotions.jsonl` (82 rows, 870,849 bytes, under the 1,048,576 ceiling), whose `.md`
# sibling prints `confirm_votes_at_300 107` of `confirm_votes_total 110` off those bytes
# alone — the at-the-max figure for `review_confirm_votes[].reason`. It sits on a DATED
# sibling because an extract demand against this store used to name the retired mirror
# slot instead; #2560 closed that, and `_RETIRED_WITNESS_NAMES` keeps it closed.
OUTCOME_EVIDENCE_MAX = 450      # parse_outcome slices [:300]; on record 300, hit 1774/3568
OUTCOME_SUMMARY_MAX = 600       # parse_outcome slices [:400]; on record 400, hit 866/961
OUTCOME_HUMAN_PATH_MAX = 400    # slices [:300]; on record 300, hit 1/100; > the 100-char longest path
OUTCOME_HUMAN_REASON_MAX = 450  # parse_outcome slices [:300]; on record 300, hit 24/100
TRIAGE_CHECK_MAX = 600          # the triage reader slices [:400]; on record 414 over 974 rows
TRIAGE_EVIDENCE_MAX = 3000      # the triage reader slices [:2000]; ledger stores 1000, hit 723/1046
TRIAGE_ACCEPTANCE_MAX = 4500    # the triage reader slices [:3000]; on record 1185 over 967 rows
CLAUSE_TEXT_MAX = 900           # clean_clauses slices [:600]; on record 600, hit 12/3650 and 11/1839
GROUP_EVIDENCE_MAX = 900        # parse_group_verdict slices [:600]; mirrors the measured single-item field
SWEEP_EVIDENCE_MAX = 900        # the sweep reader slices [:600]; its rows record 600 as the maximum

# What an implement round says about its acceptance check, as a machine contract.
# Bounded grammar (#2444): `clause_outcomes[].evidence` at OUTCOME_EVIDENCE_MAX (450)
# over the reader's `[:300]`, `summary` at OUTCOME_SUMMARY_MAX (600) over its `[:400]`,
# and the two human-path fields at 400 and 450 over theirs — each strictly above the
# cut `parse_outcome` already applies, so the clamp still decides what is stored. With
# every leaf capped, a degenerate autocode completion is reported by
# `app/harness/finalizer.py` as "generation diverged at N tokens … not a budget" (the
# bounded branch, `DIVERGENCE_MARKER`) and draws its one re-draw, instead of the
# unbounded branch's "output truncated … raise `harness.finalizer.max_tokens`" (8192) —
# the knob #1706 exists to stop sending readers to, because it cannot help a schema
# that would diverge at any budget. One open string leaf here and the message reverts
# to that advice; the node that keeps that branch reachable from a real schema lives in
# `app/harness/tests/test_finalizer.py`.
IMPLEMENT_OUTCOME_SCHEMA: dict = {

    "type": "object",
    "title": "backlog_implement_outcome",
    "properties": {
        "landed": {"type": "boolean",
                   "description": ("Did this turn call automod_land (or automod_vault_land) "
                                   "on a change that passed the gate?")},
        "acceptance": {"type": "string", "enum": list(ACCEPTANCE_OUTCOMES),
                       "description": ("met: the acceptance check recorded at triage is now "
                                       "true. not_met: it is not, and this round did not "
                                       "make it so. deferred: it cannot be judged until "
                                       "something else happens — name it in deferred_to. "
                                       "unnecessary: the work is not needed after all (the "
                                       "premise no longer holds, or it is already true) and "
                                       "the item should close without a landing. rejected: "
                                       "you built or measured it and the evidence says it does "
                                       "not improve things (an eval no better, cost above the "
                                       "gain, a design that does not fit) — the item closes as "
                                       "tried-and-rejected; put the measurement in summary. "
                                       "When clause_outcomes is non-empty and this is neither "
                                       "unnecessary nor rejected, it is derived from them.")},
        "clause_outcomes": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "clause": {"type": "integer", "description": "1-based index into the acceptance clauses."},
                "outcome": {"type": "string", "enum": list(CLAUSE_OUTCOMES)},
                "evidence": {"type": "string", "maxLength": OUTCOME_EVIDENCE_MAX,
                             "description": "The test node id or file:line that shows it, one line."},
                "deferred_to": {"type": "array", "items": {"type": "integer"},
                                "description": "Ids this clause waits on. Empty unless deferred."},
            },
            "required": ["clause", "outcome", "evidence", "deferred_to"],
            "additionalProperties": False,
        }, "description": ("One entry per acceptance clause, in order. Empty only when "
                           "acceptance is unnecessary.")},
        "deferred_to": {"type": "array", "items": {"type": "integer"},
                        "description": ("Backlog ids that must close before the acceptance "
                                        "can be judged. Empty unless acceptance is deferred.")},
        "summary": {"type": "string", "maxLength": OUTCOME_SUMMARY_MAX,
                    "description": "One sentence: what landed, or why nothing did."},
        "spawned": {"type": "array", "items": {"type": "integer"},
                    "description": "Backlog ids filed during this round."},
        "human_paths": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "maxLength": OUTCOME_HUMAN_PATH_MAX,
                "description": "Repo-relative path you could not change."},
                "reason": {"type": "string", "maxLength": OUTCOME_HUMAN_REASON_MAX,
                  "description": "One sentence: what needed to change there, and why."},
            },
            "required": ["path", "reason"],
            "additionalProperties": False,
        }, "description": ("Paths this change needed that the gate's scope check REFUSED "
                           "(denied or outside the writable set) — never a protected "
                           "path, which lands with the drill, and never a config.yaml "
                           "edit the scope check accepted. Leaving one out and landing "
                           "the rest is correct; hiding it is not. A `met` landing still "
                           "closes, and the path goes on the item's owed list for the "
                           "owed-check job (#1210). Empty when there are none.")},
    },
    "required": ["landed", "acceptance", "clause_outcomes", "deferred_to", "summary", "spawned"],
    "additionalProperties": False,
}


def _ints(v) -> list[int]:
    out: list[int] = []
    for x in (v or []):
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            continue
    return out


def parse_outcome(structured, self_id: int | None = None) -> dict | None:
    """The finalizer's object, validated and clamped, or None if unusable.

    Each grammar cap sits strictly above the slice applied here, so this reader
    stays the cut that decides what is stored and a `maxLength` only ends a field
    that has run away inside `harness.finalizer.max_tokens` (8192). The relation is
    pinned per field by
    `tests/test_automod_schema_bounds.py`'s
    `test_every_cap_of_the_eight_schemas_sits_above_the_slice_its_parser_applies`.

    The overall `acceptance` is DERIVED when clauses are present — all met →
    `met`; any not_met → `not_met`; else `deferred` — and **a deferral that
    names nothing is `not_met`**. #544 declared `deferred` with
    `deferred_to: []`; `close_settled_items` wrote "deferred to an unnamed
    follow-up; close this when that closes" and `desired_statuses` parked it
    `in_progress` forever, because nothing ever re-read an empty list.
    `unnecessary` is a verdict on the item and is kept as stated.
    """
    if not isinstance(structured, dict):
        return None
    acceptance = str(structured.get("acceptance") or "")
    if acceptance not in ACCEPTANCE_OUTCOMES:
        return None

    clauses: list[dict] = []
    for raw in (structured.get("clause_outcomes") or []):
        if not isinstance(raw, dict):
            continue
        oc = str(raw.get("outcome") or "").strip().lower()
        if oc not in CLAUSE_OUTCOMES:
            continue
        try:
            idx = int(raw.get("clause") or (len(clauses) + 1))
        except (TypeError, ValueError):
            idx = len(clauses) + 1
        clauses.append({"clause": idx, "outcome": oc,
                        "evidence": " ".join(str(raw.get("evidence") or "").split())[:300],
                        "deferred_to": [i for i in _ints(raw.get("deferred_to")) if i != self_id]})
    deferred_to = [i for i in _ints(structured.get("deferred_to")) if i != self_id]
    for c in clauses:
        deferred_to += [i for i in c["deferred_to"] if i not in deferred_to]

    if acceptance not in ITEM_VERDICT_OUTCOMES and clauses:
        outcomes = {c["outcome"] for c in clauses}
        if "not_met" in outcomes:
            acceptance = "not_met"
        elif outcomes == {"met"}:
            acceptance = "met"
        else:
            acceptance = "deferred"
    if acceptance == "deferred" and not deferred_to:
        acceptance = "not_met"

    human_paths = []
    for raw in (structured.get("human_paths") or []):
        if not isinstance(raw, dict):
            continue
        path = " ".join(str(raw.get("path") or "").split())[:300]
        if not path:
            continue
        human_paths.append({
            "path": path,
            "reason": " ".join(str(raw.get("reason") or "").split())[:300],
        })

    return {"landed": bool(structured.get("landed")), "acceptance": acceptance,
            "clause_outcomes": clauses,
            "deferred_to": deferred_to,
            "summary": " ".join(str(structured.get("summary") or "").split())[:400],
            "spawned": _ints(structured.get("spawned")),
            "human_paths": human_paths}


# What a rejection's `summary` has to be at least: one sentence of measurement.
# "MRR 0.500 -> 0.497 over 3 runs; within noise" is 45 characters; the summary
# that closed #982 was the word "placeholder".
MIN_REJECTION_SUMMARY = 25


def settle_item_verdict(outcome: dict | None, *, landing_seen: bool,
                        landing_owed: str = "") -> tuple[dict | None, str]:
    """An item verdict has to carry its own evidence, or it is not taken.
    Returns `(outcome, why_refused)`; `why_refused` is empty when it stands.

    `landing_owed` is the round id whose gate ladder ran while no landing of
    that round's was seen — the shape a capped turn leaves behind: a diff
    committed, a gate walked, and no call to `automod_land` before the turn's
    budget cut. #3729 is the instance. Its round `SM_20261103_100438` carries
    `gate` rows and no `promoted`/`item_landed` row, its item was booked `done`
    at 2026-11-03T11:02:15 with the words "NOT landed … `automod_land` was never
    called" pasted into the very close reason, and six commits of its work are
    still only on the kept branch. The verb said *already true* and only a
    reader of the reason, not the verb, could see that it was not. So
    `unnecessary` is refused while a landing is owed: the acceptance re-derived
    below is then not an item verdict, the item stays open, and the reaper
    re-offers it. The same guard is deliberately NOT applied to `rejected` — a
    change built, gated and then found not worth shipping is *supposed* to have
    no landing, and Alan's rule (2026-09-16) is that a negative result is a
    clean close.

    `unnecessary` and `rejected` close an item at the end of the turn, with no
    landing to wait for and no re-triage afterwards, and `parse_outcome` keeps
    them "as stated whatever the clauses say". That made them the one field of
    the finalizer whose cost of being wrong is unrecoverable and the one field
    nothing cross-checked. `rejected` was recorded three times in its first
    three days and was wrong every time, always from a turn that had just
    landed (2026-09-18):

    * #1242 — `landed: false`, no clauses, a summary saying it would not claim a
      landing it had not watched finish, while its own `automod_land` was in
      flight;
    * #1053 — `landed: true`, four clauses `met`, an empty summary;
    * #982 — a vault landing the vault review had just graded 4 of 4 `met`:
      `landed: true`, no clauses, summary `"placeholder"`. It slipped through
      the first cut of this check, which listed contradictions (no summary;
      landing with every clause met; `landed: false` under a live landing) and
      found none: the summary was not empty, there were no clauses to be all
      met, and a vault turn has no round for a landing to be seen on.

    Each was the structured finalizer degenerating at the end of a long turn
    — 333 to 865 tokens, where a real outcome runs ~1,000 — and a degenerate
    object is still schema-valid. So the rule is not a list of contradictions
    any more. A verdict that closes an item has to show what it is:

    * **`unnecessary`** says the item "should close WITHOUT a landing" (the
      schema's words). It stands only when nothing landed: `landed` false AND
      no landing seen; AND only when no landing is owed (`landing_owed` empty —
      a round that reached its gate never got out of calling `automod_land`
      without one); AND only when the report it arrived with does not say the
      work was done, because a verdict of "no work was needed" carrying a clause
      reported `met` contradicts itself on the object, whichever way the ledger
      reads.
    * **`rejected`** says "you built or measured it and the evidence says it
      does not improve things — put the measurement in summary". It stands only
      with a summary of at least `MIN_REJECTION_SUMMARY` characters, AND either
      nothing landed, or at least one clause is reported `not_met` — a round may
      land its instrument and reject the idea, but then something it was asked
      for is not met, and it says which. Since 2026-12-24 the unlanded case
      needs that too when it reports clauses at all: every clause `met` with
      nothing landed is finished work a capped turn left unlanded (13 of 25
      `rejected` closes all-time), the `unnecessary` arm's own test.
    * and either verdict with `landed: false` while `landing_seen` misreports
      the one fact the ledger can check, so its word on the item is not taken.

    `landing_seen` is the caller's, from the ledger and the markers, and covers
    both surfaces: a round that reached `round land`, or a vault commit this
    turn made. When a verdict is refused the acceptance is re-derived from the
    clauses; with none it becomes `""` — unreported — which `settled_landings`
    fills from the review's own grading when that found every clause met
    (`code_review_outcome`, `vault_review_outcome`) and otherwise leaves for a
    person. Never a close on the finalizer's word alone.
    """
    if not outcome or outcome.get("acceptance") not in ITEM_VERDICT_OUTCOMES:
        return outcome, ""
    verdict = outcome["acceptance"]
    clauses = outcome.get("clause_outcomes") or []
    outcomes = {c.get("outcome") for c in clauses}
    landing = bool(landing_seen or outcome.get("landed"))
    summary = " ".join(str(outcome.get("summary") or "").split())
    met = [str(c.get("clause")) for c in clauses if c.get("outcome") == "met"]
    why = ""
    if landing_seen and not outcome.get("landed"):
        why = f"`{verdict}` with `landed: false` while the turn's own landing is on the ledger"
    elif verdict == "unnecessary" and landing:
        why = "`unnecessary` closes an item WITHOUT a landing, and this turn landed"
    elif verdict == "unnecessary" and landing_owed:
        why = (f"`unnecessary` while round {landing_owed} reached its gate and never called the "
               f"land step: a landing is still owed")
    elif verdict == "unnecessary" and met:
        why = (f"`unnecessary` says no work was needed, but this outcome reports "
               f"{len(met)} clause(s) met (clause {', '.join(met)})")
    elif verdict == "rejected" and len(summary) < MIN_REJECTION_SUMMARY:
        why = (f"`rejected` with no measurement in `summary` ({summary!r})" if summary
               else "`rejected` with no measurement in `summary`")
    elif verdict == "rejected" and landing and "not_met" not in outcomes:
        why = "`rejected` from a turn that landed, with no clause reported not met"
    elif verdict == "rejected" and met and "not_met" not in outcomes:
        # The `unnecessary` arm's own test, made symmetric (2026-12-24): a rejection
        # is "built or measured, and the evidence says it does not improve things",
        # so something it was asked for is not met. Every reported clause `met`
        # with nothing landed is finished work a capped turn never landed, not a
        # negative result — 13 of 25 `rejected` closes all-time were that shape,
        # #4635 and #4651 with both rungs passing minutes after the close.
        why = (f"`rejected` with nothing landed while every reported clause is met "
               f"(clause {', '.join(met)}): finished work left unlanded is incomplete, "
               f"not a negative result")
    if not why:
        return outcome, ""
    if not clauses:
        derived = ""
    elif "not_met" in outcomes:
        derived = "not_met"
    elif outcomes == {"met"}:
        derived = "met"
    else:
        derived = "deferred" if outcome.get("deferred_to") else "not_met"
    return {**outcome, "acceptance": derived, "item_verdict_refused": verdict,
            "landed": bool(landing)}, why


# The ledger rows that prove a landing happened, written by the landing itself
# and never by the turn describing it. The two surfaces write different ones:
# `promoted` (the code half fast-forwarded onto main, `promote.py`) and
# `item_landed` (the settle sweep recording it on the item) for code; a
# successful `vault_land` for the vault half, which commits on the vault's own
# main and never produces a `promoted` row.
CODE_LANDING_EVENTS = ("promoted", "item_landed")
VAULT_LANDING_EVENT = "vault_land"
LANDING_LEDGER_EVENTS = CODE_LANDING_EVENTS + (VAULT_LANDING_EVENT,)


def round_landing_rows(events, *, round_id: str | None = None,
                       item_id: int | None = None, surface: str = "code",
                       session_id: str | None = None) -> list[dict]:
    """The landing rows that belong to this round, from the ledger.

    `promoted` and `item_landed` carry `round_id`; `vault_land` is matched on the
    `item_id` the ROW itself carries, and the round's `round_id` / the calling
    turn's `session_id` are consulted only for a row that carries none. That
    fallback is there because `item_id` is OPTIONAL at the tool boundary
    (`automod_vault_land` takes it as an optional integer: 189 of the 870
    `vault_land` rows in `promotions.jsonl` and its two monthly archives on
    2026-10-17 carry no `item_id`, 133 of those a session). A reader that assumed
    the argument was always supplied would demote a vault-surface turn that really
    did land, which is the false-positive direction this reconciliation must not
    have. The session id is not the model's say-so either: the harness stamps it
    into every MCP request's `_meta` (`agent_mcp/main.py:META_SESSION_ID`) and the
    tool handler, not the caller, writes it onto the row
    (`agent_mcp/automod.py`, `scripts/automod/vault_round.py`). Only a successful
    row counts — an `ok: false` one is a validation failure that reverted its own
    paths.

    A row that DOES name an item is that item's landing and no other's. The
    session says which turn wrote the row, not which items landed: #2888 was closed
    at `landed: true` / `acceptance: met` with an empty mismatch on two rows naming
    #2885 and #2887 that shared its session while it opened no round and no row
    named it. Reused sessions are the ordinary case, not the exception — 681 of
    those 870 rows carry an `item_id` across 344 distinct sessions, about two items
    to a session — so the old unconditional `or session_id` arm was a standing
    false positive, not a corner. A row naming a different item is likewise not
    resurrected by a matching `round_id`. The same rule decides the finish-side
    close: `workers/sources/autocode.py:_vault_commits_since` applies it since
    #2913, after item #2039 was closed on #2027's vault sha through the loose arm.

    `surface` decides what counts. For a `vault` item the vault row *is* the
    landing. For `code` and `mixed` it is not enough: the code half reaches
    production only through the fast-forward, so only `promoted` / `item_landed`
    proves it, and accepting a `vault_land` there is precisely the half-landing
    that #415 reported as complete.
    """
    rid = str(round_id or "")
    sid = str(session_id or "")
    vault_ok = []
    for ev in (events or ()):
        if ev.get("event") != VAULT_LANDING_EVENT or not ev.get("ok"):
            continue
        row_item = ev.get("item_id")
        if row_item is None:
            # The row names no item, so the round and the harness-stamped session
            # are the only attribution it can carry. Both keep the claim: that is
            # the direction this reconciliation must never get wrong.
            if ((rid and str(ev.get("round_id") or "") == rid)
                    or (sid and str(ev.get("session_id") or "") == sid)):
                vault_ok.append(ev)
        elif item_id is not None and row_item == item_id:
            # The row names an item, so it vouches for that item alone. Neither the
            # round nor the session is consulted: a turn that landed #2885 and
            # #2887 proves those two landed, and nothing about a third item.
            vault_ok.append(ev)
    code_ok = [ev for ev in (events or ())
               if ev.get("event") in CODE_LANDING_EVENTS and rid
               and str(ev.get("round_id") or "") == rid]
    if str(surface or "code").strip().lower() == "vault":
        return vault_ok + code_ok
    return code_ok


def reconcile_outcome_landing(outcome: dict | None, *, round_id: str | None = None,
                              item_id: int | None = None, events=(),
                              landing_seen: bool = False,
                              surface: str = "code",
                              session_id: str | None = None) -> tuple[dict | None, str]:
    """A `landed: true` the ledger cannot see is recorded as not landed.

    Returns `(outcome, mismatch)`; `mismatch` is empty when the claim stands.

    `landed` used to be stored exactly as the finalizer said it — `parse_outcome`
    read the structured self-report and nothing compared it with the ledger.
    Measured over the whole ledger on 2026-09-21 (465 finished implement rows, 403
    carrying an outcome, 12,479 events): 228 claim `landed: true`, 23 of them on a
    round with no landing row of any kind, and 6 more whose only landing row is a
    `vault_land` while the round's surface was `code` or `mixed`. #415's round is
    one of those 6 and is the shape worth naming: its record says "Landed in two
    halves: vault commit 5f65d971 … code commit b0818d4 …" with `"landed": true`,
    and `main` was never fast-forwarded, so the item's one unattended attempt was
    spent on a change that did not exist in production. A mixed-surface round is
    where this hides: `automod_vault_land` really does commit immediately, so half
    the summary is always true, and a reader who checks that half stops there.

    `landing_seen` covers the window where the ledger is legitimately silent:
    `automod_land` returns before the landing runs, so a round that honestly
    called it has a live marker or a `current.json` entry and possibly no
    `promoted` row yet at the moment its turn is finalised. That is the
    implementer's own evidence, and #1213 shows the ledger can also record nothing
    for a change that did reach main. So the rule is: keep the claim if either the
    process saw a landing start or the ledger has a landing row for the surface
    that needs one; otherwise demote it, name the round, and let the record say
    which.

    `session_id` is the implement turn's own session, and it is what makes a
    vault landing attributable when the turn did not pass `item_id` to
    `automod_vault_land` — see `round_landing_rows`, which consults it only for a
    row that names no item. It attributes a row, it does not manufacture one: a
    turn that landed nothing has no row carrying its session, and a turn whose
    session landed two OTHER items has no row carrying its own — #2888 claimed
    `landed: true` on exactly that shape and is demoted like any other.
    """
    if not outcome or not outcome.get("landed"):
        return outcome, ""
    if landing_seen:
        return _stamp_marker_only_landing(outcome, round_id, events, item_id, surface, session_id)
    if round_landing_rows(events, round_id=round_id, item_id=item_id, surface=surface,
                          session_id=session_id):
        return outcome, ""
    wanted = (LANDING_LEDGER_EVENTS if str(surface or "code").strip().lower() == "vault"
              else CODE_LANDING_EVENTS)
    mismatch = (f"self-report claimed `landed: true` but round {round_id or '(none opened)'} "
                f"(surface {surface}) has no {'/'.join(wanted)} ledger row and no landing "
                f"in flight")
    return {**outcome, "landed": False, "landed_mismatch": mismatch}, mismatch


def apply_post_landing(outcome: dict | None, post_landing: list[int]) -> dict | None:
    """Re-read an outcome with the review's `post_landing` clauses honoured.

    The review rung, not the implementer, decides that a clause is observable
    only after landing — the implementer is inside the round and cannot know.
    So the implementer honestly reports `deferred` or `not_met` for such a
    clause and this re-reads those indices as met, tagging the outcome so
    `close_settled_items` knows to hold the item open for a human rather than
    closing it.

    Deliberately NOT applied to a clause the implementer called `met`: that
    claim stands on its own and needs no rescue.
    """
    if not outcome or not post_landing:
        return outcome
    idx = {int(i) for i in post_landing}
    changed = []
    clauses = []
    for c in (outcome.get("clause_outcomes") or []):
        if int(c.get("clause") or 0) in idx and c.get("outcome") in ("deferred", "not_met"):
            c = {**c, "outcome": "met", "post_landing": True}
            changed.append(int(c["clause"]))
        clauses.append(c)
    if not changed:
        return outcome
    out = {**outcome, "clause_outcomes": clauses, "post_landing_clauses": changed}
    outcomes = {c["outcome"] for c in clauses}
    if "not_met" in outcomes:
        out["acceptance"] = "not_met"
    elif outcomes == {"met"}:
        out["acceptance"] = "met"
    else:
        out["acceptance"] = "deferred"
    return out


def unmet_clauses(outcome: dict | None) -> list[int]:
    """Clause indices an outcome reports as not met."""
    return [int(c["clause"]) for c in ((outcome or {}).get("clause_outcomes") or [])
            if c.get("outcome") == "not_met"]


# Bounded grammar (#2444), the shape `REVIEW_SCHEMA` has had since #2240: `check` at
# TRIAGE_CHECK_MAX (600), `evidence` at TRIAGE_EVIDENCE_MAX (3000), `acceptance` at
# TRIAGE_ACCEPTANCE_MAX (4500), both clause lists at CLAUSE_TEXT_MAX (900) — each
# strictly above the `[:N]` `workers/sources/autotriage.py` applies, so no cap can cut
# a verdict the old path stored. A degenerate autotriage completion is now "output
# truncated at N tokens" with its one re-draw instead of advice to raise
# `harness.finalizer.max_tokens` (8192); the 723 of 1046 ledger rows sitting at the
# reader's 1000-char `evidence` clamp are the pile owed-check #2444/1 watches.
TRIAGE_VERDICT_SCHEMA: dict = {  # + `class`, `metric`: added at the foot of this module (item_class)
    "type": "object",
    "title": "backlog_triage_verdict",
    "properties": {
        "verdict": {"type": "string", "enum": list(VERDICTS)},
        "surface": {"type": "string", "enum": list(SURFACES)},
        "check": {"type": "string", "maxLength": TRIAGE_CHECK_MAX,
                  "description": "One concrete, runnable check that decides it."},
        "evidence": {"type": "string", "maxLength": TRIAGE_EVIDENCE_MAX,
                     "description": "What was measured, with paths and line numbers."},
        "acceptance": {"type": "string", "maxLength": TRIAGE_ACCEPTANCE_MAX,
                       "description": ("For `confirmed`: the contract the implementer "
                                       "is held to. Prefix with 'human-only:' ONLY when "
                                       "the fix needs a path the gate refuses (denied or "
                                       "unlisted) or a person's hands. Protected paths and "
                                       "config.yaml are landable; a decision is yours to "
                                       "make. Empty otherwise.")},
        "acceptance_clauses": {"type": "array",
                              "items": {"type": "string", "maxLength": CLAUSE_TEXT_MAX},
                               "description": ("For `confirmed`: the same contract split into "
                                               "separately checkable clauses, each one thing a "
                                               "test can pin and ending with the test file that "
                                               "pins it (`— tests/<file>.py`; for a `vault` "
                                               "surface the vault path that shows it, never a "
                                               "test), in order. The "
                                               "implementer reports "
                                               "per clause and the review rung grades per "
                                               "clause. Empty otherwise.")},
        "human_clauses": {"type": "array",
                         "items": {"type": "string", "maxLength": CLAUSE_TEXT_MAX},
                          "description": ("For `confirmed`: conditions only a person can "
                                          "satisfy — an audit, a sign-off, a decision, a "
                                          "measurement that needs real traffic. Never in "
                                          "acceptance_clauses: the implementer is not asked "
                                          "to fake them and the reviewer does not grade them; "
                                          "the item waits on a human for them after the code "
                                          "lands. Empty when none.")},
        "spawned": {"type": "array", "items": {"type": "integer"},
                    "description": "Backlog ids filed during this triage."},
    },
    "required": ["verdict", "surface", "check", "evidence", "acceptance",
                 "acceptance_clauses", "human_clauses", "spawned"],
    "additionalProperties": False,
}

# Group triage: one turn over a cluster of related items. Per-item verdicts
# are the retiring ones plus three that only make sense with siblings in
# view — `duplicate_of` (closed, pointing at the survivor), `fold` (into the
# umbrella this turn files) and `keep` (distinct work; back to the single
# pool). Built from RETIRING, not restated, for the reason the single schema
# is built from VERDICTS.
GROUP_VERDICTS = ("fold", "duplicate_of", "keep") + tuple(sorted(RETIRING))
# The ledger verdict a folded member gets. Outside VERDICTS on purpose, so
# `triaged_ids` does not count it as judged — like INCOMPLETE, it is a state
# of the item, not a conclusion about its premise.
FOLDED = "folded"

# Bounded grammar (#2444): `items[].evidence` at GROUP_EVIDENCE_MAX (900), the umbrella's `check`/`evidence`/`acceptance` at the same TRIAGE_* ceilings its single-item twin uses, `acceptance_clauses` at CLAUSE_TEXT_MAX (900) — a degenerate cluster pass reports a divergence at a token count instead of advice to raise `harness.finalizer.max_tokens` (8192).
# What sizes them is the automod promotions ledger, measured 2026-10-22 and committed as a 272-row slice (30,285 bytes against the live store's 28,487,117) at `tests/fixtures/cap_comment_ledger_rows_2026-10-22-item3147.jsonl`:
# `jq -r 'select(.event=="backlog_triage" and .umbrella) | .lens | .check, .acceptance' <that file>` → 75 `umbrella: true` `backlog_triage` rows, max `check` 428 against TRIAGE_CHECK_MAX (600), max `acceptance` 628 against TRIAGE_ACCEPTANCE_MAX (4500), 0 of the 75 at or over either.
# `backlog_group_triage` is a live event kind — not the 2 rows this block first cited: the same file gives `jq -r 'select(.event=="backlog_group_triage") | .cluster_id' | wc -l` → 126 of them (0 in the live store that day, the 126 in its folded monthly archives, where a bare `grep -c` over-reads 129 + 1 because the name sits inside other rows' fields too).
# 0 of those 126 carry a `check`, an `evidence` or an `acceptance` at all, so a group verdict sizes nothing it carries; and that query cannot size TRIAGE_EVIDENCE_MAX either, because the umbrella rows' `evidence` maxes at exactly 1000 — `record_group_verdict`'s `evidence[:1000]` slice, a stored ceiling and not an observed maximum.
# So the umbrella's `evidence` ceiling and GROUP_EVIDENCE_MAX (900) stay the single-item `evidence` cap, which IS measured (max 1000 over `backlog_triage` rows): inherited, not invented. The slice keeps `event`, `umbrella`, `cluster_id`, `created_at` and a `lens` map of the five capped fields' lengths — lengths and key-presence, never the ledger's prose.
# That is also why the slice is a slice: the WITNESS_MAX_BYTES ceiling of 1048576 bytes caps what a comment may demand of that store, so no node opens it whole.
# `tests/test_automod_schema_bounds.py` re-derives 272, 126, 75, 0, 428, 628 and 1000 from the committed bytes alone (#2444/2, #3147).
GROUP_TRIAGE_SCHEMA: dict = {
    "type": "object",
    "title": "backlog_group_triage_verdict",
    "properties": {
        "items": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "item_id": {"type": "integer"},
                "verdict": {"type": "string", "enum": list(GROUP_VERDICTS)},
                "duplicate_of": {"type": "integer",
                                 "description": "The surviving item's id; 0 unless verdict is duplicate_of."},
                "evidence": {"type": "string", "maxLength": GROUP_EVIDENCE_MAX,
                             "description": "One or two sentences with the path/line or commit that decides it."},
            },
            "required": ["item_id", "verdict", "duplicate_of", "evidence"],
            "additionalProperties": False,
        }, "description": "One entry per item in the cluster, every item listed."},
        "umbrella": {"type": "object", "properties": {
            "item_id": {"type": "integer",
                        "description": "Id backlog_write_task returned for the umbrella; 0 when nothing was folded."},
            "members": {"type": "array", "items": {"type": "integer"}},
            "surface": {"type": "string", "enum": list(SURFACES)},
            "check": {"type": "string", "maxLength": TRIAGE_CHECK_MAX},
            "evidence": {"type": "string", "maxLength": TRIAGE_EVIDENCE_MAX},
            "acceptance": {"type": "string", "maxLength": TRIAGE_ACCEPTANCE_MAX},
            "acceptance_clauses": {"type": "array",
                                  "items": {"type": "string", "maxLength": CLAUSE_TEXT_MAX} },
        }, "required": ["item_id", "members", "surface", "check", "evidence",
                        "acceptance", "acceptance_clauses"],
            "additionalProperties": False},
        "spawned": {"type": "array", "items": {"type": "integer"},
                    "description": "Backlog ids filed or merged into during this triage, umbrella excluded."},
    },
    "required": ["items", "umbrella", "spawned"],
    "additionalProperties": False,
}

# The clause budget of a contract triage writes. 12 -> 6 on 2026-09-14: the
# review rung refused 109 of 147 reviews, and at a per-clause not-met rate of
# 13% six clauses pass together ~43% of the time and twelve ~19%. First
# reviews by clause count: <=4 promoted 3/16, 5-8 21/52, 9+ 3/11 — and 62
# confirmations in the week carried 9-12. The single-item prompt asks for at
# most SINGLE_MAX_CLAUSES and the group prompt for MAX_CLAUSES; both parse
# paths and `record_verdict` cap at MAX_CLAUSES and the verdict row records
# `clauses_dropped`. The review rung assumes no count.
MAX_CLAUSES = 6
SINGLE_MAX_CLAUSES = 5
# What a READER of a contract already on disk keeps. Not MAX_CLAUSES: 56
# umbrellas confirmed before the cut carry 8-12, and truncating them on read
# would grade a round against half its contract, close the item on the half
# it met — and `amend_clause` would write the truncated half back.
READ_MAX_CLAUSES = 12
CLAUSE_MAX_CHARS = 600


def clean_clauses(values, *, limit: int = READ_MAX_CLAUSES, max_chars: int = CLAUSE_MAX_CHARS) -> list[str]:
    """Clauses as a bounded list of non-placeholder strings, `MAX_CLAUSES` on a write; a
    verdict trailer or a row naming no demand (`names_a_demand`) is none; `fit_clause` cuts."""
    out: list[str] = []
    for v in (values or []):
        s = "" if trailer_placeholder_row(str(v)) else acceptance_text(v)
        if s and names_a_demand(s) and s not in out:
            out.append(fit_clause(s, max_chars)[0])
        if len(out) >= limit:
            break
    return _strip_self_numbering(_join_wrapped_clause(out, max_chars))


def cap_new_clauses(values, *, max_chars: int = CLAUSE_MAX_CHARS) -> tuple[list[str], list[str]]:
    """`(clauses, dropped)` for a contract being written: cleaned, capped at
    `MAX_CLAUSES`, and the real clauses that fell past the cap — kept as text,
    because the prose ACCEPTANCE still states them and a count alone would
    lose what they said. `max_chars=0` caps the count and leaves length alone."""
    every = clean_clauses(values, limit=10_000, max_chars=max_chars)
    return every[:MAX_CLAUSES], every[MAX_CLAUSES:]


# A clause that can only be OBSERVED once the change is live. The prompt tells
# triage to put these under HUMAN_CLAUSES, and this is the backstop for when it
# does not: #859 was refused twice on "needs a day of post-change traffic" with
# its mechanism complete on both commits, and parked.
#
# Deliberately narrow. A clause mentioning "traffic" in passing is not one of
# these; the shapes here all say the evidence arrives with TIME, which is
# exactly what a pre-landing gate cannot wait for. A false positive moves a
# gradeable clause out of the graded contract, which is worse than a false
# negative — the review rung's own `post_landing` verdict catches what this
# misses.
POST_LANDING_RX = re.compile(
    r"(?:"
    r"after (?:it|the change|this) (?:has )?land(?:s|ed|ing)"
    r"|post[- ]landing"
    r"|once (?:it|the change|this) is live"
    r"|(?:a |one )?(?:day|week|24 hours|48 hours) of (?:real )?traffic"
    r"|over (?:a|the) (?:next )?(?:day|week|month)"
    r"|(?:the )?next nightly run"
    r"|in production over"
    r")",
    re.IGNORECASE,
)


def split_post_landing_clauses(clauses) -> tuple[list[str], list[str]]:
    """`(graded, post_landing)` — clauses a gate can judge, and the rest.

    Applied at `record_verdict`, so a triage verdict that put a
    can-only-be-seen-later clause in ACCEPTANCE_CLAUSES has it moved to
    `human_clauses` before any round is held to it.
    """
    graded: list[str] = []
    later: list[str] = []
    for c in (clauses or []):
        (later if POST_LANDING_RX.search(str(c or "")) else graded).append(c)
    return graded, later


_CLAUSE_LINE = re.compile(r"^\s*(\d{1,2})[.)]\s+(.*\S)\s*$")

# ── a witness that lives in no history ───────────────────────────────────────
#
# A measurement item's claim is a number read off a live store — rows of a
# jsonl, a count out of a db — and those paths live under the data root, where
# `git rev-parse --show-toplevel` exits 128 (`fatal: not a git repository`)
# while `~/lloyd` and `~/obsidian` both report a toplevel. So the bytes a claim
# was read off have no history anywhere: that is how #1621's 44-row report sat
# on one disk until #1756 committed it to `backlog/data/…jsonl` at `5c5e6826`.
# #1756's owed ruling (2026-09-30T02:14:09, run `20260929_190733_owedcheck_16ba`)
# settled the policy — a standing rule, on the ITEM-AUTHORING side, not the
# review prompt — so it lives here, on the path that writes a confirmed
# contract, and it is a function rather than a prompt bullet because four of
# this item's five checks are behaviour of the emitted clause list, which no
# test can pin through what a model does with a sentence.
#
# What the mechanism cannot reach: the trigger is a probe on a path the item
# NAMES. An item quoting a live store's numbers with no path at all (a row
# count pasted into prose) is out of this rule's reach, and #1869 leaves that
# half to owed-check.

#: The extensions whose bytes a report gets read off — the same set the #1869
#: prevalence scan ran over `~/obsidian/backlog/*.md`.
WITNESS_EXTS = ("jsonl", "json", "csv", "ndjson", "db", "sqlite", "sqlite3",
                "log", "txt", "parquet", "tsv")
#: An absolute or `~`/`$HOME`-rooted path with one of those extensions, as it
#: appears in an item body or a triage evidence block. Brackets and `+` are in
#: the class because a pytest fixture path can hold them.
#:
#: The leading boundary is what #1889 added. With the `~`/`$HOME` prefix merely
#: optional and the `/` mandatory, the pattern matched the TAIL of any relative
#: path — #1886's body names `chrome-extension/manifest.json` and the old
#: pattern returned `/manifest.json`. A URL's path was the second shape cut the
#: same way: `https://docs.example.com/run/report.jsonl` yielded a token beginning
#: `//docs.example.com/...`, since an empty segment satisfies the directory
#: repetition and the character before the first slash was a colon. A root form
#: now has to start at home, at `$HOME`, or at a `/` preceded by no path
#: character, no slash and no colon — so neither a relative tail nor a URL's path
#: yields a token. `tests/test_witness_artifact_clause.py` pins both directions:
#: the two shapes that must not match, and the three real spellings — `~/…ndjson`
#: (#1879), `$HOME/…log` (#1884) and `/home/…/promotions.jsonl` — that must still
#: match whole.
WITNESS_PATH_RX = re.compile(
    r"(?:(?:~|\$HOME)|(?<![\w.\-\[\]+/:]))"
    r"/(?:[\w.\-\[\]+]*/)*[\w.\-\[\]+]+\.(?:%s)\b" % "|".join(WITNESS_EXTS))
#: Paths in a clause or body that could be a PINNED copy — the same bytes under
#: history somewhere. Deliberately wider than `WITNESS_PATH_RX`, which refuses a
#: relative tail on purpose (#1886: a relative fragment must never become a
#: witness we order copied). The asymmetry is the point and is safe in only one
#: direction: this regex can never choose the witness or emit a clause, it can only
#: name a basename whose bytes already sit in a tree, and every token it produces
#: still has to be on disk and inside a git tree before it suppresses anything.
#: Repo-relative spellings are exactly what a clause cites — #2248's bytes were
#: pinned as `tests/fixtures/vllm_prefix_miss_2026-10-01.json`, which the narrow
#: regex cannot see at all. A URL's tail can slip through this wider pattern, and
#: that is survivable here in a way it is not for the witness pattern: the token
#: still has to be a file on this disk inside a git tree before it suppresses
#: anything, and its only power is to make the generator NOT fire.
_PINNED_PATH_RX = re.compile(
    r"(?:(?:~|\$HOME)|[\w.\-\[\]+]*)"
    r"(?:/[\w.\-\[\]+]+)+\.(?:%s)\b" % "|".join(WITNESS_EXTS))
#: A clause that already says where the bytes go. The two shapes that claim
#: takes here: the archive convention below, or an explicit vault path. Missing
#: one and adding a second clause is the safe direction; skipping the clause
#: because a stray word looked like an archive is the bug all over again.
_ARCHIVE_MENTION_RX = re.compile(r"backlog/data/|obsidian/", re.IGNORECASE)
#: Where witness bytes go — the convention #1756 used. Vault-relative, so the
#: clause reads the same from any checkout.
WITNESS_ARTIFACT_DIR = "backlog/data"
#: Formats one line per record, so a line count IS the quoted report.
_LINE_WITNESS_EXTS = frozenset({"jsonl", "ndjson", "csv", "tsv", "txt", "log"})
_SQL_WITNESS_EXTS = frozenset({"db", "sqlite", "sqlite3"})
#: The largest witness this clause may order copied into the vault: 1 MiB.
#:
#: The archive is for the small canonical extract, and the convention's own
#: committed files say what "small" means: `tests/fixtures/vllm_prefix_miss_*.json`
#: run 169-263 KB. What a live probe asks for without a bound is
#: `~/lloyd-data/logs/services/agent-llm-primary.log` — 3,138,311 bytes today and
#: rotated daily — into `~/obsidian/backlog/data`, which already holds 108 MB.
#: A demand that orders a multi-megabyte daily-rotating log into a git tree is a
#: demand no round can execute once, let alone re-check nightly.
#:
#: Over the bound nothing is GRADED: no clause goes on, and the graded list comes
#: back as it came in — that half of #2267 clause 3 stands. What #2267 left open
#: (its owed #2: is a load-bearing witness legitimately larger than this — a
#: whole-store `~/lloyd-data` database — served by an extract under the bound
#: rather than skipped outright?) is now ruled, because a real item hit the bound:
#: an over-bound token is no longer silent. Under the owed route it publishes ONE
#: extract demand — the subset reproducing the item's own quoted figure, with this
#: constant as the ceiling on what may be demanded and an explicit
#: "say so rather than ordering the store" fallback — and that note goes to the
#: item's owed list only, never into the contract a round is graded on (#2382).
WITNESS_MAX_BYTES = 1_048_576


def _witness_target(path) -> Path:
    """`path` as a file on this machine, with both home spellings resolved."""
    import os
    return Path(os.path.expandvars(str(path))).expanduser()


def _witness_is_on_disk(path) -> bool:
    """True when the named witness is readable bytes on THIS disk, right now.

    The rule asks a round to `copy` those bytes, so the request is only real if
    they are there. This is not the git-tree probe in another guise: the probe
    answers whether a history covers a file, and this answers whether there is a
    file for it to cover.
    """
    return _witness_target(path).is_file()


def in_git_tree(path) -> bool:
    """True when `path` sits inside some git repository's working tree.

    The trigger is this probe, not a string match on the data root: what makes
    a witness unarchived is that no history covers it, which is a property of
    the directory rather than of one machine's path layout. A path not written
    yet is probed at its nearest existing ancestor — a file the next run will
    create is still inside, or outside, a tree.

    The ancestor walk is also why the probe cannot answer "does this path
    exist": a name that resolves to nothing anywhere walks up to `/`, where
    `rev-parse` exits 128, which reads exactly like "out of every tree". #1886
    was handed a clause ordering `/manifest.json` to be copied on precisely that
    reading. So callers ask `_witness_is_on_disk` first and this only after it.
    """
    import subprocess
    target = _witness_target(path)
    here = target if target.is_dir() else target.parent
    while not here.exists() and here != here.parent:
        here = here.parent
    if not here.exists():
        return False
    return subprocess.run(["git", "-C", str(here), "rev-parse", "--show-toplevel"],
                          capture_output=True, text=True).returncode == 0


def _rederive_command(artifact: str, ext: str) -> str:
    """A shell command that recomputes the report from the COMMITTED bytes.

    For a file witness that is a line count AND a byte count, not the line count
    alone. Every canonical extract in this convention is ONE line —
    `wc -l` printed `1` for all six `tests/fixtures/vllm_prefix_miss_*.json` while
    their bytes ranged 169,348 to 263,748 — so a clause ending "that output is the
    figure the item quotes" pinned nothing: any two extracts passed it, and the
    demand could be satisfied by committing anything. `wc -l -c` keeps the line
    figure the multi-line witnesses legitimately quote (`session_witness_*.json`
    uses its own line count as its figure) and adds the count that varies with the
    bytes, so disagreeing content can no longer agree on the answer.

    For a STORE witness the same class of vacuity was left standing until #2751:
    the branch printed `count(*) from sqlite_master`, which counts SCHEMA OBJECTS,
    so every extract of one schema printed one figure however different their rows
    were. The live `~/.cache/qmd/index.sqlite` prints `34` whatever it holds, and
    triage's pair of extracts — 6,967 rows against 7,331 of the same table — both
    printed `3` while their bytes were 106,496 and 114,688. So the figure is now the
    total row count (one `INSERT` statement per row in the dump the connection
    produces) beside the file's byte size: rows are what an item quotes, bytes are
    what an extract of a subset cannot fake, and together they mean an extract
    reproduces the quoted figure only by carrying the data.

    The store branch opens the file READ-ONLY (#2960). `sqlite3.connect(a)` is a
    read-write open, and a read-write open of a WAL-mode database whose `-wal`
    still holds uncheckpointed frames CHECKPOINTS those frames into the main file
    and then deletes the `-wal`, so proving a witness rewrote the bytes the
    witness is: measured over a synthetic WAL-mode db here, the main file went
    `7521076b`/4,096 B to `de0fbd28`/16,384 B and its 24,752-byte `-wal` was
    consumed, while the `?mode=ro` URI form left both untouched and still printed
    the row count. That is not hypothetical for a committed witness: the vault
    tracks `backlog/data/usage.db`, whose frozen bytes had ALREADY moved in HEAD
    (blob `4dd64e71`/233,472 B, the size #1919's freeze message pins, replaced by
    `0c73fbd5`/339,968 B in the pre-flight commit `ab50e4bc`) before this round
    opened. `mode=ro` protects the witness BYTES only: a read-only open of a
    WAL-mode db with no sidecars still creates `-shm` (32,768 B) and an empty
    `-wal`, so keeping those out of a vault commit is the vault's own ignore-rule
    job (#2960 clause 2), not this command's.

    The command is deliberately terse because it is not free-form: `_over_bound_extract_demand`
    embeds it in an owed note that `clean_clauses` cuts from the END at
    `CLAUSE_MAX_CHARS`, and the part that gets cut is the fallback sentence. The
    budget is 233 characters of command when the artifact is the 65-character
    `backlog/data/a-quite-long-live-store-name-that-keeps-going.sqlite` the tests
    hand the builder (whose note was already 546 of the 600 on the retired
    179-character command), and 189 when it is the 25-character
    `backlog/data/index.sqlite` shape — which has to fit the ROOMY wording as well as
    the compact one. Both bounds are pinned by
    `tests/test_witness_artifact_clause.py::test_the_sqlite_command_stays_inside_the_owed_note_budget`;
    a longer figure has to be paid for out of that budget, not out of the fallback.
    The read-only URI costs 27 characters over the bare `sqlite3.connect(a)`, and
    the 25-character shape had only 27 unspent of its 189, so it is spent to the
    last one — 189 against 189, 229 against 233 — which is why the URI is
    f-STRINGED (emitted as `f'file:{a}?mode=ro'`) and nothing else in the command
    moves: the
    concatenation spelling (`'file:'+a+'?mode=ro'`) is one character DEARER, so with
    `uri=True` spelled out it lands at 190 and misses that bound by one. Triaging
    #2960 measured the two spellings under `uri=1`, where they do differ, and
    recommended the dearer one; the one character of difference is what this
    paragraph records.
    """
    if ext in _SQL_WITNESS_EXTS:
        return (f"python3 -c \"import sqlite3,os;a='{artifact}';"
                f"c=sqlite3.connect(f'file:{{a}}?mode=ro',uri=True);"
                f"print(sum(1 for l in c.iterdump() if l.startswith('INSERT')),"
                f"os.path.getsize(a))\"")
    return f"wc -l -c < {artifact}"


def _witness_size(path) -> "int | None":
    """The witness's byte count, or None when no byte count can be read.

    Separate from the bound test below because the two answers are asked for
    different reasons: the bound needs a yes/no, and the over-bound owed note
    (#2382) states a figure against this ceiling, so it may only be written when
    a real measurement backs it. A rotation that leaves a name resolving to
    nothing is `OSError` here, and None, and no note.
    """
    try:
        return _witness_target(path).stat().st_size
    except OSError:
        return None


def _witness_within_size_bound(path) -> bool:
    """True when the named witness is small enough to be asked for by name.

    Generates no clause, because the demand is what is wrong, not the evidence: a
    clause ordering 3 MB of a daily-rotating service log into `backlog/data` cannot
    be executed once, let alone re-checked every time the item is re-triaged. It is
    no longer indistinguishable from an absent file, though: an over-bound token
    that is on disk and in no tree publishes one extract demand to the owed list
    under `route_to_owed` (#2382 — see `_over_bound_extract_demand`), while the
    graded list still comes back as it came in. A stat that fails between the
    on-disk probe and here (rotated away, unlinked) is a file that is no longer on
    disk, and answers "no" for the same reason `_witness_is_on_disk` does.
    """
    size = _witness_size(path)
    return size is not None and size <= WITNESS_MAX_BYTES


#: A SHA-256 the way an item writes one: 64 LOWERCASE hex, as `sha256sum` prints it,
#: bounded so a hex run of a different length (a git object id, a truncated paste) is not
#: read as one. #4342 measured that this module was hash-blind before this rail — the only
#: digest spelling in the file was a sha1 swarm id — so a copy demand was published for a
#: digest-quote no `wc -l -c` can ever reproduce. An UPPERCASE paste is not recognised and
#: keeps today's demand, which is the conservative direction: a missed skip costs one
#: redundant demand, a false skip costs the archive of a witness.
_WITNESS_DIGEST_RX = re.compile(r"(?<![0-9a-f])([0-9a-f]{64})(?![0-9a-f])")

#: The words that make a hex string a CLAIM ABOUT a file's bytes. Adjacency alone is not
#: attribution: a commit sha, a colour, a fixture id and a file path all sit beside each
#: other in a triage note. A digest with none of these words anywhere in the text states
#: nothing about any file, so the line/byte demand is untouched.
_WITNESS_HASH_WORD_RX = re.compile(
    r"\b(?:sha[-_ ]?(?:1|256|384|512)\w*|digests?|hash(?:es|ed|ing)?|checksums?|"
    r"baselines?|fingerprints?)\b", re.IGNORECASE)

#: One citation — the stretch of text a reader takes as one claim. Both sentence and line
#: are cut, because `~/obsidian/backlog/4256-*.md:270` puts `agent-llm-primary.log` in one
#: sentence and the daily copy's digest in the NEXT: pairing a digest by whole line there
#: attributes a hash of one file to a demand for another and swallows a legitimate demand
#: (#4342 clause 4, and the false pairing its triage measured on the live board).
_WITNESS_CITATION_SPLIT_RX = re.compile(r"(?<=[.!?])\s+|\n+")


def _witness_sha256(path) -> "str | None":
    """The witness bytes as a lowercase digest, or None when they cannot be had.

    Refuses an over-bound file rather than reading it: the answer this feeds is a skip, and
    slurping a multi-megabyte log to fail a digest comparison is exactly the cost the size
    bound above exists to stop (#4342's implementation caveat). A file that vanishes
    between the on-disk probe and here answers None too — unknown is never "stale".
    """
    import hashlib
    if not _witness_within_size_bound(path):
        return None
    try:
        return hashlib.sha256(_witness_target(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _digest_owner_candidates(token: str):
    """The files a cited path token could name, for digest ownership.

    Resolved through `_pinned_candidates`, the same spellings the #2267 basename skip
    probes, and NOT through `WITNESS_PATH_RX`: the narrow pattern refuses a repo-relative
    tail ON PURPOSE (#1886 — a relative fragment must never become a witness we order
    copied), but ownership is the opposite question and needs the wide reading. A digest's
    owner is routinely spelled relative on this board — `tests/fixtures/
    vllm_prefix_miss_2026-11-18.json` on #4256, `backlog/data/denials.jsonl` on #3484,
    `backlog/data/flash-next-canary.jsonl` on #3234 — and an owner the narrow pattern
    cannot see is an owner that silently belongs to nobody, which hands its digest to the
    NEXT path in the citation. That is the one way this skip can do harm: a store the text
    never hashed loses its demand because a repo-relative path is invisible as an owner.

    A URL's tail does slip through `_PINNED_PATH_RX`, and here that direction is survivable
    for the same reason it is for the basename skip: a mis-seen owner can only ABSTAIN, and
    abstaining publishes the demand as it is worded today.
    """
    yield from _pinned_candidates(token)


def _stale_digest_note(path) -> str:
    """The owed note for a witness whose quoted digest has moved on (#4342).

    Emitted to the OWED list and never to the graded clause list: the correct record of a
    stale digest is the two figures side by side in the round that closes the item, not an
    archive task for bytes that no longer exist. It exists because a witness that quietly
    stops being asked for is indistinguishable from a guard that never fired — #2382's
    failure mode in a new guise — and because #4342's own triage had to re-derive from a
    live `sha256sum` exactly the fact this sentence hands over for free. Like the over-bound
    note it is gated by `MAX_CLAUSES` at the call site: a contract already at its cap
    receives no generated prose at all, and #2289 clause 4 / #2382 clause 5 are the rulings
    that put every destination under that gate.
    """
    return (f"No copy demand for `{path}`: the digest this item quotes for it no longer "
            f"matches the bytes on disk, so the instant it cited is gone and a copy taken "
            f"now would be a different file carrying this item's figure. Record the quoted "
            f"digest and what the file hashes to now in the round that closes this item "
            f"(#4342).")


def _digest_owner(paths, dig) -> "str | None":
    """The one path token inside one citation that `dig` describes, or None for nobody.

    Prose puts the file either BEFORE the number ("`path` is 41 bytes, sha256 X") or AFTER it
    ("sha256 X of `path`"), so the side that holds a path decides the direction and the
    closest path on that side owns it. When BOTH sides hold a path the citation does not say
    which of the two the number describes, and nothing is attributed.

    The both-sides rule is the review's measurement on SM_20261121_133517, whose owner rule
    took the nearest path ending before the digest unconditionally: in

        the live copy is `{svc}` at 40 bytes; baseline sha256 {stale} of
        tests/fixtures/vllm_prefix_miss_2026-11-18.json

    the demanded store sits before the number and the digest's true owner after it, so
    nearest-before handed `svc` a hash about a fixture, dropped its copy demand and emitted a
    "No copy demand for `{svc}`" note — the clause's own property, falsified in the one order
    no node covered. Ambiguity costs at most one redundant demand; a false pairing costs the
    archive of a witness and a demand nobody gets (#4342 clause 4).
    """
    before = [p for p in paths if p.end() <= dig.start()]
    after = [p for p in paths if p.start() >= dig.end()]
    own = before or after
    if not own or (before and after):
        return None       # no candidate at all, or the citation offers two owners
    near = (min(own, key=lambda p: dig.start() - p.end()) if before
            else min(own, key=lambda p: p.start() - dig.end()))
    return near.group(0)


def _witness_digest_state(path, text) -> str:
    """Whether `text` quotes a digest for THIS witness, and whether it still holds.

    Returns `"absent"` (no digest is stated for this file — the ordinary case, and the one
    every clause of #2267/#2382/#2513/#3872 was written for), `"match"` (the digest equals
    the bytes on disk, so a committed copy really would reproduce the claim) or `"stale"`
    (a digest IS stated for this file and the file has since moved under it).

    Pairing is per citation, never per item — that is the whole of #4342 clause 4, and the
    board proves the need: `backlog/4256-*.md` quotes
    `6335d1e09c566430aa1a2a1f662c9a56382cb73c64f9e867a4f4ab5d8960126d` as the digest of
    `tests/fixtures/vllm_prefix_miss_2026-11-18.json` while the copy demand on the same
    item names `~/lloyd-data/logs/services/agent-llm-primary.log`. A digest matched to a
    path by nearness across a whole item would silence that demand forever on a hash of a
    different file. So the text is split the way the clause list already splits
    `## Acceptance clauses` — a blank line or a new list item — and inside one citation the
    digest belongs to the single path closest to it, recognised under ANY spelling
    (`_digest_owner_candidates`). A digest with no path in its own citation belongs to
    nobody, and a citation whose nearest path is some other file abstains for this one —
    which is both half of clause 4 at once: the owner rule IS the abstain rule, so a text
    cannot both attribute a digest and ignore a second path sitting in the same citation.

    A hash word is required as well as a 64-hex. Commit shas are 40-hex and do not match
    the pattern, but a round's 64-hex content sha or an artifact digest printed beside an
    unrelated path would: `sha256`, `sha-256`, `checksum`, `digest` or `hash` is what makes
    the token a stated digest rather than a number that happens to be long.

    The digest is computed from the real bytes on every call: nothing here is injectable,
    because an answer that could be handed in is an answer no gate could trust. The cost is
    one read of a file already proven to be under `WITNESS_MAX_BYTES`, once per citation
    that quotes a digest, at triage time. An unreadable or over-bound file answers None from
    `_witness_sha256` and is not treated as stale: an unreadable witness is not evidence
    that a claim about its contents was wrong.
    """
    if not _WITNESS_HASH_WORD_RX.search(text):
        return "absent"
    want = _witness_target(path)
    # ONE read per call, not one per citation: the caller has already proven a 64-hex is in
    # the text and that this token is under `WITNESS_MAX_BYTES` (`_witness_sha256` refuses
    # anything over the bound itself), and the match test below needs the bytes whatever the
    # word order turns out to be.
    live = _witness_sha256(path)
    state = "absent"
    for citation in _WITNESS_CITATION_SPLIT_RX.split(text):
        digests = list(_WITNESS_DIGEST_RX.finditer(citation))
        if not digests or not _WITNESS_HASH_WORD_RX.search(citation):
            continue
        paths = list(_PINNED_PATH_RX.finditer(citation))
        for dig in digests:
            if live is not None and dig.group(1) == live:
                # The bytes pair the digest with this file themselves — no word order can
                # misattribute a sha256 that actually equals these bytes, so this is "match"
                # even when the citation names a second path nearer to the number.
                return "match"
            owner = _digest_owner(paths, dig)
            if owner is None:
                continue              # the citation will not say whose hash this is
            if not any(c == want for c in _digest_owner_candidates(owner)):
                continue              # a claim about a different file
            if live is None:
                continue              # unreadable is not "stale"
            state = "stale"           # a digest IS stated for this file, and it moved
    return state


# ── a contract that numbers itself (#3002) ────────────────────────────────────
#
# Why this sits here and not beside `clean_clauses`, which is the only caller: the
# two line numbers a test pins from ANOTHER tree — the `WITNESS_MAX_BYTES` constant
# above at :1268 and the applying check at :1413 — are cited by
# `~/obsidian/skills/autonomy-data-pipeline/SKILL.md` and checked by
# `tests/test_skill_stranded_ruled_sets.py::test_the_witness_ceiling_cite_resolves_in_the_tree_it_names`,
# which reads the LIVE vault and this file together. An insertion above :1268 moved
# the constant to :1317 and broke that pin for a tree this diff does not touch, so
# the gate's `tests` rung failed on it. Module-level functions resolve by name at
# call time, so the definition lands here with the cost of a longer scroll and the
# benefit that no cited line number in this file moves.

def _self_numbered(entries: list[str]) -> bool:
    """Is this whole list a clause set that brought its own numbering along?

    True only when EVERY entry opens on an `<n>.` / `<n>)` marker AND the numbers
    run upward — `1., 2., 4., 5.` qualifies; a lone `2. GB of free space must
    remain` among unnumbered siblings does not, and neither does a single entry
    numbered `2.`, which is far likelier to be a quantity than clause 2 of a list
    nobody finished. Requiring the WHOLE list is what keeps a measurement a
    measurement: the enumerator and the one space after it are the only bytes ever
    removed, and `split_clause_lines` has applied the same reading to a body
    section through the same `_CLAUSE_LINE` since #1378. What that reading
    selects is a clause's START line: #3098 made the splitter fold a clause's
    wrapped continuation lines onto it, which changes how many clauses a block
    has, never what one of them strips to.
    """
    if not entries:
        return False
    nums: list[int] = []
    for s in entries:
        m = _CLAUSE_LINE.match(s)
        if not m:
            return False
        nums.append(int(m.group(1)))
    if len(nums) == 1:
        return nums[0] == 1
    return all(b > a for a, b in zip(nums, nums[1:]))


def _strip_self_numbering(entries: list[str]) -> list[str]:
    """Drop the leading enumerators of a self-numbered clause list, keeping order.

    The number a clause is GRADED under is its position: `build_vault_prompt`
    renders `f"{i}. {clauses[i - 1]}"` and `merge_grading_chunks` reads the
    answer's `clause` value back as that same index. A list carrying its own `N.`
    therefore shows the grader two numbers and it answers the one it can read —
    #2991's `automod_vault_land` was refused eight times as
    `no verdict for clause(s) 4 in the answer for clause(s) 4 … [3 grading
    generations issued]` because its 4th of four clauses is stored `5. Exactly one
    activity-log line …` and the generation answered index 5, which the merge
    DROPS as out-of-slice (#2263), turning a real `met` into a gap. Stripping here
    makes the shown number and the checked index the same number by construction,
    and leaves every stored clause's content untouched.
    """
    if not _self_numbered(entries):
        return entries
    seen: list[str] = []
    for s in (_CLAUSE_LINE.match(t).group(2) for t in entries):
        if s and s not in seen:
            seen.append(s)
    return seen


def _join_wrapped_clause(entries: list[str], max_chars: int = CLAUSE_MAX_CHARS) -> list[str]:
    """Join back the row that one wrapped clause was stored as, so a contract
    has as many rows as it has clauses (#3098).

    A clause whose text carries a literal newline reaches a contract as TWO
    rows: the guided finalizer split item #3092's clause 3 at its newline and
    stored six array elements for five clauses, the sixth of which opened on
    the code fragment ``MAX_SESSIONS , )` helper and fails if …`` with no
    enumerator at all. Position is what a clause is graded by — `build_prompt`
    renders `f"{i}. {c}"` and the merge reads the answer's `clause` back as
    that index — so the grader was handed six, answered the five it could read,
    and `parse_review` synthesized a sixth `partial (downgraded: not graded):
    not addressed by the grader`, which `decide_by_grader` counts as blocking:
    round `SM_20261021_013732` spent a review attempt with all five real clauses
    `met`, and the ONLY blocking entry of its `review` row was that orphan.
    `_self_numbered` cannot catch this shape — it requires EVERY row numbered,
    and the orphan is precisely the row that is not, so it disqualifies the
    whole list.

    The signature is exact because every other reading of a ragged list is a
    measurement, not a split clause: fire only when EXACTLY ONE row opens with no
    `<n>.` / `<n>)` enumerator AND the rows that do carry one run a contiguous
    `1.` … `N.`. Then that row is the continuation of the row above it, joined
    with one space — the only bytes it adds are the newline the writer removed.
    An all-unnumbered list is not short one row of a numbering; two or more
    unnumbered rows is prose with a stray enumerator in it (the `2. GB of free
    space` shape `_self_numbered` deliberately protects); a leading orphan
    continues nothing; a numbering with a gap did not come from one list. All
    four are returned untouched, and `test_the_collapse_never_joins_a_list_that_is_not_one_clause_wrapped`
    pins each.

    Runs before `_strip_self_numbering`, so the joined list is fully and
    correctly numbered and its enumerators then strip as one list; and the join is
    fitted to `CLAUSE_MAX_CHARS` by `fit_clause`, which caps a CLAUSE — two halves
    of one clause share the cap exactly as one long clause would (#5120).
    """
    if len(entries) < 2:
        return entries
    orphans = [i for i, s in enumerate(entries) if not _CLAUSE_LINE.match(s)]
    if len(orphans) != 1 or orphans[0] == 0:
        return entries
    nums = [int(_CLAUSE_LINE.match(s).group(1)) for s in entries
            if _CLAUSE_LINE.match(s)]
    if nums != list(range(1, len(nums) + 1)):
        return entries
    k = orphans[0]
    joined = list(entries)
    tail = joined.pop(k)
    joined[k - 1], _ = fit_clause(f"{joined[k - 1]} {tail}", max_chars)
    return joined


def split_clause_lines(text: str, *, limit: int = READ_MAX_CLAUSES) -> list[str]:
    """Numbered lines (`1. …`, `2) …`) into clauses; unnumbered prose is one
    clause. A `-` or `none` placeholder is no clause at all.

    A numbered line and the unnumbered lines under it are ONE clause. The text
    path of a triage verdict is a free-form block, so a clause that wraps puts
    its tail on a line with no enumerator, and reading only the numbered lines
    handed the round a clause that stopped mid-sentence and silently lost the
    rest — the same defect `_join_wrapped_clause` closes on the structured path,
    arrived at from the other side (#3098). Lines before the FIRST numbered line
    are the field's own lead-in (`ACCEPTANCE_CLAUSES: as follows`), not a
    clause's tail, and stay out of the contract."""
    lines = [ln for ln in str(text or "").splitlines() if ln.strip()]
    rows: list[str] = []
    for ln in lines:
        m = _CLAUSE_LINE.match(ln)
        if m:
            rows.append(m.group(2))
        elif rows:
            rows[-1] = f"{rows[-1]} {ln.strip()}"
    if rows:
        return clean_clauses(rows, limit=limit)
    return clean_clauses([" ".join(str(text or "").split())], limit=limit)


def acceptance_clauses_of(event: dict | None, frontmatter: dict | None = None) -> list[str]:
    """The clauses an implementer is held to, from wherever they were recorded.

    Front matter first (written by `record_verdict` since clauses existed),
    then the triage event, then the prose acceptance as a single clause — an
    item confirmed before clauses existed has prose only, and refusing it
    would block the whole current pool.
    """
    fm = frontmatter or {}
    ev = event or {}
    for source in (fm.get("acceptance_clauses"), ev.get("acceptance_clauses")):
        if isinstance(source, list):
            cleaned = clean_clauses(source)
            if cleaned:
                return cleaned
    prose = acceptance_text(ev.get("acceptance"))
    if not prose:
        return []
    if is_human_only(prose):
        return [prose]
    return split_inline_lettered(prose) or [prose]


def human_clauses_of(event: dict | None, frontmatter: dict | None = None) -> list[str]:
    """Conditions only a person can satisfy, from the item's front matter or
    the triage event. No prose fallback: absent means none."""
    fm = frontmatter or {}
    ev = event or {}
    for source in (fm.get("human_clauses"), ev.get("human_clauses")):
        if isinstance(source, list):
            cleaned = clean_clauses(source)
            if cleaned:
                return cleaned
    return []


def human_clauses_for_item(path: Path | None, event: dict | None) -> list[str]:
    """`human_clauses_of` read off the item file, for callers holding an
    `Item` rather than its front matter."""
    fm: dict = {}
    if path is not None and Path(path).exists():
        try:
            fm, _ = _split_frontmatter(Path(path).read_text(encoding="utf-8"))
        except OSError:
            fm = {}
    return human_clauses_of(event, fm)


# ── Clause amendments ───────────────────────────────────────────────────────
#
# The review rung may judge a clause `unsatisfiable`: no diff can meet it as
# written. The author's only moves used to be a retry that could not succeed
# or an abort; now it may amend exactly that clause, and the amendment holds
# only if the NEXT review ratifies it. The second reader's judgment, not the
# author's — a loop that rewrote its own acceptance unchecked would be one
# that could declare anything met. Records live on the item, so a human
# reading the board sees what the contract was and what it became.
AMENDMENTS_KEY = "clause_amendments"


def _item_path(item_id: int) -> Path | None:
    paths = sorted(BACKLOG_DIR.glob(f"{int(item_id)}-*.md"))
    return paths[0] if paths else None


def pending_amendments(frontmatter: dict | None, round_id: str | None = None) -> list[dict]:
    """Unratified amendments on the item; with `round_id`, only that round's.

    An amendment is a move inside ONE round: the round's review judged the
    clause unsatisfiable, the round amended it, the round's next review
    ratifies it. Read item-wide, a pending record from a round that ended
    before its review ran reopened the question for every later round of the
    item — and a round holding one skips the same-head check, patch-id reuse
    and the two-attempt cap. #860 bought a third graded attempt ("3/2") that
    way on an amendment made in SM_20260911_183542, two days earlier.
    """
    return [dict(a) for a in ((frontmatter or {}).get(AMENDMENTS_KEY) or [])
            if isinstance(a, dict) and a.get("state") == "pending"
            and (round_id is None or str(a.get("round_id") or "") == str(round_id))]


def orphan_stale_amendments(item_id: int, round_id: str) -> list[int]:
    """Close every pending amendment another round left on the item.

    `state: orphaned`, and the clause text goes back to `was`: an amendment
    no review ratified is not part of the contract — the same reading a
    refusal gets. The activity line names the old round and quotes the
    amended text, so the round now open can re-amend it in one call if its
    own review calls the clause unsatisfiable again. Idempotent; returns
    the clause indices orphaned.
    """
    path = _item_path(item_id)
    if path is None:
        return []
    fm, body = _split_frontmatter(path.read_text(encoding="utf-8"))
    records = fm.get(AMENDMENTS_KEY) or []
    clauses = list(fm.get("acceptance_clauses") or [])
    stamp = now_stamp()
    orphaned: list[int] = []
    quoted: list[str] = []
    for a in records:
        if not isinstance(a, dict) or a.get("state") != "pending":
            continue
        if str(a.get("round_id") or "") == str(round_id):
            continue
        a["state"] = "orphaned"
        a["settled_at"] = stamp
        a["note"] = f"its round ended unratified; orphaned when round {round_id} was reviewed"
        i = int(a.get("clause") or 0) - 1
        if 0 <= i < len(clauses) and a.get("was"):
            clauses[i] = a["was"]
        orphaned.append(i + 1)
        quoted.append(f"clause {i + 1} from round {a.get('round_id')}: {a.get('now')}")
    if not orphaned:
        return []
    fm["acceptance_clauses"] = clauses
    log = list(fm.get("activity_log") or [])
    log.append(f"**{stamp}** — automod: {len(orphaned)} unratified amendment(s) from an earlier "
               f"round orphaned and the clause text restored before round {round_id} was "
               f"reviewed; amend again if the review still calls it unsatisfiable. "
               + " — ".join(quoted))
    fm["activity_log"] = log
    fm["updated"] = stamp
    _write_item(path, fm, body)
    return orphaned


def last_graded_review(ledger: Path, round_id: str) -> dict | None:
    """The one round's own last graded review, and nothing item-wide (#860).

    `amend_clause`'s third arm needs an item's PRIOR round's verdict, and it gets it
    from `resumed_prior_review` below — a separate lookup — rather than from here, so
    this stays the round-scoped read the pinned claim at
    `tests/test_review_transport.py:483` demands.
    """
    rows = [d for d in _ledger_events(ledger, "review", require_item=False)
            if str(d.get("round_id") or "") == str(round_id) and d.get("ok")]
    return rows[-1] if rows else None


def _clause_verdicts(review: dict | None) -> dict[int, str]:
    """One review row's clause index -> verdict."""
    return {int(c.get("clause") or 0): str(c.get("verdict") or "")
            for c in ((review or {}).get("clauses") or []) if isinstance(c, dict)}


def resumed_round_of(ledger: Path, round_id: str) -> str:
    """The round id whose branch `round_id` was opened resuming, or "".

    A resume is readable from the ledger alone: `round.start` names the branch it
    cut the worktree from as `automod/<prior round id>` and copies it onto the
    `round_start` row. Three readings are refused here rather than one key trusted,
    because the key is written on EVERY start that was given a `from_branch`
    (`round.py:229-231`): a name equal to the round's own `automod/<this round>` is
    the case `round.py:100` skips the resume for, and `from_branch_conflict` /
    `from_branch_missing` mean the worktree is FRESH — none of those three carries
    the prior commit's content, which is the only reason a verdict spoken to the
    prior round should bind this one (#4992).
    """
    rows = [d for d in _ledger_events(ledger, "round_start", require_item=False)
            if str(d.get("round_id") or "") == str(round_id)]
    if not rows:
        return ""
    row = rows[-1]
    branch = str(row.get("from_branch") or "")
    if not branch or row.get("from_branch_conflict") or row.get("from_branch_missing"):
        return ""
    src = branch[len("automod/"):] if branch.startswith("automod/") else branch
    return "" if src == str(round_id) else src


def resumed_prior_review(ledger: Path, item_id: int, round_id: str) -> tuple[str, dict | None]:
    """`(prior round id, its last graded review)` for a resumed round, else `("", None)`.

    The item scoping is `review_events_for_item`'s own: a row only reaches here if
    that round belongs to THIS item, so a prior round's verdict on some other
    item's clause cannot open this one. `ok` is required for the same reason
    `last_graded_review` requires it — a grader that failed to run graded nothing.
    """
    src = resumed_round_of(ledger, round_id)
    if not src:
        return "", None
    rows = [d for d in review_events_for_item(ledger, int(item_id))
            if str(d.get("round_id") or "") == src and d.get("ok")]
    return src, (rows[-1] if rows else None)


def _write_item(path: Path, fm: dict, body: str) -> None:
    """Write one item file from a dict its caller already built.

    The module's only other fence-and-dump write, and it cannot hold
    `_unparsed_guard`: it never parses, so it cannot tell a refused read from a
    good one. The invariant lives in its three callers instead — `amend_clause`,
    `settle_amendments` and `orphan_stale_amendments` each parse first, and each
    refuses before reaching here for a file that opens with a fence and parses to
    no keys: `amend_clause` calls `_unparsed_guard` by name since #1349 let it
    seed an empty `fm` from the ledger (before that, an empty `fm` had no
    `acceptance_clauses` to amend and raised on its own), and the other two have
    nothing to write — no pending amendment record to settle, no stale amendment
    to orphan. A file with no opening fence at all is the one shape all three may
    write, which is exactly what `_unparsed_guard` permits: a plain note a writer
    may legitimately give front matter. That is why the refusal guard sits on the
    five writers that dump straight back and this sink still cannot destroy a
    front matter (#1020).

    The lock here covers this sink's own write; the three callers parse outside
    it, so what protects a caller whose parse went stale is `write_item`'s
    re-read inside this critical section — the file's `activity_log` rows are
    merged from disk rather than taken from the caller's dict (#3036). Returns
    False, having written nothing, when the file on disk is the one shape no
    writer may dump over: front matter that will not parse.
    """
    with commit_lock(path) as lock:
        return BW.write_item(path, fm, body, lock=lock)


#: What a vault-surface clause is told when it asks for an amendment (#1987).
#: `automod_amend_clause` ratifies against a code round's graded review; a vault
#: landing has no round, so the route does not exist and the answer has to name
#: the one that does.
VAULT_NO_AMENDMENT_ROUTE = (
    "a vault-surface clause has no amendment route: automod_amend_clause ratifies against "
    "a code round's graded review, and a vault landing has no round. What works: edit the "
    "clause on the backlog item itself, or file a blocker item that says why the clause "
    "cannot be met.")


def amend_clause(item_id: int, clause: int, text: str, reason: str, *,
                 round_id: str, ledger: Path | None = None) -> dict:
    """Replace one acceptance clause the review rung judged unsatisfiable.

    Refuses (ValueError) for a clause no admitted review marked `unsatisfiable`, an index off the
    list, empty text or reason, a clause already amended and awaiting ratification, or a text over
    `CLAUSE_MAX_CHARS` (`clause_within_cap` refuses by name, #5120). Returns the record, state `pending`.

    The second door decides from the STORED TEXT: a stored row that is nothing but a
    placeholder sentinel word (`clause_is_placeholder`) states no condition any diff
    could satisfy, which is the very defect the route exists for, so the arm that
    opens on the grader's word cannot also be the only way to repair a sentinel the
    grader graded as `partial` instead. The third door is the resumed round's: when
    THIS round was opened resuming another round's branch (`resumed_round_of`, so the
    worktree carries that round's commit) and that round's last graded review of THIS
    item marked the same clause index `unsatisfiable`, the amendment is admitted even
    though this round's own grader used another word for the identical clause. The
    record's `basis` names which of the three doors opened, and the next review still
    ratifies or refuses the new text like any other amendment (#4951, #4992).

    An item whose front matter holds no clauses is seeded from the source the
    grader itself read — `acceptance_clauses_of` over the confirmed triage
    event — and that seeded list is what lands on disk, so the index being
    amended is the index the review rung graded (#1349). An item with no
    clause from either source still refuses, and an item whose front matter
    parsed to no keys is never rewritten from the ledger (#1020).
    """
    from scripts.automod import state as S
    ledger = ledger or S.LEDGER_PATH
    path = _item_path(item_id)
    if path is None:
        raise ValueError(f"no backlog item #{item_id} on disk")
    raw = path.read_text(encoding="utf-8")
    fm, body = _split_frontmatter(raw)
    clauses = clean_clauses(stored_clauses := clauses_uncapped(fm.get("acceptance_clauses") or []))
    seeded_from = ""
    if not clauses:
        if _unparsed_guard(path, raw, fm, "amend_clause"):
            raise ValueError(f"item #{item_id} front matter parsed to no keys; refusing to "
                             f"rebuild it from the ledger")
        # The same route `review.item_contract` grades with. An item confirmed
        # on prose acceptance has its contract in the ledger event and none on
        # disk — `record_verdict` writes the parsed list only when it is
        # non-empty — so reading front matter alone left the grader holding a
        # clause the amendment route could not reach, and the refusal it
        # issued unexecutable.
        graded = acceptance_clauses_of(confirmed_verdicts(ledger).get(int(item_id)) or {}, fm)
        if graded:
            clauses, seeded_from = graded, "the confirmed triage acceptance"
    if not clauses:
        raise ValueError(f"item #{item_id} has no acceptance_clauses on disk to amend")
    try:
        idx = int(clause)
    except (TypeError, ValueError):
        raise ValueError(f"clause must be an integer, got {clause!r}")
    if not 1 <= idx <= len(clauses):
        raise ValueError(f"clause {idx} is off the list (item #{item_id} has {len(clauses)})")
    text = clause_within_cap(" ".join(str(text or "").split()), idx)
    reason, reason_dropped = fit_clause(" ".join(str(reason or "").split()))
    if not text or not reason:
        raise ValueError("both the amended clause text and a reason are required")
    review = last_graded_review(ledger, round_id)
    if review is None and str((confirmed_verdicts(ledger).get(int(item_id)) or {})
                              .get("surface") or "") == "vault":
        # Only when no graded code review resolves: a code round's path is
        # untouched. Saying "the review has not judged clause N unsatisfiable"
        # here would be a claim about a review this lookup cannot see.
        raise ValueError(f"item #{item_id} is confirmed on the vault surface and {round_id!r} "
                         f"has no graded code review: {VAULT_NO_AMENDMENT_ROUTE}")
    verdicts = _clause_verdicts(review)
    # Three ways in, one lock. The grader's word `unsatisfiable` is the general door;
    # the second decides from the STORED TEXT, because a clause that is nothing but
    # a sentinel word states no condition for any diff whatever the grader called
    # it, and waiting for that word is what made the repair unreachable. #4951 is
    # the case: the review rung's note read "The graded clause text is the literal
    # string PLACEHOLDER, so it states no condition any diff could satisfy and the
    # contract line is the defect, not the code", the verdict beside it read
    # `partial`, the token `unsatisfiable` appeared nowhere in that gate.json, and
    # the one tool built to replace a sentinel refused to replace one.
    sentinel = clause_is_placeholder(clauses[idx - 1])
    prior_rid, prior_review = "", None
    if verdicts.get(idx) != "unsatisfiable" and not sentinel:
        # The third door, and it is narrow on purpose. The rung may issue its amend
        # instruction from a verdict the PRIOR round's review recorded (`gate.py`'s
        # `contract_refusal` reads any clause graded `unsatisfiable`, and a resumed
        # round reads the instruction off the round directory it inherited), yet
        # until #4992 this door could not hear that verdict: the implementer that
        # obeyed was refused, and the item went to `review_escalated` with the
        # amendment it was told to make still unreachable. Admitting it costs the
        # narrow door nothing it exists to catch, because what makes the prior
        # verdict this round's business is the commit: only a round opened from the
        # prior branch is grading the same file blob, and an implementer still
        # cannot rewrite its own contract on its own grader's soft label — a first
        # `partial`/`unmet` with no `unsatisfiable` on the item anywhere still
        # refuses, on the same wording, naming the same round.
        prior_rid, prior_review = resumed_prior_review(ledger, item_id, round_id)
        if _clause_verdicts(prior_review).get(idx) != "unsatisfiable":
            raise ValueError(f"the review rung has not judged clause {idx} unsatisfiable in round "
                             f"{round_id}; only a clause the grader marked unsatisfiable may be "
                             f"amended")
    if any(int(a.get("clause") or 0) == idx for a in pending_amendments(fm)):
        raise ValueError(f"clause {idx} is already amended and awaiting the next review")
    stamp = now_stamp()
    old = clauses[idx - 1]
    clauses[idx - 1] = text
    store_amended_contract(fm, clean_clauses(clauses), stored_clauses, idx, text)
    own = verdicts.get(idx)
    basis = (
        f"round {prior_rid}, whose branch this round resumed, judged it unsatisfiable "
        f"while this round's own review "
        f"{('graded it ' + own) if own else 'has graded nothing yet'}" if prior_rid else
        ("review judged it unsatisfiable" if own == "unsatisfiable"
         else f"its stored text was the placeholder sentinel {old!r}, which states no "
              f"condition any diff can satisfy"))
    rec = {"clause": idx, "was": old, "now": text, "reason": reason, "round_id": str(round_id),
           "at": stamp, "state": "pending", "basis": basis, **char_drop_field(REASON_CHARS_DROPPED, reason_dropped)}
    fm[AMENDMENTS_KEY] = list(fm.get(AMENDMENTS_KEY) or []) + [rec]
    log = list(fm.get("activity_log") or [])
    log.append(f"**{stamp}** — automod round {round_id} amended clause {idx} ({basis}; awaiting "
               f"ratification by the next review). Was: {old} — Now: "
               f"{text} — Reason: {reason}"
               + (f" — The item held no `acceptance_clauses` on disk; the list was seeded from "
                  f"{seeded_from}, the same route the review rung grades with, and the seeded "
                  f"clause is what was replaced." if seeded_from else ""))
    fm["activity_log"] = log
    fm["updated"] = stamp
    _write_item(path, fm, body)
    return rec


def settle_amendments(item_id: int, round_id: str, *, ratified: bool,
                      note: str = "") -> list[int]:
    """Mark this round's pending amendments ratified or refused. A refusal
    restores the clause text. Returns the clause indices settled."""
    path = _item_path(item_id)
    if path is None:
        return []
    fm, body = _split_frontmatter(path.read_text(encoding="utf-8"))
    clauses = list(fm.get("acceptance_clauses") or [])
    stamp = now_stamp()
    settled: list[int] = []
    for a in fm.get(AMENDMENTS_KEY) or []:
        if not isinstance(a, dict) or a.get("state") != "pending":
            continue
        if str(a.get("round_id") or "") != str(round_id):
            continue
        a["state"] = "ratified" if ratified else "refused"
        a["settled_at"] = stamp
        if note:
            a["note"] = note[:600]
        i = int(a.get("clause") or 0) - 1
        if not ratified and 0 <= i < len(clauses):
            clauses[i] = a.get("was") or clauses[i]
        settled.append(i + 1)
    if not settled:
        return []
    fm["acceptance_clauses"] = clauses
    log = list(fm.get("activity_log") or [])
    verb = "ratified" if ratified else "refused (clause text restored)"
    log.append(f"**{stamp}** — automod review {verb} the amendment of clause(s) "
               f"{', '.join(map(str, settled))} from round {round_id}"
               + (f": {note[:300]}" if note else ""))
    fm["activity_log"] = log
    fm["updated"] = stamp
    _write_item(path, fm, body)
    return settled


_LETTERED = re.compile(r"\(([a-h]|\d{1,2})\)\s+")


def split_inline_lettered(text: str, *, max_chars: int = CLAUSE_MAX_CHARS) -> list[str]:
    """`(a) … ; (b) … ; (c) …` written as one paragraph, into clauses.

    Eleven of the first forty confirmed acceptances enumerated sub-clauses
    inline this way — #544's `(a)`–`(e)` among them — before a clauses field
    existed. Fewer than two markers is prose, not a list. `max_chars=0` splits
    without shortening, for a caller that shortens the rows itself (#5120).
    """
    marks = list(_LETTERED.finditer(str(text or "")))
    if len(marks) < 2:
        return []
    parts: list[str] = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        seg = text[m.end():end].strip().rstrip(";,").strip()
        seg = re.sub(r"\s+(and|plus)$", "", seg)
        if seg:
            parts.append(seg)
    return clean_clauses(parts, max_chars=max_chars)


@dataclass
class Item:
    path: Path
    id: int
    name: str
    status: str
    priority: str
    created: str
    body: str
    board: str = ""
    tags: list[str] = field(default_factory=list)
    # Relations. `parent` is the item this one was split from or found while
    # implementing (persisted from the prose first line by the clustering
    # pass); `group` is the umbrella a member was folded into; `members` are
    # the items an umbrella consolidates. None of these is a status.
    parent: int | None = None
    group: int | None = None
    members: list[int] = field(default_factory=list)
    # The sweep's rank (`record_sweep_verdicts`): `worth` in WORTH_LEVELS,
    # `size` in SIZE_LEVELS, both "" until a sweep has read the item. Read by
    # `rank_key`, which orders every pool. `clause_count` is the contract on
    # disk, so the implement order can prefer a small one without re-reading
    # the file.
    worth: str = ""
    size: str = ""
    clause_count: int = 0

    @property
    def age_days(self) -> int:
        try:
            created = datetime.fromisoformat(self.created.replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            return (datetime.now(timezone.utc) - created).days
        except (ValueError, AttributeError):
            return 0


def _parse_block(block: str) -> dict:
    """A front-matter block as a dict — {} if it is broken or not a mapping.

    The one place this module builds a YAML document, which is why
    `_split_frontmatter` below parses through it rather than holding its own
    `yaml.load` line: `tests/test_dashboard_yaml_loader.py` (#1204) proves the
    loader by counting constructions under a monkeypatch of THIS module's
    `_YamlLoader`, and a second call site would be a second thing to prove.

    Public enough to be the parse every reader that shares
    `app.frontmatter`'s memo hands it, so the shared store never changes which
    scanner a module parses with.
    """
    try:
        return yaml.load(block, Loader=_YamlLoader) or {}
    except yaml.YAMLError:
        return {}


def front_matter_of(path) -> dict:
    """A file's front matter, parsed at most once per process per file version.

    `app.frontmatter`'s chunked prefix read (the same fence rule
    `split_frontmatter` gives the writers) plus the one parse memo, and this
    module's `_parse_block`. The board readers that need only the front matter
    — `owed.owing_items`, `owed.outside_list`, the dashboard's scan — go through
    here instead of `read_text` + `_split_frontmatter`, which was a second and
    third full walk of the board per cycle: measured 2026-11-06, one
    `board_health` call built 11,887 YAML documents for 3,915 files, 7,578 of
    them by `owed` re-reading files `load_item` had already parsed.

    A file with no front matter yields {} exactly as `_split_frontmatter`
    yields an empty dict, and an unreadable file yields {} rather than raising —
    the difference a caller must know about is in the body, which this does not
    return.
    """
    return FM.front_matter_of(path, _parse_block)


def _split_frontmatter(text: str) -> tuple[dict, str]:
    """Split a markdown file into (front matter, body).

    The block is bounded by `app.frontmatter.split_frontmatter` — the first line
    that is exactly `---` — the same rule the MCP writer and the board API now
    use, so the three programs that read and rewrite these files agree on where
    an item ends. The old `text.split("---\\n", 2)` cut at any line that *began*
    with the fence, which a quoted scalar or a markdown rule inside the front
    matter satisfies; and because `update_frontmatter`'s only guard is that an
    empty parse refuses (#1146's triage measured 0 live mis-parses, since
    `yaml.dump` quotes a value holding a fence line rather than emitting one at
    column 0), the exposure here was latent rather than active. It is the shape
    that makes `update_frontmatter`'s re-dump lossy, so it is fixed on the same
    rule as the two readers, not on a fresh one.

    Parses through `_YamlLoader` — libyaml's `CSafeLoader` where libyaml is
    importable, `SafeLoader` where it is not (see the import at the top of the
    file). `yaml.YAMLError` still catches both, and the word has a witness:
    handed one unterminated-quote front matter each, both arms raise
    `yaml.scanner.ScannerError`, a subclass of it, and this function returns the
    same `(dict, body)` from either — `tests/test_dashboard_yaml_loader.py`'s
    `test_unterminated_front_matter_degrades_the_same_under_either_loader`,
    with `test_one_malformed_item_costs_one_item_not_the_whole_board_walk` for
    the consequence: a malformed item costs that item, never the walk, which is
    the shape a loader swap would otherwise make fatal. (The citation that stood
    here named a test no revision of this repo ever contained — #2069 — so the
    claim was unguarded from 2026-09-17 until the round that fixed it, and
    `tests/test_backlog_doc_claims.py` now resolves every test name this module's
    prose cites.)
    """
    block = FM.split_frontmatter(text)
    if block is None:
        return {}, text
    fm = _parse_block(block[0])
    return (fm if isinstance(fm, dict) else {}), block[1]


def _unparsed_guard(path: Path, text: str, fm: dict, writer: str) -> bool:
    """True when a writer must refuse: a fenced file that parsed to no keys.

    The rule `update_frontmatter` documented and carried for itself: "a dict
    that came back empty because the YAML was broken would be written back as
    a file with its frontmatter destroyed". Lifted out of that one caller so
    every writer here that dumps a parsed dict back shares it — `_apply_status`
    and `note_item` did not have it, which is how one status move on a file with
    one unterminated quote left it holding only the keys that writer itself sets
    (`activity_log`, `status`, `tags`, `updated`): everything it did not write was
    gone, and the surviving front-matter text was glued onto the top of the body,
    corrupting the `# ` heading extraction of every later read (#1020).

    Refusing is the whole point, and it is logged: a bare `False` from a writer
    is indistinguishable from "nothing to change", so the operator cannot tell a
    guard from a no-op. A file with no opening fence at all is *not* refused —
    that is a plain note, and a writer may legitimately give it front matter. An
    empty but well-formed block parses to no keys and is refused exactly as
    `update_frontmatter` has always refused it: from here a parse failure is
    indistinguishable from an empty block, and the triage count for the live
    board was zero files in either shape (#1020).
    """
    if text.startswith("---") and not fm:
        logger.warning("%s refused on %s: the file opens with a front-matter "
                       "fence but parsed to no keys — not rewriting it", writer, path)
        return True
    return False


def load_item(path: Path) -> Item | None:
    try:
        fm, body = _split_frontmatter(path.read_text(encoding="utf-8"))
    except OSError:
        return None
    m = re.match(r"^(\d+)[-_]", path.name)
    if not m:
        return None
    name = ""
    for line in body.splitlines():
        if line.startswith("# "):
            name = line[2:].strip()
            break
    return Item(
        path=path, id=int(m.group(1)), name=name or path.stem,
        status=str(fm.get("status", "draft")),
        priority=_level(fm.get("priority"), PRIORITY_LEVELS) or DEFAULT_PRIORITY,
        created=str(fm.get("created", "")), body=body,
        board=str(fm.get("board", "") or ""),
        tags=normalize_tags(fm.get("tags")),
        parent=_int_or_none(fm.get("parent")),
        group=_int_or_none(fm.get("group")),
        members=_ints(fm.get("members")),
        worth=_level(fm.get("worth"), WORTH_LEVELS),
        size=_level(fm.get("size"), SIZE_LEVELS),
        clause_count=len(fm["acceptance_clauses"]) if isinstance(fm.get("acceptance_clauses"), list) else 0,
    )


def _level(v, levels: tuple[str, ...]) -> str:
    s = str(v or "").strip().lower()
    return s if s in levels else ""


def _int_or_none(v) -> int | None:
    try:
        return int(v) if v is not None and str(v).strip() != "" else None
    except (TypeError, ValueError):
        return None


def _take_back(fm: dict) -> bool:
    """Drop the item's owed `decide` entries in place; True if any went.

    Every move that took `needs-human` off (a reopen, a re-triage, an unfold,
    the reconciler putting an item back in a pool) is the loop taking the item
    back, and a decision owed about the parked item is moot once it is not
    parked. Called wherever that tag is removed, so the owed-check job never
    closes an item the loop is working again.
    """
    owed = fm.get("owed")
    if not isinstance(owed, list):
        return False
    kept = [e for e in owed if not (isinstance(e, dict) and e.get("kind") == "decide")]
    if len(kept) == len(owed):
        return False
    if kept:
        fm["owed"] = kept
    else:
        fm.pop("owed", None)
    return True


def update_frontmatter(path: Path, updates: dict, *, activity: str = "",
                       add_tags: tuple[str, ...] = (), remove_tags: tuple[str, ...] = ()) -> bool:
    """Set frontmatter keys on an item without moving its status.

    The one writer for the relation keys (`parent`, `group`, `members`,
    `duplicate_of`). Refuses a file whose YAML did not parse: this writer dumps
    the parsed dict back, and a dict that came back empty because the YAML was
    broken would be written back as a file with its frontmatter destroyed — the
    MCP writer guards the same case with `_yaml_broken`. It is `_unparsed_guard`,
    shared now by every writer in this module that parses and re-dumps. A key set
    to None is removed.

    The whole read-modify-write runs inside `commit_lock(path)` — read, guard,
    take-back, key edits, tag edits, stamp and replace — because this is the
    writer every other job in the system calls (`owed.add_owed`, the cluster
    triage, the gate's amendment route), and a lock taken only around the write
    would leave the read that decides what to write looking at a file another
    lane had already replaced (#3036).
    """
    with commit_lock(path) as lock:
        text = path.read_text(encoding="utf-8")
        fm, body = _split_frontmatter(text)
        if _unparsed_guard(path, text, fm, "update_frontmatter"):
            return False
        changed = False
        # Take-back first, on the item as it was: the caller's own `owed` update
        # below is what the item should end with. Run after it, the take-back
        # erased the decide entries a single call both wrote and untagged — the
        # 2026-09-27 migration lost five that way.
        if NEEDS_HUMAN_TAG in remove_tags and _take_back(fm):
            changed = True
        for k, v in (updates or {}).items():
            if v is None:
                if k in fm:
                    del fm[k]
                    changed = True
            elif fm.get(k) != v:
                fm[k] = v
                changed = True
        raw_tags = fm.get("tags")
        tags = normalize_tags(raw_tags)
        new_tags = [t for t in tags if t not in remove_tags] + [t for t in add_tags if t not in tags]
        if new_tags != tags or (add_tags or remove_tags) and not isinstance(raw_tags, list):
            fm["tags"] = new_tags
            changed = True
        if not changed and not activity:
            return False
        stamp = now_stamp()
        if activity:
            log = list(fm.get("activity_log") or [])
            log.append(f"**{stamp}** — {activity}")
            fm["activity_log"] = log
        fm["updated"] = stamp
        return BW.write_item(path, fm, body, lock=lock)


def all_items(boards: tuple[str, ...] | None = DEFAULT_BOARDS, *,
              backlog_dir: Path | None = None) -> list[Item]:
    """Every item on `boards`, whatever its status — including a status
    outside `PIPELINE_STATUSES`, which is the one thing `open_items` cannot
    show you and the reason the rescue below needs its own walk.

    `backlog_dir` defaults to the module's `BACKLOG_DIR`, which is bound at
    import; a reader that resolves the vault at call time (the dashboard)
    passes its own."""
    wanted = {b.lower() for b in boards} if boards else None
    out = []
    seen: set[str] = set()
    root = backlog_dir or BACKLOG_DIR
    for path in sorted(root.glob("*.md")):
        seen.add(str(path))
        item = _load_item_cached(path)
        if not item:
            continue
        if wanted is not None and item.board.lower() not in wanted:
            continue
        out.append(item)
    _forget_vanished(root, seen)
    return out


# path -> ((mtime_ns, size, inode), parsed Item or None). The board is ~1,400
# files and housekeeping alone walked it ~13 times a pass, each walk a YAML
# parse per file; an item changes a few times a day. Keyed like
# `state.ledger_rows`: every writer here rewrites the file (new mtime, usually
# a new size), and a rename or replace is a new inode. The stat is taken
# BEFORE the read, so a write landing in between leaves the cached version
# older than what was parsed and the next walk parses again — the safe way
# round. Never shared: a hit hands back a copy (`_item_copy`), so a caller
# that appends to `item.tags` cannot change what the next walk sees.
_items_cache: dict[str, tuple[tuple[int, int, int], "Item | None"]] = {}
# path -> times this process parsed it. Instrument for
# `tests/test_backlog_item_cache.py`, like `state._rows_reads`.
_items_parses: dict[str, int] = {}


def _item_copy(item: "Item | None") -> "Item | None":
    if item is None:
        return None
    return _dc_replace(item, tags=list(item.tags), members=list(item.members))


def _load_item_cached(path: Path) -> "Item | None":
    key = str(path)
    try:
        st = path.stat()
    except OSError:
        _items_cache.pop(key, None)
        return None
    version = (st.st_mtime_ns, st.st_size, st.st_ino)
    cached = _items_cache.get(key)
    if cached is not None and cached[0] == version:
        return _item_copy(cached[1])
    item = load_item(path)
    _items_parses[key] = _items_parses.get(key, 0) + 1
    _items_cache[key] = (version, item)
    return _item_copy(item)


def _forget_vanished(root: Path, seen: set[str]) -> None:
    """Drop cache entries for files under `root` the walk no longer found."""
    prefix = str(root).rstrip("/") + "/"
    for key in [k for k in _items_cache if k.startswith(prefix) and k not in seen
                and "/" not in k[len(prefix):]]:
        _items_cache.pop(key, None)


def open_items(boards: tuple[str, ...] | None = DEFAULT_BOARDS, *,
               backlog_dir: Path | None = None) -> list[Item]:
    """Open items, restricted to `boards` unless it is None."""
    return [i for i in all_items(boards, backlog_dir=backlog_dir) if i.status in OPEN_STATUSES]


def _ledger_rows(ledger: Path) -> list[dict]:
    """Every row of the promotions ledger, decoded at most once per change.

    Delegates to `scripts.automod.state.ledger_rows`, which caches the decoded
    file against its (mtime_ns, size, inode). The reason: one cold
    `_backlog()` + `_automod()` read the file **57 times** and ran
    `json.loads` 331,569 times over a 6,317,811-byte ledger (measured
    2026-09-17 04:44Z; the item's filed numbers at triage were 55 calls,
    3.79 s cumulative and 318,670 loads over 6,286,192 bytes — the same
    defect, a 45 KB younger file). `board_health`, `board_flow` and
    `scorecard.compute` ask ~55 filtered questions per cycle (triage verdicts,
    gate findings, review records, spawn events, sweep verdicts, grouping), and
    each question used to decode all 4,808 lines again. Post-fix that cycle is
    1 read; `tests/test_backlog_ledger_cache.py` asserts it.

    The rows are shared read-only objects: filter and copy, do not mutate.
    """
    from scripts.automod import state as S

    return S.ledger_rows(Path(ledger))


def _ledger_rows_merged(ledger: Path) -> list[dict]:
    """The live ledger's rows plus the `promotions-archive-*.jsonl.gz` rotations
    beside it, oldest month first and the live rows last.

    Opt-in at this level. #3612 made the readers `board_health` and the queues are
    built from — `triaged_ids`, `released_ids`, `held_confirmations`,
    `implement_outcomes` — ask for it by DEFAULT, so "was this item ever judged"
    outlives a rotation; what still reads the live file alone is a reader whose
    answer is about a window (`landed_items_trailing`, `board_flow`), where the
    archived rows are by construction outside it. Why the narrow read was the
    default for everything:
    `LEDGER_ARCHIVE_AGE_DAYS = 14` (`scripts/groundskeeper/retention-sweep.py`)
    rolls a row out of `promotions.jsonl` after two weeks, so a confirmation
    older than that stops resolving — which is right for the pool (an item that
    has sat confirmed for 14 days is not the loop's next job) and wrong for a
    grader, which is asked months later whether a landing satisfied a contract
    triage wrote before the sweep ran. Widening the pool readers is #3179's scope
    ruling, not its change; measured 2026-10-23, 1,469 items have a `confirmed`
    row only in the archives and every one of their backlog files already reads
    `status: done`, so today the pool loses no work to the narrow read.
    """
    from scripts.automod import state as S

    return S.ledger_rows_merged(Path(ledger))


def _ledger_read_count(ledger: Path) -> int:
    """Times this process asked the ledger for its rows. The instrument
    `tests/test_backlog_ledger_cache.py` measures; see `state.ledger_read_count`.
    """
    from scripts.automod import state as S

    return S.ledger_read_count(Path(ledger))


def _ledger_cache_clear() -> None:
    """Forget the decoded ledger and the read counters. For tests, and for a
    ledger replaced out-of-band by something that did not go through
    `state.append_event`."""
    from scripts.automod import state as S

    S.ledger_rows_reset()
    _derived_cache.clear()


def _ledger_events(ledger: Path, event: str, *, require_item: bool = True,
                   merged: bool = False) -> list[dict]:
    """Rows of one event type. `require_item=False` for the event types that
    are about a round rather than an item — `gate` carries a `round_id` and no
    `item_id`, and the default filter drops it silently.

    `merged=True` asks the rotations too (`_ledger_rows_merged`); the default is
    the live file alone, which is what every pool, board and status reader wants.
    The predicates below are shared by both, so an archived row is filtered by
    exactly the rules a live one is.

    Filters `_ledger_rows`, so the file is read and decoded at most once per
    change no matter how many event types ask. The predicates are exactly the
    ones this function applied when it decoded the file itself: a missing ledger
    is `[]`, a malformed line is skipped, not raised. One deliberate hardening:
    a line that parses as JSON but is not an object used to be returned and then
    crash its caller on `.get`; it is now dropped by the shared decoder.

    The filtered lists are memoised against a token naming the bytes they were
    filtered from (`_events_token`), and that memo became load-bearing the moment
    `merged=True` arrived: a merged read filters 66,587 rows where the live file
    holds 20,872, and `implement_outcomes` asks this function a question per item.
    Measured on the live store, taking the readers archive-aware WITHOUT the memo
    took a cold dashboard cycle from 9.28 s to 16.65 s — past the 14.77 s budget of
    `test_one_cold_dashboard_cycle_beats_the_budget`, and the warm/cold ratio node
    with it. With the memo the cycle costs what it cost before.
    """
    key = (str(ledger), event, bool(require_item), bool(merged))
    before = _rows_fingerprint(ledger, merged)
    rows = _ledger_rows_merged(ledger) if merged else _ledger_rows(ledger)
    after = _rows_fingerprint(ledger, merged)
    stable = before == after
    if stable:
        hit = _events_cache.get(key)
        if hit is not None and hit[0] == before:
            return list(hit[1])           # a copy: a caller may sort or append
    out: list[dict] = []
    for d in rows:
        if d.get("event") != event:
            continue
        if require_item and d.get("item_id") is None:
            continue
        out.append(d)
    if stable:
        if len(_events_cache) > 512:      # far more than one cycle asks: one per pair
            _events_cache.clear()
        _events_cache[key] = (before, out)
    return list(out)


# `{(ledger, event, require_item, merged): (fingerprint, filtered_rows)}`. The
# fingerprint is what makes a hit safe; see `_rows_fingerprint`. Cleared wholesale past
# 512 keys, which is far more than one board cycle asks (one key per event/merged pair).
_events_cache: dict[tuple, tuple[tuple, list[dict]]] = {}


def _rows_fingerprint(ledger: Path, merged: bool) -> tuple:
    """The bytes a filtered list could have been built from: the live file's stat plus,
    when `merged`, one `(name, mtime_ns, size)` per rotation.

    The live triple is exactly the key `state.ledger_rows` caches by, so this memo can
    never be fresher or staler than the decode underneath it — including the case
    `test_a_write_from_another_process_invalidates_the_cache` measures, an append by
    another process, which moves the size and so moves the fingerprint. The archive
    triple is the key `state._archive_cache` keys its gzip cache by, so a fold that
    lands a new month or rewrites one cannot be served rows from the rotation that
    used to sit there.

    An unanswerable fingerprint is `("unreadable", ...)`, which differs from any stored
    tuple — costing a re-filter, never a stale answer.
    """
    def one(path: Path):
        try:
            st = path.stat()
            return (path.name, st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return (path.name, None, None, None)

    from scripts.automod import state as S
    try:
        target = Path(ledger)
        archives = tuple(sorted(one(p) for p in S.ledger_archives(target))) if merged else ()
        return (one(target), archives, merged)
    except Exception:  # noqa: BLE001 - a broken probe must not answer from the memo
        return ("unreadable", str(ledger), merged)


_ACCEPTANCE_PLACEHOLDERS = {"none", "n/a", "na", "not applicable", "null", "nil", "no"}


def acceptance_text(value) -> str:
    """The acceptance check as recorded, or "" when the model wrote a placeholder.

    The first cut of the verdict prompt spelled the not-confirmed case as
    `else: ->`, and the model copied the template's own closing bracket
    verbatim: #229 was recorded with acceptance `->`. The guard in
    `select_confirmed` did `.strip("-")`, which leaves `>` — truthy — so a
    `confirmed` verdict written the same way would have handed the
    implementer `>` as its contract. A check is only a check if it has words
    in it, and a lone placeholder word is not a check either.
    """
    s = " ".join(str(value or "").split()).strip()
    if not re.search(r"[A-Za-z0-9]", s):
        return ""
    if s.strip(" -<>()[].:'\"").lower() in _ACCEPTANCE_PLACEHOLDERS:
        return ""
    return s


#: The stand-in word a triage turn writes when it means "fill this in later", and
#: the state it leaves behind. #4951's clause 1 is the word `PLACEHOLDER`: the
#: grader handed it wrote that the clause "states no condition any diff could
#: satisfy", booked the verdict `partial` — a word the amendment route does not
#: read — and the item has since spent a review attempt on two consecutive rounds
#: while the code it asked for sat complete on a branch.
#:
#: The vocabulary is owed.py's `_PLACEHOLDER_NAMES`, the list that already
#: recognises a follow-up filed under the name `TODO`, DERIVED by import rather
#: than copied so the two cannot drift apart at their next encounter, plus
#: `fixme`. `owed` is imported lazily because `owed` imports this module.
_CLAUSE_SENTINEL_EXTRA = frozenset({"fixme"})
_SENTINEL_ROW_TOKEN = re.compile(r"[a-z0-9]+(?:[-/][a-z0-9]+)*")


def clause_sentinel_words() -> frozenset:
    """The words that, alone on a clause row, state no condition at all."""
    from scripts.automod import owed as _O
    return frozenset(_O._PLACEHOLDER_NAMES) | _CLAUSE_SENTINEL_EXTRA


def clause_is_placeholder(row) -> bool:
    """True when a clause row says nothing but a stand-in word, e.g. `PLACEHOLDER`.

    Whole-row, never a substring: `the placeholder fixture is renamed` is a real
    requirement and stays graded byte-for-byte, which is the same false-positive
    bar the sibling trailer filter holds (see
    `test_a_clause_that_only_names_a_trailer_label_survives_byte_for_byte`). A row
    that repeated or mixed sentinel words — `PLACEHOLDER PLACEHOLDER`, the shape a
    numbered row folds into inside `clean_clauses` — counts as one sentinel, as
    does any spelling that survives case folding, an enumerator or trailing
    punctuation.
    """
    s = _LEADING_ENUMERATOR_RX.sub("", str(row or ""), count=1).lower()
    words = _SENTINEL_ROW_TOKEN.findall(s)
    if not words:
        return False
    vocab = clause_sentinel_words()
    if " ".join(words) in vocab:
        return True
    return all(w in vocab or w.replace("/", "-") in vocab for w in words)


def sentinels_only(clauses) -> str:
    """The first row of `clauses` when NOTHING but sentinels are in it; else "".

    An empty list answers `""` — an item with no rows is the reader's prose
    fallback case, not this guard's. Deciding on the whole list and not per row is
    deliberate: a sentinel dropped out of a MIXED contract renumbers the
    survivors, and both the grader and the amendment route address a clause by the
    index the review rung graded (#1349).
    """
    rows = list(clauses or [])
    if not rows or not all(clause_is_placeholder(r) for r in rows):
        return ""
    return " ".join(str(rows[0]).split())


#: A verdict trailer written as if it were a clause: `HUMAN_CLAUSES: none`,
#: `SPAWNED: none`. `record_verdict` takes those two things as SEPARATE parameters
#: (`human_clauses=`, `spawned=`) and keeps them out of `acceptance_clauses` on purpose,
#: so a row like this in that list is malformed input, not a requirement — and no diff can
#: satisfy the string `HUMAN_CLAUSES: none`, so the grader cannot address it: `review.py`
#: synthesises a `partial` for an unaddressed clause, `partial` blocks, and #3341 has been
#: refused twice on nothing else while all three of its real clauses graded `met`
#: (SM_20261026_004219 clause rows 4 and 5, note "not addressed by the grader").
#:
#: The value has to BE a placeholder, and that is the whole scope of this filter:
#: `SPAWNED: #401 #402` is a real record of what a round filed, and `the ruling the
#: HUMAN_CLAUSES section defers` is a real requirement, so dropping any row that merely
#: names a label would silently delete a graded requirement — the false-positive risk
#: `POST_LANDING_RX`'s comment above recites for its own filter. One placeholder set
#: (`_ACCEPTANCE_PLACEHOLDERS`, beside `acceptance_text`) is shared by both guards, which
#: is why a bare `- 'none'` already died here and `- 'HUMAN_CLAUSES: none'` did not: the
#: punctuation strip that catches the first leaves the second intact.
#:
#: It lives down here, beside the set it reads, and NOT beside `clean_clauses` (its only
#: caller): the Step 2.5 section of `~/obsidian/skills/autonomy-data-pipeline/SKILL.md`
#: cites `backlog.py` line numbers that `tests/test_skill_stranded_ruled_sets.py` derives
#: from this file, and a line inserted above the `WITNESS_MAX_BYTES` constant moves those
#: cites and reds that guard — measured, not assumed: 11 lines added above it shifted the
#: constant 1328 -> 1333 and three of its nodes failed at the gate. Keep a guard of this
#: kind below that constant, or re-point the skill's cites in the same change.
_TRAILER_CLAUSE_RX = re.compile(
    r"^\s*(?:[-*]\s*|\d+[.)]\s*)?(HUMAN_CLAUSES|SPAWNED)\s*[:=]\s*(.+)$",
    re.IGNORECASE)


def trailer_placeholder_row(row: str) -> bool:
    """True for `<trailer label>: <placeholder>` and for nothing else."""
    m = _TRAILER_CLAUSE_RX.match(row)
    if not m:
        return False
    value = " ".join(m.group(2).split()).strip(" -<>()[].:'\"").lower()
    return value in _ACCEPTANCE_PLACEHOLDERS


# ── #3897: an owed entry has to name a demand ───────────────────────────────────
#
# A triage verdict's own payload reaches a contract as clause rows. #3504's
# `acceptance_clauses` is six: its two real clauses plus `human_clauses:[`,
# `spawned`, `findings_filed_to` and `item_id`, and its `human_clauses` are
# `1.` and `1]}],` — each of which `owed.add_owed` booked, so the closed item
# carried two phantom owed entries that cost an owed-check turn apiece to
# re-discharge, out of the per-tick capacity #2055 bounded. #2687, #2474, #2933,
# #3616 and #3654 carry the same shape, and the fragments arrive as separate
# array items from the model/JSON-salvage, BEFORE any backlog code sees them —
# which is why this sits in `clean_clauses`, the one funnel both the writer and
# every reader pass through, and not in `split_clause_lines` or the YAML writer.
# `trailer_placeholder_row` above cannot catch any of it: its regex needs a
# `HUMAN_CLAUSES`/`SPAWNED` label with a PLACEHOLDER VALUE, and the value `[`
# strips to `""`, which is not in `_ACCEPTANCE_PLACEHOLDERS`. That filter's
# scope limit (the value must BE a placeholder) is deliberate and stays; this is
# the other half — a row that names no requirement at all.
#
# SHAPE, never length, because a false positive here silently deletes a real
# requirement from grading: #3504's clause 2 ends mid-sentence on a bare backtick
# (`…, all carrying `) where the JSON salvage cut it, and any length floor would
# eat that clause along with the junk. Two arms reject; a path-like token rescues
# from both, because a clause naming a file is about something. The rescue reuses
# `_PATH_TOKEN` (line 351), the tokeniser the write rail already uses to decide
# what counts as a path, so the two guards cannot disagree about the shape.
#
# Lives beside `trailer_placeholder_row`, below `WITNESS_MAX_BYTES`, for the
# line-cite reason that comment recites — do not move it above that constant.
_ALNUM_RUN_RX = re.compile(r"[A-Za-z0-9]{4,}")
# `spawned`, `item_id`, `entity:`, `human_clauses:[`, and #3616's
# `human_clauses_<64-hex>…` cache key are all ONE lowercase identifier wearing
# whatever colon, bracket or comma the salvage left on it. Case-sensitive on
# purpose: a bare UPPERCASE `SPAWNED` row is a header the contract keeps
# byte-for-byte (`test_a_clause_that_only_names_a_trailer_label_survives_byte_for_byte`),
# and the rows that leaked are every one of them lowercase.
_BARE_KEY_FRAGMENT_RX = re.compile(r"[a-z_][a-z0-9_]*\Z")
_LEADING_ENUMERATOR_RX = re.compile(r"^\s*(?:[-*+]|\d{1,2}[.)])\s+")
_KEY_PUNCT = ":=,.;[]{}()<>`\"'|*!?"


def _bare_key_fragment(text: str) -> bool:
    """True when `text` is one lowercase identifier and nothing else.

    Stripped first: the `1.` / `-` enumerator a clause row carries, then the
    punctuation a spliced key arrives wearing (`human_clauses:[`, `entity:`,
    `spawned,`). A candidate with a space in it can never match, so no sentence
    is ever called a key.
    """
    s = _LEADING_ENUMERATOR_RX.sub("", text, count=1).strip()
    return bool(_BARE_KEY_FRAGMENT_RX.match(s.strip(_KEY_PUNCT)))


def names_a_demand(value) -> bool:
    """True when `value` could be a requirement, False for a spliced payload key.

    Rejects a candidate with NO path-like token AND no alphanumeric run of four
    or more (`1.`, `1]}],`, `--rep`, `or`, the punctuation orphan #3205 carries),
    or one that is a bare lowercase payload-key fragment (`spawned`, `item_id`,
    `entity:`, `human_clauses:[`, a `<label>_<hex>` cache key). A candidate
    naming a path is kept whatever else it looks like, and so is everything else
    — the guard is shape-based, so a truncated clause like #3504's
    `…, all carrying ` survives byte-for-byte.

    Both readers of a contract call this, and so does the writer of an owed
    entry (`owed.add_owed`, `owed.derived_entries`), which is the point: a string
    refused as a clause cannot be booked as owed either. One measurement, both
    sides read it.
    """
    s = " ".join(str(value or "").split())
    if _PATH_TOKEN.search(s):
        return True
    if not _ALNUM_RUN_RX.search(s):
        return False
    return not _bare_key_fragment(s)


_ID_RE = re.compile(r"#?(\d{1,6})\b")


def parse_spawned(value) -> list[int]:
    """Item ids from a `SPAWNED:` value — `#401, #402`, `401 402`, `none`."""
    s = " ".join(str(value or "").split()).strip()
    if not s or s.strip(" -<>()[].:'\"").lower() in _ACCEPTANCE_PLACEHOLDERS:
        return []
    out: list[int] = []
    for m in _ID_RE.finditer(s):
        i = int(m.group(1))
        if i not in out:
            out.append(i)
    return out


def parse_spawned_line(text: str) -> list[int]:
    """The LAST `SPAWNED:` line in a turn's text, for turns with no verdict
    block (the implementer's report)."""
    found = ""
    for line in (text or "")[-8000:].splitlines():
        if line.strip().upper().startswith("SPAWNED:"):
            found = line.strip()[8:]
    return parse_spawned(found)


def existing_ids(ids) -> list[int]:
    """The subset of `ids` that exist on disk, any status. What the model says
    it filed is a claim; the file is the fact. An id the model invented — or
    meant to file and ran out of room before doing — is dropped, and the
    caller records it as unverified rather than as a link to nothing."""
    out: list[int] = []
    for i in ids:
        try:
            i = int(i)
        except (TypeError, ValueError):
            continue
        if any(BACKLOG_DIR.glob(f"{i}-*.md")):
            out.append(i)
    return out


def item_by_id(item_id: int) -> Item | None:
    """The item with this id, any status and board, or None."""
    for path in sorted(BACKLOG_DIR.glob(f"{int(item_id)}-*.md")):
        item = load_item(path)
        if item is not None:
            return item
    return None


def max_item_id() -> int:
    """The highest id on disk right now. Taken BEFORE a worker turn so the
    ids it claims afterwards can be split into what it created and what it
    merged into (see `split_claimed`)."""
    top = 0
    for path in BACKLOG_DIR.glob("*.md"):
        m = re.match(r"^(\d+)[-_]", path.name)
        if m:
            top = max(top, int(m.group(1)))
    return top


def split_claimed(claimed, *, id_floor: int, self_id: int) -> tuple[list[int], list[int]]:
    """`(spawned, merged)` from the ids a turn claims under SPAWNED.

    Mechanical, not self-reported: an id above the floor recorded before the
    turn is an item this turn created; an id at or below it is an item that
    already existed — a write-time merge (`backlog_write_task` answered
    `merged_into`), or the model citing an item it found. Both are filed
    findings, neither is a spawn. #370's finished row listed itself and a
    pre-existing #221 as spawns, which is what this separates.
    """
    present = existing_ids(claimed)
    spawned = [i for i in present if i > int(id_floor)]
    merged = [i for i in present if i <= int(id_floor) and i != int(self_id)]
    return spawned, merged


# ── One automatic second life ───────────────────────────────────────────────
#
# A spent attempt parked the item `draft` + `needs-human` and a person swept
# the pile by hand: ~35 items a week, and 42 of the 67 that were reopened
# later landed. The mark is a `backlog_retriage` row. Every reader of an
# item's triage or implement history ignores rows at or before its latest
# mark, so a re-triaged item is untriaged and unattempted again — it goes
# back through triage, gets a new contract (or retires), and has a fresh
# attempt count. `RETRIAGE_CAP` bounds it: the second spend is a human's, as
# it always was. See `retriage_spent_items`.
RETRIAGE_TAG = "re-triage"
RETRIAGE_CAP = 1


def retriage_marks(ledger: Path, *, with_archives: bool = False) -> dict[int, float]:
    """`{item_id: ts}` of each item's latest `backlog_retriage` row.

    `with_archives=True` reads the rotations too, and it exists for the merge on
    the other side: widening `confirmed_verdicts` makes an archived confirmation
    resolvable again, so if the `backlog_retriage` mark that voided it stayed
    archive-blind the merge would resurrect a contract the item already failed
    once (#3179 clause 3). The two halves are widened together for that reason.
    `max(ts)` makes this idempotent in a duplicate row and in the order the files
    are read.
    """
    marks: dict[int, float] = {}
    for d in _ledger_events(ledger, "backlog_retriage", merged=with_archives):
        i = int(d["item_id"])
        marks[i] = max(marks.get(i, 0.0), float(d.get("ts") or 0))
    return marks


#: The contract text a re-triage deleted from the item, stored on its mark row by
#: `retriage_spent_items` (`backlog.py:8132`, written at `backlog.py:8203`). The ONLY
#: clause text that survives a void: `gate.json` keeps a clause COUNT, and a `review`
#: row keeps per-clause verdicts
#: keyed by index with no clause text — so `Gate.contract_void_mark` reading this key
#: is what lets a round still be graded after the item stopped carrying a contract.
RETRIAGE_PREVIOUS_CLAUSES_KEY = "previous_clauses"


def retriage_mark_rows(ledger: Path, *,
                       with_archives: bool = False) -> dict[int, dict]:
    """`{item_id: the latest backlog_retriage ROW}` — `retriage_marks` with its payload.

    `retriage_marks` answers "when" and drops the row, which is fine for the
    precedence readers but leaves the one thing a voided contract can still be
    graded on unread: `previous_clauses`, written by `retriage_spent_items` at the moment
    the clauses were deleted, when the item's own front matter and its `verdict:
    confirmed` row were both still there to be read. `gate.json` stores only a
    clause COUNT and a `review` row only index-keyed verdicts, so a row read here
    is the sole surviving TEXT of the contract a round was graded on.

    Latest by `ts`, like `retriage_marks`, so a duplicate row and a file order
    cannot change the answer.
    """
    rows: dict[int, dict] = {}
    for d in _ledger_events(ledger, "backlog_retriage", merged=with_archives):
        i = int(d["item_id"])
        if i in rows and float(rows[i].get("ts") or 0) >= float(d.get("ts") or 0):
            continue
        rows[i] = d
    return rows


def _after_mark(d: dict, marks: dict[int, float]) -> bool:
    """Whether a row counts: no mark for its item, or written after it."""
    m = marks.get(int(d["item_id"]))
    return m is None or float(d.get("ts") or 0) > m


def is_declined_row(d: dict) -> bool:
    """A `backlog_implement` row a slot wrote without starting a turn: the item
    was held by another slot, or its red tree healed at pickup. Written as
    `phase: declined`; the in-flight declines written before that phase existed
    were `skipped` rows carrying `held_by`. No attempt began, so no reader of
    an item's attempt — its history, its latest phase — may count one."""
    phase = str(d.get("phase") or "")
    return phase == "declined" or (phase == "skipped" and bool(d.get("held_by")))


def implement_history(ledger: Path, marks: dict[int, float] | None = None, *,
                      with_archives: bool = True) -> dict[int, list[dict]]:
    """`{item_id: [backlog_implement rows]}` in ledger order, counting from the
    item's last re-triage mark, with every attempt a landing drain refused
    removed.

    `_run_and_record` writes `started` and then, when `DrainActive` refuses
    the turn before it runs, `skipped`. Read raw, the item's latest row is
    `skipped` — no round, no stop reason — and `implement_outcomes` fell
    through to `spent` for a turn that never ran. That was a quiet loss while
    a spend parked the item; with re-triage a spend discards its contract. So
    a `skipped` row takes its `started` with it — only when that `started` is
    the item's latest row and from the same slot, since a skip with no
    `started` of its own must not erase the previous attempt.

    A `declined` row (`is_declined_row`: a slot that never started a turn —
    the item was in another slot's hands, or its red tree had healed) is not
    part of any attempt and is left out entirely.

    `with_archives` (default True, #3612) reads the `promotions-archive-*.jsonl.gz`
    rotations beside the ledger too, and the re-triage mark lookup is widened in the
    same breath so a mark and the rows it voids are always judged over the same
    population. An attempt is a fact about the past: the retention sweep moving a
    round's rows out of the live file (#2043's 14-day window, 2,905 rows on
    2026-10-31) must not hand that item a fresh attempt because the record of the
    old one rotated. Live rows are read LAST, so for an item present in both the
    live row is the later one — see `state.ledger_rows_merged`.
    """
    marks = retriage_marks(ledger, with_archives=with_archives) if marks is None else marks
    out: dict[int, list[dict]] = {}
    for d in _ledger_events(ledger, "backlog_implement", merged=with_archives):
        if not _after_mark(d, marks):
            continue
        rows = out.setdefault(int(d["item_id"]), [])
        if is_declined_row(d):
            continue
        if str(d.get("phase") or "") == "skipped":
            last = rows[-1] if rows else {}
            if (str(last.get("phase") or "") == "started"
                    and (not d.get("slot") or not last.get("slot")
                         or d.get("slot") == last.get("slot"))):
                rows.pop()
            continue
        rows.append(d)
    return {iid: rows for iid, rows in out.items() if rows}


def _reverted_commits(ledger: Path, *, merged: bool = False) -> set[str]:
    """`state.reverted_commits` over this ledger: every promoted commit a
    rollback took off `main`, including the ones a `reset` removed without
    naming them. `merged=True` (#3612) asks the rotations too, so a rollback of
    a promotion whose rows have aged out of the live file is still a rollback."""
    from scripts.automod import state as S
    return S.reverted_commits(_ledger_rows_merged(ledger) if merged
                              else _ledger_rows(ledger))


def _live_promoted_rounds(ledger: Path) -> set[str]:
    reverted = _reverted_commits(ledger)
    return {str(d.get("round_id") or "") for d in
            _ledger_events(ledger, "promoted", require_item=False)
            if d.get("round_id") and str(d.get("commit") or "") not in reverted}


def _round_bound_item(rid: str) -> int | None:
    """The item a round's `run_spec.yaml` binds, or None when it binds nothing.

    `round.start` writes `run_spec["item"] = {"id": int(item_id)}` only `if
    item_id` (`scripts/automod/round.py:123-124`), so an item-less round has no
    mapping and holds no item — the half that keeps `live_rounds_by_item`
    bounded. The same join `autocode._orphan_round` (`workers/sources/autocode.py:1366`),
    `round._run_gate` (`scripts/automod/round.py:328`) and `promote._regate_after_move`
    (`scripts/automod/promote.py:1333`) already walk. Unreadable or unparseable
    means None: a spec that cannot be read cannot name an item.
    """
    from scripts.automod import state as S
    import yaml
    try:
        spec = yaml.safe_load(
            (S.ROUNDS_DIR / str(rid) / "run_spec.yaml").read_text(encoding="utf-8")) or {}
        bound = (spec.get("item") or {}).get("id")
        return None if bound is None else int(bound)
    except (OSError, TypeError, ValueError, yaml.YAMLError):
        return None


def live_rounds_by_item(item_ids) -> dict[int, str]:
    """{item_id: what is live} for every automod round or vault land RUNNING now, keyed by ITEM.

    The two mid-round guards reach a round through the `round_id` on the item's
    own implement rows, so a terminal row with `round_id: null` leaves them
    nothing to ask about and the item was released while its own landing was
    still writing — 104 of the 1228 `backlog_implement` rows measured at triage
    on 2026-11-26 are terminal with a null round id (101 `finished`, 3
    `infra_failed`), and `retriage_spent_items` wrote its mark over those
    landings (#4610). This is the same question asked from the other side. The
    marker RECORDS cannot answer it alone: `state.write_gate_marker` stores
    pid/started_at/started_iso/head/by and `state.write_land_marker` stores
    pid/started_at/started_iso/by, neither with an item id, so each live marker
    is joined back to its item through that round's `run_spec.yaml`.

    Three sources, each with its own liveness test, none of them a bare
    directory: `gate_in_progress`/`land_in_progress` refuse a dead or recycled
    pid (#3926), `vault_land_in_progress` refuses a pid that is gone, and
    `current.json` is only live while the guardian has a record in it. A vault
    landing is keyed by item from the moment it starts
    (`state.write_vault_land_marker(item_id=…)`, #4583), so it needs no join and
    is asked for directly by id — which is why this takes `item_ids`: 95 of
    those 104 rows are `surface=vault`, and for them the marker is already the
    right shape. A round whose spec names no item contributes nothing.

    Read-only, and never unlinks a stale marker: whether that gate finished or
    died is the reader's call, exactly as in `state.gate_in_progress`.
    """
    from scripts.automod import state as S
    import os
    ids = {int(i) for i in item_ids}
    if not ids:
        return {}
    out: dict[int, str] = {}
    for rid in sorted(os.listdir(S.ROUNDS_DIR)) if S.ROUNDS_DIR.is_dir() else []:
        try:
            if not (S.gate_marker_path(rid).exists() or S.land_marker_path(rid).exists()):
                continue
            kind = "gate" if S.gate_in_progress(rid) else (
                "landing" if S.land_in_progress(rid) else "")
        except OSError:  # noqa: BLE001 — an unreadable marker is not a running round
            continue
        if not kind:
            continue
        iid = _round_bound_item(rid)
        if iid is not None:
            out.setdefault(iid, f"round {rid} {kind}")
    try:
        current_rid = str((S.read_current() or {}).get("round_id") or "")
    except Exception:  # noqa: BLE001
        current_rid = ""
    if current_rid:
        iid = _round_bound_item(current_rid)
        if iid is not None:
            out.setdefault(iid, f"round {current_rid} named by current.json")
    for iid in ids:
        try:
            if S.vault_land_in_progress(item_id=iid):
                out.setdefault(iid, "vault land in flight")
        except Exception:  # noqa: BLE001 — unsure is not a hold: the marker is the fact
            continue
    return out


def items_with_unfinished_rounds(ledger: Path, *,
                                 history: dict[int, list[dict]] | None = None,
                                 count_kept_promotions: bool = True) -> set[int]:
    """Items whose attempt is not over, whatever `implement_outcomes` reads.

    `implement_outcomes` answers "is another attempt owed"; it reads `spent`
    for a turn in flight (`started` with nothing after), for a round whose
    turn has ended while its detached landing waits for idle, re-gates or —
    with the chamber — waits for a settle, and for a promotion not yet swept.
    None of those may be unfolded or re-triaged: the umbrella would close
    under its own landing, the item would be re-judged under a change about to
    go live. So, an item is mid-round when its latest row is `started`, when
    any of its rounds promoted and was not reverted (the settle sweep or a
    person owns it), or when its latest round is named by `current.json`,
    still has a worktree, or has a live gate or land marker. Fails closed.

    An item whose rows carry no `round_id` at all has no latest round to ask
    about, so it is held by the other half of the question — `live_rounds_by_item`
    (#4610). The bounded half matters as much as the hold: with no live marker
    and no `current.json` round naming it, a round-less `finished` row releases
    the item exactly as it always did, so a turn that never opened a round never
    freezes its item in this predicate.

    `count_kept_promotions=False` (#4629) is the same predicate with ONE arm taken
    out, for the reader that asks "is a round of this item still RUNNING". The arm is
    the promotion whose commit no rollback took off `main`, and a kept landing
    satisfies it forever: #4616, `in_progress` with nothing running on 2026-11-27
    because the round that landed it as `c077eead` is an ancestor of HEAD and will be
    one for the rest of the store's life, which is the state Alan's 2026-09-13 ruling
    at the head of `desired_statuses` forbids ("`in_progress` means a round is running
    and nothing else"). Everything else answers identically under both readings — the
    latest `started` row, `current.json`, the standing worktree, the live gate and land
    markers, and `live_rounds_by_item`. The promotion arm's other half moves neither
    way either: a commit a rollback DID name has already left `_live_promoted_rounds`,
    so this parameter changes nothing for a rolled-back round, and `implement_outcomes`
    stays the only thing that decides one (`rolled_back` while its retry budget is
    left, never a park). The default stays ON: the reaper and the re-triage pass ask
    "is this attempt still open", and for them a promoted change the sweep has not
    filed is not.
    """
    from scripts.automod import state as S, worktree as W
    history = implement_history(ledger) if history is None else history
    live_promoted = _live_promoted_rounds(ledger) if count_kept_promotions else set()
    try:
        current_rid = str((S.read_current() or {}).get("round_id") or "")
    except Exception:  # noqa: BLE001
        current_rid = ""
    out: set[int] = set()
    roundless: list[int] = []
    for iid, rows in history.items():
        if str(rows[-1].get("phase") or "") == "started":
            out.add(iid)
            continue
        rids = [str(r["round_id"]) for r in rows if r.get("round_id")]
        if not rids:
            roundless.append(iid)
            continue
        if any(r in live_promoted for r in rids) or rids[-1] == current_rid:
            out.add(iid)
            continue
        try:
            if (W.worktree_path(rids[-1]).exists() or S.gate_in_progress(rids[-1])
                    or S.land_in_progress(rids[-1])):
                out.add(iid)
        except Exception:  # noqa: BLE001 — unsure means unfinished
            out.add(iid)
    out |= set(live_rounds_by_item(roundless))
    return out


def items_being_gated_or_landed(ledger: Path, *,
                                history: dict[int, list[dict]] | None = None) -> set[int]:
    """Items whose latest round has a gate or a landing RUNNING right now.

    Narrower than `items_with_unfinished_rounds`, and for a different reader:
    `ready_confirmed`. The reaper re-gates a round whose grader could not be
    reached (`autocode._regate_if_unreviewed`) and lands one whose gate passed,
    both after the turn is over — and until that process ends the item's
    outcome still reads `external`, which is a re-offer. A second round on an
    item whose first is minutes from landing is the duplicate work the rescue
    exists to avoid. Live markers only, never a bare worktree: a marker dies
    with its process, while a worktree an abort failed to remove would hold
    the item out of the pool for good. Unreadable means not held.

    The item's own `round_id` is how it finds "its latest round", so an
    implement row that reported `round_id: null` — a vault land keyed by item,
    or a code turn whose round-start row is missing — was invisible here even
    with the landing running. Those items go through `live_rounds_by_item`,
    which asks the live markers and the item-keyed vault land marker directly
    (#4610); it holds the same rule this docstring always stated, because it
    consults marker liveness and nothing else. A vault land in flight is a
    landing running right now by definition (`state.vault_land_in_progress` is
    live only while the writing process is), and a round named by
    `current.json` is one the promoter has not finished observing. With no live
    marker and no `current.json` round naming it, a round-less item is not held
    here either.
    """
    from scripts.automod import state as S
    history = implement_history(ledger) if history is None else history
    out: set[int] = set()
    roundless: list[int] = []
    for iid, rows in history.items():
        rids = [str(r["round_id"]) for r in rows if r.get("round_id")]
        if not rids:
            roundless.append(iid)
            continue
        try:
            if S.gate_in_progress(rids[-1]) or S.land_in_progress(rids[-1]):
                out.add(iid)
        except Exception:  # noqa: BLE001
            continue
    out |= set(live_rounds_by_item(roundless))
    return out


def triaged_ids(ledger: Path, *, with_archives: bool = True) -> dict[int, str]:
    """{item_id: verdict} for items with a TERMINAL verdict.

    `incomplete` is deliberately not one: an item whose triage ran out of
    budget is not triaged, it is waiting for a bigger budget. Rows before a
    re-triage mark do not count.

    Nor is a row whose `verdict_source` is "none" (#2394). Such a row records
    that the triage turn produced no verdict block — an instrument failure, not
    a measurement — and admitting it here is what silently retired items: the
    word in `verdict` was never rendered by anything. A genuine `unverifiable`
    carries source "structured" or "regex" and still parks the item exactly as
    before; only the un-rendered one is ignored.

    `with_archives` (default True, #3612) answers over the live ledger PLUS the
    `promotions-archive-*.jsonl.gz` rotations beside it, which is what makes a
    verdict a permanent fact rather than a 14-day one. The retention sweep folds
    rows older than `LEDGER_ARCHIVE_AGE_DAYS = 14` out of the live file, so on
    2026-10-30 the first item to live past the window (#2796, one
    `backlog_triage` row dated 2026-10-16T00:08:30Z) lost its only evidence and
    `board_health` moved it from `.draft.triaged` to `.draft.pool` — instructing
    the triage sweep to re-read work that had already landed, and refusing the
    fold's neutrality proof from then on. Live rows are read LAST
    (`state.ledger_rows_merged`), so a live row for an item always resolves ahead
    of an archived one; the re-triage mark lookup is widened in the same breath,
    or an archived mark would void a live verdict that outlived it.
    """
    marks = retriage_marks(ledger, with_archives=with_archives)
    seen: dict[int, str] = {}
    for d in _ledger_events(ledger, "backlog_triage", merged=with_archives):
        verdict = d.get("verdict", "")
        if str(d.get("verdict_source") or "") == NO_MEASUREMENT_SOURCE:
            seen.pop(int(d["item_id"]), None)
            continue
        if verdict in VERDICTS and _after_mark(d, marks):
            seen[int(d["item_id"])] = verdict
    return seen


def no_measurement_attempts(ledger: Path) -> dict[int, dict]:
    """{item_id: {"count": n, "last_session": sid}} for non-budget triage turns
    that produced no verdict block, since the item's last re-triage mark.

    The bound #2394 needs: a missing measurement must be retryable, but not
    retryable forever, or one permanently broken item re-burns a triage turn
    every pass and nothing else gets looked at. Rows before a re-triage mark do
    not count, so a mark written beside an item's own round restarts the count
    from zero exactly as it reopens the verdict.
    """
    marks = retriage_marks(ledger)
    out: dict[int, dict] = {}
    for d in _ledger_events(ledger, "backlog_triage"):
        if str(d.get("verdict_source") or "") != NO_MEASUREMENT_SOURCE:
            continue
        if not _after_mark(d, marks):
            continue
        i = int(d["item_id"])
        e = out.setdefault(i, {"count": 0, "last_session": ""})
        e["count"] += 1
        e["last_session"] = str(d.get("session_id") or "") or e["last_session"]
    return out


def incomplete_counts(ledger: Path) -> dict[int, int]:
    """How many times each item's triage has run out of budget, since its
    last re-triage mark."""
    marks = retriage_marks(ledger)
    counts: dict[int, int] = {}
    for d in _ledger_events(ledger, "backlog_triage"):
        if d.get("verdict") == INCOMPLETE and _after_mark(d, marks):
            i = int(d["item_id"])
            counts[i] = counts.get(i, 0) + 1
    return counts


def confirmed_verdicts(ledger: Path, *, with_archives: bool = False) -> dict[int, dict]:
    """{item_id: latest `confirmed` triage event}. The event carries the
    ACCEPTANCE the implementer is held to. A confirmation before a re-triage
    mark is a contract the item has already failed once; it does not count.

    `with_archives=True` reads the `promotions-archive-*.jsonl.gz` rotations too,
    which is what lets a grader reach an acceptance the 14-day sweep has rolled
    out of the live file (#3179). Unset — the default, and every pool, board and
    status reader — the live file alone, exactly as before. The mark lookup is
    widened in the same breath, because an archived confirmation voided by an
    archived mark must stay void; and "latest" is decided by `ts` rather than by
    which file a row arrived in, so a newer live confirmation cannot be
    overwritten by an older archived one however the merge orders the files."""
    marks = retriage_marks(ledger, with_archives=with_archives)
    out: dict[int, dict] = {}
    for d in _ledger_events(ledger, "backlog_triage", merged=with_archives):
        if d.get("verdict") != "confirmed" or not _after_mark(d, marks):
            continue
        i = int(d["item_id"])
        if i in out and float(out[i].get("ts") or 0) > float(d.get("ts") or 0):
            continue
        out[i] = d
    return out


def human_only_ids(ledger: Path) -> dict[int, str]:
    """{item_id: acceptance} for confirmed items only a human can land."""
    return {i: ev.get("acceptance", "") for i, ev in confirmed_verdicts(ledger).items()
            if is_human_only(ev.get("acceptance"))}


# One attempt per item is the rule. What the rule was missing is that some
# rounds never reach a verdict at all — and a round that was refused at the
# door, ran out of clock, or never started is not a judgment on the item.
# Triage has recorded budget exhaustion as `incomplete` since #229 ("the item
# comes back once"); implement never got the same rule, and paid for it six
# times in seventeen attempts.
#
# Each re-offer is capped, because `select_confirmed` takes the OLDEST ready
# item: an uncapped re-offer is re-picked every round for as long as the cause
# persists, starving everything behind it.
# (`external` no longer includes a red tree: since 2026-09-24 the `tests` rung
# passes on failures that predate the round and files a `red-tree` item.)
EXTERNAL_RETRY_CAP = 3       # a blocker surviving four rounds is an incident
INCOMPLETE_RETRY_CAP = 1     # triage's rule: it comes back once
ROLLED_BACK_RETRY_CAP = 1    # the work is gone with the branch; one redo
# The review rung found the premise sound and the implementation or tests
# short. Two re-offers: the third round is the one where author and grader
# have disagreed twice, and another run will not resolve that — a human will.
REVIEW_RETRY_CAP = 2
# A round LANDED and its own finalizer said a clause was not met. One more
# go, told which clauses; the branch is gone with the landing.
PARTIAL_RETRY_CAP = 1
# An infra failure is not a verdict on the item, so it is charged to a budget of
# its own and never to the one above. These two caps exist only to stop the
# churn (the same oldest-item starvation as every cap here), and each is set
# against the shape of the incident that found them — 2026-09-23 19:35, the
# stack restarted and #1220 was claimed three times in 65 s while the primary
# still loaded, every claim dying on `All connection attempts failed`:
#   * `INFRA_RETRY_CAP` counts DISTINCT outages (`_infra_outage`). Two bad boots
#     re-offer; the third is an engine a person has to look at, because on a
#     fresh boot each time the claim was legitimately worth making and something
#     is systematically wrong with the box.
#   * `INFRA_ROW_CAP` counts raw rows, because the collapse below is per BOOT,
#     and a backend process that stays up while its engine answers /health but
#     drops every stream would otherwise produce charges forever. The 09-23
#     incident wrote three rows under one boot, so the ceiling sits just above
#     that — a fourth row from one boot is a different failure than the outage,
#     and it is no longer something to re-offer blind.
INFRA_RETRY_CAP = 1          # two outages re-offer; the third parks the item
INFRA_ROW_CAP = 4            # rows 1-4 from one boot re-offer; the fifth parks
# The reason `implement_outcomes` gives when the INFRA budget is what parks an
# item. It is a constant because `desired_statuses` matches it as a prefix: that
# function writes the board's `status_moved` reason, and the one it wrote for
# every `spent` verdict — "its one unattended attempt is spent" — is the exact
# sentence this item exists to stop being said about an item that never spent
# anything. Matching prose is brittle, so both halves live here and the prefix
# match is pinned by `test_an_infra_park_is_not_reported_as_a_spent_attempt`.
INFRA_PARK_PREFIX = "every implement turn this item got failed on the stack being down"


def infra_parked(detail: str) -> bool:
    """Whether a `spent` verdict's detail is the infra park, not a spent attempt."""
    return str(detail or "").startswith(INFRA_PARK_PREFIX)

# The text `settle_orphaned_turns` writes into the row it is forced to invent
# (`workers/sources/autocode.py`), carrying the boot stamp it read from
# `_backend_boot_ts()`. It is the only outage identity a historical row has, so
# the collapse reads it back out rather than asking the process that died.
_BACKEND_RESTART_STAMP = re.compile(
    r"backend restarted at (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)")

# Stop reasons that mean the turn ran out of room rather than reaching a
# conclusion. #446 committed 757 lines and was killed by the wall clock
# fourteen seconds before its `automod_gate` call.
INCOMPLETE_STOP_REASONS = {"turn_timeout", "max_turns"}


def gate_duration_stats(ledger: Path, *, last: int = 20) -> dict:
    """How long a FULL gate takes now: `{"n", "median_s", "p90_s"}` over the
    newest `last` of them, or `{"n": 0}` with no history.

    A number a round is told has to be measured where it is read. The
    implement prompt said "the first `automod_gate` by minute 30; after minute
    40 start nothing you cannot gate" and the gate tool said "seven to twelve
    minutes", both written while a gate took five to eight. By 2026-09-18 the
    median was 995 s — the suite had tripled, two rounds queue for it at depth
    2, and the grader shares an engine with four turns — and every round lost
    to its clock that day started its gate between minute 37 and minute 45.

    A full gate is one run of the ladder (it starts at `preflight`) whose
    `tests` rung ran the whole suite — not `REUSED`, not the partial re-run of
    changed files a re-gate gets — and that reached the `review` rung. Timed
    from the first rung's start to the last rung's end, so the wait for the
    suite lock is in it: that wait is part of what the round's clock pays.
    """
    runs: dict[str, list[list[dict]]] = {}
    for d in _ledger_events(ledger, "gate", require_item=False):
        rid = str(d.get("round_id") or "")
        if not rid:
            continue
        per_round = runs.setdefault(rid, [])
        if d.get("rung") == "preflight" or not per_round:
            per_round.append([])
        per_round[-1].append(d)
    timed: list[tuple[float, float]] = []
    for per_round in runs.values():
        for run in per_round:
            tests = next((e for e in run if e.get("rung") == "tests"), None)
            if tests is None or not any(e.get("rung") == "review" for e in run):
                continue
            detail = str(tests.get("detail") or "")
            if tests.get("skipped") or detail.startswith("REUSED") or "(partial" in detail:
                continue
            start = float(run[0].get("ts") or 0) - float(run[0].get("seconds") or 0)
            end = float(run[-1].get("ts") or 0)
            if end > start > 0:
                timed.append((end, end - start))
    timed.sort()
    secs = sorted(s for _, s in timed[-max(1, int(last)):])
    if not secs:
        return {"n": 0}
    mid = len(secs) // 2
    median = secs[mid] if len(secs) % 2 else (secs[mid - 1] + secs[mid]) / 2
    return {"n": len(secs), "median_s": round(median, 1),
            "p90_s": round(secs[min(len(secs) - 1, int(0.9 * (len(secs) - 1) + 0.5))], 1)}


def _last_gate_per_round(ledger: Path, *, merged: bool = False) -> dict[str, dict]:
    """The event that last JUDGED each round: the rung that ended its most
    recent gate run, or a landing that failed after the gate had passed.

    The ladder short-circuits, so the last gate event of a failed run is the
    failing rung and of a passing run is `drill`. A `land_failed` comes later
    than either and supersedes it — a round can pass every rung and still be
    refused at landing because `main` moved again underneath it, and that
    refusal is what decides whether the item's attempt was spent. Ordered by
    `ts`, because the two event types are filtered out of the ledger
    separately and file order is lost in the merge.

    `merged=True` asks the rotations too (#3612): a round's last gate event is a
    fact about that round, and the retention sweep folding it out of the live
    file must not change what the item's attempt is read as.
    """
    def build() -> dict[str, dict]:
        rows = (_ledger_events(ledger, "gate", require_item=False, merged=merged)
                + _ledger_events(ledger, "land_failed", require_item=False, merged=merged))
        rows.sort(key=lambda d: float(d.get("ts") or 0))
        last: dict[str, dict] = {}
        for d in rows:
            rid = str(d.get("round_id") or "")
            if rid:
                last[rid] = d
        return last
    # Memoised on the ledger's fingerprint (`_ledger_memo`): `implement_outcomes`
    # asks this once per externally blocked item, and each ask sorted ~51k rows.
    return dict(_ledger_memo("last_gate_per_round", ledger, merged, build))


def gate_passed_unlanded_rounds(ledger: Path, *, merged: bool = False) -> set[str]:
    """Rounds whose last gate run passed every rung and that were never
    promoted and never recorded a `land_failed`: the landing did not happen,
    which is not a judgment on the change.

    Every way a landing can FAIL writes a `land_failed` row. What writes
    nothing is a landing that never ran or was killed outright — #1179's was
    ended by `timeout 120` around a foreground `round land`, the reaper
    closed the round a second after the turn, and the item read as `spent`
    with nine green rungs and a kept branch. `drill` is the ladder's last
    rung, so an ok `drill` as the round's last gate event is a full pass.
    """
    promoted = {str(d.get("round_id") or "") for d in
                _ledger_events(ledger, "promoted", require_item=False, merged=merged)}
    return {rid for rid, ev in _last_gate_per_round(ledger, merged=merged).items()
            if ev.get("event") == "gate" and ev.get("ok") and str(ev.get("rung")) == "drill"
            and rid not in promoted}


def externally_blocked_rounds(ledger: Path, *, merged: bool = False) -> set[str]:
    """Rounds whose final gate attempt failed on a condition they did not cause.

    Every case is about something other than the diff: `preflight` when the
    live tree is dirty or HEAD has moved under it, `review` when the grader
    could not be reached, and a `land_failed` the promoter or `round.py` marks
    external. An empty diff ("no changes to promote") is a preflight failure
    that IS the round's own, and deliberately does not carry the flag.

    The `tests` rung no longer sets it (2026-09-24). A red tree used to fail the
    rung with the flag, re-offer the item and kill the round — 157 rounds in a
    week, 21 of which ever landed. Now a failure that reproduces at base, or
    passes a repeat run (#1196), PASSES the rung with `pre_existing_failures` /
    `flaky_node_ids` recorded and a `red-tree` item filed, so the red-tree
    `external` verdict disappears by construction. Old ledger rows still carry
    the flag on a `tests` event and are read exactly as before.
    """
    return {rid for rid, ev in _last_gate_per_round(ledger, merged=merged).items()
            if not ev.get("ok") and ev.get("external_blocker")}


def _external_budget_left(ledger: Path, item_id: int, round_id: str, attempts: int, *,
                          merged: bool = False) -> bool:
    """Whether an externally blocked round may still be re-offered.

    A gate-side block (a dirty or moved live tree, an unreachable grader; a
    red tree in rows written before 2026-09-24, when the `tests` rung still
    flagged one) is capped on the item's attempts, as it always was. A landing
    that failed AFTER the gate passed is capped on its own count instead:
    #1204 (2026-09-17) passed nine rungs on its fifth attempt — three earlier
    ones refused by a skip-marker precheck, one lost to a backend restart —
    and the promoter then gave up waiting for a 37-minute scheduled task. At
    `attempts > EXTERNAL_RETRY_CAP` that read as `spent`, and a finished,
    graded change went back to triage. Attempts other causes consumed say
    nothing about whether the landing will work next time.
    """
    last = _last_gate_per_round(ledger, merged=merged).get(round_id) or {}
    if last.get("event") != "land_failed":
        return attempts <= EXTERNAL_RETRY_CAP
    rounds = {str(d.get("round_id") or "")
              for d in _ledger_events(ledger, "backlog_implement", merged=merged)
              if int(d.get("item_id") or 0) == int(item_id)}
    failed = sum(1 for d in _ledger_events(ledger, "land_failed", require_item=False,
                                           merged=merged)
                 if d.get("external_blocker") and str(d.get("round_id") or "") in rounds)
    return failed <= EXTERNAL_RETRY_CAP


def review_retry_rounds(ledger: Path, *, merged: bool = False) -> dict[str, dict]:
    """`{round_id: gate event}` for rounds whose last gate attempt was refused
    by the review rung with the premise judged sound — the implementation or
    its tests fell short. The findings ride the event (`review_findings`)
    because `gate.json` dies with the worktree."""
    return {rid: ev for rid, ev in _last_gate_per_round(ledger, merged=merged).items()
            if not ev.get("ok") and ev.get("review_retry")}


def review_unsound_rounds(ledger: Path) -> dict[str, dict]:
    """Rounds the review rung refused because the ITEM's premise is unsound.
    No retry helps; the item goes to a human with the grader's summary."""
    return {rid: ev for rid, ev in _last_gate_per_round(ledger).items()
            if not ev.get("ok") and ev.get("review_premise_unsound")}


def review_events_for_item(ledger: Path, item_id: int, *,
                           merged: bool = False) -> list[dict]:
    """Every `review` event for rounds this item's implement turns opened,
    oldest first — since its last re-triage mark, whose new contract numbers
    its clauses afresh (a clause 2 refused before it is a different clause).
    `merged=True` (#3612) asks the rotations too, so an item's graded history
    does not shrink when a round's rows age out of the live file."""
    mark = retriage_marks(ledger, with_archives=merged).get(int(item_id), float("-inf"))
    # Both scans go through per-fingerprint indexes (`_implement_rows_by_item`,
    # `_review_rows_by_round`): `implement_outcomes` asks this once per item.
    rids = {str(d.get("round_id") or "")
            for d in _implement_rows_by_item(ledger, merged).get(int(item_id), ())
            if d.get("round_id") and float(d.get("ts") or 0) > mark}
    rids.discard("")
    by_round = _review_rows_by_round(ledger, merged)
    rows = [d for rid in rids for d in by_round.get(rid, ())
            if float(d.get("ts") or 0) > mark]
    rows.sort(key=lambda d: float(d.get("ts") or 0))
    return rows


def review_disagreement(ledger: Path, item_id: int, *,
                        merged: bool = False) -> int | None:
    """The clause index two consecutive blocking reviews both flagged, or None.

    The early exit from the author/grader loop: when the same clause comes
    back unmet on two successive reviews, the author has twice believed it
    satisfied and the grader has twice disagreed. A third round re-runs the
    same disagreement; a human resolves it.
    """
    blocking = [d for d in review_events_for_item(ledger, item_id, merged=merged)
                if d.get("blocking")]
    if len(blocking) < 2:
        return None
    prev, last = blocking[-2], blocking[-1]
    # Two refusals of the SAME commit are one refusal delivered twice — the
    # duplicated gate of 2026-09-11, which parked #578 as a "disagreement"
    # the author had never been shown. Rows without a head predate the field
    # and keep the old reading.
    if prev.get("head") and last.get("head") and prev["head"] == last["head"]:
        return None
    def flagged(ev: dict) -> set[int]:
        # A `partial` the grader wrote as `met` and Python downgraded for
        # missing evidence is not the grader disagreeing with the author —
        # it is the grader agreeing without receipts. #860's clause 8 ("the
        # suite exits 0") was downgraded on both reviews, once for the test
        # node and once for the path, and would have parked the item as a
        # disagreement nobody had.
        return {int(c.get("clause") or 0) for c in (ev.get("clauses") or [])
                if c.get("verdict") in ("unmet", "partial", "unsatisfiable")
                and not c.get("downgraded")}
    both = flagged(last) & flagged(prev)
    both.discard(0)
    return min(both) if both else None


def rolled_back_rounds(ledger: Path, *, merged: bool = False) -> set[str]:
    """Rounds that promoted and were then reverted by the guardian.

    Nothing else joins these two facts: the promotion carries the round id and
    the rollback carries only the commit, so an unattended round that landed
    and was reverted spent its item and left no trace on it. Every rollback
    this loop has performed has been a false positive, which is the argument
    for re-offering rather than against it — and the landing deletes the
    branch, so the redo really is a redo. The guardian tag holds the tree.
    """
    reverted = _reverted_commits(ledger, merged=merged)
    return {str(d.get("round_id") or "") for d in
            _ledger_events(ledger, "promoted", require_item=False, merged=merged)
            if str(d.get("commit") or "") in reverted and d.get("round_id")}


def _never_ran(ev: dict) -> bool:
    """A `finished` event from a turn that never reported completion.

    `run_prompt_in_session` returns `stop_reason=None` when the stream closed
    without a `done` frame — the backend was down, the connection dropped.
    #392's session holds one user message and nothing else; it was recorded as
    that item's one attempt one second after it started. Newer runs record
    `infra_failed` outright, but this reads the same fact off the old shape so
    history heals without a backfill.
    """
    # The key must be PRESENT and null, not merely absent. `execute` always
    # records `stop_reason`, so an explicit null is the producer saying the
    # stream closed without a `done` frame; a missing key is some other writer
    # whose shape we should not be interpreting. Absence falls through to
    # `spent`, which is the status quo and the safe direction.
    return ("stop_reason" in ev and ev["stop_reason"] is None
            and not ev.get("num_turns"))


def _is_infra_row(ev: dict) -> bool:
    """Whether one implement row says the WORLD failed rather than the round.

    The same fact `workers.maintenance.classify` already answers for the queue
    layer (`_TRANSIENT`, "A failure of the world, not of the item: worth exactly
    one more try", whose pattern literally contains `all connection attempts
    failed`). The implement ledger had no equivalent: it filed both shapes into
    the one `attempts` counter, which is why one reboot spent three items.
    """
    phase = str(ev.get("phase") or "")
    return phase == "infra_failed" or (phase == "finished" and _never_ran(ev))


def _infra_outage(ev: dict) -> str:
    """Which outage one infra row is a product of — the key that collapses them.

    A backend restart is not one failure per claim, it is one failure that every
    claim in the window reports. On 2026-09-23 19:35 the stack came back,
    autocode re-claimed #1220 every ~65 s while the primary was still loading its
    95 GiB table, and the three rows counted as three attempts on an item allowed
    one. So the charge is per outage, and the outage is named by the row:

      * `backend_boot` — the epoch stamp of the backend process that wrote it,
        put there by both producers (`settle_orphaned_turns` and `execute`'s
        dropped-stream branch). One boot, one charge;
      * failing that, the boot stamp inside a `settle_orphaned_turns` error
        string, so rows written before this field existed still collapse;
      * failing that, the row's own timestamp — its OWN charge, deliberately, so
        a writer that never names its outage can never launder an unlimited run
        of re-offers past the caps.

    Both the field and the text resolve to the SAME string (the boot rendered as
    the UTC stamp `settle_orphaned_turns` writes), because the real incident had
    one boot named two ways: its first row came from `settle_orphaned_turns` and
    carries the stamp in prose, the next two came from `execute` and carry the
    epoch field. A key that differed by producer would have counted that one
    outage as three.
    """
    boot = ev.get("backend_boot")
    if boot not in (None, ""):
        try:
            return f"restart:{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(float(boot)))}"
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    for err in (ev.get("errors") or [])[:5]:
        m = _BACKEND_RESTART_STAMP.search(str(err))
        if m:
            return f"restart:{m.group(1)}"
    # `ts` first: it is the sub-second float `append_event` stamps every row
    # with, and `created_at` is second-precision on this writer, so three claims
    # inside one second would otherwise collapse into a charge they did not earn.
    stamp = ev.get("ts") or ev.get("created_at")
    return f"row:{stamp}"


def implement_outcomes(ledger: Path, *, with_archives: bool = True) -> dict[int, tuple[str, str]]:
    """`{item_id: (verdict, detail)}` for every item an implement turn touched.

    `verdict` is one of `spent`, `reopened`, `external`, `incomplete`,
    `infra`, `rolled_back`, `review_retry`, `partial` — where everything but
    `spent` means the item is offered again. `external` never comes from a red
    tree in a new row: the `tests` rung passes on pre-existing failures since
    2026-09-24 (see `externally_blocked_rounds`). Exposed rather than folded into
    `implemented_ids` because the reason is worth putting in front of the
    next round: a re-offer whose branch still exists, or whose work was
    reverted, is not a fresh start.

    History restarts twice. Rows at or before a re-triage mark are ignored,
    so a re-triaged item is not in this table until it is attempted again.
    And a human `reopen_item` resets the attempt count: it used to reset only
    the latest row, so an item reopened after four external blocks read
    `n = 5` on its first new round and every cap below was already spent.
    A turn a landing drain refused before it ran is not an attempt at all
    (see `implement_history`).

    `n` counts ROUNDS THAT RAN. An infra row (`_is_infra_row`) is not one, and
    since #1430 it is not charged to `n` at all: it is charged once per outage
    to a budget of its own, capped by `INFRA_RETRY_CAP` and `INFRA_ROW_CAP`.
    Before that split the shared counter meant the 2026-09-23 19:35 restart —
    three claims in 65 s against a primary that was still booting, no round ever
    opened for any of them — was read as three attempts and spent #1220 and #654
    outright. `settle_orphaned_turns` writes "not counted as an attempt" onto
    the victim's own file; this is the line that makes the sentence true.

    `with_archives` (default True, #3612) takes the whole table from the live
    ledger PLUS the `promotions-archive-*.jsonl.gz` rotations beside it, down
    through `implement_history` and every round helper consulted below. An
    attempt is a fact about the past, so `LEDGER_ARCHIVE_AGE_DAYS = 14` must not
    be able to hand an item a fresh budget because the record of its last one
    rotated: the fold planned for 2026-10-31 moved 2,905 rows, and 136 items had
    their ONLY triage row among them. #1975's owed ruling (2026-10-02) left this
    branch open — archive-aware readers or an accepted `triaged`→`pool` flip —
    and #3612 takes the readers, because the other branch means the loop
    re-offering work it has already paid for.
    """
    history = implement_history(ledger, with_archives=with_archives)
    latest: dict[int, dict] = {}
    attempts: dict[int, int] = {}
    # Budget deaths counted on their own. The incomplete rule used to read the
    # shared attempt count as `n <= 1 + INCOMPLETE_RETRY_CAP`, which re-offered
    # a second budget death as well — three rounds for "it comes back once".
    # #575 died at 151 iterations, was re-offered, and its second round was
    # heading for the same wall on the same test file. Counting incompletes
    # alone keeps "once" true without spending it on an unrelated earlier
    # verdict (an external block, say).
    incompletes: dict[int, int] = {}
    # Same lesson, applied to infra: the count that gates an infra re-offer is
    # this item's OWN outage count, not the shared attempt count the branch
    # beside it was reaching for. Keyed by `_infra_outage`, so three claims
    # inside one boot are one charge and three boots are three.
    outages: dict[int, set] = {}
    infra_rows: dict[int, int] = {}
    # The verdict each round last received, and when its turn (or the reaper's
    # resume of it, `round_resume_finished`) last ended: a refusal that arrived
    # after that is one the author never saw (`_verdict_unseen`).
    last_gate = _last_gate_per_round(ledger, merged=with_archives)
    turn_ends = _round_turn_ends(ledger, merged=with_archives)
    for iid, rows in history.items():
        for d in rows:
            latest[iid] = d
            phase = str(d.get("phase") or "")
            if phase == "reopened":
                attempts[iid] = 0
                incompletes[iid] = 0
                outages[iid] = set()
                infra_rows[iid] = 0
            elif _is_infra_row(d):
                outages.setdefault(iid, set()).add(_infra_outage(d))
                infra_rows[iid] = infra_rows.get(iid, 0) + 1
            elif phase == "finished":
                attempts[iid] = attempts.get(iid, 0) + 1
                if (str(d.get("stop_reason") or "") in INCOMPLETE_STOP_REASONS
                        or _verdict_unseen(d, last_gate, turn_ends)):
                    incompletes[iid] = incompletes.get(iid, 0) + 1

    blocked = externally_blocked_rounds(ledger, merged=with_archives)
    unlanded = gate_passed_unlanded_rounds(ledger, merged=with_archives)
    # Capped on its own count, like an external landing failure: how many of
    # this item's rounds ended that way, not how many attempts it has used.
    unlanded_counts: dict[int, int] = {}
    for d in _ledger_events(ledger, "backlog_implement", merged=with_archives):
        if d.get("phase") == "finished" and str(d.get("round_id") or "") in unlanded:
            unlanded_counts[int(d["item_id"])] = unlanded_counts.get(int(d["item_id"]), 0) + 1
    reverted = rolled_back_rounds(ledger, merged=with_archives)
    review_retry = review_retry_rounds(ledger, merged=with_archives)
    promoted_ev = {str(d.get("round_id") or ""): d for d in
                   _ledger_events(ledger, "promoted", require_item=False,
                                  merged=with_archives)}
    promoted = set(promoted_ev)
    ungated = ungated_rescued_rounds(ledger, merged=with_archives)
    out: dict[int, tuple[str, str]] = {}
    for iid, ev in latest.items():
        phase = str(ev.get("phase") or "")
        rid = str(ev.get("round_id") or "")
        n = attempts.get(iid, 0)
        if phase == "reopened":
            out[iid] = ("reopened", str(ev.get("reason") or "reopened by a human"))
            continue
        # A promotion is a verdict however the turn ended. #278 died at
        # `max_turns` and the observer's ambient follow-up gated and landed it
        # anyway; without this the incomplete rule below would re-offer a
        # change that is already in `main` and the next round would redo it.
        # Only a rollback reopens a landed item, and that is the next branch.
        if rid and rid in promoted and rid not in reverted:
            # ...unless the round's own finalizer said a clause was not met.
            # That is a landed change that did not finish the job, and the
            # honest move is one more round told which clauses, not a closed
            # item and not a park.
            unmet = unmet_clauses(ev.get("outcome"))
            # A round the reaper gated because its turn never did: that turn's
            # `not_met` was written before any gate saw the change, and the
            # review rung grading the landed change all `met` answers it
            # (`settled_landings` closes the item on the same grading).
            if unmet and rid in ungated and code_review_outcome(
                    ledger, rid, merged=with_archives):
                unmet = []
            if unmet and n <= 1 + PARTIAL_RETRY_CAP:
                sha = str(promoted_ev[rid].get("commit") or "")[:8]
                out[iid] = ("partial",
                            f"round {rid} landed as {sha or '?'} but its own outcome reported "
                            f"clause(s) {unmet} not met; the branch is gone with the landing, "
                            f"so start from live main")
                continue
            out[iid] = ("spent", "")
            continue
        if rid and rid in reverted and n <= ROLLED_BACK_RETRY_CAP:
            # The landed commit outlives the rollback: the guardian tags the
            # tree it reverted, and a squashed round's working history is kept
            # at `refs/automod/rounds/<round>` (a one-commit round has no ref;
            # its commit is the whole of it). A round told "the branch is gone"
            # redoes work that is one cherry-pick away.
            sha = str((promoted_ev.get(rid) or {}).get("commit") or "")
            out[iid] = ("rolled_back",
                        f"round {rid} landed as `{sha[:12] or '?'}` and the guardian reverted "
                        f"it; that commit still exists (the guardian tag holds it, and a "
                        f"squashed round's history is at `refs/automod/rounds/{rid}`), so "
                        f"cherry-pick it onto live main in the new round rather than "
                        f"redoing the work")
            continue
        # Set when the infra budget is what parks the item, so the final
        # fallthrough can say so: `spent` with no reason is the sentence that
        # sent #1220 to draft as "its one unattended attempt is spent", and on
        # an infra park it would be a lie — nothing about this item was judged.
        park = ""
        if _is_infra_row(ev):
            n_out = len(outages.get(iid, ()))
            n_rows = infra_rows.get(iid, 0)
            errs = "; ".join(str(e)[:120] for e in (ev.get("errors") or [])[:2])
            if n_out <= 1 + INFRA_RETRY_CAP and n_rows <= INFRA_ROW_CAP:
                out[iid] = ("infra",
                            f"the turn never reported completion{': ' + errs if errs else ''}"
                            f" ({n_rows} infra row(s) = {n_out} outage(s); the item's "
                            f"{n} real attempt(s) are untouched)")
                continue
            park = (f"{INFRA_PARK_PREFIX} "
                    f"({n_rows} infra row(s) across {n_out} distinct outage(s)); that is not "
                    f"a verdict on the item, but the re-offer is capped so a permanently down "
                    f"engine cannot starve the queue behind it"
                    f"{': ' + errs if errs else ''}")
        if (phase == "finished" and str(ev.get("stop_reason") or "") in INCOMPLETE_STOP_REASONS
                and incompletes.get(iid, 0) <= INCOMPLETE_RETRY_CAP):
            out[iid] = ("incomplete",
                        f"the turn ran out of {'clock' if ev.get('stop_reason') == 'turn_timeout' else 'iterations'} "
                        f"before reaching a verdict"
                        + _incomplete_carry(rid, last_gate.get(rid)))
            continue
        # After `incomplete`, before `external`: a review-refused round whose
        # turn then died at its budget is still incomplete, and both verdicts
        # read the last gate event, so they are exclusive with `external`.
        if rid and rid in review_retry:
            clause = review_disagreement(ledger, iid, merged=with_archives)
            if clause is not None:
                out[iid] = ("spent",
                            f"review disagreement: clause {clause} came back unmet on two "
                            f"consecutive reviews of #{iid}; owed-check decides")
                continue
            if n <= 1 + REVIEW_RETRY_CAP:
                findings = str(review_retry[rid].get("review_findings") or
                               review_retry[rid].get("detail") or "")[:1200]
                out[iid] = ("review_retry",
                            f"the review rung found the premise sound but the implementation "
                            f"or its tests short — {findings}; its work is on branch "
                            f"`automod/{rid}` (pass it as from_branch)")
                continue
        if rid and rid in unlanded and unlanded_counts.get(iid, 0) <= EXTERNAL_RETRY_CAP:
            out[iid] = ("external",
                        f"round {rid} passed every gate rung and its landing never completed "
                        f"(no promotion, no land_failed); the change is gated — resume branch "
                        f"`automod/{rid}` (pass it as from_branch), gate, and call automod_land, "
                        f"never `round land` from Bash")
            continue
        if rid and rid in blocked and _external_budget_left(
                ledger, iid, rid, n, merged=with_archives):
            g = last_gate.get(rid) or {}
            out[iid] = ("external",
                        f"round {rid} was blocked at the `{g.get('rung')}` rung by a condition "
                        f"it did not cause; its work is on branch `automod/{rid}`")
            continue
        # A clean stop with its gate still running, refused after the author
        # had gone, is the timeout's case, not a spend (2026-12-24): a turn that
        # stopped was treated worse than one the clock cut, and the rail that
        # kept a turn polling until the clock cut it was the only way to keep
        # the item. A review refusal keeps its own branch and cap above.
        if (phase == "finished" and not park
                and _verdict_unseen(ev, last_gate, turn_ends)
                and incompletes.get(iid, 0) <= INCOMPLETE_RETRY_CAP):
            out[iid] = ("incomplete",
                        "the turn ended while its gate was still running and never saw the "
                        "verdict" + _incomplete_carry(rid, last_gate.get(rid)))
            continue
        out[iid] = ("spent", park)
    return out


def _round_turn_ends(ledger: Path, *, merged: bool = False) -> dict[str, float]:
    """`{round_id: ts}` of the last `round_resume_finished` row per round — the
    end of the reaper's resume turn in the author's session
    (`autocode._resume_if_refused`), which is the round's latest turn end when
    it is later than the `finished` row."""
    out: dict[str, float] = {}
    for d in _ledger_events(ledger, "round_resume_finished", require_item=False, merged=merged):
        rid = str(d.get("round_id") or "")
        if rid:
            out[rid] = max(out.get(rid, 0.0), float(d.get("ts") or 0.0))
    return out


def _verdict_unseen(row: dict, last_gate: dict[str, dict], turn_ends: dict[str, float]) -> bool:
    """Whether a finished turn's round was refused by its own gate only AFTER the
    turn (and any resume of it) ended — a verdict the author never saw.

    Only a refusal of the round's own diff: a pass is a landing's business, a
    `land_failed`, an external blocker and a review refusal (`review_retry`,
    premise unsound, disagreement) have their own branches and caps."""
    rid = str(row.get("round_id") or "")
    g = last_gate.get(rid) if rid else None
    if (not g or g.get("event") != "gate" or g.get("ok") or g.get("external_blocker")
            or g.get("rung") == "review"):
        return False
    ended = max(float(row.get("ts") or 0.0), turn_ends.get(rid, 0.0))
    return float(g.get("ts") or 0.0) > ended


def _incomplete_carry(rid: str, g: dict | None) -> str:
    """What an `incomplete` re-offer carries about its round: the branch to
    resume, and the last gate's refusal — the rung, its detail, the review's
    findings and the new failures — when there was one (2026-12-24). The detail
    used to hold only the branch, so a round whose gate refused after its turn
    died was re-offered as "ran out of clock" and re-gated the same failure."""
    if not rid:
        return ""
    carry = f"; its work is on branch `automod/{rid}` (pass it as from_branch)"
    if not g or g.get("event") != "gate" or g.get("ok"):
        return carry
    rung = str(g.get("rung") or "?")
    parts = [f"its last gate refused at the `{rung}` rung"
             + (" for a reason outside the diff" if g.get("external_blocker") else "")
             + f": {str(g.get('detail') or '')[:400]}"]
    failures = [str(n) for n in (g.get("new_failures") or []) if n][:8]
    if failures:
        parts.append("new failures: " + ", ".join(failures))
    findings = str(g.get("review_findings") or "")[:900]
    if findings:
        parts.append(f"review findings: {findings}")
    return carry + "; " + "; ".join(parts)


def implemented_ids(ledger: Path) -> set[int]:
    """Items whose one unattended attempt is spent.

    An attempt is spent when a round reached a verdict on the change — it
    landed, or the gate judged the diff and refused it. Everything else is not
    a verdict and is offered again, bounded: see `implement_outcomes`.

    On 2026-09-08 three rounds aborted on pre-existing test failures (#361,
    #370, #376), one was refused because an unrelated uncommitted edit sat in
    the production tree (#447), one was killed by the wall clock fourteen
    seconds before it would have gated (#446), and one was recorded as an
    attempt a second after starting because the backend was down (#392). Six
    of seventeen attempts, none of them a judgment on the item, all six
    unreachable afterwards.
    """
    return {iid for iid, (verdict, _) in implement_outcomes(ledger).items()
            if verdict == "spent"}


def reoffer_reason(ledger: Path, item_id: int) -> str:
    """Why this item is being offered again, for the round that gets it.

    A re-offer is not a fresh start: the branch may still hold the work, or a
    landing may have been reverted. A round told nothing re-derives it, or
    worse, redoes it.
    """
    verdict, detail = implement_outcomes(ledger).get(int(item_id), ("", ""))
    return "" if verdict in ("", "spent") else f"{verdict}: {detail}"


def prior_rounds(ledger: Path, item_id: int) -> list[dict]:
    """Every finished implement turn for the item: what it filed, what it
    merged into, how many findings it appended. Old rows lack the newer keys."""
    out: list[dict] = []
    for d in _ledger_events(ledger, "backlog_implement"):
        if int(d["item_id"]) != int(item_id) or d.get("phase") != "finished":
            continue
        out.append({"round_id": str(d.get("round_id") or ""),
                    "spawned": _ints(d.get("spawned")),
                    "merged": _ints(d.get("merged")),
                    "findings_appended": int(d.get("findings_appended") or 0),
                    "ts": d.get("ts")})
    return out


def prior_spawned(ledger: Path, item_id: int) -> list[int]:
    """Ids earlier rounds of this item filed or merged into, in ledger order.

    A re-offered round told nothing re-derives the same peripheral findings
    and files them again: #549 ran four times in 110 minutes and filed ten
    children, three of them one finding. This is what the next round is
    shown so it appends instead.
    """
    seen: list[int] = []
    for r in prior_rounds(ledger, item_id):
        for i in r["spawned"] + r["merged"]:
            if i not in seen:
                seen.append(i)
    return seen


_FINDINGS_HEADING = re.compile(r"^##\s+Findings\b", re.M)
_BULLET = re.compile(r"^\s*[-*]\s+\S")


def _findings_bullets(body: str) -> int:
    """Bullets under every `## Findings…` heading, up to the next `## `."""
    count = 0
    lines = (body or "").splitlines()
    inside = False
    for line in lines:
        if line.startswith("## "):
            inside = bool(_FINDINGS_HEADING.match(line))
            continue
        if inside and _BULLET.match(line):
            count += 1
    return count


def count_findings(body_before: str, body_after: str) -> int:
    """How many findings a round appended to its item — counted off the file,
    not the report, so a round that says it appended three and appended none
    reads as none."""
    return max(0, _findings_bullets(body_after) - _findings_bullets(body_before))


def findings_sections(body: str) -> int:
    """How many `## Findings…` sections an item already carries — what earlier
    triage and implement turns appended to it."""
    return len(_FINDINGS_HEADING.findall(body or ""))


def prior_triage_spawned(ledger: Path, item_id: int) -> list[int]:
    """Ids earlier triage runs of this item filed or merged into, in ledger
    order. `prior_spawned`'s twin over `backlog_triage` rows — including
    `incomplete` ones, which may have filed before the budget ran out."""
    seen: list[int] = []
    for d in _ledger_events(ledger, "backlog_triage"):
        if int(d["item_id"]) != int(item_id):
            continue
        for i in _ints(d.get("spawned")) + _ints(d.get("merged")):
            if i not in seen and i != int(item_id):
                seen.append(i)
    return seen


def spawn_origin(ledger: Path, item_id: int) -> dict | None:
    """Which unattended pass filed this item: `{by, parent, ts, verdict}`.

    Read off the ledger rows that name it as filed — `backlog_triage.spawned`,
    `backlog_implement.spawned`, `arch_review.filed` — because the `parent`
    frontmatter key is set only by the cluster pass and the prose first line
    ("Split from #N") is the model's own spelling. The first row wins: a later
    row naming the same id is a re-citation, not a second filing.
    """
    iid = int(item_id)
    rows = ([("triage", d, "spawned") for d in _ledger_events(ledger, "backlog_triage")]
            + [("autocode", d, "spawned") for d in _ledger_events(ledger, "backlog_implement")]
            + [("arch-review", d, "filed")
               for d in _ledger_events(ledger, "arch_review", require_item=False)])
    rows.sort(key=lambda r: float(r[1].get("ts") or 0))
    for by, d, key in rows:
        if iid in _ints(d.get(key)):
            parent = d.get("item_id") if by != "arch-review" else d.get("unit")
            return {"by": by, "parent": parent, "ts": d.get("ts"),
                    "verdict": str(d.get("verdict") or d.get("phase") or "")}
    return None


# Every landed item stayed open. Nine promotions settled in the loop's first
# three days and not one item was closed: `promote` writes the commit,
# the guardian writes `settled`, `execute` writes `finished`, and nothing
# joined the three back to the item's status. `implemented_ids` kept them
# from being re-picked, so they sat on the board as `up_next` and `draft` —
# the loop's own finished work, counted as its backlog.
LANDED_MARKER = "automod_landed"
# Items landed before the rename carry the old marker. Read both; write the new.
_LEGACY_LANDED_MARKERS = ("autoimplement_landed", "selfmod_landed")

# The finalizer's own instruction, transcribed back as its answer instead of
# being answered. `workers/sources/autocode.py` opens the finalizer's
# `final_schema_prompt` with "Restate the result of this round as a single JSON
# object matching the schema:", and #875's recorded `summary` opens with that
# sentence in the gerund — "Restating the result of this round as a single JSON
# object matching the schema: whether the change landed, and for EACH acceptance
# clause…" — the instruction copied, and nothing answered after it.
#
# Matched at the start of the summary against the prompt's own opening, in both
# verb forms, rather than as "prose that looks like an instruction": a match is
# proof, a report that *quotes* its contract after answering still counts as a
# report, and `tests/test_backlog_unattended.py` fails if the prompt is reworded
# without this pattern following it.
_FINALIZER_PROMPT_OPENERS = (
    # The instruction's own first words, as the implement turn is handed them in
    # `workers/sources/autocode.py`. The test
    # `tests/test_backlog_unattended.py::test_the_prompt_that_produces_the_echo_is_the_one_the_rule_matches`
    # reads that wording out of the same source and fails if the two drift,
    # because an opener that no longer matches what the finalizer is told pins
    # nothing.
    "Restate the result of this round as a single JSON object",
    # How #875's finalizer actually transcribed it, one letter changed.
    "Restating the result of this round as a single JSON object",
)


def echoes_finalizer_prompt(outcome) -> bool:
    """True when an outcome's summary opens with the finalizer's instruction.

    Prefix, not substring: a turn that answers and then quotes its contract has
    reported something. `tests/test_backlog_unattended.py`
    ::test_the_prompt_that_produces_the_echo_is_the_one_the_rule_matches reads
    the prompt out of `autocode.py` and fails if the two files drift apart."""
    s = str((outcome or {}).get("summary") or "").lstrip().lower()
    return any(s.startswith(o.lower()) for o in _FINALIZER_PROMPT_OPENERS)


def _landing_stamp(row: dict) -> float:
    """When a landed row happened, as epoch seconds. −inf when it cannot say.

    Prefers the `ts` the ledger stamped on the row that recorded the landing;
    falls back to the ISO `settled_at`, which is second-resolution and therefore
    cannot separate two landings inside one second."""
    ts = row.get("landed_ts")
    try:
        if ts is not None:
            return float(ts)
    except (TypeError, ValueError):
        pass
    return _iso_ts(row.get("settled_at")) or float("-inf")


def _same_commit(a, b) -> bool:
    """Do these two sha strings name one commit?

    `close_landed` writes a full sha into the landed marker, but an item marked
    by hand or by an older writer can hold the 12-character form `git log`
    prints, and comparing those as strings reports two commits where the ledger
    and the item name one. Only a shared prefix of at least 7 characters —
    git's own minimum unambiguous length — counts as one commit."""
    a, b = str(a or "").strip(), str(b or "").strip()
    if not a or not b:
        return False
    n = min(len(a), len(b))
    return n >= 7 and a[:n] == b[:n]


def outcome_carries_no_claim(outcome) -> bool:
    """True when a reported outcome states nothing a sweep can act on.

    #1318. Both shapes are gated on an empty `clause_outcomes`, because the
    clause list *is* the per-clause claim: `acceptance: not_met` with no
    clauses behind it (#699, and #875 once its echoed summary is set aside)
    cannot name what it refused, and an echoed summary leaves nothing else
    either. Six items — #608 #617 #699 #875 #1175 #1275 — sat `draft` and
    `needs-human` on 2026-09-20 with the change on `main` and the review rung
    grading every clause `met`, because a truthy word here silenced the second
    reader (`code_review_outcome`) that exists for exactly this case.

    An empty `not_met` and an echoed summary are reached independently, so each
    rule carries cases the other cannot. Only a `not_met` is judged unusable on
    emptiness alone: a `met` with no clauses closes on the turn's word as it
    always has (#617's second landing, whose empty clause list was a finalizer
    that wrote its summary instead), and `deferred`, `unnecessary` and
    `rejected` carry their own meaning — overriding a `deferred` on the
    review's grading would close an item whose turn named ids it waits on,
    which is the one claim this loop cannot take back. An echoed summary needs
    no such gate but the empty list: prose that restates the prompt reports
    nothing whatever word sits beside it, so a finalizer that transcribed its
    contract and answered `met` is refused too, and the review grading decides
    it. That half is not a recorded row — no landed round has done it yet — but
    it is the same silent-green this item exists to close, and
    `test_an_echoed_summary_reports_nothing_even_beside_a_bare_met` is what
    keeps the echo rule load-bearing rather than decorative.
    """
    if not isinstance(outcome, dict) or (outcome.get("clause_outcomes") or []):
        return False
    if echoes_finalizer_prompt(outcome):
        return True
    return outcome.get("acceptance") == "not_met"


#: Names the abstention on the row so the settle sweep's note can say WHICH one:
#: a vault landing whose grader never returned a verdict row per clause.
UNGRADED_VAULT_REVIEW = "vault review returned no clause verdicts"


def ungraded_vault_outcome(outcome) -> dict:
    """The outcome a `vault` landing is recorded with when the grader abstained.

    #2263 clause 5. The turn's own word is `met`; it is not taken, because on the
    vault surface there is no other reader — a vault turn opens no code round, so
    the review rung never sees the diff, and `vault_review_outcome` is the one
    per-clause record that the contract was examined. With it empty, `met` is the
    turn grading its own homework after the grader was cut off mid-sentence, which
    is what closed #2260 (`acceptance: met, clause_outcomes: []` at
    2026-10-06T01:37:55Z, grader row `kind: skipped`) and #2325 (five
    self-reported clauses, grader row `kind: skipped`, 2026-10-07T03:06:21Z).

    `acceptance` is `not_met` rather than absent so the item is left open by the
    branch that re-offers a `not_met`, and `acceptance_ungraded` is what tells the
    sweep's note that this is an ungraded landing and not a refusal — the round
    did not report `not_met`, and the note must not say it did. The turn's summary
    rides along: what it thought it did is still the only description of the
    change, and the human reading the item wants it.
    """
    src = outcome if isinstance(outcome, dict) else {}
    return {"acceptance": "not_met", "landed": bool(src.get("landed", True)),
            "clause_outcomes": [], "deferred_to": [], "spawned": list(src.get("spawned") or []),
            "summary": str(src.get("summary") or ""),
            "source": "vault_review", "acceptance_ungraded": UNGRADED_VAULT_REVIEW,
            "item_verdict_refused": "met_without_grader_clauses"}


def ungated_rescued_rounds(ledger: Path, *, merged: bool = False) -> set[str]:
    """Rounds the reaper gated because their implement turn ended without
    gating (`autocode._gate_if_ungated`, a `gate_rescued` row of kind
    `ungated`). Their turn's outcome predates every gate of the change that
    landed; `settled_landings` reads the review's grading in its place.

    Rounds the reaper RESUMED (`autocode._resume_if_refused`, a `round_resumed`
    row) are the same shape: the outcome on their `finished` row was written
    before the refusal the resume answered, so it describes an earlier change."""
    return ({str(d.get("round_id") or "")
             for d in _ledger_events(ledger, "gate_rescued", require_item=False,
                                     merged=merged)
             if d.get("kind") == "ungated" and d.get("round_id")}
            | {str(d.get("round_id") or "")
               for d in _ledger_events(ledger, "round_resumed", require_item=False,
                                       merged=merged)
               if d.get("round_id")})


def settled_landings(ledger: Path) -> list[dict]:
    """Every item whose round landed and stayed landed.

    A code round counts once its promotion has `settled` — the guardian
    watched the window and did not revert. A vault round counts on its own
    `vault_land`: it is validated and committed in one step and has no window
    to survive. A reverted promotion is not a landing.

    **A `vault` item's landing counts even when its turn also opened a code
    round.** The implement prompt told every surface to `automod_start` and
    pin each clause with a test, so 8 of the first 15 vault turns cut a round
    beside their vault commits — and a finished row with a `round_id` was
    read only as a code landing. #575's fix landed at 21:25Z; its tests-only
    round never promoted, so the landed fix was invisible here and the item
    was re-offered. Such a landing counts only on the vault review's own
    verdict (`vault_review_outcome`). While a promotion of the round exists
    and has not settled, nothing counts yet; once it settles, the code landing
    is the one recorded. A landing still waiting for idle has no `promoted`
    row, so the vault landing is recorded first and the later promotion is
    not processed again — which is right for a `vault` contract, whose
    clauses the vault review graded against the vault, not the round.

    **The vault review's verdict stands in for a missing outcome** on a
    `vault` item, whichever landing is recorded. A turn that dies at
    `max_turns` or its wall clock gets no finalizer, so its outcome is None
    and the landing used to wait for a human. When the newest vault landing's
    review graded every clause `met`, that is a second reader's verdict on
    the whole contract and it is used. An outcome the turn did report is never
    overridden, and a landing beside a round closes on a reported `met` only
    when that review agrees.

    **An outcome that carries no per-clause claim counts as no outcome**
    (`outcome_carries_no_claim`, #1318). #699's `acceptance: not_met` with
    `clause_outcomes: []` and #875's summary that transcribed the finalizer's
    own instruction were both truthy words, so neither reached the stand-ins and
    both parked a landed, all-met-graded item as work owed to a person.

    **A settled promotion is joined even when its implement turn wrote no
    `finished` row** (#1318). A finalizer can die after the promotion settles —
    `SM_20260920_020242` went `infra_failed` five minutes after its landing, and
    `SM_20260920_025936` after the reaper landed it — and reading only finished
    rows made those promotions invisible here, which is the only route from a
    landing to an item. A `promoted` row carries no item id; `round_start` and
    `land_rescued` do. With no turn's word in existence the review rung is the
    only reader, and it answers only on an all-`met` grading.

    **One row per item: the newest settled landing wins.** A re-offer that lands
    clean supersedes the landing that sent it back. #608 and #617 each landed
    twice and the join returned the first — round 1's sha and round 1's
    `not_met` — while round 2 sat graded all-met.

    **A round the reaper gated because its turn never did closes on the
    review's grading** (2026-09-25, `ungated_rescued_rounds`). The turn's
    outcome was written before any gate had seen the change — typically a
    `not_met` or `deferred` from a model that stopped short of gating — so it
    describes the round, not the change that landed. When the review rung
    graded that change all `met`, that grading is used; when it did not, the
    turn's word stands as it always has. This is the one case where a reported
    outcome is set aside, and it is set aside only for a second reader's
    all-`met` verdict on the exact change.

    **A vault turn whose bytes HEAD already held is a landing too** (#2691). It
    reports `kind: "held_by_head"` — a committed landing carries no `kind` — and
    its `commit` is the taking sha from the land's `held_by`, not a sha the turn
    made. `held_by_head_landing` is that predicate, and
    `workers/sources/autocode._vault_landed_since` reads the same one at turn end
    so the close lands before the reconcile on either route.

    **A land that committed after its turn ended is a landing too** (#4734). The
    `vault_commits` on a finished row is a snapshot taken at turn end, and
    `automod_vault_land` runs detached long past the 120 s handback that ends the
    turn (#4730: `guards.seconds: 2534.6`, of which `lock_wait_s: 1634.4`), so its
    commit can post-date the row that is supposed to name it. Such a turn reported
    `vault_commits: []` and reached no branch here — the promotion branch needs a
    promotion, and #2691's needs a REFUSED land — so the item stayed open, the
    `owed` entry claiming "committed in the working tree only" stayed standing, and
    the work was re-offered to triage after it had committed. `late_vault_landing`
    resolves the item's newest successful land off the ledger when the snapshot is
    empty, so every downstream rule (surface, grading, `#575`'s guarantee that a
    reported outcome is never overridden, the reverted filter) applies to it exactly
    as it applies to a land the turn did name. That is why the fix belongs here and
    not in a new caller: the sweep already had a caller and already fired on #4730 —
    `_housekeeping_passes` ran `close_settled_items` 12 minutes after that land
    committed — and saw nothing, because this join had nothing to resolve.

    **On that branch a `not_met` is not a refusal about the work** (#3186). Every
    other vault branch lets a usable non-`met` report silence the second reader —
    #575's guarantee — and this one did too, until it was read that way against the
    shape it exists for: the held-by-HEAD refusal is a RAISE, so the turn reporting
    on it can only answer `not_met`, and that answer then vetoed the rescue. Here, a
    reported `not_met` decides nothing; the grader's all-`met` clause rows, which the
    predicate has already checked, are what the landing carries. A `deferred`,
    `unnecessary` or `rejected` report still silences it, because a raise produces
    none of those, and a `met` report still rides along unchanged. On a landing that
    made its own commit nothing here moves: #575's guarantee is intact there.
    """
    ungated = ungated_rescued_rounds(ledger)
    settled = {str(d.get("commit") or ""): d
               for d in _ledger_events(ledger, "settled", require_item=False)}
    settled.pop("", None)
    reverted = _reverted_commits(ledger)
    promoted_any = {str(d.get("round_id") or "")
                    for d in _ledger_events(ledger, "promoted", require_item=False)}
    promoted = {str(d.get("round_id") or ""): d
                for d in _ledger_events(ledger, "promoted", require_item=False)
                if str(d.get("commit") or "") in settled and d.get("round_id")}
    # Built once, on the first row that needs them: a whole-ledger read per
    # row is ~0.08 s each on a 4.4 MB ledger, and this runs at turn end.
    memo: dict[str, object] = {}

    def surface_of(d: dict) -> str:
        if d.get("surface"):
            return str(d["surface"])
        if "confirmed" not in memo:
            memo["confirmed"] = confirmed_verdicts(ledger)
        return str((memo["confirmed"].get(int(d["item_id"])) or {}).get("surface") or "")

    def graded_for(d: dict, vault: list[str]) -> dict | None:
        if not vault or surface_of(d) != "vault":
            return None
        if "lands" not in memo:
            memo["lands"] = {str(e.get("commit") or ""): e for e in
                             _ledger_events(ledger, "vault_land", require_item=False)
                             if e.get("ok")}
            memo["vault_reverted"] = {str(e.get("reverted") or "") for e in
                                      _ledger_events(ledger, "vault_revert", require_item=False)}
        return vault_review_outcome(ledger, vault, lands=memo["lands"],
                                    reverted=memo["vault_reverted"])

    def vault_rows() -> list[dict]:
        # #2691: `held_by_head_landing` reads both event types — the refusal and
        # the review that graded the contract the refusal is about. Built once
        # for the whole pass, like the maps above.
        if "vrows" not in memo:
            memo["vrows"] = (_ledger_events(ledger, "vault_land", require_item=False)
                             + _ledger_events(ledger, "vault_review", require_item=False))
        return memo["vrows"]

    out: list[dict] = []
    for d in _ledger_events(ledger, "backlog_implement"):
        if d.get("phase") != "finished":
            continue
        rid = str(d.get("round_id") or "")
        vault = [str(c) for c in (d.get("vault_commits") or []) if c]
        outcome = d.get("outcome")
        reported = outcome.get("acceptance") if isinstance(outcome, dict) else None
        # #1318: a truthy word is not a report. `not_met` with no clauses, or a
        # summary that is the finalizer's own instruction, states nothing per
        # clause — and it is exactly the shape that silenced the second reader
        # for six landed items on 2026-09-20.
        usable = bool(reported) and not outcome_carries_no_claim(outcome)
        if rid in promoted and promoted[rid]["commit"] not in reverted:
            p = promoted[rid]
            # Nothing usable reported: the vault review for a `vault` contract,
            # else the review rung's own grading of this round. Both answer only
            # when every clause was `met`; an outcome that carries a claim is
            # never overridden. The refused item verdict rides along so the
            # sweep's note can say why the turn's word was not taken.
            pregate = rid in ungated
            stand_in = None if (usable and not pregate) else (graded_for(d, vault)
                                                              or code_review_outcome(ledger, rid))
            if pregate and usable and stand_in is None:
                # The review did not vouch for the whole contract: the turn's
                # own word decides, exactly as for any other landing.
                pregate = False
            if stand_in and isinstance(outcome, dict) and outcome.get("item_verdict_refused"):
                stand_in = {**stand_in, "item_verdict_refused": outcome["item_verdict_refused"]}
            out.append({"item_id": int(d["item_id"]), "round_id": rid, "commit": p["commit"],
                        "settled_at": settled[p["commit"]].get("created_at"),
                        "landed_ts": d.get("ts"),
                        # When the turn's word is unusable and the second
                        # reader does not answer, the landing carries *no*
                        # outcome — not the discarded word. `#1318`: forwarded
                        # onward, a degenerate outcome still decided the item
                        # (an echoed summary glued to a bare `met` closed it on
                        # the turn's word, which the line above had just
                        # declared worthless); with nothing carried the sweep
                        # parks it as the no-outcome shape instead.
                        "outcome": stand_in if pregate else (outcome if usable else stand_in),
                        "vault": False})
            continue
        if not vault:
            # #4734: `vault_commits` is a SNAPSHOT the finalizer wrote when its turn
            # ended, so a land that committed after the turn finished is absent from
            # it and the turn reads as one that committed nothing. #4730's land
            # committed at 19:58:57Z, 36 minutes after its `phase: finished` row
            # (19:22:39Z, `vault_commits: []`), and the 900s housekeeping pass 12
            # minutes after that still closed nothing — not because the sweep had no
            # caller (it did, and it ran) but because this join had nothing to
            # resolve the item from. Read the item's own newest SUCCESSFUL land off
            # the ledger instead: same event, same writer as the snapshot, one field
            # the finalizer could not have known. Only a land that post-dates the
            # finished row counts, so an empty snapshot beside an older land stays
            # exactly as unexplained as it was, and the #2691 branch below keeps
            # every item it used to take — its newest land is a REFUSAL by
            # definition, and this one requires `ok: true` with a commit.
            late = late_vault_landing(vault_rows(), int(d["item_id"]),
                                      session_id=str(d.get("session_id") or "") or None,
                                      after_ts=float(d.get("ts") or 0.0))
            if late is not None:
                vault = [str(late["commit"])]
        if not vault:
            # #2691: no commit of its own, but HEAD already holds every path the
            # land named — a concurrent job's pre-flight snapshot committed the
            # round's in-flight bytes, and the author's `automod_vault_land`
            # correctly refused with `held_by` naming the taking sha (#2175).
            # With the vault review's all-`met` grading beside it, the work is
            # on `main`; before this branch nothing read that, so the item fell
            # through to `("spent", …)`, went to `draft` with "its one
            # unattended attempt is spent", and was re-triaged. One predicate,
            # shared with the turn-end sweep in `workers/sources/autocode.py`.
            if rid or surface_of(d) != "vault":
                continue
            held = held_by_head_landing(vault_rows(), int(d["item_id"]),
                                        session_id=str(d.get("session_id") or "") or None)
            # #575's guarantee holds on this path — with the one exception that IS
            # this branch's own shape (#3186). `_no_change_refusal` RAISES, so the
            # finalizer reading that raise has no acceptance word available but
            # `not_met`: #3182's finished row carries `acceptance: not_met`,
            # `landed: false` and one row per clause — four `met`, and a fifth whose
            # evidence is the refusal. That report is a claim about the tool call,
            # and this branch has just proved the tool call wrong (HEAD holds every
            # named path, the grader graded every clause met), so treating it as
            # #575's substantiated refusal silenced the rescue for every one of the
            # 24 refusals in the ledger that name a taking commit — the fall-through
            # #2691 exists to close, still firing four times on 2026-10-23.
            # A `deferred` names ids the turn waits on and `unnecessary`/`rejected`
            # are verdicts on the item: neither is what a raise produces, and all
            # three still outrank the grader, exactly as before.
            if held is None or (usable and reported not in (None, "", "met", "not_met")):
                continue
            # A `met` report rides along unchanged, as it always did. Anything else
            # that reaches here is carried by the grading the predicate already
            # checked clause by clause, because a refused land cannot report the
            # state of the content — only the state of its own `git add`.
            carried = outcome if (usable and reported == "met") else held["outcome"]
            out.append({"item_id": int(d["item_id"]), "round_id": "",
                        "commit": held["commit"], "settled_at": d.get("created_at"),
                        "landed_ts": d.get("ts"), "vault": True, "kind": HELD_BY_HEAD,
                        "outcome": carried})
            continue
        # #1910: the vault branches take `usable`, the same test the code-round
        # path above takes, not the bare truthiness of the reported word. #575's
        # guarantee — a vault landing's reported outcome is never overridden — is
        # about a refusal the turn can substantiate, and its pinned node
        # (`tests/test_vault_surface_churn.py::test_an_outcome_the_turn_reported_is_never_overridden`)
        # now carries a `clause_outcomes` row naming the clause it refused, with
        # the left-open, turn's-word-decides assertion it always had. What the raw
        # `reported` test let through on top of that was the degenerate shape: #1725
        # (`afbb9251`, 2026-09-28T08:26Z) and #1896 (`90f33684`, 2026-09-30T12:03Z)
        # both landed a `not_met` whose `clause_outcomes` was empty beside a vault
        # review that had graded all five clauses `met`, and each item was decided
        # on a verdict this module's own `outcome_carries_no_claim` calls a
        # non-claim — left open on a note naming no clause, its one unattended
        # attempt spent, its recorded post-landing checks never written.
        if not rid:
            # #2263 clause 5: on a `vault` item the grader's rows are the only
            # per-clause evidence that the acceptance contract was examined at
            # all, because a vault turn opens no round and so has no review rung.
            # Reported `met` therefore cannot outrank their absence — the shape
            # that closed #2260 at 2026-10-06T01:37:55Z with `clause_outcomes: []`
            # and #2325 at 2026-10-07T03:06:21Z on five self-reported clauses
            # beside a grader row that was `kind: skipped` with `clauses: []`.
            # A non-vault surface is out of scope here: its clauses belong to the
            # code gate, and `graded_for` abstains on it by policy, so refusing
            # its vault half would refuse a verdict that surface never issues.
            graded = graded_for(d, vault)
            if usable and reported == "met" and graded is None and surface_of(d) == "vault":
                out.append({"item_id": int(d["item_id"]), "round_id": "", "commit": vault[-1],
                            "settled_at": d.get("created_at"), "landed_ts": d.get("ts"),
                            "outcome": ungraded_vault_outcome(outcome), "vault": True})
                continue
            out.append({"item_id": int(d["item_id"]), "round_id": "", "commit": vault[-1],
                        "settled_at": d.get("created_at"), "landed_ts": d.get("ts"),
                        "outcome": outcome if usable else (graded or outcome),
                        "vault": True})
            continue
        # Only a substantiated non-`met` verdict suppresses this row. A claim-less
        # `not_met` used to `continue` here, which left a landed vault commit with
        # no `item_landed` row at all — no marker, no activity note, nothing for a
        # human to read, let alone a decision.
        if rid in promoted_any or (usable and reported not in (None, "", "met")):
            continue
        graded = graded_for(d, vault)
        if graded is None:
            continue
        out.append({"item_id": int(d["item_id"]), "round_id": "", "commit": vault[-1],
                    "settled_at": d.get("created_at"), "landed_ts": d.get("ts"),
                    "outcome": outcome if usable else graded, "vault": True})

    # A settled promotion with no `finished` implement row is a landing too
    # (#1318). The finalizer runs after the promotion, so it can die with the
    # change already on `main`: `SM_20260920_020242` (#1175) went `infra_failed`
    # five minutes after its own promotion and `SM_20260920_025936` (#1275)
    # after the reaper landed it — and reading only finished rows made both
    # invisible here, which is the only route from a landing to an item.
    # `promoted` carries no item id, so the round's own rows bind it; with no
    # turn's word in existence the review rung is the only reader, and it
    # answers only on a grading that is all `met`. A round it will not vouch for
    # produces no row at all, which is what it produced before: nothing closes,
    # and no invented note lands on an item nobody reported on.
    joined = {str(d.get("round_id") or "") for d in out if not d["vault"]}
    round_items: dict[str, int] = {}
    for ev in ("round_start", "land_rescued"):
        for d in _ledger_events(ledger, ev):
            rid, iid = str(d.get("round_id") or ""), d.get("item_id")
            if rid and iid is not None:
                round_items.setdefault(rid, int(iid))
    for rid, p in promoted.items():
        # Bind first, grade second: `code_review_outcome` reads the whole ledger
        # per call, and a round with no item is not going to produce a row.
        if rid in joined or p["commit"] in reverted or (item_id := round_items.get(rid)) is None:
            continue
        graded = code_review_outcome(ledger, rid)
        if graded is None:
            continue
        out.append({"item_id": item_id, "round_id": rid, "commit": p["commit"],
                    "settled_at": settled[p["commit"]].get("created_at"),
                    # This landing was never *noted* on the item, so the closest
                    # thing to when it happened is when its promotion settled —
                    # and ordering has to compare like with like.
                    "landed_ts": settled[p["commit"]].get("ts"),
                    "outcome": graded, "vault": False})

    # One row per item: the newest settled landing (#1318). #608's join took
    # round 1 (`not_met`, 5 clauses) while round 2 sat graded all-met, and #617
    # had the same happen — an item re-offered after a landing that left it open
    # is only finished when its *latest* landing is judged.
    newest: dict[int, tuple[tuple, dict]] = {}
    for i, row in enumerate(out):
        iid = int(row["item_id"])
        # The landing's own ledger stamp decides. `landed_ts` is the float its
        # writer stamped, second-resolution `settled_at` is not: two landings a
        # second apart is exactly what this function has to tell apart. Ledger
        # order breaks an exact tie and answers a missing stamp.
        key = (_landing_stamp(row), i)
        if iid not in newest or key >= newest[iid][0]:
            newest[iid] = (key, row)
    return [newest[i][1] for i in sorted(newest)]


def vault_review_outcome(ledger: Path, vault_commits: list[str], *,
                         lands: dict | None = None, reverted: set | None = None) -> dict | None:
    """A `met` outcome built from the vault review of a turn's landings, or None.

    Reads the NEWEST of `vault_commits` only. Its `vault_land` event must carry
    the grader's `review_clauses` — one row per clause of the contract as it
    stood at grading (`review.grade_vault`) — and every row must be `met`:
    `partial`, `not_met`, `post_landing`, `ungraded` or a gap all answer None,
    which leaves the landing exactly where it stood. So does a newest landing
    the grader did not pass (skipped during a drain, say): an earlier review's
    verdict describes a tree a later ungraded commit may have changed. None too
    when any of the commits was reverted. Landings recorded before
    `review_clauses` existed carry none and answer None.

    `lands` / `reverted` are the `vault_land` map and reverted-sha set, passed
    by a caller that already built them.
    """
    commits = [str(c) for c in vault_commits if c]
    if not commits:
        return None
    if reverted is None:
        reverted = {str(d.get("reverted") or "")
                    for d in _ledger_events(ledger, "vault_revert", require_item=False)}
    if reverted & set(commits):
        return None
    if lands is None:
        lands = {str(d.get("commit") or ""): d
                 for d in _ledger_events(ledger, "vault_land", require_item=False) if d.get("ok")}
    sha = commits[-1]
    ev = lands.get(sha) or {}
    graded = ev.get("review_clauses")
    if ev.get("review") != "pass" or not graded:
        return None
    verdicts: dict[int, str] = {}
    for c in graded:
        try:
            verdicts[int(c["clause"])] = str(c["verdict"])
        except (KeyError, TypeError, ValueError):
            return None
    n = len(verdicts)
    if set(verdicts) != set(range(1, n + 1)) or any(v != "met" for v in verdicts.values()):
        return None
    return {"acceptance": "met", "landed": True, "source": "vault_review",
            "deferred_to": [], "spawned": [],
            # What the reviewer said about a round it passed (#1868). This dict is
            # the record that closes a vault item, so it is where a seam the policy
            # made advisory reaches whoever finishes the item: the row on the ledger
            # is the witness, and without this key the witness had no reader.
            **({"review_findings": str(ev["review_findings"])}
               if ev.get("review_findings") else {}),
            "clause_outcomes": [{"clause": i, "outcome": "met", "deferred_to": [],
                                 "evidence": f"vault review of {sha[:8]}"}
                                for i in sorted(verdicts)],
            "summary": f"the vault review of {sha[:8]} graded all {n} clause(s) met"}


#: The `kind` a `settled_landings` row carries for the #2691 shape: the vault
#: land committed nothing because HEAD already held every path it named, and the
#: vault review had graded the whole contract `met`. A committed landing carries
#: no `kind` at all, so `row.get("kind")` tells the two apart.
HELD_BY_HEAD = "held_by_head"


def late_vault_landing(rows, item_id: int, *, session_id: str | None = None,
                       after_ts: float = 0.0) -> dict | None:
    """The #4734 landing for one item: its newest SUCCESSFUL `vault_land` that
    post-dates `after_ts`, or None when the item has no such row.

    `automod_vault_land` can outlive the turn that called it. The land runs
    detached past its 120 s handback (#4730's `vault_land` row carries
    `guards.seconds: 2534.6`, `guards.lock_wait_s: 1634.4` against
    `LAND_LOCK_MAX_WAIT = 2 * 3600.0`), so the finalizer that writes the
    implement row's `vault_commits` has already put `[]` on the record by the
    time the commit exists. `settled_landings` reads that snapshot, and with
    `vault == []` a committed landing reached no branch at all — not the
    promotion branch, and not #2691's, which exists for a land that was
    REFUSED. This is the read that closes that gap: the same `vault_land`
    event, the same writer, keyed by `item_id` instead of by a sha the turn
    never got to name.

    What has to hold, read over `rows` (any iterable of ledger events; the one
    caller passes `settled_landings`' `vault_land`/`vault_review` window):

      * `event: vault_land`, `ok: true`, and a non-empty `commit` — an
        `ok: false` refusal is #2691's shape and belongs to
        `held_by_head_landing`, which this never takes over;
      * its `ts` is STRICTLY later than `after_ts`, the finished row's own
        stamp. A land that pre-dates the turn's end was available to the
        finalizer, so an empty snapshot beside it stays the unexplained thing
        it has always been rather than being explained by a row the writer had
        already seen;
      * attribution is the same rule `held_by_head_landing` uses: a row naming
        an item belongs to that item alone, and a row naming NO item is
        borrowed only when the session matches. A continued session carries
        several items, and borrowing another item's landing to close this one
        is the false close this route must not make.

    The newest qualifying row wins, ties going to the later row, so a land that
    was itself reverted and re-landed resolves to the re-land. Whether the
    commit is still on `main` is NOT this predicate's question: a reverted land
    is filtered downstream by `vault_review_outcome`'s `reverted` set, exactly
    as a land named in a snapshot is.
    """
    sid = str(session_id or "")
    best: dict | None = None
    best_key = (after_ts, float("-inf"))
    for i, e in enumerate(rows):
        if e.get("event") != "vault_land" or not e.get("ok") or not e.get("commit"):
            continue
        if not (e.get("item_id") == item_id or (
                e.get("item_id") is None and bool(sid)
                and str(e.get("session_id") or "") == sid)):
            continue
        key = (float(e.get("ts") or 0.0), float(i))
        if key[0] <= after_ts or key <= best_key:
            continue
        best, best_key = e, key
    return best


def held_by_head_landing(rows, item_id: int, *, session_id: str | None = None) -> dict | None:
    """The #2691 landing for one item from ledger rows: `{kind, commit, paths,
    held_by, outcome}`, or None when the item is not in that shape.

    #2175 made the refusal legible — a `vault_land` with `ok: false` and
    `held_by: {path -> the sha that last committed it}`, written when
    `git diff --cached --quiet` says the named paths already match HEAD — and
    stopped there. Nothing downstream ever read `held_by` (`git log -S'held_by'
    -- scripts/automod/ workers/sources/` names only `249a2f5e`), so an item
    whose bytes were in `main` and whose review had graded every clause `met`
    still fell through `implement_outcomes` to `("spent", …)` and was moved to
    `draft` with "its one unattended attempt is spent", then re-triaged: #2684
    spent three passes on content durable since 07:12:26Z. This is that
    consumer-side half.

    What has to hold, read over `rows` (any iterable of ledger events; each
    route passes what it has — `settled_landings` the whole ledger's
    `vault_land`/`vault_review` rows, `autocode` the turn's own window):

      * the item's NEWEST `vault_land` is `ok: false` with a non-empty `held_by`
        that covers **every** path the land named. Coverage is the equality
        proof: `_held_by_head` yields no entry for a path git never committed
        (#2175 clause 4), so a path nobody took has no sha to record and the
        item is left exactly where it is today;
      * no `ok: true` `vault_land` for the item post-dates that refusal — a
        committed landing is a normal landing, read by `vault_review_outcome`;
      * the item's NEWEST `vault_review` is `kind: pass`, `blocking: false`,
        `verdict_shortfall` empty, and carries a clause row for each of 1..n
        with every verdict `met`.

    The grading comes from the `vault_review` event, NOT from
    `vault_review_outcome`: that reader takes the per-clause rows off an **ok**
    land row keyed by commit and returns None on an empty commit list, which is
    exactly this shape (`review: "skipped"`, no commit). #2287 (reviews `retry`
    carrying `partial`s) and #2649 (`diverged` then `retry`) are the boundary
    this refuses: not all-met, still spent, still moved to `draft`.

    Rows are attributed by `item_id`, or by `session_id` when a row carries no
    item id at all — 189 of the 870 `vault_land` rows in `promotions.jsonl` and
    its two monthly archives on 2026-10-17 carry none, 133 of those a session.
    A row that DOES name an item is never matched by session: a continued
    session carries several items (681 of those 870 rows carry an `item_id`
    across 344 distinct sessions), and borrowing another item's refusal to close
    this one is the false close this route must not make.

    `commit` is the taking sha. Every named path taken by one snapshot shares
    one sha (that is the shape in the ledger); when they differ, the sha behind
    the most named paths wins, ties going to the land row's own path order, and
    the whole map rides on the returned dict and the ledger row.
    """
    sid = str(session_id or "")

    def mine(e: dict) -> bool:
        return e.get("item_id") == item_id or (
            e.get("item_id") is None and bool(sid) and str(e.get("session_id") or "") == sid)

    lands = [e for e in rows if e.get("event") == "vault_land" and mine(e)]
    if not lands:
        return None
    newest = max(lands, key=lambda e: float(e.get("ts") or 0))
    stamp = float(newest.get("ts") or 0)
    if newest.get("ok") or newest.get("commit"):
        return None
    held = newest.get("held_by")
    if not isinstance(held, dict) or not held:
        return None
    paths = [str(p) for p in (newest.get("paths") or [])]
    if not paths or not set(paths) <= set(str(k) for k in held):
        return None
    if any(e.get("ok") and e.get("commit") and float(e.get("ts") or 0) > stamp for e in lands):
        return None

    reviews = [e for e in rows if e.get("event") == "vault_review" and mine(e)]
    if not reviews:
        return None
    last = max(reviews, key=lambda e: float(e.get("ts") or 0))
    if str(last.get("kind") or "") != "pass" or last.get("blocking"):
        return None
    if str(last.get("verdict_shortfall") or ""):
        return None
    verdicts: dict[int, str] = {}
    for c in (last.get("clauses") or []):
        try:
            verdicts[int(c["clause"])] = str(c["verdict"])
        except (KeyError, TypeError, ValueError):
            return None
    n = len(verdicts)
    if not n or set(verdicts) != set(range(1, n + 1)) or any(v != "met" for v in verdicts.values()):
        return None

    sha_map = {p: str(held[p]) for p in paths}
    sha = max(paths, key=lambda p: sum(1 for q in paths if sha_map[q] == sha_map[p]))
    return {"kind": HELD_BY_HEAD, "commit": sha_map[sha], "paths": paths,
            "held_by": sha_map,
            "outcome": {"acceptance": "met", "landed": True, "source": "vault_review",
                        "deferred_to": [], "spawned": [],
                        "clause_outcomes": [{"clause": i, "outcome": "met", "deferred_to": [],
                                             "evidence": f"vault review, content held by {sha_map[sha]}"}
                                            for i in sorted(verdicts)],
                        "summary": (f"the vault review graded all {n} clause(s) met and HEAD "
                                    f"already holds every named path from {sha_map[sha]} — a "
                                    "commit that is not this turn's took the bytes, so that sha "
                                    "is recorded as the landing")}}


def code_review_outcome(ledger: Path, round_id: str, *,
                        merged: bool = False) -> dict | None:
    """A `met` outcome built from the review rung's grading of a code round, or None.

    The vault rule (`vault_review_outcome`), for the other surface, and for the
    same reason: a landing with no reported outcome used to wait for a person,
    and the review rung had already graded the whole contract with evidence.
    Three ways a code landing arrives here with nothing reported — a turn that
    died at `max_turns` or its wall clock has no finalizer, a gate that passed
    after the turn ended is landed by the reaper (`land_rescued`), and an item
    verdict the landing contradicts is refused (`settle_item_verdict`). Only
    ever a stand-in for an outcome that is MISSING: what the turn did report is
    never overridden — with one exception, a round the reaper gated because
    its turn never did (`ungated_rescued_rounds`), whose outcome was written
    before any gate saw the change that landed.

    The reaper shape is named here because #1318 is what made the name true. A
    reaped finalizer leaves no `phase: finished` row, and `settled_landings`
    iterated only those, so such a round never reached this call site — #1175 and
    #1275 (`SM_20260920_020242`, `SM_20260920_025936`) are that case, the second
    one landed by `land_rescued`. Such a promotion is now joined through its
    `round_start`/`land_rescued` item id, which is where the promise became a
    reachable path.

    Reads the round's NEWEST graded review. It must not be blocking, its
    verdicts must cover clauses 1..n with no gap, and every one must be `met` —
    `unmet`, `unsatisfiable`, `post_landing` or anything else answers None,
    which leaves the landing exactly where it stood. A rebase re-uses that
    review by patch-id (`gate.rung_review`), so the newest row is the one whose
    diff landed.
    """
    rid = str(round_id or "")
    if not rid:
        return None
    graded = [d for d in _ledger_events(ledger, "review", require_item=False,
                                        merged=merged)
              if str(d.get("round_id") or "") == rid and d.get("ok") and d.get("clauses")]
    if not graded:
        return None
    last = max(graded, key=lambda d: float(d.get("ts") or 0))
    if last.get("blocking"):
        return None
    verdicts: dict[int, str] = {}
    for c in last["clauses"]:
        try:
            verdicts[int(c["clause"])] = str(c["verdict"])
        except (KeyError, TypeError, ValueError):
            return None
    n = len(verdicts)
    if not n or set(verdicts) != set(range(1, n + 1)) or any(v != "met" for v in verdicts.values()):
        return None
    return {"acceptance": "met", "landed": True, "source": "code_review",
            "deferred_to": [], "spawned": [],
            "clause_outcomes": [{"clause": i, "outcome": "met", "deferred_to": [],
                                 "evidence": f"review rung, round {rid}"}
                                for i in sorted(verdicts)],
            "summary": f"the review rung graded all {n} clause(s) met for round {rid}"}


def close_landed(item: Item, *, commit: str, round_id: str, settled_at: str,
                 close: bool, why: str, tags: tuple[str, ...] = ()) -> Path | None:
    """Record the landing on the item; close it when `close`.

    The marker is written either way, so a landing is processed once. A
    human can still close an item the loop left open; the loop will not
    reopen one a human closed.

    Returns None when the item's front matter starts with a fence and parses to
    no keys: the landed marker and the closing move would be dumped over an empty
    dict, which is the destruction this module's writers refuse (#1020). The
    caller's ledger row is written whether or not this write happened — see the
    note on the item.
    """
    text = item.path.read_text(encoding="utf-8")
    fm, body = _split_frontmatter(text)
    if _unparsed_guard(item.path, text, fm, "close_landed"):
        return None
    stamp = now_stamp()
    where = f"round {round_id}" if round_id else "a vault round"
    entry = (f"**{stamp}** — automod landed as `{commit[:8]}` ({where}, "
             f"{'settled' if round_id else 'committed'} {settled_at}). "
             + (f"Closed: {why}" if close else f"Left open: {why}"))
    log = list(fm.get("activity_log") or [])
    log.append(entry)
    fm["activity_log"] = log
    fm["updated"] = stamp
    fm[LANDED_MARKER] = commit
    # `normalize_tags`, never a bare iteration — the rule `_apply_status` states
    # and `app/backlog_tags.py` exists to enforce: a `tags` field that YAML gave
    # back as a *string* (a model answering the schema's array with prose, which
    # `youtube_digest` shipped four of) iterates one tag per character, and a
    # writer that iterates it and re-dumps the result writes 47 one-letter tags
    # over the item's real ones. Until this close began removing tags, only the
    # additive branch here read the field; now both do, and the one that subtracts
    # corrupts just as loudly.
    raw_tags = fm.get("tags")
    stored = normalize_tags(raw_tags)
    have = list(stored)
    if tags:
        have = have + [t for t in tags if t not in have]
    if close:
        fm["status"] = "done"
        fm["completed"] = stamp
        # Every close takes `needs-human` off (#1146, and since 2026-09-27
        # without exception): what a landing still owes is the item's `owed`
        # list, settled by the owed-check job, never a tag a person must notice.
        # Removal only ever subtracts, so a tag list the caller wrote in some
        # other order comes back in that order.
        if NEEDS_HUMAN_TAG in have:
            have = [t for t in have if t != NEEDS_HUMAN_TAG]
    # Write the field back only when this call changed the list or repaired its
    # shape — `update_frontmatter`'s `changed` rule, for the same reason: an item
    # with no `tags` key must not gain an empty one from a writer that merely
    # closed it.
    if have != stored or (raw_tags is not None and not isinstance(raw_tags, list)):
        fm["tags"] = have
    section = (f"\n\n## Automod landed — {stamp[:10]}\n\n`{commit[:8]}`, {where}, "
               f"{'settled' if round_id else 'committed'} {settled_at}.\n\n"
               + ("**Closed.** " if close else "**Left open.** ") + why + "\n")
    # Locked replace. This is the finalizer's write — the one the promote path
    # makes while the autocode source is moving statuses on its worker tick — and
    # it dumps an `fm` parsed before it, so an activity row another lane appended
    # in that window survives only because `write_item` re-reads the file inside
    # this critical section (#3036). `O.add_owed` below deliberately runs after the
    # lock is released: it is itself a locked writer of the same file.
    with commit_lock(item.path) as lock:
        BW.write_item(item.path, fm, f"{body.rstrip()}{section}", lock=lock)
    if fm.get("human_clauses"):
        # What the item itself records as owed is owed from the moment its landing
        # is recorded, whoever the caller is and whether or not this call closes.
        # A close has to carry it past the close — the reason the tag used to be
        # kept "unasked" — and #1910 is the other half: a landing that LEAVES THE
        # ITEM OPEN owes it too, and gating this write on `close` is how #1896's
        # four recorded post-landing checks reached the `item_landed` row at
        # 12:03:11Z and never reached the board. `add_owed` dedupes by text, so
        # the sweep's own write beside this one cannot ask twice.
        from scripts.automod import owed as O
        O.add_owed(item.path, human_clauses_of(None, fm), kind="check",
                   activity="owed after landing")
    return item.path


_CLOSE_SWEEP_LOCK = threading.Lock()


def close_settled_items(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS, *,
                        close_members: bool = True, backlog_dir: Path | None = None,
                        dry_run: bool = False) -> list[dict]:
    """The sweep: note every settled landing on its item, close the ones whose
    round said the acceptance check was met.

    Only `met` closes. The round is the only party that judged the acceptance
    and it is asked in a structured finalizer, not read out of prose; anything
    else — `deferred` with the ids it waits on, `not_met`, or no outcome at all
    because the round predates the finalizer — is noted and left for a human.
    A closed item is never re-triaged, which is why the default is to leave
    it open rather than guess.

    Since #1675 the sweep can be rehearsed. `backlog_dir` reads the candidate
    items from that directory instead of the module's `BACKLOG_DIR`, which is
    what makes a copy of the board a thing you can run this against; the ledger
    is still whatever you pass, so the landings under test can be real.
    `dry_run` decides and reports without writing. It returns one row per landing
    the sweep would act on, keyed like the `item_landed` ledger row it would have
    appended — `item_id`, `closed`, `acceptance`, `reason`, `round_id`, `commit`,
    `vault`, `acceptance_source`, `human_clauses` — plus `written: False`, and one
    row per umbrella member it would fold, carrying `via` with the umbrella's id
    alongside those fields. Nothing is touched: not the item files
    (`close_landed` stamps `automod_landed` and rewrites the whole file, and would
    append a `## Automod landed` section), not the owed list, not the ledger.
    Skipping only the status flip would be worse than not rehearsing at all: the
    stamp is what makes the next real sweep skip that landing as already-noted.
    So a dry row is an unsaved ledger row, which is why it carries the detail the
    live sweep's return value does not — that one stays the three-key summary its
    three callers read, because what it decided is on disk beside it.

    Both knobs default to what the sweep has always done. #1626's copy-and-strip
    replay is the case to watch: `open_items` skips `done`, so a copied item must
    be reset off `done` *and* cleared of its landed marker, or the rehearsal
    reports zero closures and looks like the pass it asked for.
    """
    # One sweep at a time. Housekeeping runs it in a worker thread and
    # `autocode.execute` runs it at the end of a vault-landing turn; the
    # landed-marker check and the write are not atomic, so two overlapping
    # sweeps could both record the same landing.
    with _CLOSE_SWEEP_LOCK:
        return _close_settled_items(ledger, boards, close_members=close_members,
                                    backlog_dir=backlog_dir, dry_run=dry_run)


def _close_settled_items(ledger: Path, boards: tuple[str, ...] | None, *,
                         close_members: bool, backlog_dir: Path | None,
                         dry_run: bool) -> list[dict]:
    from scripts.automod import state as S
    by_id = {i.id: i for i in open_items(boards, backlog_dir=backlog_dir)}
    done: list[dict] = []
    for landing in _settled_after_reverify(ledger):
        item = by_id.get(landing["item_id"])
        if item is None:
            continue
        fm, _ = _split_frontmatter(item.path.read_text(encoding="utf-8"))
        # The marker means *this landing has been noted*: `close_landed` stamps it
        # whether or not it closes, so it is not evidence that the item is settled.
        # The landing that left #608 and #617 open in `draft` also fenced them off
        # from their own later, clean landing — a marker naming another commit has
        # nothing to say about this one (#1318).
        marked = str(fm.get(LANDED_MARKER) or "") or next(
            (str(fm.get(m)) for m in _LEGACY_LANDED_MARKERS if fm.get(m)), "")
        if marked and _same_commit(marked, str(landing["commit"])):
            continue
        outcome = landing.get("outcome") or {}
        # The review rung's own `post_landing` verdicts, honoured here rather
        # than by the implementer — which is inside the round and cannot know
        # that a clause needs live traffic. A clause so marked reads as met
        # for the purpose of "did the round do its job" and holds the item
        # open for the purpose of "has anyone confirmed it".
        outcome = apply_post_landing(outcome, post_landing_clause_ids(item.path)) or outcome
        acc = outcome.get("acceptance")
        # A deferral to nothing but this item is a deferral to nothing, which
        # `parse_outcome` has always read as `not_met`; an outcome stored before it
        # dropped the self id is read the same way here, or "close this when that
        # closes" waits on its own closing (#4652, #4988, #5329).
        self_deferred = self_only_deferral(outcome, item.id)
        if self_deferred:
            acc = "not_met"
        human = list(human_clauses_of(None, fm))
        # A path the loop may never write is the same shape of debt as a
        # post-landing check: the round did what it could, and the rest is
        # owed. Reported rather than hidden, which is what `git add -f` was —
        # and only the entries that name a path are owed at all, so a round
        # whose finalizer answered `{"path": "None"}` mints an entry a person
        # can act on rather than "apply `None`: None" (#1909).
        paths_owed = human_paths_owed(outcome.get("human_paths"))
        for idx in (outcome.get("post_landing_clauses") or []):
            human.append(f"confirm clause {idx} now that the change is live")
        tags: tuple[str, ...] = ()
        if acc == "met" and (human or paths_owed):
            # #1210: the loop's half is done, so the item closes. What is
            # still owed goes on the item's `owed` list, which the owed-check
            # job settles (scripts/automod/owed.py). Until 2026-09-27 it was
            # the `needs-human` tag, which nothing ever came back for: 257
            # closed items piled up, and Alan ruled that nothing parks on him.
            close = True
            why = ("the round reported every acceptance clause met, so the item closes; still "
                   "owed, for the owed-check job: " + "; ".join(human + paths_owed))
        elif acc == "met":
            close = True
            refused = outcome.get("item_verdict_refused")
            stood_in = {"vault_review": "the vault review", "code_review": "the review rung"}.get(
                str(outcome.get("source") or ""))
            if landing.get("kind") == HELD_BY_HEAD:
                # #2691. The sha has to be in the sentence, not only in the
                # marker: a reader of the item must be able to tell that the
                # content reached `main` through someone else's commit and that
                # this route recorded it deliberately.
                why = ("the vault review graded every acceptance clause met, and HEAD already "
                       f"holds every path the land named from {landing['commit']} — a commit "
                       "that is not this turn's took the bytes, so that sha is recorded as the "
                       "landing and nothing was re-implemented")
            elif stood_in:
                why = (f"{stood_in} graded every acceptance clause met; "
                       + (f"the turn's own `{refused}` was not taken, because its round landed"
                          if refused else "the turn ended without reporting an outcome"))
            elif refused:
                why = (f"the round reported every acceptance clause met; its `{refused}` was not "
                       f"taken, because its round landed")
            else:
                why = "the round reported the acceptance check met"
            why += f" — {outcome['summary']}" if outcome.get("summary") else ""
        elif acc == "deferred":
            ids = ", ".join(f"#{i}" for i in outcome.get("deferred_to") or []) or "an unnamed follow-up"
            close, why = False, (f"the round deferred the acceptance check to {ids}; "
                                 f"close this when that closes")
        elif acc == "not_met" and (ungraded := outcome.get("acceptance_ungraded")):
            # #2263 clause 5. Not the round's refusal — nobody graded the
            # contract, so the sweep wrote `not_met` itself rather than take a
            # `met` backed by no clause rows. The note has to say that, or the
            # item comes back with a refusal nobody made.
            close, why = False, (f"the acceptance check was never graded ({ungraded}), so the "
                                 f"turn's `met` was not taken; the item stays open for a "
                                 f"landing that records a verdict per clause")
        elif self_deferred:
            close, why = False, ("the round deferred the rest of the acceptance check to this "
                                 "item itself, which names no handoff; owed-check decides "
                                 "whether to reopen it for those clauses or close it")
        elif acc == "not_met":
            unmet = unmet_clauses(outcome)
            close, why = False, ("the round landed but reported the acceptance check not met"
                                 + (f" (clause(s) {unmet}); offered again for those" if unmet
                                    else ""))
        elif outcome.get("item_verdict_refused"):
            close, why = False, (f"the turn reported `{outcome['item_verdict_refused']}` for a round "
                                 f"that landed, which was not taken, and the review rung did not "
                                 f"grade every clause met; owed-check decides")
        else:
            close, why = False, ("the round recorded no structured outcome, and the review rung "
                                 "did not grade every clause met; owed-check decides")
        # #3017: THE SECOND CLOSER. `owed.close_item` refuses an item whose
        # `hand_run:` receipt exits non-zero, but this sweep closes on its own
        # route, and that route is the one that actually killed the most recent
        # carrier of the PS-3 apply: `grep "closed by owed-check" backlog/2998-*.md`
        # has no match, while #2998's body carries THIS branch's verbatim
        # `**Closed.**` paragraph ("the round reported every acceptance clause
        # met, so the item closes; still owed…"). A guard living on only one of
        # two write surfaces is no guard at all, so both read the same predicate —
        # one measurement, one answer, and the two closers cannot disagree about
        # whether the by-hand run has happened. What the round owed in paths stays
        # on the item's `owed` list either way: the `add_owed` calls below are not
        # conditional on the close (#1910).
        #
        # #3461: "both" was still wrong, and being wrong is what hid the gap — a
        # reader who believes there are two closers stops looking at two. Four
        # routes reach `done` on a met landing: this one, `owed.close_item`, the
        # member-fold just below (which tests the UMBRELLA's `fm`, never the
        # member's), and `desired_statuses`' met-landing branch. All four ask
        # `owed.hand_run_pending`; its docstring carries the enumeration, and
        # `git grep -n hand_run_pending scripts/automod/` is the check.
        if close:
            from scripts.automod import owed as _O
            _held, _receipt_why = _O.hand_run_pending(fm)
            if _held:
                close = False
                why = (f"its hand_run is still unexecuted — receipt {_held['receipt']!r} "
                       f"{_receipt_why} — so the item stays open as the standing carrier; "
                       f"otherwise the round's own report would have closed it, because "
                       f"{why}")
        # The row this landing would be recorded as. Built once so the dry run
        # reports exactly the row the live sweep appends — the rehearsal is only
        # worth having if a `closed` here is the `closed` on the ledger.
        row = {"item_id": item.id, "closed": close, "acceptance": acc,
               "round_id": landing["round_id"], "commit": landing["commit"],
               "vault": landing["vault"], "reason": why[:300],
               "acceptance_source": outcome.get("source") or "round",
               "human_clauses": human + paths_owed}
        if landing.get("kind"):
            # #2691: `held_by_head` on the row, so a later reader can tell a
            # landing whose content arrived in someone else's commit from one
            # this turn made. Absent means committed, as it always did.
            row["kind"] = landing["kind"]
        if dry_run:
            done.append({**row, "written": False})
        else:
            close_landed(item, commit=landing["commit"], round_id=landing["round_id"],
                         settled_at=str(landing.get("settled_at") or ""), close=close, why=why,
                         tags=tags)
            if human or paths_owed:
                # #1910: what the item owes is not conditional on the landing
                # closing. The `met` branch mints these entries because a close
                # must not lose them (#1210); a `not_met`, `deferred` or
                # refused close mints them because the debt exists from the
                # landing either way — #1896's four recorded checks were read
                # into its `item_landed` row and written nowhere a job reads,
                # because this line required the close. The status move beside
                # it mints a `decide` entry; these are the `check`/`path` ones,
                # and `add_owed`'s dedupe means `close_landed`'s unasked write
                # and this one still ask for each check once.
                from scripts.automod import owed as O
                O.add_owed(item.path, human, kind="check", activity="owed after landing")
                O.add_owed(item.path, paths_owed, kind="path", activity="owed after landing")
            S.append_event({**row, "event": "item_landed"}, path=ledger)
            done.append({"item_id": item.id, "closed": close, "acceptance": acc})
        # An umbrella that closed `met` closes the members it consolidated.
        # `not_met`, `deferred` and no-outcome leave them folded: the
        # umbrella's own note says why, and a human can `unfold_umbrella`.
        if close and close_members and item.members:
            from scripts.automod import owed as _O
            by_all = {i.id: i for i in open_items(None, backlog_dir=backlog_dir)}
            for mid in item.members:
                member = by_all.get(int(mid))
                if member is None:
                    continue
                mfm, _ = _split_frontmatter(member.path.read_text(encoding="utf-8"))
                if mfm.get(LANDED_MARKER):
                    continue
                # #3461: the FOURTH CLOSER, and until now it read no guard at
                # all. The fold closes a member on the UMBRELLA's landing, with
                # the umbrella's sha, and read the member's front matter only to
                # skip already-landed ones — so a grouped hand-run carrier was
                # held by neither surface: this sweep's `if close:` hold below
                # tests the UMBRELLA's `fm`, and `ready_confirmed`'s #3289 hold
                # sits after its own `if is_grouped(item): continue`. One
                # predicate, read here on the `mfm` already in hand.
                _mheld, _mwhy = _O.hand_run_pending(mfm)
                if _mheld:
                    held_reason = (f"its hand_run is still unexecuted — receipt "
                                   f"{_mheld['receipt']!r} {_mwhy} — so the umbrella's "
                                   f"landing does not fold it closed")
                    if dry_run:
                        done.append({"item_id": member.id, "closed": False,
                                     "acceptance": "met", "via": item.id, "written": False})
                        continue
                    # Held, and NOT marked landed: `close_landed` stamps the
                    # marker either way, and the marker means "this landing was
                    # processed", which would fence the member off from every
                    # later fold as well as this one. An activity line is what
                    # `owed.close_item` writes on its own refusal, so all four
                    # refusals name the receipt the same way.
                    update_frontmatter(member.path, {}, activity=held_reason)
                    done.append({"item_id": member.id, "closed": False, "acceptance": "met",
                                 "via": item.id})
                    continue
                fold = {"item_id": member.id, "closed": True, "acceptance": "met",
                        "via": item.id, "round_id": landing["round_id"],
                        "commit": landing["commit"],
                        "reason": f"landed via umbrella #{item.id} as "
                                  f"{landing['commit'][:8]}"}
                if dry_run:
                    done.append({**fold, "written": False})
                    continue
                close_landed(member, commit=landing["commit"], round_id=landing["round_id"],
                             settled_at=str(landing.get("settled_at") or ""), close=True,
                             why=fold["reason"])
                S.append_event({"event": "item_closed", "item_id": member.id, "by": "umbrella",
                                "umbrella_id": item.id, "round_id": landing["round_id"],
                                "commit": landing["commit"]}, path=ledger)
                done.append({"item_id": member.id, "closed": True, "acceptance": "met",
                             "via": item.id})
    return done


def post_landing_clause_ids(path: Path | None) -> list[int]:
    """Clause indices the review rung marked `post_landing` on this item."""
    if path is None or not Path(path).exists():
        return []
    fm, _ = _split_frontmatter(Path(path).read_text(encoding="utf-8"))
    out: list[int] = []
    for raw in (fm.get("post_landing_clauses") or []):
        try:
            n = int(raw)
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in out:
            out.append(n)
    return sorted(out)


def mark_clause_post_landing(item_id: int, clause: int, note: str = "",
                             round_id: str = "") -> bool:
    """Record that clause N of item `item_id` can only be observed live.

    Written by `gate.rung_review` on a PASS, so the mark is a fact the
    grader established about a change that is about to land — not a claim
    the implementer made about its own work. Idempotent: a clause marked
    twice by two rounds is marked once.
    """
    paths = sorted(BACKLOG_DIR.glob(f"{int(item_id)}-*.md"))
    if not paths:
        return False
    path = paths[0]
    fm, _ = _split_frontmatter(path.read_text(encoding="utf-8"))
    existing = [int(x) for x in (fm.get("post_landing_clauses") or [])
                if str(x).lstrip("-").isdigit()]
    if int(clause) in existing:
        return False
    return update_frontmatter(
        path, {"post_landing_clauses": sorted(existing + [int(clause)])},
        activity=(f"review marked acceptance clause {int(clause)} as observable "
                  f"only after landing"
                  + (f" ({round_id})" if round_id else "")
                  + (f": {note}" if note else "")))


def note_review_advisories(item_id: int, round_id: str, seams: list[str],
                           findings: list[str]) -> bool:
    """Record what a PASSING review still said, on the item.

    The review prompt has always promised the grader that an untestable seam
    is "recorded for the item as a post-landing check", and nothing did it:
    on a pass `rung_review` kept the clauses and dropped the advisory text,
    so the only record was a findings string in `gate.json`, deleted with the
    round. Seam texts accumulate under `post_landing_seams` (deduplicated);
    advisory findings go on one activity line with the seams.

    Recorded, not enforced: the item is NOT held open `needs-human` for a
    seam. 23 of the grader era's first 30 seams were untestable by the
    grader's own word, and holding on them would park nearly every landing.
    """
    seams = [" ".join(str(s).split())[:300] for s in (seams or []) if str(s).strip()]
    findings = [" ".join(str(f).split())[:300] for f in (findings or []) if str(f).strip()]
    if not seams and not findings:
        return False
    path = _item_path(item_id)
    if path is None:
        return False
    fm, _ = _split_frontmatter(path.read_text(encoding="utf-8"))
    existing = [str(s) for s in (fm.get("post_landing_seams") or [])]
    merged = existing + [s for s in seams if s not in existing]
    parts = []
    if seams:
        parts.append("post-landing seams: " + " | ".join(seams))
    if findings:
        parts.append("advisory findings: " + " | ".join(findings))
    return update_frontmatter(
        path, {"post_landing_seams": merged} if seams else {},
        activity=(f"automod review passed round {round_id} with advisories — "
                  + "; ".join(parts))[:2000])


def record_human_paths(item_id: int, human_paths: list[dict],
                       round_id: str = "") -> list[str]:
    """Record paths a round needed and the loop may never write.

    `close_settled_items` treats these exactly like a human clause, which since
    #1210 means: a `met` landing closes and each usable path is a `path` entry
    on the item's `owed` list — written here, and the sweep's own write dedupes
    against it — which the owed-check job settles. The debt is what survives the
    closure, not an open row in the triage pool and never a tag. Returns the
    paths recorded.
    """
    if not human_paths:
        return []
    paths = sorted(BACKLOG_DIR.glob(f"{int(item_id)}-*.md"))
    if not paths:
        return []
    path = paths[0]
    fm, _ = _split_frontmatter(path.read_text(encoding="utf-8"))
    existing = list(fm.get("human_paths") or [])
    seen = {usable_path(e.get("path") if isinstance(e, dict) else e) for e in existing}
    added: list[dict] = []
    for hp in human_paths:
        if not isinstance(hp, dict):
            continue
        # `usable_path`, not a truthiness test on the raw value: #1843's
        # finalizer reported the literal word `"None"`, which is truthy, so the
        # old `if not rel` guard let it through and the item gained a `path`
        # owed entry reading "apply `None`: None" — an entry naming no file,
        # which no owed-check can settle (#1909).
        rel = usable_path(hp.get("path"))
        if not rel or rel in seen:
            continue
        entry = {"path": rel, "reason": str(hp.get("reason") or "").strip()[:300]}
        existing.append(entry)
        seen.add(rel)
        added.append(entry)
    if not added:
        return []
    update_frontmatter(
        path, {"human_paths": existing},
        activity=(f"round {round_id or '?'} needed paths the loop may not write, "
                  f"owed to the owed-check job: "
                  + ", ".join(f"`{e['path']}`" for e in added)))
    from scripts.automod import owed as O
    # The same renderer the landing sweep uses, so the two writes for one path
    # carry identical text and `add_owed`'s dedupe collapses them.
    O.add_owed(path, human_paths_owed(added), kind="path")
    return [e["path"] for e in added]


def work_title_for_round(ledger: Path, round_id: str) -> str:
    """What a round was FOR, in words a person recognises.

    "Promoted SM_20260909_160856" was the toast, and the spoken version of it
    is a date read out one digit at a time. The round id is bookkeeping and
    lives in the ledger row; the thing worth hearing is the item's name. Three
    sources, cheapest first: the implement turn's own `started` event carries
    the name; failing that the triage event does; failing that the round's
    goal, which for an unattended round names the item in its first sentence.
    Empty when nothing is known — the caller says something generic rather
    than falling back to the id.
    """
    rid = str(round_id or "")
    item_id = None
    for d in _ledger_events(ledger, "backlog_implement"):
        if d.get("phase") == "finished" and str(d.get("round_id") or "") == rid:
            item_id = int(d["item_id"])
    if item_id is not None:
        for kind in ("backlog_implement", "backlog_triage"):
            for d in reversed(_ledger_events(ledger, kind)):
                if int(d["item_id"]) == item_id and d.get("name"):
                    return str(d["name"]).strip()[:120]
        for item in open_items(None):
            if item.id == item_id and item.name:
                return item.name.strip()[:120]
    for d in reversed(_ledger_events(ledger, "round_start", require_item=False)):
        if str(d.get("round_id") or "") == rid and d.get("goal"):
            goal = " ".join(str(d["goal"]).split())
            head = goal.split(". ")[0]
            return (head if len(head) <= 120 else head[:117].rsplit(" ", 1)[0] + "…")
    return ""


# ── Status is the pipeline's state machine ──────────────────────────────────
#
# Until 2026-09-09 the loop wrote `status` in exactly two places, both `done`.
# A `confirmed` verdict left the item wherever it was; a round never set
# `in_progress`; #353 landed while still `draft`. The ledger was the state
# machine and the board showed none of it. Now:
#
#   draft ──autotriage confirms──▶ up_next ──round opens──▶ in_progress
#                 │                                               │
#                 └──already_done / stale──▶ done ◀── landed & met, or unnecessary
#
# and back to `up_next` when an attempt ends without a verdict (external,
# incomplete, infra, rolled back, reopened). `done` is terminal for this
# writer. A human may set any status by hand; the loop only rewrites a status
# it has a ledger opinion about.
# `PIPELINE_STATUSES` / `OPEN_STATUSES` come from `app.backlog_status`, which
# five readers share; see that module for why a status outside it is the
# failure mode rather than disagreement about what is inside it.
TRIAGE_POOL_STATUS = "draft"
IMPLEMENT_POOL_STATUS = "up_next"


# A confirmation that arrived while the implement pool was full: triaged,
# judged real, parked in `draft` until a slot opens. Visible on the item
# the way `needs-human` is; the ledger (`held: true` on the verdict, then a
# `backlog_confirm_released`) is the source of truth. See
# `held_confirmations`.
HELD_TAG = "confirmed-held"

# ── The sweep's rank ────────────────────────────────────────────────────────
#
# A sweep (`select_sweep_batch` / `record_sweep_verdicts`, driven by
# autotriage's sweep mode) reads a batch of items in one turn and either
# retires each one or ranks it: `worth` (how much the system gains) and
# `size` (what a round would cost). The rank is written to front matter and
# tagged `swept`; a `worth: low` draft is also tagged `parked`, the exit that
# replaced expiry for an item nobody asked for: open, visible, never expired,
# and since 2026-09-27 `triage_pool`'s fallback, offered only when no unparked
# draft waits. Never a hold on a person, and no dispatch effect on an `up_next`
# item. `rank_key` orders the triage pool, the implement pool and the
# held-confirmation release, so the loop works the best item it knows about.
SWEPT_TAG = "swept"
PARKED_TAG = "parked"
WORTH_LEVELS = ("high", "medium", "low")
SIZE_LEVELS = ("small", "medium", "large")
# Unranked sorts between medium and low: the sweep has not read it yet, and
# an item the sweep called medium was judged worth more than a guess.
_WORTH_ORDER = {"high": 0, "medium": 1, "": 2, "low": 3}
_SIZE_ORDER = {"small": 0, "medium": 1, "": 1, "large": 2}

# ── The human's priority ────────────────────────────────────────────────────
#
# `priority` in front matter is the one field on an item a person sets to
# say how much they want it, and until 2026-09-16 no pool read it: the MCP
# writer stamped `medium` on everything it filed, the HTTP route stamped
# `none`, and the loop ordered on the sweep's `worth`. Alan's rule: the pace
# is tolerable if the tag is honoured, so `priority_key` sorts ahead of
# `rank_key` in every pool — triage, sweep, implement, the held release —
# and a single candidate that outranks every member of the cluster group
# triage would take goes first (`priority_beats`). The default is `low`, on
# both writers and on read: a value nobody chose must not outrank one
# somebody did. `none`, an absent key or an unknown word all read as `low`;
# `backfill_priority` writes the word onto the files that had none.
PRIORITY_LEVELS = ("high", "medium", "low")
DEFAULT_PRIORITY = "low"
_PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}


def priority_key(item: Item) -> int:
    """Sort key: high before medium before low. Anything else is low."""
    return _PRIORITY_ORDER.get(str(item.priority or "").strip().lower(),
                               _PRIORITY_ORDER[DEFAULT_PRIORITY])


def is_high(item: Item) -> bool:
    """A `high` item is the one a person asked for next: it goes ahead of a
    sweep batch, a cluster and a live blocker in triage, its confirmation is
    never held by the depth gate, and it is first in the implement order."""
    return priority_key(item) == _PRIORITY_ORDER["high"]


def _created_ts(item: Item) -> float | None:
    try:
        c = datetime.fromisoformat(str(item.created).replace("Z", "+00:00"))
        if c.tzinfo is None:
            c = c.replace(tzinfo=timezone.utc)
        return c.timestamp()
    except (ValueError, AttributeError, TypeError):
        return None


def recency_key(item: Item) -> tuple[float, int]:
    """Age as a sort key: oldest first — except within `high`, where the
    NEWEST goes first. A high item is a person asking for it next, and the
    board carried 87 open highs on 2026-09-16 (17 ready, 9 held), most of
    them months old; oldest-first would have put the one just raised
    behind all of them. An unknown `created` sorts last either way."""
    ts = _created_ts(item)
    if is_high(item):
        return (float("inf") if ts is None else -ts, item.id)
    return (float("inf") if ts is None else ts, item.id)


def priority_beats(item: Item, others) -> bool:
    """True when `item` is strictly higher priority than every one of
    `others` — the single-pool candidate against a cluster's members."""
    others = list(others)
    return bool(others) and priority_key(item) < min(priority_key(o) for o in others)


def backfill_priority(boards: tuple[str, ...] | None = None, *,
                      default: str = DEFAULT_PRIORITY, dry_run: bool = False,
                      reset_open: bool = False,
                      backlog_dir: Path | None = None) -> list[dict]:
    """Write `default` onto every item — any board, any status — whose
    `priority` is absent, `none`, or not one of `PRIORITY_LEVELS`.

    `reset_open` is the stronger reading of "default low for existing
    items": every OPEN item is written `default` whatever it carries, so the
    high tier starts empty and a person raises what they want next. Never
    run by anything but a human's `round priority-backfill --reset-open`;
    the value it overwrites is kept in the activity line.

    One activity line per file so the change is on the item's own record. A
    file whose YAML does not parse is reported `skipped`, never rewritten
    (`update_frontmatter` refuses it). Returns one row per item touched or
    skipped; `dry_run` reports without writing.
    """
    out: list[dict] = []
    for item in all_items(boards, backlog_dir=backlog_dir):
        fm, _ = _split_frontmatter(item.path.read_text(encoding="utf-8"))
        raw = fm.get("priority")
        valid = _level(raw, PRIORITY_LEVELS)
        if valid and not (reset_open and item.status in OPEN_STATUSES and valid != default):
            continue
        row = {"item_id": item.id, "status": item.status, "was": raw, "now": default}
        if dry_run:
            out.append({**row, "written": False})
            continue
        why = (f"it was {raw!r} and no pool read that" if not valid
               else f"reset from {raw!r} by hand so the high tier starts empty")
        ok = update_frontmatter(
            item.path, {"priority": default},
            activity=f"automod: priority set to {default} — the board default since 2026-09-16; {why}")
        out.append({**row, "written": ok, **({} if ok else {"skipped": "frontmatter did not parse"})})
    return out


def rank_key(item: Item) -> tuple[int, int, int]:
    """Sort key: worth first, then size, then defects before proposals. Lower
    is better.

    The third element (2026-09-16): within one worth/size a research proposal
    filed by the YouTube digest sorts after a defect. Measured over the week
    to 2026-09-16, proposal rounds landed 2 of 29 against 30 of 96 for
    defects, and 38 of the 74 `up_next` items were proposals — so an equal
    rank was handing half the implement pool to the shape that resolves
    slowest. A proposal still runs; it runs after the bug beside it.
    """
    return (_WORTH_ORDER.get(item.worth, 2), _SIZE_ORDER.get(item.size, 1),
            1 if any(t in EVAL_SPAWN_TAGS for t in item.tags) else 0)


def is_swept(item: Item) -> bool:
    return SWEPT_TAG in item.tags


def is_parked(item: Item) -> bool:
    return PARKED_TAG in item.tags


def set_status(item_id: int, status: str, why: str, *,
               add_tags: tuple[str, ...] = (), remove_tags: tuple[str, ...] = ()) -> bool:
    """Move an open item, once, with the reason in its log. False if it is
    not open, already there, or `done` (terminal for this writer)."""
    if status not in PIPELINE_STATUSES:
        raise ValueError(f"unknown status {status!r}")
    for item in open_items(None):
        if item.id == int(item_id):
            return _apply_status(item.path, status, why,
                                 add_tags=add_tags, remove_tags=remove_tags)
    return False


def _apply_status(path: Path, status: str, why: str, *,
                  add_tags: tuple[str, ...] = (), remove_tags: tuple[str, ...] = ()) -> bool:
    """Write one status move onto an item file, reason in its activity log.

    The loop's writer. `set_status` reaches it by id through `open_items`;
    the off-vocabulary rescue reaches it by path, because the item it is
    fixing is by definition not in `open_items`. It is not the only writer of
    `status` on the board — Mission Control's route writes it too — which is
    why what the two share is a function both import
    (`app.backlog_move.record_status_move`) rather than a second copy of the
    log line, the `updated` stamp and the `completed` stamp (#1023).

    Refuses a file whose front matter did not parse, before any other check:
    the item it is reached through was loaded with defaulted fields, so an
    unparseable file looks perfectly open here right up until the write
    destroys it (#1020).

    Read, guards, the recorder's own edits and the replace all sit inside
    `commit_lock(path)`. This is the writer the autocode source runs on every
    worker tick and the reconciler runs after a landing, while Mission Control
    answers a board save for the same item — the two status writers the doc
    names above. Holding the lock over the read is what stops a move computed
    from a superseded parse from overwriting one that already landed (#3036).
    """
    with commit_lock(path) as lock:
        text = path.read_text(encoding="utf-8")
        fm, body = _split_frontmatter(text)
        if _unparsed_guard(path, text, fm, "_apply_status"):
            return False
        if fm.get("status") == status or fm.get("status") == "done":
            return False
        # A take-back is the tag actually coming off, or the item going back into
        # the implement pool. The reconciler passes the tag on every move, so
        # without this a move to `draft` of an item that never carried it erased
        # the `decide` entry the owed-check job needed to find it.
        takes_back = NEEDS_HUMAN_TAG in remove_tags and (
            NEEDS_HUMAN_TAG in normalize_tags(fm.get("tags")) or status == IMPLEMENT_POOL_STATUS)
        # What a move *writes* is `app.backlog_move`, shared with the Mission Control
        # route (#1023). What stays here is this writer's own policy about which moves
        # it accepts, and it cannot move into the shared recorder: `done` is terminal
        # for the loop, while a human reopening a closed card from the board has to be
        # allowed — the two writers legitimately disagree there.
        if not record_status_move(fm, status, why, add_tags=add_tags,
                                  remove_tags=remove_tags):
            return False
        if takes_back:
            _take_back(fm)
        return BW.write_item(path, fm, body, lock=lock)


def _steward_claims(ledger: Path) -> dict[int, tuple[float, str, str]]:
    """`{item_id: (ts, status, note)}` for each item's NEWEST `steward_move` row.

    Those rows are what `workers/sources/board_steward.py:apply_moves` appends for a
    move whose writer said yes (#3467). Before them, nothing on the ledger
    distinguished a status the board steward WROTE from one it merely proposed — the
    tick's aggregate `board_steward` row carries PROPOSED moves on every tick and an
    empty `applied` list while `apply: false` — so `desired_statuses` had no way to
    abstain and `reconcile_statuses` reverted the steward's park on its next autocode
    poll while booking the revert as its own `status_moved` row.

    Newest is decided by `ts` and not by file order — the rule `confirmed_verdicts`
    uses — so a rotation or a replay handing the reader the rows out of order cannot
    revive a superseded claim. A row naming a status outside `OPEN_STATUSES` is
    skipped: this is a status answer, and `done` is not the steward's to give —
    closing stays `close_settled_items`'s alone, which is why `STEWARD_STATUSES` has
    no `done` in it either.

    ARCHIVE-AWARE, because the thing it abstains on is a permanent fact (#4412).
    The retention sweep folds rows older than `LEDGER_ARCHIVE_AGE_DAYS = 14` out of
    the live file and into `promotions-archive-<YYYYMM>.jsonl.gz`, and the
    confirmation this claim defers to was already read over live PLUS those
    rotations (`confirmed_verdicts(ledger, with_archives=True)`, below in
    `desired_statuses`). Read live-only, the claim therefore dies fourteen days
    after the steward wrote it while the verdict it outranks keeps counting — so
    the table re-derives the status the steward wrote, `reconcile_statuses` moves
    the item back, and #3467's guarantee expires on a schedule. Measured on the live
    store at this round's start: the five items churning hardest
    (`3024`, `3041`, `3196`, `3284`, `3877`) each carry exactly one `steward_move` row,
    all dated 2026-11-08T03:48Z — twelve days before the reading, so the next fold two
    days out retires all five claims at once. Four of them are named in the #3612 comment
    inside `desired_statuses` as the items the 2026-11-03..07 folds parked the same way
    one read earlier; this is that defect one row later, and the fold that lands it is
    scheduled, not hypothetical.
    The comparison this row feeds is `claim[0] >= machine_event.get(iid, 0.0)`, so
    `_machine_event_ts` reads the same corpus for the same reason: two sides of one
    inequality may not be measured over two different sets of rows.
    """
    out: dict[int, tuple[float, str, str]] = {}
    for d in _ledger_events(ledger, "steward_move", merged=True):
        try:
            iid = int(d["item_id"])
        except (TypeError, ValueError):
            continue
        status = str(d.get("to") or "")
        if status not in OPEN_STATUSES:
            continue
        ts = float(d.get("ts") or 0.0)
        if ts >= out.get(iid, (0.0, "", ""))[0]:
            out[iid] = (ts, status, str(d.get("note") or ""))
    return out


def _machine_event_ts(ledger: Path, confirmed: dict[int, dict]) -> dict[int, float]:
    """`{item_id: newest machine event}` — the timestamps that END a steward claim.

    Four kinds, and no more: the landing (`item_landed`), the promotion (`promoted`),
    a fresh confirmed verdict, and the re-triage mark (`backlog_retriage`). `promoted`
    names a round and never an item, so it joins through the `backlog_implement` row
    that opened the round — the same join `board_steward.item_refs` makes for the same
    reason.

    A `status_moved` row is deliberately NOT one of them, and the reason is the whole
    point of the change: that row is the very move the claim exists to stop, so a
    machine that could end the abstention by writing it would end it by doing the
    thing the abstention forbids, and the steward's write would last one poll. The
    re-triage mark is not that row. `retriage_spent_items` writes it as the loop's own
    second life — the same row `confirmed_verdicts` voids a contract against and
    `_awaits_triage` parks an item for — so it is a decision of the machine's, made
    after the steward's, and it is the third thing the abstention's own note promises:
    "until this item lands, is promoted or is re-triaged" (`desired_statuses`,
    #3467). The promise was in the reason string since `493740d2` while the corpus
    here counted three kinds, so an item re-triaged after a steward move kept the
    abstention for ever: #4276's claim of 2026-11-21T04:22:28Z outranked its
    re-triage of 2026-11-24T16:24:33Z by 3.5 days and held an item with no `triage:`
    key in `up_next`, where the dispatcher takes only confirmed items and autotriage
    reads only `draft` — 12 of the 21 disagreement rows in the window that filed
    #4591, the largest single driver of the sub-floor rate.

    All four resolve over live PLUS the rotations, because this returns one side of
    the inequality `claim[0] >= machine_event.get(iid, 0.0)` and the other side
    (`_steward_claims`, #4412) does. Measuring a claim over 60k rows and the events
    that retire it over 20k would let a claim outrank an event that is simply
    filed elsewhere: `3024`/`3041`/`3196`/`3284`/`3877` each have their `done`
    `backlog_implement` row — and with it the round their `promoted` row joins
    through — in `promotions-archive-202610.jsonl.gz` while their `steward_move`
    row is still live, so a live-only read here would leave a claim that a landed
    round had already answered standing over the table for ever. The marks are read
    through `retriage_marks(..., with_archives=True)` rather than a second decode of
    the row kind, so this side and the `_awaits_triage`/`confirmed_verdicts` side
    cannot fall out of step over which fold a mark survived.
    """
    out: dict[int, float] = {}

    def _note(iid: int, ts: float) -> None:
        if ts > out.get(iid, 0.0):
            out[iid] = ts

    for d in _ledger_events(ledger, "item_landed", merged=True):
        _note(int(d["item_id"]), float(d.get("ts") or 0.0))
    by_round: dict[str, int] = {}
    for d in _ledger_events(ledger, "backlog_implement", merged=True):
        rid = str(d.get("round_id") or "")
        if rid:
            by_round[rid] = int(d["item_id"])
    for d in _ledger_events(ledger, "promoted", merged=True, require_item=False):
        iid = by_round.get(str(d.get("round_id") or ""))
        if iid is not None:
            _note(iid, float(d.get("ts") or 0.0))
    for iid, ev in confirmed.items():
        _note(iid, float(ev.get("ts") or 0.0))
    for iid, ts in retriage_marks(ledger, with_archives=True).items():
        _note(iid, ts)
    return out


def desired_statuses(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS,
                     *, open_round_items: set[int] = frozenset(),
                     retriage_enabled: bool = True) -> dict[int, tuple]:
    """`{item_id: (status, why[, needs_human])}` — what the ledger says each
    open item's status should be. Only items the loop has an opinion about
    appear. The optional third element marks a spent attempt: the tag goes on
    with the move to draft and comes off with any move back into the pool.

    Pure, so the migration and the per-poll reconcile are the same function
    run against the same table, and so a test can read the table without a
    board. `open_round_items` is the set with a round in flight right now —
    the reconciler passes it, the migration passes what it can see.
    `retriage_enabled` is `workers.sources.autocode.retriage_spent`: with it
    off, a spend is a person's at once, as before the second life existed.

    One asymmetry is settled before the loop rather than inside it (#4412). Every arm of
    this function except the last two fires on a row it FOUND, so a decode that hands back
    no rows leaves only the `not triaged here` and `never triaged` arms reachable, and they
    fire for every item in the implement pool — the pile the next healthy read then pulls
    back. The witness that a store HAS history is a rotation beside it: rows are only ever
    in `promotions-archive-<YYYYMM>.jsonl.gz` because something wrote them, so a store with
    a rotation that decodes NOTHING end to end has failed to read, because
    `state._decode_ledger` swallows each shape a mid-rotation leaves and returns `[]` for
    it — a live file caught empty by an in-place rewrite, and a `.gz` whose stream is cut,
    which raises `EOFError` out of zlib rather than `OSError`. That one case answers
    nothing. It is kept that narrow on purpose: a live file empty with NO rotation beside
    it is a genuine absence, pinned by
    `tests/test_archived_confirmation_stays_in_the_pool.py::test_a_row_that_is_gone_rather_than_archived_does_move_it`
    (#3612's negative control), and a board with no ledger and no rotation is a fresh
    install; both still answer, including a never-triaged item parked as
    `never triaged; autotriage reads draft`.
    """
    ledger = Path(ledger)
    from scripts.automod import state as _S
    archives = _S.ledger_archives(ledger)
    if status_pass_store_mismatch(ledger) or (archives and not _S.ledger_rows(ledger)
            and not any(_S.ledger_rows(a) for a in archives)):
        return {}          # the store is not this board's, or a fold left it unread (#4412)
    # Archive-aware, like `held`, `verdicts` and `outcomes` beside it. Read from
    # the live file alone, a confirmation whose row the 14-day fold had rotated
    # was missing here while `triaged_ids` still said "confirmed": the item fell
    # through to the `iid in verdicts` branch below and was moved up_next → draft
    # as "triaged confirmed; not for the unattended loop", where neither triage
    # (it is triaged) nor a round (it is not in the pool) reads it. #3024, #3041,
    # #3068, #3196 and #3284 went that way on 2026-11-03..07, each right after a
    # fold. A row ages out of the live file, never out of being a confirmation
    # (#3612); the marks are widened with it so an archived confirmation voided
    # by an archived mark stays void.
    confirmed = confirmed_verdicts(ledger, with_archives=True)
    held = held_confirmations(ledger)
    verdicts = triaged_ids(ledger)
    outcomes = implement_outcomes(ledger)
    marks = retriage_marks(ledger, with_archives=True)
    # #3467: an applied board-steward move, and the newest machine event that ends its
    # claim on the item. Both read the rows `_ledger_events` already decoded, so this
    # is two filters over a file this function reads once regardless.
    steward_claims = _steward_claims(ledger)
    machine_event = _machine_event_ts(ledger, confirmed)
    # Re-triaged and not yet confirmed again: whatever the implement history
    # after the mark says (a landing that raced the mark, a human reopen before
    # the second triage), `up_next` would strand it — no contract, so neither
    # a round nor triage would take it.
    def _awaits_triage(iid: int) -> bool:
        return iid in marks and iid not in confirmed
    # A turn in flight is a `started` with nothing after it. `implement_outcomes`
    # reads that shape as `spent` (it is not a verdict either way), so the
    # reconciler decides in-flight for itself rather than trusting a caller
    # who may be running an hour after the turn began.
    latest_phase: dict[int, str] = {}
    for d in _ledger_events(ledger, "backlog_implement"):
        if is_declined_row(d):
            continue
        latest_phase[int(d["item_id"])] = str(d.get("phase") or "")
    in_flight = {i for i, ph in latest_phase.items() if ph == "started"} | set(open_round_items)
    reverted = _reverted_commits(ledger)
    live_promoted = {str(d.get("round_id") or "") for d in _ledger_events(ledger, "promoted", require_item=False)
                     if str(d.get("commit") or "") not in reverted}
    observing: set[int] = set()
    for d in _ledger_events(ledger, "backlog_implement"):
        if d.get("phase") == "finished" and str(d.get("round_id") or "") in live_promoted:
            observing.add(int(d["item_id"]))
    # #3684: which of those promotions the guardian has ALREADY ruled on, for
    # the WORDING only. `observing` deliberately keeps a settled promotion in
    # it — `in_progress` is still the right destination until the sweep writes
    # `item_landed`, because settling changes nothing about the promotion
    # (`workers/sources/board_steward.py`'s `_unsettled_promotions` says the
    # same, and its `round_state=closing` is the steward-side complement of
    # this state). A round counts as settled only when every commit it promoted
    # and no rollback took off `main` has a `settled` row, so a second
    # promotion still being watched keeps the observation sentence; a promoted
    # row with no commit at all counts as unsettled for the same reason.
    promoted_commits: dict[str, list[str]] = {}
    for d in _ledger_events(ledger, "promoted", require_item=False):
        rid = str(d.get("round_id") or "")
        commit = str(d.get("commit") or "")
        if rid and commit and commit not in reverted:
            promoted_commits.setdefault(rid, []).append(commit)
    settled_commits = {str(d.get("commit") or "")
                       for d in _ledger_events(ledger, "settled", require_item=False)}
    settled_rounds = {rid for rid, cs in promoted_commits.items()
                      if cs and all(c in settled_commits for c in cs)}
    # Per item, not per round: an item with an older promotion that settled and
    # a newer one still being watched is still a promotion under observation.
    ruled_on: set[int] = set()
    still_watched: set[int] = set()
    for d in _ledger_events(ledger, "backlog_implement"):
        if d.get("phase") != "finished":
            continue
        rid = str(d.get("round_id") or "")
        if rid in settled_rounds:
            ruled_on.add(int(d["item_id"]))
        elif rid in live_promoted:
            still_watched.add(int(d["item_id"]))
    settled_landing = ruled_on - still_watched
    # A landing in flight is a round in flight (2026-09-17). `automod_land`
    # returns at once and the turn ends; the detached promoter writes
    # `promoted` minutes later. The reconcile that runs at turn end saw a
    # finished row with no promotion and read it as spent: #1197 twice and
    # #1199 were parked `draft` + needs-human for one poll while their
    # landing was mid-drain, and came back at the next. The landing marker
    # (`land.running`, alive pid) is the record that closes the gap.
    from scripts.automod import state as S
    for d in _ledger_events(ledger, "backlog_implement"):
        if d.get("phase") != "finished":
            continue
        rid = str(d.get("round_id") or "")
        if rid and rid not in live_promoted and S.land_in_progress(rid):
            in_flight.add(int(d["item_id"]))
    # The landing's own outcome, last per item. `in_progress` means a round
    # is running on the item and nothing else (Alan's ruling, 2026-09-13):
    # a landing that settled and left the item open is not running — it is
    # waiting on a person, on other items, or on another attempt — and each
    # of those has a status that says so. Seventeen items sat `in_progress`
    # with nothing running and the dashboard counted them as active work.
    landed_outcome: dict[int, dict] = {}
    for d in _ledger_events(ledger, "item_landed"):
        landed_outcome[int(d["item_id"])] = d
    # Read only when a verdict needs them: they touch the round state on disk.
    # #3683: this lazy set used to answer ONE reader — a `spent` attempt — and now
    # answers two, because a RE-OFFER issued while the round is still live is the same
    # contradiction the spend guard exists to avoid (see `_unfinished_rounds`, and the
    # branch that reads it below). Computed once per pass either way.
    unfinished: dict[bool, set[int]] = {}
    rows_read = False
    retriages: dict[int, int] = {}
    history: dict[int, list[dict]] = {}
    open_ids: set[int] = set()

    def _rows() -> dict[int, list[dict]]:
        """The implement history and its companions, read at most once per pass."""
        nonlocal history, retriages, open_ids, rows_read
        if not rows_read:
            history = implement_history(ledger)
            retriages = retriage_counts(ledger)
            open_ids = {i.id for i in open_items(None)}
            rows_read = True
        return history

    def _landed_acceptance(ev: dict, iid: int) -> str:
        """The landing's acceptance, with a deferral to nothing but the item itself
        read as `not_met` — the close sweep's own reading (`self_only_deferral`).

        The `item_landed` row stores the word, not the targets, so a `deferred` one
        is checked against the round's outcome in the implement history; that read
        happens only for a `deferred` landing, and an outcome the history no longer
        holds keeps the stored word."""
        acc = str(ev.get("acceptance") or "")
        if acc == "deferred" and self_only_deferral(
                _last_finished_outcome(_rows().get(iid) or []), iid):
            return "not_met"
        return acc

    def _unfinished_rounds(*, count_kept_promotions: bool = True) -> set[int]:
        """#3546's predicate, asked once per arm set per pass: which items are
        mid-round whatever their latest `backlog_implement` row says.

        The ONE liveness answer. `items_with_unfinished_rounds` is what reads the
        worktree, the gate and landing markers, `current.json` and the unsettled
        promotion, and the same call is what the reaper guard (`68425af5`, #3600) and
        the re-triage pass consult; restating any of it here would be a second answer
        to `is this round over`, and those two commits both name the drift between two
        such answers as the failure mode. Nothing in this function tests liveness.

        #4629 adds an ARM SET to that one answer, not a second answer beside it: the
        keyword goes straight through to the shared predicate, so the reader that asks
        whether a round is still RUNNING gets the same function with the kept-promotion
        arm off (`items_with_unfinished_rounds`), and this function still holds no
        liveness rule of its own. Each arm set is walked at most once per pass, and the
        rows beneath both are read once.
        """
        if count_kept_promotions not in unfinished:
            _rows()
            unfinished[count_kept_promotions] = items_with_unfinished_rounds(
                ledger, history=history, count_kept_promotions=count_kept_promotions)
        return unfinished[count_kept_promotions]

    def _pool_or_carrier(fm: dict, why: str) -> tuple[str, str]:
        """The implement-pool status, unless dispatch cannot act on this item.

        #3791: `ready_confirmed` refuses the OFFER of a round over an unexecuted
        `hand_run:` receipt (#3289), while every route below proposed
        `IMPLEMENT_POOL_STATUS` for exactly those items — so the reconciler wrote
        `up_next` onto an item nothing can ever pick up. Measured on the live
        board at triage: #3433 #3537 #3656 #3704 each read
        `(up_next, 'triage confirmed it with an acceptance check')` here while
        `owed.hand_run_pending` answered `held=True` with the reading
        `exited 1: ACTIVE_NAME_EMBEDDING=21 PAIRS_LIVE=0/2 …`, and the board
        steward — whose line told it a confirmed item is one the loop MAY
        implement — answered `draft`, the true side, and was scored as
        disagreeing with the machine. Eight of the window's 19 disagreement rows
        were these four items over two scored ticks.

        So the pool status asks the one question the five closers (the fifth is
        `record_verdict`'s retiring branch, #4284), `apply_verdict` and the
        dispatcher already ask (#3461: the enumeration is
        `owed.hand_run_pending`'s own docstring, and "a reader absent from it is
        the bug #3461 is about"). The met-landing branch above has parked a held
        carrier on this predicate since #3461; this is the same park for the
        carriers that never had a round to land.

        It keys on the RECEIPT MEASUREMENT and never on the item's paths: #3027's
        contract that merely NAMES `~/lloyd-data/**` carries no block, is not
        pending, and stays in the pool — and a carrier whose receipt exits 0 has
        had its attended run, so it is offered again.
        """
        from scripts.automod import owed as _O
        held_by, receipt_why = _O.hand_run_pending(fm)
        if not held_by:
            return (IMPLEMENT_POOL_STATUS, why)
        return ("draft",
                f"its hand_run is still unexecuted — receipt {held_by['receipt']!r} "
                f"{receipt_why} — so the implement pool would name an item the "
                f"dispatcher refuses to serve; the attended run is owed")

    out: dict[int, tuple[str, str]] = {}
    for item in open_items(boards):
        iid = item.id
        fm, _ = _split_frontmatter(item.path.read_text(encoding="utf-8"))
        landed = fm.get(LANDED_MARKER) or any(fm.get(m) for m in _LEGACY_LANDED_MARKERS)
        # A landing whose own outcome said a clause was not met is offered
        # again once the sweep has marked it (the marker means settled) — it
        # must not sit in the `landed` park below. Until the sweep runs it is
        # still under observation and stays `in_progress`.
        partial = outcomes.get(iid, ("", ""))[0] == "partial"
        if is_grouped(item):
            # Folded into an umbrella: it closes when that lands `met`, and
            # nothing else may lift it into a pool.
            out[iid] = ("draft", f"folded into umbrella #{item.group}; it closes when that lands")
        elif iid in in_flight:
            out[iid] = ("in_progress", "an automod round is in flight for it")
        elif (claim := steward_claims.get(iid)) and claim[0] >= machine_event.get(iid, 0.0):
            # #3467: the board steward wrote this item's status, so this table
            # abstains. This is not a race the machine wins by frequency — its
            # `autocode` poll and the steward's tick are both on a 900 s clock — it
            # wins because this function re-derives an item's status from ledger rows
            # and the steward's write was not one of them, so the park is reverted on
            # the next poll and the revert carries its own `status_moved` row, reading
            # back as a machine decision.
            # The claim sits BELOW `is_grouped` and `in_flight` on purpose: those two
            # are what `split_writable` already refuses the steward at write time, so
            # an echo could never place a grouped item or park one mid-round; letting
            # it outrank them would give the ledger row a power the writer denied the
            # move that produced it. It expires the moment the machine does something
            # of its own after the row — see `_machine_event_ts`.
            # The note goes in whole, not sliced (#4412). `parse_steward` caps a note
            # at 400 characters and `apply_moves` prefixes `board steward: `, so this
            # is the whole reason the steward gave. The `[:60]` cut it mid-sentence:
            # item 3068's abstention lines read `...; last event ` and stopped, which
            # is how a complete ledger note came to be filed as a claim the steward
            # had left unfinished.
            out[iid] = (claim[1], f"the board steward moved it to {claim[1]} "
                                  f"(`steward_move`: {claim[2]}); the machine abstains "
                                  f"until this item lands, is promoted or is re-triaged")
        elif landed and not partial and _landed_acceptance(landed_outcome.get(iid, {}), iid) == "not_met":
            # Documented rule: "a landed round with a not_met clause is offered
            # once more for exactly those clauses". Fall through to the
            # `outcomes` branch below, which knows whether that attempt is
            # still owed (`up_next`) or spent (`draft`, needs-human). This
            # branch used to park it `in_progress` and contradict the rule.
            verdict, detail = outcomes.get(iid, ("", ""))
            if verdict == "spent" and iid in _unfinished_rounds(count_kept_promotions=False):
                # #4621, narrowed by #4629: not while a round of it is still RUNNING. The
                # park fired on #4616 at 06:21:05Z on 2026-11-27 with that round's worktree
                # and gate process alive — the state the board steward grounded as
                # `round_state=worktree+gate` and answered `in_progress` to 66 seconds
                # later, and the state `_unfinished_round_note` (`workers/sources/
                # autocode.py`) refused to move a minute after that for, naming THIS
                # predicate. Two surfaces, two in-flight measurements, one item: the
                # disagreement was between two of this machine's own rules, not with the
                # steward. The `outcomes` branch below has answered this case
                # `in_progress` since #3546; this branch simply outranked it, so a LANDED
                # item never reached that answer. Same destination and wording, asked of
                # the one shared predicate through the same lazy closure — and asked HERE,
                # where a pass only arrives for an item that reached this park, because
                # the predicate probes a worktree and two markers per item it holds.
                #
                # #4629 takes the kept-promotion arm out of the question THIS park asks,
                # because asking it with that arm on made the hold permanent and reversed
                # the ruling it was written to protect: #4616's landing (`c077eead`, an
                # ancestor of HEAD for the rest of this store's life) kept an OPEN, spent,
                # `not_met` item `in_progress` with no worktree, no `current.json` round,
                # no gate and no land marker — the state the 2026-09-13 ruling at the head
                # of this function forbids, and the answer the board steward called
                # `draft` while the machine said `in_progress`. The arm is ON for every
                # other reader of the same predicate, including the two branches below:
                # the reaper and the re-triage pass ask "is this attempt still open", and
                # a promoted change the sweep has not filed is not over for them.
                out[iid] = ("in_progress", "an automod round is in flight for it")
            elif verdict == "spent" and landed_outcome.get(iid, {}).get("acceptance") == "deferred":
                # The stored word is `deferred` and `_landed_acceptance` read it as
                # `not_met`: every target was the item itself.
                out[iid] = ("draft", "landed with clause(s) deferred only to this item itself, "
                                     "which nothing will ever close; owed-check decides "
                                     "(reopen_item for those clauses, or close it)", True)
            elif verdict == "spent":
                out[iid] = ("draft", "landed with a clause not met and its one unattended attempt "
                                     "is spent; owed-check decides (reopen_item to grant another)", True)
            elif _awaits_triage(iid):
                out[iid] = ("draft", "re-triaged; waiting for its second triage to confirm a contract")
            else:
                out[iid] = _pool_or_carrier(fm, "landed with a clause not met; offered "
                                                "once more for exactly those clauses")
        elif landed and not partial:
            ev = landed_outcome.get(iid, {})
            acc = ev.get("acceptance")
            if acc == "met":
                # #1210: a `met` landing is CLOSED. This branch proposed
                # `draft` + needs-human, and that is the `status_moved` row
                # which wrote #1199 back to `draft` 43 seconds after its own
                # `item_landed`. An item the sweep closed is off the board and
                # never reaches `open_items`, so arriving here means a met
                # landing sits in `draft` — the state the old rule wrote — and
                # the move is to close it, naming the landing commit so a reader
                # can tell that a landing decided this and not a triage.
                # The commit goes LAST, and the sweep reason is budgeted around
                # it: `reconcile_statuses` stores this string through
                # `[:200]`, so a fixed 160-char reason plus a 40-hex sha
                # (275 chars) loses exactly the part that names who decided.
                # #3461: THE THIRD CLOSER, and two holds come first. This branch
                # wrote the `status_moved … done` row that false-closed #3320 at
                # 19:05:30Z on 2026-10-25, three seconds after the landing sweep
                # above had refused the very same landing (`item_landed …
                # "closed": false`, reason opening "its hand_run is still
                # unexecuted") — it quoted the sweep's refusal as its own reason
                # for closing. Closing also took the carrier out of `open_items`,
                # and so out of `owed.hand_runs()`, the one readout the attended
                # session that has to run it reads: the debt survived, its
                # executor did not. So this route reads the same predicate the
                # other closers read, plus the sweep's own answer.
                # Both are evaluated HERE, on the `fm` this loop read at the top
                # of the pass, and never per open item: `owed._receipt_passes`
                # runs the receipt in a subprocess with a ~10 s bound, and
                # `desired_statuses` runs at every turn end.
                from scripts.automod import owed as _O
                _held, _receipt_why = _O.hand_run_pending(fm)
                if _held:
                    out[iid] = ("draft",
                                f"its hand_run is still unexecuted — receipt {_held['receipt']!r} "
                                f"{_receipt_why} — so the met landing leaves it open as the "
                                f"standing carrier, which is what the landing sweep decided")
                elif ev.get("closed") is False:
                    # `closed` on the row IS the sweep's verdict on this landing,
                    # and the reconciler may not overrule it — otherwise the two
                    # closers disagree about one landing three seconds apart.
                    # `is False` and not falsy: rows that predate the field carry
                    # no `closed` at all, and a settled landing still closes
                    # (#1210), which is the whole purpose of this branch.
                    out[iid] = ("draft", "the landing sweep refused to close it — "
                                         + (ev.get("reason") or "its row reads closed: false")[:150]
                                         + " — so the reconciler holds it open too")
                else:
                    head = "landed with every clause met; closed, the rest owed to owed-check: "
                    sha = str(fm.get(LANDED_MARKER) or "")
                    tail = f" (landed as {sha})" if sha else ""
                    room = max(0, 200 - len(head) - len(tail))
                    out[iid] = ("done", head + (ev.get("reason") or "")[:room] + tail, True)
            elif acc == "deferred":
                # The landing's reason already names the ids it waits on.
                out[iid] = ("draft", "landed; not running, waiting on other items — "
                                     + (ev.get("reason") or "deferred")[:160])
            else:
                out[iid] = ("draft", "landed with no structured outcome recorded (predates the "
                                     "finalizer); owed-check decides whether it is done", True)
        elif iid in observing and not (landed and partial):
            # Promoted, not yet settled: the guardian is watching it and the
            # sweep has not run. Neither back in the pool nor done.
            #
            # #3684: once the guardian HAS ruled — a `settled` row for the
            # promoted commit, and still no `item_landed` — the sentence must
            # not claim it hasn't. That window is every landing, not a corner:
            # joining each `settled` commit to the later `item_landed` naming the
            # same commit over the live ledger on 2026-11-01 gave 362 joins over
            # 375 settled rows at median gap 744 s, max 1707 s, and zero rows at
            # a 0 s gap (the counts grow with the ledger; the non-zero gap is the
            # finding). `promotion_ruling` hands this string to a writer that
            # tries to move the item, `owed.py` reads it for owed-check, and
            # `reconcile_statuses` writes it into the item's activity log and its
            # `status_moved` row, so for ~12 minutes each landing was reported as
            # a promotion nobody had judged.
            # "Under observation" stays for the case the steward prompt
            # (`workers/sources/board_steward.py`) reserves it for: promoted,
            # no `settled` row and no rollback yet. The destination is
            # `in_progress` either way — `closing`, not this sentence, is where
            # a settled-but-unswept landing is decided.
            out[iid] = ("in_progress",
                        "landed; the promotion is under observation"
                        if iid not in settled_landing else
                        "landed; the promotion settled, the item_landed row is not written yet")
        elif iid in outcomes:
            verdict, detail = outcomes[iid]
            if verdict == "spent":
                # Not `up_next`: that pool means "implement will take this", and
                # it will not — the one unattended attempt is used, and a second
                # is a human's call (`reopen_item`). `draft` is where a human
                # looks for things that need a judgment.
                #
                # Unless the budget that ran out was the INFRA one. Then the
                # item spent nothing, and the sentence written here is the only
                # account of why it is parked — it is the line a person reads
                # first, and it is the one that was false for #1220 and #654 on
                # 2026-09-23, whose every implement turn failed on the stack
                # being down. Same destination, different reason, and the
                # reason is what they would act on.
                #
                # Two guards come first, both the definitions the second-life
                # passes already use (2026-09-24). Of 103 needs-human hand-offs
                # in the week before, 95 were undone, median 13 minutes later,
                # and a read-only replay of this rule over the ledger withholds
                # 72 of them (37 under a live round, 35 ahead of an owed second
                # life) and none of the 8 that stuck. The reconciler parked
                # items whose round was still alive —
                # gate running, landing waiting, worktree open (#1143 at
                # 02:46Z on 09-18, eight minutes before its tests rung) — and
                # the reaper then moved them back without a ledger row; and
                # the turn-end reconcile, which runs without the re-triage
                # pass beside it, parked items that housekeeping re-triaged
                # minutes later (#1240, 38 s). `spent` is not over, and a
                # person told "needs you" ahead of the loop's own second life
                # learns to ignore the tag.
                #
                # A deferral to an item still open is NOT owed now: re-triage
                # waits for it (`_open_deferral_targets`), and what it waits on
                # is often a person's — a `human_paths` blocker, or a cycle
                # (#1342 and #731 deferred to each other on 09-21, and both
                # hand-offs were closed by Alan's review). Those keep the tag.
                if iid in _unfinished_rounds():
                    out[iid] = ("in_progress", "its round is not over (a gate, landing, worktree "
                                               "or observation is still live), whatever spent reads")
                elif second_life_owed(item, ledger, retriage_enabled=retriage_enabled,
                                      counts=retriages) and (
                        is_umbrella(item)
                        or not _open_deferral_targets(history.get(iid) or [], iid, open_ids)):
                    # The infra park keeps its own account (see below); only the
                    # verdict on who acts next changes.
                    head = detail[:200] if infra_parked(detail) else \
                        "its one unattended attempt is spent"
                    out[iid] = ("draft", head + "; the loop's own second life (re-triage, or "
                                                "the umbrella's unfold) is owed before a person is")
                elif infra_parked(detail):
                    out[iid] = ("draft", detail[:300], True)
                else:
                    out[iid] = ("draft", "its unattended attempts are spent; owed-check decides "
                                         "whether to grant another (reopen) or close it as tried",
                                True)
            elif _awaits_triage(iid):
                out[iid] = ("draft", "re-triaged; waiting for its second triage to confirm a contract")
            elif not landed and iid in _unfinished_rounds():
                # #3683: a re-offer is not a clean start either, and the spend guard
                # beside it was the only reader of the one liveness answer. Measured on
                # 2026-11-01, three items whose implement turn died at
                # `stop_reason=turn_timeout` with the round's worktree still standing
                # were handed back to the pool 2-3 s later — #3418 at 02:12:43Z, #3456 at
                # 14:26:16Z, #3508 at 19:23:38Z — and in every case that same round then
                # LANDED the work minutes later (#3418 `item_landed` 02:32:10Z), the
                # reconciler having already walked its own move back at 02:16:13Z once the
                # detached landing's marker appeared. So the machine moved an item to a
                # status that contradicted the `round_state=worktree+gate` field it had
                # written itself, and the board steward — whose rule is unconditional
                # while any of those states holds (`workers/sources/board_steward.py`) —
                # recorded the conflict. Those 4 are every disagreement instance after
                # `36bb4aac`; clearing all 4 of the window's 121 judged leaves 99/121 =
                # 0.8182, still under the 0.90 floor, so this branch is a partial move and
                # is not sold as crossing it. It costs no dispatch decision: `ready_confirmed`
                # was already refusing the item while a gate or landing marker was live
                # (`items_being_gated_or_landed`), and the hold releases as soon as
                # `_unfinished_rounds` stops counting the round, which is the reaper's
                # `round.abort` = `W.remove(rid, keep_branch=True)` — so a stale worktree
                # cannot pin an item for good.
                #
                # `not landed` is the one condition that is not the shared predicate's, and
                # it is not a liveness test either: it is the item's own landed marker, read
                # ten lines above. It has to be here because the predicate also counts a
                # promotion that has not been swept yet as mid-round — failing closed is
                # right for the umbrella and re-triage guards that were its only readers —
                # while an item whose landing left it open must NOT sit `in_progress`:
                # Alan's ruling of 2026-09-13 removed seventeen of those from the board
                # ("in_progress means a round is running and nothing else"), and
                # `test_in_progress_means_a_round_is_running_and_nothing_else` pins it. So a
                # `not_met` or `deferred` landing keeps its re-offer; only a round that has
                # not landed at all can hold.
                out[iid] = ("in_progress", "its round is not over (a gate, landing, worktree "
                                           "or observation is still live), whatever the "
                                           "re-offer reads")
            else:
                out[iid] = _pool_or_carrier(fm, f"offered again — {verdict}: {detail[:120]}")
        elif iid in confirmed and not is_human_only(confirmed[iid].get("acceptance")):
            if not has_contract(confirmed[iid], fm):
                # The dispatcher's own predicate (`ready_confirmed`). A `confirmed`
                # that recorded no acceptance and no clause is not a contract, and
                # `up_next` named 23 such items on 2026-12-23 while autocode logged
                # "nothing ready" — triage counted them read, the dispatcher never
                # offered them. `retriage_contractless_confirmations` voids the
                # verdict so triage reads the item again; until it has, `draft`.
                out[iid] = ("draft", "triage confirmed it with no contract (no acceptance, no "
                                     "clause); sent back through triage for one")
            elif iid in held:
                out[iid] = ("draft", "triage confirmed it; held until the implement pool has room")
            else:
                # #3791: not a bare `up_next`. A confirmed item whose `hand_run:`
                # receipt does not pass is a carrier, and `ready_confirmed`
                # refuses to OFFER a round for it (#3289), so proposing the pool
                # status here named an item nothing can ever pick up — the
                # disagreement #3791 was filed over. `_pool_or_carrier` asks the
                # dispatcher's own predicate.
                out[iid] = _pool_or_carrier(fm, "triage confirmed it with an acceptance check")
        elif iid in verdicts:
            # unverifiable / not_code / incomplete / human-only: triaged, not for
            # the loop. Stays where triage found it.
            out[iid] = ("draft", f"triaged {verdicts[iid]}; not for the unattended loop")
        elif item.status == IMPLEMENT_POOL_STATUS:
            # Untriaged but sitting in the implement pool: nothing can pull it
            # from there. Back to where triage looks.
            out[iid] = ("draft", "never triaged; autotriage reads draft")
    return out


def rescue_off_vocabulary(ledger: Path,
                          boards: tuple[str, ...] | None = DEFAULT_BOARDS) -> list[dict]:
    """Bring items whose status is outside `PIPELINE_STATUSES` back onto the
    board, mapping each onto the word it meant.

    This cannot be part of `reconcile_statuses`' own pass, because that pass
    reads `open_items` and `open_items` filters *on status* — so the one
    defect it can never see is a status that is wrong in this particular way.
    Such an item is stranded in the gap between the two halves of the system:
    `dashboard._BACKLOG_CLOSED` counts `review` as open work, while
    `OPEN_STATUSES` cannot see it at all, so it is shown to a human forever
    and is invisible to every machine that would move it. #287 (`review`) and
    #304 (`closed`) sat there from April 2026 until 2026-09-09.

    Runs before the reconcile rather than after it, so the rescued item is in
    `open_items` by the time the ledger's opinions are applied and gets a
    real verdict in the same pass instead of waiting for the next one.

    Board-filtered like everything else here: the backlog is shared, and an
    Alfie or Architecture item with an unusual status is not this loop's to
    rewrite.
    """
    from scripts.automod import state as S
    moved: list[dict] = []
    for item in all_items(boards):
        if not is_off_vocabulary(item.status):
            continue
        target = canonical_status(item.status)
        why = (f"{item.status!r} is not one of {', '.join(PIPELINE_STATUSES)} — "
               f"the board counted it "
               f"{'closed' if item.status.strip().lower() in CLOSED_ALIASES else 'open'} "
               f"and the loop could not see it at all")
        if _apply_status(item.path, target, why):
            S.append_event({"event": "status_moved", "item_id": item.id,
                            "from": item.status, "to": target,
                            "reason": why[:200], "off_vocabulary": True}, path=ledger)
            moved.append({"item_id": item.id, "from": item.status, "to": target})
    return moved


def reconcile_statuses(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS, *,
                       open_round_items: set[int] = frozenset(), enabled: bool = True,
                       retriage_enabled: bool = True) -> list[dict]:
    """Write the desired statuses that differ. Idempotent; returns what moved.
    `retriage_enabled` is `desired_statuses`' — pass the `retriage_spent`
    switch, or a spend waits for a re-triage that is never coming.

    Abstains WHOLE, before its pre-pass writers, on `status_pass_store_mismatch`: the
    #4471 shape moves items through `rescue_off_vocabulary` and `clear_expired_on_reopen`
    as well as through the table, and every one of those writes a backlog file whose
    `status_moved` row lands in a store nothing else reads."""
    if not enabled or status_pass_store_mismatch(ledger):
        return []          # switched off, or the store is not the board's own (#4471)
    from scripts.automod import state as S
    # First, anything the pass below is structurally unable to see. `current`
    # is read after it so the rescued items are judged in this same pass.
    moved: list[dict] = rescue_off_vocabulary(ledger, boards)
    # A hand reopen of an expired item is a status move the loop did not
    # make; the tag comes off here the way `needs-human` rides its move.
    for iid in clear_expired_on_reopen(ledger, boards):
        moved.append({"item_id": iid, "from": "done", "to": TRIAGE_POOL_STATUS})
    # Likewise a held confirmation a human moved into the pool by hand: that
    # is the release, and the pass below must not move it back.
    release_held_confirmations(ledger, boards, hand_moves_only=True)
    current = {i.id: i.status for i in open_items(boards)}
    for iid, want in desired_statuses(ledger, boards, open_round_items=open_round_items,
                                      retriage_enabled=retriage_enabled).items():
        status, why = want[0], want[1]
        # The third element was "tag it needs-human" until 2026-09-27. It now
        # means a decision is owed to Lloyd: the move carries no tag, and the
        # decision goes on the item's `owed` list for the owed-check job.
        owed_decision = bool(want[2]) if len(want) > 2 else False
        if current.get(iid) == status:
            continue
        if set_status(iid, status, why, remove_tags=(NEEDS_HUMAN_TAG,)):
            if owed_decision:
                from scripts.automod import owed as O
                path = next((i.path for i in open_items(None) if i.id == iid), None)
                if path is None:
                    path = next(iter(sorted(BACKLOG_DIR.glob(f"{iid}-*.md"))), None)
                if path is not None:
                    O.add_owed(path, [why], kind="decide")
            # `needs_human` stays on the row, always False now, so
            # `board_decisions` reads zero hand-offs to a person; `owed` says
            # a decision went to the owed-check job instead.
            S.append_event({"event": "status_moved", "item_id": iid, "from": current.get(iid),
                            "to": status, "reason": why[:200], "needs_human": False,
                            "owed": owed_decision}, path=ledger)
            moved.append({"item_id": iid, "from": current.get(iid), "to": status})
    return moved


REVERTED_MARKER = "automod_reverted"


def _on_live_main(commit: str) -> bool:
    """True when `commit` is an ancestor of the live tree's HEAD. False when it
    is not, or when git cannot say (an unknown object cannot be on `main`)."""
    import subprocess
    from app.paths import LLOYD_HOME
    try:
        r = subprocess.run(["git", "-C", str(LLOYD_HOME), "merge-base", "--is-ancestor",
                            commit, "HEAD"], capture_output=True, timeout=10)
    except Exception:  # noqa: BLE001 — no git, no claim
        return False
    return r.returncode == 0


def reopen_reverted_landings(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS
                             ) -> list[dict]:
    """Reopen an item this loop closed on a landing the guardian then reverted.

    `close_settled_items` closes an item when its promotion settles, and the
    detached regression check reads the promotion minutes later. When that check
    asks for a rollback, the item is already `done`, and `done` is terminal for
    the loop's status writer, so nothing ever looked at it again. On 2026-09-21
    #763 and #939 were both closed as landed with their commits reverted off
    `main` (#939 six minutes before its rollback, #763 a minute after, because
    the reverted-commit join missed a reset that named only the commit above).

    Narrow on purpose: the item must be `done`, its landed marker must name a
    commit `state.reverted_commits` says is gone, and the ledger's newest
    `item_landed` row for it must be this loop's own close of that commit. An
    item a human closed carries no such row and stays closed. It goes back to
    `up_next` when `implement_outcomes` re-offers it (the `rolled_back` verdict,
    whose detail names the reverted commit and its kept history), else to
    `draft` for triage.

    Skipped outright when nothing it reads has changed since a pass that left
    nothing pending (`_reopen_watermark`): what can make an item eligible is a
    new `rollback_succeeded` (a commit joins the reverted set) or a new
    `item_landed` (an item is closed on a commit), both ledger rows. A pass
    that refused a write (an unparsed file, a status move that did not take)
    does not advance the mark, so that item is retried every pass as before.
    """
    from scripts.automod import state as S
    rows = _ledger_rows(ledger)
    mark = (str(ledger), tuple(boards) if boards else None,
            hash(tuple((e.get("event"), str(e.get("commit") or ""), str(e.get("item_id") or ""),
                        e.get("ts")) for e in rows
                       if e.get("event") in _REOPEN_INPUT_EVENTS)))
    if _reopen_watermark.get(mark[:2]) == mark[2]:
        return []
    reverted = _reverted_commits(ledger)
    if not reverted:
        _reopen_watermark[mark[:2]] = mark[2]
        return []
    last_landed: dict[int, dict] = {}
    for d in _ledger_events(ledger, "item_landed"):
        last_landed[int(d["item_id"])] = d
    outcomes: dict[int, tuple[str, str]] | None = None
    out: list[dict] = []
    pending = False
    for item in all_items(boards):
        if item.status != "done":
            continue
        row = last_landed.get(item.id)
        if not row or not row.get("closed"):
            continue
        text = item.path.read_text(encoding="utf-8")
        fm, body = _split_frontmatter(text)
        if _unparsed_guard(item.path, text, fm, "reopen_reverted_landings"):
            pending = True
            continue
        marked = str(fm.get(LANDED_MARKER) or "")
        commit = str(row.get("commit") or "")
        if not marked or not _same_commit(marked, commit):
            continue
        if not any(_same_commit(commit, r) for r in reverted):
            continue
        # The ledger says it was reverted; git says whether it is gone. A
        # commit a person put back on `main` by hand has landed after all.
        if _on_live_main(commit):
            continue
        if outcomes is None:
            outcomes = implement_outcomes(ledger)
        verdict, detail = outcomes.get(item.id, ("", ""))
        to = "up_next" if verdict and verdict != "spent" else "draft"
        why = (f"its landing `{commit[:8]}` was reverted by the guardian after the item was "
               f"closed; " + (detail or "offered back to triage"))
        if not record_status_move(fm, to, why):
            pending = True
            continue
        fm.pop(LANDED_MARKER, None)
        fm[REVERTED_MARKER] = commit
        with commit_lock(item.path) as lock:
            BW.write_item(item.path, fm, body, lock=lock)
        S.append_event({"event": "item_reopened", "item_id": item.id, "by": "rollback",
                        "commit": commit, "to": to, "verdict": verdict}, path=ledger)
        out.append({"item_id": item.id, "commit": commit, "to": to, "verdict": verdict})
    if not pending:
        _reopen_watermark[mark[:2]] = mark[2]
    return out


# The ledger rows `reopen_reverted_landings` reads; `item_reopened`, which it
# writes, is not one of them.
_REOPEN_INPUT_EVENTS = ("rollback_succeeded", "rollback_requested", "item_landed", "promoted")
# (ledger, boards) -> a digest of those rows as of the last pass that left
# nothing pending.
_reopen_watermark: dict[tuple, int] = {}


def reopen_item(item_id: int, reason: str, *, ledger: Path | None = None) -> dict:
    """Grant an item another unattended implement attempt. Records why, in the
    ledger and on the item, so the second attempt is auditable as a decision
    rather than a retry loop."""
    reason = " ".join(str(reason or "").split()).strip()
    if not reason:
        raise ValueError("a reason is required — a reopen is a decision, and decisions are recorded")
    ledger = ledger or LEDGER_DEFAULT()
    # `merged=True`: `implement_outcomes` reads the rotations, so an item it reads
    # as `spent` from an archived row must be reopenable (#4808 raised here).
    if int(item_id) not in {int(d["item_id"]) for d in _ledger_events(ledger, "backlog_implement",
                                                                      merged=True)}:
        raise ValueError(f"#{item_id} has no implement attempt on record; nothing to reopen")
    from scripts.automod import state as S
    S.append_event({"event": "backlog_implement", "item_id": int(item_id), "phase": "reopened",
                    "reason": reason}, path=ledger)
    note_item(item_id, f"reopened for a second automod attempt: {reason}")
    return {"item_id": int(item_id), "reopened": True, "reason": reason}


def note_item(item_id: int, text: str) -> bool:
    """Append one activity-log line to an open item. False if not found.

    Also False, with the reason logged, when the item's front matter starts with
    a fence and parses to no keys: `fm` is then the empty dict, and the write
    would replace the file's whole front matter with the two keys this function
    sets (`activity_log`, `updated`) — the same destruction `update_frontmatter`
    has always refused, reached here through `open_items`, which admits an
    unparseable file with defaulted fields (#1020).

    The board walk that finds the item stays outside the lock; the read that
    supplies the journal being appended to, the guard and the replace are all
    inside `commit_lock(item.path)`, so a note cannot be written from a parse
    taken before another lane's move and erase that move's own log row (#3036).
    """
    for item in open_items(None):
        if item.id == int(item_id):
            with commit_lock(item.path) as lock:
                raw = item.path.read_text(encoding="utf-8")
                fm, body = _split_frontmatter(raw)
                if _unparsed_guard(item.path, raw, fm, "note_item"):
                    return False
                stamp = now_stamp()
                log = list(fm.get("activity_log") or [])
                log.append(f"**{stamp}** — {text}")
                fm["activity_log"] = log
                fm["updated"] = stamp
                return BW.write_item(item.path, fm, body, lock=lock)
    return False


def LEDGER_DEFAULT() -> Path:
    from scripts.automod import state as S
    return S.LEDGER_PATH


def is_umbrella(item: Item) -> bool:
    return "umbrella" in item.tags or bool(item.members)


def is_grouped(item: Item) -> bool:
    return item.group is not None


# When `form_umbrellas` was switched off for the backlog sweep (config commit
# 52958ff). A group triage run with umbrellas off records every would-be fold
# as `keep`, and a `keep` is what `clusterable_items` reads as "the sameness
# question was answered" — so the sweep's runs silently removed their items
# from clustering for good. Rows carry `form_umbrellas` since 2026-09-16; a
# row from before that carries nothing, and this stamp says which of those
# ran with folding off.
UMBRELLAS_OFF_SINCE = "2026-09-15T21:39:07"


def group_triaged_ids(ledger: Path, *, binding_only: bool = False) -> set[int]:
    """Every id a group triage judged, whatever the verdict.

    `binding_only` drops the runs that could not have folded anything —
    recorded with `form_umbrellas: false`, or undated-by-flag and after
    `UMBRELLAS_OFF_SINCE` — so the clusterer may offer those items again once
    umbrellas are back on. Every other reader wants the full set.
    """
    out: set[int] = set()
    for d in _ledger_events(ledger, "backlog_group_triage", require_item=False):
        if binding_only:
            flag = d.get("form_umbrellas")
            stamp = str(d.get("created_at") or d.get("ts") or "")
            if flag is False or (flag is None and stamp[:19] >= UMBRELLAS_OFF_SINCE):
                continue
        judged = d.get("judged") or {}
        if isinstance(judged, dict):
            for k in judged:
                try:
                    out.add(int(k))
                except (TypeError, ValueError):
                    continue
    return out


def is_self_spawned(item: Item) -> bool:
    """Did the triage/implement loop — or the eval digest — write this item?
    The quarantine test.

    Deliberately narrower than `is_loop_spawned`: see `LOOP_SPAWN_TAGS`.
    """
    tags = quarantine_tags()
    return any(t in tags for t in item.tags)


def is_loop_spawned(item: Item) -> bool:
    """Did any unattended pass write this item — triage, implement, review or
    the eval digest?

    The bound-the-board test. Everything under it is subject to expiry and
    shows on the scorecard's open self-spawned gauge, whether or not it is
    held out of the triage pool.

    Delegates to `loop_spawn_tag`, which recognises the `spawned-by-` prefix the
    mint really uses and not only the enumerated names; see the asymmetry note
    on `LOOP_SPAWN_TAGS`.
    """
    return bool(loop_spawn_tag(item.tags))


# A self-filed item that nothing picked up. Closed, not deleted: the file
# stays on disk with the tag, and a human setting its status back to `draft`
# reopens it (the reconciler strips the tag and releases it into the pool).
EXPIRED_TAG = "expired"
# A closed proposal the loop tried and found wanting (`rejected` outcome).
# On the item so a later triage of the same idea can see it was measured.
REJECTED_TAG = "rejected"
# Never expired: a member's fate is its umbrella's, an umbrella is confirmed
# work, a `needs-human` item is waiting on a decision, and an expired item
# has already been judged once. A swept or parked item has been read and
# ranked by the sweep, which is the exit expiry used to be.
EXPIRY_EXEMPT_TAGS = frozenset({"grouped", "umbrella", NEEDS_HUMAN_TAG, EXPIRED_TAG, HELD_TAG,
                                SWEPT_TAG, PARKED_TAG})


def expired_ids(ledger: Path, *, merged: bool = False) -> set[int]:
    return {int(d["item_id"]) for d in
            _ledger_events(ledger, "backlog_expired", merged=merged)}


def group_kept_ids(ledger: Path, *, merged: bool = False) -> set[int]:
    """Items a group triage judged `keep` — distinct work, back in the single
    pool. Written by the cluster half of the loop; read here so a kept item
    is released from quarantine the moment it is judged."""
    out: set[int] = set()
    for d in _ledger_events(ledger, "backlog_group_triage", require_item=False,
                            merged=merged):
        judged = d.get("judged") or {}
        if isinstance(judged, dict):
            for k, v in judged.items():
                if str(v) == "keep":
                    try:
                        out.add(int(k))
                    except (TypeError, ValueError):
                        continue
    return out


def group_keep_note(ledger: Path, item_id: int, *, merged: bool = False) -> dict | None:
    """The latest group triage that judged this item `keep`: `{cluster_id, ts}`.
    `group_kept_ids` answers whether; this keeps the when, which the single
    triage of a kept item is shown."""
    found: dict | None = None
    for d in _ledger_events(ledger, "backlog_group_triage", require_item=False,
                            merged=merged):
        judged = d.get("judged") or {}
        if isinstance(judged, dict) and str(judged.get(str(int(item_id)))) == "keep":
            found = {"cluster_id": str(d.get("cluster_id") or ""), "ts": d.get("ts")}
    return found


def swept_ids(ledger: Path, *, merged: bool = False) -> set[int]:
    """Every id a sweep judged, whatever the verdict (`backlog_sweep` rows)."""
    out: set[int] = set()
    for d in _ledger_events(ledger, "backlog_sweep", require_item=False,
                            merged=merged):
        judged = d.get("judged") or {}
        if isinstance(judged, dict):
            for k in judged:
                try:
                    out.add(int(k))
                except (TypeError, ValueError):
                    continue
    return out


def released_ids(ledger: Path, *, with_archives: bool = True) -> set[int]:
    """Self-filed items the pass may triage after all: expired and reopened,
    judged `keep` by a group triage, ranked by a sweep, or re-triaged after a
    spent attempt.

    `with_archives` (default True, #3612) puts all five of those questions to the
    live ledger PLUS the `promotions-archive-*.jsonl.gz` rotations beside it. A
    release is not an event with a shelf life: an item a group triage judged
    `keep` 22 days ago is still distinct work, and `board_health`'s `.released`
    and `.quarantined` have to answer the same on both sides of a retention fold.
    The fold that refused itself from 2026-10-30 onward is the same event that
    would otherwise move those two figures silently — `.quarantined` is
    self-filed items MINUS this set, so losing a release adds a quarantine."""
    return (expired_ids(ledger, merged=with_archives)
            | group_kept_ids(ledger, merged=with_archives)
            | swept_ids(ledger, merged=with_archives)
            | set(retriage_marks(ledger, with_archives=with_archives))
            | triage_requested_ids(ledger, merged=with_archives))


# ── A promotion is a request, not a status ──────────────────────────────────
#
# `up_next` means "a round will take this", and only the ledger can make that
# true: `desired_statuses` moves an item with no loopable contract back to
# `draft` at the next reconcile. So a hand or a nightly pass writing
# `status: up_next` on such an item changed nothing, and the reconciler's own
# line ("never triaged; autotriage reads draft") read to the next night's pass
# as a reason to promote again. Measured over the 7 days to 2026-10-04: 77 of
# 168 `status_moved` rows were the reconciler undoing a promotion (53 never
# triaged, 24 triaged-not-for-the-loop), and #2030 went round four nights
# running while held in quarantine with no reader at all.
#
# The write is now answered from the same table the reconciler reads. Where
# the ledger would keep the item in `up_next`, the status moves. Where it
# would not, the status stays and the promotion becomes the thing that can
# actually advance the item: a quarantined, never-triaged one is released to
# single triage (`backlog_triage_requested`, read by `released_ids`); one that
# was triaged out of the loop and has nothing owed gets a `decide` entry, so
# owed-check owns it again.
#
# The release is the one new way out of quarantine, so an unattended caller is
# capped (`TRIAGE_REQUEST_CAP` per 24 h across every non-chat session): the
# edge `is_quarantined` cuts is triage feeding itself, and a worker that could
# promote its own spawn without bound would restore it.
TRIAGE_REQUEST_EVENT = "backlog_triage_requested"
TRIAGE_REQUEST_CAP = 5
TRIAGE_REQUEST_WINDOW_S = 86_400.0


def triage_requested_ids(ledger: Path, *, merged: bool = False) -> set[int]:
    """Self-filed items a promotion released to single triage."""
    return {int(d["item_id"]) for d in
            _ledger_events(ledger, TRIAGE_REQUEST_EVENT, merged=merged)}


def promotion_ruling(item_id: int, *, ledger: Path | None = None, session_class: str = "chat",
                     now: float | None = None) -> dict:
    """What a write of `status: up_next` on this item should do. Pure: it reads
    the ledger and the board and writes neither (`apply_promotion_ruling` does).

    `{"move": bool, "outcome": ..., "message": ...}`. `move` is True when the
    reconciler would leave the item in `up_next`, and for anything this loop
    holds no opinion about (an item on a board it does not read, an id that is
    not open). Outcomes of a refusal: `ledger` (the ledger puts it elsewhere and
    someone already owns the next step), `owe` (triaged out of the loop with
    nothing owed), `pooled` (already a triage candidate), `request` (held in
    quarantine: release it), `capped`, `grouped`.
    """
    ledger = ledger or LEDGER_DEFAULT()
    iid = int(item_id)
    item = next((i for i in open_items(None) if i.id == iid), None)
    if item is None or (DEFAULT_BOARDS is not None and item.board not in DEFAULT_BOARDS):
        return {"move": True, "outcome": "unmanaged", "message": ""}
    want = desired_statuses(ledger).get(iid)
    if want is not None:
        if want[0] == IMPLEMENT_POOL_STATUS:
            return {"move": True, "outcome": "allowed", "message": want[1]}
        from scripts.automod import owed as O
        fm, _ = _split_frontmatter(item.path.read_text(encoding="utf-8"))
        owned = bool(fm.get(O.OWED_KEY) or fm.get(O.OUTSIDE_KEY))
        orphan = iid in triaged_ids(ledger) and want[0] == TRIAGE_POOL_STATUS and not owned
        return {"move": False, "outcome": "owe" if orphan else "ledger",
                "message": f"#{iid} stays {want[0]}: {want[1]}"
                           + ("; nothing was owed on it, so the decision is now owed to owed-check"
                              if orphan else "")}
    if is_grouped(item):
        return {"move": False, "outcome": "grouped",
                "message": f"#{iid} is folded under umbrella #{item.group}; its fate is the umbrella's"}
    live = live_blockers(ledger, items=[item])
    if not is_quarantined(item, released=released_ids(ledger), live=live):
        return {"move": False, "outcome": "pooled",
                "message": f"#{iid} stays draft: it has no triage verdict yet and is already "
                           "a triage candidate; triage reads draft"}
    if session_class != "chat":
        now = time.time() if now is None else now
        recent = sum(1 for d in _ledger_events(ledger, TRIAGE_REQUEST_EVENT)
                     if str(d.get("by") or "") != "chat"
                     and now - float(d.get("ts") or 0) < TRIAGE_REQUEST_WINDOW_S)
        if recent >= TRIAGE_REQUEST_CAP:
            return {"move": False, "outcome": "capped",
                    "message": f"#{iid} stays draft: {recent} self-filed item(s) were already "
                               f"released to triage in 24 h (cap {TRIAGE_REQUEST_CAP}); "
                               "it clusters or expires as before"}
    return {"move": False, "outcome": "request",
            "message": f"#{iid} stays draft: it had no triage verdict and was held as "
                       "self-filed; released to single triage, which gives it a contract or retires it"}


def apply_promotion_ruling(item_id: int, ruling: dict, why: str, *, ledger: Path | None = None,
                           session_class: str = "chat", session_id: str = "") -> None:
    """The writes a refused promotion owes: the release row, or the owed entry.
    Called after the caller's own write to the item file, never before — the
    owed entry is a front-matter write a later whole-file save would lose."""
    why = " ".join(str(why or "").split())[:300]
    if ruling.get("outcome") == "request":
        from scripts.automod import state as S
        S.append_event({"event": TRIAGE_REQUEST_EVENT, "item_id": int(item_id),
                        "by": session_class, "session_id": session_id, "reason": why},
                       path=ledger or LEDGER_DEFAULT())
    elif ruling.get("outcome") == "owe":
        from scripts.automod import owed as O
        item = next((i for i in open_items(None) if i.id == int(item_id)), None)
        if item is not None:
            O.add_owed(item.path, [("a promotion was asked for and the ledger holds it out of the "
                                    f"loop: {why or 'no reason given'}")[:500]
                                   + " — decide: close it, do it, or file the work"],
                       kind="decide")


# ── Blockers ────────────────────────────────────────────────────────────────
#
# The one item an implement round may still file: a finding that stops one of
# its clauses from becoming true, tagged `spawned-by-autocode` + `blocker`,
# first line "Blocks #N", written as a handoff a fresh session can execute
# alone. The round defers the clause to it. Until 2026-09-14 the only reader
# of the tag was write-time dedupe, so a blocker was an ordinary self-spawn:
# quarantined, so no triage ever gave it a contract, so it never reached
# `up_next` — and then expired at seven days, orphaning the clause that waited
# on it. On that day 13 of the 101 quarantined drafts were blockers, four of
# them in front of items already in the implement pool.
#
# A blocker is *live* while the item it blocks is open. A live blocker is
# triaged (first), never held behind the depth gate, taken early by autocode
# and never expired. Once the blocked item closes it is an ordinary self-spawn
# again — quarantined and bound by expiry — rather than closed: the finding
# may be real without the item that surfaced it (#987, a bench that gave a
# destructive prompt live Bash, was filed as a blocker of a retrieval item).
#
# The tag itself is `app.backlog_tags.BLOCKER_TAG`, imported above on ONE line:
# the MCP writer needs the same string to decide whether a create's quoted
# evidence reproduces, and #1160 is the record of what two spellings did. The
# import must not be wrapped: a line added above here moves `WITNESS_MAX_BYTES`
# off the line number `tests/test_skill_stranded_ruled_sets.py` makes a skill
# section cite, and the gate reads that as a new failure (#3721).
_BLOCKS_RE = re.compile(r"^\W*blocks\s+#(\d+)", re.IGNORECASE)


def blocker_targets(ledger: Path | None = None, *, events: list[dict] | None = None) -> dict[int, int]:
    """`{blocker_id: blocked_item_id}` off implement rows' `spawned` — the ids
    an implement round filed, which by its prompt are blockers only. Latest
    row wins. `events` is a caller's own read of the ledger (the scorecard)."""
    rows = ([e for e in events if e.get("event") == "backlog_implement" and e.get("item_id") is not None]
            if events is not None else _ledger_events(ledger, "backlog_implement"))
    out: dict[int, int] = {}
    for d in rows:
        for s in d.get("spawned") or []:
            try:
                out[int(s)] = int(d["item_id"])
            except (TypeError, ValueError):
                continue
    return out


def blocked_item_of(item: Item, targets: dict[int, int] | None = None) -> int | None:
    """The id a blocker blocks: its own "Blocks #N" (title, then first body
    line — what the prompt asks for), else the round that filed it. None when
    neither says."""
    first = next((l for l in item.body.splitlines()
                  if l.strip() and not l.startswith("# ")), "")
    for text in (item.name, first):
        m = _BLOCKS_RE.match(text or "")
        if m:
            return int(m.group(1))
    return (targets or {}).get(item.id)


def live_blockers(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS, *,
                  items: list[Item] | None = None,
                  backlog_dir: Path | None = None) -> dict[int, int | None]:
    """`{blocker_id: blocked_id}` for open `blocker` items whose blocked item is
    still open. A blocker whose target cannot be named, or names no item on
    disk, counts as live: triage is the pass that should find that out, and
    a blocker judged once is out of expiry's reach anyway.

    Targets are looked up by id on every board — a blocker's target need not
    share its board, and a board-filtered read would call a closed target
    missing, and so live. `backlog_dir` is for a caller that resolves the
    vault at call time (the dashboard).
    """
    root = backlog_dir or BACKLOG_DIR

    def status_of(iid: int) -> str | None:
        for path in sorted(root.glob(f"{int(iid)}-*.md")):
            target = load_item(path)
            if target is not None:
                return target.status
        return None

    candidates = [i for i in (items if items is not None else open_items(boards, backlog_dir=backlog_dir))
                  if BLOCKER_TAG in i.tags and i.status in OPEN_STATUSES and not is_grouped(i)]
    if not candidates:
        return {}
    targets = blocker_targets(ledger)
    out: dict[int, int | None] = {}
    for item in candidates:
        live, blocked = blocker_liveness(item, targets, status_of)
        if live:
            out[item.id] = blocked
    return out


def blocker_liveness(item: Item, targets: dict[int, int], status_of) -> tuple[bool, int | None]:
    """`(live, blocked_id)` for one item — the single rule `live_blockers` and
    the scorecard's over-bound gauge both apply. `status_of(id)` returns the
    blocked item's status, or None when there is no such item.

    A member folded under an umbrella is not live: its fate is the umbrella's,
    single triage never reaches it, and counting it would keep
    `board_health`'s untriaged blockers from ever draining."""
    if BLOCKER_TAG not in item.tags or item.status not in OPEN_STATUSES or is_grouped(item):
        return False, None
    blocked = blocked_item_of(item, targets)
    if blocked is None:
        return True, None
    status = status_of(blocked)
    return (status is None or status in OPEN_STATUSES), blocked


def is_quarantined(item: Item, *, released: frozenset[int] | set[int] = frozenset(),
                   live: frozenset[int] | set[int] | dict = frozenset()) -> bool:
    """A self-filed item is not a single-item triage candidate.

    Triage asks one question: does this old claim still describe the system?
    An item this loop filed, from a check it ran against live code with file
    paths and line numbers, cannot answer it — it is not stale, by
    construction. Re-asking costs a 90-turn session to re-confirm what the
    previous session proved.

    That waste is not the reason for this gate, though. The reason is that
    `select_candidate` reads open items and `OPEN_STATUSES` includes `draft`,
    which is the status `backlog_write_task` writes — so every item triage
    filed re-entered the queue it came out of. Measured over the loop's first
    48 hours: 40 triage runs closed 28 items and filed 78, a reproduction
    number of 1.95. Each run replaced itself with two, and at a 30-minute
    cadence that is +46 open items a day, diverging regardless of how long it
    runs or how good the verdicts are. The open board went 19 -> 122 and 110
    of those 122 were the loop's own output. No cap on spawns per run fixes
    that shape; only cutting the edge does.

    Age does NOT release an item any more. The first cut let a spawned item
    back into the pool at 30 days, and by 2026-09-11 that was 291 items due
    to re-enter triage in October, each spawning ~2 more. The exits now are
    the ones that do not re-enter the queue they came out of: the nightly
    clustering pass (which ignores quarantine — its question is consolidation,
    not staleness), a group triage that judges the item `keep`, expiry
    (`expire_stale_spawns`), and a human reopening an expired item. Those are
    `released`.

    A live blocker (`live`, from `live_blockers`) is not quarantined either:
    the edge this gate cuts is triage feeding itself, and a blocker is capped
    at one per implement round and gates work already in the pool.
    """
    return (is_self_spawned(item) and int(item.id) not in released
            and int(item.id) not in live)


# ── triage claims: two triage turns at once ─────────────────────────────
#
# A triage turn takes minutes and writes nothing on its item until it ends, so
# with `workers.sources.autotriage.max_inflight` > 1 the second run's
# selection would pick exactly what the first is reading — the same single
# item, the same cluster, the same sweep batch — and the board would get two
# verdicts, or two umbrellas over one theme. Implement has `in_progress` for
# this; triage has no status of its own, and inventing one would put a fifth
# word into a vocabulary five lists agree on. The claim is in memory instead:
# both runs live in the backend process, and a restart that loses the set
# also kills the turns that held it.

_TRIAGE_CLAIMS: dict[str, set[int]] = {}
_TRIAGE_CLAIMS_LOCK = threading.Lock()


def claim_for_triage(token: str, ids) -> None:
    with _TRIAGE_CLAIMS_LOCK:
        _TRIAGE_CLAIMS.setdefault(str(token), set()).update(int(i) for i in ids)


def release_triage_claim(token: str) -> None:
    with _TRIAGE_CLAIMS_LOCK:
        _TRIAGE_CLAIMS.pop(str(token), None)


def triage_claimed_ids() -> set[int]:
    """Ids some triage turn in this process is reading right now."""
    with _TRIAGE_CLAIMS_LOCK:
        return set().union(*_TRIAGE_CLAIMS.values()) if _TRIAGE_CLAIMS else set()


# ── implement claims: two implement slots over one item ────────────────────
#
# The shape is `claim_for_triage`'s, for the same reason and because the gap is
# wider than a race. `workers.sources.autocode.execute` reads its candidate with
# one pure call (`B.select_confirmed`), and between that read and the
# `phase=started` row that first puts the item on the ledger sit a red-tree
# probe bounded by `gate.PICKUP_PROBE_TIMEOUT` (300 s) and a session warm-up
# that loads and compacts a session JSON. Two slots woken by the same tick
# therefore have seconds-to-minutes of guaranteed overlap, not microseconds, and
# both select the same `up_next` item.
#
# Measured, not predicted. Over the 6,000 ledger lines to 2026-10-26T09:49Z
# (233 `started` rows over 205 items) two pairs name one item from two slots
# seconds apart: item 3153 at 14:11:13Z/14:11:15Z on 2026-10-22, which then
# opened TWO rounds two minutes apart (`SM_20261022_141216`,
# `SM_20261022_141423`), and item 3367 at 09:39:17Z/09:39:18Z on 2026-10-26,
# whose second row was a warm continuation and whose first round
# (`SM_20261026_094021`) was being edited by its own session while the second
# session read the item's clauses. Every clause of that round was
# unimplementable in the second session, which is what filed #3370.
#
# In memory, not on the ledger, because both slots are tasks in one backend
# process and a restart that loses the set also kills the turns that held it.
# It deliberately does not re-read the ledger either: the ledger already covers
# every turn that wrote a row. A turn's own `started` row makes its outcome
# `spent`, which `ready_confirmed` excludes, and a gate or landing still running
# is `items_being_gated_or_landed`. What no ledger row can express is the turn
# that is in flight and has written nothing yet — which is the entire gap. The
# broader ledger predicate `items_with_unfinished_rounds` would close it as well,
# by holding every item whose latest row is `started`: right for the fold and
# retriage closers, which exist to fail closed, and a permanent park for the
# dispatcher, because an abandoned round or an orphaned turn is released only by
# `autocode.reap_abandoned_rounds` and `autocode.settle_orphaned_turns`, on the
# housekeeping interval rather than on the tick.

_IMPLEMENT_CLAIMS: dict[str, int] = {}
_IMPLEMENT_CLAIMS_LOCK = threading.Lock()


def claim_for_implement(slot, item_id) -> str | None:
    """Hold `item_id` for `slot`: None when it is ours, the holding slot's key when it is not.

    One call under one lock. `if item_id not in implement_claimed_ids(): claim(...)`
    is the same race this exists to close, with the two slots scheduled between
    the read and the write.
    """
    with _IMPLEMENT_CLAIMS_LOCK:
        for held_slot, held_id in _IMPLEMENT_CLAIMS.items():
            if held_id == int(item_id) and held_slot != str(slot):
                return held_slot
        _IMPLEMENT_CLAIMS[str(slot)] = int(item_id)
        return None


def release_implement_claim(slot) -> None:
    """Hand the item back. Every exit from a turn calls it, including the exits that never ran it."""
    with _IMPLEMENT_CLAIMS_LOCK:
        _IMPLEMENT_CLAIMS.pop(str(slot), None)


def implement_claimed_ids() -> set[int]:
    """Ids some implement turn in this process is holding right now."""
    with _IMPLEMENT_CLAIMS_LOCK:
        return set(_IMPLEMENT_CLAIMS.values())


def implement_claims() -> dict[int, str]:
    """`{item_id: slot}` for every implement turn in flight in this process."""
    with _IMPLEMENT_CLAIMS_LOCK:
        return {int(i): s for s, i in _IMPLEMENT_CLAIMS.items()}


def implement_held_confirmed(ledger: Path,
                             boards: tuple[str, ...] | None = DEFAULT_BOARDS, *,
                             items: list[Item] | None = None,
                             outcomes: dict | None = None) -> list[tuple[Item, str]]:
    """`(item, holding slot)` for items autocode would take but for an implement claim.

    The second slot's second question, and the reason the pool may not simply
    answer "nothing ready": *skipped, already in flight* and *no candidate* are
    different states and a reader of the ledger has to tell them apart (#3370).
    The same reads as `ready_confirmed` with the claims ignored, so an item here
    is confirmed, ready and unspent — held by nothing but a live turn in this
    process. Lowest id first, so a slot that finds several held names a
    deterministic one.
    """
    holders = implement_claims()
    if not holders:
        return []
    ready = ready_confirmed(ledger, boards, items=items, outcomes=outcomes,
                            ignore_implement_claims=True)
    return sorted(((item, holders[item.id]) for item, _ in ready
                   if item.id in holders), key=lambda p: p[0].id)


def triage_pool(ledger: Path,
                boards: tuple[str, ...] | None = DEFAULT_BOARDS
                ) -> tuple[list[Item], int]:
    """Untriaged open items, and how many were held back by quarantine.

    The count is returned rather than logged so the caller can say *why* it
    has nothing to do. "Every open backlog item has been triaged" and "there
    are 106 items I filed myself and may not re-triage yet" are different
    states, and a pass that reports the first while in the second is how you
    stop noticing that the board is growing.
    """
    seen = triaged_ids(ledger)
    released = released_ids(ledger)
    items = open_items(boards)
    live = live_blockers(ledger, boards, items=items)
    # `draft` only: that is where an item waits to be judged. `up_next` is the
    # implement pool and `in_progress` is a round in flight; an untriaged item
    # in either is a dead state the reconciler moves back here.
    # A parked item was read by a sweep and ranked below a round's worth. It
    # was out of every pool until a person removed the tag; since 2026-09-27
    # (Alan: nothing waits on him, and the loop should never idle) it is the
    # pool's fallback — offered only when nothing unparked is left, so it
    # fills an idle loop and never displaces better-ranked work.
    claimed = triage_claimed_ids()
    untriaged = [i for i in items
                 if i.id not in seen and i.id not in claimed
                 and i.status == TRIAGE_POOL_STATUS
                 and not is_grouped(i)]
    eligible = [i for i in untriaged if not is_quarantined(i, released=released, live=live)]
    fresh = [i for i in eligible if not is_parked(i)] or eligible
    return fresh, len(untriaged) - len(eligible)


def expire_stale_spawns(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS, *,
                        enabled: bool = True,
                        max_age_days: int | None = None) -> list[dict]:
    """Close self-filed drafts that nothing picked up in `max_age_days`
    (default `spawn_expiry_days()`).

    The hard bound on the board. Everything that could have taken the item
    has had its window: clustering, group triage, a human. Closing it is the
    honest record that nothing did — the text stays, tagged, and a hand
    reopen brings it back (see `clear_expired_on_reopen`). Human-authored
    items are never touched: the tag test is `is_self_spawned`, not `draft`.
    """
    if not enabled:
        return []
    if max_age_days is None:
        max_age_days = spawn_expiry_days()
    from scripts.automod import state as S
    seen = triaged_ids(ledger)
    judged = set(seen) | expired_ids(ledger) | group_kept_ids(ledger)
    judged |= {int(d["item_id"]) for d in _ledger_events(ledger, "backlog_implement")}
    items = open_items(boards)
    # A clause is deferred to a live blocker; closing it orphans the clause.
    live = live_blockers(ledger, boards, items=items)
    out: list[dict] = []
    for item in items:
        if not is_loop_spawned(item) or item.status != TRIAGE_POOL_STATUS:
            continue
        if item.id in judged or item.id in live or (set(item.tags) & EXPIRY_EXEMPT_TAGS):
            continue
        if item.age_days < int(max_age_days):
            continue
        fm, _ = _split_frontmatter(item.path.read_text(encoding="utf-8"))
        if fm.get(LANDED_MARKER) or any(fm.get(m) for m in _LEGACY_LANDED_MARKERS):
            continue
        why = (f"expired: self-filed {item.age_days} d ago and never triaged, clustered "
               f"or picked up; reopen by setting status back to draft")
        if not _apply_status(item.path, "done", why, add_tags=(EXPIRED_TAG,)):
            continue
        spawned_by = loop_spawn_tag(item.tags)
        S.append_event({"event": "backlog_expired", "item_id": item.id,
                        "age_days": item.age_days, "name": item.name[:200],
                        "spawned_by": spawned_by}, path=ledger)
        out.append({"item_id": item.id, "age_days": item.age_days})
    return out


def clear_expired_on_reopen(ledger: Path,
                            boards: tuple[str, ...] | None = DEFAULT_BOARDS) -> list[int]:
    """An OPEN item still carrying `expired` was reopened by hand. Strip the
    tag and say so; `expired_ids` keeps it released, so it is now a triage
    candidate and is never expired twice — a reopen is a decision."""
    from scripts.automod import state as S
    out: list[int] = []
    for item in open_items(boards):
        if EXPIRED_TAG not in item.tags:
            continue
        if tag_item(item.id, remove=(EXPIRED_TAG,)):
            note_item(item.id, "reopened by hand after expiry; back in the triage pool")
            S.append_event({"event": "backlog_unexpired", "item_id": item.id}, path=ledger)
            out.append(item.id)
    return out


def select_candidate(ledger: Path,
                     boards: tuple[str, ...] | None = DEFAULT_BOARDS) -> Item | None:
    """Oldest untriaged open item first, skipping this loop's own fresh output.

    Oldest-first deliberately: age is the best available proxy for staleness,
    and the point of this pipeline is to find out which old items are still
    real. Priority ordering would front-load the items most likely to be
    genuine, which is exactly backwards for a first pass over a stale backlog.

    Oldest-first also means the quarantine in `is_quarantined` is not merely
    a throttle. Self-filed items sort to the back, so without it the pass
    works the real backlog first and only then starts eating its own tail —
    which reads as healthy right up to the moment there is nothing else left.
    On 2026-09-08 that moment was three hours away: 6 of the 112 untriaged
    open items predated the loop.

    A live blocker goes ahead of the oldest: it is not a stale claim but the
    precondition of a clause some round already deferred.

    Since the sweep (2026-09-15), a ranked item goes ahead of an unranked one
    and a `high` ahead of a `medium`: the sweep has read the whole board
    once, so oldest-first is no longer the only signal, and a single triage
    spends a 90-turn session writing a contract — that session belongs to
    the item most worth landing. Age still orders items of one rank.

    Since 2026-09-16 the human's `priority` sorts above the sweep's rank: a
    `high` item unread by any sweep goes before a `low` one the sweep called
    worth `high`. A `high` item goes before a live blocker too — it is the
    one a person asked for next; the blocker still goes before everything
    medium or low, being a dependency rather than a preference.
    """
    candidates, _held = triage_pool(ledger, boards)
    if not candidates:
        return None
    live = live_blockers(ledger, boards, items=candidates)
    # Within `high` the sweep's rank does not apply and the newest goes
    # first (`recency_key`): the tag is the ranking.
    return sorted(candidates, key=lambda i: (not is_high(i), i.id not in live, priority_key(i),
                                             rank_key(i) if not is_high(i) else (0, 0, 0),
                                             recency_key(i)))[0]


def select_urgent(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS) -> Item | None:
    """The `high` draft single triage takes before a sweep batch or a
    cluster, or None. `select_candidate`'s pick when that pick is high."""
    pick = select_candidate(ledger, boards)
    return pick if pick is not None and is_high(pick) else None


def select_confirmed(ledger: Path,
                     boards: tuple[str, ...] | None = DEFAULT_BOARDS) -> tuple[Item, dict] | None:
    """Oldest still-open `confirmed` item that no implementation turn has run for.

    Returns (item, triage_event) — the event, not just the id, because the
    ACCEPTANCE recorded at triage is the contract the implementer is held to.
    An item confirmed with no acceptance check is not ready to implement
    unattended; it is skipped here rather than guessed at.
    """
    outcomes = implement_outcomes(ledger)
    ready = ready_confirmed(ledger, boards, outcomes=outcomes)
    if not ready:
        return None
    # Nearest to landing first: a re-offer whose last graded review met
    # every clause has one small task left (a test across a seam, a clause
    # amendment to ratify) and lands in one gate; a fresh item costs an hour
    # and two review attempts. On 2026-09-11 five such re-offers sat behind
    # fresh umbrellas that each took the hour and aborted. Then fresh
    # confirmations before other re-offers — oldest-first alone let a
    # sent-back item be re-picked on the very next round for as long as its
    # cap allowed, monopolising the loop while the rest of the pool waited.
    # Cut 3 of senses-not-supervision: when the board steward is APPLYING,
    # its pick is the order. It read the same ledger and the same board and
    # was asked the same question, and one judgment with reasons beats three
    # sort keys. Only a pick that is in `ready` counts — the pick is advice,
    # the readiness rules are facts.
    picked = steward_pick()
    if picked is not None:
        for item, ev in ready:
            if item.id == picked:
                return item, ev
    near = set(last_review_all_met(ledger))
    # A FIRST re-offer whose branch still holds the work belongs in the same
    # tier, for the same reason: it is a fix cycle, not an hour.
    near |= first_reoffer_with_a_branch(ledger, outcomes)
    # Within each tier, a live blocker first: landing it un-defers a clause of
    # an item some round already carried most of the way. Inside the tiers,
    # not above them — a sent-back blocker ahead of fresh confirmations would
    # be re-picked every round until its cap, the monopoly they exist to stop.
    live = live_blockers(ledger, boards, items=[i for i, _ in ready])
    # Then the sweep's rank (2026-09-15): a `high`/`small` item before an
    # unranked one before a `low`/`large` one, and within a rank the shorter
    # contract first — a 12-clause umbrella lands one time in five, a
    # 4-clause single one in three. The near tier stays above it: one fix
    # cycle is cheaper than any fresh round whatever its rank.
    # The human's `priority` sits above all of that (2026-09-16): a fresh
    # `high` runs before a `low` that is one fix cycle from landing, because
    # the tag is the one thing on the board a person set on purpose. Within
    # medium and low the tiers above still hold; within `high` only the near
    # tier precedes recency: the sweep's rank, the contract length and
    # fresh-before-re-offer do not apply. The last one is deliberate
    # (2026-09-17): with 26 never-attempted highs queued, it put the one
    # item a person had just raised — re-offered with its branch — 27th.
    # A high re-offer cannot monopolise the loop the way that key guards
    # against elsewhere: its review-retry and incomplete caps bound it.
    def _key(pair, _prefs=_IC.current_prefs()):
        item, ev = pair
        high = is_high(item)
        return (priority_key(item),
                item.id not in near, _IC.selection_rank_of(item, _prefs) if not high else 0,
                rank_key(item) if not high else (0, 0, 0),
                (item.clause_count or len(acceptance_clauses_of(ev))) if not high else 0,
                item.id in outcomes if not high else False,
                item.id not in live,
                recency_key(item))
    return sorted(ready, key=_key)[0]


def ready_confirmed(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS, *,
                    items: list[Item] | None = None,
                    outcomes: dict | None = None,
                    ignore_implement_claims: bool = False) -> list[tuple[Item, dict]]:
    """Every item autocode would actually take, unordered: `(item, triage_event)`.

    `select_confirmed` orders this; the triage depth gate and `board_health`
    count it. One definition, because a gate that counted raw `up_next` would
    count grouped members, human-only items, items with no acceptance, spent
    attempts and unexecuted hand-run carriers — none of which a round will ever
    start.

    An item another slot in this process holds is not on that list either: two
    sessions over one contract is what #3370 is about. `ignore_implement_claims`
    is the one reader that wants them back — `implement_held_confirmed`, which
    has to name what it refused rather than report an empty pool.

    An item's `blocked:` front matter is NOT one of these levers, and a triage
    pass should not reach for it (#3391). Nothing that dispatches a round reads
    it: this module's `Item` carries no such field, and the key's other readers
    are the two surfaces that merely REPORT a board — `app/routers/backlog.py`
    (a `_FALLBACK_FIELDS` row, and the PATCH path that writes it) and the backlog
    MCP tool (`agent_mcp/backlog.py`, whose `blocked` argument filters a listing).
    So marking an item blocked on a person and expecting the pool to stop
    offering it is pulling a handle that is not connected: #3388's item was set
    `blocked: true` at 18:24:55 and an implement session still claimed it 101
    seconds later, at 18:26:36. It is deliberately not added here — nothing
    auto-clears the flag, so gating on it would park an item for good the moment
    a triage wrote it in error, the same false-park class this module keeps
    refusing (#1909, #3027). What DOES withhold an item, and what a triage that
    wants one held must use: `status` (the pool is `up_next` and only there), the
    human-only marker (`is_human_only`, the clause above), umbrella grouping
    (`is_grouped`), an empty acceptance, a pending `hand_run:` receipt, and a
    spent attempt, an in-flight gate or landing, or another slot's claim.
    """
    from scripts.automod import owed as _O
    # With the archives, as `desired_statuses` reads it: the two must agree on
    # what is confirmed, or the reconciler keeps an item in `up_next` that this
    # function never offers.
    confirmed = confirmed_verdicts(ledger, with_archives=True)
    if outcomes is None:
        outcomes = implement_outcomes(ledger)
    done = {iid for iid, (verdict, _) in outcomes.items() if verdict == "spent"}
    # A round the loop is still gating or landing after its turn ended.
    busy = items_being_gated_or_landed(ledger)
    held = set() if ignore_implement_claims else implement_claimed_ids()
    ready = []
    for item in (items if items is not None else open_items(boards)):
        ev = confirmed.get(item.id)
        if not ev or item.id in done or item.id in busy or item.id in held:
            continue
        # The board is the state machine now: a confirmed item the loop may
        # take sits in `up_next`, and only there. A human parks one anywhere
        # else to keep it out of the loop's hands.
        if item.status != IMPLEMENT_POOL_STATUS:
            continue
        # A member is never implemented on its own: its umbrella carries the
        # contract and closes it.
        if is_grouped(item):
            continue
        if is_human_only(ev.get("acceptance")):
            continue
        try:
            _fm, _ = _split_frontmatter(item.path.read_text(encoding="utf-8"))
        except OSError:
            continue
        if not has_contract(ev, _fm):
            continue
        # #3289: a carrier whose `hand_run:` receipt still fails is held HERE,
        # because no diff can satisfy its contract — an implement turn that runs
        # the command is not an attended session by definition, which is the
        # standing executor rule, and three rounds were spent discovering it
        # (#3163 twice, #3167 once, each ending "No diff can satisfy…"). This is
        # the only place that can cut the cycle: the recurrence route is owed's
        # `reopen`, whose hand-block hold exempts `work` and `reopen` by design,
        # so a re-offered carrier comes straight back to `up_next`.
        #
        # One predicate, every closer plus this dispatcher (#3461: "three
        # readers"/"both closers" understated it — four paths close on a met
        # landing, and `owed.hand_run_pending`'s docstring is the enumeration):
        # it is what each of them refuses over (#3017 ruled an absent receipt
        # pending, never a clean zero), so dispatch cannot offer what they would
        # not close. Grouped members matter HERE in particular: the skip below
        # is what left a grouped carrier held by neither surface until #3461. It
        # keys on the receipt and never on the item's path — an item that only
        # NAMES runtime data is #3027's readable-heads case and is still offered
        # — and it runs last of the four skips so the subprocess is paid only by
        # a real carrier, not by every item on the board.
        _held_by, _receipt_why = _O.hand_run_pending(_fm)
        if _held_by:
            continue
        ready.append((item, ev))
    return ready


def _iso_ts(value, *, legacy_local: bool = False) -> float | None:
    """An ISO stamp as epoch seconds, dated in the clock its writer used.

    An aware stamp answers in its own zone. A naive one answers in UTC, except
    under `legacy_local`, which is for the board's `created`/`updated` fields:
    `app/backlog_move.LOCAL_STAMP_CUTOVER` is where those stopped being the
    machine's local clock, and a naive stamp below it was written by a surface that
    has since been retired — Mission Control's router, `agent_mcp`'s
    `backlog_write_task` path, and `new_item` in this very module. Before #1517 this
    read them local without asking when they were written, which read a row written
    change seven hours into the future and dropped it out of the 24-hour net; the
    cut-off is what lets the two populations coexist without rewriting either.

    `completed:` never passes with the flag. The `done` stamp was UTC on both sides
    of the cut-off, so re-reading it as local would move every closed item forward
    by the offset instead.
    """
    s = str(value or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return utc_instant(dt, legacy_local=legacy_local).timestamp()


def landed_items_trailing(ledger: Path, days: float = 7, *, now: float | None = None) -> int:
    """Distinct items that reached a landing in the last `days`: a settled code
    promotion, or an `ok` `vault_land`.

    Items, not rounds. `vault_land` and `promoted` rows overcount the drain by
    about three times, because a re-offered item lands again — #487 landed
    several times in three days. The depth gate sizes the implement pool by
    this, and a pool sized by rounds would be three times too deep.
    """
    now = time.time() if now is None else now
    since = now - float(days) * 86400
    ids: set[int] = set()
    for landing in _settled_after_reverify(ledger):
        t = _iso_ts(landing.get("settled_at"))
        if t is not None and since <= t <= now:
            ids.add(int(landing["item_id"]))
    for d in _ledger_events(ledger, "vault_land"):
        if d.get("ok") and since <= float(d.get("ts") or 0) <= now:
            ids.add(int(d["item_id"]))
    return len(ids)


# The implement pool is not deeper than this many ready items plus the week's
# drain. Below it, a triage confirmation is work a round will take within about
# a week; above it, it is inventory that ages until a re-triage finds it stale.
IMPLEMENT_POOL_FLOOR = 20


def implement_pool_bound(ledger: Path, *, floor: int = IMPLEMENT_POOL_FLOOR,
                         now: float | None = None) -> dict:
    """`{bound, floor, landed_items_7d}` — the single-item triage depth gate's
    bound, derived from the trailing landing rate (Alan, 2026-09-13)."""
    landed = landed_items_trailing(ledger, 7, now=now)
    return {"bound": max(int(floor), landed), "floor": int(floor), "landed_items_7d": landed}


# ── Held confirmations ──────────────────────────────────────────────────────
#
# The depth gate's first cut (2026-09-13) paused single-item triage outright
# while the pool was full. Triage does two things, though: it confirms, which
# is what fills the pool, and it retires — `stale` and `already_done` were 23
# of its 103 verdicts the day before the gate, the largest closer the loop
# had. Pausing the pass stopped both. In the first ten hours under the gate
# the loop filed 6 items and closed 3, and single triage stayed off because
# ready (84, then 103) sat far above a bound (57) that drains at about eight
# landings a day. The gate now holds a confirmation instead of refusing the
# turn: the verdict is recorded, the item stays in `draft`, and it enters
# `up_next` oldest-first as room opens.

def held_confirmations(ledger: Path, *,
                       with_archives: bool = True) -> dict[int, float]:
    """`{item_id: ts}` of confirmations still waiting for room, oldest first
    by `ts`. Held means the item's latest `confirmed` verdict carries
    `held: true` and no `backlog_confirm_released` row has followed it.

    `with_archives` (default True, #3612) asks `confirmed_verdicts` and the
    release rows over the live ledger PLUS the rotations, so a held confirmation
    outlives the 14-day fold. `confirmed_verdicts(..., with_archives=True)` was
    #3179 taking that ruling for the grader's question; this is the same ruling
    taken for `board_health`'s `.held` figure, which a fold moved silently
    before. A row ages out of the live file, never out of being a confirmation,
    and a release that arrived after its confirmation still resolves ahead of it
    because `state.ledger_rows_merged` reads the live rows last."""
    latest = confirmed_verdicts(ledger, with_archives=with_archives)
    released: dict[int, float] = {}
    for d in _ledger_events(ledger, "backlog_confirm_released", merged=with_archives):
        released[int(d["item_id"])] = float(d.get("ts") or 0)
    out: dict[int, float] = {}
    for iid, ev in latest.items():
        if not ev.get("held"):
            continue
        ts = float(ev.get("ts") or 0)
        if released.get(iid, float("-inf")) >= ts:
            continue
        out[iid] = ts
    return out


def implement_pool_full(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS, *,
                        floor: int = IMPLEMENT_POOL_FLOOR, now: float | None = None) -> dict:
    """`{full, ready, bound, floor, landed_items_7d}` — the depth gate's one
    question, asked the same way by the triage pass and the releaser."""
    pool = implement_pool_bound(ledger, floor=floor, now=now)
    ready = len(ready_confirmed(ledger, boards))
    return {"full": ready >= pool["bound"], "ready": ready, **pool}


def release_held_confirmations(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS, *,
                               floor: int = IMPLEMENT_POOL_FLOOR, enabled: bool = True,
                               hand_moves_only: bool = False,
                               now: float | None = None) -> list[dict]:
    """Move held confirmations into `up_next`, oldest first, while the pool
    has room. Returns one `{item_id, reason, moved}` per release.

    A held item a human already moved out of `draft` is released where it
    stands — the move was the decision, and the reconciler must not undo it
    (`hand_moves_only` does just that part, for `reconcile_statuses`).
    `enabled=False` is the kill switch: everything held is released at once,
    so switching holding off never strands an item.
    """
    from scripts.automod import state as S
    held = held_confirmations(ledger)
    if not held:
        return []
    open_by_id = {i.id: i for i in open_items(boards)}
    out: list[dict] = []

    def _release(iid: int, why: str, move: bool) -> None:
        S.append_event({"event": "backlog_confirm_released", "item_id": iid,
                        "reason": why[:200], "moved": move}, path=ledger)
        if move:
            if set_status(iid, IMPLEMENT_POOL_STATUS, f"released from hold: {why}",
                          remove_tags=(HELD_TAG,)):
                S.append_event({"event": "status_moved", "item_id": iid,
                                "from": TRIAGE_POOL_STATUS, "to": IMPLEMENT_POOL_STATUS,
                                "reason": f"released from hold: {why}"[:200]}, path=ledger)
        else:
            tag_item(iid, remove=(HELD_TAG,))
        out.append({"item_id": iid, "reason": why, "moved": move})

    waiting: list[int] = []
    for iid, _ts in sorted(held.items(), key=lambda kv: kv[1]):
        item = open_by_id.get(iid)
        if item is None:
            continue
        if item.status != TRIAGE_POOL_STATUS:
            _release(iid, f"moved to {item.status} by hand", move=False)
            continue
        waiting.append(iid)
    if hand_moves_only or not waiting:
        return out
    # A live blocker does not wait for room: it is the precondition of work
    # the pool already holds, not more inventory for it. Nor does a `high`
    # item (2026-09-16): a person raising a held item to high is asking for
    # it next, and the next pass moves it.
    live = live_blockers(ledger, boards, items=[open_by_id[i] for i in waiting])
    for iid in [i for i in waiting if i in live]:
        of = f"#{live[iid]}" if live[iid] is not None else "an unnamed item"
        _release(iid, f"a live blocker of {of}; blockers are never held", move=True)
    waiting = [i for i in waiting if i not in live]
    for iid in [i for i in waiting if is_high(open_by_id[i])]:
        _release(iid, "priority high: never held by the depth gate", move=True)
    waiting = [i for i in waiting if not is_high(open_by_id[i])]
    if not waiting:
        return out
    # Best first, then oldest: room in the pool goes to the confirmation the
    # human prioritised highest, then to the one the sweep ranked highest,
    # not to whichever arrived first.
    waiting.sort(key=lambda i: (priority_key(open_by_id[i]), rank_key(open_by_id[i]), held[i]))
    if enabled:
        gate = implement_pool_full(ledger, boards, floor=floor, now=now)
        room = gate["bound"] - gate["ready"]
        why = f"the implement pool has room ({gate['ready']} ready < bound {gate['bound']})"
    else:
        room, why = len(waiting), "holding confirmations is switched off"
    for iid in waiting[:max(0, room)]:
        _release(iid, why, move=True)
    return out


STEWARD_PICK_MAX_AGE_S = 2 * 3600


def steward_pick(path: Path | None = None, *, now: float | None = None) -> int | None:
    """The board steward's `next_pick`, when it is applying and fresh.

    None unless `workers.sources.board-steward.apply` is on: in dry-run the
    steward records what it WOULD pick and the ordering below stays the
    order. Stale (older than two of its intervals) means the steward has
    stopped running, and a pick from a board that has since moved is worse
    than the sort.
    """
    try:
        from app.config import CONFIG
        cfg = ((CONFIG.get("workers") or {}).get("sources") or {}).get("board-steward") or {}
        if not cfg.get("apply", False):
            return None
    except Exception:  # noqa: BLE001
        return None
    try:
        from scripts.automod import state as S
        p = path or (S.STATE_DIR / "steward_pick.json")
        d = json.loads(Path(p).read_text(encoding="utf-8"))
        if (now or time.time()) - float(d.get("ts") or 0) > STEWARD_PICK_MAX_AGE_S:
            return None
        iid = int(d.get("item_id") or 0)
        return iid or None
    except Exception:  # noqa: BLE001
        return None


def rounds_for_item(ledger: Path) -> dict[int, list[str]]:
    """Round ids each item has had, oldest first.

    Off `backlog_implement` `started` rows, which carry both ids. Used for
    ordering only — a missing row costs a place in the queue, never a
    correctness property.
    """
    out: dict[int, list[str]] = {}
    for d in _ledger_events(ledger, "backlog_implement"):
        rid = str(d.get("round_id") or "")
        # Any phase that names the round. On the live ledger only `finished`
        # carries `round_id` — `started` has `budget`, `item_id`, `phase` —
        # so reading `started` alone returned nothing for every item and the
        # first-re-offer ordering (`first_reoffer_with_a_branch`) never fired.
        if not rid:
            continue
        try:
            iid = int(d["item_id"])
        except (KeyError, TypeError, ValueError):
            continue
        if rid not in out.setdefault(iid, []):
            out[iid].append(rid)
    return out


def first_reoffer_with_a_branch(ledger: Path, outcomes: dict,
                                repo: Path | None = None) -> set[int]:
    """Items on their FIRST re-offer whose round branch still holds the work.

    `automod_start(from_branch=…)` resumes it, so the next round is a fix
    cycle rather than a fresh hour. Only the first: a second re-offer has
    already had its fix cycle, and letting it keep jumping the queue is the
    monopoly the oldest-first ordering exists to prevent.
    """
    from scripts.automod import worktree as W

    root = repo or W.LIVE_ROOT
    rounds = rounds_for_item(ledger)
    out: set[int] = set()
    for iid, (verdict, _detail) in (outcomes or {}).items():
        if verdict not in ("review_retry", "external", "incomplete", "infra"):
            continue
        ids = rounds.get(int(iid)) or []
        if len(ids) != 1:
            continue
        try:
            if W.branch_exists(root, f"automod/{ids[-1]}"):
                out.add(int(iid))
        except Exception:  # noqa: BLE001 — ordering is not correctness
            continue
    return out


def last_review_all_met(ledger: Path) -> set[int]:
    """Items whose most recent graded review found every clause `met`.

    The refusal, if any, was on a seam or a test-honesty finding — one
    change away from a pass. Read off the review events by item, newest
    graded row per item.
    """
    marks = retriage_marks(ledger)
    latest: dict[int, dict] = {}
    for d in _ledger_events(ledger, "review"):
        if d.get("ok") and d.get("clauses") and _after_mark(d, marks):
            latest[int(d["item_id"])] = d
    return {iid for iid, d in latest.items()
            if all(c.get("verdict") == "met" for c in d["clauses"])}


def tag_item(item_id: int, *, add: tuple[str, ...] = (), remove: tuple[str, ...] = ()) -> bool:
    """Add or remove tags on an open item without moving its status.

    Refuses an unparseable file the way `note_item` does: reached by id through
    `open_items(None)`, so it is exactly as reachable as the two writers this
    item names, and an empty `fm` would have made its `tags` list the only front
    matter left (#1020). A refusal is logged, so it is not confusable with the
    no-change `False` below.
    """
    for item in open_items(None):
        if item.id == int(item_id):
            with commit_lock(item.path) as lock:
                raw = item.path.read_text(encoding="utf-8")
                fm, body = _split_frontmatter(raw)
                if _unparsed_guard(item.path, raw, fm, "tag_item"):
                    return False
                took_back = NEEDS_HUMAN_TAG in remove and _take_back(fm)
                tags = normalize_tags(fm.get("tags"))
                new = [t for t in tags if t not in remove] + [t for t in add if t not in tags]
                if new == tags and isinstance(fm.get("tags"), list) and not took_back:
                    return False
                fm["tags"] = new
                fm["updated"] = now_stamp()
                return BW.write_item(item.path, fm, body, lock=lock)
    return False


#: The two spellings a clause uses for the code tree's root. `spec.normalize` keeps
#: the prefix, so `classify("~/lloyd/scripts/automod/gate.py")` answers `unlisted` —
#: judging that token as a path would demote a verdict that really does name a
#: landable file, which is exactly the over-reach clause 2 of #3988 forbids.
_LLOYD_ROOT_PREFIXES = ("~/lloyd/", "/home/alansrobotlab/lloyd/")

#: What is recorded when a `mixed` verdict is demoted, and why. The sentence has to
#: stand on the item as well as on the ledger row, because the row is what the
#: machine reads and the item is what the next human reads.
MIXED_NO_CODE_NOTE = (
    "surface recorded as `vault`, not `mixed`: no acceptance clause names a path a "
    "round could commit under ~/lloyd, so there is no code half for the code gate to "
    "grade — and `review.grade_vault` abstains on any surface but `vault`, which is "
    "how a `mixed` item ends up graded by neither grader (#3988)")


def names_landable_lloyd_path(text: str) -> bool:
    """Does this prose name a path a round could actually put in a diff?

    `spec.classify` is gate rung 0's own rail, so "landable" here and "the gate would
    have committed it" cannot come apart — the same reason `_human_only_head` judges
    its marker against the same table rather than a second opinion of its own.

    `protected` counts, and so does `config.yaml`: both LAND (the first turns on the
    rollback drill, the second is admitted by content under the key fence), so a
    verdict naming either has a code half. What does not count is the vault root, the
    loop's runtime data root, and any other absolute path — none of them is ever in a
    round's diff.
    """
    from scripts.automod import spec
    for tok in _PATH_TOKEN.findall(str(text or "")):
        tok = re.sub(r":\d[\d,\-]*$", "", tok.strip("`'\"()[],;:")).rstrip(".")
        if not tok:
            continue
        low = tok.lower()
        if _under_runtime_data_root(low):
            continue
        for root in _LLOYD_ROOT_PREFIXES:
            if low.startswith(root):
                tok = tok[len(root):]
                break
        else:
            if low.startswith(("~/obsidian/", "/home/alansrobotlab/obsidian/")):
                continue
            if tok.startswith(("~", "/")):
                continue
            if tok.endswith("/"):
                continue                       # a directory named in prose, not a file
        if tok == "config.yaml":
            return True
        if spec.classify(tok) in ("allowed", "protected"):
            return True
    return False


def demote_mixed_surface(verdict: str, surface: str, acceptance_clauses) -> tuple[str, str]:
    """`(surface_to_record, note)`: `mixed` is accepted only with a code clause.

    The promise a `mixed` label makes is two halves, and the record is the last
    moment anyone can check it. Both readers of `confirmed_verdicts` decide by this
    one word: `review.grade_vault` returns its abstention for any surface that is not
    `vault`, and `vault_round._vault_verdict_shortfall` early-returns `""` for the
    same shapes, so a `mixed` item with no landable code clause has its contract
    graded by neither grader. #3855 is the witness — `surface=mixed`, five clauses
    all naming one vault skill file, a `vault_land` that changed only that file, and
    an `item_landed` naming no round at all, so the code gate never opened and the
    `no changes to promote` rail never had a chance to refuse the empty code half.

    The demotion therefore goes to `vault`, which is the label under which the next
    vault land IS graded — this is not a stricter verdict, it is a readable one. Only
    the label moves: the clauses are never rewritten, and no other surface is
    touched, because a `code` item with vault-only clauses is a routing problem the
    gate reports, not a label to invent.

    Only a `confirmed` verdict is judged, because only a confirmed one has a contract
    for a grader to read: `confirmed_verdicts` returns confirmed rows alone, so
    relabelling a `stale` or `not_code` row's surface would move a label no reader
    consults and make the ledger disagree with the turn for nothing.
    """
    s = str(surface or "").strip().lower()
    if str(verdict or "").strip().lower() != "confirmed" or s != "mixed":
        return s, ""
    if any(names_landable_lloyd_path(c) for c in (acceptance_clauses or ())):
        return s, ""
    return "vault", MIXED_NO_CODE_NOTE


def close_refusal_fields(item: Item, refused: bool) -> dict:
    """The extra `backlog_triage` fields when `record_verdict` refused the close it
    was asked for (#4284), for every route that appends a row of its own.

    A row's `closed` has to be the item's state and not the caller's intention: a
    `closed: true` beside an item still sitting in `draft` is the #1020 asymmetry
    `record_verdict`'s own docstring names, and it is worse here than anywhere, because
    the ledger is where the owed-check job and the scorecard read that a carrier was
    retired. The CAUSE of None is re-asked rather than guessed, because the row is the
    only place a later reader learns why nothing moved: a held receipt is quoted with
    its reading, and the other None (`_unparsed_guard`) says which it was instead of
    leaving the two indistinguishable.
    """
    if not refused:
        return {}
    from scripts.automod import owed as _O
    try:
        fm, _ = _split_frontmatter(item.path.read_text(encoding="utf-8"))
    except OSError:
        return {"close_refused": "its front matter could not be read"}
    held, why = _O.retiring_close_held(fm)
    if held:
        return {"close_refused": _O.hold_note(held, why)}
    return {"close_refused": "its front matter refused the write (see record_verdict)"}


def record_verdict(item: Item, verdict: str, evidence: str, *,
                   check: str = "", close: bool = False,
                   spawned: list[int] | tuple[int, ...] = (),
                   merged: list[int] | tuple[int, ...] = (),
                   acceptance: str = "",
                   acceptance_clauses: list[str] | tuple[str, ...] = (),
                   human_clauses: list[str] | tuple[str, ...] = (),
                   dropped_clauses: list[str] | tuple[str, ...] = (),
                   hold: bool = False,
                   surface_note: str = "") -> Path | None:
    """Append the verdict to the item's activity log, optionally closing it.

    Always writes the evidence, never just the conclusion. An item closed as
    stale with no stated reason is indistinguishable from one closed by
    mistake, and the whole value of this pass is that a human can audit it
    later.

    `hold` parks a `confirmed` item in `draft`, tagged `confirmed-held`,
    instead of moving it into the implement pool — the caller found the pool
    full. The caller's ledger row must carry `held: true`; that row, not the
    tag, is what `held_confirmations` reads.

    Returns None, with the reason logged, when the item's front matter starts
    with a fence and parses to no keys: the verdict would be dumped over an
    empty dict and every key the writer does not set would be gone. That is the
    same file the MCP/HTTP store already refuses to write (`_reject_broken_fm` →
    409); this module was the loud-refuse/silent-destroy asymmetry (#1020). A
    triage row on the ledger with no matching change on the item is the
    consequence — see the note on the item.

    Returns None a SECOND way since #4284: a retiring (`stale`/`already_done`) close
    of an item whose `hand_run.receipt` still exits non-zero is refused — the item
    keeps its status, `completed` and `autotriage_retired` untouched, and its activity
    log gains the refusal with the receipt's reading. The file is written in that case
    (the verdict and the refusal both land on the item), so a caller must not infer
    "nothing happened" from None, only "the close did not happen", and must not write
    a `closed: true` row for it. `owed.hand_run_waived` is the exemption.

    `surface_note` states why the recorded surface differs from the one the triage
    turn gave — only `demote_mixed_surface`'s demotion of a `mixed` verdict with no
    landable `~/lloyd` clause writes it (#3988). It goes on BOTH records: the ledger
    row is what the two graders read, and the item is what the next human reads. A
    label that moved in one of the two and not the other is an unexplained
    disagreement, which is the failure this parameter exists to prevent.

    A `confirmed` verdict RAISES (ValueError) since #4953 when the clause list it
    would store is nothing but placeholder sentinel words and the prose ACCEPTANCE
    states no demand: #4951 was confirmed exactly that way — clause 1 is the word
    `PLACEHOLDER` — and has spent a review attempt on two consecutive rounds on a
    contract no diff can satisfy. When the prose does state a demand the verdict is
    recorded and the clauses come from the prose instead. A caller must not write a
    `backlog_triage` row for a call that raised: the item did not move, and the
    ledger row is what both graders read.
    """
    if verdict not in VERDICTS:
        raise ValueError(f"unknown verdict {verdict!r}")
    text = item.path.read_text(encoding="utf-8")
    fm, body = _split_frontmatter(text)
    if _unparsed_guard(item.path, text, fm, "record_verdict"):
        return None
    # The parse the verdict is computed from; the write below re-bases this call's
    # changes onto the file as it stands then (`rebase_frontmatter`).
    fm_before = _copy.deepcopy(fm)

    stamp = now_stamp()
    entry = f"**{stamp}** — autotriage: **{verdict}**. {evidence.strip()}"
    if check:
        entry += f" Check: `{check}`"
    if spawned:
        entry += " Filed as new items: " + ", ".join(f"#{i}" for i in spawned) + "."
    if merged:
        entry += " Merged findings into: " + ", ".join(f"#{i}" for i in merged) + "."
    if surface_note:
        # The surface is the route both graders read, so a record that quietly
        # disagrees with the triage turn is worse than an unguarded label: the next
        # reader of the item would see `vault` and no reason (#3988 clause 1).
        entry += " " + surface_note.strip().rstrip(".") + "."
    log = list(fm.get("activity_log") or [])
    log.append(entry)
    fm["activity_log"] = log
    fm["updated"] = stamp

    # #4284: THE RETIRING CLOSE ASKS THE SAME MEASUREMENT. `stale`/`already_done` reach
    # `done` through this branch and it was the one closer in the module that never
    # asked — `git grep -n hand_run_pending scripts/automod/` enumerated
    # `_close_settled_items`, `desired_statuses`, `ready_confirmed` and `owed.close_item`
    # and stopped there. It matters more here than on a met landing, because
    # `owed.hand_runs` (`owed.py`) `continue`s on `CLOSED_STATUSES`: its own docstring is
    # "a CLOSED item holding an unexecuted run is the exact state this exists to make
    # impossible". So a `stale` triage of a carrier does not just close an item, it
    # UN-PUBLISHES the run — the `hand_run:` block stays in a `done` file that nothing
    # reads, and there is no route back that does not go through a person.
    #
    # One measurement, the same two calls `owed.retiring_close_held` composes: the
    # predicate every other closer reads, plus the written waiver #4066's front matter
    # invented. A red receipt holds; a receipt that exits 0 does not, so a carrier whose
    # run has been executed still retires like anything else. The verdict itself is still
    # written — triage said what triage said — and the refusal is recorded beside it, on
    # the item here and in the caller's ledger row (`closed: false`, never a `closed:
    # true` for a close that did not happen: #1020's asymmetry).
    refused = ""
    if close and verdict in RETIRING:
        from scripts.automod import owed as _O
        _held_by, _receipt_why = _O.hand_run_pending(fm)
        if _held_by and not _O.hand_run_waived(fm):
            close = False
            refused = _O.hold_note(_held_by, _receipt_why)
            log.append(f"**{stamp}** — retiring `{verdict}` close REFUSED: {refused}. The "
                       "item stays open as the standing carrier: `owed.hand_runs` reads open "
                       "items only, so closing it here would remove the run from the readout "
                       "an attended session launches from. To retire it anyway, write a "
                       "`hand_run_waived:` block with a `waived_why`.")
            fm["activity_log"] = log

    if close and verdict in RETIRING:
        fm["status"] = "done"
        # Every other closer stamps it (`_apply_status`, `close_landed`), and
        # `board_health`'s outflow reads it. This one did not, so a day's
        # triage retirements dated from whatever next touched the file.
        fm["completed"] = stamp
        fm["autotriage_retired"] = verdict
        # ...and every other closer now also takes `needs-human` off (#1146),
        # for the same reason: #399 reached `done` through exactly this branch —
        # an `already_done` close, on top of the spent-attempt move that had
        # tagged it — and stayed needing a human that nothing needed. A retiring
        # verdict is the judgement that there is no work here, which is the
        # opposite of an owed check; `human_clauses` is written only by a
        # `confirmed` verdict, and a confirmed verdict never closes here. So the
        # owed-check survivors belong to the landing path, and this close drops
        # the tag unconditionally.
        # `normalize_tags` for the same reason as `close_landed`: iterating a
        # `tags` field YAML returned as a string shreds it into one-character
        # tags, and a *removal* that re-dumps the result destroys the item just
        # as hard as an addition would. Only subtracts, and only writes the key
        # when there was one to subtract from.
        raw_tags = fm.get("tags")
        stored = normalize_tags(raw_tags)
        if NEEDS_HUMAN_TAG in stored:
            kept = [t for t in stored if t != NEEDS_HUMAN_TAG]
            fm["tags"] = kept
        elif raw_tags is not None and not isinstance(raw_tags, list):
            fm["tags"] = stored
    elif verdict == "confirmed" and fm.get("status") != "done":
        if hold:
            # The pool is full: judged real, parked until a slot opens.
            tags = [str(t) for t in (fm.get("tags") or [])]
            fm["tags"] = tags + ([HELD_TAG] if HELD_TAG not in tags else [])
        elif is_human_only(acceptance):
            # Stays where triage found it: the implementer skips it. Moved to
            # `up_next`, the reconciler moved it straight back, and that move
            # erased the owed `decide` entry written below — every human-only
            # confirmation from 09-27 to 09-28 sat in `draft` owed to no one.
            pass
        else:
            # Into the implement pool. Before 2026-09-09 a confirmed item
            # stayed wherever it was, and #353 landed while still `draft`.
            fm["status"] = IMPLEMENT_POOL_STATUS
    clauses, past_cap = cap_new_clauses(acceptance_clauses := clauses_uncapped(acceptance_clauses))
    past_cap = list(dropped_clauses) + past_cap
    # #4953: a confirmed contract of nothing but sentinel words is no contract, and
    # it is the kind no round can pass. `clean_clauses` already refuses `none` and
    # `n/a`, but a triage that degraded to the template's own stand-in writes
    # `PLACEHOLDER`, and that survives cleaning into front matter — #4951 has since
    # spent a review attempt on two consecutive rounds holding it while its grader
    # wrote that the substance it measured met. The first move is the substitution,
    # not a filter: the verdict's prose ACCEPTANCE states the same demand in words,
    # and that is the route `acceptance_clauses_of` would take anyway. Only when the
    # prose states no demand does the confirmation fail loudly, because then there is
    # genuinely nothing to be met — and an item that enters the pool with nothing to
    # be met is the `item #N has no acceptance to grade against` refusal review.py
    # recites for #392, #447 and #544. The guard is on WHAT WOULD BE STORED, so a
    # row `clean_clauses` already dropped keeps its old quiet answer, and a MIXED
    # list is left standing: dropping one row renumbers the survivors, and both the
    # grader and `amend_clause` address a clause by the index the review rung
    # graded (#1349). Repairing an item already on disk with a sentinel is
    # `amend_clause`'s other door, not this writer's.
    if verdict == "confirmed":
        sentinel = sentinels_only(clauses)
        if sentinel:
            prose = acceptance_text(acceptance)
            if not prose:
                raise ValueError(
                    f"item #{item.id} cannot be confirmed on an acceptance clause that is the "
                    f"placeholder sentinel {sentinel!r}: the verdict's ACCEPTANCE states no "
                    f"demand to record in its place, so nothing on disk would be gradeable. "
                    f"Record the acceptance in prose, or return a verdict that does not confirm.")
            clauses, prose_dropped = cap_new_clauses(acceptance_clauses := split_inline_lettered(prose, max_chars=0) or [prose])
            past_cap = list(past_cap) + prose_dropped
    # #2289: the witness demands this verdict generates, which go to the owed list
    # rather than the graded contract. A list because #2382 put a second demand on the
    # same route — the copy demand for a small witness and the extract note for an
    # over-bound one are answers about different bytes, and an item citing both is owed
    # both. Empty for any other verdict, so the one place it can be non-empty is the
    # block below.
    witness_owed: list[str] = []
    # Backstop for the rule the prompt states: a clause whose evidence only
    # arrives with time cannot be graded before landing, and holding a round
    # to one can only refuse it. #859 was refused twice on "needs a day of
    # post-change traffic" with its mechanism complete on both commits.
    if verdict == "confirmed":
        # The witness rule: after the cap, so a demand can only take a slot that
        # is genuinely spare and can never displace an authored clause.
        #
        # #2289: the answer goes to the OWED list, not the graded contract. The
        # demand orders a commit on `~/obsidian`, and a code round's diff never
        # contains the vault (`vault_round.py:1161`) — its only route is
        # `automod_vault_land`, after the round — so grading it pre-landing asked a
        # round to land the change it was still proposing. #2283's round
        # SM_20261006_102005 was refused twice on exactly such a clause 6 — a demand
        # to archive the promotions ledger into the vault — and the rail that refused
        # it is the one
        # that item exists to repair: a loop, not a test. The witnesses that did
        # reach `backlog/data/` arrived as owed checks. The rule itself is unchanged
        # — same trigger, same wording, same #2267 skips, same cap — only its
        # destination moved, so the split below stays exactly where it is: it still
        # catches an authored time-shaped clause, and this demand reaches
        # `human_clauses` because the rule put it there, not because the split moved
        # it.
        #
        # #2382 is the one thing that did change about the rule, and it changed the
        # SILENCE and not the destination: an over-bound witness used to be dropped by
        # a bare `continue`, so the ruling that such a store is served by an extract
        # under `WITNESS_MAX_BYTES` reached nobody. It now publishes one extract demand,
        # on this same route and into this same owed list, gated by the same cap, and
        # still never into `acceptance_clauses`.
        clauses, witness_owed = add_witness_artifact_clause(
            clauses, f"{body}\n{evidence}\n{acceptance}", route_to_owed=True,
            item_id=item.id)
    clauses, moved_later = split_post_landing_clauses(clauses)
    moved_later = list(moved_later) + list(witness_owed)
    # The owed path takes the same sentinel from the same triage turn: `PLACEHOLDER`
    # reached #4951's `human_clauses` beside its graded clause, and `review.py` shows
    # the human clauses to the grader (`test_the_prompt_shows_amendments_and_human_clauses`
    # in tests/test_review_transport.py), so a stand-in row there is a graded input,
    # not a note. Dropped rather than substituted, because `human_clauses_of` has no
    # prose fallback — an empty owed list is the honest answer, and `absent means
    # none` is already its documented reading.
    human = clean_clauses([c for c in (list(human_clauses) + list(moved_later))
                           if not clause_is_placeholder(c)])
    if verdict == "confirmed" and clauses:
        # On the item, not only in the ledger: the review rung reads the
        # contract from disk, and a human editing the clauses here is editing
        # what the grader holds the next round to.
        store_contract(fm, clauses, acceptance_clauses)
    if verdict == "confirmed" and human:
        # What a person must do before this is done. Kept apart from the
        # clauses so no round is asked to fake an audit (#578's clause 5).
        fm["human_clauses"] = human

    section = (f"\n\n## Automod triage — {stamp[:10]}\n\n"
               f"**Verdict:** {verdict}\n\n{evidence.strip()}\n")
    if surface_note:
        # Alongside the verdict, not buried in the activity log: the surface decides
        # which grader reads this item, and a reader who disagrees with the label has
        # to be able to see that it moved and why (#3988 clause 1).
        section += f"\n**Surface:** {surface_note.strip()}\n"
    if verdict == "confirmed" and hold:
        section += ("\n**Held:** the implement pool was full when this was confirmed. It stays "
                    "in `draft` and enters `up_next`, oldest first, when a slot opens.\n")
    if moved_later:
        section += ("\n**Moved to human clauses** (observable only after "
                    "landing, so no gate can judge them): "
                    + "; ".join(moved_later) + "\n")
    if check:
        section += f"\n**Premise check:**\n```\n{check.strip()}\n```\n"
    if spawned:
        section += "\n**Filed as new items:** " + ", ".join(f"#{i}" for i in spawned) + "\n"
    if merged:
        section += "\n**Merged findings into:** " + ", ".join(f"#{i}" for i in merged) + "\n"
    if acceptance.strip():
        # The item is the handoff. A contract that lives only in the ledger
        # and a transcript is one the next reader of the item never sees.
        section += f"\n**Acceptance — what must become true:**\n{acceptance.strip()}\n"
    if verdict == "confirmed" and human:
        section += ("\n**Owed after landing** (settled by the owed-check job):\n"
                    + "\n".join(f"- {c}" for c in human) + "\n")
    if verdict == "confirmed" and clauses:
        section += "\n**Acceptance clauses** (graded one by one at the gate):\n" + "\n".join(
            f"{i}. {c}" for i, c in enumerate(clauses, 1)) + "\n"
    if verdict == "confirmed" and past_cap:
        section += (f"\n**Past the {MAX_CLAUSES}-clause budget — not graded, not part of the "
                    f"contract:**\n" + "\n".join(f"- {c}" for c in past_cap) + "\n")

    # Locked replace, narrow on purpose: the `O.add_owed` call below is itself a
    # locked writer of this same file, and flock is per open file description — a
    # second `commit_lock` taken while this one is held would wait on itself until
    # the wait expires rather than re-entering.
    with commit_lock(item.path) as lock:
        fm, body = rebase_frontmatter(item.path, fm_before, fm, body)
        BW.write_item(item.path, fm, f"{body.rstrip()}{section}", lock=lock)
    # A verdict that leaves the item parked with no one to act — `not_code`,
    # `unverifiable`, or a confirmed contract only a protected path can land —
    # is a decision owed to Lloyd, not a draft that sits until a person looks
    # (2026-09-27, Alan: nothing parks on him).
    if not close and (verdict in PARKING_VERDICTS
                      or (verdict == "confirmed" and is_human_only(acceptance))):
        from scripts.automod import owed as O
        what = ("its contract needs a path the loop may not write: " + acceptance.strip()
                if verdict == "confirmed" else f"triage said `{verdict}`: {evidence.strip()}")
        O.add_owed(item.path, [what[:500] + " — decide: close it, rework it, or route the edit"],
                   kind="decide")
    # None is how every closer in this module says "the item did not move", and a
    # caller that reads it writes no `closed: true` row (#4284). The file WAS written —
    # the verdict and the refusal line are both on the item — so this is not the
    # `_unparsed_guard` case; a caller that has to tell them apart re-asks
    # `owed.retiring_close_held`, which answers held here and not there.
    return None if refused else item.path


# Triage verdicts that leave an open item with no unattended route (`draft`,
# "not for the unattended loop"): owed to the owed-check job instead.
PARKING_VERDICTS = frozenset({"unverifiable", "not_code"})


def select_cluster(ledger: Path, clusters: dict, *, min_size: int = 3, max_size: int = 4,
                   boards: tuple[str, ...] | None = DEFAULT_BOARDS
                   ) -> tuple[dict, list[Item]] | None:
    """The cluster a group triage should take: re-validated against disk.

    `clusters.json` is a night old by the time it is read, so every member
    is checked to still be an untriaged, ungrouped open draft; ids a group
    triage already judged are dropped (a cluster of `keep`s is never
    retaken); a cluster whose last group event was not `incomplete` is
    skipped. The survivors are trimmed to `max_size` keeping the `duplicates`
    pairs together, then highest priority, then oldest. The cluster whose
    best member carries the highest `priority` wins; the largest among
    equals (2026-09-16 — it was largest-first alone before).
    """
    seen = triaged_ids(ledger)
    judged = group_triaged_ids(ledger)
    by_id = {i.id: i for i in open_items(boards)
             if i.status == TRIAGE_POOL_STATUS and i.id not in seen
             and not is_grouped(i) and not is_umbrella(i) and not is_parked(i)
             and NEEDS_HUMAN_TAG not in i.tags and EXPIRED_TAG not in i.tags}
    last_group: dict[str, str] = {}
    for d in _ledger_events(ledger, "backlog_group_triage", require_item=False):
        last_group[str(d.get("cluster_id") or "")] = str(d.get("verdict") or d.get("outcome") or "done")
    best: tuple[dict, list[Item]] | None = None
    best_score: tuple[int, int] = (0, 0)
    claimed = triage_claimed_ids()
    for c in (clusters or {}).get("clusters") or []:
        cid = str(c.get("id") or "")
        # `no_measurement` is the other retryable unparsed outcome (`autotriage.unparsed_outcome`).
        if cid in last_group and last_group[cid] not in (INCOMPLETE, NO_MEASUREMENT):
            continue
        # A cluster another triage turn is reading any member of is skipped
        # whole: what is left of it would form a second group over the theme
        # the first is about to file an umbrella for.
        if claimed and any(int(i) in claimed for i in (c.get("item_ids") or [])):
            continue
        ids = [int(i) for i in (c.get("item_ids") or []) if int(i) in by_id and int(i) not in judged]
        if len(ids) < int(min_size):
            continue
        dup_ids: list[int] = []
        for pair in c.get("duplicates") or []:
            for i in pair:
                if int(i) in ids and int(i) not in dup_ids:
                    dup_ids.append(int(i))
        rest = sorted((i for i in ids if i not in dup_ids),
                      key=lambda i: (priority_key(by_id[i]), by_id[i].created or "9999", i))
        chosen = (dup_ids + rest)[:int(max_size)]
        members = [by_id[i] for i in sorted(chosen)]
        score = (-min(priority_key(m) for m in members), len(members))
        if best is None or score > best_score:
            best, best_score = (c, members), score
    return best


def _resolve_duplicates(verdicts: dict[int, dict], members: set[int]) -> dict[int, dict]:
    """Chains resolve to the terminal survivor (a→b→c ⇒ a→c); a cycle or a
    target outside the cluster becomes `keep`. A duplicate's target must
    itself be `fold` or `keep`."""
    # Resolved against the verdicts as given, never against the rewrites in
    # progress: with 4→5→4, rewriting 4 to `keep` first would let 5 resolve
    # to "duplicate of a keep" instead of to the cycle it is.
    orig = {i: dict(v) for i, v in verdicts.items()}
    out = {i: dict(v) for i, v in verdicts.items()}
    for i, v in orig.items():
        if v.get("verdict") != "duplicate_of":
            continue
        seen = {i}
        t = int(v.get("duplicate_of") or 0)
        while t in orig and orig[t].get("verdict") == "duplicate_of" and t not in seen:
            seen.add(t)
            t = int(orig[t].get("duplicate_of") or 0)
        if t not in members or t in seen or t == i or orig.get(t, {}).get("verdict") == "duplicate_of":
            out[i]["verdict"] = "keep"
            out[i]["duplicate_of"] = 0
            out[i]["evidence"] = (v.get("evidence") or "") + " (duplicate target unresolved; kept)"
        else:
            out[i]["duplicate_of"] = t
    return out


def record_group_verdict(cluster: dict, members: list[Item], verdicts: dict[int, dict],
                         umbrella: Item | None, umbrella_fields: dict, *,
                         session_id: str = "", spawned=(), merged=(),
                         extra: dict | None = None, hold: bool = False) -> dict:
    """Write a group triage's verdicts onto the items and the ledger.

    One `backlog_triage` row per member so every existing reader — the
    scorecard, `triaged_ids`, the status pipeline — sees ordinary verdicts,
    plus one `backlog_group_triage` summary keyed on the cluster.
    """
    from scripts.automod import state as S
    cid = str(cluster.get("id") or "")
    member_ids = {m.id for m in members}
    by_id = {m.id: m for m in members}
    verdicts = _resolve_duplicates(verdicts, member_ids)
    fold_ids = [i for i, v in verdicts.items() if v.get("verdict") == "fold"]
    umbrella_missing = bool(fold_ids) and umbrella is None
    if umbrella_missing:
        for i in fold_ids:
            verdicts[i]["verdict"] = "keep"
            verdicts[i]["evidence"] = (verdicts[i].get("evidence") or "") + " (no umbrella on disk; kept)"
        fold_ids = []
    counts = {"duplicates": 0, "retired": 0, "folded": 0, "kept": 0}
    judged: dict[str, str] = {}
    for i, v in verdicts.items():
        item = by_id.get(i)
        if item is None:
            continue
        verdict = str(v.get("verdict") or "keep")
        evidence = str(v.get("evidence") or "").strip()
        judged[str(i)] = verdict
        if verdict == "duplicate_of":
            t = int(v["duplicate_of"])
            refused = record_verdict(item, "stale", f"duplicate of #{t}: {evidence}",
                                     close=True) is None
            update_frontmatter(item.path, {"duplicate_of": t})
            S.append_event({"event": "backlog_triage", "item_id": i, "verdict": "stale",
                            "closed": not refused, "duplicate_of": t, "group_cluster": cid,
                            "group_verdict": verdict, "evidence": evidence[:1000],
                            "session_id": session_id, "spawned": [], "auto": True,
                            **close_refusal_fields(item, refused)}, path=_ledger_or(extra))
            # Still counted: the pair was recorded and `duplicate_of` is on the item,
            # which is what this counter counts. `closed` on the row is the item's
            # state, and a held carrier keeps its run published either way (#4284).
            counts["duplicates"] += 1
        elif verdict in RETIRING:
            refused = record_verdict(item, verdict, evidence, close=True) is None
            S.append_event({"event": "backlog_triage", "item_id": i, "verdict": verdict,
                            "closed": not refused, "group_cluster": cid,
                            "group_verdict": verdict,
                            "evidence": evidence[:1000], "session_id": session_id,
                            "spawned": [], "auto": True,
                            **close_refusal_fields(item, refused)}, path=_ledger_or(extra))
            # A refused retirement is not a retirement: the scorecard's outflow and the
            # `retired` count would otherwise credit a close that never happened (#4284).
            if not refused:
                counts["retired"] += 1
        elif verdict == "fold":
            update_frontmatter(item.path, {"group": umbrella.id},
                               activity=f"folded into umbrella #{umbrella.id} by automod group "
                                        f"triage ({cid}): {evidence}"[:600],
                               add_tags=("grouped",))
            S.append_event({"event": "backlog_triage", "item_id": i, "verdict": FOLDED,
                            "closed": False, "group": umbrella.id, "group_cluster": cid,
                            "group_verdict": verdict, "evidence": evidence[:1000],
                            "session_id": session_id}, path=_ledger_or(extra))
            counts["folded"] += 1
        else:  # keep — still untriaged, on purpose; released from quarantine by the summary
            note_item(i, f"group triage {cid}: distinct from the others; stays in the single-item pool"
                         + (f" — {evidence}" if evidence else ""))
            counts["kept"] += 1
    if umbrella is not None and fold_ids:
        clauses, dropped, raw_clauses, inherited = umbrella_contract(umbrella_fields)
        # The raw list goes down to `record_verdict`; the capped copy stays with the event.
        # The same guard the single-item writer applies (#3988), on the clauses this
        # call is about to record. A guard on one of the two `confirmed_verdicts`
        # writers is no guard at all: an umbrella is a confirmed row like any other, and
        # it is read by both graders under whatever label this line put on it.
        surface, surface_note = demote_mixed_surface(
            "confirmed", str(umbrella_fields.get("surface") or "code"), clauses)
        record_verdict(umbrella, "confirmed", str(umbrella_fields.get("evidence") or ""),
                       check=str(umbrella_fields.get("check") or ""),
                       acceptance=str(umbrella_fields.get("acceptance") or ""),
                       acceptance_clauses=raw_clauses, dropped_clauses=inherited, hold=hold,
                       surface_note=surface_note)
        update_frontmatter(umbrella.path, {"members": sorted(fold_ids)}, add_tags=("umbrella",))
        S.append_event({"event": "backlog_triage", "item_id": umbrella.id, "verdict": "confirmed",
                        "held": bool(hold), "clauses_dropped": len(dropped),
                        "clauses_dropped_text": dropped,
                        "surface": surface,
                        **({"surface_stated": str(umbrella_fields.get("surface") or "code"),
                            "surface_note": surface_note} if surface_note else {}),
                        "check": str(umbrella_fields.get("check") or ""),
                        "evidence": str(umbrella_fields.get("evidence") or "")[:1000],
                        "acceptance": str(umbrella_fields.get("acceptance") or ""),
                        "acceptance_clauses": clauses, **char_drop_field(CLAUSE_CHARS_DROPPED_KEY, sum(clause_char_drops(raw_clauses, clauses).values())), "spawned": [], "closed": False,
                        "umbrella": True, "members": sorted(fold_ids), "group_cluster": cid,
                        "session_id": session_id, "verdict_source": (extra or {}).get("verdict_source", "structured")},
                       path=_ledger_or(extra))
    summary = {"event": "backlog_group_triage", "cluster_id": cid,
               "item_ids": sorted(member_ids), "judged": judged, **counts,
               "umbrella_id": umbrella.id if (umbrella is not None and fold_ids) else None,
               "umbrella_missing": umbrella_missing,
               "spawned": list(spawned), "merged": list(merged), "session_id": session_id,
               **(extra or {})}
    S.append_event(summary, path=_ledger_or(extra))
    return {**counts, "umbrella_id": summary["umbrella_id"], "umbrella_missing": umbrella_missing,
            "judged": judged}


def _ledger_or(extra: dict | None) -> Path:
    from scripts.automod import state as S
    return S.LEDGER_PATH


def unfold_umbrella(umbrella_id: int, reason: str, *, ledger: Path | None = None) -> dict:
    """The human escape hatch: release an umbrella's members back to the
    single pool and clear the umbrella's member list. Recorded, because a
    fold was a judgement and undoing it is one too."""
    from scripts.automod import state as S
    reason = " ".join(str(reason or "").split()).strip()
    if not reason:
        raise ValueError("a reason is required")
    ledger = ledger or LEDGER_DEFAULT()
    umbrella = next((i for i in all_items(None) if i.id == int(umbrella_id)), None)
    if umbrella is None:
        raise ValueError(f"#{umbrella_id} not found")
    released: list[int] = []
    for item in all_items(None):
        if item.group == int(umbrella_id):
            update_frontmatter(item.path, {"group": None},
                               activity=f"released from umbrella #{umbrella_id}: {reason}",
                               remove_tags=("grouped",))
            released.append(item.id)
    update_frontmatter(umbrella.path, {"members": []},
                       activity=f"unfolded ({len(released)} member(s) released): {reason}")
    S.append_event({"event": "backlog_group_unfold", "item_id": int(umbrella_id),
                    "released": released, "reason": reason}, path=ledger)
    return {"umbrella_id": int(umbrella_id), "released": released, "reason": reason}


UNFOLDED_TAG = "unfolded"


def unfold_spent_umbrellas(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS
                           ) -> list[dict]:
    """Unfold every open umbrella whose one unattended attempt is spent, and
    close it. Returns one `{umbrella_id, released, reason}` per umbrella.

    A spent umbrella parked `draft` + `needs-human` and held its members
    with it: `grouped` is expiry-exempt, so 156 members on 2026-09-14 could
    be neither triaged nor expired, and of 68 umbrellas formed 5 had landed.
    Alan's ruling that day: a spent umbrella unfolds and its members expire.
    So the members drop `group`/`grouped` and are otherwise left alone — a
    self-filed one stays quarantined and closes under the self-spawn expiry;
    none re-forms its cluster, because a group triage already judged it
    (`group_triaged_ids`) — and the umbrella closes `done`, tagged `unfolded`,
    text kept. A landed umbrella (the landed marker) is never touched: that
    one is waiting on a person, not spent. `grouped` stays in
    `EXPIRY_EXEMPT_TAGS`, because a member of a still-live umbrella closed by
    expiry would be misattributed by `close_settled_items` when it lands.
    """
    from scripts.automod import state as S
    history = implement_history(ledger)
    outcomes = implement_outcomes(ledger)
    unfinished = items_with_unfinished_rounds(ledger, history=history)
    out: list[dict] = []
    for item in open_items(boards):
        if not is_umbrella(item):
            continue
        verdict, detail = outcomes.get(item.id, ("", ""))
        if verdict != "spent" or item.id in unfinished:
            continue
        fm, _ = _split_frontmatter(item.path.read_text(encoding="utf-8"))
        if fm.get(LANDED_MARKER) or any(fm.get(m) for m in _LEGACY_LANDED_MARKERS):
            continue
        reason = ("its one unattended implement attempt is spent"
                  + (f" ({detail[:200]})" if detail else "")
                  + "; members released to be triaged or expire on their own")
        res = unfold_umbrella(item.id, reason, ledger=ledger)
        set_status(item.id, "done", f"unfolded: {reason}",
                   add_tags=(UNFOLDED_TAG,), remove_tags=(NEEDS_HUMAN_TAG,))
        S.append_event({"event": "backlog_umbrella_unfolded", "item_id": item.id,
                        "released": res["released"], "reason": reason[:400],
                        "auto": True}, path=ledger)
        out.append({"umbrella_id": item.id, "released": res["released"], "reason": reason})
    return out


def retriage_counts(ledger: Path) -> dict[int, int]:
    """How many times each item has been sent back through triage after a spent
    attempt. A `contractless` mark is not one: it voided a verdict no round could
    use, and charging it to `RETRIAGE_CAP` would take the item's second life
    before it had a first."""
    counts: dict[int, int] = {}
    for d in _ledger_events(ledger, "backlog_retriage", merged=True):
        if d.get("kind") == CONTRACTLESS_RETRIAGE_KIND:
            continue
        i = int(d["item_id"])
        counts[i] = counts.get(i, 0) + 1
    return counts


def second_life_owed(item: Item, ledger: Path, *, retriage_enabled: bool = True,
                     counts: dict[int, int] | None = None) -> bool:
    """Whether housekeeping, not a person, handles this item's spend next: an
    umbrella is always unfolded (`unfold_spent_umbrellas`); any other item is
    re-triaged (`retriage_spent_items`) while `retriage_spent` is on and it has
    not had its `RETRIAGE_CAP` re-triages. A deferral still waiting on an open
    blocker is owed too — later, not never.

    The one definition for both readers that must not tell a person "needs
    you" ahead of the loop's own second life: the review-disagreement
    announcement (`autocode._escalate_review_disagreement`) and the
    reconciler's spent park (`desired_statuses`).
    """
    if is_umbrella(item):
        return True
    if not retriage_enabled:
        return False
    counts = retriage_counts(ledger) if counts is None else counts
    return counts.get(int(item.id), 0) < RETRIAGE_CAP


def last_retriage(ledger: Path, item_id: int) -> dict | None:
    """The item's latest `backlog_retriage` row — what its second triage is
    told about the attempt that was refused — or None."""
    found = None
    for d in _ledger_events(ledger, "backlog_retriage"):
        if int(d["item_id"]) == int(item_id):
            found = d
    return found


def _refusal_for_retriage(ledger: Path, item_id: int, round_id: str, detail: str) -> dict:
    """What triage should be told about the attempt that was spent: the
    grader's findings, its last per-clause verdicts, and the clauses it found
    unmet or unsatisfiable on two reviews. Read before the mark is written,
    while these reviews still count."""
    graded = [e for e in review_events_for_item(ledger, item_id) if e.get("ok") and e.get("clauses")]
    last = graded[-1] if graded else {}
    findings = str(last.get("findings") or "")
    if not findings and round_id:
        gate = _last_gate_per_round(ledger).get(round_id) or {}
        findings = str(gate.get("review_findings") or gate.get("review_summary")
                       or gate.get("detail") or "")
    flagged: dict[int, int] = {}
    for ev in graded:
        for c in ev.get("clauses") or []:
            if isinstance(c, dict) and c.get("verdict") in ("unmet", "unsatisfiable"):
                n = int(c.get("clause") or 0)
                if n:
                    flagged[n] = flagged.get(n, 0) + 1
    return {"findings": (findings or detail)[:800],
            "clauses": [{"clause": c.get("clause"), "verdict": c.get("verdict"),
                         "note": str(c.get("note") or "")[:200]}
                        for c in (last.get("clauses") or []) if isinstance(c, dict)],
            "unmet_twice": sorted(n for n, k in flagged.items() if k >= 2)}


def _open_deferral_targets(rows: list[dict], item_id: int, open_ids: set[int]) -> list[int]:
    """The still-open items an item's LAST finished round deferred to.

    The handoff a blocker exists for: a round files it ("Blocks #N"), defers
    its clause to it, and ends. That reads as `spent`, and the second life used
    to follow within one housekeeping tick — so the item was re-triaged on a
    tree that still had the obstacle in it. #1069 (2026-09-18) deferred to
    #1242 at 15:33Z because `app/prompt_surface.py` was outside every round's
    writable set; it was re-triaged at 15:58Z, the triage correctly found that
    path unwritable and wrote a `human-only:` contract citing #1242; #1242
    landed at 17:43Z; and the item sat in `draft`, high priority, its work on a
    kept branch, with nothing left that would ever read it again.

    Waiting costs nothing the loop needs: a live blocker is triaged and
    implemented ahead of everything else, and a blocker that closes any other
    way (stale, rejected, a person) releases the item just the same. The item's
    own id is ignored — two of that day's outcomes deferred to themselves.
    """
    return [i for i in deferral_targets(_last_finished_outcome(rows), item_id) if i in open_ids]



def retriage_spent_items(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS, *,
                         enabled: bool = True) -> list[dict]:
    """Send a spent item back through triage once, with its refusal attached.

    Its one unattended attempt used to end the loop's interest in it: `draft`,
    `needs-human`, and a person sweeping the pile. ~35 items a week went
    there, and of the 67 a human had reopened by 2026-09-14, 42 later landed
    — a second offer lands most of them. The second offer goes through
    TRIAGE rather than straight back to a round, because what failed was
    usually the contract (twelve clauses, one of them unmeetable), and triage
    is the pass that writes contracts. It sees the refused round's findings
    and per-clause verdicts in `<origin>`.

    Eligible: implement outcome `spent`, never re-triaged (`RETRIAGE_CAP`),
    not an umbrella or a member (`unfold_spent_umbrellas` owns those), and not
    mid-round (`items_with_unfinished_rounds`: in flight, landing, observed or
    promoted — a promotion and the landed marker are the settle sweep's or a
    person's, a landed `met` item owing human clauses among them). The item moves to `draft` tagged `re-triage`, drops
    `needs-human` and `review-disagreement`, and a `backlog_retriage` row is
    the mark every history reader starts from. The second spend parks it for
    a human, as before.
    """
    if not enabled:
        return []
    from scripts.automod import state as S
    history = implement_history(ledger)
    outcomes = implement_outcomes(ledger)
    counts = retriage_counts(ledger)
    unfinished = items_with_unfinished_rounds(ledger, history=history)
    last_round = {iid: next((str(r["round_id"]) for r in reversed(rows) if r.get("round_id")), "")
                  for iid, rows in history.items()}
    open_ids = {i.id for i in open_items(None)}
    out: list[dict] = []
    for item in open_items(boards):
        verdict, detail = outcomes.get(item.id, ("", ""))
        if verdict != "spent" or counts.get(item.id, 0) >= RETRIAGE_CAP:
            continue
        if is_umbrella(item) or is_grouped(item):
            continue
        # In flight, landing, observed, or promoted: not over, whatever
        # `spent` says.
        if item.id in unfinished:
            continue
        fm, _ = _split_frontmatter(item.path.read_text(encoding="utf-8"))
        if fm.get(LANDED_MARKER) or any(fm.get(m) for m in _LEGACY_LANDED_MARKERS):
            continue
        # Deferred to an item that is still open: wait for it. The second
        # triage judges the tree as it stands, and until the blocker lands the
        # tree still has the obstacle in it (see `_open_deferral_targets`).
        if _open_deferral_targets(history.get(item.id) or [], item.id, open_ids):
            continue
        rid = last_round.get(item.id, "")
        refusal = _refusal_for_retriage(ledger, item.id, rid, detail)
        why = ("its implement attempt was spent" + (f" in round {rid}" if rid else "")
               + "; sent back through triage once, with the refusal, for a contract a round "
                 "can meet or a retirement")
        tag_item(item.id, add=(RETRIAGE_TAG,), remove=(NEEDS_HUMAN_TAG, "review-disagreement"))
        # The old contract comes off the item: `acceptance_clauses_of` prefers
        # front matter, so a second triage that confirms in prose alone would
        # otherwise hand the next round the contract that was just refused.
        # It stays on the ledger row, and in the item's triage section.
        update_frontmatter(item.path, {"acceptance_clauses": None, "human_clauses": None,
                                       AMENDMENTS_KEY: None})
        if item.status != TRIAGE_POOL_STATUS:
            set_status(item.id, TRIAGE_POOL_STATUS, why)
        note_item(item.id, why)
        # The key by NAME, not a literal: `Gate.contract_void_mark` is the reader, and
        # a writer that spells the string while the reader spells a constant is the
        # shape that let this key sit written-and-unread for a whole round (#4483).
        S.append_event({"event": "backlog_retriage", "item_id": item.id, "round_id": rid,
                        "outcome_detail": detail[:600],
                        RETRIAGE_PREVIOUS_CLAUSES_KEY:
                            list(fm.get("acceptance_clauses") or []),
                        **refusal}, path=ledger)
        out.append({"item_id": item.id, "round_id": rid, "reason": why})
    return out


def summarize(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS) -> dict:
    seen = triaged_ids(ledger)
    counts: dict[str, int] = {}
    for verdict in seen.values():
        counts[verdict] = counts.get(verdict, 0) + 1
    items = open_items(boards)
    total_open = len(items)
    return {
        "boards": list(boards) if boards else "all",
        "open_items": total_open,
        "triaged": len(seen),
        "untriaged": max(0, total_open - sum(1 for i in items if i.id in seen)),
        "verdicts": counts,
        "retired": sum(counts.get(v, 0) for v in RETIRING),
        "confirmed": counts.get("confirmed", 0),
    }


def board_flow(boards: tuple[str, ...] | None = DEFAULT_BOARDS, *,
               backlog_dir: Path | None = None, items: list[Item] | None = None,
               now: float | None = None) -> dict:
    """Items created and closed in the last 24 h and 7 d: `{"24h": {created,
    closed, net}, "7d": {...}}`. Board files only, no ledger — cheap enough
    for the scorecard to call on its own.

    Inflow is `created`. Outflow is `completed`, else `updated`, on a closed
    item; both are stamped by the writer that closed it, so a file untouched
    for a week cannot have closed inside the week and is skipped on mtime
    without being parsed.

    Each stamp is read in the clock it was written in. Since #1517 every writer
    stamps naive UTC (`app/backlog_move.now_stamp()`), so `created` and a
    `completed`-less `updated` are UTC from `LOCAL_STAMP_CUTOVER`; below the cut-off
    they are the machine's local time, because the surfaces that wrote them — the MCP
    store, the Mission Control router, this module's own `new_item` — stamped the box
    clock. `completed` is UTC on both sides of the cut-off: only this module and the
    shared recorder ever wrote it. Before 2026-09-14 all three were read as UTC, which
    on this box put every creation seven hours before every close — the 24-hour net
    compared two different days; from 2026-09-14 to #1517 `created` was read local for
    every row including a UTC one, which put each new creation seven hours in the
    future and outside the net it belonged in. Both halves are why this is a cut-off
    and not a switch.
    """
    now = time.time() if now is None else now
    everything = items if items is not None else all_items(boards, backlog_dir=backlog_dir)
    widest = now - 7 * 86400
    created_ts = [t for t in (_iso_ts(i.created, legacy_local=True) for i in everything)
                  if t is not None]
    closed_ts: list[float] = []
    for i in everything:
        if i.status in OPEN_STATUSES:
            continue
        try:
            if i.path.stat().st_mtime < widest:
                continue
            fm, _ = _split_frontmatter(i.path.read_text(encoding="utf-8"))
        except OSError:
            continue
        if fm.get("completed"):
            t = _iso_ts(fm.get("completed"))
        else:
            t = _iso_ts(fm.get("updated"), legacy_local=True)
        if t is not None:
            closed_ts.append(t)

    def _window(seconds: float) -> dict:
        since = now - seconds
        created = sum(1 for t in created_ts if since <= t <= now)
        closed = sum(1 for t in closed_ts if since <= t <= now)
        return {"created": created, "closed": closed, "net": created - closed}

    return {"24h": _window(86400), "7d": _window(7 * 86400)}


def board_health(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS, *,
                 backlog_dir: Path | None = None, now: float | None = None,
                 floor: int = IMPLEMENT_POOL_FLOOR) -> dict:
    """What the board is made of and which way it is moving. One definition
    for three readers: the dashboard's backlog panel, the scorecard's net-flow
    row and the board steward's prompt.

    The raw status count hides the thing that matters. On 2026-09-13 the board
    read 480 `draft`, of which 139 were members folded under an umbrella
    already in `up_next`, 93 quarantined self-spawns and 32 waiting on a
    person — 200 were actually triageable. And `up_next` 88 was 42 ready.

    `draft` is a partition, each item counted once, by precedence: grouped >
    needs-human > held > triaged > quarantined > pool. `held` is a confirmation
    waiting for room in the implement pool (see `held_confirmations`).

    Cost, so it is not re-derived: it walks every item file and asks the ledger
    many filtered questions, all answered from one decode since #1204
    (`scripts.automod.state.ledger_rows`). 5.63 s standalone measured
    2026-09-17 over 1,141 item files before that work; 0.40 s after. Never call
    it per item — the walk is per board, and the dashboard reaches it once a
    minute at `_SCORECARD_TTL_S`.
    """
    now = time.time() if now is None else now
    everything = all_items(boards, backlog_dir=backlog_dir)
    items = [i for i in everything if i.status in OPEN_STATUSES]
    seen = triaged_ids(ledger)
    released = released_ids(ledger)
    live = live_blockers(ledger, boards, items=items, backlog_dir=backlog_dir)
    held = held_confirmations(ledger)
    outcomes = implement_outcomes(ledger)
    # Merged with the rotations because `outcomes` is: `.up_next.never_attempted`
    # would otherwise contradict the outcomes table for the same item the moment its
    # only `backlog_implement` row folded, and a board figure that moves across a
    # fold is what makes the retention sweep's neutrality proof refuse the fold
    # (#3612 — the live fold of 2,950 rows diffs to nothing today, this is the arm
    # of it that was only true by accident).
    attempted = {int(d["item_id"]) for d in
                 _ledger_events(ledger, "backlog_implement", merged=True)}

    open_counts: dict[str, int] = {}
    for i in items:
        open_counts[i.status] = open_counts.get(i.status, 0) + 1

    draft = {"pool": 0, "quarantined": 0, "grouped": 0, "needs_human": 0, "held": 0,
             "parked": 0, "triaged": 0}
    for i in items:
        if i.status != TRIAGE_POOL_STATUS:
            continue
        if is_grouped(i):
            draft["grouped"] += 1
        elif NEEDS_HUMAN_TAG in i.tags:
            draft["needs_human"] += 1
        elif i.id in held:
            draft["held"] += 1
        elif is_parked(i):
            draft["parked"] += 1
        elif i.id in seen:
            draft["triaged"] += 1
        elif is_quarantined(i, released=released, live=live):
            draft["quarantined"] += 1
        else:
            draft["pool"] += 1
    draft["total"] = sum(draft.values())

    # The sweep's coverage: how much of the open board it has read and how
    # it ranked what lives. `unswept` should drain to 0 while a sweep is on.
    sweepable = sweep_pool(ledger, boards, items=items)
    worth = {w: 0 for w in WORTH_LEVELS}
    for i in items:
        if i.worth in worth:
            worth[i.worth] += 1
    sweep = {"unswept": len(sweepable), "swept": sum(1 for i in items if is_swept(i)),
             "parked": sum(1 for i in items if is_parked(i)), "worth": worth}

    up = [i for i in items if i.status == IMPLEMENT_POOL_STATUS]
    ready = ready_confirmed(ledger, boards, items=up, outcomes=outcomes)
    umbrellas = sum(1 for i in up if is_umbrella(i))
    up_next = {"total": len(up), "umbrellas": umbrellas, "singles": len(up) - umbrellas,
               "never_attempted": sum(1 for i in up if i.id not in attempted),
               "ready": len(ready), "unready": len(up) - len(ready)}

    # #1210: `draft.needs_human` was the only figure on the board speaking for
    # "a person owes this", and it could only see drafts. A landed-met item now
    # closes carrying the tag, so the closed side needs its own count — without
    # it the steward sees the needs-human number fall while the work a person
    # owes has not moved at all.
    closed_needs_human = sum(1 for i in everything
                             if i.status in CLOSED_STATUSES and NEEDS_HUMAN_TAG in i.tags)

    # 2026-09-27: what items still owe goes on their `owed` list (the tag is
    # retired as a destination), settled by the owed-check job. `outside` is
    # the one list Alan reads: what only his hands can do.
    try:
        from scripts.automod import owed as O
        # `stranded_cap=None`: this is a COUNT for the board, not a claim, and the
        # per-run bound on derived-only items (#2055) is a claim rule. With the
        # default here the number would silently mean "what one owed-check run
        # could take" while the row above it still says `owed`, and 454 stranded
        # items would read as 5.
        owing = O.owing_items(boards, due_only=False, backlog_dir=backlog_dir, stranded_cap=None)
        owed = {"items": len(owing), "entries": sum(len(o.entries) for o in owing),
                "due": sum(len(o.due) for o in owing), "outside": O.outside_list(boards, backlog_dir=backlog_dir),
                # #3017: a ruled-but-unexecuted hand-run, beside `outside` and on
                # the same readout. `outside` is a ruling anyone may answer; this
                # is a command whose own receipt says it has not been run, so an
                # attended session sees the pending write without the owed-check
                # job deciding it — which is how eight carriers closed with the
                # apply still unrun.
                "hand_runs": O.hand_runs(boards, backlog_dir=backlog_dir)}
    except Exception as exc:  # noqa: BLE001 — a count is never the board's shape
        logger.warning("owed counts failed: %s", exc)
        owed = None

    pool = implement_pool_bound(ledger, floor=floor, now=now)
    # #904: what the queue decisions produced — promotions joined to their
    # source event and terminal state, per-day counts, retire-then-reopen.
    # The summary only; `round board-decisions` has the per-item listing. A
    # failure costs this key, never the rest of the board's shape.
    try:
        from scripts.automod import board_decisions as BD
        decisions = BD.summary(BD.board_decisions(ledger, items=everything, now=now))
    except Exception as exc:  # noqa: BLE001
        logger.warning("board_decisions failed: %s", exc)
        decisions = None
    return {
        "open": open_counts,
        "draft": draft,
        "closed_needs_human": closed_needs_human,
        "owed": owed,
        "up_next": up_next,
        "flow": board_flow(boards, items=everything, now=now),
        "self_spawned_open": sum(1 for i in items if is_loop_spawned(i)),
        # Open blockers whose blocked item is still open, and how many of
        # those no triage has judged yet — the second should drain to 0.
        "live_blockers": {"open": len(live),
                          "untriaged": sum(1 for b in live if b not in seen)},
        "landed_items_7d": pool["landed_items_7d"],
        "implement_pool": {"ready": len(ready), "bound": pool["bound"], "floor": pool["floor"]},
        "sweep": sweep,
        "decisions": decisions,
    }


# ── The sweep: every open item read once, retired or ranked ─────────────────
#
# Single triage judges one item per 90-turn session and confirms 73% of what
# it reads; the implement loop lands about ten items a day. On 2026-09-15 that
# left 156 confirmed items queued, 82 quarantined drafts nothing had ever read
# (27 of them due to expire unread within a day), 158 members folded under
# umbrellas that land one time in five, and a board of 560. The sweep is the
# gear change: a batch of `sweep_batch` items per turn, quarantine lifted,
# nothing filed and nothing appended, each item either retired (`stale`,
# `already_done`, `duplicate_of`) or kept with a rank. The rank is what the
# rest of the loop then orders on (`rank_key`), and `parked` (a `low` draft)
# is the exit that replaced expiry: read by someone, still open, out of the
# pools, never closed for being old.

SWEEP_VERDICTS = ("keep", "duplicate_of") + tuple(sorted(RETIRING))
# Bounded grammar (#2444): `items[].evidence` at SWEEP_EVIDENCE_MAX (900), above the
# [:600] the sweep verdict reader applies, so a degenerate sweep completion is recorded
# as a divergence at a token count rather than advice to raise
# `harness.finalizer.max_tokens` (8192). This is the schema whose `evidence` is written
# twice over (#2287), so its cap is sized from the reader's slice.
SWEEP_SCHEMA: dict = {
    "type": "object",
    "title": "backlog_sweep_verdict",
    "properties": {
        "items": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "item_id": {"type": "integer"},
                "verdict": {"type": "string", "enum": list(SWEEP_VERDICTS)},
                "duplicate_of": {"type": "integer",
                                 "description": "The surviving open item's id; 0 unless verdict is duplicate_of."},
                "worth": {"type": "string", "enum": list(WORTH_LEVELS)},
                "size": {"type": "string", "enum": list(SIZE_LEVELS)},
                "evidence": {"type": "string", "maxLength": SWEEP_EVIDENCE_MAX,
                             "description": "One sentence: the path, commit or check that decides it."},
            },
            "required": ["item_id", "verdict", "duplicate_of", "worth", "size", "evidence"],
            "additionalProperties": False,
        }, "description": "One entry per item in the batch, every item listed."},
    },
    "required": ["items"],
    "additionalProperties": False,
}
SWEEP_POOL_STATUSES = (TRIAGE_POOL_STATUS, IMPLEMENT_POOL_STATUS)


# ---------------------------------------------------------------------------
# The red tree heals itself (2026-09-24)
#
# A `tests` failure that reproduces at the round's base is not the round's, and
# since 2026-09-24 the rung PASSES on it (`gate.rung_tests`). Passing alone
# would leave the tree red forever — nothing in the loop fixed a red tree, it
# only refused to land on one, and episodes lasted up to 59 h. So the gate also
# files the breakage as ONE `high`, pre-confirmed item tagged `red-tree`, which
# `select_confirmed` takes next, and closes it itself on the first full green
# run at a base that descends from the one it was filed at (most red trees are
# healed by a hand commit, and a `high` item left open would spend a round
# proving nothing).
#
# `red-tree` is deliberately not a `spawned-by-*` tag: expiry and the write-time
# merge rule must leave it alone, and it is not quarantined.
# ---------------------------------------------------------------------------

RED_TREE_TAG = "red-tree"
RED_TREE_BOARD = DEFAULT_BOARD
# A red-tree item closed this recently whose node set covers a new report is
# not refiled: a round cut from a base older than the heal still sees the
# failure, and refiling it would reopen work that is already done.
RED_TREE_COOLDOWN_S = 24 * 3600
# The gate's `-m` expression (gate.TESTS_MARK_EXPR), restated rather than
# imported: this module is loaded by the backend and must not import the gate.
_RED_TREE_MARK_EXPR = "not live_vault and not fault_injection"
_RED_TREE_NO_ESCAPE = ("no test is skipped, xfailed, deleted or marked `live_vault` to get "
                       "there — the fix makes the named tests pass")


def new_item(name: str, body: str = "", *, priority: str = DEFAULT_PRIORITY,
             tags: list[str] | tuple[str, ...] = (), status: str = "draft",
             board: str = RED_TREE_BOARD, backlog_dir: Path | None = None) -> Item:
    """Create a backlog item file and return it loaded — the Python writer this
    module never had.

    Front matter mirrors `app/routers/backlog.py::backlog_task_create` (the OKF
    `type`, `segment`, `position = id * 1000`, and `created` on the store's one
    clock — `app/backlog_move.now_stamp()`, naive UTC, since #1517), and the id is
    `max + 1` on disk, allocated and created under `id_allocation_lock`, so no
    other creator can take the same id between the scan and the create.
    """
    root = backlog_dir or BACKLOG_DIR
    ensure_board_dir(root, "new_item")   # creates it, or refuses: see the section below
    if status not in PIPELINE_STATUSES:
        raise ValueError(f"unknown status {status!r}")
    board = check_board(board)  # app/backlog_boards.py: raises on a board off the list
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:50] or "item"
    from app.backlog_write import id_allocation_lock, next_backlog_id
    # The scan and the create are one critical section shared with the other two
    # creators (`app/backlog_write.id_allocation_lock`). `O_EXCL` below never was
    # that: it excludes `<id>-<slug>.md`, so two different names at one id both
    # got through. It stays as the guard against a writer that takes no lock.
    with id_allocation_lock(root):
        item_id = next_backlog_id(root)
        # The same clock the closers in this module have always written
        # (#1517): an item filed here used to be born in the machine's local
        # zone and closed in UTC, so the pair disagreed by seven hours.
        now = now_stamp()
        fm = {"type": "backlog", "segment": "backlog", "status": status,
              "priority": _level(priority, PRIORITY_LEVELS) or DEFAULT_PRIORITY,
              "board": board, "blocked": False, "assigned": False,
              "position": item_id * 1000, "created": now, "updated": now}
        # The shared rule, not `if tags:` (#1901). #1804 fixed the MCP and HTTP create
        # paths and closed believing those were all of them; this was the third, and
        # every item the loop filed here with no tags named — the red-tree reports and
        # the owed-entry follow-ups — was born with no `tags` key at all, which is the
        # first of the three shapes `scripts/vault/segment_scan.py` counts as missing.
        # `new_task_tags` is the same function both other writers call: the caller's
        # tags win verbatim (normalised), and only an empty answer takes the default.
        fm["tags"] = new_task_tags(tags)
        text = (f"---\n{yaml.dump(fm, default_flow_style=False, allow_unicode=True, sort_keys=False)}"
                f"---\n# {name}" + (f"\n\n{body.strip()}\n" if body.strip() else "\n"))
        path = root / f"{item_id}-{slug}.md"
        with open(path, "x", encoding="utf-8") as f:
            f.write(text)
    item = load_item(path)
    if item is None:  # pragma: no cover — we just wrote it
        raise RuntimeError(f"new_item could not read back {path}")
    return item


# ── #4230: a runtime-data-root head that ASSERTS the loop may not run it is a guard ──
#
# Appended at the END of the module, and that placement is load-bearing, not laziness.
# Prose in this repo cites `scripts/automod/backlog.py:1439` (`WITNESS_ARTIFACT_DIR`)
# and `:1463` (`WITNESS_MAX_BYTES`) by ABSOLUTE line number, and
# `tests/test_architecture_coverage_doc_claims.py` plus
# `tests/test_skill_stranded_ruled_sets.py` grade those cites against the file as it
# stands: five of their nodes went red when this rule first went in beside
# `is_human_only`, 900 lines above them, over a diff that changed nothing about the
# witness constants — every line below the insertion had simply moved. A helper this
# module gains belongs below the cited block unless the round also re-points the cites.

#: The marker's own assertion that NO round, agent or scheduled run may be the thing
#: that performs the act it names (#4230). The runtime data root is not a DENIAL rail
#: (#3027) — which is a finding about rails, and silent about a round's CAPABILITY:
#: `worktree.py::HOME_LINK_SKIP` keeps the account's data root out of every round
#: tree and `round_data_root()` gives each rung that executes candidate code its own
#: sandboxed `home/lloyd-data`, so the witness a live-root mutation asks for is one no
#: round can author. Both halves are required; the path alone keeps #3027's verdict,
#: which is why a contract that merely EMITS under the root, or names it anywhere
#: outside the marker head, still answers False.
#:
#: The two shapes here are the live rows' own spellings, not one row's: `so no round
#: may run it` (#3320), `so no round or autonomy task can perform it` (#3656), `no
#: round may delete them` (#3109), `no round may boot a second time` (#3852), and a
#: rail's text FORBIDDING a tier `to any agent or scheduled run` (#4009, #4008).
#: Deliberately unmatched, and that is #3027's accepted false-False direction rather
#: than an oversight: `no round-landable diff exists` and `no round's diff can
#: satisfy` describe the ABSENCE of a diff, and a hyphen or apostrophe is where both
#: branches die; `No automod round may run the write` (#2765) keeps `automod` for its
#: subject, which this does not rewrite into `round`; `a session permitted to write,
#: outside a rebuild freeze` (#2757) names who MAY, never who may not; and a bare
#: modal with no perform verb (`which no round may touch`, `no round can write it`) is
#: unclaimed here, so it lands on rung 0 or owed-check instead of parking a clause a
#: round could in fact have done.
_NO_ROUND_MAY_PERFORM = re.compile(
    r"\bno\s+round(?:\s+or\s+autonomy\s+task)?\s+"
    r"(?:may|can|could|must|will|shall)\s+(?:\w+ly\s+)?"
    r"(?:run|runs|perform|performs|execute|executes|do|does|delete|deletes|unlink|unlinks"
    r"|remove|removes|boot|boots|start|starts|attempt|attempts|apply|applies|write|writes"
    r"|touch|touches|merge|merges|satisfy|satisfies)\b"
    r"|\b(?:forbid|forbids|forbade|forbidding|prohibit|prohibits|prohibited|prohibiting)\b"
    r"[^.\n]{0,60}\b(?:agent|agents|round|scheduled\s+run|autonomy\s+task)\b")


def _asserts_no_round_can_perform(acceptance) -> bool:
    """Does the marker's value assert that no round/agent/scheduled run may do it?

    Read from the marker onwards in the acceptance's own casing lowered, so a
    `Done when …` tail can carry the assertion. That is not looseness for its own
    sake: #4009's assertion lives one clause from its head's first `.` separator, so a
    head-segment-only read answers False on the very row that motivated this — the
    text BEFORE the marker is still never read, because it is the contract, not the
    marker (#1698)."""
    text = str(acceptance or "")
    low = text.lower()
    i = low.find(HUMAN_ONLY_PREFIX)
    if i < 0:
        return False
    return bool(_NO_ROUND_MAY_PERFORM.search(low[i:]))


def _runtime_root_assertion_holds(acceptance) -> bool:
    """Is this marker a runtime-data-root head AND an assertion that the loop may not run it?

    The last clause of `_names_a_guard`, reached only when nothing ABOVE it matched.
    The root half is HEAD-scoped by construction — it re-reads `_head_text`, never the
    400-char widen #1909 added for a head with no path in it — so a contract that
    names the root only in its tail keeps #1909's accepted answer. The harm this
    closes is #4009's: marker present, head naming
    `~/lloyd-data/_pipeline/vault-derived/kg.sqlite`, value carrying `forbid the
    SUFFIX tier to any agent or scheduled run`, and `is_human_only` answering False —
    so `select_confirmed`, `human_only_ids`, `record_verdict`'s parking, the steward's
    render and autotriage's hold-on all read one contract as landable and spent its
    two unattended attempts on 2026-11-09 in two `not_met` rounds, the first of which
    wrote back that the item needed "a non-executable-clause check on the dispatch
    side". That is what this is: the dispatch-side check, keyed on what the row ASSERTS
    about its own executability rather than on the path or on a hands-word."""
    head = _head_text(str(acceptance or ""))
    toks = [re.sub(r":\d[\d\-,:]*$", "", t.strip("`'\"()[],;:")).rstrip(".")
            for t in _PATH_TOKEN.findall(head)]
    if not any(t and _under_runtime_data_root(t.lower()) for t in toks):
        return False
    return _asserts_no_round_can_perform(acceptance)


# ---------------------------------------------------------------------------
# Writing the board safely: the live board is the human's, not the suite's.
#
# `BACKLOG_DIR` binds `vault_root() / "backlog"` at import, and `vault_root()` is
# `Path.home() / "obsidian"` unless overridden. Inside an automod round `$HOME` is
# the round home and its `obsidian` is a symlink into the house vault —
# `worktree.py::HOME_LINK_SKIP` skips `lloyd` and `lloyd-data`, not `obsidian` — so
# a test that reaches `new_item` with no `backlog_dir=` files a real item on Alan's
# board. Item #4487 is one: 6 KB, `status: done`, its title and both of its owed
# rows verbatim fixture strings from `tests/test_owed_check.py`, written with no
# ledger row for the loop that wrote it, and it cost a sweep pass and a triage turn
# to learn it was never a request. `tests/conftest.py::_isolate_automod_backlog`
# moves the default to scratch for every test; this is the backstop for a test that
# points it back. The two helpers live here, at the end of the module, because prose
# elsewhere cites lines above by absolute number — the rule
# `tests/test_backlog_unattended.py::test_the_runtime_root_exception_is_documented_and_sits_below_the_cited_lines`
# enforces for anything this module gains. (#4488)
# ---------------------------------------------------------------------------

#: The board as the account's human sees it. `PRODUCTION_VAULT` is
#: `ACCOUNT_HOME / "obsidian"` — the passwd entry, not `$HOME`, which a round
#: rebinds — which is exactly why a round's `$HOME/obsidian` resolves ONTO this
#: directory rather than beside it.
PRODUCTION_BOARD_DIR = PRODUCTION_VAULT / "backlog"


class LiveBoardWriteRefused(RuntimeError):
    """A board writer was handed the house vault's board from inside a pytest run.

    Not a condition to catch. It is the sound of a test about to do what #4487 did:
    file an item whose title is a fixture string, which nothing downstream can tell
    apart from a request.
    """


def refuse_live_board_write(root: Path | str, writer: str) -> None:
    """Refuse a board write aimed at the house vault, but only inside a test (#4488).

    The conftest rebind already points every test at a scratch directory, so this
    line is reached only by a test that undid it — an explicit `backlog_dir=` at the
    house, or its own `monkeypatch` of `BACKLOG_DIR`. That is the one write which
    must never create a file, because a sweep reads a fixture-titled file as a real
    proposal: #4487 was swept, parked as `worth=low`, triaged, and closed `stale`.

    Gated on `PYTEST_CURRENT_TEST` and on nothing else, because four production
    callers write the live board on purpose and must keep doing so unchanged:
    red-tree filing in this module, `scripts/automod/owed.py`'s follow-ups,
    `scripts/maintenance/code_rules_census.py`, `scripts/step_conformance.py`. The
    flag is set by pytest per test and by nothing else, and
    `scripts/automod/vault_guards.py` strips `PYTEST_*` from a gate's children, so a
    gate's own run is not the guarded case either. The idiom is `app/qmd_health.py`'s
    and `scripts/service_health_check.py`'s.
    """
    import os
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return
    try:
        here, house = Path(root).resolve(), PRODUCTION_BOARD_DIR.resolve()
    except OSError:      # an unreadable root is not recognisably the house board
        return
    if here != house and house not in here.parents:
        return
    raise LiveBoardWriteRefused(
        f"{writer}: refusing to write into the live vault board {root} while pytest is "
        f"running ({os.environ['PYTEST_CURRENT_TEST']}) — that is the human's board, and "
        f"an item filed there by a test is indistinguishable from a request (#4487, whose "
        f"debris is still on it). Pass `backlog_dir=` under `tmp_path`: the suite already "
        f"rebinds `scripts.automod.backlog.BACKLOG_DIR` to a scratch directory.")


def ensure_board_dir(root: Path, writer: str) -> Path:
    """Create `root`, or refuse: `refuse_live_board_write`, then `mkdir`."""
    refuse_live_board_write(root, writer)
    root.mkdir(parents=True, exist_ok=True)
    return root


# ---------------------------------------------------------------------------
# A status pass may answer only from the store that belongs to the board it writes (#4471)
#
# Sits here, below the #4488 helpers, for the reason they give: prose in this repo cites
# lines of this file by ABSOLUTE number (`backlog.py:1426`/`:1450`, and down to `:8268`/
# `:8280` in `scripts/groundskeeper/retention-sweep.py`), and an insertion above them
# reddens citation-liveness nodes over a diff that never touched what they name. Both call
# sites below are therefore folded into an existing condition instead of adding a line.
# ---------------------------------------------------------------------------

#: The promotion store that belongs to the house vault: `state.STATE_DIR`'s own default
#: expression with the vault's home in place of `Path.home()`. The two halves of a status
#: pass are normally derived from ONE root — `vault_root()` from `$HOME`, and the store from
#: `$HOME` when nothing redirects it — and that derivation is what a pass can actually check,
#: because `$HOME` itself cannot: under a gate or a canary `$HOME` is the round's symlink
#: farm whose `obsidian` is a LINK ONTO `PRODUCTION_VAULT` (`worktree.py:65 HOME_LINK_SKIP`
#: links `obsidian` and skips only `lloyd`/`lloyd-data`), while `LLOYD_AUTOMOD_STATE` names a
#: scratch dir beside it (`gate.py::_child_env`, `canary_config.py::canary_env`,
#: `gate.py::_pickup_env`). So the pass's board half is the human's board and its store half
#: has never seen a verdict — which is #4471, and not a hypothesis: re-measured at this
#: round's start over the live board, the gate shape (an empty `promotions.jsonl`, no
#: `promotions-archive-*.jsonl.gz` beside it) parks ALL 162 items the table answers, against
#: 1 of 171 over the live store.
PRODUCTION_STORE_DIR = PRODUCTION_VAULT.parent / ".local" / "state" / "lloyd-automod"


def status_pass_store_mismatch(ledger: Path | str,
                               board_dir: Path | str | None = None) -> str:
    """`''` when this status pass may form opinions, or the reason it must not (#4471).

    The one condition refused: the board the pass would write IS the account's board, and the
    store it is reading is not the store belonging to that board. Both halves matter, and
    neither alone is the guard.

    * The board half is what keeps this from being a blanket abstention. A scratch board —
      every node in `tests/test_board_steward_status_abstention.py`,
      `tests/test_backlog_unattended.py` and the rest, whose `BACKLOG_DIR` the conftest
      rebind moves to a scratch directory — answers on any store the caller names, so a
      redirected `LLOYD_AUTOMOD_STATE` (which conftest and every gate child sets) is not by
      itself a refusal. Nor is a row count: this refuses a store holding thousands of rows
      exactly as fast as an empty one, and pins that arm in
      `tests/test_board_steward_status_abstention.py::test_the_refusal_keys_on_the_store_and_not_on_its_rows`.
      Keying it on emptiness instead would break the two nodes that exist to pin a fresh
      install answering at all (`test_a_store_with_no_ledger_at_all_still_answers`,
      `test_an_empty_decode_parks_nothing`), which is what #4471 clause 2 rules out.
    * The store half is what keeps the guard off a healthy pass. Comparison is by resolved
      path, so the round's linked vault counts as the house board — the same reason
      `app/data_root.py::is_production_vault` realpaths both sides, and the reason an
      unredirected pass reading `$HOME/.local/state/lloyd-automod/promotions.jsonl` answers
      even though a round's `$HOME` is nowhere in that comparison. The store must be that
      store's DIRECTORY, not merely some file under it: a pass that parks the board has to
      book its `status_moved` rows where the next healthy reader will look for them, and a
      sibling or nested file is not that place.

    What this is NOT. It is not #4412's half-fold guard, which stays where it is inside
    `desired_statuses` and answers a different question (a store with a rotation that decodes
    NOTHING has failed to read); neither arm subsumes the other, because a `gate-state` store
    has no rotation beside it and so walks past the #4412 guard by construction. And it is not
    gate isolation: the deeper ask — redirect the VAULT root into the round's scratch too, so
    a gate subprocess cannot write the live board at all — is owed on #4471 as a ruling, not
    taken here.

    The abstention writes nothing, so it leaves no row behind by design, and the audit surface
    is the house store rather than a log line: #4471's owed 7-day check is exactly "no vault
    park activity line whose timestamp has no matching `up_next → draft` `status_moved` row in
    the live ledger", which held 600-to-1 wrong over the window `2026-11-21T04:25:07Z`→`14:45Z`
    — 600 park lines over 158 items, all 158 of them carrying a `confirmed` triage row in the
    merged corpus, against exactly 1 `up_next → draft` row in the live ledger.
    """
    board = Path(board_dir) if board_dir is not None else BACKLOG_DIR
    try:
        house = PRODUCTION_BOARD_DIR.resolve()
        board_r = Path(board).resolve()
        if board_r != house and house not in board_r.parents:
            return ""                      # a scratch board: the caller owns both halves
        store = Path(ledger).resolve().parent
        paired = PRODUCTION_STORE_DIR.resolve()
    except OSError:                        # unresolvable paths are nobody's house
        return ""
    if store == paired:
        return ""
    return (f"{board} is the account's board, but {ledger} is not the store that belongs to "
            f"it (that store is {PRODUCTION_STORE_DIR}): a status pass reading this store "
            f"would park items on the human's board and book its `status_moved` rows where "
            f"nothing else reads them (#4471)")


# ── Owed-check's follow-ups, and the items that only witness another ─────
#
# At the end of the module on purpose: tests and item bodies cite lines of this
# file by number, and a block inserted above them moves every one.

# The owed-check job (`scripts/automod/owed.py::apply_verdict`) files follow-ups
# through `new_item`, which stamped no tag at all — so they read as a human's
# items: no expiry, absent from the scorecard's spawn gauge. Measured on the
# live board on 2026-11-22, 112 of 160 open items carried "Filed by owed-check
# from #N" in their body and 232 of the 523 items numbered 4000 and up did: the
# largest inflow the loop had was the one nothing counted. The tag carries the
# `spawned-by-` prefix, so expiry and the gauge pick it up by the prefix rule
# below. It is NOT in `quarantine_tags()`, for the reason a review finding is not:
# a follow-up describes the tree after a landing, and single triage is the pass
# that should decide whether it still holds.
OWED_SPAWN_TAG = "spawned-by-owed"

# A "derived" follow-up exists to witness, record or pin a claim an EARLIER item
# already made, rather than to change what Lloyd does. On the same reading, 35 of
# the 112 open owed-filed items matched this pattern, and the share of new items
# worded this way rose from ~4 % (ids 500-750) to ~27 % (ids 4250-4500). Two
# readers: `owed.apply_verdict` does not file one (the debt stays on the parent's
# `owed` list, where `MAX_RECHECKS` bounds it), and scorecard row 19 counts them.
# Precision over recall on purpose: a miss files an item as before; a false hit
# would withhold real engineering work, so the pattern needs the word `witness`,
# or a bookkeeping verb leading a name that cites an item id.
_DERIVED_NAME = re.compile(
    r"\bwitness\b|^(?:record|pin|bind|rule|settle|re-?point|re-?anchor)\b.*#\d{2,5}",
    re.IGNORECASE)


def is_derived_name(name: str) -> bool:
    """True when an item's name says it only witnesses, records or pins an
    earlier item's claim. See `_DERIVED_NAME`."""
    return bool(_DERIVED_NAME.search(str(name or "").strip()))


# Item class (2026-11-22): what kind of work an item is, written at triage and
# read by `select_confirmed`. Imported here, at the foot, because every line
# above is pinned by number from tests and docs and `item_class` imports this
# module lazily; `_IC` is resolved at call time by the one hook above
# (`select_confirmed._key`). The schema gains its two fields in place.
from scripts.automod import item_class as _IC  # noqa: E402

_IC.extend_triage_schema(TRIAGE_VERDICT_SCHEMA)

# ── A sweep does not retire an item whose round is running (2026-11-22) ─────
#
# `sweep_pool` offers `up_next` items as well as drafts — "a confirmed item is
# ranked so the implement order can prefer it, and can still be retired if its
# premise has gone" — and it skipped ids another TRIAGE turn held but not ids an
# IMPLEMENT turn held. A sweep batch takes minutes, so an item could be claimed
# by a round after the batch was chosen, and `record_sweep_verdicts` closed
# whatever the turn retired without asking again. Measured before the change:
# 0 of the 3,126 sweep judgments on the ledger (1,526 batches, 177 of them
# retirements) fell on an item whose latest implement row was `started`, so
# this closes a window nothing had yet walked through. Both halves fail closed
# and neither drops a ranking: a `keep` only writes `worth`/`size` and the
# `swept` tag, which is safe beside a round.
SWEEP_RETIRING_VERDICTS = frozenset(RETIRING) | {"duplicate_of"}


def sweep_verdicts_not_mid_round(verdicts: dict, member_ids, ledger: Path) -> dict[int, dict]:
    """The sweep's verdicts for its own members, minus any RETIREMENT of an item
    that is mid-round right now.

    Mid-round here means something is RUNNING: the item's latest implement row
    is `started`, a gate or a landing of its latest round is live
    (`items_being_gated_or_landed`), or an implement turn in this process holds
    it and has not yet written its `started` row (`implement_claimed_ids`). It
    is deliberately narrower than `items_with_unfinished_rounds`, which also
    holds an item whose round promoted and was never reverted: that state can
    last as long as the item is open, and a verdict dropped here is not
    recorded as judged — the item stays unswept and is offered again — so a
    hold with no end would have the sweep re-read one item in every batch.
    If the set cannot be read, every retirement in the batch is dropped:
    unsure means unfinished.
    """
    members = {int(i) for i in member_ids}
    out = {int(i): dict(v) for i, v in (verdicts or {}).items() if int(i) in members}
    retiring = [i for i, v in out.items()
                if str(v.get("verdict") or "keep") in SWEEP_RETIRING_VERDICTS]
    if not retiring:
        return out
    try:
        history = implement_history(ledger)
        busy = ({iid for iid, rows in history.items()
                 if rows and str(rows[-1].get("phase") or "") == "started"}
                | items_being_gated_or_landed(ledger, history=history)
                | implement_claimed_ids())
    except Exception as exc:  # noqa: BLE001 — unsure means unfinished
        logger.warning("sweep: cannot tell which items are mid-round (%s: %s); no item is "
                    "retired by this batch", type(exc).__name__, exc)
        busy = set(retiring)
    for i in retiring:
        if i in busy:
            logger.warning("sweep: #%d was judged %s while its round is still running; the "
                        "verdict is dropped and the item stays unswept",
                        i, out[i].get("verdict"))
            out.pop(i)
    return out


def group_triage_events(ledger: Path) -> list[dict]:
    """Every `backlog_group_triage` row of the live ledger. A named reader so the
    triage source can hand it to `asyncio.to_thread`: a ledger read after any
    append re-decodes the whole file (0.4 s for 21.6 MB, measured 2026-11-22),
    and that must not happen on the backend's event loop."""
    return _ledger_events(ledger, "backlog_group_triage", require_item=False)

# ── A `swept` tag is a rank only when there is a rank ───────────────────────
#
# `swept` took an item out of the sweep's pool, out of quarantine's release and
# out of expiry (`EXPIRY_EXEMPT_TAGS`) on the tag alone, and two paths could
# put the tag on an item that carried no `worth`:
#
# * **A filer copied it.** `backlog_write_task` takes whatever tags the session
#   passes, and a triage turn filing a follow-up to a swept item has copied its
#   parent's tags. Measured 2026-11-22: 3 of the 4 items that ever carried
#   `swept` with no `worth` have no `backlog_sweep` row at all (#3006, #3175,
#   #4225), and #4225 was open — a self-filed draft, so quarantined; never read
#   by the sweep, so never released; tagged `swept`, so never expired. In no
#   pool, for good.
# * **A `keep` the turn ranked with nothing.** `record_sweep_verdicts` tagged
#   it `swept`, recorded it in `judged` (so `swept_ids` held it for ever) and
#   left it at `rank_key`'s unranked slot. Measured over the whole ledger: 0 of
#   2,949 sweep keeps — the structured finalizer has always filled the field —
#   so this half is closed by construction rather than observed.
#
# Both now mean "not swept yet": the tag alone does not keep an item out of
# `sweep_pool`, and a keep with no worth is not recorded, exactly as an item
# the turn did not list is not (`parse_sweep_verdict`: "a rank the turn never
# wrote is not a rank"). A real sweep row still settles it: `swept_ids` is
# checked separately, so nothing is re-read that the sweep has ruled on.

def has_standing_rank(item: Item) -> bool:
    """Tagged `swept` AND carrying the `worth` the tag promises."""
    return is_swept(item) and bool(item.worth)


def _ranked_only(verdicts: dict[int, dict]) -> dict[int, dict]:
    """Drop a `keep` that names no `worth`: the item stays unswept and is
    offered to the next batch."""
    return {i: v for i, v in verdicts.items()
            if str(v.get("verdict") or "keep") != "keep" or _level(v.get("worth"), WORTH_LEVELS)}


# ── Moved to scripts/automod/red_tree.py; it binds its names back onto this module ──
from scripts.automod import red_tree as _red_tree  # noqa: E402,F401


# ── Moved to scripts/automod/sweep.py; it binds its names back onto this module ──
from scripts.automod import sweep as _sweep  # noqa: E402,F401


# ── Moved to scripts/automod/witness.py; it binds its names back onto this module ──
from scripts.automod import witness as _witness  # noqa: E402,F401


# ---------------------------------------------------------------------------
# The second data root, and the two head-token shapes that hid it (#4683).
#
# These live at the END of the module — below every line this file is cited by — on
# purpose, and that is a measured constraint, not tidiness. Prose in four other files
# names `scripts/automod/backlog.py:1439` (`WITNESS_ARTIFACT_DIR`), `:1463`
# (`WITNESS_MAX_BYTES`) and `:5133` (the `_O.hand_run_pending` read inside
# `_close_settled_items`)
# as ABSOLUTE numbers, and `tests/test_skill_stranded_ruled_sets.py` DERIVES three
# further line numbers from this tree for the ceiling's prose. The first attempt at
# this change put the block at line 1566 — below the two witness constants, so
# `test_the_runtime_root_exception_is_documented_and_sits_below_the_cited_lines` stayed
# green — and the `tests` rung came back with four new reds anyway: 108 lines inserted
# at 1566 moved `:5034` and all three derived witness lines. An insertion here moves
# nothing above it. Module globals resolve at CALL time, so being below the callers is
# safe, the same shape the `witness.py` import above already relies on.
# ---------------------------------------------------------------------------

#: Where an APPLICATION keeps its data on this host, in the two spellings a marker
#: is written with: `~` for a human reader, the absolute path for a script. #4683.
#:
#: Deliberately the two LEAF roots, never `~/.local`: `~/.local/share` and
#: `~/.local/state` are an application's data, while the neighbouring config and
#: cache subtrees ARE rails — `~/.config/qmd/index.yml` and `~/.cache/qmd/` are
#: pinned guards in `tests/test_backlog_unattended.py`, and #4638's `~/.cache/qmd`
#: side copies are the reason that one stays shut. Both spellings are literal for the
#: same reason the repo and vault roots are: the predicate reads what a marker SAYS,
#: and that reading must not depend on which account runs it.
_APP_DATA_ROOTS = ("~/.local/share", "~/.local/state",
                   "/home/alansrobotlab/.local/share", "/home/alansrobotlab/.local/state")


def _under_app_data_root(low: str) -> bool:
    """Whether an already-lowercased path token names an application's data root.

    Equal-to-root counts, as `_under_runtime_data_root` does, so the trailing-slash
    spelling of the root itself is judged and not skipped past.

    #4683 is the measurement: `#4627→#4630→#4637→#4644`, four `backlog_triage` rows
    all `verdict=confirmed` on 2026-11-27, each acceptance opening `human-only:` and
    naming a rename inside `~/.local/share/ai-engineer/bundles/`, each therefore
    skipped by `select_confirmed` and given a `decide` owed entry by `record_verdict`
    — four verdicts on one decision nobody asked for, and the same 14 `mv --` steps
    re-spawned without a file moving. The #3027 direction applies: `DENIED_GLOBS`
    holds no entry for this directory and `check_scope` cannot see an absolute path at
    so much as a byte, so no round diff was ever going to be refused here.

    What the skip does NOT extend to is `_runtime_root_assertion_holds`. That check
    (#4009) parks a contract whose head asserts no round may RUN it, and the clause
    these four rows carried — "(outside repo and vault, so no round can produce this
    diff)" — is precisely the false belief #4683 exists to kill. A round diff cannot
    carry the move; an operational step can, which is what owed-check ruled twice."""
    return any(low == root or low.startswith(root + "/") for root in _APP_DATA_ROOTS)


def _under_judged_data_root(low: str) -> bool:
    """Whether a token sits under a DATA root the guard predicate does not judge.

    `_under_runtime_data_root` or `_under_app_data_root`. Kept as one call so the
    loop in `_names_a_guard` reads as one rule ("this is data, not a rail") rather
    than as two exceptions to remember.

    The RUNTIME root alone keeps its own predicate, and callers outside
    `_names_a_guard` use that one: `worktree.py::HOME_LINK_SKIP` keeps the account's
    data root out of a round's symlink farm and `round_data_root()` gives a round its
    own `home/lloyd-data`, so a clause whose last half is a RUN or an emit over the
    loop's runtime data still belongs under `HUMAN_CLAUSES`/`owed` rather than in the
    acceptance head — and an app-data path is NOT writable by a round either, which is
    why this ruling ends at "not a guard" and not one step further."""
    return _under_runtime_data_root(low) or _under_app_data_root(low)


#: A placeholder SEGMENT inside a path a marker wrote as a pattern:
#: `~/.local/share/ai-engineer/bundles/<video_id>/onscreen.jsonl`. `_PATH_TOKEN`
#: carries no `<` in either character class, so it stops dead at the bracket and hands
#: the NEXT token back bare — `/onscreen.jsonl` — which the absolute branch then calls
#: outside the repo. That is why adding the roots above would have un-parked none of
#: the four rows #4683 measured: their heads all name a placeholder path. A
#: placeholder names a directory the way a real segment does, so it is FILLED with a
#: filler segment before tokenising and the path arrives whole. Every rail below keys
#: on a path's PREFIX, so filling changes no verdict a real segment would have
#: produced. It is filled for the PATHS ONLY: a physical-word scan of the same text
#: must keep the words inside a bracket (`<secret>` is still the word `secret`), so
#: this never touches `_head_text` itself.
_PLACEHOLDER_SEGMENT = re.compile(r"<[^<>\n]{1,40}>")

#: A rename arrow: `mv a -> b`, `mv a → b`. The right-hand side is a TARGET, not a
#: source a rail could refuse, and `_PATH_TOKEN` reads a dotted target as a relative
#: path — `onscreen.jsonl.measured-off` answers `onscreen.jsonl`, and
#: `.measured-off` answers `.measured`, which `spec.classify` calls unlisted and
#: `_names_a_guard` called a guard. That fragment, not the app-data root, is what
#: actually kept #4644 parked: widen the roots and the head with the target in it is
#: still True. Read ONLY in a head that named a path; a head naming no path falls
#: through to the #2219 rule below and takes the least-permissive reading available,
#: where the target is still judged.
_RENAME_ARROW = re.compile(r"\s*(?:->|=>|\u2192|\u21d2)\s*")


def _paths_to_judge(text: str, *, split_arrow: bool = True) -> list[str]:
    """The path tokens a `human-only:` marker really names.

    `_PATH_TOKEN` over the text, with the two readings #4683 corrected: a placeholder
    segment is filled so the path containing it stays whole, and (in a HEAD only —
    `split_arrow`) a rename arrow ends the path portion, because `mv a -> b` renames
    `a` and `b` is where it goes, which no rail owns. A TAIL is read whole: past the
    ` — done when ` terminator the least-permissive reading rules (#2219)."""
    source = _RENAME_ARROW.split(text, 1)[0] if split_arrow else text
    found = [re.sub(r":\d[\d\-,:]*$", "", t.strip("`'\"()[],;:")).rstrip(".")
             for t in _PATH_TOKEN.findall(_PLACEHOLDER_SEGMENT.sub("x", source))]
    return [t for t in found if t]

# --------------------------------------------------------------------------- #
# The clause cap, and what a clause has to keep when it does not fit (#5120).
# --------------------------------------------------------------------------- #

#: The tail a shortened clause has to keep. The triage prompts state the
#: convention (`End each clause with the test file that pins it`), so the file that
#: pins a clause sits at the END of its text, introduced by a dash — and
#: `review.py` downgrades a `met` whose recorded node id is missing to `partial`
#: mechanically, which is the same tail arriving at the grader by the other route.
#: A plain slice therefore removed exactly the half the review rung reads, silently
#: (#5113's clause 3 stored at 600 characters ending `…rather than this r`).
#: A vault-surface clause names a vault path in the same position, so both shapes
#: are what gets kept.
#:
#: The dash is optional, and what makes the rule specific is the ANCHOR: the path
#: has to be at the END of the clause, because that is the only position the
#: convention puts the pointer in. A path mid-sentence is data the clause lists,
#: not the tail it is closed with — so a red-tree node list (`these named nodes
#: must pass: tests/a.py::t1, tests/b.py::t2`) keeps its last node id, which is
#: the run the cap would otherwise take, and nothing earlier is mistaken for it.
CLAUSE_POINTER_RX = re.compile(
    r"\s+[—–-]?\s*"
    r"(?:(?:[~$]?[A-Za-z0-9_.\-]*[/\\])+[A-Za-z0-9_.\-]+|\b[A-Za-z0-9_\-]+)"
    r"\.[A-Za-z]{1,8}"
    r"(?:::[^\s,;]+)?"
    # The closers a clause can be WRAPPED in, not only the ones a sentence ends
    # with: the vault and the triage prose write a pointer as `— (see tests/x.py)`,
    # `— `tests/x.py`` or `— "tests/x.py"`, and a bracket outside this class makes
    # the ANCHOR fail, so the fit drops the path — the exact loss this cap exists
    # to avoid. None of these characters can end a real path on this box. A node
    # pointer (`…::the-node-name)`) already survives by a different route: the
    # node-id group above swallows the `)` into the run it protects.
    r"[.,;:)\]}\"'`»]*\s*$"
)

#: The front matter key that carries the character cuts, named after the count
#: cap's `clauses_dropped`: that field says whole clauses left the contract, this
#: one says a clause that stayed was shortened. It goes on the ITEM, beside the
#: clauses themselves, because that is the row the review rung reads.
CLAUSE_CHARS_DROPPED_KEY = "clause_chars_dropped"

#: The same mark inside one amendment record, for the reason the amendment
#: stores: an over-cap reason is shortened rather than refused, because no grader
#: is graded against it — but a shortened reason is still a shortened text.
REASON_CHARS_DROPPED = "reason_chars_dropped"


def clause_pointer(text) -> str:
    """The trailing pointer of a clause — the file the review rung grades against — or "".

    The dash is optional (a clause may end `… pinned by tests/x.py`), the path may be
    `~/`- or `/`-rooted, relative, or a bare module name, and the suffix is any short
    extension, so a clause ending `5120-research-ledger.jsonl` keeps its tail the
    way `tests/test_vllm_doc_claims.py` does. What it must NOT match is the unfilled template
    the prompts quote: `— tests/<file>.py` carries an angle bracket no path does, and a
    slice is exactly as blind to that instruction as to prose.
    """
    m = CLAUSE_POINTER_RX.search(str(text or ""))
    return m.group(0) if m else ""


def fit_clause(text, max_chars: int = CLAUSE_MAX_CHARS) -> tuple[str, int]:
    """`(stored_text, chars_dropped)`: `text` brought within `max_chars` the way
    the clause contract needs brought — its trailing pointer survives.

    A clause that already fits comes back byte-identical with 0 dropped, so every
    call site that was a no-op slice stays exactly as it was. An over-cap clause
    with no pointer is cut at the same byte as the plain end-slice it replaces
    (same text, same length). The ONE behaviour that changes is the one #5120
    names: where a pointer was there to be found, the same number of characters
    comes off the head instead of off the tail, so the result still ends at the
    cap and still names the test file the review rung grades against.

    `max_chars=0` lifts the cap entirely, which is how an uncapped twin of a
    clause list is obtained so the cut can be measured against it.
    """
    s = str(text or "")
    if not max_chars or len(s) <= max_chars:
        return s, 0
    pointer = clause_pointer(s)
    if pointer and len(pointer) < max_chars:
        # The cut lands inside the head, where `acceptance_text` has already run
        # every space run down to one, so a trailing space here would store a
        # double space in front of the pointer's own. The dropped count is the
        # store's own shortfall, not the cap's, so the mark is the number of
        # characters that really are no longer in the clause.
        stored = s[:max_chars - len(pointer)].rstrip(" ") + pointer
        return stored, len(s) - len(stored)
    return s[:max_chars], len(s) - max_chars


def clause_overflow(idx: int, given: int, limit: int = CLAUSE_MAX_CHARS) -> str:
    """The refusal an over-cap clause amendment gets, at every amendment writer.

    Amending is refused by name rather than sliced because the amendment route
    writes the text a LATER review must ratify: the tail a slice would take is the
    pointer, so the slice did not merely shorten the clause, it made the clause
    ungradeable and recorded nothing. The message carries the three numbers a
    caller needs to fix it — which clause, how long it came in at, what the limit
    is — in the shape `test_an_overlong_verdict_is_capped_and_says_how_much`
    established for the count cap.
    """
    return (f"clause {idx} text is {given} characters, over the CLAUSE_MAX_CHARS limit of "
            f"{limit}; shorten it — keeping its trailing `— tests/<file>.py` (or vault-path) "
            f"pointer — and amend again")


def clause_within_cap(text: str, idx: int) -> str:
    """`text` for an amended clause, or the `clause_overflow` refusal.

    The amend writers refuse rather than fit: an amendment is stored as the text
    the NEXT review ratifies, so a cut here is a clause nobody can grade, and a
    caller that gets a refusal can re-word instead of discovering the loss two
    rounds later. `clean_clauses` fits instead of refusing because it also runs on
    the READ path — a clause already stored whole above the cap must still reach
    the grader naming its file, not raise on the way there.
    """
    if len(text) > CLAUSE_MAX_CHARS:
        raise ValueError(clause_overflow(idx, len(text)))
    return text


def clauses_uncapped(values) -> list[str]:
    """The clause list `clean_clauses` would produce with the character cap
    lifted — the twin the cut is measured against at the store.

    `record_verdict` rebinds its `acceptance_clauses` to this at the cap call, so
    the same list that was capped for storage is still in hand, whole, at the line
    that writes the row: the stored bytes are what a clause became, and this is
    what it was, which is the only pair that says how much was lost."""
    return clean_clauses(values, limit=10_000, max_chars=0)


def char_drop_field(key: str, dropped: int) -> dict:
    """`{key: dropped}` when something was dropped, `{}` when it was not — so a
    caller spreads it into a row and an uncut row keeps no mark."""
    return {key: dropped} if dropped else {}


def clause_char_drops(values, stored) -> dict[int, int]:
    """Characters the cap removed from each stored clause, keyed by 1-based
    position in `stored` — the mark saying a clause was cut, beside the count
    cap's `clauses_dropped`.

    Measured against the SAME list cleaned with the character cap lifted
    (`clauses_uncapped`) and matched by running the same `fit_clause` over that
    uncapped twin, so a numbering strip, a wrapped-clause join, the count cap or
    the post-landing split can renumber the list between the cut and the store
    without losing the mark. A stored clause with no over-cap twin is no cut and
    is not recorded, and a clause the COUNT cap dropped is recorded by
    `clauses_dropped`, not here.
    """
    whole = clauses_uncapped(values)
    drops: dict[int, int] = {}
    for i, t in enumerate(stored or [], 1):
        for w in whole:
            fitted, dropped = fit_clause(w)
            if dropped and fitted == t:
                drops[i] = dropped
                break
    return drops


def store_contract(fm: dict, clauses, uncapped) -> None:
    """Put the graded contract in an item's front matter, and mark the cuts.

    Every clause the character cap shortened gets its lost length in
    `clause_chars_dropped`, keyed by the stored position the review grades, so no
    clause reaches a grader cut with nothing saying so. Keyed by the STORED
    position because a clause the count cap dropped, or a post-landing split, can
    move the rest down the list between the cut and this line — and `clauses`, not
    the caller's raw input, is what a byte of the contract is.
    """
    fm["acceptance_clauses"] = clauses
    drops = clause_char_drops(uncapped, clauses)
    if drops:
        # String keys, on purpose: the ledger row this mark also goes on is JSONL,
        # where a key is ALWAYS a string, while YAML hands an int key back as an
        # int. Normalising here means one spelling for a reader of either file,
        # instead of a grader comparing ints against a string it never matches.
        fm[CLAUSE_CHARS_DROPPED_KEY] = clause_drop_map(drops)


def store_amended_contract(fm: dict, clauses, stored, idx: int, text: str) -> None:
    """Store a just-amended contract, and mark the cut the READ path made on a clause
    this call never touched.

    `amend_clause` therefore reads the stored list twice, once uncapped, because
    three contracts in `~/obsidian/backlog` hold a clause stored whole above the cap
    (at 725, 1082 and 1935 characters): read through `clean_clauses` — the same
    reader `acceptance_clauses_of` hands the review rung — such a clause was fitted
    right there and written back shorter by a call that was asked to amend a
    DIFFERENT clause, with no figure anywhere saying so. The twin is the stored list
    as it came in with this call's new text substituted, so an untouched over-cap
    clause is measured against what it was rather than against its own shortened
    copy. The seeded case (front matter with no clauses, so an empty `stored`) marks
    nothing: the cut there happened at verdict time, and the figure is on that row.
    """
    twin = list(stored) if len(stored) >= idx else []
    if twin:
        twin[idx - 1] = text
    store_contract(fm, clauses, twin)


def umbrella_contract(umbrella_fields: dict) -> tuple[list[str], list[str], list[str], list[str]]:
    """`(capped, dropped_text, raw, inherited)` for an umbrella's folded contract.

    The raw list has to be what reaches `record_verdict`: that writer measures a
    character cut against the list IT is handed, so a caller that caps first and
    passes the result reports a cut of zero — the umbrella's clause loses its tail to
    THIS cap and its row reads as never cut. The capped copy stays with the
    `backlog_triage` event instead, which is the row `acceptance_clauses_of` reads as
    a contract when the item's front matter has none, so the ledger copy keeps the
    count bound it had before this helper existed (#5120 clause 4).
    """
    raw = list(umbrella_fields.get("acceptance_clauses") or ())
    inherited = list(umbrella_fields.get("clauses_dropped_text") or [])
    capped, dropped = cap_new_clauses(raw)
    return capped, inherited + dropped, raw, inherited


def clause_drop_map(drops) -> dict:
    """`drops` in the ONE spelling a character cut is stored under: clause position as a
    STRING key, count as an int.

    `clause_char_drops` keys by int because that is what a loop over `stored` hands it,
    but the mark reaches two media with different key rules — YAML hands an int key back
    as an int, JSONL can only ever hold a string — so a writer that puts the raw map on a
    row leaves a reader of the item file comparing `1` against `"1"` and never matching,
    which is how `red_tree.py`'s merge route shipped an ungradeable mark while its create
    route, going through `store_contract`, did not (#5120 clause 4). Every writer that
    puts the map on a row calls THIS, so a new one cannot choose the other spelling.
    """
    return {str(k): int(v) for k, v in (drops or {}).items()}


# ---------------------------------------------------------------------------
# A `landed: true` whose only support was a landing marker (#5203)
# ---------------------------------------------------------------------------
#: Stamped on a `landed: true` whose ONLY support was a landing process that was
#: alive at the moment the turn reported. The claim stands — an item is not
#: reopened while a land may still be writing its row — but the row now says out
#: loud that nothing in the ledger backs it. Before this the
#: `landing_seen` arm of `reconcile_outcome_landing` returned BEFORE the
#: `round_landing_rows` lookup, so a marker-only green was never even asked the
#: ledger question. And nothing records the failure this covers: a land killed
#: between writing its marker and appending its row leaves no row at all, and
#: `scripts/automod/state.py` leaves the dead marker on disk "for the next
#: writer to overwrite". The stamp makes that state findable;
#: `outcome_landing_reverify` below is what revisits it.
LANDING_UNCONFIRMED = "landing_unconfirmed"

#: The retraction event: one row naming the item, the round, the dead pid and
#: the claim it retracts. A LEDGER row on purpose — `late_vault_landing` keys on
#: an `ok: true` land row and `held_by_head_landing` on an `ok: false` row
#: carrying `held_by`, so a land that wrote NOTHING satisfies neither, and prose
#: in an item body is not countable over `promotions.jsonl`.
LANDING_REVERIFY_EVENT = "landing_reverify"


def _landing_claim_of(row: dict) -> dict:
    """The finalizer's outcome as recorded on a `backlog_implement` row.

    The finalizer NESTS it: `workers/sources/autocode.py:3086` writes
    `"outcome": outcome` and flattens only three siblings beside it
    (`outcome_error`, `outcome_refused`, `outcome_landing_mismatch`). So a live
    green row carries its claim at `outcome.landed` and its demotion text at
    `outcome_landing_mismatch`, and a reader that speaks only the flattened
    spelling finds no claim at all. Both are merged here, nested last so it
    wins on a key the two spellings share (#1527's rule: a reader that agrees
    with one spelling agrees with whatever its fixture happened to use).
    """
    claim = {str(k)[len("outcome_"):]: v for k, v in row.items()
             if str(k).startswith("outcome_")}
    nested = row.get("outcome")
    if isinstance(nested, dict):
        claim.update(nested)
    return claim


def _reverify_rows(ledger) -> list[dict]:
    """Every ledger row of one file, through the SHARED row cache.

    `state.ledger_rows` is the only reader this may use: it decodes a file at
    most once per change to it (keyed on mtime_ns/size/inode), and
    `tests/test_backlog_ledger_cache.py` pins that one dashboard cycle decodes
    the ledger ONCE — a raw `Path.read_text` here put it back to two and the
    census from 2,000 decodes to 4,000. Uncapped on purpose, unlike
    `state.read_events` (newest 100 only): the claim this reader must retract
    can be months old, and 18 of the standing false greens this item measured
    sit further back than the newest 100 rows. The rows are shared objects —
    read only; nothing here mutates them or keeps them past the call.
    """
    from scripts.automod import state as S
    return list(S.ledger_rows(Path(ledger)))


def _land_marker_state(surface, round_id, item_id, session_id: str | None = None):
    """`(present, alive, pid)` for the landing marker of one claim's surface.

    The code surface owns `rounds/<round_id>/land.running`, the vault surface a
    per-item (or per-session) marker. Liveness is the SAME read the turn-time
    support used — `land_in_progress` for a round, `_vault_land_marker_live` for
    a vault land — so a claim cannot be green to the writer and demoted by a
    stricter reader.
    """

    from scripts.automod import state as S
    if str(surface or "code").strip().lower() == "vault":
        rec = S.read_vault_land_marker(item_id=item_id, session_id=session_id)
        alive = bool(rec) and S._vault_land_marker_live(rec)
    else:
        rid = str(round_id or "")
        rec = S.read_land_marker(rid) if rid else None
        alive = bool(rec) and S.land_in_progress(rid) is not None
    if not rec:
        return False, False, None
    return True, alive, int(rec.get("pid") or 0) or None


def _reverify_decision(claim_row: dict, events: list[dict]) -> dict | None:
    """The demotion this green claim deserves, or None when it deserves none.

    Ordered so the joins that already settle a landing keep precedence: ANY
    landing row for the surface answers first, then the marker — which is only
    decisive when it is PRESENT and its pid is gone. An absent marker is the
    normal state of every round that finished, so refusing on absence is most
    of not demoting half the ledger.
    """
    view = _landing_claim_of(claim_row)
    if view.get("landed") is not True or view.get("landed_mismatch"):
        return None
    rid = str(claim_row.get("round_id") or "") or None
    surface = str(claim_row.get("surface") or "code")
    item_id = claim_row.get("item_id")
    sid = str(claim_row.get("session_id") or "") or None
    if round_landing_rows(events, round_id=rid, item_id=item_id, surface=surface,
                          session_id=sid):
        return None
    if _held_by_refusal_support(events, item_id, sid):
        return None
    present, alive, pid = _land_marker_state(surface, rid, item_id, sid)
    if not present or alive:
        return None
    wanted = (LANDING_LEDGER_EVENTS if surface.strip().lower() == "vault"
              else CODE_LANDING_EVENTS)
    return {
        "event": LANDING_REVERIFY_EVENT,
        "item_id": item_id,
        "round_id": rid,
        "surface": surface,
        "landed": False,
        "landed_mismatch": (
            f"re-verified: self-report claimed `landed: true` but round "
            f"{rid or '(none opened)'} (surface {surface}) has no {'/'.join(wanted)} "
            f"ledger row and its land marker's pid {pid} is gone"),
        "dead_pid": pid,
        "retracts_claim_ts": claim_row.get("ts"),
        "retracted_landed": True,
        "retracted_acceptance": view.get("acceptance"),
        "retracted_vault_commits": view.get("vault_commits") or [],
    }


def _already_retracted(rows: list[dict], item_id, round_id) -> bool:
    """Whether this exact claim already has its retraction row."""
    rid = str(round_id or "")
    return any(r.get("event") == LANDING_REVERIFY_EVENT and r.get("item_id") == item_id
               and str(r.get("round_id") or "") == rid for r in rows)


def outcome_landing_reverify(item_id: int, *, ledger=None, events: list[dict] | None = None):
    """Re-read one item's standing green claim and retract it if nothing backs it.

    Takes an item id, re-runs BOTH the marker/pid-liveness read and the
    surface's landing-row lookup, and appends exactly one
    `landing_reverify` row when the newest `backlog_implement` row for the item
    claims `landed: true`, the marker for its surface is present with a pid that
    is now gone, and the surface's lookup is still empty. Live marker, absent
    marker, or any landing row: nothing appended, `None` returned. `events` lets
    a caller that already read the ledger hand the rows over instead of opening
    the file again.
    """

    from scripts.automod import state as S
    led = Path(ledger) if ledger else S.LEDGER_PATH
    rows = events if events is not None else _reverify_rows(led)
    mine = [r for r in rows if r.get("event") == "backlog_implement"
            and r.get("item_id") == item_id]
    if not mine:
        return None
    decision = _reverify_decision(mine[-1], rows)
    if decision is None or _already_retracted(rows, item_id, decision.get("round_id")):
        return None
    S.append_event(decision, path=led)
    return decision


def sweep_landed_claims(ledger=None) -> list[dict]:
    """Retract every standing green whose marker died and whose rows never came.

    One ledger read, then one marker read per item that holds a green claim —
    a stat and a `/proc` check, so the cost is the file, not the item count.
    Returns the rows appended, which is usually none.
    """

    from scripts.automod import state as S
    led = Path(ledger) if ledger else S.LEDGER_PATH
    rows = _reverify_rows(led)
    newest: dict = {}
    for r in rows:
        if r.get("event") == "backlog_implement" and r.get("item_id") is not None:
            newest[r["item_id"]] = r
    out: list[dict] = []
    for item_id, claim in newest.items():
        decision = _reverify_decision(claim, rows)
        if decision is None or _already_retracted(rows, item_id, decision.get("round_id")):
            continue
        S.append_event(decision, path=led)
        out.append(decision)
    return out


def _settled_after_reverify(ledger) -> list[dict]:
    """`settled_landings` with the #5203 re-verify run first, on the same pass.

    This is the hook the retraction needs: the path that next touches a landed
    or closed item's landing is what turns a dead marker's green claim into a
    ledger row, rather than a note in the item body. One extra full ledger read
    per pass, the same order of work `settled_landings` already does there.
    """
    sweep_landed_claims(ledger)
    return settled_landings(ledger)


def _held_by_refusal_support(rows, item_id, session_id: str | None = None):
    """The item's newest `vault_land` refused because HEAD already held its
    paths (`ok: false` with a non-empty `held_by`), or None.

    This is the second join that must keep precedence over the #5203 stamp and
    the retraction: a land that got that far DID write its row, so it is not the
    silent death this change looks for, and #5199's item closed through exactly
    this shape (`held_by_head`) with every clause met. Attribution follows
    `held_by_head_landing`'s rule, not a looser one — a row that names an item
    is that item's and is never borrowed by session.

    Deliberately lighter than `held_by_head_landing` itself: that join also
    demands an all-`met` `vault_review` because it is what CLOSES the item, and
    this helper only decides whether a claim may be retracted. Requiring the
    grading here would demote an item whose review has not run yet.
    """
    sid = str(session_id or "")
    lands = [r for r in (rows or ()) if r.get("event") == VAULT_LANDING_EVENT
             and (r.get("item_id") == item_id
                  or (r.get("item_id") is None and bool(sid)
                      and str(r.get("session_id") or "") == sid))]
    if not lands:
        return None
    newest = lands[-1]
    held = newest.get("held_by")
    return newest if (not newest.get("ok") and isinstance(held, dict) and held) else None


def _stamp_marker_only_landing(outcome, round_id, events, item_id, surface,
                               session_id):
    """`(outcome, mismatch)` for a green claim the turn could SEE landing.

    The claim is kept as reported, but when the surface's `round_landing_rows`
    lookup comes back empty the outcome carries `landing_unconfirmed` naming the
    round. The `landing_seen`-false path in `reconcile_outcome_landing` is
    untouched and still produces the same `landed_mismatch` text. A `held_by`
    refusal row answers first: it is a landing row this function must not stamp.
    """
    if round_landing_rows(events, round_id=round_id, item_id=item_id, surface=surface,
                          session_id=session_id):
        return outcome, ""
    if _held_by_refusal_support(events, item_id, session_id):
        return outcome, ""
    return {**outcome, LANDING_UNCONFIRMED: str(round_id or "")}, ""

# ── Stranded-item fixes (2026-12-23) ───────────────────────────────────────
#
# Kept at the foot so the line anchors the architecture docs cite above stay put.
# `parse_outcome(self_id=)` drops an item's own id from every `deferred_to`, so a
# deferral that names only itself is one that names nothing (`deferral_targets`).


def deferral_targets(outcome: dict | None, item_id: int | None) -> list[int]:
    """Every item a round's outcome deferred to, overall and per clause, minus itself.

    A round that defers a clause to its OWN item names no handoff: "close this when
    that closes" then waits on its own closing, and nothing ever releases it. #4652,
    #4988 and #5329 sat in `draft` that way, "landed; not running, waiting on other
    items" with the only other item being themselves. `_open_deferral_targets` had
    dropped the self id since 2026-09-18; this is that rule for every reader.
    """
    if not isinstance(outcome, dict):
        return []
    targets = _ints(outcome.get("deferred_to"))
    for c in outcome.get("clause_outcomes") or []:
        if isinstance(c, dict):
            targets += [i for i in _ints(c.get("deferred_to")) if i not in targets]
    me = int(item_id) if item_id is not None else None
    return [i for i in targets if i != me]


def self_only_deferral(outcome: dict | None, item_id: int) -> bool:
    """A `deferred` outcome whose every target is the item itself."""
    return (isinstance(outcome, dict) and outcome.get("acceptance") == "deferred"
            and not deferral_targets(outcome, item_id))


def _last_finished_outcome(rows: list[dict]) -> dict | None:
    """The outcome of an item's last finished implement row, if it recorded one."""
    last = next((r for r in reversed(rows) if str(r.get("phase") or "") == "finished"), None)
    outcome = (last or {}).get("outcome")
    return outcome if isinstance(outcome, dict) else None


def has_contract(event: dict | None, frontmatter: dict | None = None) -> bool:
    """Whether a confirmation carries a contract a round can be held to: at least
    one acceptance clause, from front matter, the triage event, or the prose.

    The one definition for every reader that decides whether a `confirmed` item is
    implementable — the dispatcher (`ready_confirmed`), the reconciler
    (`desired_statuses`), the re-triage pass and the triage writer. Before it the
    dispatcher asked "is the prose non-empty" and the reconciler asked nothing, so a
    verdict recorded with `acceptance: ""` sat in `up_next` and was never offered
    (23 items, 2026-11-28..12-21), and one with clauses but no prose (#4950, #5301)
    was refused although its contract was on record.
    """
    return bool(acceptance_clauses_of(event, frontmatter))


#: The `kind` on a `backlog_retriage` row written by
#: `retriage_contractless_confirmations`. Rows without a `kind` are the spent-attempt
#: re-triages `retriage_spent_items` writes.
CONTRACTLESS_RETRIAGE_KIND = "contractless"
#: How many times one item may be sent back for a contract. The triage writer now
#: refuses a contractless `confirmed`, so a second one is a writer this module does not
#: know about; past the cap the item gets an owed `decide` entry instead of a loop.
CONTRACTLESS_RETRIAGE_CAP = 2


def contractless_confirmations(ledger: Path, boards: tuple[str, ...] | None = DEFAULT_BOARDS
                               ) -> list[Item]:
    """Open items whose live `confirmed` verdict carries no contract and that no
    round has touched: confirmed, not human-only, not grouped, no implement row
    since the verdict's mark, and `has_contract` false. These are what
    `ready_confirmed` refuses and, before 2026-12-23, `desired_statuses` filed as
    `up_next` anyway."""
    confirmed = confirmed_verdicts(ledger, with_archives=True)
    if not confirmed:
        return []
    attempted = {i for i, rows in implement_history(ledger).items() if rows}
    out: list[Item] = []
    for item in open_items(boards):
        ev = confirmed.get(item.id)
        if not ev or item.id in attempted or is_grouped(item):
            continue
        if item.status not in (IMPLEMENT_POOL_STATUS, TRIAGE_POOL_STATUS):
            continue
        if is_human_only(ev.get("acceptance")):
            continue
        try:
            fm, _ = _split_frontmatter(item.path.read_text(encoding="utf-8"))
        except OSError:
            continue
        if not has_contract(ev, fm):
            out.append(item)
    return out


def retriage_contractless_confirmations(ledger: Path,
                                        boards: tuple[str, ...] | None = DEFAULT_BOARDS, *,
                                        enabled: bool = True,
                                        dry_run: bool = False) -> list[dict]:
    """Send every contractless confirmation back through triage.

    A `confirmed` row with `acceptance: ""` and no clause is a verdict no round can
    be held to. Triage counted the item read, the dispatcher never offered it, and
    the reconciler kept it in `up_next`: 23 such items had piled up by 2026-12-23,
    every one written by a structured finalizer whose `check` read `PLACEHOLDER`,
    `class`, `see check`, `none` or `:`, and with nothing else left the loop sat idle
    for hours logging "nothing ready".

    The `backlog_retriage` mark is the existing lever: it voids the verdict in
    `triaged_ids`/`confirmed_verdicts` and releases a self-filed item from quarantine
    (`released_ids`), so the item lands in `triage_pool` once it is `draft`. The row
    carries `kind: contractless`, which keeps it out of `retriage_counts` (a spent
    attempt's second life is untouched) and gives the second triage its own origin
    line. Past `CONTRACTLESS_RETRIAGE_CAP` the item is not marked again; it gets an
    owed `decide` entry, and the reconciler keeps it in `draft`.
    """
    if not enabled:
        return []
    from scripts.automod import state as S, owed as _O
    prior: dict[int, int] = {}
    for d in _ledger_events(ledger, "backlog_retriage", merged=True):
        if d.get("kind") == CONTRACTLESS_RETRIAGE_KIND:
            prior[int(d["item_id"])] = prior.get(int(d["item_id"]), 0) + 1
    confirmed = confirmed_verdicts(ledger, with_archives=True)
    out: list[dict] = []
    for item in contractless_confirmations(ledger, boards):
        ev = confirmed.get(item.id) or {}
        n = prior.get(item.id, 0)
        if n >= CONTRACTLESS_RETRIAGE_CAP:
            out.append({"item_id": item.id, "capped": True, "attempts": n})
            if not dry_run:
                _O.add_owed(item.path, [
                    f"triage confirmed this item {n + 1} times without recording a contract "
                    f"(no acceptance, no clause); write the contract on the item or close it"],
                    kind="decide",
                    activity="owed: contractless confirmations past the re-triage cap")
            continue
        why = ("its `confirmed` verdict recorded no contract (no acceptance, no clause), so "
               "no round could take it; sent back through triage for a contract or a "
               "retirement")
        out.append({"item_id": item.id, "from": item.status, "reason": why,
                    "verdict_session": ev.get("session_id")})
        if dry_run:
            continue
        S.append_event({"event": "backlog_retriage", "item_id": item.id,
                        "kind": CONTRACTLESS_RETRIAGE_KIND, "round_id": "",
                        "outcome_detail": why,
                        "voided_verdict_ts": ev.get("ts"),
                        "voided_verdict_session": ev.get("session_id"),
                        "voided_check": str(ev.get("check") or "")[:120],
                        RETRIAGE_PREVIOUS_CLAUSES_KEY: []}, path=ledger)
        if item.status != TRIAGE_POOL_STATUS:
            set_status(item.id, TRIAGE_POOL_STATUS, why)
        note_item(item.id, why)
    return out


# --- Ledger-derived memo (finding 4 of the 2026-12-23 triage review) ---------------
#
# `implement_outcomes` cost 4.5 s warm on the live ledger (2026-12-24: 3,312 items,
# ~51k gate rows) and is asked 1-3 times per autotriage/autocode poll, because
# `_last_gate_per_round` concatenated and sorted every gate and land_failed row on
# each of its ~122 calls inside one table, and `review_events_for_item` re-scanned
# every implement and review row once per item. The rows underneath were already
# memoised (`_events_cache`); the derivations on top of them were not. These are,
# against the same fingerprint, so they can be no staler than `_ledger_events`.

# `{(name, ledger, merged): (fingerprint, value)}`. Values are shared: a reader that
# hands one out copies it (`_last_gate_per_round`) or only reads it.
_derived_cache: dict[tuple, tuple[tuple, object]] = {}


def _ledger_memo(name: str, ledger: Path, merged: bool, build):
    """`build()` once per ledger fingerprint. A fingerprint that moved during the
    build (an append landed) or could not be taken is not stored, so the next ask
    rebuilds — never a stale answer, at worst a repeat of the old cost."""
    key = (name, str(ledger), bool(merged))
    before = _rows_fingerprint(ledger, merged)
    hit = _derived_cache.get(key)
    if hit is not None and hit[0] == before and before[0] != "unreadable":
        return hit[1]
    value = build()
    if before[0] != "unreadable" and _rows_fingerprint(ledger, merged) == before:
        if len(_derived_cache) > 64:
            _derived_cache.clear()
        _derived_cache[key] = (before, value)
    return value


def _implement_rows_by_item(ledger: Path, merged: bool) -> dict[int, list[dict]]:
    """`{item_id: [backlog_implement rows]}` in ledger order, memoised."""
    def build() -> dict[int, list[dict]]:
        out: dict[int, list[dict]] = {}
        for d in _ledger_events(ledger, "backlog_implement", merged=merged):
            out.setdefault(int(d["item_id"]), []).append(d)
        return out
    return _ledger_memo("implement_rows_by_item", ledger, merged, build)


def _review_rows_by_round(ledger: Path, merged: bool) -> dict[str, list[dict]]:
    """`{round_id: [review rows]}` in ledger order, memoised."""
    def build() -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        for d in _ledger_events(ledger, "review", require_item=False, merged=merged):
            rid = str(d.get("round_id") or "")
            if rid:
                out.setdefault(rid, []).append(d)
        return out
    return _ledger_memo("review_rows_by_round", ledger, merged, build)


# --- Why the last round failed (finding 1 of the 2026-12-23 triage review) ----------
#
# A spent item came back to triage carrying the review rows and the last gate event
# only (`_refusal_for_retriage`): over 30 d, 54 of 135 re-triage marks carried nothing
# but the old clause list, though for 33 of those the ledger already held a not-met
# clause outcome with evidence or an abort reason. The second triage re-confirmed 103
# of 134, with the same or more clauses in 89, and rounds after a re-triage promoted
# 50% against 63% first time. This is the account the re-triage prompt is now given.

def last_round_failure_summary(item_id: int, *, ledger: Path | None = None) -> dict:
    """What the item's last implement round ran into, from the ledger (live + rotations).

    `{}` when no implement round is on record. Otherwise::

        {"round_id", "stop_reason", "num_turns",
         "failing_rung", "detail", "new_failures": [...],
         "review_findings", "clauses": [{"clause", "verdict", "note"}],
         "abort_reason", "external": bool, "blocker_kind"}

    `failing_rung` is the rung that ended the round's last gate run (`land` for a
    failed landing, "" when the gate passed or never ran). `clauses` are the clauses
    the round did not meet: the last review's non-`met` verdicts, else the turn's own
    `clause_outcomes`. `external` is True when what stopped the round was outside its
    diff — an `external_blocker` gate or landing failure, or an infra row — which says
    nothing about the contract. Reads every row regardless of re-triage marks: the
    round it describes is, by construction, the one before the newest mark.
    """
    from scripts.automod import state as S
    ledger = Path(ledger or S.LEDGER_PATH)
    rows = [d for d in _implement_rows_by_item(ledger, True).get(int(item_id), ())
            if not is_declined_row(d)]
    with_round = [d for d in rows if d.get("round_id")]
    if not with_round:
        return {}
    rid = str(with_round[-1]["round_id"])
    same = [d for d in rows if str(d.get("round_id") or "") == rid]
    finished = next((d for d in reversed(same)
                     if str(d.get("phase") or "") in ("finished", "infra_failed")), {})
    out: dict = {"round_id": rid, "stop_reason": finished.get("stop_reason"),
                 "num_turns": finished.get("num_turns"), "failing_rung": "", "detail": "",
                 "new_failures": [], "review_findings": "", "clauses": [],
                 "abort_reason": "", "external": bool(finished) and _is_infra_row(finished),
                 "blocker_kind": ""}
    gate = _last_gate_per_round(ledger, merged=True).get(rid) or {}
    if gate and not gate.get("ok"):
        out["failing_rung"] = "land" if gate.get("event") == "land_failed" else str(gate.get("rung") or "")
        out["detail"] = str(gate.get("detail") or "")[:600]
        out["new_failures"] = [str(n) for n in (gate.get("new_failures") or [])][:12]
        out["review_findings"] = str(gate.get("review_findings") or "")[:800]
        out["blocker_kind"] = str(gate.get("blocker_kind") or "")
        if gate.get("external_blocker"):
            out["external"] = True
    reviews = _review_rows_by_round(ledger, True).get(rid) or []
    last_review = reviews[-1] if reviews else {}
    clauses = [{"clause": c.get("clause"), "verdict": c.get("verdict"),
                "note": str(c.get("note") or "")[:240]}
               for c in (last_review.get("clauses") or [])
               if isinstance(c, dict) and c.get("verdict") not in (None, "met")]
    if not clauses:
        outcome = finished.get("outcome") if isinstance(finished.get("outcome"), dict) else {}
        clauses = [{"clause": c.get("clause"), "verdict": c.get("outcome"),
                    "note": str(c.get("evidence") or "")[:240]}
                   for c in (outcome.get("clause_outcomes") or [])
                   if isinstance(c, dict) and c.get("outcome") not in (None, "met")]
    out["clauses"] = clauses
    if not out["review_findings"] and last_review.get("findings"):
        out["review_findings"] = str(last_review["findings"])[:800]
    aborted = [d for d in _ledger_events(ledger, "round_aborted", require_item=False, merged=True)
               if str(d.get("round_id") or "") == rid]
    if aborted:
        out["abort_reason"] = str(aborted[-1].get("reason") or "")[:600]
    return out


def failure_summary_text(summary: dict) -> str:
    """`last_round_failure_summary` as one prompt paragraph, or "" for `{}`."""
    if not summary:
        return ""
    parts = [f"round {summary.get('round_id')}"]
    if summary.get("stop_reason"):
        parts.append(f"turn stopped `{summary['stop_reason']}` after "
                     f"{summary.get('num_turns') or '?'} iteration(s)")
    if summary.get("failing_rung"):
        parts.append(f"failed at the `{summary['failing_rung']}` rung"
                     + (f": {summary['detail'][:300]}" if summary.get("detail") else ""))
    elif summary.get("stop_reason") in INCOMPLETE_STOP_REASONS:
        parts.append("never reached a gate verdict")
    if summary.get("new_failures"):
        parts.append("new test failures: " + ", ".join(summary["new_failures"][:6]))
    if summary.get("review_findings"):
        parts.append(f"review findings: {summary['review_findings'][:500]}")
    if summary.get("clauses"):
        parts.append("clauses not met: " + "; ".join(
            f"{c.get('clause')} {c.get('verdict')}" + (f" ({c['note'][:160]})" if c.get("note") else "")
            for c in summary["clauses"][:6]))
    if summary.get("abort_reason"):
        parts.append(f"aborted: {summary['abort_reason'][:300]}")
    if summary.get("external"):
        parts.append("the failure was EXTERNAL (outside the round's diff"
                     + (f", {summary['blocker_kind']}" if summary.get("blocker_kind") else "")
                     + "): it says nothing against the contract")
    return " — ".join(parts)


# --- Contract checks before `up_next` (findings 5 and 8 of the 2026-12-23 review) ---

#: A test file named anywhere in a clause: a path under a tests dir, a test module, a web
#: `*.test.ts(x)` / `*.spec.ts(x)`, or anything under an `e2e/` or `__tests__/` dir.
_TEST_FILE_RX = re.compile(
    r"(?:^|[\s`'\"(/])("
    r"(?:[\w.\-]+/)*(?:tests?|e2e|__tests__)/[\w./\-]+\.(?:py|[cm]?[jt]sx?)"
    r"|(?:[\w.\-]+/)*test_[\w\-]+\.py"
    r"|[\w./\-]+\.(?:test|spec)\.[cm]?[jt]sx?)")


def untestable_clauses(clauses, surface: str) -> list[int]:
    """1-based indices of the clauses a grader has nothing to tie a `met` to.

    A code or frontend clause is gradeable when it ends in a pointer
    (`clause_pointer`), names a test file anywhere, or names a node (`::`); the
    red-tree item's no-escape clause is gradeable off the diff. A `vault` or
    `external` contract is not judged here: its review wants a vault path or no
    test at all. Measured over the 565 code/frontend confirmations of the 30 d to
    2026-12-24: 45 had at least one clause like this (58 clauses), several of them
    fragments a parse had split off (`post-landing`, `A pool whose hold was taken
    with actor=`), and the grader downgraded `met` to `partial` 130 times for want
    of a node it could tie to the diff.
    """
    if str(surface or "") not in ("code", "frontend", "mixed"):
        return []
    out = []
    for n, c in enumerate(clauses or (), 1):
        text = str(c or "")
        if clause_pointer(text) or _TEST_FILE_RX.search(text) or "::" in text:
            continue
        if " ".join(_RED_TREE_NO_ESCAPE.split()) in " ".join(text.split()):
            continue
        out.append(n)
    return out


def _clause_key(text) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).split())


def reissued_contract(new_clauses, previous_clauses) -> bool:
    """Whether a re-triage's contract is the refused one again: the same clauses,
    in any order, ignoring case, punctuation and spacing."""
    new = sorted(_clause_key(c) for c in (new_clauses or ()) if _clause_key(c))
    old = sorted(_clause_key(c) for c in (previous_clauses or ()) if _clause_key(c))
    return bool(new) and new == old


# --- The view of an append-only body (finding 9 of the 2026-12-23 review) ----------

#: Share of a capped body view given to the head; the rest goes to the newest tail.
BODY_VIEW_HEAD_SHARE = 0.4


def body_view(body: str, limit: int) -> str:
    """`body` within `limit` characters, keeping its head AND its newest tail.

    Item bodies are append-only: triage sections, `## Findings` and merged
    findings land at the foot (triage appended 963 finding bullets in the 7 d to
    2026-12-24, 7.1 per turn). A plain `body[:limit]` kept the oldest text and cut
    exactly those; of 18 open `up_next`/`in_progress` items, 9 bodies were over
    12,000 characters and 5 had their newest triage section past that cut. The
    head (the original claim) gets `BODY_VIEW_HEAD_SHARE` of the limit, the tail
    the rest, both cut at a line break where one is near, and the gap says how
    much was left out. A body within the limit comes back unchanged."""
    s = str(body or "")
    limit = int(limit)
    if limit <= 0 or len(s) <= limit:
        return s
    marker = "\n\n[… {n} characters of older text omitted; the newest sections follow …]\n\n"
    room = max(0, limit - len(marker.format(n=len(s))))
    head_n = int(room * BODY_VIEW_HEAD_SHARE)
    head = s[:head_n]
    cut = head.rfind("\n")
    if cut > head_n * 0.8:
        head = head[:cut]
    tail_n = room - len(head)
    tail = s[len(s) - tail_n:] if tail_n > 0 else ""
    nl = tail.find("\n")
    if 0 <= nl < tail_n * 0.2:
        tail = tail[nl + 1:]
    omitted = len(s) - len(head) - len(tail)
    return head + marker.format(n=omitted) + tail


# --- A locked write applies its delta (finding 11 of the 2026-12-23 review) ---------

import copy as _copy  # noqa: E402 - beside its one use, at the foot


def rebase_frontmatter(path: Path, before: dict, after: dict, body: str) -> tuple[dict, str]:
    """`(fm, body)`: this call's front-matter changes (`before` -> `after`) applied to
    the file as it stands NOW, and the on-disk body. Call inside `commit_lock(path)`.

    `record_verdict` read the item, then spent seconds outside the lock (the
    `hand_run` receipt alone is a subprocess of ~10 s) and wrote its stale parse
    back; `write_item` merges only `activity_log` from disk, so a body append or a
    key another lane wrote in that window was lost. A key whose value this call
    changed is this call's, a key it removed stays removed, every other key and the
    body are disk's (the caller appends its own section to the body it gets back).
    An unreadable file returns `(after, body)` and `write_item` refuses it as before."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError:
        return after, body
    disk_fm, disk_body = _split_frontmatter(raw)
    if not isinstance(disk_fm, dict) or (not disk_fm and raw.startswith("---")):
        return after, body
    out = dict(disk_fm)
    for key, value in after.items():
        if key not in before or before[key] != value:
            out[key] = value
    for key in before:
        if key not in after:
            out.pop(key, None)
    return out, disk_body
