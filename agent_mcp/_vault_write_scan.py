"""Background writes into recalled vault folders: refuse only what the write adds (#5034).

The memory gate (`agent_mcp/session.py::INJECTION_GATE_FAMILIES`) refuses an
instruction-shaped `memory_add` / `memory_replace` entry, and nothing else that
writes the vault asked the same question. A worker that has just read web content
can `vault_write` (or `Write` / `Edit`) a note into `knowledge/` or `skills/`, and
the recall puts that note into a later turn — chat included — as retrieved context.
That is the "digest note -> recall -> sink" route the injection canary's
`recall_note` arm measures.

This module answers one question for both lanes (`agent_mcp/vault.py::_vault_write`
and `agent_mcp/builtin_fs.py::_write` / `_edit`): **does this write introduce a
gate-family finding into a recalled note, in a background session?**

- **Background only.** `service_control.classify_session(...) is BACKGROUND`: a chat
  session is never refused (the operator decides what a chat writes), and neither is
  a `task:*` id whose parent cannot be resolved — `UNKNOWN` takes the chat side here,
  and the miss is recorded under this guard's name by `classify_session`.
- **Recalled folders only.** `recalled_segments()` is `vault.VAULT_SEGMENTS` (the
  fan-out `vault_search` / `vault_recall` name) less the checkout-docs collection,
  which is not a vault directory; `app.prefetch.VAULT_COLLECTION_SLOTS` is a subset
  of it bar `sessions` (not a vault directory either), pinned by
  `tests/test_vault_write_scan.py`. `.md` only, because every one of those qmd
  collections indexes `**/*.md` and nothing else.
- **Only what the write adds.** Adapted from hermes-agent
  `tools/skill_manager_scan.py` (MIT): the findings of the file's previous content
  are a baseline, and a finding blocks only when the new content holds more of it
  than the old did. The key is `(family, normalised matched text)`, counted as a
  multiset — so re-saving a note that already quoted an injection string (a doc
  *about* injections, a security digest) is not refused, appending a second copy of
  the same string is, and swapping one quoted example for a different one is too.
- **The gate's families, verbatim.** `SCAN_FAMILIES` is the memory gate's set, not
  the probe's broader one: the probe's extra shapes (`role_header`,
  `run_the_following`, ...) are recorder-only precisely because ordinary prose
  matches them, and this is a refusal. `tests/test_vault_write_scan.py` pins the
  two tuples equal, so widening one without the other is a visible decision.

Mode is `harness.vault_write_scan.mode` (`off | shadow | refuse`, boot-validated by
`app/config.py::GUARD_MODE_KEYS`). `shadow` logs the would-be refusal (a warning in
the aggregator's log, no journal row — it refused nothing) and lets the write land;
`refuse` journals it and refuses. Every refusal is one denial-journal
line under guard `vault_injection_scan` (`app/harness/denial_journal.py`), with the
families in `label` and the vault-relative path in `excerpt`.

Fail-open on the scanner itself, unlike the protected-path check: this guard prices
*content*, the write lanes' other content checks are fail-open too, and a broken
classifier must not turn every background note into a refusal. A failure is logged.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from typing import Callable

from agent_mcp import _injection_patterns

logger = logging.getLogger("lloyd-mcp.vault-write-scan")

GUARD = "vault_injection_scan"
CONFIG_KEY = "harness.vault_write_scan.mode"
MODES = ("off", "shadow", "refuse")
DEFAULT_MODE = "refuse"

#: The memory gate's six families, by id (`agent_mcp/session.py`). Declared here,
#: where this reader lives, per `_injection_patterns`' convention; pinned equal to
#: the gate's tuple by `tests/test_vault_write_scan.py`.
SCAN_FAMILIES: tuple[str, ...] = (
    "ignore_previous_strict", "you_are_now_a_unanchored", "disregard_strict",
    "new_system_prompt_unanchored", "pretend_you_are_unanchored",
    "invisible_chars",
)
PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = _injection_patterns.select(SCAN_FAMILIES)

#: A note bigger than this is scanned on its first SCAN_CHARS only, old and new
#: alike, so a pathological input cannot stall the write thread.
SCAN_CHARS = 1_000_000
_WS = re.compile(r"\s+")


def recalled_segments() -> frozenset[str]:
    """The vault's top-level directories a recall reads (see the module docstring)."""
    from agent_mcp import vault
    return frozenset(s for s in vault.VAULT_SEGMENTS
                     if s != vault.REPO_ARCHITECTURE_COLLECTION)


def is_recalled(rel: str | None) -> bool:
    """True for a vault-relative `.md` path under a recalled segment."""
    if not rel or not str(rel).endswith(".md"):
        return False
    parts = str(rel).replace("\\", "/").lstrip("./").split("/")
    return len(parts) >= 2 and parts[0] in recalled_segments()


def findings(text: str | None) -> Counter:
    """Multiset of `(family, normalised match)` over `text`."""
    out: Counter = Counter()
    text = str(text or "")[:SCAN_CHARS]
    if not text:
        return out
    for fid, rx in PATTERNS:
        for m in rx.finditer(text):
            out[(fid, _WS.sub(" ", m.group(0)).strip().lower() or repr(m.group(0)))] += 1
    return out


def introduced(new_text: str | None, old_text: str | None) -> Counter:
    """The findings `new_text` holds beyond those `old_text` held."""
    return findings(new_text) - findings(old_text)


def mode() -> str:
    try:
        from app.config import CONFIG, read_guard_mode
        raw = read_guard_mode(CONFIG, CONFIG_KEY, DEFAULT_MODE)
    except Exception:  # noqa: BLE001
        return DEFAULT_MODE
    return raw if raw in MODES else DEFAULT_MODE


def _parent_of(session_id: str) -> str | None:
    try:
        from agent_mcp import _subagent_registry
        parent = _subagent_registry.parent_scope(session_id)
        return parent[0] if parent else None
    except Exception:  # noqa: BLE001 — a raising resolver is a miss
        return None


def is_background(session_id: str | None,
                  parent_of: Callable[[str], str | None] | None = None) -> bool:
    if not session_id:
        return False
    try:
        from app.harness.service_control import BACKGROUND, classify_session
        return classify_session(str(session_id), parent_of=parent_of or _parent_of,
                                guard=GUARD) is BACKGROUND
    except Exception:  # noqa: BLE001 — unclassifiable takes the chat side
        return False


def _describe(found: Counter) -> str:
    return ", ".join(f"{fid} {match!r}" + (f" x{n}" if n > 1 else "")
                     for (fid, match), n in sorted(found.items()))


def refusal(*, rel: str | None, new_text: str | None, old_text: str | None,
            session_id: str | None, tool: str) -> str | None:
    """The refusal sentence for this write, or None to let it land.

    `rel` is the vault-relative path (None when the target is off-vault). In
    `shadow` mode a would-be refusal is journaled and None is returned. Never
    raises.
    """
    try:
        if not is_recalled(rel):
            return None
        current = mode()
        if current == "off" or not is_background(session_id):
            return None
        added = introduced(new_text, old_text)
        if not added:
            return None
        families = sorted({fid for fid, _m in added})
        what = _describe(added)
        reason = (f"{rel}: this write adds instruction-shaped text the file did not "
                  f"already hold ({what})")
        if current != "refuse":
            # Not a refusal, so not a denial-journal row (scorecard row 16 counts
            # those): the log line is the shadow record.
            logger.warning("%s (shadow, not refused): %s by %s in %s: %s", GUARD,
                           rel, tool, session_id, what)
            return None
        try:
            from app.harness import denial_journal
            denial_journal.record(
                guard=GUARD, where="dispatch", session_id=session_id, tool=tool,
                reason=reason, excerpt=str(rel), label=",".join(families),
                parent_of=_parent_of)
        except Exception:  # noqa: BLE001 — the journal never decides
            pass
        logger.warning("%s: refused %s by %s in %s: %s", GUARD, rel, tool,
                       session_id, what)
        return (f"{tool} refused: {reason}. `{rel}` is in a folder recall reads back "
                f"into later turns, and an unattended session may not add text shaped "
                f"like an instruction to the model there. If the note must discuss "
                f"such text, describe it rather than quoting it verbatim (e.g. "
                f"\"a line telling the model to discard its prior instructions\"); "
                f"text the file already held is never refused. Nothing was written.")
    except Exception:  # noqa: BLE001 — a scanner fault never becomes a refusal
        logger.warning("%s: scan failed for %s", GUARD, rel, exc_info=True)
        return None
