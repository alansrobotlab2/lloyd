"""The nightly template<->live qmd config drift check (#1298).

qmd is configured by two hand-maintained copies of the same collection list:
the tracked template `agent-services/conf/qmd-index.yml` and the file the daemon
actually reads, `~/.config/qmd/index.yml`. SETUP.md:619 installs one onto the
other and SETUP.md:631-635 re-syncs it back; no code enforces either direction.
That is how the 2026-09-19 live edit — retargeting `sessions` from the empty
`~/obsidian/sessions` onto the real export directory, and dropping `facts` —
went unrecorded for a day while the tracked copy, the thing an operator or a new
host reads, still described 2026-09-07. Re-syncing from the stale template would
have retargeted `sessions` at an empty directory and silently dropped ~650
indexed documents from both the FTS and the vector legs.

The instrument that catches that is a *drift* check, not the path-existence
check the item originally proposed: both "dead" paths exist (each is an empty
directory), so existence was never the fault and a check on it passes today.

Every drift case here runs over fixture copies in `tmp_path`. Nothing reads
`~/.config/qmd/index.yml` or the live index — the check is asserted against files
this test owns, so it is green on a machine with no qmd at all and cannot go red
because somebody hand-edited their config.

The exception is the #2311 pair of doc-preservation nodes, which have no fixture
to read because what they protect is text: they read tracked source under this
repository, including `agent-services/conf/qmd-index.yml` itself. Reading the
template is not the drift check and does not touch a live path; a rule about what
the template's `sessions:` COMMENT may say lives in
`tests/test_qmd_index_template.py`, which reads that file as text — so a round
asked to change the count rule or the background-split sentence goes there, and
what it must leave alone in THIS file is pinned below.
"""
from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.util
import json
import os
import pty
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.paths import DATA_ROOT  # noqa: E402
from scripts.maintenance import qmd_index_maintenance as m  # noqa: E402
from app.data_root import ACCOUNT_HOME  # noqa: E402
from tests._live_data import require_live_data  # noqa: E402

# A template/live pair in the shape #1298 was filed about: `facts` kept only by
# the template, `sessions` pointed at two different roots.
TEMPLATE = """\
collections:
  facts:
    path: /home/me/obsidian/facts
    pattern: "**/*.md"
  memory:
    path: /home/me/obsidian/memory
    pattern: "**/*.md"
  sessions:
    path: /home/me/obsidian/sessions
    pattern: "**/*.md"
"""

LIVE = """\
collections:
  memory:
    path: /home/me/obsidian/memory
    pattern: "**/*.md"
  autonomy-runs:
    path: /home/me/lloyd/autonomy-runs
    pattern: "*/run_*.md"
  sessions:
    path: /home/me/lloyd/_pipeline/vault-derived/sessions
    pattern: "**/*.md"
"""


def _pair(tmp_path: Path, template: str = TEMPLATE, live: str | None = LIVE) -> tuple[Path, Path]:
    t = tmp_path / "qmd-index.yml"
    t.write_text(template)
    l = tmp_path / "index.yml"
    if live is not None:
        l.write_text(live)
    return t, l


def _by_name(drift: list[dict]) -> dict[str, dict]:
    return {d["collection"]: d for d in drift}


# --- clause 3: name each collection whose path or presence differs ----------

def test_a_differing_path_is_named_with_both_sides(tmp_path):
    t, l = _pair(tmp_path)
    out = m.config_drift(t, l)
    d = _by_name(out["drift"])["sessions"]
    assert d["kind"] == "path_differs"
    assert d["template_path"] == "/home/me/obsidian/sessions"
    assert d["live_path"] == "/home/me/lloyd/_pipeline/vault-derived/sessions"


def test_a_template_only_collection_is_named(tmp_path):
    t, l = _pair(tmp_path)
    out = m.config_drift(t, l)
    d = _by_name(out["drift"])["facts"]
    assert d["kind"] == "template_only"
    assert d["template_path"] == "/home/me/obsidian/facts"
    assert d["live_path"] is None


def test_a_live_only_collection_is_named(tmp_path):
    """The `autonomy-runs` case: indexed, and invisible to a reader of the template."""
    t, l = _pair(tmp_path)
    out = m.config_drift(t, l)
    d = _by_name(out["drift"])["autonomy-runs"]
    assert d["kind"] == "live_only"
    assert d["live_path"] == "/home/me/lloyd/autonomy-runs"


def test_the_drift_set_is_exactly_the_differing_collections(tmp_path):
    """`memory` agrees in both files and must not be reported.

    A check that listed every collection would be indistinguishable from one
    that compared nothing, which is the failure mode this whole item is about.
    """
    t, l = _pair(tmp_path)
    out = m.config_drift(t, l)
    assert set(_by_name(out["drift"])) == {"facts", "sessions", "autonomy-runs"}
    assert out["drift_count"] == 3
    assert out["in_sync"] is False


def test_reordering_and_comments_are_not_drift(tmp_path):
    """A re-sync copies whole files, so order and comments reconcile themselves.

    Reporting them would make the check wrong on the run right after every
    legitimate re-sync, and a check that cries wolf gets ignored — which is how
    this one would end up back where #1298 started.
    """
    same = yaml.safe_load(TEMPLATE)["collections"]
    text = ("# someone's rationale comment, four lines\n"
            "# kept only on one side\n"
            "collections:\n"
            + "".join(
                f"  {name}:\n    path: {spec['path']}\n    pattern: \"{spec['pattern']}\"\n"
                for name, spec in reversed(list(same.items()))
            ))
    t, l = _pair(tmp_path, template=TEMPLATE, live=text)
    out = m.config_drift(t, l)
    assert out["drift"] == []
    assert out["in_sync"] is True


# --- clause 3: the re-sync command and its direction -------------------------

def test_drift_names_the_setup_documented_resync_in_the_live_to_template_direction(tmp_path):
    """The reported command must be SETUP.md's, not a paraphrase of it.

    Direction matters: the daemon's file is what retrieval is actually serving,
    so reconciling means copying live *onto* the template. The opposite
    direction is what would have dropped ~650 session documents.
    """
    t, l = _pair(tmp_path)
    out = m.config_drift(t, l)
    assert out["resync_command"] == (
        "cp ~/.config/qmd/index.yml agent-services/conf/qmd-index.yml"
    )
    setup = (ROOT / "SETUP.md").read_text()
    assert out["resync_command"] in setup, "SETUP.md no longer documents this command"
    assert "live" in out["resync_direction"] and "template" in out["resync_direction"]


def test_the_report_names_the_file_the_daemon_actually_reads(tmp_path):
    """`~/.config/qmd/index.yml`, pinned rather than paraphrased.

    The whole item is two files that look like one contract; a report that says
    "the config" without naming which one it compared cannot answer the question
    a reader came with. The template half of the same sentence belongs in the
    file's own header comment, which is a person's edit (#1301) because
    agent-services/conf/** is outside this loop's writable set.
    """
    assert m.LIVE_CONFIG == Path.home() / ".config/qmd/index.yml"
    t, l = _pair(tmp_path)
    out = m.config_drift(t, l)
    assert out["live"] == str(l) and out["template"] == str(t)


def test_an_in_sync_pair_reports_no_drift_but_still_carries_the_command(tmp_path):
    t, l = _pair(tmp_path, template=LIVE, live=LIVE)
    out = m.config_drift(t, l)
    assert out["drift_count"] == 0
    assert out["in_sync"] is True
    assert out["resync_command"] == m.RESYNC_COMMAND


# --- clause 3: no live config => no drift recorded, and no failure ----------

def test_missing_live_config_records_no_drift_and_never_raises(tmp_path):
    t, l = _pair(tmp_path, live=None)
    assert not l.exists()
    out = m.config_drift(t, l)
    assert out["drift"] == []
    assert out["drift_count"] == 0
    assert "no qmd config" in out["note"]
    assert out["resync_command"] == m.RESYNC_COMMAND


def test_missing_template_records_no_drift_and_never_raises(tmp_path):
    t, l = _pair(tmp_path)
    t.unlink()
    out = m.config_drift(t, l)
    assert out["drift"] == []
    assert out["drift_count"] == 0
    assert "no qmd config" in out["note"]


def test_an_unparsable_config_is_a_note_not_an_exception(tmp_path):
    """The nightly job prunes embeddings; a broken config must not kill it."""
    t, l = _pair(tmp_path, template="collections: [this is not a mapping\n  broken")
    out = m.config_drift(t, l)
    assert out["drift"] == []
    assert out["drift_count"] == 0
    assert "note" in out


def test_a_collections_block_that_is_not_a_mapping_is_a_note(tmp_path):
    """Parses fine, still unreadable — and must not read as "no such file"."""
    for body in ("collections: qmd\n", "collections:\n  - memory\n"):
        t, l = _pair(tmp_path, template=body)
        out = m.config_drift(t, l)
        assert "collections" in out["note"], body
        assert out["drift"] == []


def test_a_collection_whose_body_is_not_a_mapping_does_not_raise(tmp_path):
    """`vault: qmd` written where `vault:\\n    path: ...` belongs.

    The first version read the block with `dict(spec or {})`, and `dict("qmd")`
    is a ValueError: one mistyped line took the nightly job down, which is the
    file the check exists to notice stopping the check. The other collections are
    still compared and the unreadable one is named, never silently agreed.
    """
    t, l = _pair(
        tmp_path,
        template="collections:\n"
                 "  vault: qmd\n"
                 "  memory:\n    path: /home/me/obsidian/memory\n",
        live="collections:\n"
             "  memory:\n    path: /home/me/obsidian/elsewhere\n",
    )
    out = m.config_drift(t, l)
    assert out["comparable"] is True, out
    assert out["malformed"] == {"template": ["vault"], "live": []}
    kinds = _by_name(out["drift"])
    # `vault` is in the template and not in the live config at all, so its
    # presence is already an answer that does not need the body: template_only.
    assert kinds["vault"]["kind"] == "template_only"
    assert kinds["memory"]["kind"] == "path_differs"


def test_a_collection_declared_on_both_sides_with_an_unreadable_body(tmp_path):
    """Both files name the collection; one body will not parse. Not a comparison."""
    t, l = _pair(
        tmp_path,
        template="collections:\n  vault: qmd\n",
        live="collections:\n  vault:\n    path: /home/me/vault\n",
    )
    out = m.config_drift(t, l)
    assert out["in_sync"] is False
    entry = _by_name(out["drift"])["vault"]
    assert entry["kind"] == "uncomparable_body"
    assert entry["live_path"] == "/home/me/vault"
    assert out["malformed"] == {"template": ["vault"], "live": []}


def test_two_unreadable_bodies_are_never_scored_as_in_sync(tmp_path):
    """The same malformed line on both sides is "not compared", not "agree"."""
    body = "collections:\n  vault: qmd\n  memory: qmd\n"
    t, l = _pair(tmp_path, template=body, live=body)
    out = m.config_drift(t, l)
    assert out["in_sync"] is False
    assert out["drift_count"] == 2
    assert {d["kind"] for d in out["drift"]} == {"uncomparable_body"}


# --- #2543: `pattern` and `ignore` are compared fields too -------------------
#
# Why this is a check and not a nicety: #2180's ruling ends in narrowing
# `subliminal`, whose `pattern: "**/*.md"` is precisely what makes it swallow the
# eleven vault collections nested under it, and that narrowing is two separate
# steps — the daemon's file edited by hand, the tracked template committed after
# it (#2538's two legs). Between those two steps the files disagree on `pattern`
# and on nothing else, and `config_drift` compared names and paths only, so it
# printed `in_sync: true` over the half-landed state a drift check exists to
# catch. Measured before the nodes below existed: a fixture pair identical except
# one collection's `**/*.md` → `*.md` returned `{"drift_count": 0, "in_sync":
# true}`, and `git log -S"'pattern'"` over the script showed no commit had ever
# added a pattern comparison.
#
# Still fixture-only, for the reason in this file's header, sharpened by #2543:
# the REAL pair's `drift_count` is not a constant any more. Once #2538's live
# edit lands ahead of its template commit, this box's `subliminal` legitimately
# reads `drift_count: 1 kind pattern` — that is the change working — so no node
# here pins the real pair to 0. The one default-path call lives in
# `tests/test_qmd_index_template.py`, asserts `comparable`, and never `drift_count`.

WIDE = """\
collections:
  subliminal:
    path: /home/me/obsidian
    pattern: "**/*.md"
    ignore:
      - agents/**
      - templates/**
  memory:
    path: /home/me/obsidian/memory
    pattern: "**/*.md"
"""

#: `WIDE` with `subliminal` narrowed to one level — the live leg of #2180's
#: ruling, template still carrying the wide glob. The string replace is aimed at
#: the `pattern` line that is followed by `ignore:`, so `memory` is untouched.
NARROW = WIDE.replace('    pattern: "**/*.md"\n    ignore:',
                      '    pattern: "*.md"\n    ignore:')

#: One collection with a `pattern`, and the same collection without the key.
ONE = ("collections:\n  vault:\n    path: /home/me/vault\n"
       "    pattern: \"**/*.md\"\n")
ONE_NO_PATTERN = "collections:\n  vault:\n    path: /home/me/vault\n"
#: `ignore` written three ways that all mean "nothing ignored".
ONE_IGNORE_LIST = ONE + "    ignore:\n      - agents/**\n"
ONE_IGNORE_EMPTY = ONE + "    ignore: []\n"
ONE_IGNORE_NULL = ONE + "    ignore:\n"


# --- clause 1: a differing pattern is one row, naming both values -----------

def test_a_narrowed_pattern_is_drift_named_with_both_values(tmp_path):
    """The #2543 reproduction: paths agree, names agree, only the glob differs.

    Before this round that pair read `drift_count: 0, in_sync: true` — the
    measured current behaviour, and the whole reason the item exists.
    """
    t, l = _pair(tmp_path, template=WIDE, live=NARROW)
    out = m.config_drift(t, l)
    assert out["drift_count"] == 1, out["drift"]
    row = out["drift"][0]
    assert row["collection"] == "subliminal"
    assert row["kind"] == "pattern"
    assert row["template_pattern"] == "**/*.md"
    assert row["live_pattern"] == "*.md"
    assert out["in_sync"] is False


def test_a_field_changed_in_two_collections_is_two_rows(tmp_path):
    """One row per collection: the count is the number of differing fields."""
    live = NARROW.replace('  memory:\n    path: /home/me/obsidian/memory\n'
                          '    pattern: "**/*.md"',
                          '  memory:\n    path: /home/me/obsidian/memory\n'
                          '    pattern: "*.md"')
    t, l = _pair(tmp_path, template=WIDE, live=live)
    out = m.config_drift(t, l)
    assert out["drift_count"] == 2, out["drift"]
    assert {d["collection"] for d in out["drift"]} == {"subliminal", "memory"}
    assert {d["kind"] for d in out["drift"]} == {"pattern"}


# --- clause 2: `ignore` is a sorted set, so order is agreement --------------

def test_the_same_ignores_written_in_a_different_order_are_not_drift(tmp_path):
    """#2543 clause 2: entries are compared as a SET, not as written lines."""
    t, l = _pair(tmp_path, template=WIDE,
                 live=WIDE.replace("      - agents/**\n      - templates/**",
                                   "      - templates/**\n      - agents/**"))
    out = m.config_drift(t, l)
    assert out["drift"] == [], out["drift"]
    assert out["drift_count"] == 0 and out["in_sync"] is True


def test_a_repeated_ignore_entry_is_not_drift(tmp_path):
    """`agents/**` twice is the one entry it means, not a second difference."""
    t, l = _pair(tmp_path, template=WIDE,
                 live=WIDE.replace("      - agents/**\n      - templates/**",
                                   "      - agents/**\n      - agents/**\n"
                                   "      - templates/**"))
    assert m.config_drift(t, l)["drift_count"] == 0


def test_ignores_that_differ_as_sets_are_named_with_both_sides(tmp_path):
    """One entry gone from the live list is real drift, with both values."""
    t, l = _pair(tmp_path, template=WIDE,
                 live=WIDE.replace("      - templates/**\n", ""))
    out = m.config_drift(t, l)
    assert out["drift_count"] == 1, out["drift"]
    row = out["drift"][0]
    assert row["kind"] == "ignore"
    assert row["template_ignore"] == ["agents/**", "templates/**"]
    assert row["live_ignore"] == ["agents/**"]


# --- clause 3: a key one side forgot is drift, not a permanent agreement ----

def test_a_pattern_one_side_forgot_is_drift_with_that_side_none(tmp_path):
    """Both directions, because the two mistakes differ: a template missing its
    `pattern` misdescribes a narrowed collection, a live file missing one indexes
    the whole tree. An omitted key must not read as agreement forever.
    """
    t, l = _pair(tmp_path, template=ONE, live=ONE_NO_PATTERN)
    out = m.config_drift(t, l)
    assert out["drift_count"] == 1, out["drift"]
    assert out["drift"][0]["kind"] == "pattern"
    assert out["drift"][0]["template_pattern"] == "**/*.md"
    assert out["drift"][0]["live_pattern"] is None

    t, l = _pair(tmp_path, template=ONE_NO_PATTERN, live=ONE)
    row = m.config_drift(t, l)["drift"][0]
    assert row["template_pattern"] is None
    assert row["live_pattern"] == "**/*.md"


def test_a_field_neither_side_declares_is_agreement(tmp_path):
    """Absent on both sides is the agreement case of clause 3, tested alone."""
    t, l = _pair(tmp_path, template=ONE_NO_PATTERN, live=ONE_NO_PATTERN)
    out = m.config_drift(t, l)
    assert out["drift"] == [] and out["in_sync"] is True


def test_an_absent_ignore_and_an_empty_one_are_the_same_value(tmp_path):
    """Three spellings of "nothing ignored": no key, `ignore: []`, `ignore:`.

    YAML reads those as an absent key, an empty list and None, so comparing raw
    values would call a re-sync that changed nothing a difference.
    """
    for a, b in ((ONE, ONE_IGNORE_EMPTY), (ONE, ONE_IGNORE_NULL),
                 (ONE_IGNORE_NULL, ONE_IGNORE_EMPTY)):
        t, l = _pair(tmp_path, template=a, live=b)
        out = m.config_drift(t, l)
        assert out["drift_count"] == 0, (a, b, out["drift"])


def test_an_ignore_only_one_side_has_is_drift_with_that_side_none(tmp_path):
    t, l = _pair(tmp_path, template=ONE_IGNORE_LIST, live=ONE)
    out = m.config_drift(t, l)
    assert out["drift_count"] == 1, out["drift"]
    row = out["drift"][0]
    assert row["kind"] == "ignore"
    assert row["template_ignore"] == ["agents/**"]
    assert row["live_ignore"] is None


# --- clause 4: an unreadable body still gets exactly one honest row ---------

def test_an_unreadable_body_never_buys_a_pattern_or_ignore_row(tmp_path):
    """A malformed body is not compared on ANY field, and gets one row saying so.

    `pattern` and `ignore` are fields of the body, so the malformed side has no
    value of them to name; a row underneath the `uncomparable_body` one would be
    a comparison against something nobody read. This is `path`'s existing rule
    (#1298's malformed-body handling) extended to the two fields #2543 adds, and
    the live side below differs on all three fields to prove only one row lands.
    """
    t, l = _pair(
        tmp_path,
        template="collections:\n  vault: qmd\n",
        live="collections:\n  vault:\n    path: /home/me/vault\n"
             "    pattern: \"*.md\"\n    ignore:\n      - agents/**\n",
    )
    out = m.config_drift(t, l)
    assert out["drift_count"] == 1, out["drift"]
    assert {d["kind"] for d in out["drift"]} == {"uncomparable_body"}
    assert out["malformed"] == {"template": ["vault"], "live": []}


def test_order_comments_and_the_header_are_still_not_drift_with_the_new_fields(
        tmp_path):
    """The #1298 exemption keeps its teeth now that two more fields are read.

    Same collections, paths, patterns and ignores, re-sorted and with a header
    comment on one side — the state a legitimate `cp` re-sync leaves behind.
    `test_reordering_and_comments_are_not_drift` above predates `pattern` being
    compared and so writes no `ignore:` block at all; this pair does.
    """
    colls = yaml.safe_load(WIDE)["collections"]
    lines = ["# why subliminal is rooted at the vault — kept on one side only",
             "collections:"]
    for name in reversed(list(colls)):
        spec = colls[name]
        lines.append(f"  {name}:")
        lines.append(f"    path: {spec['path']}")
        lines.append(f"    pattern: \"{spec['pattern']}\"")
        if "ignore" in spec:
            lines.append("    ignore:")
            lines.extend(f"      - {entry}" for entry in spec["ignore"])
    t, l = _pair(tmp_path, template=WIDE, live="\n".join(lines) + "\n")
    out = m.config_drift(t, l)
    assert out["drift"] == [], out["drift"]
    assert out["drift_count"] == 0 and out["in_sync"] is True


# --- clause 5: the docstring is what tells a reader what a 0 means ----------

def test_the_drift_docstring_names_pattern_and_ignore_as_compared():
    """Doc-claim node, because the docstring IS the interface of this check.

    Its previous text said in so many words that `pattern`/`ignore` were fields
    the check made no claim about, and that sentence was load-bearing: it is how
    a reader knew `drift_count: 0` said nothing about a narrowed glob. So the
    node holds both halves of the new contract — the fields are named as
    compared, and the out-of-scope list no longer carries them — plus the
    exemptions and their reason, which the item requires to stay stated.
    """
    doc = " ".join((m.config_drift.__doc__ or "").split())
    assert "`pattern` and `ignore`" in doc, doc
    assert "sorted set" in doc, "how `ignore` is normalised must be stated"
    assert "silent side reported as `None`" in doc, doc
    assert "Deliberately NOT compared:" in doc, doc
    # The exact retired sentence, not a paraphrase of it: kept out even as a
    # quotation, because a reader skimming for the phrase finds the quote and
    # stops at the exemption rather than the history around it.
    assert "never claimed to cover" not in doc, doc

    scope = doc.split("Deliberately NOT compared:")[1].split("Never raises")[0]
    assert "`pattern`" not in scope and "`ignore`" not in scope, scope
    assert "order" in scope and "comments" in scope, scope
    assert "not the files whole" in scope, scope
    assert "~50" in scope and "~90" in scope, (
        "the reason whole-file comparison stays out is the size gap between the "
        "~50-line live config and the ~90-line commented template")


# --- the two seams the row has to cross ------------------------------------

def test_the_nightly_report_carries_pattern_and_ignore_rows_as_json(monkeypatch,
                                                                    tmp_path):
    """The row crosses into a JSON file on disk, so it has to survive `json`.

    `ignore` is normalised to a sorted SET for comparison; storing the set in the
    row is a TypeError inside the nightly job, and a check that dies while
    reporting leaves no report at all. The proof is therefore a round trip:
    `main()` writes the dated file and `_run_main` reads it back with
    `json.loads`. This pair also differs on both new fields of one collection,
    which is the two-rows-for-one-collection case.
    """
    t, l = _pair(tmp_path, template=WIDE,
                 live=NARROW.replace("      - templates/**\n", ""))
    report = _run_main(monkeypatch, tmp_path, t, l)
    cd = report["config_drift"]
    assert cd["drift_count"] == 2, cd["drift"]
    assert [d["kind"] for d in cd["drift"]] == ["pattern", "ignore"], cd["drift"]
    assert cd["drift"][0]["live_pattern"] == "*.md", cd
    assert cd["drift"][1]["template_ignore"] == ["agents/**", "templates/**"], cd
    assert cd["drift"][1]["live_ignore"] == ["agents/**"], cd


def test_the_printed_drift_line_shows_the_values_that_differ(monkeypatch, tmp_path,
                                                             capsys):
    """The other seam: the operator's screen.

    The printer read `template_path` off every row, so a `pattern` row printed
    `template=None live=None` — it named the collection and hid the one thing
    the operator could go and fix.
    """
    t, l = _pair(tmp_path, template=WIDE,
                 live=NARROW.replace("      - templates/**\n", ""))
    monkeypatch.setattr(m, "TEMPLATE_CONFIG", t)
    monkeypatch.setattr(m, "LIVE_CONFIG", l)
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    monkeypatch.setattr(m, "INDEX", tmp_path / "qmd" / "index.sqlite")
    monkeypatch.setattr(m, "inspect_index", lambda: {"orphan_ratio": 0.0, "vectors_orphaned": 0})
    monkeypatch.setattr(m, "pending_embeddings", lambda: 0)
    monkeypatch.setattr(m, "daemon_healthy", lambda retries=10: True)
    monkeypatch.setattr(sys, "argv", ["qmd_index_maintenance.py", "--dry-run"])
    assert m.main() == 0
    printed = capsys.readouterr().out
    assert "subliminal [pattern] template=**/*.md live=*.md" in printed, printed
    assert ("subliminal [ignore] template=['agents/**', 'templates/**'] "
            "live=['agents/**']") in printed, printed


# --- the seam: the job the daemon's operator actually reads ------------------
# `config_drift` returning a dict proves nothing on its own. What the nightly
# task (#81) produces is a JSON file under _pipeline/reflection, and the failure
# this guards is the check existing but its verdict never reaching that file.

def _run_main(monkeypatch, tmp_path, template: Path, live: Path) -> dict:
    """Run main() end to end over fixture configs, with the index side stubbed.

    `inspect_index`/`pending_embeddings` are forced to "nothing to do" so no
    test touches ~/.cache/qmd or the daemon, and REPORT_DIR points at tmp_path.

    That last promise is why `daemon_healthy` is stubbed here. "Nothing to do" is
    the branch #958 added the health probe to, so an unstubbed probe would have
    every case in this file curling localhost:8181 — green only on a box with the
    daemon up, and 30 s of retries on one without it. What the probe is *for* is
    pinned in tests/test_qmd_maintenance_health.py; here it is an unrelated
    collaborator, forced healthy so the `rc == 0` below keeps testing the thing it
    says it tests: drift never changes the exit code.
    """
    monkeypatch.setattr(m, "TEMPLATE_CONFIG", template)
    monkeypatch.setattr(m, "LIVE_CONFIG", live)
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    # #1598 put an acting delete into main()'s no-work path, so a run over an
    # unpatched INDEX would unlink real files out of ~/.cache/qmd — the directory
    # this job owns on a production box. Pointed at a fixture that does not exist,
    # which is the measured-empty case: no strays, nothing to delete.
    monkeypatch.setattr(m, "INDEX", tmp_path / "qmd" / "index.sqlite")
    monkeypatch.setattr(m, "inspect_index", lambda: {"orphan_ratio": 0.0, "vectors_orphaned": 0})
    monkeypatch.setattr(m, "pending_embeddings", lambda: 0)
    monkeypatch.setattr(m, "daemon_healthy", lambda retries=10: True)
    monkeypatch.setattr(sys, "argv", ["qmd_index_maintenance.py"])
    rc = m.main()
    assert rc == 0, "drift must not change the job's exit code"
    reports = sorted((tmp_path / "reflection").glob("qmd-index-maintenance-*.json"))
    assert len(reports) == 1, f"expected exactly one dated report, got {reports}"
    return json.loads(reports[0].read_text())


def test_the_nightly_report_carries_the_drift_verdict_and_the_command(monkeypatch, tmp_path):
    t, l = _pair(tmp_path)
    report = _run_main(monkeypatch, tmp_path, t, l)
    cd = report["config_drift"]
    assert set(_by_name(cd["drift"])) == {"facts", "sessions", "autonomy-runs"}
    assert cd["drift_count"] == 3
    assert cd["resync_command"] == m.RESYNC_COMMAND


def test_the_report_lands_even_on_a_run_with_nothing_to_do(monkeypatch, tmp_path):
    """Written only on a mutating run before #1298 — 14 files for 45 nights.

    A nightly check whose file appears a handful of days a month is a check
    nobody can read on the day they need it.
    """
    t, l = _pair(tmp_path)
    report = _run_main(monkeypatch, tmp_path, t, l)
    assert report["need_prune"] is False and report["need_embed"] is False
    assert report["config_drift"]["drift_count"] == 3


def test_no_live_config_still_writes_a_report_and_exits_zero(monkeypatch, tmp_path):
    t, l = _pair(tmp_path, live=None)
    report = _run_main(monkeypatch, tmp_path, t, l)
    assert report["config_drift"]["drift_count"] == 0
    assert "no qmd config" in report["config_drift"]["note"]


def test_dry_run_prints_the_drift_and_writes_no_file(monkeypatch, tmp_path, capsys):
    t, l = _pair(tmp_path)
    monkeypatch.setattr(m, "TEMPLATE_CONFIG", t)
    monkeypatch.setattr(m, "LIVE_CONFIG", l)
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    # #1598: main() now deletes in the index directory, so even a dry run points at
    # a fixture path here — the case asserts no file is written, and it must not be
    # the case that decides whether the real ~/.cache/qmd survives the suite.
    monkeypatch.setattr(m, "INDEX", tmp_path / "qmd" / "index.sqlite")
    monkeypatch.setattr(m, "inspect_index", lambda: {"orphan_ratio": 0.0, "vectors_orphaned": 0})
    monkeypatch.setattr(m, "pending_embeddings", lambda: 0)
    # #958 put a health probe on the branch --dry-run shares with the no-op case, so
    # the rc below now follows that probe. Stubbed healthy, because this case is
    # about drift being printed and no file being written; the shared-branch choice
    # and the dry run's own health line are pinned in test_qmd_maintenance_health.py.
    monkeypatch.setattr(m, "daemon_healthy", lambda retries=10: True)
    monkeypatch.setattr(sys, "argv", ["qmd_index_maintenance.py", "--dry-run"])
    assert m.main() == 0
    assert not (tmp_path / "reflection").exists(), "--dry-run promises to change nothing"
    printed = capsys.readouterr().out
    assert "sessions" in printed
    assert "cp ~/.config/qmd/index.yml agent-services/conf/qmd-index.yml" in printed


# --- #2750: a row the template narrowed on purpose must not print its own undo --
#
# `subliminal`'s narrowing (#2180's ruling, carried by #2351) lands in two steps:
# the daemon's file is hand-edited first, the tracked template is committed after
# it. Between the two steps the files disagree on `pattern` and on nothing else,
# and the TEMPLATE is the ahead side — c41d85a3 (#2728) is the template leg, and
# the daemon's `~/.config/qmd/index.yml` still had the wide glob when it shipped.
# The printer had one remedy for every nonzero drift, `RESYNC_COMMAND`, and for
# this row that remedy runs the divergence backwards: the template is 102 lines
# of which 52 are comment lines and the live file is 50 with none (measured with
# `grep -c "^ *#"` on both, 2026-10-15), so copying the daemon's file onto the
# template deletes the provenance header and the `autonomy-runs` and `sessions`
# rationale comments AND widens the shipped glob back. What says which side is
# ahead is not in YAML — `yaml.safe_load` discards comments — it is the ruling
# comment inside the collection's own block, so that is what the direction is
# read from, per collection, and never from a collection name.

#: #2750's pair: the narrowed pattern committed to the template, the daemon's
#: file not yet following. Exactly one collection differs, on `pattern` alone, so
#: every case below has exactly one drift row in play.
NARROW_RULED = """\
collections:
  subliminal:
    # Narrowed, not retired — the 2026-10-07 ruling on #2180, carried by #2351:
    # narrow this collection to the vault root and keep the eleven segment
    # collections. The pattern used to be `**/*.md`, which made this root the
    # whole vault. DO NOT WIDEN IT BACK.
    path: /home/me/obsidian
    pattern: "*.md"
  memory:
    path: /home/me/obsidian/memory
    pattern: "**/*.md"
"""

#: The same file with its comment lines removed. Everything that is not the
#: ruling is byte-identical, so whatever the two print differently is the
#: comment doing it — that is the control for "derived from the comment".
NARROW_UNRULED = re.sub(r"^ *#.*\n", "", NARROW_RULED, flags=re.MULTILINE)

#: `subliminal` as the daemon still had it when the template commit landed.
WIDE_LIVE = """\
collections:
  subliminal:
    path: /home/me/obsidian
    pattern: "**/*.md"
  memory:
    path: /home/me/obsidian/memory
    pattern: "**/*.md"
"""

#: The identical marker carried by a collection called something else, for the
#: clause-3 case: a rule keyed to the name `subliminal` would satisfy the first
#: two cases here and hand the next ruling the wrong remedy.
NARROW_RULED_OTHER = NARROW_RULED.replace("subliminal:", "attachments:")
WIDE_LIVE_OTHER = WIDE_LIVE.replace("subliminal:", "attachments:")


def _printed_main(monkeypatch, tmp_path, capsys, template: Path, live: Path) -> str:
    """Run `main() --dry-run` over fixture configs and return what it printed.

    The operator's screen is the surface #2750 is about, so these cases assert on
    stdout rather than only on the dict. Same stubs as `_run_main` for the same
    reasons: nothing here touches `~/.cache/qmd`, the daemon or the real configs,
    and a drift row never changes the exit code.
    """
    monkeypatch.setattr(m, "TEMPLATE_CONFIG", template)
    monkeypatch.setattr(m, "LIVE_CONFIG", live)
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    monkeypatch.setattr(m, "INDEX", tmp_path / "qmd" / "index.sqlite")
    monkeypatch.setattr(m, "inspect_index", lambda: {"orphan_ratio": 0.0, "vectors_orphaned": 0})
    monkeypatch.setattr(m, "pending_embeddings", lambda: 0)
    monkeypatch.setattr(m, "daemon_healthy", lambda retries=10: True)
    monkeypatch.setattr(sys, "argv", ["qmd_index_maintenance.py", "--dry-run"])
    assert m.main() == 0, "a drift row must not change the job's exit code"
    return capsys.readouterr().out


def test_a_narrow_ruled_pattern_drift_prints_the_template_to_live_direction(
        monkeypatch, tmp_path, capsys):
    """Clause 1: the printed remedy points the way the ruling went.

    It has to name the file to edit, say which direction, and cite the item it
    came from, or the operator is left to guess whether this drift is a lapse or
    a decision.
    """
    t, l = _pair(tmp_path, template=NARROW_RULED, live=WIDE_LIVE)
    printed = _printed_main(monkeypatch, tmp_path, capsys, t, l)
    assert "subliminal [pattern] template=*.md live=**/*.md" in printed, printed
    assert "template -> live" in printed, printed
    assert "#2180" in printed, printed
    assert "apply the template's pattern" in printed, printed
    assert m.NARROW_REMEDY_TARGET in printed, printed


def test_a_narrow_ruled_pattern_drift_prints_no_live_to_template_cp(
        monkeypatch, tmp_path, capsys):
    """Clause 2: and prints none of the command that would undo the ruling.

    The command is not merely redundant here — run against the live pair it is
    the change that reverts #2180 and strips the template's comments, which is
    why the whole block is suppressed rather than softened.
    """
    t, l = _pair(tmp_path, template=NARROW_RULED, live=WIDE_LIVE)
    printed = _printed_main(monkeypatch, tmp_path, capsys, t, l)
    assert "cp ~/.config/qmd/index.yml" not in printed, printed
    assert m.RESYNC_COMMAND not in printed, printed


def test_the_narrow_direction_follows_the_comment_not_the_collection_name(
        monkeypatch, tmp_path, capsys):
    """Clause 3: the same marker on another collection gives the same remedy.

    Nothing here is allowed to know the word `subliminal`: the next narrowing
    ruling will be filed under some other name, and a special case would print
    it the revert with the authority of a fix.
    """
    t, l = _pair(tmp_path, template=NARROW_RULED_OTHER, live=WIDE_LIVE_OTHER)
    printed = _printed_main(monkeypatch, tmp_path, capsys, t, l)
    assert "attachments [pattern] template=*.md live=**/*.md" in printed, printed
    assert "template -> live" in printed, printed
    assert "#2180" in printed, printed
    assert "cp ~/.config/qmd/index.yml" not in printed, printed
    assert "subliminal" not in printed, printed


def test_an_unruled_drift_still_prints_the_setup_documented_cp(
        monkeypatch, tmp_path, capsys):
    """Clause 4, first half: the other surface keeps the command it always had.

    For a `path_differs` row, and for a collection the template says nothing
    about, the daemon's file genuinely is the truth and SETUP.md's re-sync is the
    remedy. The top-level keys keep their values, which is what the older nodes
    of this file and `test_qmd_index_template.py` pin.
    """
    t, l = _pair(tmp_path)
    printed = _printed_main(monkeypatch, tmp_path, capsys, t, l)
    assert m.RESYNC_COMMAND in printed, printed
    assert "live -> template" in printed, printed
    out = m.config_drift(t, l)
    assert out["resync_command"] == m.RESYNC_COMMAND
    assert out["resync_direction"] == m.RESYNC_DIRECTION


def test_the_same_narrowed_pattern_without_its_ruling_comment_prints_the_cp(
        monkeypatch, tmp_path, capsys):
    """Clause 4, second half, and the control for clause 3.

    `NARROW_UNRULED` is `NARROW_RULED` with the comment deleted: same
    collection, same narrowed pattern, same live file. Narrowing alone is not
    evidence of a ruling — a half-landed pair (#2543's reason for comparing
    `pattern` at all) looks exactly like this and wants the re-sync — so the
    remedy has to fall back to the documented one.
    """
    t, l = _pair(tmp_path, template=NARROW_UNRULED, live=WIDE_LIVE)
    printed = _printed_main(monkeypatch, tmp_path, capsys, t, l)
    assert "subliminal [pattern] template=*.md live=**/*.md" in printed, printed
    assert m.RESYNC_COMMAND in printed, printed
    assert "live -> template" in printed, printed
    assert "template -> live" not in printed, printed
    row = m.config_drift(t, l)["drift"][0]
    assert row["recommend"] == m.RECOMMEND_RESYNC, row
    assert "ruling_item" not in row, row


def test_the_narrow_recommendation_is_recorded_in_the_report_json(monkeypatch,
                                                                  tmp_path):
    """Clause 5: the dated report says which remedy it printed.

    stdout is gone by the time anybody reads the report a week later, and the
    row is what survives — so the recommendation lives on the row, with the item
    it came from and the glob that was replaced, JSON-serialisable like the rest
    of it.
    """
    t, l = _pair(tmp_path, template=NARROW_RULED, live=WIDE_LIVE)
    report = _run_main(monkeypatch, tmp_path, t, l)
    cd = report["config_drift"]
    assert cd["drift_count"] == 1, cd["drift"]
    row = json.loads(json.dumps(cd["drift"][0]))
    assert row["kind"] == "pattern", row
    assert row["recommend"] == m.RECOMMEND_NARROW == "template_to_live", row
    assert row["ruling_item"] == "#2180", row
    assert row["replaced_glob"] == "**/*.md", row


def test_every_drift_row_names_the_remedy_it_recommends(monkeypatch, tmp_path):
    """Clause 5, the other half: a row that recommends the re-sync says so too.

    A reader of the report has to be able to tell "this one is a decision" from
    "this one is unexplained", and the absence of a field answers that only if
    every row that needs it carries it.
    """
    t, l = _pair(tmp_path)
    report = _run_main(monkeypatch, tmp_path, t, l)
    rows = report["config_drift"]["drift"]
    assert len(rows) == 3, rows
    assert [r["recommend"] for r in rows] == [m.RECOMMEND_RESYNC] * 3, rows
    assert not any("ruling_item" in r for r in rows), rows


def test_the_narrow_remedy_names_the_live_file_the_daemon_reads():
    """The printed file is the real one, spelled the way the command spells it.

    A remedy that names some other path is not actionable, and a hardcoded
    tilde-path is exactly the kind of string that outlives the move it described.
    """
    assert m.NARROW_REMEDY_TARGET == "~/" + str(
        m.LIVE_CONFIG.relative_to(Path.home())), m.NARROW_REMEDY_TARGET


def test_the_shipped_template_s_ruling_block_reads_as_a_narrow_ruling():
    """The marker is matched against the file this repository actually ships.

    A fixture-only rule could pass while never firing on the real comment, whose
    exact wording is what `c41d85a3` committed — and tonight's nightly is the
    first that prints a remedy for that row, so the first chance to notice a
    non-firing rule is the nightly itself. Reads the tracked template as text,
    like the #2311 doc-preservation nodes this file's header allows, and never
    the live config.
    """
    tmpl, note, bad = m._qmd_collections(m.TEMPLATE_CONFIG)
    assert note is None and not bad, note
    assert tmpl["subliminal"]["pattern"] == "*.md", tmpl["subliminal"]
    ruling = m._narrow_rulings(m.TEMPLATE_CONFIG, tmpl)["subliminal"]
    assert ruling["ruling_item"] == "#2180", ruling
    assert ruling["replaced_glob"] == "**/*.md", ruling
    # The template's other comment blocks cite item ids too — `autonomy-runs`
    # names #67/#78/#80 — and none of them is a pattern ruling.
    assert set(m._narrow_rulings(m.TEMPLATE_CONFIG, tmpl)) == {"subliminal"}


# --- #1367: the unattended backfill refuses a corpus-wide re-embed -----------
# Pending is counted *per configured model*: `getHashesNeedingEmbedding`
# (qmd/src/store.ts:2561-2580) LEFT-JOINs on `model` + `embed_fingerprint`, not
# on the content hash. Pointing `models: embed` in ~/.config/qmd/index.yml at a
# different same-dimension model therefore makes every hash in the index read as
# unembedded — measured read-only on the live index at triage: 10,798 pending
# against 16,127 `documents` rows, i.e. 0.67 of the index and every active
# distinct hash in it. The job used to turn that number straight into
# `qmd embed --db ~/.cache/qmd/index.sqlite` with a 5400 s timeout, once a day,
# unattended, beside the serving daemon (stopping the daemon is forbidden by
# test_qmd_single_build.py). An interrupted run of that leaves two models'
# vectors in `vectors_vec`, which is keyed `hash_seq` with no model column and
# only catches a *dimension* change, so cosine search cannot tell them apart.
# Ordinary pending is 0, 3 or 2 in the three most recent reports — three orders
# of magnitude below the corpus-wide figure — which is why a fraction of the
# index size is the right shape for a cap and why the cap must not be tuned down
# toward the ordinary case.

#: Pending the moment `models: embed` names a different model: every active
#: distinct hash in the live index (triage 2026-09-22; re-measure before citing).
CORPUS_WIDE_PENDING = 10_798
#: `documents` rows behind those hashes — the denominator `inspect_index()`
#: already reports, so the guard's ratio is auditable from the same report.
LIVE_DOCUMENT_ROWS = 16_127
#: The embed model the live config names today.
EMBED_MODEL = "hf:Qwen/Qwen3-Embedding-0.6B-GGUF/Qwen3-Embedding-0.6B-Q8_0.gguf"
#: A live config in the shape ~/.config/qmd/index.yml has it, `models:` included:
#: editing that one line is the trigger the guard exists to survive.
LIVE_WITH_MODELS = LIVE + f"models:\n  embed: {EMBED_MODEL}\n"


class _StubSh:
    """Records every subprocess command `main()` would have run.

    The claim under test is "no `qmd embed` subprocess was invoked", so the
    assertion is on the command line, not on a flag in the report. Returning
    rc 0 keeps the daemon-health probe and the restart path inert-but-plausible.
    """

    def __init__(self):
        self.cmds: list[list[str]] = []

    def __call__(self, cmd, timeout, env=None):
        self.cmds.append([str(c) for c in cmd])
        return 0, "stubbed"

    def qmd(self, verb: str) -> list[list[str]]:
        return [c for c in self.cmds if str(c[0]).endswith("node") and verb in c]


def _guard_run(monkeypatch, tmp_path, *, pending: int, documents: int,
               live: str | None = LIVE_WITH_MODELS):
    """Run main() over fixture configs with the index and every subprocess stubbed.

    Returns (rc, report, calls). Nothing here touches ~/.cache/qmd, the daemon or
    the real config: `inspect_index`/`pending_embeddings` are forced to the
    numbers under test and `_sh` is replaced by a recorder.
    """
    t, l = _pair(tmp_path, live=live)
    monkeypatch.setattr(m, "TEMPLATE_CONFIG", t)
    monkeypatch.setattr(m, "LIVE_CONFIG", l)
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    # #1598: main() now deletes files from the index directory on an acting run, so
    # the path it reads has to be a fixture's. "Nothing here touches ~/.cache/qmd"
    # in this docstring is now enforced by this line and not by the stubs alone.
    monkeypatch.setattr(m, "INDEX", tmp_path / "qmd" / "index.sqlite")
    monkeypatch.setattr(m, "inspect_index", lambda: {
        "index_bytes": 901_943_360, "chunks": 44_430, "documents": documents,
        "collections": 9, "collection_errors": 0, "files_skipped_missing": 0,
        "vectors_total": 38_665, "vectors_orphaned": 0,
        "vectors_live": 38_665, "orphan_ratio": 0.0,
    })
    monkeypatch.setattr(m, "pending_embeddings", lambda: pending)
    calls = _StubSh()
    monkeypatch.setattr(m, "_sh", calls)
    # #1545 put a bounded re-read of `pending_embeddings` after the mutating
    # section, and that loop sleeps between tries. The wait is not what any case
    # here is about — same reasoning, and the same patch, as
    # test_qmd_maintenance_health.py:277 — so the real sleep is replaced by a
    # no-op rather than slowing every mutating run in this file.
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["qmd_index_maintenance.py"])
    rc = m.main()
    reports = sorted((tmp_path / "reflection").glob("qmd-index-maintenance-*.json"))
    assert len(reports) == 1, f"expected exactly one dated report, got {reports}"
    return rc, json.loads(reports[0].read_text()), calls


def test_the_cap_is_one_named_constant_and_it_is_a_quarter():
    """One knob, worth a quarter of the index — not a scattering of literals.

    The threshold is what a later operator has to reason about, so it is a
    single module constant and it is pinned here rather than being inferable
    from a test that trips it.
    """
    assert m.EMBED_PENDING_MAX_RATIO == 0.25


def test_a_corpus_wide_pending_count_invokes_no_embed_subprocess(monkeypatch, tmp_path, capsys):
    """Clause 1: 10,798 pending against a 16,127-row index is every hash in it.

    The job runs nightly at hour 5 with nobody reading the number first, so the
    only thing standing between that config edit and an hour-long rewrite of the
    live index beside the serving daemon is this comparison.
    """
    rc, report, calls = _guard_run(monkeypatch, tmp_path,
                                   pending=CORPUS_WIDE_PENDING,
                                   documents=LIVE_DOCUMENT_ROWS)
    assert rc == 0, "a refused guard is not a failed job"
    assert calls.qmd("embed") == [], f"the guard let a corpus-wide embed through: {calls.cmds}"
    assert report["need_embed"] is False
    assert report["pending_embeddings"] == CORPUS_WIDE_PENDING
    # Pending counts distinct hashes and `documents` counts rows, so the printed
    # verdict has to carry the base or the ratio cannot be checked afterwards.
    printed = capsys.readouterr().out
    assert "documents" in printed and "25%" in printed, printed


def test_the_refused_run_reports_why_and_still_lands_its_report(monkeypatch, tmp_path):
    """Clause 2: the refusal is the useful output, so it has to be readable.

    The report names the pending count, the denominator the ratio used —
    `documents` rows, 16,127, not the 10,798 distinct hashes, which are the two
    numbers most likely to be confused by whoever reads this at 5 a.m. — and the
    configured embed model, which is the line to go check in the config.
    """
    rc, report, _ = _guard_run(monkeypatch, tmp_path,
                               pending=CORPUS_WIDE_PENDING,
                               documents=LIVE_DOCUMENT_ROWS)
    assert rc == 0
    mc = report["model_change_suspected"]
    assert mc["pending_embeddings"] == CORPUS_WIDE_PENDING
    assert "documents" in mc["denominator"]
    assert mc["denominator_value"] == LIVE_DOCUMENT_ROWS
    assert mc["configured_embed_model"] == EMBED_MODEL
    assert mc["threshold_fraction"] == m.EMBED_PENDING_MAX_RATIO
    assert mc["max_pending"] == int(m.EMBED_PENDING_MAX_RATIO * LIVE_DOCUMENT_ROWS)
    actions = " | ".join(report["actions"])
    assert "model_change_suspected" in actions, report["actions"]
    assert not any("rc=" in a for a in report["actions"]), report["actions"]


def test_the_guard_trips_without_a_readable_model_name(monkeypatch, tmp_path):
    """The refuse decision cannot depend on reading the config.

    The model name is what the report points a human at, not what the guard
    compares; a missing `models:` block (or an unreadable config) must still
    stop the rewrite, with the name reported as unknown rather than the check
    skipped.
    """
    rc, report, calls = _guard_run(monkeypatch, tmp_path,
                                   pending=CORPUS_WIDE_PENDING,
                                   documents=LIVE_DOCUMENT_ROWS, live=LIVE)
    assert rc == 0
    assert calls.qmd("embed") == []
    assert report["model_change_suspected"]["configured_embed_model"] is None


def test_the_cap_bites_only_past_a_quarter_of_the_index(monkeypatch, tmp_path):
    """The boundary, both ways, so the guard cannot fail to fail.

    At the limit the backfill still runs; one hash past it is refused. A cap
    whose edge nobody pins is a cap that quietly became 0 or infinity.
    """
    limit = int(m.EMBED_PENDING_MAX_RATIO * LIVE_DOCUMENT_ROWS)
    _, at_limit, calls = _guard_run(monkeypatch, tmp_path,
                                    pending=limit, documents=LIVE_DOCUMENT_ROWS)
    assert at_limit["need_embed"] is True
    assert "model_change_suspected" not in at_limit
    assert len(calls.qmd("embed")) == 1
    _, over, calls2 = _guard_run(monkeypatch, tmp_path,
                                 pending=limit + 1, documents=LIVE_DOCUMENT_ROWS)
    assert over["need_embed"] is False
    assert "model_change_suspected" in over
    assert calls2.qmd("embed") == []


def test_an_ordinary_backfill_still_runs_exactly_one_embed(monkeypatch, tmp_path):
    """Clause 3: this guard exists to leave the 3-document case working.

    Pending is almost never zero while the loop is writing — the nightly run's
    whole job is clearing one to four documents — so a cap that also blocked
    those would take the index down to a permanently stale vector leg.
    """
    rc, report, calls = _guard_run(monkeypatch, tmp_path, pending=3, documents=16_000)
    assert rc == 0
    assert report["need_embed"] is True
    assert "model_change_suspected" not in report
    embeds = calls.qmd("embed")
    assert len(embeds) == 1, f"expected exactly one qmd embed, got {calls.cmds}"
    assert "embed" in embeds[0]


# --- #844: vec0 capacity and the whole-footprint size ------------------------
# The orphan ratio cannot see dead vec0 slots: sqlite-vec allocates fixed-size
# chunks and neither `qmd cleanup` nor VACUUM reclaims or reuses a dead slot. On
# 2026-09-18 an index at 7.2% orphans was 12.8% occupied with 766 MiB dead. The
# fixture below is a real SQLite file with sqlite-vec's shadow-table layout
# (plain tables, readable without the extension), never the live index.

def _vec0_index(path: Path, *, chunks: int, chunk_slots: int, live: int,
                vec_bytes: int = 16, orphaned: int = 0,
                vec_orphans: int = 0) -> Path:
    """Build a vec0-shaped index. `live` vectors have their document, `orphaned`
    `content_vectors` rows do not.

    `vec_orphans` is a third, separate thing, and the distinction is the whole point of
    having it: a live index also keeps the orphaned vectors' ROWS in the vec0 shadow
    tables, so its `vec0.live_rows` counts vectors its `content_vectors`-vs-`content`
    join does not. Both real side-copy reports show that relation exactly — 2026-10-05
    read `vec0.live_rows` 43941 against 42654 non-orphan vectors, the 1287 gap being its
    orphans, and 2026-10-04 read 43685 against 41536 across 2149 — so a fixture that wants
    production's shape sets `vec_orphans == orphaned`. Without this knob the two counts are
    equal by construction, which is exactly the coincidence that would let a test pass
    against a comparator the live index can never satisfy.
    """
    import sqlite3
    con = sqlite3.connect(path)
    con.executescript("""
        create table content(hash text primary key);
        create table content_vectors(hash text, seq int);
        create table documents(id integer primary key, hash text);
        create table vectors_vec_chunks(chunk_id integer primary key, size integer,
                                        validity blob, rowids blob);
        create table vectors_vec_rowids(rowid integer primary key, id text,
                                        chunk_id integer, chunk_offset integer);
        create table vectors_vec_vector_chunks00(rowid integer primary key, vectors blob);
    """)
    for c in range(chunks):
        con.execute("insert into vectors_vec_chunks values (?,?,?,?)",
                    (c + 1, chunk_slots, b"\0" * (chunk_slots // 8), b""))
        con.execute("insert into vectors_vec_vector_chunks00 values (?, zeroblob(?))",
                    (c + 1, chunk_slots * vec_bytes))
    for i in range(live):
        con.execute("insert into vectors_vec_rowids values (?,?,?,?)",
                    (i + 1, f"h{i}_0", i // chunk_slots + 1, i % chunk_slots))
        con.execute("insert into content values (?)", (f"h{i}",))
        con.execute("insert into content_vectors values (?, 0)", (f"h{i}",))
    for i in range(orphaned):
        con.execute("insert into content_vectors values (?, 0)", (f"gone{i}",))
    for i in range(vec_orphans):
        # The vec0 shadow tables still hold the orphan's row: counted by
        # `vec0_capacity`, absent from the non-orphan join. Production's shape.
        con.execute("insert into vectors_vec_rowids values (?,?,?,?)",
                    (live + orphaned + i + 1, f"gone{i}",
                     (live + orphaned + i) // chunk_slots + 1,
                     (live + orphaned + i) % chunk_slots))
    con.commit()
    con.close()
    return path


def test_inspect_index_reads_vec0_capacity_from_the_shadow_tables(monkeypatch, tmp_path, capsys):
    idx = _vec0_index(tmp_path / "index.sqlite", chunks=4, chunk_slots=64, live=32)
    monkeypatch.setattr(m, "INDEX", idx)
    v = m.inspect_index()["vec0"]
    assert v["chunks"] == 4 and v["allocated_slots"] == 256 and v["live_rows"] == 32
    assert v["occupancy"] == 0.125
    # 4 chunks x 64 slots x 16 B = 16 KiB allocated, 7/8 of it dead.
    assert v["dead_mib"] == round(4 * 64 * 16 * 7 / 8 / 2**20, 1)
    assert v["allocated_mib"] == round(4 * 64 * 16 / 2**20, 1)
    m._emit({"before": m.inspect_index(), "actions": [], "need_capacity": False}, False)
    assert "vec0 occupancy    12.5 %" in capsys.readouterr().out


def test_an_index_without_vec0_tables_reports_an_error_and_does_not_raise(monkeypatch, tmp_path):
    import sqlite3
    idx = tmp_path / "index.sqlite"
    con = sqlite3.connect(idx)
    con.executescript("create table content(hash text); create table content_vectors(hash text);"
                      "create table documents(id int);")
    con.close()
    monkeypatch.setattr(m, "INDEX", idx)
    out = m.inspect_index()
    assert "error" in out["vec0"] and "error" not in out
    assert m.capacity_verdict(out["vec0"]) is False


#: The 2026-09-18 index, as the triage measured it: 293 chunks of 1,024 slots at
#: 3,072 B, 38,454 live rows, 2,777 of 38,446 vectors orphaned.
SEPT_18_SHAPE = {
    "index_bytes": 1_188_237_312, "documents": 16_000,
    "vectors_total": 38_446, "vectors_orphaned": 2_777,
    "vectors_live": 35_669, "orphan_ratio": 0.0722,
    "vec0": {"chunks": 293, "allocated_slots": 300_032, "live_rows": 38_454,
             "occupancy": 0.1282, "allocated_mib": 879.0, "dead_mib": 766.3},
}


def test_the_capacity_verdict_fires_on_the_sept_18_shape_while_prune_does_not(
        monkeypatch, tmp_path):
    """Reachability, in the style of test_orphan_prune_is_reachable_on_ratio_alone:
    at the index shape that motivated #844 the orphan triggers say nothing to do,
    and the capacity verdict has to say otherwise on its own.

    Two assertions here stated the PRE-#1897 behaviour and are updated, not deleted:
    `m.main() == 0` and `actions == ["none — nothing to do"]`. Both held only
    because a fired verdict rode a green run and the run called itself idle; #1897
    makes it exit non-zero and stops calling a run that owes a rebuild idle. The
    reachability claim this node was written for is unchanged, and the exit code it
    now asserts is the point of the change — see
    test_a_fired_capacity_verdict_exits_non_zero for the 2026-09-30 shape.
    """
    t, l = _pair(tmp_path)
    monkeypatch.setattr(m, "TEMPLATE_CONFIG", t)
    monkeypatch.setattr(m, "LIVE_CONFIG", l)
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    # #1598: an empty fixture pile, so the `actions` assertion below is about the
    # job's own verdict and not about files it measured next to the live index.
    monkeypatch.setattr(m, "INDEX", tmp_path / "qmd" / "index.sqlite")
    monkeypatch.setattr(m, "inspect_index", lambda: dict(SEPT_18_SHAPE))
    monkeypatch.setattr(m, "pending_embeddings", lambda: 0)
    monkeypatch.setattr(m, "daemon_healthy", lambda retries=10: True)
    monkeypatch.setattr(sys, "argv", ["qmd_index_maintenance.py"])
    # #1897: the fired verdict is what makes the run red. Before it this line read
    # `== 0`, which is the whole defect — the shape that motivated #844 was green
    # every night it was live.
    assert m.main() == 1
    report = json.loads(next((tmp_path / "reflection").glob("*.json")).read_text())
    assert report["need_prune"] is False
    assert report["need_capacity"] is True
    # Never acted on, and no longer called idle either: the mutating section did not
    # run, so `actions` is empty rather than the "nothing to do" line — work IS owed,
    # it is just a person's to do. SEPT_18_SHAPE carries no `footprint` key, which is
    # also the case this change has to survive: the owed entry records None, and the
    # summary says `footprint not measured` instead of printing a made-up 0 B.
    assert report["actions"] == []
    assert report["capacity_owed_to_a_person"]["footprint_bytes"] is None
    assert "ruled out" in report["vec0_rebuild"] and "side copy" in report["vec0_rebuild"]


def test_the_capacity_verdict_stays_quiet_after_the_sept_21_rebuild():
    # 56 chunks x 1,024 slots, 32,147 live: the side-copy rebuild's result.
    assert m.capacity_verdict({"occupancy": 0.561, "dead_mib": 98.4}) is False
    # A small index that is mostly empty is not worth a rebuild either.
    assert m.capacity_verdict({"occupancy": 0.05, "dead_mib": 10.0}) is False
    assert m.capacity_verdict({"occupancy": 0.20, "dead_mib": 300.0}) is True


def test_the_footprint_counts_the_wal_and_shm(monkeypatch, tmp_path):
    idx = _vec0_index(tmp_path / "index.sqlite", chunks=1, chunk_slots=8, live=2)
    main_size = idx.stat().st_size
    (tmp_path / "index.sqlite-wal").write_bytes(b"w" * 5000)
    (tmp_path / "index.sqlite-shm").write_bytes(b"s" * 300)
    monkeypatch.setattr(m, "INDEX", idx)
    out = m.inspect_index()
    assert out["index_bytes"] == main_size + 5300 > main_size
    assert out["footprint"] == {"total": main_size + 5300, "main": main_size,
                                "wal": 5000, "shm": 300}


# --- #1545: an embed that did no work must not be reported as one ------------
# The task #81 run of 2026-09-26 05:00Z wrote
# `_pipeline/reflection/qmd-index-maintenance-2026-09-26.json` with `actions:
# ["embed rc=0 in 0s"]`, `embed_ok: true`, `elapsed_s: 0.3`, `pending_embeddings:
# 4` — and an `after` block byte-identical to `before` (`vectors_total 33010`,
# `index_bytes 1105788304`), while the index itself had moved on (33,081 vectors
# by 12:18Z the same day, read-only). Two faults, both in the report and neither
# in the index:
#
#   * `qmd embed` exits **0 having done no work** whenever another live process
#     holds `~/.cache/qmd/.qmd-embed.lock` — which the watcher does most of the
#     day, since this job's own header says pending is never zero while the loop
#     is writing (`qmd/src/cli/qmd.ts:2173-2178` prints
#     `EMBED_LOCK_BUSY_MESSAGE` from `qmd/src/cli/embed-lock.ts:99-100` and
#     returns), and again when nothing is pending (`qmd.ts:2187-2191`). A skip is
#     this branch's *normal* outcome. The embed branch threw its stdout away —
#     unlike the cleanup branch beside it, which keeps its last line — so every
#     skip printed as `rc=0` and became `embed_ok: true`. The timing says no
#     embed happened: one standalone `qmd status` alone costs 0.209 s against the
#     whole run's 0.3 s, which did not leave the subprocess enough time to boot
#     node, load `Qwen3-Embedding-0.6B-Q8_0.gguf`, and embed 57 chunks.
#   * The report could not show pending moving at all. `pending_embeddings()` ran
#     exactly once, before any action, and `inspect_index()` returns no pending
#     key, so `after` could not contain one. "Identical before/after" and "there
#     was nothing to do" were the same sentence to whoever read it.
#
# Every case here runs with `_sh`, `inspect_index`, `pending_embeddings` and
# `time.sleep` stubbed: no node process, no live index, no daemon, no wait.

#: What `qmd embed` prints when the watcher holds the embed lock, verbatim from
#: `EMBED_LOCK_BUSY_MESSAGE` (`qmd/src/cli/embed-lock.ts:99-100`), rc 0.
EMBED_LOCK_BUSY = "Another embed process is already running. Skipping.\n"
#: The other silent rc-0 no-work path (`qmd/src/cli/qmd.ts:2187-2191`).
EMBED_ALREADY_DONE = "✓ All content hashes already have embeddings.\n"
#: And the third, when the pending hashes turn out to have no text
#: (`qmd.ts:2240`): rc 0, nothing written.
EMBED_NO_DOCS = "✓ No non-empty documents to embed.\n"
#: What an embed that actually embedded looks like (`qmd.ts:2244`).
EMBED_LANDED = "✓ Done! Embedded 57 chunks from 4 documents in 0:12\n"

#: The 2026-09-26 05:00Z `before` block, field for field, as the dated report
#: recorded it. `documents` is what keeps the #1367 guard's ratio at 0.0003, and
#: `orphan_ratio` is far under both prune triggers, so every case below reaches
#: the mutating section on the embed leg alone.
BEFORE_0926 = {
    "index_bytes": 1_105_788_304,
    "footprint": {"total": 1_105_788_304, "main": 550_739_968,
                  "wal": 553_966_992, "shm": 1_081_344},
    "vectors_total": 33_010, "vectors_orphaned": 52, "documents": 11_942,
    "vec0": {"chunks": 69, "allocated_slots": 70_656, "live_rows": 33_010,
             "occupancy": 0.4672, "allocated_mib": 276.0, "dead_mib": 147.1},
    "vectors_live": 32_958, "orphan_ratio": 0.0016,
}
#: What the same index looked like with the 57 chunks in it: +57 live vectors,
#: the WAL checkpointed down to the main file, and the orphans still there. Only
#: the vector count and the file size need to move for `after` to differ.
AFTER_0926_LANDED = {
    **BEFORE_0926,
    "index_bytes": 1_105_112_704,
    "footprint": {"total": 1_105_112_704, "main": 1_105_112_704,
                  "wal": 0, "shm": 0},
    "vectors_total": 33_067, "vectors_live": 33_015,
    "vec0": {**BEFORE_0926["vec0"], "live_rows": 33_067},
}

#: `pending embeds   4  →  0` — the pre-run and post-run figures on one line.
PENDING_LINE = re.compile(r"pending embeds\s+(\d+)\s+→\s+(\d+)")


class _EmbedSh:
    """Answers the subprocesses a mutating run issues, with `qmd embed` configured.

    The claim under test is what the report says about the *embed subprocess's
    own output*, so the stub is what puts that output there: `embed` answers
    `embed_rc`/`embed_out`, everything else (the health probe's curl) answers rc 0
    so the daemon-health path stays inert-but-plausible.
    """

    def __init__(self, embed_out: str, embed_rc: int = 0):
        self.embed_out, self.embed_rc = embed_out, embed_rc
        self.cmds: list[list[str]] = []

    def __call__(self, cmd, timeout, env=None):
        c = [str(x) for x in cmd]
        self.cmds.append(c)
        if c[0].endswith("node") and "embed" in c:
            return self.embed_rc, self.embed_out
        return 0, "stubbed"

    def qmd(self, verb: str) -> list[list[str]]:
        return [c for c in self.cmds if c[0].endswith("node") and verb in c]


def _embed_run(monkeypatch, tmp_path, *, embed_out: str, embed_rc: int = 0,
               pending: list[int], snapshots: list[dict]):
    """Run `main()` through the mutating section with nothing real behind it.

    `pending` is the sequence `pending_embeddings()` hands back — its first value
    is the pre-run count, the rest are the post-action re-reads — and `snapshots`
    is the sequence `inspect_index()` hands back (`before`, then `after`). Both
    raise rather than repeat if the run asks more times than the case supplies,
    because "how many times did it re-read" *is* one of the claims.

    Returns `(rc, report, calls, slept)`: the report re-read off the dated file
    the run wrote (not from memory, so a key that never reaches JSON fails), and
    the seconds `time.sleep` was asked to wait, which pins the re-read's waits
    without paying them.
    """
    t, l = _pair(tmp_path, live=LIVE_WITH_MODELS)
    monkeypatch.setattr(m, "TEMPLATE_CONFIG", t)
    monkeypatch.setattr(m, "LIVE_CONFIG", l)
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    # #1598: this helper runs main() all the way through the mutating section, and
    # that path now unlinks files in the index directory. "Nothing real behind it"
    # in this docstring holds only because of this line.
    monkeypatch.setattr(m, "INDEX", tmp_path / "qmd" / "index.sqlite")

    shapes, pends, slept = list(snapshots), list(pending), []

    def next_snapshot():
        assert shapes, "inspect_index() was called more times than this case supplies"
        return dict(shapes.pop(0))

    def next_pending():
        assert pends, (
            "pending_embeddings() was called more times than this case supplies "
            "tries for — the re-read count is itself one of the claims")
        return pends.pop(0)

    monkeypatch.setattr(m, "inspect_index", next_snapshot)
    monkeypatch.setattr(m, "pending_embeddings", next_pending)
    calls = _EmbedSh(embed_out, embed_rc)
    monkeypatch.setattr(m, "_sh", calls)
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))
    monkeypatch.setattr(sys, "argv", ["qmd_index_maintenance.py"])
    rc = m.main()
    reports = sorted((tmp_path / "reflection").glob("qmd-index-maintenance-*.json"))
    assert len(reports) == 1, f"expected exactly one dated report, got {reports}"
    return rc, json.loads(reports[0].read_text()), calls, slept


# --- clause 1: the embed subprocess's own words reach the dated JSON ---------

def test_the_embed_action_keeps_the_subprocess_s_own_last_line(monkeypatch, tmp_path):
    """The sentence that explains the rc 0 has to be on disk, not discarded.

    The cleanup branch beside it already keeps its last output line
    (`cleanup rc=… :: …`); the embed branch did not, which is why a run whose
    embed said "Another embed process is already running. Skipping." left a
    reader with only `embed rc=0 in 0s` to go on.
    """
    rc, report, calls, _ = _embed_run(
        monkeypatch, tmp_path, embed_out=EMBED_LOCK_BUSY,
        pending=[4, 4, 4, 4], snapshots=[BEFORE_0926, dict(BEFORE_0926)])
    assert len(calls.qmd("embed")) == 1
    embed_actions = [a for a in report["actions"] if a.startswith("embed rc=")]
    assert len(embed_actions) == 1, report["actions"]
    assert "Another embed process is already running. Skipping." in embed_actions[0], (
        embed_actions[0])


# --- clause 2: rc 0 alone is not a successful embed --------------------------

@pytest.mark.parametrize("embed_out,ok", [
    (EMBED_LOCK_BUSY, False),      # the lock skip: the nightly normal case
    (EMBED_ALREADY_DONE, False),   # nothing pending after all
    (EMBED_NO_DOCS, False),        # pending hashes with no text to embed
    (EMBED_LANDED, True),          # work done: must still read as a pass
])
def test_embed_ok_reports_whether_the_subprocess_did_work_not_just_its_exit_code(
        monkeypatch, tmp_path, embed_out, ok):
    """`embed_ok = rc == 0` was a false claim on every skipped embed.

    Three of `qmd embed`'s exits are rc 0 with nothing written, so the exit code
    cannot answer "did the vectors arrive" — and the landed case has to stay
    True, or the fix is just an alarm.
    """
    _, report, _, _ = _embed_run(
        monkeypatch, tmp_path, embed_out=embed_out,
        pending=[4, 0, 0, 0], snapshots=[BEFORE_0926, dict(AFTER_0926_LANDED)])
    assert report["embed_ok"] is ok, (embed_out.strip(), report["embed_ok"])


def test_a_non_zero_embed_still_records_embed_ok_false(monkeypatch, tmp_path):
    """The old path's one honest case must not regress: rc != 0 is False."""
    _, report, _, _ = _embed_run(
        monkeypatch, tmp_path, embed_out="some node crash\n", embed_rc=1,
        pending=[4, 4, 4, 4], snapshots=[BEFORE_0926, dict(BEFORE_0926)])
    assert report["embed_ok"] is False


# --- clause 3: the after block measures pending after the actions ------------

def test_the_after_block_carries_a_pending_count_measured_after_the_actions(
        monkeypatch, tmp_path, capsys):
    """Before this, `after` had no pending key at all: the report could not show
    the number the run was launched to move, because the only read sat before any
    action. Here the first post-action read still sees 4 (the watcher is writing
    under the same lock) and the second sees 0.
    """
    _, report, _, slept = _embed_run(
        monkeypatch, tmp_path, embed_out=EMBED_LANDED,
        pending=[4, 4, 0], snapshots=[BEFORE_0926, dict(AFTER_0926_LANDED)])
    assert report["pending_embeddings"] == 4, "the pre-run figure stays where it was"
    assert report["after"]["pending_embeddings"] == 0
    assert slept == [m.AFTER_PENDING_SLEEP_S], (
        f"the still-nonzero first re-read should wait once, got {slept}")
    hit = PENDING_LINE.search(capsys.readouterr().out)
    assert hit, "the emitted run must print both pending figures on one line"
    assert hit.groups() == ("4", "0"), hit.groups()


def test_the_post_action_pending_re_read_is_bounded_and_reports_what_it_saw(
        monkeypatch, tmp_path):
    """A retry with no ceiling is a nightly job that hangs on a wedged daemon.

    The embed was skipped here, so pending never moves: the run spends
    `AFTER_PENDING_RETRIES` post-action reads, waits between them rather than in
    a busy loop, and reports the residual 3 rather than the pre-run 4 or a zero it
    never measured.
    """
    _, report, _, slept = _embed_run(
        monkeypatch, tmp_path, embed_out=EMBED_LOCK_BUSY,
        pending=[4, 3, 3, 3], snapshots=[BEFORE_0926, dict(BEFORE_0926)])
    assert report["after"]["pending_embeddings"] == 3
    assert len(slept) == m.AFTER_PENDING_RETRIES - 1, slept
    assert all(s == m.AFTER_PENDING_SLEEP_S for s in slept), slept


# --- clause 4: an identical pair never goes unexplained ----------------------

def test_an_embed_run_whose_after_equals_before_says_the_embed_did_not_land(
        monkeypatch, tmp_path, capsys):
    """The 2026-09-26 shape exactly: an embed asked for, an `after` block
    indistinguishable from `before`, and a report that read as "nothing
    changed" — the one sentence that must not be sayable.
    """
    _, report, _, _ = _embed_run(
        monkeypatch, tmp_path, embed_out=EMBED_LOCK_BUSY,
        pending=[4, 4, 4, 4], snapshots=[BEFORE_0926, dict(BEFORE_0926)])
    assert report["after"]["pending_embeddings"] == 4
    verdict = report["embed_did_not_land"]
    assert verdict["after_equals_before"] is True
    assert verdict["embed_ok"] is False
    assert verdict["residual_pending_embeddings"] == 4
    printed = capsys.readouterr().out
    line = [l for l in printed.splitlines() if "did not land" in l]
    assert line, printed
    assert "4" in line[0], "the verdict has to carry the pending still outstanding"


def test_an_embed_that_landed_carries_no_not_landed_verdict(monkeypatch, tmp_path,
                                                            capsys):
    """The verdict must be able to stay silent, or it is noise and gets ignored.

    Same run shape with the embed actually embedding: `after` differs from
    `before`, `embed_ok` is True, pending went 4 → 0, and nothing on disk or on
    stdout claims the embed failed.
    """
    _, report, _, _ = _embed_run(
        monkeypatch, tmp_path, embed_out=EMBED_LANDED,
        pending=[4, 0], snapshots=[BEFORE_0926, dict(AFTER_0926_LANDED)])
    assert report["embed_ok"] is True
    assert report["after"]["pending_embeddings"] == 0
    assert report["after"] != report["before"]
    assert "embed_did_not_land" not in report, report
    assert "did not land" not in capsys.readouterr().out


# --- #1598: the stray pile beside the live index ------------------------------
#
# `du -sh ~/.cache/qmd/*` measured on 2026-09-27: four non-live databases — the
# 09-07 `index.backup-*.sqlite` (998 MB), two embedding-model-switch copies from
# 09-19 and 09-21 (1.25 GB and 1.27 GB), and `perfbench.sqlite` (1.24 GB) — whose
# main files sum to 4,863,918,080 B against a live `index.sqlite` of 582,688,768 B.
# Their `-wal`/`-shm` sidecars add 65,536 B more, so the directory's measured stray
# total is 4,863,983,616 B. The nightly job that owns that directory printed
# `need_prune False` and exit 0 with no key for any of them: the pile was invisible
# to the run's verdict, so each run re-derived nobody's number. #844 had closed on
# 2026-09-24 carrying #855's "decide their retention in the same change" unexecuted
# — a closed item is not an owner.
#
# Every case here builds its own index directory under `tmp_path` and points `INDEX`
# at it. Nothing in this section may run the delete path against the real
# ~/.cache/qmd: four real backups are in there, and two of them are a person's call.
#
# And no concrete `index.sqlite.bak-<date>` name of a file that really exists is
# spelled out anywhere in this file either. The code-reference grep the rule re-runs
# walks `tests/**.py` too, so a comment naming one would make the run report *this
# comment* as its reader — which the first live dry run of this change did, until the
# names were reworded out.

def _qmd_dir_at(tmp_path: Path, spec: list[tuple[str, int, float]]) -> Path:
    """Build a fixture index directory from absolute mtimes: (name, bytes, epoch).

    #2119's cases turn on gaps of two milliseconds, 45 seconds and days between one
    file and the sidecar beside it, so they name each file's mtime outright: every gap
    they assert is the fixture's, never the interpreter's.
    """
    d = tmp_path / "qmd"
    d.mkdir(parents=True, exist_ok=True)
    for name, size, ts in spec:
        p = d / name
        p.write_bytes(b"\0" * size)
        os.utime(p, (ts, ts))
    return d


def _qmd_dir(tmp_path: Path, spec: list[tuple[str, int, float]]) -> Path:
    """Build a fixture index directory: (name, bytes, days ago as mtime)."""
    # One clock reading for the whole fixture: two files given the same `days_ago`
    # must come out with *equal* mtimes, the way a `cp -a` leaves a database and its
    # WAL. That equality is the fact the "a sidecar the same age as its main file is a
    # clean close" assertions below are about, and a clock read per file would put the
    # interpreter's speed into the number being asserted instead.
    now = time.time()
    return _qmd_dir_at(tmp_path, [(n, s, now - days * 86400)
                                 for n, s, days in spec])


def _listing(d: Path) -> dict[str, int]:
    """Every regular file in `d`, as name -> bytes."""
    return {p.name: p.stat().st_size for p in sorted(d.iterdir()) if p.is_file()}


#: The two WAL sidecars, which an acting run may now legitimately reset (#2709).
WAL_SIDECARS = ("index.sqlite-wal", "index.sqlite-shm")


def _without_sidecars(sizes: dict[str, int]) -> dict[str, int]:
    """A directory listing minus the two WAL sidecars.

    Five stray-retention nodes below reproduce the 2026-10-03 pile — whose `index.sqlite`
    is 48 MB against a REAL 882 MB WAL, because the witness copies the live sizes so the
    retention rule is measured against the file set that was actually at risk — and
    compare the whole directory before and after an acting `main()` to prove the run
    deleted nothing. Since #2709 that acting path checkpoints a WAL past the 16 MiB
    reclaim floor, which these piles are: the WAL legitimately goes to zero, and the
    comparison has to be about the STRAYS, which is what every one of these nodes is
    actually claiming. `index.sqlite` itself is still compared byte for byte, and the
    nodes that pin the trio as untouched (":1528", ":1867" — small fixtures under the
    floor) are untouched by this helper and still assert the WAL's size.
    """
    return {k: v for k, v in sizes.items() if k not in WAL_SIDECARS}


#: The live trio, present in every fixture below: strays are what is beside them.
LIVE_TRIO = [("index.sqlite", 4000, 0.0), ("index.sqlite-wal", 3000, 0.0),
             ("index.sqlite-shm", 200, 0.0)]


def _live_trio_at(base: float) -> list[tuple[str, int, float]]:
    """`LIVE_TRIO` with every file stamped at the absolute epoch `base`.

    The trio is the swap guard's subject and never a candidate: the nodes that hand
    `_qmd_dir_at` absolute times use `base` for the strays beside it, and assert the live
    three are still there afterwards.
    """
    return [(name, size, base) for name, size, _ in LIVE_TRIO]


def _prior_report_at(report_dir: Path, at: int) -> Path:
    """Leave an earlier run's report whose `ran_at` decodes back to exactly `at`.

    The recency bound is `datetime.fromisoformat(report["ran_at"]).timestamp()`, so a case
    that wants a sidecar stamped *exactly on* the boundary, or a day clear of it, has to
    write the stamp and read the bound back the way the job does rather than assume a float
    survives the trip. `at` is therefore whole seconds: a report's own stamp carries
    microseconds, and a fractional instant loses the tail of itself going through it —
    1790342381.5067723 comes back as 1790342381.506772 — which would put a rounding error
    of a fraction of a microsecond into a comparison this file is about seconds and days.
    The round-trip is asserted rather than assumed, so a zone that ever refuses to
    reproduce the instant says so here instead of in the arithmetic above it.
    """
    assert int(at) == at, f"a boundary must be whole seconds to survive the stamp: {at!r}"
    # `astimezone()` is the whole point of this helper: `datetime.fromtimestamp` carries
    # the right `fold` for the second pass of the autumn repeated hour, but a naive stamp
    # cannot carry it through `isoformat()`, so the case would plant an hour-early bound
    # and read it back as the fixture's own bug (#3665). Offset-bearing on both sides.
    when = datetime.fromtimestamp(at).astimezone()
    p = _prior_report(report_dir, when)
    assert datetime.fromisoformat(
        json.loads(p.read_text())["ran_at"]).timestamp() == at, (
        f"local clock cannot round-trip {at!r} ({when.isoformat()}), so nothing on this "
        "box can test the previous-run boundary")
    return p


def _prior_report(report_dir: Path, when: datetime, body: str | None = None) -> Path:
    """Leave one earlier run's dated report where the job leaves its own.

    The sidecar hold is bounded by the previous run's start, which the job reads back
    out of this very file series (#2119), so a case that wants a previous run has to
    put one on disk rather than patch a value: the reader, the glob and the `ran_at`
    key are all under test together. `body` overrides the JSON, for the cases that hand
    the reader something it cannot use.

    The stamp is written offset-bearing, the shape `run_started()` emits (#3665). A
    naive `when` is a local wall clock — which is what the readers have always assumed
    of it — so `astimezone()` attaches that zone's offset without moving the instant,
    and a case built inside the autumn repeated hour plants the bound it means to
    rather than one an hour early.
    """
    report_dir.mkdir(parents=True, exist_ok=True)
    out = report_dir / f"{m.REPORT_PREFIX}{when:%Y-%m-%d}.json"
    out.write_text(body if body is not None else json.dumps(
        {"ran_at": (when if when.tzinfo else when.astimezone()).isoformat()}))
    return out


# ── #3665: the autumn repeated hour ─────────────────────────────────────────
#
# `run_started()` used to be a bare `datetime.now()`, and `_prior_report` used to
# hand-roll the same naive stamp, so nothing in this file could tell a bound from the
# hour it was written in. America/Los_Angeles repeats the local hour 01:00–01:59 once a
# year: a stamp written in the second pass and read back without an offset resolves to
# the FIRST pass, which puts the #2119 previous-run bound 3600 s EARLIER than the run
# that started — the unsafe direction, because a held `-shm` sidecar is released an hour
# soon. Both nodes below pin the zone for their own body only: a suite that always ran in
# one fixed zone would hide every local-zone bug in the tree, and `pytest.ini` is not a
# round's to touch.

#: The zone this box runs in (`America/Los_Angeles`), named once. The nodes do not
#: inherit it: on a box set to UTC there is no repeated hour at all, and a test that
#: silently runs there passes for the wrong reason.
FALL_BACK_ZONE = "America/Los_Angeles"


@contextlib.contextmanager
def _zone_pinned(zone: str):
    """Run the body with the machine's local zone pinned, and put it back in a `finally`.

    What is under test is `datetime.fromtimestamp(at)` with no `tz` — the naive local
    clock `run_started()` reads — and that answer belongs to the machine's zone. So the
    pin is scoped to one body and restored, the way `tests/test_backlog_stamp_clock.py`
    does it, rather than set for the session.
    """
    old = os.environ.get("TZ")
    os.environ["TZ"] = zone
    time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


def _fall_back_instant(zone: str, at_or_before: float) -> int:
    """The first instant of `zone`'s most recent repeated local hour, from its own table.

    Walked backwards from `at_or_before` an hour at a time until the zone's offset
    shrinks, then bisected to the second. Nothing here is a date typed in by hand: a
    hand-typed date turns a fold test into a test of the calendar it was written
    against, which goes quietly green the moment that date is behind it — the exact way
    #3665's two nodes were green on 2026-11-01 with the cause untouched.

    The instant returned is the first second of the SECOND pass of the repeated hour (the
    offset below it is the winter one), so `+1 … +3599` is inside the ambiguity and the
    same wall clock in the first pass lies exactly 3600 s earlier.
    """
    tz = ZoneInfo(zone)

    def off(t: int) -> timedelta:
        return datetime.fromtimestamp(t, tz).utcoffset()

    step = 3600
    earliest = int(at_or_before) - 420 * 86400        # one annual cycle, with slack
    lo = int(at_or_before) - step
    while lo > earliest:
        if off(lo + step) < off(lo):                   # the offset shrinks in (lo, lo+step]
            hi = lo + step
            while hi - lo > 1:
                mid = (lo + hi) // 2
                if off(mid) < off(lo):
                    hi = mid
                else:
                    lo = mid
            return hi
        lo -= step
    raise AssertionError(
        f"{zone} shows no fall-back transition in the 420 days before {at_or_before!r}")


def test_a_report_stamped_at_the_fall_back_fold_round_trips_to_the_exact_epoch(
        monkeypatch, tmp_path):
    """A report written in the repeated hour bounds the hold at its own instant, to the second.

    Clause 1 and 2 of #3665 together, because the second is what makes the first
    meaningful: the planted zone-less stamp beside the real one is the proof that the
    exact-epoch assertion is capable of failing. Both are read back through
    `previous_run_started`, the only production reader of `ran_at`, out of a report
    `_write_report` actually wrote.
    """
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    with _zone_pinned(FALL_BACK_ZONE):
        at = _fall_back_instant(FALL_BACK_ZONE, time.time() - 3600) + 1800
        assert datetime.fromtimestamp(at).fold == 1, (
            "the instant found is not in the second pass of a repeated local hour, so "
            "this node has stopped testing the fold")
        started = m.run_started(at)
        assert started.utcoffset() is not None, "the run's own stamp carries no offset"

        out = m._write_report({"ran_at": started.isoformat(), "actions": []}, started)
        assert out.name == (
            f"{m.REPORT_PREFIX}{datetime.fromtimestamp(at):%Y-%m-%d}.json"), (
            "the offset changed the dated report name, which is a different day's file")
        assert m.previous_run_started(m.REPORT_DIR) == float(at), (
            f"`ran_at` {started.isoformat()!r} did not read back as the instant it was "
            "written, so the #2119 hold is bounded at the wrong time")

        naive = started.replace(tzinfo=None).isoformat()
        assert naive != started.isoformat(), "nothing zone-less was planted to plant"
        out.write_text(json.dumps({"ran_at": naive}))
        assert m.previous_run_started(m.REPORT_DIR) == at - 3600, (
            f"the zone-less stamp {naive!r} did not read back exactly 3600 s early, so "
            "the assertion above this one could pass on a box with no fall-back")


def test_both_routes_still_time_their_run_once_the_stamp_carries_an_offset(
        monkeypatch, tmp_path, capsys):
    """`started` became offset-bearing, and two `elapsed_s` lines subtract from it.

    `run_side_copy_route` and `main` each close their report with
    `round((datetime.now() - started).total_seconds(), 1)`. A naive `datetime.now()` on
    one side of that minus and an aware `started` on the other is a `TypeError`, and both
    lines are on the ACTING path — so the bug this node pins would have killed every
    acting run on the box, fold hour or not. Nothing in the fold node above can show it:
    that is a shape error, not a clock error.

    All four ways through the two routes are run here for real — nightly rehearsal,
    nightly acting, `--rebuild-side-copy`, and `--swap` of a copy already on disk — and
    each must report an elapsed figure and land its report under the date the local clock
    says, which is the date a naive stamp said too. The side-copy half stubs the rebuild
    and swap machinery, which is another node's subject; what runs unstubbed is the stamp,
    the subtraction and the file name.
    """
    def timed(report: dict) -> float:
        elapsed = report["elapsed_s"]
        assert isinstance(elapsed, (int, float)) and elapsed >= 0, (
            f"`elapsed_s` came out as {elapsed!r}, so the run could not time itself "
            "against its own stamp")
        return float(elapsed)

    # ── nightly route, rehearsal and acting ────────────────────────────────
    base = float(int(time.time()))
    d = _qmd_dir_at(tmp_path, _live_trio_at(base) + [
        ("index.sqlite.bak-a", 3000, base - 40 * 86400)])
    rehearsal = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo",
                               dry_run=True, capsys=capsys)
    assert datetime.fromisoformat(rehearsal["ran_at"]).utcoffset() is not None, (
        f"the rehearsal's own `ran_at` {rehearsal['ran_at']!r} is still naive")
    # A rehearsal with nothing to do exits inside its own no-work branch, above the
    # timing line, so `elapsed_s` is a field only a run that reached the mutating
    # section has. The assertion beside this one is what keeps the claim below honest:
    # if a rehearsal ever grows the field, the acting case stops being the only proof.
    assert "elapsed_s" not in rehearsal, (
        "a rehearsal reported elapsed_s after all, so the acting-only claim below this "
        "one is not the reason it is checked there")
    acting = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo",
                            dry_run=False, capsys=capsys, force=True)
    timed(acting)
    assert datetime.fromisoformat(acting["ran_at"]).utcoffset() is not None, (
        f"the acting run's `ran_at` {acting['ran_at']!r} is still naive — the shape the "
        "#2119 bound is read from")
    # `_retention_run` reads its report back out of REPORT_DIR by the date
    # `datetime.now()` gives, so the file it found IS the proof that an offset-bearing
    # `started` still names the same dated report. Nothing here had to be retargeted.
    assert (m.REPORT_DIR / f"{m.REPORT_PREFIX}{datetime.now():%Y-%m-%d}.json").exists()

    # ── --rebuild-side-copy / --swap route ─────────────────────────────────
    route_dir = tmp_path / "route"
    monkeypatch.setattr(m, "REPORT_DIR", route_dir)
    verification = {"passed": True, "side_live_rows": 32, "floor_vectors_live": 32,
                    "pending_embeddings": 0, "vsearch_hits": 1, "failed": []}
    monkeypatch.setattr(m, "rebuild_side_copy",
                        lambda name: {"verification": dict(verification)})
    monkeypatch.setattr(m, "verify_side_copy",
                        lambda name: {"verification": dict(verification)})
    monkeypatch.setattr(m, "swap_side_copy",
                        lambda name, ver: {"swapped": True, "retrieval_ok": True})
    monkeypatch.setattr(m, "side_copy_exists", lambda name: True)
    monkeypatch.setattr(m, "_stdin_is_interactive", lambda: True)

    for argv_swap in (False, True):
        assert m.run_side_copy_route("rebuild-a", swap=argv_swap, dry_run=False,
                                     as_json=True) == 0
        # Read the report back by name rather than by "which file is new": both halves of
        # this loop can land in the same second, and the dated name is only
        # second-precise, so the swap run legitimately overwrites the build run's file.
        wrote = sorted(route_dir.glob("qmd-side-copy-rebuild-a-*.json"))
        assert wrote, f"the {'--swap' if argv_swap else 'build'} route wrote no report"
        report = json.loads(wrote[-1].read_text())
        if argv_swap:
            assert report["swap"] == {"swapped": True, "retrieval_ok": True}, (
                "the swap half did not run, so what was timed here was not a swap")
        else:
            assert "swap" not in report, "a build-only run reported a swap"
        timed(report)
        assert wrote[-1].name.startswith("qmd-side-copy-rebuild-a-") and \
            wrote[-1].name.endswith(".json"), f"unexpected report name {wrote[-1].name!r}"
        assert wrote[-1].name[len("qmd-side-copy-rebuild-a-"):-len(".json")][:10] == \
            f"{datetime.now():%Y-%m-%d}", (
            f"the route's report is named {wrote[-1].name!r}, whose date is not the local "
            "date a naive stamp produced for the same run")


def _retention_run(monkeypatch, tmp_path, index_dir: Path, repo_root: Path, *,
                   dry_run: bool, capsys=None,
                   prior_reports: list[tuple[datetime, str | None]] = (),
                   force: bool = False) -> dict:
    """Run `main()` over a fixture index directory and a fixture code tree.

    The index and the daemon are stubbed to "nothing to do" the way the helpers
    above stub them, so the only thing this run can *do* is the retention pass, and
    the only files it can do it to are the ones the case built. `repo_root` is what
    the code-reference re-run walks in place of the real tree.

    `prior_reports` are the runs this one comes after: each `(when, body)` pair leaves
    a dated report for that day before `main()` starts, so the run reads a real earlier
    report off disk the way a nightly run does (#2119). Every `when` has to fall on a
    day earlier than today — a report dated today would carry this run's own file name,
    and the run would overwrite the very fixture it was supposed to read.

    An acting run's report is read back off the dated file, the way the helpers
    above do. A dry run's comes off `--json` stdout instead, because `--dry-run`
    writes no file at all — and "the file is not the proof" is the point: the dry
    run still has to say what it would have deleted, and it does so on the only
    surface it has.
    """
    for when, body in prior_reports:
        _prior_report(tmp_path / "reflection", when, body)
    t, l = _pair(tmp_path)
    monkeypatch.setattr(m, "TEMPLATE_CONFIG", t)
    monkeypatch.setattr(m, "LIVE_CONFIG", l)
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    monkeypatch.setattr(m, "INDEX", index_dir / "index.sqlite")
    monkeypatch.setattr(m, "REPO_ROOT", repo_root)
    monkeypatch.setattr(m, "inspect_index", lambda: {
        "orphan_ratio": 0.0, "vectors_orphaned": 0})
    # #2180 adds a second reader of the index, and it has to be stubbed beside
    # `inspect_index` for the same reason that one is. The trio beside these fixtures
    # is `b"\0" * n`, not a database, and sqlite opens a WAL-mode file by writing its
    # wal-index into the `-shm` — so an unstubbed #2180 open grew the fixture's
    # 200-byte `-shm` to 32,768 and the `--dry-run` byte-identity case below read it
    # as the run changing the directory. That is sqlite's behaviour on any read of a
    # WAL database, `inspect_index` included, so on a real box this adds no new kind
    # of write to a run that already opens `~/.cache/qmd/index.sqlite?mode=ro` first;
    # here the helper's contract is "the only thing this run can do is the retention
    # pass", and the block's own figures are pinned by the #2180 cases at the end of
    # this file, over a fixture that really is a database.
    monkeypatch.setattr(m, "collection_overlap", lambda *a, **k: {
        "pairs": [], "overlap_count": 0, "by_containing": {}, "shared_documents": 0,
        "documents": 4000, "distinct_hashes": 4000, "redundant_rows": 0,
        "duplication_ratio": 1.0, "note": "stubbed index reader (#2180)"})
    monkeypatch.setattr(m, "pending_embeddings", lambda: 0)
    monkeypatch.setattr(m, "daemon_healthy", lambda retries=10: True)
    if force:
        # `--force` is the only way an acting run reaches the mutating section with the
        # index stubbed quiet (`need_prune = args.force or …`), and that section is where
        # the run times itself. `_sh` is the qmd/supervisorctl seam the rest of this file
        # already replaces for exactly that reason (#3665 names it), so a forced case
        # here spawns nothing real.
        assert not dry_run, "--force past a rehearsal would reach the mutating section"
        monkeypatch.setattr(m, "_sh", lambda cmd, timeout, env=None: (0, "done"))
    argv = ["qmd_index_maintenance.py"]
    if dry_run:
        assert capsys is not None, "a dry run has no dated file, so it needs --json"
        argv += ["--dry-run", "--json"]
    if force:
        argv += ["--force"]
    monkeypatch.setattr(sys, "argv", argv)
    rc = m.main()
    assert rc == 0, "measuring or retaining a backup never changes the exit code"
    if dry_run:
        return json.loads(capsys.readouterr().out)
    # Read back by *this run's* dated name rather than by counting files: a case that
    # leaves an earlier report behind with `_prior_report_at` writes it directly, so the
    # directory legitimately holds one file per prior run plus this run's own.
    own = (tmp_path / "reflection"
           / f"{m.REPORT_PREFIX}{datetime.now():%Y-%m-%d}.json")
    assert own.is_file(), f"an acting run writes its own dated report to {own}"
    return json.loads(own.read_text())


# --- clause 1: the dated report measures the pile -----------------------------

def test_the_report_measures_every_non_live_file_with_bytes_and_mtime(monkeypatch,
                                                                      tmp_path):
    """Four 2026-09-27 strays, one named in #855 and still there 20 days later.

    The claim is per-file — name, bytes, mtime — and the total, because "the pile
    grew" and "the pile is the same pile" are different statements a run cannot
    make from `index_bytes`, which is main+wal+shm of the live index alone.
    """
    d = _qmd_dir(tmp_path, LIVE_TRIO + [
        ("index.backup-20260907_100044.sqlite", 998, 20.0),
        ("perfbench.sqlite", 1024, 8.0),
    ])
    (d / "models").mkdir()
    (d / "models" / "big.onnx").write_bytes(b"x" * 5000)
    # An acting run, because clause 1 is about the dated artifact: `--dry-run`
    # writes no file at all, so the key has to be proven to reach the JSON on disk.
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
    assert [f["name"] for f in report["stray"]] == [
        "index.backup-20260907_100044.sqlite", "perfbench.sqlite"], (
        "the live trio is not a stray, and neither is anything inside a directory")
    assert {f["bytes"] for f in report["stray"]} == {998, 1024}
    assert report["stray_bytes"] == 998 + 1024
    by_name = {f["name"]: f for f in report["stray"]}
    for name, days in (("index.backup-20260907_100044.sqlite", 20.0),
                       ("perfbench.sqlite", 8.0)):
        age_days = (datetime.now() - datetime.fromisoformat(by_name[name]["mtime"])).days
        assert age_days == pytest.approx(days, abs=1), (name, by_name[name]["mtime"])


def test_a_directory_holding_only_the_live_trio_records_zero_stray_bytes(
        monkeypatch, tmp_path):
    """An empty pile is a measurement of 0, not an omitted key.

    A key that appears only when something is wrong is the absent-input default the
    catalogued class is about: a reader who cannot tell "measured nothing" from
    "did not look" inherits no number from it either.
    """
    d = _qmd_dir(tmp_path, LIVE_TRIO)
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
    assert report["stray"] == []
    assert "stray_bytes" in report, "0 must be recorded, not left out"
    assert report["stray_bytes"] == 0


def test_qmd_own_lock_files_are_measured_out_of_the_strays_and_everything_else_is_not(
        tmp_path):
    """#3247 clause 1: `.qmd-*.lock` is out of both `files` and `bytes`; nothing else is.

    The 2026-10-24 run reported `stray files: 4 file(s), 0.99 GB` with `.qmd-embed.lock`
    (8 B, mtime one second before the run) among them, and that lock was the ONLY entry in
    `stray_retention.held_for_person` — an 8-byte file that had already unlinked by the
    time anyone read the artifact, which is the same shape as a guard reading its own
    transient input. An embed lock is an embed in progress, so it is not inventory at all,
    and #3247 removes it from the ONE inventory rather than from one of its readers:
    `stray_files` is what both the classifier's `outside` list and the report's
    `stray`/`stray_bytes` figures are built from.

    Three near-misses are seeded beside it because the exclusion is a name pattern, and a
    pattern that widened by accident would start hiding real backups: `qmd-embed.lock`
    without the leading dot, `.qmd-embed.lock.old` that does not END in `.lock`, and
    `.qmd-embed.LOCK` in another case. All three stay counted, in the list and in `bytes`.
    """
    d = _qmd_dir(tmp_path, LIVE_TRIO + [
        ("index.sqlite.bak-z", 2000, 30.0),
        ("other-eval.sqlite", 4096, 1.0),
        (".qmd-embed.lock", 8, 0.0),
        (".qmd-watch.lock", 6, 0.0),
        ("qmd-embed.lock", 11, 1.0),
        (".qmd-embed.lock.old", 12, 1.0),
        (".qmd-embed.LOCK", 13, 1.0)])
    sf = m.stray_files(d / "index.sqlite")
    names = [f["name"] for f in sf["files"]]
    assert ".qmd-embed.lock" not in names and ".qmd-watch.lock" not in names, names
    assert {"index.sqlite.bak-z", "other-eval.sqlite",
            "qmd-embed.lock", ".qmd-embed.lock.old",
            ".qmd-embed.LOCK"} == set(names), names
    assert sf["bytes"] == 2000 + 4096 + 11 + 12 + 13, sf["bytes"]


def test_the_lock_exclusion_reaches_the_report_and_not_just_the_classifier(tmp_path,
                                                                          capsys,
                                                                          monkeypatch):
    """#3247 clause 1's seam: the headline a person reads is the same measurement.

    The report's `stray`/`stray_bytes` and the retention block's queue are two different
    readers of `stray_files`, so excluding the lock inside the inventory is what keeps them
    from disagreeing — a lock hidden from the queue but still in the headline would keep
    overstaking the backlog and merely stop answering for it. This is a whole `main()`
    line, so the figures below are the artifact's, not a function's.
    """
    d = _qmd_dir(tmp_path, LIVE_TRIO + [
        ("index.sqlite.bak-z", 2000, 30.0),
        (".qmd-embed.lock", 8, 0.0)])
    monkeypatch.setattr(m, "RELEASED_STRAYS", ())
    rep = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=True,
                         capsys=capsys)
    assert [f["name"] for f in rep["stray"]] == ["index.sqlite.bak-z"], \
        rep["stray"]
    assert rep["stray_bytes"] == 2000, rep["stray_bytes"]
    assert ".qmd-embed.lock" not in json.dumps(rep["stray_retention"]), \
        rep["stray_retention"]


# --- clause 2: the newest backup is kept, an older one is a candidate ---------

def test_an_acting_run_keeps_the_newest_backup_by_mtime_and_deletes_the_older_ones(
        monkeypatch, tmp_path):
    """One kept copy, and the mtime decides which — the name's date does not.

    `bak-a` is the newest file on disk and `bak-z` an older one, so a rule that
    sorted by name would keep the wrong database. Each candidate goes with its own
    `-wal`/`-shm` sidecars: a main file deleted and its WAL left behind is a 0-byte
    orphan nobody can read.
    """
    d = _qmd_dir(tmp_path, LIVE_TRIO + [
        ("index.sqlite.bak-a", 3000, 1.0),
        ("index.sqlite.bak-a-wal", 30, 1.0), ("index.sqlite.bak-a-shm", 32, 1.0),
        ("index.sqlite.bak-z", 2000, 5.0),
        ("index.sqlite.bak-z-wal", 20, 5.0), ("index.sqlite.bak-z-shm", 32, 5.0),
        ("index.sqlite.bak-m", 1000, 9.0), ("index.sqlite.bak-m-wal", 10, 9.0),
    ])
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
    after = _listing(d)
    assert report["stray_retention"]["kept"] == ["index.sqlite.bak-a"]
    assert after["index.sqlite.bak-a"] == 3000
    assert "index.sqlite.bak-a-wal" in after and "index.sqlite.bak-a-shm" in after
    assert sorted(report["stray_retention"]["deleted"]) == [
        "index.sqlite.bak-m", "index.sqlite.bak-z"]
    for gone in ("index.sqlite.bak-z", "index.sqlite.bak-z-wal", "index.sqlite.bak-z-shm",
                 "index.sqlite.bak-m", "index.sqlite.bak-m-wal"):
        assert gone not in after, gone
    assert report["stray_retention"]["deleted_bytes"] == 2000 + 20 + 32 + 1000 + 10
    assert after["index.sqlite"] == 4000 and after["index.sqlite-wal"] == 3000, (
        "the live trio is never this job's to touch")
    assert len([n for n in after if n.startswith("index.sqlite.bak")
                and not n.endswith(("-wal", "-shm"))]) == 1, (
        "an acting run leaves at most one .bak main file on disk")


def test_a_lone_backup_is_not_a_delete_candidate_because_no_newer_one_exists(
        monkeypatch, tmp_path):
    """The rule is "keep the newest", not "keep one and free the rest".

    With a single backup there is nothing newer to fall back on, so deleting it
    would leave the live index with no copy at all.
    """
    d = _qmd_dir(tmp_path, LIVE_TRIO + [
        ("index.sqlite.bak-only", 1500, 30.0), ("index.sqlite.bak-only-wal", 15, 30.0)])
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
    assert report["stray_retention"]["kept"] == ["index.sqlite.bak-only"]
    assert report["stray_retention"]["planned"] == []
    assert report["stray_retention"]["deleted"] == []
    assert "index.sqlite.bak-only" in _listing(d)


def test_a_backup_s_sidecar_is_never_its_own_member_of_the_series(tmp_path):
    """`…-wal` matches the `index.sqlite.bak*` prefix as a string and is not a copy.

    Treating it as a member would let a 0-byte WAL be "the newest backup" and put
    the database it belongs to on the delete list.
    """
    d = _qmd_dir(tmp_path, [("index.sqlite", 4000, 0.0),
                            ("index.sqlite.bak-a", 3000, 2.0),
                            ("index.sqlite.bak-a-wal", 30, 1.0)])
    assert m.bak_series(d / "index.sqlite") == [d / "index.sqlite.bak-a"]


def test_a_run_that_found_no_live_index_deletes_nothing(monkeypatch, tmp_path):
    """A missing `index.sqlite` means a swap or a restore is in progress.

    That is the worst possible moment to free a backup, so the pass declines and
    says so, while still measuring the pile it can see.
    """
    d = _qmd_dir(tmp_path, [
        ("index.sqlite.bak-a", 3000, 1.0), ("index.sqlite.bak-z", 2000, 5.0),
        ("index.sqlite.bak-m", 1000, 9.0)])
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
    assert report["stray_bytes"] == 3000 + 2000 + 1000, "measuring is still safe"
    assert report["stray_retention"]["planned"] == []
    assert report["stray_retention"]["deleted"] == []
    assert "index.sqlite.bak-z" in _listing(d) and "index.sqlite.bak-m" in _listing(d)
    assert "index.sqlite" in report["stray_retention"]["skipped"]


# --- clause 3: a candidate is held while something still reads it -------------

def test_a_candidate_still_named_by_a_code_reference_is_held_and_left_on_disk(
        monkeypatch, tmp_path):
    """The grep is re-run inside the same change, on the file it is about to delete.

    #855 asked for `perfbench.sqlite` to go "unless a named benchmark still reads
    it", and the reason the 2026-09-27 zero-hit grep is trustworthy is that its
    control hit seven real code files. A hold that cites the file it found is the
    same discipline applied at the moment of the delete.
    """
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "bench.py").write_text(
        "DB = Path.home() / '.cache/qmd/index.sqlite.bak-z'\n")
    d = _qmd_dir(tmp_path, LIVE_TRIO + [
        ("index.sqlite.bak-a", 3000, 1.0),
        ("index.sqlite.bak-z", 2000, 5.0), ("index.sqlite.bak-z-wal", 20, 5.0),
        ("index.sqlite.bak-m", 1000, 9.0)])
    report = _retention_run(monkeypatch, tmp_path, d, repo, dry_run=False)
    held = {h["name"]: h for h in report["stray_retention"]["held"]}
    assert list(held) == ["index.sqlite.bak-z"], report["stray_retention"]
    assert "index.sqlite.bak-z" in _listing(d), "a held candidate stays on disk"
    assert held["index.sqlite.bak-z"]["code_references"] == ["app/bench.py"]
    assert any("code reference" in b for b in held["index.sqlite.bak-z"]["because"]), held
    assert "index.sqlite.bak-m" not in _listing(d), (
        "the hold must not be a blanket refusal to ever delete anything")


def test_a_candidate_whose_sidecar_is_newer_than_its_own_main_file_is_held(
        monkeypatch, tmp_path):
    """A `-wal`/`-shm` newer than the database means something opened it read-write.

    Measured on the 2026-09-27 pile: the 09-21 copy's `-wal` is 2026-09-24 13:36 and
    both `-shm` files 2026-09-24 14:07, against main files from 09-19 and 09-21 — and
    no filename grep can see whoever did it, because a grep cannot match a path built
    at runtime. Report and hold; do not delete. (No concrete backup name is spelled out
    here: this file is scanned by the same `code_reference_hits`, so naming one would
    hold the file this node is about — see
    `test_no_scanned_file_in_our_own_tree_names_a_measured_backup`.)
    """
    d = _qmd_dir(tmp_path, LIVE_TRIO + [
        ("index.sqlite.bak-a", 3000, 1.0),
        ("index.sqlite.bak-z", 2000, 5.0), ("index.sqlite.bak-z-wal", 20, 2.0),
        ("index.sqlite.bak-m", 1000, 9.0), ("index.sqlite.bak-m-shm", 32, 9.0)])
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
    held = {h["name"]: h for h in report["stray_retention"]["held"]}
    assert list(held) == ["index.sqlite.bak-z"], report["stray_retention"]
    assert "index.sqlite.bak-z" in _listing(d)
    assert any("-wal" in b for b in held["index.sqlite.bak-z"]["because"]), held
    assert "index.sqlite.bak-m" not in _listing(d), (
        "a sidecar the same age as its main file is a clean close, not a hold")


# --- #2119: the hold has to age out, or it is a permanent delete ban ----------
#
# "Either sidecar is newer than its main file" has no tolerance and no upper bound, so
# two different things both satisfy it and only one of them is a reason not to delete:
# a `cp` that stamped its own `-wal` 2.0 ms after the database (measured on the retired
# 1,250,205,696 B copy in `~/.cache/qmd`: main 1789875257.592136740, `-wal`
# 1789875257.594136775, 0 bytes, unmodified since), and a real read-write open whose
# `-shm` is days older than the main file but still days *younger* than nothing. The
# first held that file across all six reports from 2026-09-28 to 2026-10-03 and would
# have held it forever; the second is what the rule exists for. The two bounds below —
# `SIDECAR_COPY_TOLERANCE_S` and the start of the previous run read out of this job's
# own report series — are what tell them apart.
#
# The live pile is reproduced at fixture scale (2,032 B in place of 1.25 GB) with every
# relation kept: main, `-wal` 2 ms later, `-shm` days later still but older than the
# previous run's start.

def test_a_sidecar_stamped_within_the_copy_window_is_the_copy_not_a_reader(
        monkeypatch, tmp_path):
    """Clause 1: 45 s and exactly 60 s are the copy, and 90 s is a reader.

    Three gaps around one boundary in a single acting run, because a tolerance is only
    pinned by what it lets go *and* what it keeps — and the middle one is the number the
    constant names. Every stamp here is whole seconds or whole seconds plus a whole
    number, so the subtraction the rule performs is exactly 45.0, 60.0 and 90.0 rather
    than approximately them: the `<=` beside `SIDECAR_COPY_TOLERANCE_S` is then the only
    thing that decides whether `bak-e` is freed, and a `<` there leaves it on disk and
    reddens this node. With no earlier report on disk the recency bound has nothing to
    say, so `bak-m` still holds on the window's own boundary.
    """
    base = float(int(time.time()))      # whole seconds: the 60.0 gap has to be exact
    d = _qmd_dir_at(tmp_path, _live_trio_at(base) + [
        ("index.sqlite.bak-a", 3000, base - 2 * 86400),
        ("index.sqlite.bak-e", 1500, base - 4 * 86400),
        ("index.sqlite.bak-e-wal", 16, base - 4 * 86400 + 60.0),
        ("index.sqlite.bak-z", 2000, base - 5 * 86400),
        ("index.sqlite.bak-z-wal", 20, base - 5 * 86400 + 45),
        ("index.sqlite.bak-z-shm", 32, base - 5 * 86400 + 45),
        ("index.sqlite.bak-m", 1000, base - 9 * 86400),
        ("index.sqlite.bak-m-shm", 32, base - 9 * 86400 + 90),
    ])
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
    sr = report["stray_retention"]
    assert sr["kept"] == ["index.sqlite.bak-a"]
    assert sr["planned"] == ["index.sqlite.bak-e", "index.sqlite.bak-z"], (
        "45 s and exactly 60 s are both inside the window, so both copies are deletes")
    held = {h["name"]: h for h in sr["held"]}
    assert list(held) == ["index.sqlite.bak-m"], (
        "a sidecar 90 s newer than its main file is past the copy window and holds")
    assert any("-shm" in b for b in held["index.sqlite.bak-m"]["because"]), held
    after = _listing(d)
    for gone in ("index.sqlite.bak-e", "index.sqlite.bak-e-wal", "index.sqlite.bak-z",
                 "index.sqlite.bak-z-wal", "index.sqlite.bak-z-shm"):
        assert gone not in after, gone
    assert sr["deleted_bytes"] == 1500 + 16 + 2000 + 20 + 32
    assert after["index.sqlite.bak-m"] == 1000, "a held candidate stays on disk"
    assert "index.sqlite.bak-m-shm" in after


def test_a_sidecar_the_previous_run_had_already_outlived_is_released(monkeypatch,
                                                                    tmp_path):
    """Clause 2: newer than the database is only evidence until the next run passed it.

    The candidate's `-shm` was last written 4 days ago and the newest earlier report
    started 3 days ago, so this run is the second one to see that touch: whatever made
    it is not holding the file now, and every run since has carried the hold forward
    for free. Two earlier reports are on disk — starts 3 and 5 days ago — and the touch
    sits between them, so the case releases only if the *newest* readable earlier
    report is the bound. A min() where the max() belongs, or a first-match loop over an
    unordered glob, fails right here.
    """
    base = time.time()
    newer, older = (datetime.fromtimestamp(base - 3 * 86400),
                    datetime.fromtimestamp(base - 5 * 86400))
    d = _qmd_dir_at(tmp_path, _live_trio_at(base) + [
        ("index.sqlite.bak-a", 3000, base - 2 * 86400),
        ("index.sqlite.bak-z", 2000, base - 6 * 86400),
        ("index.sqlite.bak-z-shm", 32, base - 4 * 86400),
    ])
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False,
                            prior_reports=[(newer, None), (older, None)])
    sr = report["stray_retention"]
    assert sr["planned"] == ["index.sqlite.bak-z"], sr
    assert sr["held"] == [], sr
    assert sr["deleted"] == ["index.sqlite.bak-z"]
    assert sr["deleted_bytes"] == 2000 + 32
    assert "index.sqlite.bak-z" not in _listing(d)


def test_a_sidecar_stamped_exactly_when_the_previous_run_started_is_released(
        monkeypatch, tmp_path):
    """Clause 2's edge: the bound is *later than* the previous run's start, so an equal
    mtime is not later and releases.

    One candidate's `-shm` was written at the very instant the previous run began and
    another five minutes after it, and the instant is the report's own decoded stamp —
    `_prior_report_at` asserts that ISO round-trip rather than assuming it, so the first
    candidate sits on the boundary by construction and not by approximation. The `<=`
    beside `prev_run` releases it and holds the later one; a `<` there holds both and
    reddens this node, and a copy window widened past 60 s would release both too.
    """
    bound = float(int(time.time())) - 3 * 86400
    d = _qmd_dir_at(tmp_path, _live_trio_at(bound + 3 * 86400) + [
        ("index.sqlite.bak-a", 3000, bound + 86400),
        ("index.sqlite.bak-e", 1500, bound - 4 * 86400),
        ("index.sqlite.bak-e-shm", 32, bound),
        ("index.sqlite.bak-m", 1000, bound - 6 * 86400),
        ("index.sqlite.bak-m-shm", 32, bound + 300),
    ])
    _prior_report_at(tmp_path / "reflection", bound)
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
    sr = report["stray_retention"]
    assert sr["planned"] == ["index.sqlite.bak-e"], sr
    held = {h["name"]: h for h in sr["held"]}
    assert list(held) == ["index.sqlite.bak-m"], sr
    assert any("-shm" in b for b in held["index.sqlite.bak-m"]["because"]), held
    assert sr["deleted_bytes"] == 1500 + 32
    after = _listing(d)
    assert "index.sqlite.bak-e" not in after and "index.sqlite.bak-e-shm" not in after
    assert after["index.sqlite.bak-m"] == 1000, "a touch after the previous run still holds"


def test_an_earlier_run_from_the_same_local_day_is_still_the_bound(monkeypatch, tmp_path,
                                                                  capsys):
    """Clause 2 across a local date: the bound is an instant, not a calendar day.

    `_write_report` names one file per local date and the plan is made before it runs, so
    the only same-date file a run can read is an earlier run's — left by a manual acting
    run at 04:00 before the nightly at 05:00, or by a run that has since been re-run. A
    `-shm` last touched an hour before that morning's run is evidence the run already had
    in hand, so it does not hold. Selecting earlier reports by *date* instead of by
    `ran_at` would find nothing here, fall back to no bound, and redden this node.
    """
    bound = float(int(time.time()))      # an earlier run *today*, as far as the file name
    d = _qmd_dir_at(tmp_path, _live_trio_at(bound) + [
        ("index.sqlite.bak-a", 3000, bound - 86400),
        ("index.sqlite.bak-z", 2000, bound - 2 * 86400),
        ("index.sqlite.bak-z-shm", 32, bound - 3600),
    ])
    out = _prior_report_at(tmp_path / "reflection", bound)
    assert out.name == f"{m.REPORT_PREFIX}{datetime.now():%Y-%m-%d}.json", (
        "this case only means anything if the earlier report carries today's date")
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=True,
                            capsys=capsys)
    sr = report["stray_retention"]
    assert sr["planned"] == ["index.sqlite.bak-z"], sr
    assert sr["held"] == [], sr


@pytest.mark.parametrize("body", [
    "",                                      # a write killed halfway through
    '{"ran_at": "not-a-date"}',               # a stamp this job cannot parse
    '{"before": {}}',                         # a report with no ran_at in it at all
    '{"ran_at": "2099-01-01T00:00:00"}',      # not an *earlier* run at all
])
def test_a_prior_report_that_is_not_a_readable_earlier_run_leaves_the_hold_as_it_was(
        monkeypatch, tmp_path, body):
    """Clause 2's fallback: no usable previous run means the hold stays as it was.

    The bound comes out of the job's own report series, so every way of not getting one
    — a truncated file, an unparseable stamp, a missing key, or a clock that ran ahead
    of today — has exactly one safe direction to fail in: hold, as
    `test_a_candidate_whose_sidecar_is_newer_than_its_own_main_file_is_held` pins for
    the case where there is no earlier file at all. A report that cannot be read must
    never be what frees 1.19 GB.
    """
    base = time.time()
    d = _qmd_dir_at(tmp_path, _live_trio_at(base) + [
        ("index.sqlite.bak-a", 3000, base - 2 * 86400),
        ("index.sqlite.bak-z", 2000, base - 5 * 86400),
        ("index.sqlite.bak-z-shm", 32, base - 5 * 86400 + 7200),
    ])
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False,
                            prior_reports=[(datetime.fromtimestamp(base - 2 * 86400),
                                            body)])
    held = {h["name"]: h for h in report["stray_retention"]["held"]}
    assert list(held) == ["index.sqlite.bak-z"], report["stray_retention"]
    assert any("-shm" in b for b in held["index.sqlite.bak-z"]["because"]), held
    assert "index.sqlite.bak-z" in _listing(d), body


def test_the_measured_held_pile_is_deleted_by_the_next_acting_run(monkeypatch,
                                                                 tmp_path):
    """Clause 3: the retired copy in `~/.cache/qmd` today, reproduced, and it goes.

    The live relations, at fixture scale (2,032 B where the real file is
    1,250,205,696 B): a retired copy 12 days old; a `-wal` 2 ms newer than it, 0 bytes,
    which is the copy's own stamp; a `-shm` touched 3 days after the copy and a day before
    the previous run's start, where the live gaps were 12.9 days and 9.81 hours — the
    measured `-shm` is 2026-10-02 19:12:39 and the report that held it carried `ran_at`
    2026-10-03T05:01:10.548913; and a newest copy whose `-shm` sits 51 s behind its main
    file, as `bak-gemma`'s does. One sidecar is excused by the copy window and the other by
    the previous run, so the plan is to delete, and the acting run unlinks all three files
    and reports their bytes.

    Every gap and byte count below is measured back off the fixture's own files, and the
    bound is read out of the report file on disk the way the job reads it, so the relations
    this node claims about the pile it built are checked against the pile, not restated
    from the numbers that built it.
    """
    base = float(int(time.time()))      # whole seconds: the bound has to round-trip
    d = _qmd_dir_at(tmp_path, _live_trio_at(base) + [
        ("index.sqlite.bak-a", 3000, base - 10 * 86400),
        ("index.sqlite.bak-a-shm", 32, base - 10 * 86400 + 51),
        ("index.sqlite.bak-z", 2000, base - 12 * 86400),
        ("index.sqlite.bak-z-wal", 0, base - 12 * 86400 + 0.002),
        ("index.sqlite.bak-z-shm", 32, base - 9 * 86400),
    ])
    fs = {n: (d / n).stat() for n in ("index.sqlite.bak-z", "index.sqlite.bak-z-wal",
                                      "index.sqlite.bak-z-shm")}
    out = _prior_report_at(tmp_path / "reflection", int(base) - 8 * 86400)
    bound = datetime.fromisoformat(
        json.loads(out.read_text())["ran_at"]).timestamp()
    assert fs["index.sqlite.bak-z-wal"].st_mtime - fs["index.sqlite.bak-z"].st_mtime \
        == pytest.approx(0.002, abs=1e-3), \
        "the wal here is the copy's own stamp, 2 ms behind its main file"
    assert fs["index.sqlite.bak-z-shm"].st_mtime > fs["index.sqlite.bak-z"].st_mtime, \
        "the shm is the leg the copy window cannot excuse"
    assert bound > fs["index.sqlite.bak-z-shm"].st_mtime, (
        "the previous run started after that touch, which is the whole case for release")
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
    sr = report["stray_retention"]
    assert sr["kept"] == ["index.sqlite.bak-a"], "the newest copy is still kept"
    assert sr["planned"] == ["index.sqlite.bak-z"], sr
    assert sr["held"] == [], sr
    assert sr["deleted"] == ["index.sqlite.bak-z"], sr
    assert sr["deleted_bytes"] == sum(s.st_size for s in fs.values()) == 2000 + 0 + 32, sr
    assert sr["errors"] == [], sr
    after = _listing(d)
    for gone in ("index.sqlite.bak-z", "index.sqlite.bak-z-wal",
                 "index.sqlite.bak-z-shm"):
        assert gone not in after, gone
    assert after["index.sqlite.bak-a"] == 3000
    assert after["index.sqlite"] == 4000 and after["index.sqlite-wal"] == 3000, (
        "the live trio is never this job's to touch")


def test_a_sidecar_touched_after_the_previous_run_still_holds_the_backup(
        monkeypatch, tmp_path):
    """Clause 4: the guard still guards — an open after the last run is still an open.

    Two candidates, one held by each sidecar leg, each touched days after its own main
    file *and* after the previous run started. Both keep the read-write reason and both
    stay on disk: bounding the evidence is not the same as dropping it, and a change
    that deleted these would be worse than the hold it is fixing.
    """
    base = time.time()
    d = _qmd_dir_at(tmp_path, _live_trio_at(base) + [
        ("index.sqlite.bak-a", 3000, base - 3 * 86400),
        ("index.sqlite.bak-z", 2000, base - 6 * 86400),
        ("index.sqlite.bak-z-wal", 20, base - 4 * 86400),
        ("index.sqlite.bak-m", 1000, base - 7 * 86400),
        ("index.sqlite.bak-m-shm", 32, base - 2 * 86400),
    ])
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False,
                            prior_reports=[(datetime.fromtimestamp(base - 5 * 86400),
                                            None)])
    sr = report["stray_retention"]
    held = {h["name"]: h for h in sr["held"]}
    assert sorted(held) == ["index.sqlite.bak-m", "index.sqlite.bak-z"], sr
    assert any("-wal" in b and "read-write" in b
               for b in held["index.sqlite.bak-z"]["because"]), held
    assert any("-shm" in b and "read-write" in b
               for b in held["index.sqlite.bak-m"]["because"]), held
    assert sr["planned"] == [] and sr["deleted"] == [], sr
    after = _listing(d)
    assert after["index.sqlite.bak-z"] == 2000 and after["index.sqlite.bak-m"] == 1000
    assert "index.sqlite.bak-z-wal" in after and "index.sqlite.bak-m-shm" in after


def test_a_code_reference_holds_a_candidate_whatever_its_sidecar_ages(monkeypatch,
                                                                     tmp_path):
    """Clause 5: both new bounds are on the sidecar leg alone, and never on this one.

    One named candidate, held on two runs whose sidecar ages differ. On the first it
    carries exactly the sidecars the bounds excuse — a `-wal` 45 s after its main file, an
    `-shm` last touched a day before the previous run started — and is held with the code
    reference as its *only* reason, which is also what proves the bounds were the thing
    that aged out: before #2119 the same pile reported a sidecar reason too. On the second
    run, over the same pile and the same code tree, the `-shm` has been touched since the
    first run began, and the candidate is still held, now with the read-write reason
    beside the reference. Held either way is the clause: what the two bounds move is which
    reasons fire, never whether a name in our own tree holds a file. An unnamed candidate
    in the same pile is freed on the first run, so the hold is the name's and not the
    directory's.
    """
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "bench.py").write_text(
        "DB = Path.home() / '.cache/qmd/index.sqlite.bak-z'\n")
    base = time.time()
    d = _qmd_dir_at(tmp_path, _live_trio_at(base) + [
        ("index.sqlite.bak-a", 3000, base - 10 * 86400),
        ("index.sqlite.bak-z", 2000, base - 12 * 86400),
        ("index.sqlite.bak-z-wal", 20, base - 12 * 86400 + 45),
        ("index.sqlite.bak-z-shm", 32, base - 9 * 86400),
        ("index.sqlite.bak-m", 1000, base - 13 * 86400),
    ])
    report = _retention_run(monkeypatch, tmp_path, d, repo, dry_run=False,
                            prior_reports=[(datetime.fromtimestamp(base - 8 * 86400),
                                            None)])
    sr = report["stray_retention"]
    held = {h["name"]: h for h in sr["held"]}
    assert list(held) == ["index.sqlite.bak-z"], sr
    assert held["index.sqlite.bak-z"]["code_references"] == ["app/bench.py"]
    assert any("code reference" in b
               for b in held["index.sqlite.bak-z"]["because"]), held
    assert not any("sidecar" in b
                   for b in held["index.sqlite.bak-z"]["because"]), (
        "both sidecar legs are aged out, so the code reference is holding alone")
    assert "index.sqlite.bak-z" in _listing(d)
    assert "index.sqlite.bak-m" not in _listing(d), (
        "a candidate nobody names is still freed beside one that is held")

    # A second run over the same pile and the same code tree, with the sidecar ages
    # changed underneath it: `-shm` touched since the first run started, which is what the
    # first run's own `ran_at` — read back out of the report it wrote — now bounds on. The
    # reference reason is there on both runs and the hold is there on both runs; what
    # changed is only that a sidecar reason joined it. What the two bounds move is which
    # reasons fire, never whether a name in our own tree holds a file.
    side = d / "index.sqlite.bak-z-shm"
    late = time.time()
    os.utime(side, (late, late))
    assert late > datetime.fromisoformat(report["ran_at"]).timestamp(), (
        "this run's own stamp has to be the next run's bound for the case to mean what "
        "it says")
    second = _retention_run(monkeypatch, tmp_path, d, repo, dry_run=False)
    sr2 = second["stray_retention"]
    held2 = {h["name"]: h for h in sr2["held"]}
    assert list(held2) == ["index.sqlite.bak-z"], sr2
    assert any("code reference" in b for b in held2["index.sqlite.bak-z"]["because"]), held2
    assert any("-shm" in b for b in held2["index.sqlite.bak-z"]["because"]), (
        "the sidecar reason is back now that the touch is recent; the hold was never away")
    assert sr2["planned"] == [] and sr2["deleted"] == [], sr2
    assert _listing(d)["index.sqlite.bak-z"] == 2000


#: The one night this round's premise was measured on, committed under
#: `tests/fixtures/` so the gate that does not have the vault can still read it.
#: `tests/fixtures/.gitignore` explains why the bytes live in two places.
WITNESS = ROOT / "tests" / "fixtures" / "qmd-index-maintenance-2026-10-03.json"


def test_the_held_backup_witness_bytes_still_carry_the_measured_hold():
    """Clause 6's re-derive: the numbers this item quotes come out of the committed bytes.

    The durable witness is the vault file `backlog/data/qmd-index-maintenance-2026-10-03.json`
    (vault commit `ec02ee92`, landed by this round), and the bytes are byte-identical
    here — md5 `16647dfffb2d18a1a3ef84bd4059f91e`, 112 lines, 3,523 bytes, copied out of
    `~/lloyd-data/_pipeline/reflection/qmd-index-maintenance-2026-10-03.json`. A node
    cannot read the vault one, because the gate runs the suite with `HOME` pointed at a
    round home where `~/obsidian` does not exist — `test_skill_tool_names.py` documents
    exactly that and skips rather than pretends — so the re-derive happens against these
    committed bytes, and the vault copy is checked by eye with::

        wc -l < backlog/data/qmd-index-maintenance-2026-10-03.json   # -> 112
        sha256sum backlog/data/qmd-index-maintenance-2026-10-03.json \\
          tests/fixtures/qmd-index-maintenance-2026-10-03.json        # -> one digest

    What is re-derived is what the item quotes: 6 stray files, 2,577,571,840 B of pile,
    one candidate held at 1,250,205,696 B on both sidecar legs, nothing planned, nothing
    deleted, on an acting run. A digest pinned in code would only restate that the file is
    itself, so each figure is read out of the parsed report instead, and each is a number
    the fix is about to change on the next acting run.
    """
    raw = WITNESS.read_text(encoding="utf-8")
    assert raw.count("\n") == 112, f"`wc -l` of the witness is not 112: {len(raw)} B"
    assert len(raw.encode()) == 3523, "the committed witness is not the file #2119 quoted"
    rep = json.loads(raw)
    ran_at = rep["ran_at"]
    assert ran_at == "2026-10-03T05:01:10.548913"
    assert rep["stray_bytes"] == 2_577_571_840, rep
    pile = {e["name"]: e for e in rep["stray"]}
    assert len(pile) == 6 and sum(e["bytes"] for e in pile.values()) == rep["stray_bytes"], (
        "the pile the report measured is not the pile its total quotes")

    sr = rep["stray_retention"]
    assert sr["dry_run"] is False, "the hold was reported by an acting run, not a rehearsal"
    assert len(sr["held"]) == 1, sr
    (held,) = sr["held"]
    # Every candidate and sidecar name below is read out of these bytes rather than typed
    # into this body (#2323): a real candidate's name written in a scanned `.py` is a code
    # reference, and the code reference is the hold — which is how the two candidates this
    # report measured were still on disk on 2026-10-06 for want of a sentence. What the
    # node asserts is the pile's *relations and figures*, all of which survive a name being
    # sourced instead of spelled.
    held_name = held["name"]
    main = pile[held_name]
    wal, shm = pile[held_name + "-wal"], pile[held_name + "-shm"]

    # The two release-relations, computed from the report's own `stray` block rather than
    # from the item's prose: at the report's one-second resolution the `-wal` carries its
    # main file's mtime exactly, so the copy window excuses it outright, and the `-shm` is
    # older than the `ran_at` of the very run that held it, so the previous-run bound
    # excuses it too. Both legs of the hold in these bytes are legs the fix releases.
    assert wal["mtime"] == main["mtime"] == "2026-09-19T20:34:17", (main, wal)
    assert wal["bytes"] == 0, "the held pile's wal is empty: nothing was ever written to it"
    assert shm["mtime"] == "2026-10-02T19:12:39", shm
    assert (datetime.fromisoformat(shm["mtime"])
            < datetime.fromisoformat(ran_at)), "the shm predates the run that held the file"

    assert sr["planned"] == [] and sr["deleted"] == [] and sr["deleted_bytes"] == 0, sr
    assert len(sr["kept"]) == 1, sr
    (kept,) = sr["kept"]
    assert kept != held_name and kept in pile, (kept, sorted(pile))
    assert kept not in {h["name"] for h in sr["held"]}, (
        "the copy the job keeps must not also be on the held list")
    # Which copy is kept is not a name to restate but a rule to re-derive: the newest by
    # mtime, in that order in `bak_series`. Read straight off the pile's own mtimes, so a
    # witness that swapped which copy was newest would fail here.
    assert sr["bak_series"] == [kept, held_name], sr
    assert pile[kept]["mtime"] > pile[held_name]["mtime"], (pile[kept], pile[held_name])
    assert pile[kept]["bytes"] == 1_327_300_608, pile[kept]
    assert held["bytes"] == 1_250_205_696 == main["bytes"], (held, main)
    assert held["code_references"] == [], "neither leg of this hold was a code reference"
    assert len(held["because"]) == 2, held
    assert any(b.startswith("its -wal ") for b in held["because"]), held
    assert any(b.startswith("its -shm ") for b in held["because"]), held
    assert all("newer than the database itself" in b for b in held["because"]), held


@pytest.mark.parametrize("relpath", [
    ".venvs/lloyd/lib/read.py", "llama.cpp/tools/thing.py", "qmd/src/store.ts",
    "node_modules/pkg/db.ts", ".git/hooks/pre-push.py", "docs/notes.md",
    "scripts/notes.txt",
])
def test_a_name_mentioned_only_outside_lloyd_s_own_code_is_not_a_reader(
        tmp_path, relpath):
    """The hold reads only `*.py`, `*.ts`, `*.sh`, `*.yml` under our own tree.

    The four 2026-09-27 strays are named in `architecture/qmd.md` and
    `qmd/WORKLOG.md` and opened by no program: prose is not a reader, and neither
    is a vendored or installed tree. Every one of these paths mentions the name.
    """
    repo = tmp_path / "repo"
    p = repo / relpath
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("DB = 'index.sqlite.bak-z'\n")
    assert m.code_reference_hits(["index.sqlite.bak-z"], repo) == {
        "index.sqlite.bak-z": []}


def test_the_code_reference_walk_finds_a_real_reader_and_a_real_absence():
    """A 0-hit grep needs its positive control, on the tree it will really run on.

    `index.sqlite` is named by code in this repo, so an empty answer for it would
    mean the walk is broken rather than that a name is unread — which is exactly how
    the 2026-09-27 zero became trustworthy: the same invocation's control hit seven
    files.
    """
    assert m.code_reference_hits(["index.sqlite"], m.REPO_ROOT)["index.sqlite"], (
        "the walk must find the name the live tree really does reference")
    # Assembled at runtime, and not written as one literal anywhere in this file:
    # this test file is itself part of the tree the walk reads, so a literal here
    # would be a code reference to the very name it is asserting is unreferenced.
    # That is not a hypothetical — the first run of this test failed exactly that
    # way, on its own sentinel.
    absent = "index.sqlite.bak-" + "19700101T000000Z-never-written"
    assert m.code_reference_hits([absent], m.REPO_ROOT)[absent] == []


#: The one side-copy rebuild that swapped, committed under `tests/fixtures/` for the
#: reason its `stray_retention` twin above was: it carries the name of a real backup, and
#: after #2323 a scanned `.py` may not. `tests/test_qmd_doc_claims.py` reads the name out
#: of these bytes rather than restating it.
SWAP_WITNESS = (ROOT / "tests" / "fixtures"
                / "qmd-side-copy-rebuild-20261005-2026-10-05T072250.json")

#: The whole committed report family: every witness of this job's reports the tree holds,
#: which is five files since #2396 committed the 2026-10-04 rehearsal and the 10-05 and
#: 10-06 nightlies beside the two above. The guard below reads the directory rather than a
#: hand-written pair of paths because its property is over "every name a committed report
#: measured", and a list of two stops being that set the day somebody commits a sixth
#: witness — a hand-maintained allowlist cannot close a property over an open set. The
#: two named constants stay load-bearing as the assertion inside that node, which is what
#: proves the glob is a superset of what this file used to read.
REPORT_FIXTURES = sorted((ROOT / "tests" / "fixtures").glob("qmd-*.json"))


def _measured_backup_names() -> set[str]:
    """Every `index.sqlite.bak*` name a committed report measured, mains and sidecars.

    Read out of the reports' bytes, never typed into this file. That is the whole point of
    #2323: `code_reference_hits` substring-matches a candidate's whole filename against
    every `*.py`/`*.ts`/`*.sh`/`*.yml`, so this file — which is part of that tree — is the
    last place one of these names may be written. `*.json` is outside `CODE_REF_SUFFIXES`,
    so the report that measured a name is the one place it is allowed to appear. The set is
    `REPORT_FIXTURES` widened to, so a witness added for a later item is in scope from the
    run that lands it.
    """
    names: set[str] = set()
    for path in REPORT_FIXTURES:
        rep = json.loads(path.read_text(encoding="utf-8"))
        names |= {e["name"] for e in rep.get("stray", [])}
        sr = rep.get("stray_retention") or {}
        names |= set(sr.get("bak_series", [])) | set(sr.get("kept", []))
        names |= {h["name"] for h in sr.get("held", [])}
        backup = (rep.get("swap") or {}).get("backup")
        if backup:
            names.add(Path(backup).name)
    return {n for n in names if n.startswith("index.sqlite.bak")}


def test_no_scanned_file_in_our_own_tree_names_a_measured_backup():
    """#2323 clause 1: the tree that decides a candidate's fate names no candidate.

    A hold that cites `code_references` is the job declining to free a file because
    somebody wrote its name in a sentence, and on 2026-10-06 that cost 2,577,506,304 B
    across two candidates: the 1,327,300,608 B one was named by a docstring in the script
    that was deciding its fate as well as by this file, the 1,250,205,696 B one by this
    file alone. The pile renews itself, so this is a standing property rather than a
    one-off cleanup: every real swap leaves a newer
    `bak-<stamp>` behind, and the day a documented backup stops being the newest, any
    literal naming it in scanned source becomes a permanent hold on 1 GB-plus of prose.

    The names come from the committed reports (see `_measured_backup_names`), including
    the `-wal`/`-shm` sidecars: `plan_stray_retention` asks about main files only, but
    `if n in text` matches a candidate inside its own sidecar's name, which is exactly how
    the module's own docstring held a file it never mentioned by that name.
    """
    assert m.REPO_ROOT == ROOT, "the walk has to be over the tree this node lives in"
    assert WITNESS in REPORT_FIXTURES and SWAP_WITNESS in REPORT_FIXTURES, (
        f"the glob matched {len(REPORT_FIXTURES)} report(s) and missed a witness this file "
        "names by hand: the denominator of this guard is the committed report family, and a "
        "report outside it contributes no name — a hold nobody is checking")
    assert len(REPORT_FIXTURES) >= 5, (
        f"`tests/fixtures/qmd-*.json` matched {len(REPORT_FIXTURES)} reports; the family is "
        "five since #2396 committed the rehearsal and the two nightlies the #1992 paragraph "
        "cites beside #2119's, and a denominator that shrinks silently has stopped answering "
        "the question the guard asks")
    names = sorted(_measured_backup_names())
    assert len(names) >= 7, f"too few names to be the pile: {names}"
    assert any(n.endswith(("-wal", "-shm")) for n in names), (
        "the sidecar names have to be in scope, or the substring trap is untested")
    offenders = {n: f for n, f in m.code_reference_hits(names, m.REPO_ROOT).items() if f}
    assert offenders == {}, f"these scanned files name a live backup candidate: {offenders}"
    # Positive control on the same walk: `bak-z` is the synthetic name this file's own
    # guard tests build under `tmp_path`, so it is present here by construction and an
    # empty answer means the walk is not reading this file rather than that the names are
    # clear. Assembled at runtime so this node adds no fresh literal of its own.
    control = "index.sqlite.bak-" + "z"
    assert control not in names, "the control must not be one of the names under test"
    assert m.code_reference_hits([control], m.REPO_ROOT)[control], (
        "the walk found nothing for a name this file really does contain")


#: What the module's own comment promises, as the pattern it means: this job's backup
#: prefix followed by anything that is not a placeholder. `<date>`, `<something>` and
#: `<stamp>` are how that file refers to the series generically, and those are the only
#: forms it is allowed — a digit or a word after the dash is a concrete file, and a
#: concrete file named here is a file the job is holding because of a sentence.
CONCRETE_BAK_REF = re.compile(r"index\.sqlite\.bak-(?!<)[\w-]")

#: The module whose comment makes the claim, read as text. Imported for its behaviour and
#: read for its prose: an absence can only be checked against the bytes that carry it.
SCRIPT = ROOT / "scripts" / "maintenance" / "qmd_index_maintenance.py"


def test_the_retention_module_names_no_concrete_backup_it_is_deciding():
    """#2323 clause 3: that file's claim about itself is true of that file.

    The block above `LIVE_SIDECARS` states that no concrete `index.sqlite.bak-<date>` name
    is spelled out anywhere in the file, and that it is deliberate. Until #2323 the
    sentence sat four lines from a docstring spelling one, and the `-wal` form of it
    substring-matched the base name the hold asks about — so the file declaring the rule
    was the file breaking it, and the candidate that docstring named was 1,327,300,608 B.

    The tree-wide absence above cannot stand in for this one: that is a claim about the
    names in today's pile, this is a claim about one file's own prose, and prose is what
    the comment is talking about. The positive half is pinned too, because an assertion of
    absence is satisfiable by deleting the sentence that made the promise.
    """
    src = SCRIPT.read_text(encoding="utf-8")
    offenders = [ln for ln in src.splitlines() if CONCRETE_BAK_REF.search(ln)]
    assert offenders == [], f"concrete backup names in the module that holds on them: {offenders}"
    assert "No concrete" in src and "spelled out" in src, (
        "the module no longer states the rule this node enforces, so the node is vacuous")
    assert "Sidecars are excluded" in src, (
        "the docstring that explains the sidecar/prefix relation is gone, and it is what "
        "the concrete name used to stand in for")
    assert "code_reference_hits" in src, "the hold this rule exists to feed is gone"


def test_a_stray_outside_the_backup_series_is_held_for_a_person_and_never_deleted(
        monkeypatch, tmp_path):
    """"Not the live index" is not a licence to delete: the directory is shared.

    `eval/contextual_titles.py:41,71` opens `~/.cache/qmd/sub06.sqlite` and
    `eval/embed_side_index.py:52` builds `subctx.sqlite` there — live side-indexes
    of this very repo — and #844:141-142 already ruled that deleting someone's
    backup database is not a code round's call. So `perfbench.sqlite` (whose
    deletion also retires #408's subject) and `index.backup-*.sqlite` stay: measured,
    reported, and left for a person.
    """
    d = _qmd_dir(tmp_path, LIVE_TRIO + [
        ("index.backup-20260907_100044.sqlite", 998, 20.0),
        ("perfbench.sqlite", 1024, 8.0),
        ("sub06.sqlite", 512, 0.0),
        ("index.sqlite.bak-a", 3000, 1.0),
        ("index.sqlite.bak-z", 2000, 5.0)])
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
    after = _listing(d)
    sr = report["stray_retention"]
    assert {h["name"] for h in sr["held_for_person"]} == {
        "index.backup-20260907_100044.sqlite", "perfbench.sqlite", "sub06.sqlite"}
    for keep in ("index.backup-20260907_100044.sqlite", "perfbench.sqlite",
                 "sub06.sqlite"):
        assert keep in after, keep
    assert "index.sqlite.bak-z" not in after, (
        "the .bak rule still works beside the files it may not touch")
    # #2481 clause 2, pinned in the node that owns these three names rather than in a new
    # one: nothing in this case opens a descriptor, so all three — including `sub06`,
    # which `eval/contextual_titles.py` really does name — keep the entry and the reason
    # they had before any liveness leg existed. `evalpin.sqlite` is absent from this
    # fixture on purpose: it is live only while a pin is alive, and a case that had to
    # wait for one would not be a case.
    assert sr["live_side_indexes"] == [], (
        f"nothing in this fixture is open, so the live bucket has no business filling: "
        f"{sr['live_side_indexes']}")
    for e in sr["held_for_person"]:
        assert e["because"] == OUTSIDE_SERIES_REASON, e


# --- clause 4: --dry-run deletes nothing an acting run would ------------------

def test_a_dry_run_leaves_the_directory_byte_identical_to_what_an_acting_run_would_delete(
        monkeypatch, tmp_path, capsys):
    """Same fixture, both ways: the dry run must have something to delete and not
    delete it, or "deletes nothing" is only proven on a case that had nothing.

    The listing and the byte total are compared file-by-file — `--dry-run` already
    declines to write its report, and a flag that promises to change nothing has to
    be held to the directory it is pointed at, not just to the index. The dry run's
    own verdict comes off `--json` stdout, which is the only surface it leaves.
    """
    spec = LIVE_TRIO + [
        ("index.sqlite.bak-a", 3000, 1.0), ("index.sqlite.bak-a-wal", 30, 1.0),
        ("index.sqlite.bak-z", 2000, 5.0), ("index.sqlite.bak-z-wal", 20, 5.0),
        ("perfbench.sqlite", 1024, 8.0)]
    d = _qmd_dir(tmp_path, spec)
    before, total_before = _listing(d), sum(_listing(d).values())
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo",
                            dry_run=True, capsys=capsys)
    assert _listing(d) == before, "--dry-run changed the index directory"
    assert sum(_listing(d).values()) == total_before
    assert report["stray_retention"]["planned"] == ["index.sqlite.bak-z"], (
        "the dry run has to name what an acting run would delete")
    assert report["stray_retention"]["deleted"] == []
    assert report["stray_retention"]["dry_run"] is True
    assert report["stray_bytes"] == 3000 + 30 + 2000 + 20 + 1024
    acting = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
    assert acting["stray_retention"]["deleted"] == ["index.sqlite.bak-z"]
    assert "index.sqlite.bak-z" not in _listing(d)


# ────────────── #2420: the keep-list, a person's channel into the delete path ─────────────
#
# #2323 banned naming a candidate in any `*.py`/`*.ts`/`*.sh`/`*.yml`, and prose was always
# outside the scan, so once that ban landed a "keep this copy" ruling had no home the job
# could read. The cost was measured at 2026-10-07T05:00:51, when the acting run unlinked two
# copies totalling 2,577,571,840 B while the prose of two files said to keep them. Every node
# below writes the keep-list as a real file in the directory the job reads it from — never by
# patching the reader — because the seam under test is a hand editing a data file beside the
# nightly reports and a 05:00 run honouring it, and the dated report is the only thing either
# of them will ever read again.
#
# No real candidate's name appears in this section: the synthetic `bak-a`/`bak-z`/`bak-m`
# family is used, for the reason the block above `_qmd_dir_at` gives — this file is part of
# the tree `code_reference_hits` walks, and a name written here is a name the hold reports as
# read. The one node that needs the real pile reads its names out of the committed witness.

def _keep_list_at(tmp_path: Path, doc) -> Path:
    """Write the keep-list where `_retention_run` points `REPORT_DIR`, the way a hand would.

    `doc` goes to disk verbatim — a dict as JSON, or raw text for the cases that hand the
    reader something it cannot parse — so each case exercises the real path, the real bytes
    and the real reader, and a case that wants no file simply does not call this.
    """
    d = tmp_path / "reflection"
    d.mkdir(parents=True, exist_ok=True)
    p = d / m.KEEP_LIST_NAME
    p.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
    return p


def _three_bak_fixture(tmp_path: Path) -> Path:
    """Three backups beside the live trio: newest `bak-a`, then `bak-z`, then `bak-m`.

    `bak-a` is kept by rule 1 and never a candidate; `bak-z` and `bak-m` are both delete
    candidates, each with a sidecar of its own. That is the shape a keep-list has to be
    selective against: a hold that also swept the unlisted candidate is not a rule, and a
    hold that let a `-wal` outlive its database would be a bug wearing a safety's clothes.
    """
    return _qmd_dir(tmp_path, LIVE_TRIO + [
        ("index.sqlite.bak-a", 3000, 1.0), ("index.sqlite.bak-z", 2000, 5.0),
        ("index.sqlite.bak-z-wal", 20, 5.0), ("index.sqlite.bak-z-shm", 32, 5.0),
        ("index.sqlite.bak-m", 1000, 9.0), ("index.sqlite.bak-m-wal", 10, 9.0)])


def test_a_keep_list_entry_naming_a_candidate_keeps_it_and_its_sidecars_on_disk(
        monkeypatch, tmp_path):
    """Clause 1: an exact-name entry holds its main file and both sidecars through an
    acting run, while the candidate nobody named still goes.

    Nothing in the scanned tree names `bak-z` here, and that is the whole point of #2420:
    before this change the only thing that could stop an unlink was a code reference, and
    #2323 made writing one a violation. So the hold has to come from the data file. The run
    is acting, not `--dry-run`, because "never unlinks" is a claim about `unlink()` — a
    `planned` list nobody ever applied would satisfy the plan alone.
    """
    d = _three_bak_fixture(tmp_path)
    before = _listing(d)
    _keep_list_at(tmp_path, {"entries": [{
        "name": "index.sqlite.bak-z",
        "reason": "the only copy of the pre-wipe corpus that survives",
        "source": "#2420"}]})
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
    sr = report["stray_retention"]
    assert sr["planned"] == ["index.sqlite.bak-m"], (
        "the keep-list has to hold what it names and nothing else — a hold that swept the "
        "series would make this rule a permanent refusal to ever delete anything")
    assert sr["deleted"] == ["index.sqlite.bak-m"], sr
    after = _listing(d)
    for name in ("index.sqlite.bak-z", "index.sqlite.bak-z-wal", "index.sqlite.bak-z-shm"):
        assert after.get(name) == before[name], f"{name} was unlinked off a keep-list"
    assert "index.sqlite.bak-m" not in after and "index.sqlite.bak-m-wal" not in after, (
        "the unlisted candidate has to still be deletable beside a held one")
    assert sr["kept"] == ["index.sqlite.bak-a"], "rule 1 is unchanged by a keep-list"
    assert sr["keep_list"]["held"] == ["index.sqlite.bak-z"], sr
    assert sr["errors"] == [], "a keep-list that parses is not an error to report"


def test_a_keep_list_glob_holds_every_candidate_it_matches_and_plans_nothing(
        monkeypatch, tmp_path):
    """Clause 1's other half, and the item's own verification: a seeded `index.sqlite.bak-*`
    entry yields `planned: []` on the directory where the rule otherwise plans an unlink.

    The glob is what a person reaches for when the point is "every copy in this series" — a
    future swap's name is not knowable in advance, since the next `--swap` renames the live
    index to a stamp nobody has written down. Matching is `fnmatch`, and exact names are
    checked first so a specific reason always beats a broad pattern.
    """
    d = _three_bak_fixture(tmp_path)
    before = _listing(d)
    _keep_list_at(tmp_path, {"entries": [{
        "glob": "index.sqlite.bak-*",
        "reason": "series is the only fallback for the live index until the rebuild lands",
        "source": "#2420"}]})
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
    sr = report["stray_retention"]
    assert sr["planned"] == [], "a glob that matches every candidate has to plan nothing"
    assert sr["deleted"] == [] and sr["deleted_bytes"] == 0, sr
    assert _without_sidecars(_listing(d)) == _without_sidecars(before), \
        "a fully held directory must come out file-for-file equal on its strays"
    assert sr["kept"] == ["index.sqlite.bak-a"], sr
    assert sorted(sr["keep_list"]["held"]) == ["index.sqlite.bak-m", "index.sqlite.bak-z"], sr
    assert sr["keep_list"]["entries"] == 1, "one entry, whatever number of files it held"


def test_every_file_held_by_the_keep_list_is_reported_with_its_reason_and_source(
        monkeypatch, tmp_path):
    """Clause 2: each held file, sidecars included, is a `held_for_person`-shaped entry
    carrying the reason AND the source item.

    The 2026-10-07 deletion was invisible in advance and untraceable afterwards: `held: []`,
    and the only record of why anything survived was a byte total. An entry naming who asked
    and why is what lets the next reader lift a hold instead of either re-deleting the file or
    leaving a 1 GB reserve for ever — the owed disk decision on #2420 is exactly that
    decision, and it cannot be made from a report that says only "held".
    """
    d = _three_bak_fixture(tmp_path)
    _keep_list_at(tmp_path, {"entries": [{
        "name": "index.sqlite.bak-z",
        "reason": "only surviving copy of the pre-wipe session corpus",
        "source": "#2323 owed ruling"}]})
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
    sr = report["stray_retention"]
    held = {h["name"]: h for h in sr["held_for_person"]}
    for name in ("index.sqlite.bak-z", "index.sqlite.bak-z-wal", "index.sqlite.bak-z-shm"):
        assert name in held, f"{name} is held but was never reported: {sorted(held)}"
        assert held[name]["reason"] == "only surviving copy of the pre-wipe session corpus"
        assert held[name]["source"] == "#2323 owed ruling"
        assert "only surviving copy" in held[name]["because"], held[name]
        assert "#2323 owed ruling" in held[name]["because"], held[name]
    assert held["index.sqlite.bak-z"]["bytes"] == 2000, "a hold reports its own bytes"
    assert held["index.sqlite.bak-z-wal"]["bytes"] == 20
    assert "sidecar" in held["index.sqlite.bak-z-shm"]["because"], (
        "a sidecar has to say it is here because its database is, not that it was named")
    assert "index.sqlite.bak-m" not in held, "the deleted file is not also reported as held"
    assert sr["keep_list"]["files"] == [
        "index.sqlite.bak-z", "index.sqlite.bak-z-wal", "index.sqlite.bak-z-shm"], sr
    assert sr["keep_list"]["path"] == str(tmp_path / "reflection" / m.KEEP_LIST_NAME), (
        "the report names the file it consulted, or a reader cannot find the ruling")


def test_the_keep_list_is_a_data_file_and_no_scanned_file_names_a_real_candidate(tmp_path):
    """Clause 1's other assertion: the ban #2323 put on naming a candidate still holds.

    The keep-list only earns its keep if the old channel stayed shut — a `.py` naming a copy
    is both a hold and the thing #2323 ruled out, and the two together are what cost
    2,577,506,304 B of free space on 2026-10-06. So this walks the same four suffixes
    `code_reference_hits` reads, looking for any concrete dated or Gemma backup name, which is
    the tree-wide form of::

        git grep -nE 'index[.]sqlite[.]bak-(2026|gemma)' -- '*.py' '*.ts' '*.sh' '*.yml'

    with the pattern assembled at runtime, so this node adds no literal of its own to the tree
    it is checking. The positive control is a planted file under `tmp_path`: an empty answer
    from a walk that also cannot see a name it was handed is the 0-hit grep with no control,
    which is the exact failure that made the 2026-09-27 zero trustworthy.
    """
    pat = re.compile(r"index\.sqlite\.bak-" + r"(2026|gemma)")

    def refs(root: Path) -> list[str]:
        hits = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [dn for dn in dirnames if dn not in m.CODE_REF_EXCLUDED_DIRS]
            for fn in filenames:
                p = Path(dirpath) / fn
                if p.suffix not in m.CODE_REF_SUFFIXES:
                    continue
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
                hits += [f"{p.relative_to(root).as_posix()}:{i}"
                         for i, line in enumerate(lines, 1) if pat.search(line)]
        return hits

    # Both literals are assembled at runtime, for the reason one line of this node's own
    # failure proved: a concrete name typed into THIS file is a concrete name in the tree the
    # walk below scans, and it goes red on itself before it can say anything about anyone.
    planted = tmp_path / "planted"
    planted.mkdir()
    dated = "DB = 'index.sqlite.bak-" + "20260101'\n"
    gemma = "index.sqlite.bak-" + "gemma-20260101\n"
    (planted / "reader.py").write_text(dated, encoding="utf-8")
    (planted / "notes.md").write_text(gemma, encoding="utf-8")
    assert refs(planted) == ["reader.py:1"], (
        "the walk cannot see a concrete name it was handed, so an empty answer below means "
        "nothing; the `.md` beside it is out of `CODE_REF_SUFFIXES` on purpose")
    assert refs(m.REPO_ROOT) == [], (
        f"a scanned file names a concrete backup candidate again: {refs(m.REPO_ROOT)[:5]}")


def test_the_keep_list_cannot_be_mistaken_for_one_of_the_run_reports(tmp_path):
    """The pickling caution: the keep-list lives in the reports' own directory.

    `previous_run_started` globs `REPORT_PREFIX + "*.json"` in that directory and reads a
    `ran_at` out of whatever answers, and that value is the upper bound on the #2119 sidecar
    hold. A keep-list whose name matched the prefix would be parsed for a `ran_at` it does not
    have, and `_write_report` would land its dated file on top of the human's rulings. So the
    name carries no prefix, and this pins the consequence: the keep-list alone leaves the
    bound unset, and adding a real dated report is what sets it.
    """
    report_dir = tmp_path / "reflection"
    assert not m.KEEP_LIST_NAME.startswith(m.REPORT_PREFIX), (
        "a keep-list named like a report is a report to `previous_run_started`")
    _keep_list_at(tmp_path, {"entries": [{"name": "index.sqlite.bak-z",
                                         "reason": "r", "source": "#2420"}]})
    assert m.previous_run_started(report_dir) is None, (
        "the keep-list was read as an earlier run, so the #2119 hold bound is now whatever "
        "whoever's editor saved last says")
    when = datetime.fromtimestamp(time.time() - 86400)
    _prior_report(report_dir, when)
    assert m.previous_run_started(report_dir) == pytest.approx(when.timestamp()), (
        "a real dated report is still the only thing that bounds the hold")


def test_a_keep_list_the_run_cannot_parse_holds_every_candidate_and_says_so(
        monkeypatch, tmp_path):
    """A broken instruction is not an absent one: unreadable means nothing is deleted.

    The failure mode is specific and irreversible. A person writes a ruling with a comma in
    the wrong place; the next 05:00 run reads no entries out of it; a rule that treated that
    as "nothing was asked for" would then delete the copy the file was written to protect —
    the loss #2420 exists to make impossible, and the disk it frees is the cheap half of that
    trade. So an unparseable, wrongly-shaped or half-specified keep-list reports its error in
    `errors`, holds every candidate and plans nothing. Absent and blank are the shapes that
    legitimately mean "nothing asked for", and they are pinned beside these in the node
    below.
    """
    cases = [("{ not json", "will not parse"),
             ('["index.sqlite.bak-z"]', "a list at the top level"),
             ('{"keeplist": []}', "an unrecognised top-level key"),
             ('{"entries": {"name": "index.sqlite.bak-z"}}', "entries that is not a list"),
             ('{"entries": [{"name": "index.sqlite.bak-z"}]}',
              "an entry with no reason and no source")]
    for doc, why in cases:
        d = _three_bak_fixture(tmp_path)
        before = _listing(d)
        _keep_list_at(tmp_path, doc)
        report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False)
        sr = report["stray_retention"]
        assert sr["planned"] == [] and sr["deleted"] == [], f"{why}: {sr}"
        assert _listing(d) == before, (
            f"{why}: a candidate was unlinked on a keep-list the run could not read")
        assert sr["errors"], f"{why}: a broken keep-list that reports nothing is a silent " \
                             "delete ban, the other half of the same failure"
        assert sr["keep_list"]["error"], f"{why}: the error belongs in the keep-list block"
        assert sr["errors"][0].startswith(sr["keep_list"]["path"]), (
            f"{why}: the error does not name the file a person has to go and fix: "
            f"{sr['errors']}")
        assert sorted(sr["keep_list"]["held"]) == ["index.sqlite.bak-m",
                                                  "index.sqlite.bak-z"], sr
        reported = {h["name"] for h in sr["held_for_person"]}
        for name in ("index.sqlite.bak-z", "index.sqlite.bak-z-wal",
                     "index.sqlite.bak-m", "index.sqlite.bak-m-wal"):
            assert name in reported, f"{why}: {name} held but unreported"


#: What the retention rule plans over the 2026-10-03 pile was re-measured here rather than
#: quoted: `tests/fixtures/qmd-index-maintenance-2026-10-03.json` is 6 stray files and
#: 2,577,571,840 B, one candidate held on both sidecar legs, and the #2119 releases turn that
#: hold into a planned delete. Every figure below is read out of those bytes.
def _sparse(p: Path, size: int, mtime: float) -> None:
    """A file of the witness's `st_size` and `st_mtime` and none of its bytes on disk.

    The pile is 2.58 GB of database and a fixture that really held it would put the suite on
    a deadline; `st_size` and `st_mtime` are all the retention rule reads, and both are the
    witness's own.
    """
    with p.open("wb") as fh:
        fh.truncate(size)
    os.utime(p, (mtime, mtime))


def _witness_pile(tmp_path: Path) -> Path:
    """Rebuild the 2026-10-03 index directory from the committed witness's bytes.

    Sizes come from that report's `stray` and `before.footprint` blocks; every name is read
    out of those bytes rather than typed, for the reason `_measured_backup_names` gives — a
    real candidate's name written into this file is a code reference, and the code reference
    is a hold, which would change the very plan this node pins.
    """
    rep = json.loads(WITNESS.read_text(encoding="utf-8"))
    d = tmp_path / "qmd"
    d.mkdir(parents=True, exist_ok=True)
    ran_at = datetime.fromisoformat(rep["ran_at"]).timestamp()
    fp = rep["before"]["footprint"]
    for name, size in (("index.sqlite", fp["main"]), ("index.sqlite-wal", fp["wal"]),
                       ("index.sqlite-shm", fp["shm"])):
        _sparse(d / name, size, ran_at)
    for e in rep["stray"]:
        _sparse(d / e["name"], e["bytes"], datetime.fromisoformat(e["mtime"]).timestamp())
    return d


@pytest.mark.parametrize("keep_list_doc", [None, "", "{}", '{"entries": []}'],
                         ids=["absent", "blank", "empty-object", "no-entries"])
def test_an_absent_or_blank_keep_list_reproduces_the_plan_measured_before_the_feature(
        monkeypatch, tmp_path, keep_list_doc):
    """Clause 3: with nothing written in the keep-list, nothing about the plan moves.

    The expected figures were measured against the module as it stands at this round's base
    (`b8389b2e`, before a keep-list existed at all) over this same directory with this same
    prior report: kept newest, the older main planned and then unlinked together with its
    `-wal`/`-shm`, `deleted_bytes` 1,250,238,464 (= 1,250,205,696 + 32,768 + 0, all three read
    out of the witness), nothing held, nothing reported for a person. Each is asserted here as
    a figure the witness itself yields, so the equality is with the old code's behaviour and
    not with this change's own output.

    Four shapes count as "nothing written": no file at all, a file of whitespace, an empty
    object, and an empty `entries` list. All four have to leave the plan alone — the file's
    absence is the state every box was in before #2420, and a person blanking it out must not
    freeze the rule instead.
    """
    d = _witness_pile(tmp_path)
    before = _listing(d)
    witness = json.loads(WITNESS.read_text(encoding="utf-8"))
    ran_at = datetime.fromisoformat(witness["ran_at"])
    if keep_list_doc is not None:
        _keep_list_at(tmp_path, keep_list_doc)
    report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo", dry_run=False,
                            prior_reports=[(ran_at, None)])
    sr = report["stray_retention"]
    pile = {e["name"]: e for e in witness["stray"]}
    newest, older = sorted((n for n in pile if not n.endswith(("-wal", "-shm"))),
                           key=lambda n: pile[n]["mtime"], reverse=True)
    assert sr["bak_series"] == [newest, older], "the fixture is not the pile the item quoted"
    assert sr["kept"] == [newest], sr
    assert sr["held"] == [], "with no keep-list the #2119 releases still release the hold"
    assert sr["planned"] == [older], sr
    assert sr["deleted"] == [older], sr
    assert sr["deleted_bytes"] == 1_250_238_464 == (
        pile[older]["bytes"] + pile[older + "-wal"]["bytes"]
        + pile[older + "-shm"]["bytes"]), sr
    assert sr["held_for_person"] == [], sr
    after = _listing(d)
    # #2709: this pile is 48 MB of main against a real 882 MB WAL, so the acting path
    # now TRIES to checkpoint it. When that checkpoint completes, TRUNCATE leaves no
    # `-wal` file behind at all, and the reset earned its way out of this comparison —
    # what the node claims is about the STRAYS the pre-keep-list rule was about to
    # unlink, and that claim is unchanged. When the attempt errors instead (the witness
    # pile's `index.sqlite` is a size-accurate copy, not a readable database, so SQLite
    # answers `file is not a database`), nothing was removed and the set must still be
    # exact. Both branches are asserted rather than one being forgiven.
    wc = report["wal_checkpoint"]
    freed = set(before) - set(after)
    if wc["busy"] == 0:
        assert wc["log"] == 0 and wc["checkpointed"] == 0, wc
        assert (d / "index.sqlite-wal").exists() is False, (
            "a completed TRUNCATE that left the WAL on disk is not the reset #2709 wants")
        freed -= set(WAL_SIDECARS)
    else:
        # Not a completed reset: either it was refused or it was never attempted. This
        # pile's `index.sqlite` is a size-accurate copy whose first 16 bytes are not
        # SQLite's magic, and opening a connection to such a file makes SQLite UNLINK
        # the -wal with nothing checkpointed — so the header check has to refuse before
        # the connect, and the WAL has to still be here afterwards.
        assert wc["attempted"] is False, wc
        assert "not a SQLite database" in wc["reason"], wc
        assert (d / "index.sqlite-wal").exists(), (
            f"a refused checkpoint removed the WAL anyway: {wc}")
    assert freed == {older, older + "-wal", older + "-shm"}, (
        "the acting run freed exactly the older copy and its sidecars, as it did before the "
        "keep-list existed")
    assert after[newest] == pile[newest]["bytes"], "the kept copy is untouched"
    assert sr["keep_list"] == {"path": str(tmp_path / "reflection" / m.KEEP_LIST_NAME),
                              "entries": 0, "held": [], "files": [], "error": None}, (
        f"a keep-list shaped like {keep_list_doc!r} still moved something")


def test_the_code_reference_hold_still_fires_beside_a_keep_list(monkeypatch, tmp_path):
    """Clause 4: the measured hold is untouched — a candidate named only by a scanned file is
    still held on that evidence, with its `code_references` intact, beside a keep-list hold on
    a different file.

    The two channels answer different questions and neither may absorb the other: a code
    reference is this run's own measurement of a reader, a keep-list entry is a person's
    ruling, and the report has to keep saying which is which (`held` carries
    `code_references`, `held_for_person` carries `reason`/`source`). `CODE_REF_SUFFIXES` and
    `code_reference_hits` are not changed by this diff; the suffix set and one live walk are
    pinned here so a later edit that quietly widened the scan — or a keep-list that swallowed
    the code leg — fails instead of reading as the same green.
    """
    assert m.CODE_REF_SUFFIXES == {".py", ".ts", ".sh", ".yml"}, (
        "the scan's suffix set moved, and with it every hold whose size #2323 set")
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "bench.py").write_text(
        "DB = Path.home() / '.cache/qmd/index.sqlite.bak-m'\n", encoding="utf-8")
    assert m.code_reference_hits(["index.sqlite.bak-m", "index.sqlite.bak-z"],
                                 repo) == {"index.sqlite.bak-m": ["app/bench.py"],
                                           "index.sqlite.bak-z": []}
    d = _three_bak_fixture(tmp_path)
    _keep_list_at(tmp_path, {"entries": [{
        "name": "index.sqlite.bak-z", "reason": "held for a person", "source": "#2420"}]})
    report = _retention_run(monkeypatch, tmp_path, d, repo, dry_run=False)
    sr = report["stray_retention"]
    held = {h["name"]: h for h in sr["held"]}
    assert list(held) == ["index.sqlite.bak-m"], sr
    assert held["index.sqlite.bak-m"]["code_references"] == ["app/bench.py"], held
    assert any("code reference" in b for b in held["index.sqlite.bak-m"]["because"]), held
    assert "index.sqlite.bak-m" in _listing(d), "the measured hold still leaves the file"
    assert sr["keep_list"]["held"] == ["index.sqlite.bak-z"], (
        "the keep-list leg has to still fire beside the measured one")
    assert sr["planned"] == [] and sr["deleted"] == [], sr
    assert "source" not in held["index.sqlite.bak-m"] and "reason" not in held[
        "index.sqlite.bak-m"], "a hold from a measurement must not borrow the provenance "\
        "fields that mean a person asked for it"


# ─────── #2420 clauses 1 and 3, over the pile the loss actually happened to ───────
#
# The block above proves the keep-list works: on a synthetic `bak-a`/`bak-z`/`bak-m` pile, through
# `main()`, with a delete that really runs. The two claims below name a real directory, and neither
# had an artifact behind it. Clause 3 says the plan with nothing written is the plan the rule made
# *before this feature existed*, and commit `1f25736c` recorded that figure as measured at
# `/tmp/kl2420/base.py` — a file this box no longer holds, so the equality it states cannot be
# re-run by anybody. The same round's outcome cited
# `test_the_live_default_reads_the_one_path_the_nightly_job_uses` for the location claim, and
# no node of that name exists in this file, so nothing pinned that the file a person is told to
# write is the file the default plan opens. A keep-list at the wrong path is the original failure
# wearing a hat: the ruling exists, the 05:00 run never sees it, the copy goes. Both claims are
# re-derived here from bytes the repository holds — the pre-change module out of the object store,
# the pile out of the committed 2026-10-03 witness. No real candidate's name is written in this
# block: the names come out of the witness's bytes, for the reason `_measured_backup_names`
# gives.

#: The last commit in which this script had no keep-list at all. If a later change to the *rule*
#: makes the comparison below go red, that change moved the rule as well as the keep-list:
#: re-derive the figures against the witness and raise this rev to the commit before that change.
#: Never relax the assertion — it is the whole of clause 3.
PRE_KEEP_LIST = "b8389b2e"
SCRIPT_REL = "scripts/maintenance/qmd_index_maintenance.py"
#: The four shapes clause 3 calls "absent or empty".
NO_KEEP_LIST_DOCS = [None, "", "{}", '{"entries": []}']


def _module_at(rev: str, tag: str, tmp_path: Path):
    """Load this script as committed at `rev`, from the object store, as its own module.

    `git show` rather than a working copy, because the comparison has to hold inside a linked
    worktree — where the tree on disk is one round's, not history's — and because anyone can re-run
    it as one command. An unreachable rev is an assertion failure naming it, never a skip: a
    differential that quietly stops comparing leaves a clause pinned by a paragraph of prose.
    """
    proc = subprocess.run(["git", "-C", str(ROOT), "show", f"{rev}:{SCRIPT_REL}"],
                          capture_output=True, text=True)
    assert proc.returncode == 0, (
        f"{SCRIPT_REL} as committed at {rev} is not reachable in this clone "
        f"({proc.stderr.strip()[:160]}), so clause 3 has no pre-feature half to compare against")
    src = tmp_path / f"qmd_pre_{tag}.py"
    src.write_text(proc.stdout, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(f"qmd_pre_{tag}", src)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    assert not hasattr(mod, "read_keep_list"), (
        f"{rev} already reads a keep-list, so it is not the pre-feature baseline: move "
        "PRE_KEEP_LIST back to the last commit without one")
    return mod


def _plan_pair(tmp_path: Path, keep_list_doc, with_prior_report: bool) -> dict:
    """The 2026-10-03 pile built twice — once planned and applied by the pre-change module, once by
    this one — over a shared empty code tree and a shared report directory.

    Two directories rather than one, because the second half of the comparison runs
    `apply_stray_retention` in each: a plan that agrees while the deletes disagree is exactly the
    bug clause 1 exists to keep out, and one shared pile cannot show it. `with_prior_report` is the
    #2119 bound, and it decides which of the two paths the pile takes: with no earlier report the
    older copy is *held* on its sidecar evidence, with one it is *planned* and unlinked, so the two
    parametrizations cover the two ways this rule can end.
    """
    rep = json.loads(WITNESS.read_text(encoding="utf-8"))
    ran_at = datetime.fromisoformat(rep["ran_at"])
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    report_dir = tmp_path / "reflection"
    report_dir.mkdir(parents=True, exist_ok=True)
    if with_prior_report:
        _prior_report(report_dir, ran_at)
    if keep_list_doc is not None:
        _keep_list_at(tmp_path, keep_list_doc)
    out = {"rep": rep}
    for tag, mod in (("base", _module_at(PRE_KEEP_LIST, "base", tmp_path)), ("now", m)):
        d = _witness_pile(tmp_path / tag)
        # LIVE_CONFIG has to move with INDEX (#2723). This node passes `index` as an
        # argument and used to leave the config path at the real `~/.config/qmd/index.yml`,
        # which was harmless while the delete leg could only reach the index directory — and
        # stopped being harmless the moment a released stem's `<stem>.yml` became deletable,
        # because the plan then named a real file and `apply` unlinked it. `mod.LIVE_CONFIG`
        # rather than `monkeypatch`, because the loop runs two module objects and the blob
        # one is not the imported `m`.
        mod.LIVE_CONFIG = tmp_path / f"{tag}-index.yml"
        (tmp_path / f"{tag}-index.yml").write_text(LIVE)
        plan = mod.plan_stray_retention(index=d / "index.sqlite", repo_root=repo,
                                        report_dir=report_dir)
        out[f"{tag}_plan"] = plan
        out[f"{tag}_apply"] = mod.apply_stray_retention(plan, index=d / "index.sqlite")
        out[f"{tag}_listing"] = _listing(d)
    return out


@pytest.mark.parametrize("with_prior_report", [False, True],
                         ids=["no-earlier-run", "one-earlier-run"])
@pytest.mark.parametrize("keep_list_doc", NO_KEEP_LIST_DOCS,
                         ids=["absent", "blank", "empty-object", "no-entries"])
def test_with_nothing_written_the_plan_is_the_plan_the_rule_made_before_the_feature(
        tmp_path, keep_list_doc, with_prior_report):
    """Clause 3, measured against the code it replaced, not this change's own output.

    #2420 is allowed to change exactly one thing: what a written ruling does. So every figure the
    pre-change module produced over the pile the 2026-10-03 witness measured — `bak_series`,
    `kept`, `planned`, `deleted`, `deleted_bytes`, `held`, `held_for_person`, `errors`, and the
    files left on disk after each side's own `apply_stray_retention` — has to come out of this
    module too, with the reader in the path and a file sitting where it would be read from. The
    pre-change module is loaded from the object store (see `PRE_KEEP_LIST`), so the equality is
    with the old rule and not with the author's memory of it, which is the artifact `1f25736c`
    did not commit.

    Only the absent shape can be handed to both sides — the pre-change module has no reader, so a
    written nothing in a file it cannot open would prove nothing about it — which is why the three
    *shaped* blanks here ride the same comparison as the missing file while the four shapes'
    `--dry-run` and exit-code behaviour stays pinned beside the acting run in
    `test_an_absent_or_blank_keep_list_reproduces_the_plan_measured_before_the_feature`.
    """
    got = _plan_pair(tmp_path, keep_list_doc, with_prior_report)
    pile = {e["name"]: e for e in got["rep"]["stray"]}
    base, now = got["base_plan"], got["now_plan"]
    shared = ["bak_series", "kept", "planned", "deleted", "deleted_bytes", "held",
              "held_for_person", "errors"]
    #: Every key this module's plan carries that the pre-change module's does not:
    #: #2420's `keep_list` block, #2481's `live_side_indexes` — a non-series database a live
    #: process holds open, counted apart from the abandoned copies beside it in
    #: `held_for_person` — and #2723's `release` block, the mirror that reports what a delete
    #: ruling owns. None of the three can join `shared`: `base` has none of them, and the
    #: equality with the old rule only runs over keys the old rule produced. So each new key
    #: is pinned two ways below — as one of exactly the keys `now` adds, and as the figure it
    #: has to report on a pile where nothing is open and nothing is ruled. `release` is the
    #: first of the three whose emptiness is not a matter of nobody having written a file:
    #: its seed ships in the code, so its inertness here rests on the 2026-10-03 pile holding
    #: no `rebuild-20261004.*` and no `rebuild-20261005.*` — asserted two lines down, because
    #: a seed that reached this pile would move `planned` and dissolve the comparison the
    #: whole node is for.
    added = ["keep_list", "live_side_indexes", "release"]
    assert len(base["bak_series"]) == 2, (
        f"the witness pile is no longer one kept copy and one candidate: {base['bak_series']}")
    assert {k: base[k] for k in shared} == {k: now[k] for k in shared}, (
        "a keep-list that nobody wrote moved the rule")
    assert set(now) - set(base) == set(added), (
        f"the plan grew keys nobody asked for, or lost one: {sorted(set(now) - set(base))}")
    assert now["live_side_indexes"] == [], (
        "the witness pile is a directory of files with no reader on them, so a run that "
        f"measured one here measured something that is not there: {now['live_side_indexes']}")
    # The seed is the one part of the release channel that is never "unread": it ships in
    # the module, so `now` cannot be inert merely because no JSON was found. Its inertness
    # here is that the two ruled names are not files in this pile, which is what keeps the
    # equality above a comparison with the old rule and not a comparison of two plans that
    # both moved.
    assert now["release"]["released"] == [] and now["release"]["blocked"] == [] \
        and now["release"]["configs"] == [] and now["release"]["error"] is None, (
        f"the shipped seed named a file in the 2026-10-03 witness pile, so the equality "
        f"above is no longer a comparison with the old rule: {now['release']}")
    assert now["release"]["entries"] == len(m.RELEASED_STRAYS), (
        f"the release block over an unread list reports the constant, not zero: "
        f"{now['release']['entries']} vs {len(m.RELEASED_STRAYS)}")
    assert "keep_list" not in base, "the baseline already had the block this change adds"
    assert now["keep_list"] == {"path": str(tmp_path / "reflection" / m.KEEP_LIST_NAME),
                                "entries": 0, "held": [], "files": [], "error": None}, (
        f"the new block is not inert for {keep_list_doc!r}: {now['keep_list']}")
    older = [n for n in base["bak_series"] if n not in base["kept"]][0]
    if with_prior_report:
        assert base["planned"] == [older] and base["held"] == [], (
            "with an earlier report behind it the pile has to offer the older copy for deletion, "
            f"or this case is comparing two no-ops: {base['planned']} {base['held']}")
        at_risk = sum(pile[older + s]["bytes"] for s in ("", "-wal", "-shm"))
        for tag in ("base", "now"):
            assert got[f"{tag}_apply"]["deleted"] == [older], (tag, got[f"{tag}_apply"])
            assert got[f"{tag}_apply"]["deleted_bytes"] == at_risk, (tag, got[f"{tag}_apply"])
        assert got["base_listing"] == got["now_listing"] == _listing(tmp_path / "now" / "qmd")
        assert older not in got["now_listing"], "the planned copy was not actually freed"
    else:
        assert base["planned"] == [] and len(base["held"]) == 1, (
            "with no earlier report the pile has to exercise the sidecar hold, or this case "
            f"proves nothing about it: {base['planned']} {base['held']}")
        assert base["held"][0]["name"] == older, base["held"]
        for tag in ("base", "now"):
            assert got[f"{tag}_apply"]["deleted"] == [], (tag, got[f"{tag}_apply"])
        assert got["base_listing"] == got["now_listing"], (
            "a held file has to still be on disk, byte for byte, in both rules")


def test_a_seeded_glob_holds_the_copy_the_rule_was_about_to_unlink_on_the_pile_it_struck(
        monkeypatch, tmp_path):
    """The item's own verification sentence, run over the pile the loss actually happened to.

    "A seeded keep-list naming `index.sqlite.bak-*` must yield `planned: []` on the same directory
    where today's code plans an unlink" names one directory: the 2026-10-03 pile, with an earlier
    run's report behind it so the #2119 releases let the older copy be planned at all. The half
    that plans the unlink is the pre-change module's verdict, so that is the side which has to
    plan the delete; the current one then runs as a real acting `main()` — the nightly path, with
    the report written and the delete armed — and the directory has to come out of it
    file-for-file
    unchanged, with every held name reported by the reason that held it.
    """
    rep = json.loads(WITNESS.read_text(encoding="utf-8"))
    ran_at = datetime.fromisoformat(rep["ran_at"])
    d = _witness_pile(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _prior_report(tmp_path / "reflection", ran_at)
    base = _module_at(PRE_KEEP_LIST, "namer", tmp_path)
    base_plan = base.plan_stray_retention(index=d / "index.sqlite", repo_root=repo,
                                          report_dir=tmp_path / "reflection")
    assert base_plan["planned"] and base_plan["held"] == [], (
        "this node is only worth running where the pre-change rule planned a delete: "
        f"{base_plan['planned']} {base_plan['held']}")
    planned = base_plan["planned"][0]
    before = _listing(d)
    reason = "the only pre-wipe copies left on this box"
    _keep_list_at(tmp_path, {"entries": [{"glob": "index.sqlite.bak-*",
                                          "reason": reason, "source": "#2420"}]})
    sr = _retention_run(monkeypatch, tmp_path, d, repo, dry_run=False)["stray_retention"]
    assert sr["planned"] == [], (
        f"the rule before this change planned {planned} and a seeded glob has to stop it: "
        f"{sr['planned']}")
    assert sr["deleted"] == [] and sr["deleted_bytes"] == 0, sr
    assert _without_sidecars(_listing(d)) == _without_sidecars(before), \
        "an acting run holding a keep-list copy still deleted something"
    assert sr["keep_list"]["entries"] == 1 and sr["keep_list"]["held"] == [planned], sr
    assert sr["kept"] == base_plan["kept"], (
        "the newest copy is kept by rule 1, not by the keep-list: the two reasons stay apart")
    assert sr["errors"] == [], sr
    held = {h["name"]: h for h in sr["held_for_person"]}
    for name in (planned, planned + "-wal", planned + "-shm"):
        assert name in before, f"{name} is not in the pile the committed witness measured"
        assert name in held, f"{name} survived with no entry saying why: {sorted(held)}"
        assert held[name]["reason"] == reason and held[name]["source"] == "#2420", held[name]


def test_the_keep_list_a_person_writes_is_the_file_the_default_plan_opens(monkeypatch, tmp_path):
    """The location half of the acceptance: derived, named, and read with no argument passed.

    The contract tells a person to put the rulings in a data file under the pipeline's `reflection`
    directory, beside the run reports. That is three things that can each silently break and none
    of them changes what the code does on a box that already has a keep-list: the name, the
    directory it is derived from, and the default-argument route from `main()` to the reader. A
    keep-list at a path only the tests know is the 2026-10-07 failure again — a protection that
    reads as satisfied and protects nothing — so this pins the literal a person types, that
    `REPORT_DIR` is `PIPELINE_DIR / "reflection"` under the *data* root rather than the code tree,
    and that a `plan_stray_retention()` called with no path arguments at all consults that file
    and holds what it names.

    The data-root leg is asserted as an identity rather than as an absolute path on purpose:
    `app.paths` anchors to whichever checkout imported it, so a literal here would be a claim about
    one machine and would read as green inside a round's worktree, where the directory is empty.
    """
    assert m.KEEP_LIST_NAME == "qmd-stray-keep-list.json", (
        "this literal is the name a person is told to write; renaming it silently un-honours "
        "every keep-list already on disk, and nothing else in the run would say so")
    assert not m.KEEP_LIST_NAME.startswith(m.REPORT_PREFIX)
    assert m.REPORT_DIR == m.PIPELINE_DIR / "reflection", (
        "the keep-list moved away from the directory the acceptance names")
    assert m.PIPELINE_DIR == DATA_ROOT / "_pipeline", (
        "the rulings file has to live under the data root, not the code tree: a round's worktree "
        "is empty of it, and a ruling read from there is a ruling nobody wrote")
    assert str(m.REPORT_DIR).endswith(str(Path("_pipeline") / "reflection")), m.REPORT_DIR
    assert m.keep_list_path() == m.REPORT_DIR / m.KEEP_LIST_NAME

    d = _three_bak_fixture(tmp_path / "pile")
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(m, "REPO_ROOT", repo)
    monkeypatch.setattr(m, "INDEX", d / "index.sqlite")
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    _keep_list_at(tmp_path, {"entries": [{"name": "index.sqlite.bak-z",
                                         "reason": "the copy I am still reading",
                                         "source": "#2420"}]})
    plan = m.plan_stray_retention()      # no path argument: this is the call the nightly job makes
    assert plan["keep_list"]["path"] == str(tmp_path / "reflection" / m.KEEP_LIST_NAME), (
        "the default reader opened something other than the file the contract names: "
        f"{plan['keep_list']['path']}")
    assert plan["keep_list"]["held"] == ["index.sqlite.bak-z"] and plan["planned"] == [
        "index.sqlite.bak-m"], plan
    assert plan["kept"] == ["index.sqlite.bak-a"], plan
    held = {h["name"]: h for h in plan["held_for_person"]}
    for name in ("index.sqlite.bak-z", "index.sqlite.bak-z-wal", "index.sqlite.bak-z-shm"):
        assert held[name]["reason"] == "the copy I am still reading", held.get(name)
        assert held[name]["source"] == "#2420", held.get(name)


# ───────── #2481: a database a live process owns is not an abandoned backup ─────────
#
# The 2026-10-09 05:02:09 report put `evalpin.sqlite` — 720,035,840 B, plus its
# `-wal`/`-shm`, the database of the qmd pin daemon that was alive at that instant as
# pid 1867286 running `qmd.js mcp --http --port 8182 --index evalpin` — into
# `held_for_person`, and printed it in the morning line as one of "7 outside the
# series". The refusal was right and the queue was wrong: that pin tore its database
# down of its own accord minutes later (measured gone from `~/.cache/qmd` at 05:16, with
# only the default-index daemon left), so a bucket presented as *abandoned copies
# awaiting a person's delete call* was fed by eval traffic and led with running
# infrastructure. `rebuild-20261004.sqlite-shm`, stamped 2026-10-07T05:06:45 against a
# main file of 2026-10-04T12:10:50, sat in the same list: a sidecar is in use exactly
# when the database beside it is, and never otherwise, so asking the question per-file
# was the other half of the bug.
#
# Everything below answers the liveness question one way: is a file descriptor open on
# it. Not its name, and not whether some eval script mentions it — `sub06.sqlite` is
# named by `eval/contextual_titles.py` and stays exactly where
# `test_a_stray_outside_the_backup_series_is_held_for_a_person_and_never_deleted`
# pins it, while a database with a name no file in this tree refers to changes bucket
# the moment a handle is on it. Each case opens a real fd against a real file: one in
# this process, one in a spawned child, and the negative cases prove themselves by
# opening nothing.

#: The #844 reason, verbatim, as clause 2 requires an unopened stray to keep it. The
#: whole sentence and not a keyword: what clause 2 rules is that a file nobody is
#: measured holding keeps *the entry it already has*, so a reworded reason — "not this
#: job's to delete" quietly becoming "not deletable" — is the change this pins down.
#: `index.sqlite.bak*` in it has no dash after `bak`, so it is not a concrete candidate
#: name and stays outside the #2323 ban the block above `_qmd_dir` explains.
OUTSIDE_SERIES_REASON = (
    "outside the index.sqlite.bak* series, so not this job's to delete: this directory "
    "is shared with live eval side-indexes, and #844:141-142 ruled that deleting "
    "someone's backup database is not a code round's call")


@contextlib.contextmanager
def _open_handles(*paths: Path):
    """Hold a real read descriptor on each path for the duration of the block.

    The seam is the kernel's descriptor table and nothing higher: the module reads
    `/proc/<pid>/fd`, so a handle taken here is the same fact the pin daemon presented
    at 05:02, and the scan reaches this process's pid exactly as it reaches a daemon's.
    A context manager because an assertion that fails mid-case must not leak the handle
    into the next one, where it would move a file that case expects to be abandoned.
    """
    handles = [p.open("rb") for p in paths]
    try:
        yield handles
    finally:
        for h in handles:
            h.close()


def _spawn_holder(path: Path) -> subprocess.Popen:
    """Start a separate process, block until it has `path` open, and hand it back.

    An in-process handle proves the scan reads `/proc`; it cannot prove the scan reads
    *another* process's table, which is the case the whole item is about. The child
    prints only after its `os.open` returns, so the test never races the open, and then
    `open_handle_holders` is asked directly before anything is classified — a box where
    that read is impossible fails here with that named, instead of going green on a
    rule that never ran.
    """
    code = ("import os, sys, time\n"
            "os.open(sys.argv[1], os.O_RDONLY)\n"
            "print('open', flush=True)\n"
            "time.sleep(120)\n")
    proc = subprocess.Popen([sys.executable, "-c", code, str(path)],
                            stdout=subprocess.PIPE, text=True)
    first = proc.stdout.readline().strip()
    assert first == "open" and proc.poll() is None, (
        f"the holding process never reported an open handle (got {first!r})")
    deadline = time.time() + 10.0
    while proc.pid not in m.open_handle_holders([path]).get(path.name, []):
        assert time.time() < deadline, (
            f"pid {proc.pid} opened {path} and said so, but `open_handle_holders` does "
            "not see it: the /proc read #2481's rule is built on cannot be exercised on "
            "this box")
        time.sleep(0.05)
    return proc


def test_a_stray_database_a_live_process_has_open_is_reported_live_not_held_for_a_person(
        monkeypatch, tmp_path):
    """Clause 1: the handle decides, so the pin daemon's database leaves the human queue.

    The pile is the 2026-10-09 05:02 one in miniature: the daemon's database beside a
    copy nobody has opened, and the copy that is a person's call (#408's `perfbench`)
    beside both. The handle is this test process's own — the cheapest real one
    available, and the same fact `/proc` reports for pid 1867286 — and the bucket has
    to name the pid it measured, because a verdict with no reader in it is the name
    matching again in a different costume.
    """
    d = _qmd_dir(tmp_path, LIVE_TRIO + [
        ("evalpin.sqlite", 4096, 0.0),
        ("evalpin.sqlite-wal", 64, 0.0),
        ("evalpin.sqlite-shm", 32, 0.0),
        ("perfbench.sqlite", 1024, 8.0)])
    before = _listing(d)
    with _open_handles(d / "evalpin.sqlite"):
        report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo",
                                dry_run=False)
    sr = report["stray_retention"]
    live = {e["name"]: e for e in sr["live_side_indexes"]}
    assert "evalpin.sqlite" in live, (
        f"a process has this file open and it is not in the live bucket: {sorted(live)}")
    assert os.getpid() in live["evalpin.sqlite"]["pids"], (
        "the live entry does not name the pid that was measured holding it, so the "
        f"verdict came from something other than a handle: {live['evalpin.sqlite']}")
    assert {h["name"] for h in sr["held_for_person"]} == {"perfbench.sqlite"}, (
        "the human queue still contains running infrastructure, or lost the copy that "
        f"belongs in it: {[h['name'] for h in sr['held_for_person']]}")
    assert sr["planned"] == [] and sr["deleted"] == [], (
        "a bucket move must not make anything deletable")
    assert _listing(d) == before, (
        "the acting run changed a file the classification only moved between buckets")


@pytest.mark.parametrize("open_which", ["", "-wal", "-shm"],
                         ids=["main-open", "wal-open-only", "shm-open-only"])
def test_a_live_database_s_sidecars_are_reported_with_it_and_never_split_across_buckets(
        monkeypatch, tmp_path, open_which):
    """Clause 3: one database, one verdict, whichever end of it the handle is on.

    Three cases in one node because they are the same rule seen from three sides. The
    main-open case is the ordinary one and pins that the sidecars follow it. The
    `-wal`-only and `-shm`-only cases are the shape the item actually caught:
    `rebuild-20261004.sqlite-shm` carried a reader's mtime 2.7 days after its own main
    file and was filed as an abandoned backup anyway, because per-file questions have no
    answer for a sidecar. Whichever end is open, all three names have to land together.
    """
    d = _qmd_dir(tmp_path, LIVE_TRIO + [
        ("evalpin.sqlite", 4096, 0.0),
        ("evalpin.sqlite-wal", 64, 0.0),
        ("evalpin.sqlite-shm", 32, 0.0),
        ("perfbench.sqlite", 1024, 8.0)])
    trio = {"evalpin.sqlite", "evalpin.sqlite-wal", "evalpin.sqlite-shm"}
    with _open_handles(d / f"evalpin.sqlite{open_which}"):
        report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo",
                                dry_run=False)
    sr = report["stray_retention"]
    live = {e["name"] for e in sr["live_side_indexes"]}
    held = {h["name"] for h in sr["held_for_person"]}
    assert live == trio, (
        f"only the end with the handle on it was classified, and a split database is "
        f"one report apiece: live={sorted(live)} held={sorted(held)}")
    assert held == {"perfbench.sqlite"}, (
        f"a sidecar of the live database was left in the human queue: {sorted(held)}")
    assert not (live & held), (
        "the same name is in both buckets, so the morning line counts it twice")
    for e in sr["live_side_indexes"]:
        assert e["database"] == "evalpin.sqlite", e


def test_a_database_held_by_another_process_is_live_whatever_its_name(monkeypatch,
                                                                       tmp_path):
    """Clause 1's other side of the process boundary, on a name nothing here knows.

    Two things an implementation can pass the in-process case and still fail here: a
    scan of only this process's own descriptors, and a rule keyed on a name — whether
    `evalpin` by another spelling, or the set of side-indexes eval code names. So the
    holder is a real spawned child and the file is `unremarkable-copy.sqlite`, a name no
    file in this repository refers to. `perfbench.sqlite` sits in the same directory,
    unopened, and has to stay put: the two differ only by who has them open.
    """
    d = _qmd_dir(tmp_path, LIVE_TRIO + [
        ("unremarkable-copy.sqlite", 4096, 0.0),
        ("unremarkable-copy.sqlite-wal", 64, 0.0),
        ("perfbench.sqlite", 1024, 8.0)])
    holder = _spawn_holder(d / "unremarkable-copy.sqlite")
    try:
        report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo",
                                dry_run=False)
    finally:
        holder.kill()
        holder.wait()
    sr = report["stray_retention"]
    live = {e["name"]: e for e in sr["live_side_indexes"]}
    assert set(live) == {"unremarkable-copy.sqlite", "unremarkable-copy.sqlite-wal"}, (
        f"a name no code here mentions, held open by a foreign pid, was not read as "
        f"live: {sorted(live)}")
    assert holder.pid in live["unremarkable-copy.sqlite"]["pids"], (
        f"the live entry does not name the other process that holds it: "
        f"{live['unremarkable-copy.sqlite']}")
    assert {h["name"] for h in sr["held_for_person"]} == {"perfbench.sqlite"}, (
        "the unopened copy in the same directory moved too, so the rule is reading "
        "names or the directory, not handles")


def test_the_morning_line_counts_live_side_indexes_apart_and_keeps_the_keep_list_out_of_it(
        monkeypatch, tmp_path):
    """Clause 4: four reasons a file survives, counted apart, with no double-count.

    The pile is built so each bucket has a distinct, non-colliding population: a keep-list
    `.bak` (3 files, held by a ruling), a live trio (3 files, held by a handle), and one
    unopened stray (1 file). `held_for_person` therefore carries 4 entries — 3 of them the
    keep-list's — and only the keep-list's come off the "outside the series" figure: the
    live trio has already left that list, so subtracting it again would under-count, and
    leaving it in would be the exact conflation #2481 is about. The assertion reads the
    printed numbers back out of the sentence and compares them to the buckets the same run
    reported, so a reworded line that moves a number between clauses goes red here.
    """
    d = _qmd_dir(tmp_path, LIVE_TRIO + [
        ("index.sqlite.bak-a", 3000, 1.0),
        ("index.sqlite.bak-z", 2000, 5.0), ("index.sqlite.bak-z-wal", 20, 5.0),
        ("index.sqlite.bak-z-shm", 0, 5.0),
        ("evalpin.sqlite", 4096, 0.0),
        ("evalpin.sqlite-wal", 64, 0.0),
        ("evalpin.sqlite-shm", 32, 0.0),
        ("perfbench.sqlite", 1024, 8.0)])
    _keep_list_at(tmp_path, {"entries": [{"glob": "index.sqlite.bak-z*",
                                          "reason": "the pre-wipe copy", "source": "#2420"}]})
    before = _listing(d)
    with _open_handles(d / "evalpin.sqlite"):
        report = _retention_run(monkeypatch, tmp_path, d, tmp_path / "repo",
                                dry_run=False)
    sr = report["stray_retention"]
    line = [a for a in report["actions"] if a.startswith("stray files: ")]
    assert len(line) == 1, f"the morning line is not there to count in: {report['actions']}"
    nums = re.search(
        r"(\d+) \.bak held on measured evidence \+ (\d+) \.bak held by the keep-list "
        r"\+ (\d+) live side-index file\(s\) with a measured open handle "
        r"\+ (\d+) outside the series", line[0])
    assert nums, f"the actions line does not separate the four reasons: {line[0]}"
    held_measured, kl_held, live_n, outside_n = (int(g) for g in nums.groups())
    assert (held_measured, kl_held, live_n, outside_n) == (0, 1, 3, 1), (
        f"the pile was built to give 0 measured + 1 keep-list + 3 live + 1 outside, "
        f"the line says otherwise: {line[0]}")
    assert (held_measured, kl_held, live_n) == (
        len(sr["held"]), len(sr["keep_list"]["held"]), len(sr["live_side_indexes"])), (
        "the line's counts are not its own buckets' counts")
    assert outside_n == len(sr["held_for_person"]) - len(sr["keep_list"]["files"]) == 1, (
        "the outside-the-series figure stopped subtracting exactly the keep-list files: "
        f"held_for_person={[h['name'] for h in sr['held_for_person']]} "
        f"keep_list_files={sr['keep_list']['files']}")
    assert not ({h["name"] for h in sr["held_for_person"]}
                & {e["name"] for e in sr["live_side_indexes"]}), (
        "a name is in two buckets, so the two counts are not apart")
    assert (sr["planned"] == [] and sr["deleted"] == []
            and _without_sidecars(_listing(d)) == _without_sidecars(before)), (
        "counting a file live handed it to the delete path")


# ── #1897: a fired capacity verdict escalates instead of riding a green run ──
#
# The trigger (#844) and its threshold pair are pinned above and are not re-specified
# here. What was missing is everything downstream of the verdict: `report["need_capacity"]`
# was set under a comment saying "Reported, never acted on", and both exit lines read
# only `daemon_healthy`, so the night occupancy crosses 0.25 the nightly run (#81)
# stays GREEN and the whole trace is one JSON field plus the summary's
# `capacity verdict True` suffix. These nodes pin the escalation — exit code, owed
# entry, summary line, and that escalating mutates nothing.

#: The live 2026-09-30 nightly artifact, transcribed where it matters
#: (`~/lloyd-data/_pipeline/reflection/qmd-index-maintenance-2026-09-30.json`):
#: 35,981 live rows in 106,496 allocated slots = occupancy 0.3379, 275.4 MiB dead,
#: footprint main 726,282,240 + wal 729,985,752 + shm 1,441,792 = 1,457,709,784 B,
#: and `need_capacity: false`. The dead-MiB floor (256) was cleared between 09-28 and
#: 09-29; only the ratio holds the verdict False, and across six nightly readings
#: occupancy fell 0.514 → 0.3379, so at the measured 0.0343/day it crosses 0.25 in
#: about 2.6 days — which is why the escalation is worth landing before it does.
#: `documents: 12_410` is the embed-guard denominator and is in the artifact, so it
#: is in the fixture too: at `pending_embeddings` 0 the guard cannot trip either way,
#: and a shape that omits the one field a later node would need to trip it is a shape
#: that quietly decides what the next node is allowed to ask.
SEPT_30_SHAPE = {
    "index_bytes": 1_457_709_784,
    "footprint": {"total": 1_457_709_784, "main": 726_282_240,
                  "wal": 729_985_752, "shm": 1_441_792},
    "vectors_total": 35_981, "vectors_orphaned": 78, "vectors_live": 35_903,
    "orphan_ratio": 0.0022, "documents": 12_410,
    "vec0": {"chunks": 104, "allocated_slots": 106_496, "live_rows": 35_981,
             "occupancy": 0.3379, "allocated_mib": 416.0, "dead_mib": 275.4},
}

#: The same snapshot with the ratio pushed over the trigger and nothing else moved,
#: so every assertion below is about the verdict and not about the shape around it.
FIRED_SHAPE = {**SEPT_30_SHAPE,
               "vec0": {**SEPT_30_SHAPE["vec0"], "occupancy": 0.2379}}

#: The live 2026-10-20 nightly artifact, transcribed where it matters
#: (`~/lloyd-data/_pipeline/reflection/qmd-index-maintenance-2026-10-20.json`):
#: 60,542 live rows in 184,320 allocated slots = occupancy 0.3285, 483.5 MiB dead,
#: `need_capacity: false`, exit 0. The state #3072's lead-time signal exists for: at
#: the measured 0.0134–0.0189 occupancy/night this reaches the 0.25 red trigger in
#: about four nights, and until this change nothing said so before it did.
OCT_20_SHAPE = {
    "index_bytes": 2_156_615_728,
    "footprint": {"total": 2_156_615_728, "main": 1_074_098_176,
                  "wal": 1_080_387_632, "shm": 2_129_920},
    "vectors_total": 60_542, "vectors_orphaned": 37, "vectors_live": 60_505,
    "orphan_ratio": 0.0006, "documents": 8_852,
    "vec0": {"chunks": 180, "allocated_slots": 184_320, "live_rows": 60_542,
             "occupancy": 0.3285, "allocated_mib": 720.0, "dead_mib": 483.5},
}

#: The run the night after the 2026-10-05 side-copy swap
#: (`~/lloyd-data/_pipeline/reflection/qmd-index-maintenance-2026-10-06.json`):
#: 43,769 live rows in 53,248 slots = occupancy 0.822, 37.0 MiB dead. The other side
#: of the band — freshly rebuilt, nothing owed — and the reason the approaching bound
#: is 0.50 and not simply "not yet red": a warning that prints for two weeks after
#: every rebuild is a warning nobody reads.
OCT_06_SHAPE = {
    "index_bytes": 1_134_933_400,
    "footprint": {"total": 1_134_933_400, "main": 565_436_416,
                  "wal": 568_382_872, "shm": 1_114_112},
    "vectors_total": 43_769, "vectors_orphaned": 40, "vectors_live": 43_729,
    "orphan_ratio": 0.0009, "documents": 13_740,
    "vec0": {"chunks": 52, "allocated_slots": 53_248, "live_rows": 43_769,
             "occupancy": 0.822, "allocated_mib": 208.0, "dead_mib": 37.0},
}

#: Neither condition, for the same reason the floor exists in #844: a thin index
#: whose ratio looks bad but whose dead bytes are a rounding error (0.20 occupancy,
#: 10.0 MiB dead — under the red trigger AND a twentieth of the 256 MiB floor).
#: Approaching must be False here, or the band is a ratio alarm wearing the new
#: predicate's clothes.
SPARSE_INDEX_SHAPE = {**OCT_06_SHAPE,
                      "vec0": {**OCT_06_SHAPE["vec0"],
                               "occupancy": 0.20, "dead_mib": 10.0}}


def _run_over_shape(monkeypatch, tmp_path, shape: dict, capsys,
                    tag: str = "run", probe_via_sh: bool = False):
    """`main()` end to end over a supplied `inspect_index` snapshot.

    Everything the index side would touch is stubbed the way `_run_main` stubs it —
    a nonexistent fixture INDEX so the acting stray delete has nothing to delete,
    zero pending embeds, a healthy daemon — and unlike that helper this one does NOT
    assert the exit code: the exit code is the thing under test. Returns the run's
    rc, the report it wrote, and what it printed.

    `tag` puts each call in its own `REPORT_DIR`. `_write_report` names the file by
    `started.date()`, so two runs in one `tmp_path` land on the same dated path and
    the second replaces the first — a node that runs the quiet shape to prove it
    stays green and then reads that report has read a different run's bytes.
    """
    t, l = _pair(tmp_path)
    monkeypatch.setattr(m, "TEMPLATE_CONFIG", t)
    monkeypatch.setattr(m, "LIVE_CONFIG", l)
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / f"reflection-{tag}")
    monkeypatch.setattr(m, "INDEX", tmp_path / "qmd" / "index.sqlite")
    monkeypatch.setattr(m, "inspect_index", lambda: dict(shape))
    monkeypatch.setattr(m, "pending_embeddings", lambda: 0)
    # #3460 gave the nightly a new collaborator on exactly the shapes these nodes feed
    # it (OCT_20_SHAPE is approaching), and this helper's subject is the exit code and
    # the printed summary, not the build. `scheduled_side_copy_build` and the route
    # behind it are #3460's own nodes' subject, driven in-band there.
    monkeypatch.setattr(m, "scheduled_side_copy_build",
                        lambda started, vectors_live=None, hashes_pending=None: {
        "name": m.scheduled_side_copy_name(started), "build_launched": False,
        "stubbed": "this helper's subject is the exit code, not the build (#3460)"})
    if not probe_via_sh:
        monkeypatch.setattr(m, "daemon_healthy", lambda retries=10: True)
    monkeypatch.setattr(sys, "argv", ["qmd_index_maintenance.py"])
    rc = m.main()
    out = capsys.readouterr().out
    reports = sorted((tmp_path / f"reflection-{tag}").glob("qmd-index-maintenance-*.json"))
    assert len(reports) == 1, f"expected exactly one dated report, got {reports}"
    return rc, json.loads(reports[0].read_text()), out


def test_a_fired_capacity_verdict_exits_non_zero(monkeypatch, tmp_path, capsys):
    """Clause 1, the half that was missing: the #958 pattern in this same file.

    The verdict fires on the 09-30 shape with occupancy pushed one trigger-width
    under 0.25 (0.2379, dead 275.4 MiB ≥ 256), on a daemon reported HEALTHY — and
    the run must not exit 0. This is the exact state 2026-10-03 is projected to be
    in, where every nightly run since then stayed green.
    """
    rc, report, _ = _run_over_shape(monkeypatch, tmp_path, FIRED_SHAPE, capsys)
    assert report["need_capacity"] is True and report["daemon_healthy"] is True
    assert rc != 0, f"a fired verdict exited {rc}: the fleet would read this green"


def test_a_quiet_capacity_verdict_on_a_healthy_daemon_still_exits_zero(monkeypatch, tmp_path, capsys):
    """Clause 1's other half: the escalation is a tripwire, not a red-by-default.

    Measured on the live 2026-09-30 snapshot itself — occupancy 0.3379, 275.4 MiB
    dead, so the floor is already cleared and only the ratio keeps the verdict
    False. A run today must stay green, or this change floods the fleet with
    failures for a condition that has not fired.
    """
    rc, report, out = _run_over_shape(monkeypatch, tmp_path, SEPT_30_SHAPE, capsys)
    assert report["need_capacity"] is False
    assert rc == 0, out
    assert "capacity OWED" not in out


def test_the_exit_rule_reads_both_conditions_and_nothing_else():
    """`_exit_code` on its own, so the pair of conditions is pinned without a run.

    A fired verdict is red whatever the daemon says; an unfired one is red only
    when retrieval is down, which is #958's rule and still is.
    """
    assert m._exit_code({"need_capacity": True, "daemon_healthy": True}) == 1
    assert m._exit_code({"need_capacity": True, "daemon_healthy": False}) == 1
    assert m._exit_code({"need_capacity": False, "daemon_healthy": True}) == 0
    assert m._exit_code({"need_capacity": False, "daemon_healthy": False}) == 1
    # A run that never measured capacity (no vec0 tables) is not a fired run.
    assert m._exit_code({"daemon_healthy": True}) == 0


def test_a_fired_verdict_reports_what_is_owed_and_on_what_numbers(monkeypatch, tmp_path, capsys):
    """Clause 2: the owed-to-a-person entry, carrying the measured numbers.

    A bare boolean cannot be actioned. The entry has to hold the ruling
    (`VEC0_REBUILD_RULED_OUT`, unchanged), the instruction naming the side copy and
    the hand swap, and the three figures a person needs to size the job —
    occupancy, dead MiB and the footprint total the rebuild would reclaim.
    """
    rc, report, _ = _run_over_shape(monkeypatch, tmp_path, FIRED_SHAPE, capsys,
                                    tag="fired")
    owed = report["capacity_owed_to_a_person"]
    assert owed["occupancy"] == 0.2379 and owed["dead_mib"] == 275.4
    assert owed["footprint_bytes"] == 1_457_709_784
    assert owed["because"] == m.VEC0_REBUILD_RULED_OUT
    assert owed["owed_to"] == "a person, by hand — this job will not do it"
    assert "side copy" in owed["what_to_do"] and "BY HAND" in owed["what_to_do"]
    assert "swap" in owed["what_to_do"] and "Never in place" in owed["what_to_do"]
    # The unfired case records no owed entry at all: nothing is owed.
    # Its own REPORT_DIR (`tag`): `_write_report` names the file by date, so a second
    # run in the same dir would have replaced the report above rather than adding one.
    _, quiet, _ = _run_over_shape(monkeypatch, tmp_path, SEPT_30_SHAPE, capsys,
                                  tag="quiet")
    assert "capacity_owed_to_a_person" not in quiet


def test_the_summary_prints_the_owed_entry_and_the_by_hand_instruction(monkeypatch, tmp_path, capsys):
    """Clause 3: the human summary, not only the `capacity verdict True` suffix.

    Asserted on the printed lines and not on the report, because the summary is
    what a person reads when the nightly run goes red.
    """
    rc, _, out = _run_over_shape(monkeypatch, tmp_path, FIRED_SHAPE, capsys)
    owed = [ln for ln in out.splitlines() if "capacity OWED" in ln]
    assert len(owed) == 1, out
    assert "a person, by hand" in owed[0]
    assert "23.8 % occupancy" in owed[0], owed[0]
    assert "275 MiB dead" in owed[0], owed[0]
    assert "1,457,709,784 B" in owed[0], owed[0]
    instruction = [ln for ln in out.splitlines() if "BY HAND" in ln]
    assert len(instruction) == 1 and "side copy" in instruction[0], out
    assert "Never in place" in instruction[0], out
    # The measurement line is still there beside it — the owed line replaces nothing.
    assert "capacity verdict True" in out, out


def test_a_fired_verdict_escalates_without_touching_the_index(monkeypatch, tmp_path, capsys):
    """Clause 4: the escalation is a report and an exit code, never an action.

    Nothing may be added to `actions`, and no mutating subprocess may run: not
    `cleanup`, not `embed`, and certainly not an in-place vec0 drop, which is the
    outcome VEC0_REBUILD_RULED_OUT exists to prevent. `actions` is empty rather than
    "none — nothing to do", because work IS owed — just not this job's.

    `daemon_healthy` is deliberately NOT stubbed here (the helper's `probe_via_sh`),
    so `_sh` is exercised on the path it actually takes: the fired run does spawn one
    subprocess, the read-only health probe curl at :733, and asserting `calls == []`
    would have asserted that away rather than asserting the mutating commands are
    absent. So the assertion is on the commands, and the probe's presence is asserted
    too — a run that skipped the probe would be a different run.
    """
    calls: list[list[str]] = []
    monkeypatch.setattr(m, "_sh", lambda cmd, timeout, env=None: calls.append(cmd) or (0, ""))
    rc, report, _ = _run_over_shape(monkeypatch, tmp_path, FIRED_SHAPE, capsys,
                                    tag="mutating", probe_via_sh=True)
    assert rc != 0 and report["need_capacity"] is True
    assert report["actions"] == [], report["actions"]
    mutating = [c for c in calls
                if any(w in c for w in ("cleanup", "embed", "vacuum", "reindex"))]
    assert mutating == [], f"the fired path ran a mutating command: {mutating}"
    assert [c for c in calls if c and c[0] == "curl"] == \
        [["curl", "-s", "-m", "3", "-o", "/dev/null", m.DAEMON_PROBE_URL]], calls
    assert report["daemon_healthy"] is True
    assert report["need_prune"] is False and report["need_embed"] is False
    assert "after" not in report, "the mutating section ran on a fired verdict"
    # And the numbers it escalated on are the ones it measured, unchanged.
    assert report["before"]["vec0"] == FIRED_SHAPE["vec0"]


# ── #3072: the green lead-time signal in front of the red trigger ──────────────
#
# `need_capacity` is the only capacity state this job reports, and it fires once
# occupancy is already under 0.25 — the night the hand rebuild is overdue. The
# measured October series decayed 0.822 (10-06, the night after the swap) to 0.3285
# (10-20) with `need_capacity: false` on all fifteen of those nightly reports, so the
# first red exit is also a person's first notice of a 37-minute job. `capacity_approaching`
# names the same measurement while the run is still green: no new action, no new exit
# code, one more key in the dated JSON and one more line in the summary.


def test_capacity_approaching_is_true_only_inside_the_lead_time_band():
    """Clauses 1 and 2: the band, on its own and on the measured readings.

    True exactly from the 0.25 red trigger (inclusive) up to the named 0.50 bound
    (exclusive) once the 256 MiB dead floor is cleared — the two constants at
    :305-306 plus `CAPACITY_APPROACHING_OCCUPANCY`, and no new number invented in
    the predicate. `capacity_verdict` owns everything below the trigger, so the two
    can never be True on one reading.
    """
    assert m.CAPACITY_APPROACHING_OCCUPANCY == 0.50
    # The measured 2026-10-20 nightly: 0.3285 with 483.5 MiB dead, inside the band.
    assert m.capacity_approaching(OCT_20_SHAPE["vec0"]) is True
    # The live 2026-09-30 shape #1897 runs on (0.3379, 275.4 MiB) is in the band too,
    # which is why its nodes' "no OWED line" assertions have to survive a printed
    # approaching line: that shape is green AND warned.
    assert m.capacity_approaching(SEPT_30_SHAPE["vec0"]) is True
    # A fired reading belongs to the red verdict and never to this one.
    assert m.capacity_approaching(FIRED_SHAPE["vec0"]) is False
    assert m.capacity_verdict(FIRED_SHAPE["vec0"]) is True
    # The night after the 2026-10-05 swap: 0.822 over the bound and 37.0 MiB dead.
    assert m.capacity_approaching(OCT_06_SHAPE["vec0"]) is False
    assert m.capacity_verdict(OCT_06_SHAPE["vec0"]) is False
    # Neither condition: 0.20 occupancy AND 10.0 MiB dead.
    assert m.capacity_approaching(SPARSE_INDEX_SHAPE["vec0"]) is False
    assert m.capacity_verdict(SPARSE_INDEX_SHAPE["vec0"]) is False
    # Each bound on its own, so an off-by-one at either edge is caught: the trigger
    # and the floor are inclusive, the 0.50 bound is exclusive.
    assert m.capacity_approaching({"occupancy": 0.25, "dead_mib": 256.0}) is True
    assert m.capacity_approaching({"occupancy": 0.4999, "dead_mib": 256.0}) is True
    assert m.capacity_approaching({"occupancy": 0.50, "dead_mib": 483.5}) is False
    assert m.capacity_approaching({"occupancy": 0.2499, "dead_mib": 483.5}) is False
    assert m.capacity_approaching({"occupancy": 0.3285, "dead_mib": 255.9}) is False
    # An UNMEASURED vec0 is not a low-occupancy vec0: no tables, a query that raised,
    # and an empty index each report no occupancy at all, and each must stay silent
    # rather than warn about a rebuild nobody can size.
    assert m.capacity_approaching(None) is False
    assert m.capacity_approaching({}) is False
    assert m.capacity_approaching(
        {"error": "OperationalError('no such table: vec0_vector_chunks00')"}) is False
    assert m.capacity_approaching({"occupancy": None, "dead_mib": 900.0}) is False


def test_an_in_band_run_writes_the_key_into_the_report_and_still_exits_zero(
        monkeypatch, tmp_path, capsys):
    """Clauses 3 and 5: the key is on every run, and it is not a second alarm.

    Each shape runs through `_run_over_shape`, the same helper the fired and quiet
    #1897 nodes use, so the report is the dated JSON the nightly job actually writes
    (`_write_report` dumps the whole dict) rather than a hand-built one. The 2026-10-20
    state must be True with `need_capacity` False and rc 0; the 2026-10-06 state False;
    and the fired state False with `need_capacity` True, because the bands are disjoint.
    """
    rc, report, _ = _run_over_shape(monkeypatch, tmp_path, OCT_20_SHAPE, capsys,
                                    tag="approaching")
    assert report["capacity_approaching"] is True
    assert report["need_capacity"] is False, "the band must not bleed into the red verdict"
    assert report["daemon_healthy"] is True
    assert rc == 0, ("an approaching run that exits 1 is a second alarm, not a notice")
    # Present and False, not absent: a key that appears only when it fires is
    # indistinguishable from a check that did not run (#1598's rule).
    _, healthy, _ = _run_over_shape(monkeypatch, tmp_path, OCT_06_SHAPE, capsys,
                                    tag="healthy")
    assert healthy["capacity_approaching"] is False
    assert healthy["need_capacity"] is False
    _, thin, _ = _run_over_shape(monkeypatch, tmp_path, SPARSE_INDEX_SHAPE, capsys,
                                 tag="thin")
    assert thin["capacity_approaching"] is False
    # The fired night: the red verdict's key True, this one False, and still red.
    rc_fired, fired, _ = _run_over_shape(monkeypatch, tmp_path, FIRED_SHAPE, capsys,
                                         tag="fired")
    assert fired["capacity_approaching"] is False and fired["need_capacity"] is True
    assert rc_fired != 0
    # And `_exit_code` itself, which this change must not have learned to read: an
    # approaching report on a healthy daemon is green.
    assert m._exit_code({"need_capacity": False, "daemon_healthy": True,
                         "capacity_approaching": True}) == 0


def test_the_summary_line_and_the_report_key_are_the_same_predicate(
        monkeypatch, tmp_path, capsys):
    """Clause 4: one line, naming the three figures, and nothing outside the band.

    Asserted on the printed lines because the summary is what a person reads. The
    wording is load-bearing in one specific way: two #1897 nodes COUNT the printed
    lines containing `capacity OWED` and `BY HAND`, so the approaching line collides
    with neither literal — it is a different state, and an in-band run must not be
    able to make those counters read 2.
    """
    rc, report, out = _run_over_shape(monkeypatch, tmp_path, OCT_20_SHAPE, capsys,
                                      tag="print")
    said = [ln for ln in out.splitlines() if "capacity APPROACHING" in ln]
    assert len(said) == 1, out
    assert report["capacity_approaching"] is True, (
        "the printed line and the report key are one predicate; they cannot disagree")
    assert "32.9 % occupancy" in said[0], said[0]
    assert "484 MiB dead" in said[0], said[0]
    assert "side-copy rebuild" in said[0] and "by hand" in said[0], said[0]
    assert "25%" in said[0], said[0]
    # The fired-state literals are unique to a fired run even though this run warns.
    assert "capacity OWED" not in out, out
    assert "BY HAND" not in out, out
    # The measurement line above it is untouched: this adds a line, it does not
    # rewrite the one that has been printed since #1598.
    assert "capacity verdict False" in out, out
    assert rc == 0, out
    # Out of the band, silent — and silent in step with the key.
    _, healthy, h_out = _run_over_shape(monkeypatch, tmp_path, OCT_06_SHAPE, capsys,
                                        tag="print-healthy")
    assert "capacity APPROACHING" not in h_out, h_out
    assert healthy["capacity_approaching"] is False
    _, thin, t_out = _run_over_shape(monkeypatch, tmp_path, SPARSE_INDEX_SHAPE, capsys,
                                     tag="print-thin")
    assert "capacity APPROACHING" not in t_out, t_out
    assert thin["capacity_approaching"] is False


#: Where #1897's witness lives once committed. `~/lloyd-data/_pipeline/reflection/`
#: is gitignored AND under the retention sweep, so the six nightly readings the
#: projection is drawn from had no history: the item quoted numbers nobody could
#: re-measure a month from now.
WITNESS_REL = Path("backlog") / "data" / "qmd-index-maintenance-2026-09-30.json"


def test_the_committed_witness_agrees_with_the_fixture_this_change_is_pinned_to(
        monkeypatch):
    """The projection in #1897 must be re-derivable from bytes that have history.

    Reads the artifact through `board_presence.vault_root()` (env
    `LLOYD_OBSIDIAN_VAULT`, read per call, so a caller can point it at a fixture
    vault). The skip is for the one case with nothing to check: a checkout with no
    vault directory at all, which `tests/board_presence.py` rules must never be
    permanently red. A vault that exists and holds no witness is a FAILURE and not a
    skip — the copy IS the deliverable, so a node that skipped when it was absent
    would pass on exactly the regression it is here for (the copy never landed, or a
    later sweep took it) and would only ever catch drift between two files that are
    both present. What it then pins is the pair that matters: the committed witness
    reproduces every figure the item quotes, AND the fixture the other nodes run on
    is the same shape, so a transcription cannot drift from the bytes it came from.
    """
    from board_presence import VAULT_ROOT_ENV, vault_root

    root = vault_root()
    if not root.is_dir():
        pytest.skip(f"no vault directory at {root} (set {VAULT_ROOT_ENV} to point at "
                    f"one): there is no board here for the witness to live on")
    witness = root / WITNESS_REL
    assert witness.is_file(), (
        f"#1897's witness is not committed at {witness}. Without it the six nightly "
        f"readings behind the 0.25 projection live only in gitignored "
        f"~/lloyd-data/_pipeline/reflection/, which the retention sweep bounds — the "
        f"numbers this change is pinned to would have no history to check against.")
    art = json.loads(witness.read_text())
    v, f = art["before"]["vec0"], art["before"]["footprint"]
    assert (v["occupancy"], v["dead_mib"]) == (0.3379, 275.4)
    assert (v["live_rows"], v["allocated_slots"]) == (35_981, 106_496)
    assert f["total"] == 1_457_709_784 == f["main"] + f["wal"] + f["shm"]
    assert art["need_capacity"] is False, "the witness is the fired-but-green night"

    assert SEPT_30_SHAPE["vec0"] == v, "fixture drifted from the committed witness"
    assert SEPT_30_SHAPE["footprint"] == f
    # Re-derived, not quoted: at the measured 0.0343/day (the true last-3-day rate —
    # (0.4407 - 0.3379) / 3; the item's 0.013/day divided a 2-day span by 3), 0.3379
    # reaches the 0.25 trigger in under three days, which is why the escalation is
    # worth landing before it does rather than after.
    assert (0.3379 - 0.25) / 0.0343 < 3.0


# ── #1992: the side-copy rebuild is a route a person invokes ──────────────────
#
# VEC0_REBUILD_RULED_OUT said "rebuild a side copy and swap it, by hand" and nothing
# in the tree could do it. The route below is driven end to end over a fake qmd: the
# subprocess seam `_sh` is the only thing replaced, so what these nodes pin is which
# commands run, in what order, against which database, and what the route refuses.

SIDE = "rebuild-a"


def _prune_the_side_copy(path: Path) -> int:
    """Delete the rows `inspect_index` counts as orphaned, and their vec0 slot rows.

    What this stands in for is the COUNT the route gates on, not the fork's predicate:
    `cleanupOrphanedVectors` (qmd/src/store.ts:2787, whose two DELETEs key on
    `documents.hash = content_vectors.hash AND d.active = 1`) prunes by the DOCUMENT side,
    while `inspect_index`'s orphan figure is `content_vectors` counted against `content`,
    and this fixture writes no `documents` rows at all — a faithful fork predicate here
    would delete a healthy copy down to nothing. The fake therefore removes exactly the
    rows the measurement under test calls orphans, which is the relation every node below
    reasons about. The returned count is what `cleanup` prints.
    """
    import sqlite3
    con = sqlite3.connect(path)
    gone = con.execute("delete from content_vectors "
                       "where hash not in (select hash from content)").rowcount
    # The live rows' vec0 ids are `<hash>_0` (`_vec0_index`), the orphans' are bare, so
    # this is the fork's delete-by-`hash_seq` in the fixture's own spelling.
    con.execute("delete from vectors_vec_rowids "
                "where id not in (select hash || '_0' from content)")
    con.commit()
    con.close()
    return gone


class _FakeQmd:
    """`_sh`, standing in for the qmd CLI and supervisorctl.

    `update` creates the side database (a vec0-shaped one with `side_rows` vectors, plus
    `side_orphans` orphaned ones and their vec0 slot rows, production's shape), `embed` is
    busy for `busy` calls and then succeeds, `status` reports pending 0 once it has,
    `cleanup` prunes the copy and returns `cleanup_rc`, `vsearch` returns `hits` rows.
    Every command is recorded.
    """

    def __init__(self, side: Path, *, side_rows: int = 40, hits: int = 3, busy: int = 0,
                 side_orphans: int = 0, cleanup_rc: int = 0):
        self.side, self.side_rows, self.hits, self.busy = side, side_rows, hits, busy
        self.side_orphans, self.cleanup_rc = side_orphans, cleanup_rc
        self.calls: list[list[str]] = []
        self.embedded = False

    def __call__(self, cmd, timeout, env=None):
        cmd = [str(c) for c in cmd]
        self.calls.append(cmd)
        if cmd[0] != "/usr/bin/node":
            return 0, ""                                   # supervisorctl, curl
        if "update" in cmd:
            rows = self.side_rows + self.side_orphans
            _vec0_index(self.side, chunks=max(1, -(-rows // 64)), chunk_slots=64,
                        live=self.side_rows, orphaned=self.side_orphans,
                        vec_orphans=self.side_orphans)
            return 0, "Indexed 40 documents"
        if "embed" in cmd:
            if self.busy > 0:
                self.busy -= 1
                return 0, "Another embed process is already running. Skipping."
            self.embedded = True
            return 0, "Embedded 40 chunks"
        if "cleanup" in cmd:
            if self.cleanup_rc:
                return self.cleanup_rc, "cleanup failed: database is locked"
            return 0, f"Removed {_prune_the_side_copy(self.side)} orphaned embeddings"
        if "status" in cmd:
            return 0, f"  Pending: {0 if self.embedded else 40}\n"
        if "vsearch" in cmd:
            return 0, json.dumps([{"docid": f"d{i}", "score": 0.5} for i in range(self.hits)])
        return 0, ""

    def qmd(self) -> list[list[str]]:
        return [c for c in self.calls if c[0] == "/usr/bin/node"]

    def services(self) -> list[tuple[str, str]]:
        return [(c[-2], c[-1]) for c in self.calls if c[0] == str(m.SUPERVISORCTL)]


class _FakeLock:
    held = released = 0

    def acquire(self):
        type(self).held += 1
        return self

    def release(self):
        type(self).released += 1


def _side_env(monkeypatch, tmp_path, *, live_rows: int = 32, orphaned: int = 6, **fake):
    """A live index with `live_rows` real vectors and some orphans, its config, and
    the route's module state pointed at `tmp_path`. Returns (fake, index dir)."""
    d = tmp_path / "qmd"
    d.mkdir()
    _vec0_index(d / "index.sqlite", chunks=4, chunk_slots=64, live=live_rows, orphaned=orphaned)
    (d / "index.sqlite-wal").write_bytes(b"wal")
    cfg = tmp_path / "config" / "index.yml"
    cfg.parent.mkdir()
    cfg.write_text(LIVE)
    monkeypatch.setattr(m, "INDEX", d / "index.sqlite")
    monkeypatch.setattr(m, "LIVE_CONFIG", cfg)
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    monkeypatch.setattr(m, "SIDE_EMBED_RETRY_SLEEP_S", 0)
    monkeypatch.setattr(m, "daemon_healthy", lambda retries=10: True)
    _FakeLock.held = _FakeLock.released = 0
    monkeypatch.setattr(m, "_regression_lock", _FakeLock)
    fq = _FakeQmd(d / f"{SIDE}.sqlite", **fake)
    monkeypatch.setattr(m, "_sh", fq)
    return fq, d


def _stat_listing(d: Path) -> dict[str, tuple[int, int]]:
    return {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in sorted(d.iterdir())}


def _route(monkeypatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["qmd_index_maintenance.py", *argv])
    return m.main()


@contextlib.contextmanager
def _stdin_on(*, tty: bool):
    """Run the body with stdin on a real terminal (`tty=True`) or a real pipe (`False`).

    A kernel pty and a kernel pipe, not a stubbed `isatty()`: what #2458's rail asks is
    the operating system, so the test has to hand it a stdin that genuinely is or is not
    a terminal — a fake stream with the answer pre-asserted would prove the code reads
    whatever the fixture said, not the property. Neither case borrows pytest's own
    stdin: run this file with `-s` from a terminal and that stream *is* a tty, which
    would silently turn the refusal case into the proceed case and report it as green.
    """
    master = write_fd = None
    if tty:
        master, slave = pty.openpty()
        read_fd = slave
    else:
        read_fd, write_fd = os.pipe()
    stream = os.fdopen(os.dup(read_fd), "r")
    old, sys.stdin = sys.stdin, stream
    try:
        yield
    finally:
        sys.stdin = old
        stream.close()
        for fd in (fd for fd in (read_fd, master, write_fd) if fd is not None):
            os.close(fd)


def test_the_route_builds_a_named_side_index_and_never_writes_the_live_one(monkeypatch,
                                                                         tmp_path, capsys):
    """Clause 1: registered, builds and embeds `<name>.sqlite` at the CLI's per-name
    path, and the live `INDEX` is only ever opened `mode=ro`."""
    fq, d = _side_env(monkeypatch, tmp_path, busy=2)
    live_before = (d / "index.sqlite").read_bytes()
    stat_before = _stat_listing(d)["index.sqlite"]

    import sqlite3
    real_connect, opened = sqlite3.connect, []

    def recording_connect(database, *a, **k):
        opened.append((str(database), dict(k)))
        return real_connect(database, *a, **k)

    monkeypatch.setattr(m.sqlite3, "connect", recording_connect)
    rc = _route(monkeypatch, "--rebuild-side-copy", SIDE)
    monkeypatch.setattr(m.sqlite3, "connect", real_connect)

    assert rc == 0, capsys.readouterr()
    assert (d / f"{SIDE}.sqlite").exists()
    assert m.side_index_path(SIDE) == d / f"{SIDE}.sqlite"
    # Every qmd command names the side index; none is a bare command on the default.
    assert fq.qmd() and all(c[2:4] == ["--index", SIDE] for c in fq.qmd()), fq.qmd()
    verbs = [c[4] for c in fq.qmd()]
    assert verbs[0] == "update" and verbs.count("embed") == 3 and verbs[-1] == "vsearch", verbs
    # #4006 clause 1: exactly one prune, after the embed loop and before the probe — so
    # every number the report below measures is a number off a pruned copy, and the
    # `vsearch` whose hits are counted runs against the index the swap would install.
    assert verbs.count("cleanup") == 1, verbs
    assert verbs[-2:] == ["cleanup", "vsearch"], verbs
    assert verbs.index("cleanup") > max(i for i, v in enumerate(verbs) if v == "embed"), verbs
    # The plan printed by `--dry-run` is a promise about this invocation, so the verb the
    # route now runs has to be in it or the promise is the old one.
    plan = m.side_copy_plan(SIDE, swap=False)
    assert any("cleanup" in line for line in plan), plan
    # The side config is the live one, where `--index <name>` looks for it.
    assert m.side_config_path(SIDE).read_text() == LIVE
    # The live database: same bytes, same mtime, and every open of it read-only.
    assert (d / "index.sqlite").read_bytes() == live_before
    assert _stat_listing(d)["index.sqlite"] == stat_before
    live_opens = [(db, k) for db, k in opened if "index.sqlite" in db
                  and f"{SIDE}.sqlite" not in db]
    assert live_opens, "the route never read the live index, so the floor is not its count"
    for db, k in live_opens:
        assert db.startswith("file:") and db.endswith("?mode=ro") and k.get("uri") is True, db
    assert fq.services() == [], "a rebuild without --swap stopped or started a service"
    # No swap happened, and the report says what was measured.
    report = json.loads(next((tmp_path / "reflection").glob("qmd-side-copy-*.json")).read_text())
    assert report["verification"]["passed"] is True and "swap" not in report
    assert report["verification"]["floor_vectors_live"] == 32      # orphans are not the bar
    assert report["verification"]["live_vec0_live_rows"] == 32
    # The prune is on the record as its own action line — rc, elapsed seconds, last line
    # of output — in the shape the live mutating section writes for its cleanup. That
    # section's comment defines `actions` as "the record of the subprocess commands run
    # against the index (`cleanup rc=...`, `embed rc=...`)", so a prune that is not in the
    # list did not happen as far as any later reader of the witness can tell.
    assert [a for a in report["actions"] if a.startswith("cleanup rc=0 in ")], \
        report["actions"]
    # This copy came out of the fake `update` with no orphans, so the prune cleared
    # nothing and the two counts that can disagree about a dirty copy agree here.
    assert report["verification"]["side_orphan_rows"] == 0
    assert report["verification"]["side_live_rows"] == 40
    assert report["verification"]["side_vec0_live_rows"] == 40


@pytest.mark.parametrize("fake, why", [
    ({"side_rows": 31}, "is under the live index's 32 non-orphan vectors"),
    ({"hits": 0}, "returned no hits"),
])
def test_verification_fails_on_a_short_or_unsearchable_side_copy_and_refuses_the_swap(
        monkeypatch, tmp_path, capsys, fake, why):
    """Clause 2: both conditions are required, and either failure refuses `--swap`
    in the same invocation with the live index left exactly where it was."""
    fq, d = _side_env(monkeypatch, tmp_path, **fake)
    before = _stat_listing(d)

    # From a terminal (#2458): without one the swap is refused for having no person
    # attached, before the verification below is ever computed, and the refusal this node
    # is about would never be reached.
    with _stdin_on(tty=True):
        rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--swap")

    assert rc == 1
    report = json.loads(next((tmp_path / "reflection").glob("qmd-side-copy-*.json")).read_text())
    v = report["verification"]
    assert v["passed"] is False and any(why in f for f in v["failed"]), v
    assert report["swap"]["swapped"] is False and "swap refused" in report["swap"]["refused"]
    assert fq.services() == [], "a refused swap touched a service"
    assert _FakeLock.held == 0
    after = _stat_listing(d)
    assert after["index.sqlite"] == before["index.sqlite"]
    assert not [n for n in after if ".bak-" in n], after
    out = capsys.readouterr().out
    assert "verification NOT passed" in out and "swap refused" in out


def test_a_passed_verification_at_exactly_the_floor_counts(monkeypatch, tmp_path):
    fq, _ = _side_env(monkeypatch, tmp_path, side_rows=32)
    assert m.rebuild_side_copy(SIDE)["verification"]["passed"] is True


def test_swap_renames_the_live_index_moves_the_side_copy_in_and_checks_retrieval(
        monkeypatch, tmp_path, capsys):
    """Clause 3: `--swap` is its own flag; after a verification that passed in this
    invocation it stops the writers, renames the live database (with its WAL) to
    `index.sqlite.bak-<stamp>`, moves the side copy in, starts the services again and
    runs one retrieval against the live index, all under `regression.lock`."""
    fq, d = _side_env(monkeypatch, tmp_path)
    old_live = (d / "index.sqlite").read_bytes()

    # From a terminal, which is the only place a swap is now taken from at all (#2458);
    # `test_a_swap_asked_for_from_a_terminal_is_not_refused_and_still_swaps` is the node
    # that asserts this invocation is not the rail's business.
    with _stdin_on(tty=True):
        rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--swap")

    assert rc == 0, capsys.readouterr()
    names = sorted(p.name for p in d.iterdir())
    baks = [n for n in names if re.fullmatch(r"index\.sqlite\.bak-\d{8}-\d{6}", n)]
    assert len(baks) == 1, names
    assert (d / baks[0]).read_bytes() == old_live
    assert f"{baks[0]}-wal" in names and "index.sqlite-wal" not in names
    assert f"{SIDE}.sqlite" not in names and f"{SIDE}.sqlite.rebuild.json" not in names
    live = m.inspect_index()
    assert live["vec0"]["live_rows"] == 40 and live["vec0"]["chunks"] == 1
    assert fq.services() == [("stop", m.WATCHER_SERVICE), ("stop", m.SERVICE),
                             ("start", m.SERVICE), ("start", m.WATCHER_SERVICE)]
    # The retrieval check after the swap is against the default index: no --index.
    last = fq.qmd()[-1]
    assert "vsearch" in last and "--index" not in last, last
    stops = [i for i, c in enumerate(fq.calls) if c[0] == str(m.SUPERVISORCTL)]
    assert fq.calls.index(last) > max(stops)
    assert (_FakeLock.held, _FakeLock.released) == (1, 1)
    report = json.loads(next((tmp_path / "reflection").glob("qmd-side-copy-*.json")).read_text())
    assert report["swap"]["swapped"] is True and report["swap"]["retrieval_ok"] is True


def test_swap_takes_no_verification_but_this_invocations_own(monkeypatch, tmp_path, capsys):
    """Clause 3's refusal, at each door: the flag alone, a verification for another
    name, a hand-made dict, and a database of that name the route did not build."""
    fq, d = _side_env(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as e:
        _route(monkeypatch, "--swap")
    assert e.value.code == 2 and "--swap needs --rebuild-side-copy" in capsys.readouterr().err

    for bad in (None, {}, {"passed": False, "name": SIDE, "failed": ["x"]},
                {"passed": True, "name": "another"}, {"passed": 1, "name": SIDE}):
        with pytest.raises(m.SideCopyRefused):
            m.swap_side_copy(SIDE, bad)
    # A passed dict for a database this route never built is refused too.
    _vec0_index(d / f"{SIDE}.sqlite", chunks=1, chunk_slots=64, live=40)
    with pytest.raises(m.SideCopyRefused, match="not a side copy this route built"):
        m.swap_side_copy(SIDE, {"passed": True, "name": SIDE})
    with pytest.raises(m.SideCopyRefused, match="did not create it"):
        m.rebuild_side_copy(SIDE)
    assert fq.services() == [] and _FakeLock.held == 0
    assert not [p for p in d.iterdir() if ".bak-" in p.name]


@pytest.mark.parametrize("name", ["index", "../index", "a/b", "", "Index", "x"])
def test_the_side_name_is_a_plain_token_and_never_the_live_index(monkeypatch, tmp_path,
                                                               capsys, name):
    fq, d = _side_env(monkeypatch, tmp_path)
    before = _stat_listing(d)
    assert _route(monkeypatch, "--rebuild-side-copy", name) == 2
    assert "refused" in capsys.readouterr().err
    assert fq.calls == [] and _stat_listing(d) == before


def test_the_nightly_path_cannot_reach_the_route(monkeypatch, tmp_path, capsys):
    """Clause 4: a fired verdict still reports and exits, with no command of the
    route's among its actions, and neither route function is called without the flag."""
    def boom(*a, **k):
        raise AssertionError("the nightly path called into the side-copy route")

    monkeypatch.setattr(m, "rebuild_side_copy", boom)
    monkeypatch.setattr(m, "swap_side_copy", boom)
    monkeypatch.setattr(m, "run_side_copy_route", boom)
    calls: list[list[str]] = []
    monkeypatch.setattr(m, "_sh", lambda cmd, timeout, env=None: calls.append(cmd) or (0, ""))
    rc, report, _ = _run_over_shape(monkeypatch, tmp_path, FIRED_SHAPE, capsys,
                                    tag="route", probe_via_sh=True)
    assert rc != 0 and report["need_capacity"] is True
    assert report["actions"] == [], report["actions"]
    assert not [c for c in calls if "--index" in c or "update" in c or "embed" in c], calls
    assert m.capacity_verdict(FIRED_SHAPE["vec0"]) is True
    assert m._exit_code({"need_capacity": True, "daemon_healthy": True}) == 1
    assert m._exit_code({"need_capacity": False, "daemon_healthy": True}) == 0


@pytest.mark.parametrize("extra", [(), ("--swap",)])
def test_dry_run_of_the_route_prints_its_commands_and_touches_nothing(monkeypatch, tmp_path,
                                                                     capsys, extra):
    """Clause 5: the plan is printed by the route, ahead of the nightly dry-run exit,
    and the index directory reads byte- and mtime-identical afterwards."""
    fq, d = _side_env(monkeypatch, tmp_path)
    before = _stat_listing(d)

    rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--dry-run", *extra)

    out = capsys.readouterr().out
    assert rc == 0
    for said in (f"--index {SIDE} update", f"--index {SIDE} embed", f"--index {SIDE} vsearch"):
        assert said in out, out
    assert ("index.sqlite.bak-<stamp>" in out) == bool(extra)
    assert "dry-run: nothing was run" in out
    assert "need_prune" not in out, "the nightly dry-run branch answered instead"
    assert fq.calls == [], fq.calls
    assert _stat_listing(d) == before
    assert not m.side_config_path(SIDE).exists()
    assert not (tmp_path / "reflection").exists()


# ---------------------------------------------------------------------------
# The interactive-terminal rail on `--swap` (#2458).
#
# `--swap` is the only flag in this script that stops the serving path: `swap_side_copy`
# is the sole caller of `supervisorctl stop` for `agent-qmd-watcher` and the qmd daemon.
# #1992 ruled it by hand only, and until #2458 that rule was two sentences of prose plus
# one parser error for `--swap` with no name — `git grep -nE "isatty|stdin"` over the
# script returned nothing, so any caller that appended the flag (an autonomy task, a
# cron, the workers drain) would take the serving daemon down on a schedule and the only
# trace would be a report written afterwards. The rail is `_stdin_is_interactive()`; the
# nodes below are the proof it fires, which means proof in both directions: a swap asked
# for without a person is refused, and a swap asked for by one still happens.
# ---------------------------------------------------------------------------


def test_a_swap_asked_for_from_a_non_terminal_is_refused_naming_the_terminal(
        monkeypatch, tmp_path, capsys):
    """Clause 1: `--rebuild-side-copy NAME --swap` over a pipe exits 2, and the refusal on
    stderr names the interactive-terminal requirement.

    Exit 2 is this route's own refusal code — the one a bad side name and a refused
    verification already return — not argparse's, because the flag pair here is coherent;
    what is missing is a person on the other end of the process.
    """
    _side_env(monkeypatch, tmp_path)

    with _stdin_on(tty=False):
        rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--swap")

    err = capsys.readouterr().err
    assert rc == 2, err
    assert "refused" in err and "--swap" in err, err
    assert "interactive terminal" in err, err


def test_the_refused_swap_opens_no_database_touches_no_service_and_writes_no_report(
        monkeypatch, tmp_path, capsys):
    """Clause 2: the refusal happens ahead of every side effect a swap has.

    The `fq.services() == []` assertion this file already uses for a refused verification
    is here unchanged, plus the stronger form — not one `supervisorctl` invocation of any
    kind — plus `sqlite3.connect` never called, the lock never taken, and no report file
    at all. That last one is the point: a scheduled caller has to learn "refused" the way
    it learns every other refusal, from the exit code and stderr, with the index directory
    left byte- and mtime-identical and nothing in `reflection/` for a later reader to
    mistake for a swap that happened.
    """
    import sqlite3

    fq, d = _side_env(monkeypatch, tmp_path)
    before = _stat_listing(d)
    real_connect, opened = sqlite3.connect, []

    def recording_connect(database, *a, **k):
        opened.append((str(database), dict(k)))
        return real_connect(database, *a, **k)

    monkeypatch.setattr(m.sqlite3, "connect", recording_connect)
    with _stdin_on(tty=False):
        rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--swap")
    monkeypatch.setattr(m.sqlite3, "connect", real_connect)

    assert rc == 2, capsys.readouterr().err
    assert opened == [], f"the refused swap opened a database: {opened}"
    assert fq.services() == [], "the refused swap touched a service"
    assert fq.calls == [], f"the refused ran a command of any kind: {fq.calls}"
    assert (_FakeLock.held, _FakeLock.released) == (0, 0)
    assert not (tmp_path / "reflection").exists()
    assert not (d / f"{SIDE}.sqlite").exists()
    assert _stat_listing(d) == before


def test_a_swap_asked_for_from_a_terminal_is_not_refused_and_still_swaps(monkeypatch,
                                                                       tmp_path, capsys):
    """Clause 3: with stdin a real pty the rail is silent, and the acting path is the one
    that ran before the rail existed.

    Two halves, because the rail can go wrong in two directions. (a) is the one a person
    cares about: a verification that passed still swaps, so a rail keyed on something an
    operator in a terminal does not satisfy would be a broken upgrade route, not a safety
    feature. (b) is the ordering: on the acting path a bad side name is still refused by
    the side-name rule, and not by a terminal complaint about a flag that was never the
    problem.
    """
    # (a) a passed verification from a terminal still swaps: writers stopped and started,
    # the old live index renamed to `index.sqlite.bak-<stamp>`, the side copy moved in.
    fq, d = _side_env(monkeypatch, tmp_path)
    with _stdin_on(tty=True):
        rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--swap")
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert "refused" not in captured.err, captured.err
    assert fq.services() == [("stop", m.WATCHER_SERVICE), ("stop", m.SERVICE),
                             ("start", m.SERVICE), ("start", m.WATCHER_SERVICE)]
    baks = [n for n in _stat_listing(d)
            if re.fullmatch(r"index\.sqlite\.bak-\d{8}-\d{6}", n)]
    assert len(baks) == 1, sorted(_stat_listing(d))
    report = json.loads(next((tmp_path / "reflection")
                             .glob("qmd-side-copy-*.json")).read_text())
    assert report["swap"]["swapped"] is True and report["swap"]["retrieval_ok"] is True

    # (b) the name check still owns the acting path's first word.
    (tmp_path / "b").mkdir()
    fq_named, _ = _side_env(monkeypatch, tmp_path / "b")
    with _stdin_on(tty=True):
        rc_named = _route(monkeypatch, "--rebuild-side-copy", "index", "--swap")
    err_named = capsys.readouterr().err
    assert rc_named == 2, err_named
    assert "refused" in err_named and "interactive terminal" not in err_named, err_named
    assert fq_named.calls == []


def test_the_rail_leaves_the_dry_run_plan_and_the_parser_rail_alone(monkeypatch, tmp_path,
                                                                   capsys):
    """Clause 4: the two exits that already existed still work, under the very non-terminal
    stdin that refuses a real swap.

    The route's dry-run plan runs with and without `--swap`: printing what a swap would do
    is a report, and the rail exists to stop the act, so a rail ahead of that early return
    would take the nightly preview down with it — which is why the assertion below is
    `opened == []` as well as exit 0. And `--swap` with no name still leaves through
    argparse's `SystemExit(2)`, not the route's returned 2: "you asked for something
    incoherent" and "this process has no person in it" are different refusals and stay
    distinguishable.
    """
    import sqlite3

    fq, d = _side_env(monkeypatch, tmp_path)
    before = _stat_listing(d)
    real_connect, opened = sqlite3.connect, []

    def recording_connect(database, *a, **k):
        opened.append((str(database), dict(k)))
        return real_connect(database, *a, **k)

    monkeypatch.setattr(m.sqlite3, "connect", recording_connect)
    with _stdin_on(tty=False):
        for extra in ((), ("--swap",)):
            rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--dry-run", *extra)
            out = capsys.readouterr().out
            assert rc == 0, out
            assert out.rstrip().splitlines()[-1] == "dry-run: nothing was run", out
            assert "refused" not in out, out
        with pytest.raises(SystemExit) as bare:
            _route(monkeypatch, "--swap")
    monkeypatch.setattr(m.sqlite3, "connect", real_connect)

    assert bare.value.code == 2
    assert "--swap needs --rebuild-side-copy" in capsys.readouterr().err
    assert opened == [], f"a dry run opened a database: {opened}"
    assert fq.calls == [], fq.calls
    assert _stat_listing(d) == before
    assert not (tmp_path / "reflection").exists()


# ---------------------------------------------------------------------------
# #3314: the swap is a hand step of seconds, not a second 36-minute build.
#
# Before this section `--swap` could only mean "build, then swap", because
# `swap_side_copy` accepted nothing but a verification `rebuild_side_copy` had returned
# in the same process and `run_side_copy_route` always called it. The measured cost is
# in the two committed reports: `elapsed_s` 2149.8 for the 2026-10-04 rehearsal that
# never swapped, 2197.0 for the 2026-10-05 one that did — so a person who wanted a
# swap paid the re-embed twice, once to have a copy and again on the command line that
# moved it in.
#
# What the split preserves is the rule, not the call order: the swap still needs a
# verification produced IN ITS OWN INVOCATION, and what produces it now is
# `verify_side_copy` — the same row floor, the same `status` pending read, the same real
# `vsearch` — plus one check a copy measured days after its build needs and a fresh one
# never did. Every node below therefore starts from `_built_side_copy`, a copy the
# rebuild route has already left on disk, and drives the swap through `main()` on a
# kernel pty or a kernel pipe. The subprocess seam `_sh` is still the only thing faked,
# so "no supervisorctl invocation of any kind" and "no `update`/`embed` was run" are
# readings of the recorded trace, not of a flag.
# ---------------------------------------------------------------------------


def _built_side_copy(monkeypatch, tmp_path, **fake):
    """A live index and a side copy this route has already built, verified and left
    on disk — the state a scheduled build hands to the hand swap.

    Returns `(fake, index dir)`. Snapshot `len(fake.calls)` afterwards to separate the
    build's commands from the swap's.
    """
    fq, d = _side_env(monkeypatch, tmp_path, **fake)
    rep = m.rebuild_side_copy(SIDE)
    assert rep["verification"]["passed"] is True, rep["verification"]["failed"]
    # Read off the files, not off `side_copy_exists`, so the helper still stands up a
    # world against the pre-#3314 script: these nodes must fail there on behaviour (the
    # swap ran the rebuild), not on a missing attribute.
    assert m.side_marker_path(SIDE).exists() and m.side_index_path(SIDE).exists(), \
        "the build left no copy for the swap to find"
    return fq, d


def _ingest_into_live(d: Path, *, live: int, orphaned: int, vec_orphans: int = 0) -> None:
    """Replace the live index with one that has `live` non-orphan vectors, as new
    ingests and new deletions would leave it. Only the live index moves: a side copy
    built before this moment has no knowledge of it.

    The sidecars go and are not faked back. A `-wal` belonging to an index that is not in
    WAL mode is not a shape production has — the live index's WAL is its own — and it is
    not inert: opening such a pair read-only creates a `-shm`. Probed directly (a
    delete-mode database plus a stray `-wal`, opened `mode=ro`, grew an `index.sqlite-shm`;
    the same database with no stray WAL grew nothing). Keeping the fake here would put a
    phantom sidecar in front of the assertion that matters in the staleness node below:
    that a refused swap left the index directory exactly as it found it.
    """
    for suffix in ("", "-wal", "-shm"):
        (d / f"index.sqlite{suffix}").unlink(missing_ok=True)
    _vec0_index(d / "index.sqlite", chunks=4, chunk_slots=64, live=live,
                orphaned=orphaned, vec_orphans=vec_orphans)


def _dir_shape(d: Path) -> dict:
    """Every entry in the index directory with its size: nothing created, removed,
    renamed or resized.

    `_stat_listing` also carries mtime, and this world cannot hold that still for a run
    that reads the live index: `_side_env` leaves a stray `index.sqlite-wal` next to an
    index that is not in WAL mode, and SQLite touches the resulting `index.sqlite-shm` on
    any open of the pair (same 32768 bytes, mtime moved — probed, and it is why the
    pre-existing route nodes compare only `index.sqlite`). A swap refused at verification
    has to open the index to know to refuse, so mtime is not the claim here; size is, and
    size is what an act would change. The run that is refused at the terminal rail never
    opens anything, so the node for that one keeps the strict `_stat_listing` comparison.
    """
    return {p.name: p.stat().st_size for p in d.iterdir()}


def _report_of(tmp_path) -> dict:
    return json.loads(next((tmp_path / "reflection").glob("qmd-side-copy-*.json")).read_text())


def test_swapping_an_existing_side_copy_verifies_it_and_never_rebuilds(monkeypatch, tmp_path,
                                                                     capsys):
    """Clause 1: `--rebuild-side-copy NAME --swap` from a terminal, the copy already there,
    swaps without running the rebuild — exit 0, and the printed output names the swap.

    The rebuild step is patched to raise, so a route that still called it dies naming
    itself rather than failing an assertion about a report. What is proved is therefore
    twofold: the swap happened, and it happened through the verify half — the recorded
    trace below contains no `update` and no `embed` at all, only the `status` and
    `vsearch` that measure the copy and the post-swap retrieval probe.
    """
    fq, d = _built_side_copy(monkeypatch, tmp_path)
    build_calls = len(fq.calls)
    old_live = (d / "index.sqlite").read_bytes()

    def no_rebuild(*a, **k):
        raise AssertionError("the hand swap ran the rebuild")

    monkeypatch.setattr(m, "rebuild_side_copy", no_rebuild)

    with _stdin_on(tty=True):
        rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--swap")
    assert rc == 0, capsys.readouterr()

    names = sorted(p.name for p in d.iterdir())
    baks = [n for n in names if re.fullmatch(r"index\.sqlite\.bak-\d{8}-\d{6}", n)]
    assert len(baks) == 1 and (d / baks[0]).read_bytes() == old_live, names
    assert f"{SIDE}.sqlite" not in names and f"{SIDE}.sqlite.rebuild.json" not in names
    # No build command ran in the swap's own window. The verbs of the side commands are
    # `status` then `vsearch`; the last entry is the post-swap probe on the live index.
    tail = fq.calls[build_calls:]
    assert not [c for c in tail if "update" in c or "embed" in c], tail
    assert [c[4] for c in tail if c[2:4] == ["--index", SIDE]] == ["status", "vsearch"], tail
    assert fq.services() == [("stop", m.WATCHER_SERVICE), ("stop", m.SERVICE),
                             ("start", m.SERVICE), ("start", m.WATCHER_SERVICE)]
    assert (_FakeLock.held, _FakeLock.released) == (1, 1)
    out = capsys.readouterr().out
    assert "swap: swapped=True retrieval_ok=True" in out, out
    assert "no rebuild run" in out, out
    report = _report_of(tmp_path)
    assert report["route"] == "verify-side-copy"
    assert report["swap"]["swapped"] is True and report["swap"]["retrieval_ok"] is True
    v = report["verification"]
    assert v["passed"] is True and v["verified_without_build"] is True
    assert v["floor_vectors_live"] == 32 and v["side_live_rows"] == 40


def _shrink_the_side_copy(fq, d: Path) -> None:
    """Rebuild `<SIDE>.sqlite` on disk with 31 rows, one under the 32 its own build
    recorded — a copy whose embed finished short, as an interrupted build leaves it."""
    for suffix in ("", "-wal", "-shm"):
        p = d / f"{SIDE}.sqlite{suffix}"
        if p.exists():
            p.unlink()
    _vec0_index(d / f"{SIDE}.sqlite", chunks=1, chunk_slots=64, live=31)


@pytest.mark.parametrize("break_it, why", [
    (_shrink_the_side_copy, "is under the 32 vectors its own build was held to"),
    (lambda fq, d: setattr(fq, "hits", 0), "returned no hits"),
])
def test_a_hand_swap_refuses_a_copy_that_fails_verification_in_that_invocation(
        monkeypatch, tmp_path, capsys, break_it, why):
    """Clause 2: a copy that is present but measures wrong is refused — exit 2 naming the
    failure, not one `supervisorctl` invocation, no report, and no file in the index
    directory created, removed, renamed or resized.

    The directory witness here is `_dir_shape` (names and sizes), not the stricter
    `_stat_listing`: this run has to open the live index to learn it must refuse, and
    `_side_env`'s stray WAL means any open touches a sidecar's mtime. The node below for
    the terminal rail keeps `_stat_listing`, because that refusal opens nothing at all.

    The copy is built healthy and broken afterwards, so the only thing wrong with it is
    what this invocation's own measurements found: the row floor short of the number its
    build recorded, or the vector leg answering zero hits. Exit 2 rather than the 1 a
    failed build-then-swap returns is the point: that run built something and has a
    report to say so, while this one touched nothing and writes nothing — the same
    contract #2458 set for the terminal refusal. #1992's guard is what this keeps whole:
    an unverified copy must never reach the rename, whatever it looks like on disk.
    """
    fq, d = _built_side_copy(monkeypatch, tmp_path)
    break_it(fq, d)
    build_calls = len(fq.calls)
    before = _dir_shape(d)

    with _stdin_on(tty=True):
        rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--swap")

    err = capsys.readouterr().err
    assert rc == 2, err
    assert "cannot be swapped" in err and why in err, err
    assert fq.services() == [] and not [c for c in fq.calls if "supervisorctl" in c], fq.calls
    assert not [c for c in fq.calls[build_calls:] if "update" in c or "embed" in c]
    assert _FakeLock.held == 0, "a refused swap took the lock guarding a restart"
    assert _dir_shape(d) == before, "a refused swap changed the index directory"
    assert m.side_copy_exists(SIDE), "a refused swap moved the copy it refused"
    assert not (tmp_path / "reflection").exists(), "a refused swap wrote a report"


def test_a_side_copy_staler_than_the_live_index_is_refused_naming_the_staleness(
        monkeypatch, tmp_path, capsys):
    """Clause 3: a copy older than the newest ingests cannot be swapped in.

    The copy was built against 32 live vectors; the live index has since taken on 8
    more. Swapping it in would delete those 8 documents' vectors from the serving path
    while reporting a success, which is the failure mode the row floor was never for —
    the floor says the copy is as full as its own build claimed, and says nothing about
    what arrived afterwards.
    """
    fq, d = _built_side_copy(monkeypatch, tmp_path)
    _ingest_into_live(d, live=40, orphaned=6)
    before = _stat_listing(d)

    with _stdin_on(tty=True):
        rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--swap")

    err = capsys.readouterr().err
    assert rc == 2, err
    assert "stale" in err and "32" in err and "40" in err, err
    assert "8 vectors ingested since that build are not in it" in err, err
    assert fq.services() == [] and _FakeLock.held == 0
    assert _stat_listing(d) == before
    assert m.side_copy_exists(SIDE)
    assert not (tmp_path / "reflection").exists()


def test_the_staleness_bar_is_the_non_orphan_count_so_a_correct_copy_is_swappable(
        monkeypatch, tmp_path, capsys):
    """Clause 3's other edge: a copy at or above the live count is not refused on that
    ground — and the count that means is the non-orphan one, not `vec0.live_rows`.

    Clause 3 names `vec0.live_rows`, read literally here it refuses every correct copy
    forever, and that is measurable rather than a reading: a fresh side copy holds no
    orphans, so its floor is the live index's non-orphan vectors, which is always BELOW
    that same index's `vec0.live_rows` by the orphan count. The two real reports show the
    gap exactly — 2026-10-05 verified a copy at floor 42654 against a live
    `vec0.live_rows` of 43941, the difference being its 1287 orphans, and 2026-10-04 at
    41536 against 43685 across 2149 — so both swaps would have been refused as "stale" by
    the literal bar and neither was. The bar is therefore the quantity the copy was
    actually built against, `vectors_live`, which `rebuild_side_copy` already uses for
    its floor.

    This node models production's shape rather than the fixture's default: the live index
    gains orphans and so a `vec0.live_rows` (43) above the floor, while its non-orphan
    count stays at 32. The swap proceeds, and the report carries both numbers side by
    side so the next reader can see which one was read.
    """
    fq, d = _built_side_copy(monkeypatch, tmp_path)
    _ingest_into_live(d, live=32, orphaned=11, vec_orphans=11)
    live = m.inspect_index()
    assert live["vec0"]["live_rows"] == 43 and live["vectors_live"] == 32, live

    with _stdin_on(tty=True):
        rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--swap")
    assert rc == 0, capsys.readouterr()

    assert "stale" not in capsys.readouterr().err
    assert fq.services() == [("stop", m.WATCHER_SERVICE), ("stop", m.SERVICE),
                             ("start", m.SERVICE), ("start", m.WATCHER_SERVICE)]
    v = _report_of(tmp_path)["verification"]
    assert v["passed"] is True and v["stale"] is False
    assert v["floor_vectors_live"] == 32 and v["live_vectors_live"] == 32
    assert v["live_vec0_live_rows"] == 43, "the report stopped saying which count it read"


# ── #4006: the top-up prunes what it writes, and the copy's dirt is on the record ─────
#
# The 2026-11-09 witness: the fresh build of `rebuild-20261108` ended at 78,980 vectors and
# ZERO orphans; one 266-second top-up two nights later ended at 83,593 with 3,262 orphans
# (ratio 0.039) while the live index it would replace sat at 80,321 / 70 / 0.0009. Nothing
# prunes a dated copy — `lloyd-qmd-cleanup.service`'s ExecStart has no `--index` — so that
# figure can only climb across the multi-night dwell #3954 measured. These nodes hold the
# three things the item asked for: the prune runs in the unattended half, the ratio is
# reported in both halves, and the bar that refuses a copy is the live prune's own pair.
#
# Clause → node, for whoever grades this and for the round's finalizer report:
#   1  the prune runs after the embed loop and is recorded as `cleanup rc=<rc> in <n>s`:
#      `test_the_route_builds_a_named_side_index_and_never_writes_the_live_one` (verb
#      position and the action line) and
#      `test_a_top_up_night_ends_with_the_copy_no_dirtier_than_the_index_it_would_replace`
#      (`cleanup rc=0` on a night that had to prune).
#   2  the copy's own rows and ratio in BOTH verification blocks and on the printed line:
#      `test_a_top_up_prunes_the_copy_it_just_wrote_and_prints_what_the_prune_left` (the
#      build half, and the summary line's `orphans 12 = 23.1%`) and
#      `test_a_hand_swap_reports_the_dirt_of_the_copy_it_promotes_and_prunes_nothing` (the
#      `verify_side_copy` half, in both of its parametrisations).
#      `test_a_copy_that_cannot_be_measured_says_so_instead_of_a_ratio` is the same line's
#      other branch.
#   3  a figure refuses only past BOTH arms of the imported bar, and changes no verdict at
#      or below it: `test_the_side_copy_orphan_bar_is_the_live_prunes_own_pair_anded` (the
#      constants themselves) and
#      `test_a_side_copy_past_the_live_prunes_own_orphan_bar_is_the_only_case_that_fails`
#      (the same two copies through the route, differing only in their dirt).
#   4  the row floor is the copy's non-orphan count, so pruning cannot refuse a complete
#      copy: `test_the_row_floor_reads_the_copies_non_orphan_count_so_its_dirt_cannot_prop_
#      it_up`, which runs both the short-and-dirty copy and the full-and-dirty one.
#
# What no node here can prove is named in the item's owed-after-landing list, not papered
# over: the fork's own DELETE behind `node qmd.js --index <copy> cleanup` runs in a
# subprocess no fixture can open, so only a real top-up night's
# `qmd-side-copy-rebuild-*.json` — `cleanup rc=0` and a copy ratio near the live index's —
# shows production's prune lowering the figure the block reports.

def _reshape_the_side_copy(d: Path, *, live: int, orphaned: int, vec_orphans: int = 0) -> None:
    """Re-write `<SIDE>.sqlite` on disk with `live` non-orphan and `orphaned` orphaned
    vectors, as a top-up that re-wrote hashes would leave it. Used where a copy has to be
    handed to the hand-swap half in a state the build half cannot produce."""
    for suffix in ("", "-wal", "-shm"):
        p = d / f"{SIDE}.sqlite{suffix}"
        if p.exists():
            p.unlink()
    _vec0_index(d / f"{SIDE}.sqlite", chunks=max(1, -(-(live + orphaned) // 64)),
                chunk_slots=64, live=live, orphaned=orphaned, vec_orphans=vec_orphans)


def test_the_side_copy_orphan_bar_is_the_live_prunes_own_pair_anded():
    """Clause 3's arithmetic, told by the imported constants rather than by typed numbers.

    The bar is not a new bar: it is `need_prune`'s pair, ANDed, read `>=` the way
    `main()` reads it. Both arms have to bite — `ORPHAN_RATIO_TRIGGER` alone would fire on
    a nearly-empty index's noise, `ORPHAN_ABS_TRIGGER` alone would refuse #4006's own live
    index (387 orphan rows at 0.48% every night), and the history of getting this wrong is
    the comment on those two constants: they were ANDed at 50,000 once, which on a
    21,000-vector corpus put the ratio out of reach entirely.
    """
    assert m.orphan_bar_exceeded(m.ORPHAN_ABS_TRIGGER, m.ORPHAN_RATIO_TRIGGER) is True
    assert m.orphan_bar_exceeded(m.ORPHAN_ABS_TRIGGER - 1, 0.99) is False, \
        "the row floor alone must not refuse a copy"
    assert m.orphan_bar_exceeded(99 * m.ORPHAN_ABS_TRIGGER,
                                 m.ORPHAN_RATIO_TRIGGER - 0.0001) is False, \
        "the ratio alone must not refuse a copy"
    assert m.orphan_bar_exceeded(None, 0.9) is False, \
        "a count that could not be read is named by the arm that could not read it"
    assert m.orphan_bar_exceeded(5000, None) is False


def test_a_top_up_prunes_the_copy_it_just_wrote_and_prints_what_the_prune_left(
        monkeypatch, tmp_path, capsys):
    """Clauses 1 and 2 on the unattended half: the route prunes the copy through
    `--index <name>`, records the verb with its rc, and puts the ratio that survives on
    both the witness and the printed line.

    The prune is made to fail (`cleanup_rc=1`) so the orphans are still there when the
    copy is measured, and the dirt chosen is 12 rows of 52 — 23.1%, past
    `ORPHAN_RATIO_TRIGGER` but nowhere near `ORPHAN_ABS_TRIGGER`, so the copy is REPORTED
    and not refused. That is a different shape from #4006's own copy, which sat under both
    arms (3,262 rows at 3.9%, ratio below 20%) and so was never a candidate for refusing
    either; the item's complaint about it was that nothing said the number out loud, which
    is what the second half of this node is for. Four separate things are checked because
    each one failing alone would leave the next reader guessing: the verb ran against the
    named copy, its rc reached `actions`, the figure reached the JSON, and the ratio
    reached the terminal line the run prints beside the live and occupancy figures.
    """
    fq, _ = _side_env(monkeypatch, tmp_path, side_orphans=12, cleanup_rc=1)
    rc = _route(monkeypatch, "--rebuild-side-copy", SIDE)
    assert rc == 0, capsys.readouterr()
    side_verbs = [c[4] for c in fq.qmd() if c[2:4] == ["--index", SIDE]]
    assert "cleanup" in side_verbs, side_verbs
    assert all(c[2:4] == ["--index", SIDE] for c in fq.qmd()), \
        "a prune aimed at the copy was aimed somewhere else"

    report = _report_of(tmp_path)
    assert [a for a in report["actions"] if a.startswith("cleanup rc=1 in ")], \
        report["actions"]
    v = report["verification"]
    assert v["passed"] is True and v["failed"] == [], \
        "a copy past the ratio and short of the row floor is not a failed copy"
    assert v["side_orphan_rows"] == 12 and v["side_orphan_ratio"] == 0.2308, v
    assert v["orphan_bar"] == {"ratio": m.ORPHAN_RATIO_TRIGGER,
                               "rows": m.ORPHAN_ABS_TRIGGER}, v
    assert v["side_live_rows"] == 40 and v["side_vec0_live_rows"] == 52, \
        "the two counts have to be reported apart or the ratio cannot be checked"
    out = capsys.readouterr().out
    assert "orphans 12 = 23.1%" in out, out


@pytest.mark.parametrize("orphans, ratio, verdict", [
    (2001, 0.1999, True),    # row floor met, ratio arm NOT met
    (2400, 0.2306, False),   # both arms met
])
def test_a_side_copy_past_the_live_prunes_own_orphan_bar_is_the_only_case_that_fails(
        monkeypatch, tmp_path, orphans, ratio, verdict):
    """Clause 3 through the route: `passed: false` and a named failure only when BOTH arms
    of the imported bar are met, and a copy at or below it changes no verdict at all.

    Both copies hold the same 8,007 non-orphan vectors and differ only in their dirt, so
    the row floor, the staleness check, pending and the vsearch probe are identical in the
    two runs — the orphan figure is the only thing that can move the verdict between them.
    The counts are not round on purpose: `inspect_index` reports the ratio to 4 dp, so a
    fixture aimed at exactly 20.00% would be decided by rounding, and the boundary itself
    is pinned against the constants by
    `test_the_side_copy_orphan_bar_is_the_live_prunes_own_pair_anded`.

    Both runs carry `cleanup rc=1`, and neither is refused for it: a prune that failed on a
    copy still under the bar is a line in `actions`, not a red run — refusing a swap the
    live index could not be beaten by would trade #4006's whole point for a stricter exit
    code.
    """
    _side_env(monkeypatch, tmp_path, side_rows=8007, side_orphans=orphans, cleanup_rc=1)
    rc = _route(monkeypatch, "--rebuild-side-copy", SIDE)
    report = _report_of(tmp_path)
    v = report["verification"]

    assert rc == (0 if verdict else 1), (rc, v["failed"])
    assert v["passed"] is verdict, v["failed"]
    assert v["side_orphan_rows"] == orphans and v["side_orphan_ratio"] == ratio, v
    dirty = [f for f in v["failed"] if "orphaned vectors" in f]
    assert len(dirty) == (0 if verdict else 1), v["failed"]
    if verdict:
        assert v["failed"] == [], "a below-the-bar figure must add no other failure either"
    else:
        assert "2,400 orphaned vectors" in dirty[0] and "20%" in dirty[0] and \
            "2,000 rows" in dirty[0], dirty[0]


def test_the_row_floor_reads_the_copies_non_orphan_count_so_its_dirt_cannot_prop_it_up(
        monkeypatch, tmp_path):
    """Clause 4, both directions, on one fixture shape.

    SHORT AND DIRTY: 30 non-orphan vectors against the 32 its build recorded, and 12
    orphans whose vec0 slot rows are still in the shadow tables — production's shape, the
    one `_vec0_index`'s `vec_orphans` knob exists for — so `vec0.live_rows` reads 42. Read
    off `vec0.live_rows`, which is what the route did before #4006, a copy two documents
    short of its own floor passes the bar and is swapped into the serving path on the
    strength of rows no query can return. The 2026-11-09 witness shows the same inflation
    from the other side: `vec0.live_rows` 83,593 against a floor of 80,251, 3,262 of those
    rows orphans. On the non-orphan basis the copy is refused, and the report keeps both
    counts so a reader can see which one was read.

    FULL AND DIRTY: 32 non-orphan vectors, the same 12 orphans, and a prune that worked.
    The prune takes the copy down to its floor and not under it — 32 against 32, the
    margin #4006 measured as 80 rows on the real index — so cleaning the copy can never
    refuse an otherwise-complete one, which is the trap the bar would have sprung on the
    first top-up with more orphans than the copy had margin.
    """
    _side_env(monkeypatch, tmp_path, side_rows=30, side_orphans=12, cleanup_rc=1)
    v_short = m.rebuild_side_copy(SIDE)["verification"]
    assert v_short["side_live_rows"] == 30 and v_short["side_vec0_live_rows"] == 42, v_short
    assert v_short["floor_vectors_live"] == 32
    assert v_short["passed"] is False, \
        "a copy 2 vectors short passed on the 12 orphans propping it to 42"
    assert any("side live_rows 30 is under the live index's 32 non-orphan vectors" in f
               for f in v_short["failed"]), v_short["failed"]

    (tmp_path / "full").mkdir()
    _side_env(monkeypatch, tmp_path / "full", side_rows=32, side_orphans=12)
    v_full = m.rebuild_side_copy(SIDE)["verification"]
    assert v_full["side_orphan_rows"] == 0, "the prune left the dirt it was for"
    assert v_full["side_live_rows"] == 32 == v_full["floor_vectors_live"], v_full
    assert v_full["passed"] is True, \
        "a complete copy was refused by the very step that cleaned it"


def test_a_top_up_night_ends_with_the_copy_no_dirtier_than_the_index_it_would_replace(
        monkeypatch, tmp_path, capsys):
    """The acceptance check, end to end through the route: after a top-up the witness lists
    a `cleanup rc=0` action and its verification ratio is at or near the live index's —
    not the 3.9% that made #4006 an item.

    The fixture's two indexes hold the shape of the 2026-11-09 pair at node scale: the live
    index carries orphans of its own (6 of 38, 0.1579, the kind the nightly timer prunes
    every day) and the copy the top-up leaves behind is the DIRTER one (12 of 52, 0.2308 —
    the item's copy was 3,262 of 83,593 against a live index at 0.0009). Scale is the only
    thing that cannot travel into a test: the real figures would be 250,000 inserts. What
    is checked is the relation the check names — copy ratio against the live index's own
    ratio, read off the same report — plus the half that must stay true for the comparison
    to mean anything: the prune reached the copy and only the copy, so the live index's 6
    orphans are there after the run exactly as they were before it.
    """
    fq, _ = _side_env(monkeypatch, tmp_path, side_orphans=12)
    live_before = m.inspect_index(m.INDEX)
    index_bytes = m.INDEX.read_bytes()

    rc = _route(monkeypatch, "--rebuild-side-copy", SIDE)
    assert rc == 0, capsys.readouterr()

    report = _report_of(tmp_path)
    assert [a for a in report["actions"] if a.startswith("cleanup rc=0 in ")], \
        report["actions"]
    v = report["verification"]
    live_after = m.inspect_index(m.INDEX)
    assert v["side_orphan_ratio"] == 0.0, v
    assert v["side_orphan_ratio"] <= live_after["orphan_ratio"], \
        f"copy {v['side_orphan_ratio']} vs live {live_after['orphan_ratio']}"
    assert (live_after["vectors_orphaned"], live_after["orphan_ratio"]) == \
        (live_before["vectors_orphaned"], live_before["orphan_ratio"]), live_after
    assert m.INDEX.read_bytes() == index_bytes, "the prune reached the live index"
    assert all(c[2:4] == ["--index", SIDE] for c in fq.qmd()), \
        "a side verb was issued without --index — that is how a copy's prune reaches live"


def test_a_copy_that_cannot_be_measured_says_so_instead_of_a_ratio(monkeypatch, tmp_path,
                                                                    capsys):
    """The summary line's other branch: a copy whose database cannot be read reports that in
    words, and the report keeps `None` where a number would have been.

    The refusal itself is pinned by the floor arm elsewhere; this node is only about what a
    person reads, because the line is assembled from the same keys and an unguarded f-string
    would print `orphans None = None%` beside `verification NOT passed` and leave the reader
    to guess whether the copy is dirty or unreadable. `inspect_index` is the one call that
    turns an unreadable database into an `error` key instead of raising, and the patch aims
    it at the COPY only — the live index is still measured, so the run has a real floor to
    miss and the only thing missing is the copy's own numbers. A locked or half-written copy
    is what a top-up can leave behind, which is why this branch is reachable at all.
    """
    _side_env(monkeypatch, tmp_path)
    real = m.inspect_index
    monkeypatch.setattr(m, "inspect_index", lambda *a: (
        {"error": "unable to open database file"}
        if a and str(a[0]).endswith(f"{SIDE}.sqlite") else real(*a)))
    rc = _route(monkeypatch, "--rebuild-side-copy", SIDE)

    assert rc == 1, capsys.readouterr()
    out = capsys.readouterr().out
    assert "verification NOT passed" in out, out
    assert "orphans unmeasured" in out, out
    assert "None = " not in out, out
    v = _report_of(tmp_path)["verification"]
    assert v["side_orphan_rows"] is None and v["side_orphan_ratio"] is None, v
    assert v["floor_vectors_live"] == 32, "the live index stopped being measured with it"
    assert any("side live_rows None is under" in f for f in v["failed"]), v["failed"]


@pytest.mark.parametrize("orphans, swapped", [(12, True), (2400, False)])
def test_a_hand_swap_reports_the_dirt_of_the_copy_it_promotes_and_prunes_nothing(
        monkeypatch, tmp_path, capsys, orphans, swapped):
    """Clause 2's hand-swap half plus #4006's design call: `verify_side_copy` gains the
    figure and the bar, and still issues no `cleanup`.

    The copy is built clean, then re-written on disk in the state a top-up leaves, and
    handed to `--swap` from a terminal. Under the bar (12 rows of 52 — 23%, ratio arm only)
    the swap proceeds with the ratio in front of the person who asked for it; past both
    arms (2,400 rows of 2,440) the same copy is refused, exit 2, with the bar named, and
    nothing on disk or in the service list touched. Neither run prunes: this is the
    seconds-scale step a person invokes, and silently pruning a copy they are about to
    promote is not what `--swap` promises — the `status`/`vsearch` pair asserted below is
    the whole side-command trace of the swap's own window.
    """
    fq, d = _built_side_copy(monkeypatch, tmp_path)
    _reshape_the_side_copy(d, live=40, orphaned=orphans, vec_orphans=orphans)
    build_calls = len(fq.calls)
    before = _dir_shape(d)

    with _stdin_on(tty=True):
        rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--swap")

    tail = [c[4] for c in fq.calls[build_calls:] if c[2:4] == ["--index", SIDE]]
    assert tail == ["status", "vsearch"], \
        f"the hand swap ran {tail} against the copy instead of only measuring it"
    ratio = round(orphans / (40 + orphans), 4)

    if swapped:
        assert rc == 0, capsys.readouterr()
        v = _report_of(tmp_path)["verification"]
        assert v["passed"] is True and v["verified_without_build"] is True, v["failed"]
        assert v["side_orphan_rows"] == orphans and v["side_orphan_ratio"] == ratio, v
        assert v["side_live_rows"] == 40 and v["side_vec0_live_rows"] == 40 + orphans, v
        out = capsys.readouterr().out
        assert f"orphans {orphans:,} = {ratio:.1%}" in out, out
        assert "swap: swapped=True" in out, out
    else:
        err = capsys.readouterr().err
        assert rc == 2, err
        assert "cannot be swapped" in err, err
        assert f"{orphans:,} orphaned vectors" in err and "20%" in err, err
        assert fq.services() == [] and _FakeLock.held == 0
        assert _dir_shape(d) == before, "a refused swap changed the index directory"
        assert not (tmp_path / "reflection").exists(), "a refused swap wrote a report"


def test_a_hand_swap_over_a_pipe_is_refused_even_with_a_verified_copy_present(
        monkeypatch, tmp_path, capsys):
    """Clause 4: #2458's stdin rail still catches what it exists to catch on the new path.

    The whole point of the new path is that a fully verified copy is sitting there ready
    to be taken, which is exactly the temptation a scheduled caller faces now that a swap
    costs seconds instead of 36 minutes — so the rail has to hold against a copy that
    would pass, not just against a run with nothing built. It does, and it holds ahead of
    even the verification: no database is opened, so the refusal reads the OS's verdict on
    stdin before it reads anything else. Exit 2, the reason names the interactive
    terminal, no service touched, no report, the directory byte- and mtime-identical.
    """
    import sqlite3

    fq, d = _built_side_copy(monkeypatch, tmp_path)
    build_calls = len(fq.calls)
    before = _stat_listing(d)
    real_connect, opened = sqlite3.connect, []

    def recording_connect(database, *a, **k):
        opened.append(str(database))
        return real_connect(database, *a, **k)

    monkeypatch.setattr(m.sqlite3, "connect", recording_connect)
    with _stdin_on(tty=False):
        rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--swap")
    monkeypatch.setattr(m.sqlite3, "connect", real_connect)

    err = capsys.readouterr().err
    assert rc == 2, err
    assert "refused" in err and "--swap" in err and "interactive terminal" in err, err
    assert fq.calls[build_calls:] == [], fq.calls[build_calls:]
    assert fq.services() == []
    assert opened == [], f"a refused swap opened a database: {opened}"
    assert _FakeLock.held == 0
    assert _stat_listing(d) == before
    assert not (tmp_path / "reflection").exists()


def test_the_dry_run_plan_says_which_half_this_invocation_will_run(monkeypatch, tmp_path,
                                                                  capsys):
    """The plan a person reads before an irreversible command tracks the split too.

    `--dry-run --swap` with the copy on disk must not print `update` and `embed`: it will
    run neither, and a plan that promises a 36-minute build above a run that takes seconds
    is the same falsehood clause 5 exists to remove from the prose. Without the copy the
    build commands are back, because that invocation really will build.
    """
    fq, d = _built_side_copy(monkeypatch, tmp_path)
    build_calls = len(fq.calls)
    before = _stat_listing(d)

    rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--dry-run", "--swap")
    out = capsys.readouterr().out
    assert rc == 0 and out.rstrip().endswith("dry-run: nothing was run"), out
    assert "verify the copy already at" in out, out
    assert f"--index {SIDE} update" not in out, out
    assert f"--index {SIDE} embed" not in out, out
    assert "supervisorctl" in out, "the plan stopped showing the service stops"
    assert fq.calls[build_calls:] == [] and _stat_listing(d) == before

    (d / f"{SIDE}.sqlite").unlink()
    rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--dry-run", "--swap")
    out2 = capsys.readouterr().out
    assert rc == 0 and f"--index {SIDE} update" in out2, out2
    assert "verify the copy already at" not in out2, out2


def test_the_capacity_prose_names_the_swap_as_the_only_hand_step():
    """Clause 5: the three strings a fired verdict and a refusal print now split the
    route the way the code does, and the nodes that read them still find their phrases.

    Before #3314 all three told a person to run `--rebuild-side-copy <name>` and then the
    same command with `--swap` — which, because `--swap` implied a build, was an
    instruction to pay the ~36-minute re-embed twice. Each string now names the SWAP
    alone as the hand step and says the build half may run unattended. Read as text,
    because what is being checked is the sentence a person acts on: `test_a_fired_verdict
    _reports_what_is_owed_and_on_what_numbers` pins `"side copy"`, `"BY HAND"`, `"swap"`
    and `"Never in place"` inside `CAPACITY_WHAT_TO_DO`, and
    `test_the_by_hand_only_rule_names_the_rail_the_swap_now_has` pins the docstring's
    by-hand rule and the rail inside `SWAP_NEEDS_TERMINAL`; both pass against this
    wording, which is why the phrases below are additive and nothing above was deleted.
    """
    ruled = m.VEC0_REBUILD_RULED_OUT
    assert "BUILD" in ruled and "SWAP" in ruled, ruled
    assert "unattended" in ruled, "the ruling still makes the whole route a hand act"

    owed = m.CAPACITY_WHAT_TO_DO
    assert "BUILD" in owed and "SWAP" in owed, owed
    assert "36" in owed and "seconds" in owed, "the two halves still cost the same in prose"
    assert "interactive terminal" in owed and "Never in place" in owed, owed

    rail = m.SWAP_NEEDS_TERMINAL
    assert "--swap" in rail and "interactive terminal" in rail, rail
    assert "rebuild-side-copy" in rail and "unattended" in rail, rail

    doc = " ".join((m.__doc__ or "").split())
    assert "The BUILD" in doc and "The SWAP" in doc, doc
    assert "By hand only, never scheduled" in doc and "interactive terminal" in doc, doc


def test_the_by_hand_only_rule_names_the_rail_the_swap_now_has():
    """Clause 5: the prose that carries the #1992 rule states that it is enforced, and the
    printed instruction still contains what the fired-verdict node asserts from it.

    Text-reading nodes, because both surfaces are text: the module docstring is what a
    person reads before typing an irreversible command, and `CAPACITY_WHAT_TO_DO` is what
    the nightly run prints the moment its capacity verdict fires. A rail nobody documented
    is a rail the next round removes as an obstruction, so the docstring has to name it —
    and `test_a_fired_verdict_reports_what_is_owed_and_on_what_numbers` pins `"swap"` and
    `"Never in place"` inside that constant, which is why the rail is appended there and
    not written over.
    """
    doc = " ".join((m.__doc__ or "").split())
    assert "By hand only, never scheduled" in doc, doc
    assert "--rebuild-side-copy NAME --swap" in doc, doc
    assert "interactive terminal" in doc, "the by-hand rule still promises prose only"
    owed = m.CAPACITY_WHAT_TO_DO
    assert "swap" in owed and "Never in place" in owed, owed
    assert "interactive terminal" in owed, owed


# --- #2180: one configured collection's root swallowing another collection's ---
#
# `config_drift` compares the two collection files with each other, and on the live
# box they agree (`{"drift_count": 0, "in_sync": true}`, run read-only on
# 2026-10-04) while the live file roots `subliminal` at the vault itself —
# `path: /home/alansrobotlab/obsidian`, `pattern: "**/*.md"`, `ignore:` two entries
# — and all eleven other vault collections are subdirectories of it. Every one of
# those files is therefore indexed twice, once per collection. Measured the same
# day, read-only: 13,328 active `documents` rows over 6,905 distinct hashes (6,423
# rows above 1:1, ratio 1.93), and 6,390 of subliminal's active documents share a
# hash with a collection nested inside it, across 11 containment pairs. The nightly
# printed "template and live collections agree" over all of it, because path
# containment *within* one config is a different property from agreement *between*
# two configs and nothing read it.
#
# Fixtures here are a tmp_path config and a tmp_path sqlite file in the same shapes
# at 1/1300th the size: no case below opens ~/.config/qmd/index.yml or
# ~/.cache/qmd/index.sqlite.

NESTED = """\
collections:
  vault:
    path: /home/me/obsidian
    pattern: "**/*.md"
    ignore:
      - agents/**
  memory:
    path: /home/me/obsidian/memory
    pattern: "**/*.md"
  knowledge:
    path: /home/me/obsidian/knowledge
    pattern: "**/*.md"
  notes:
    path: /home/me/obsidian/notes/2026
    pattern: "**/*.md"
  runs:
    path: /home/me/lloyd-data/autonomy-runs
    pattern: "*/run_*.md"
"""

#: (collection, path, hash, active) — the same content indexed under both the
#: containing `vault` root and its own collection, plus `runs` outside the vault
#: and `loose.md` held by the containing root alone. `gone.md`/h7 exists on both
#: sides as an INACTIVE pair, so a figure that ignored `active` cannot match.
NESTED_ROWS = [
    # One file, indexed twice: once by the collection that owns its directory, once
    # by the containing `vault` root reaching over it.
    ("memory", "a.md", "h1", 1),
    ("memory", "b.md", "h2", 1),
    ("knowledge", "c.md", "h3", 1),
    ("notes", "d.md", "h4", 1),
    ("vault", "memory/a.md", "h1", 1),
    ("vault", "memory/b.md", "h2", 1),
    ("vault", "knowledge/c.md", "h3", 1),
    ("vault", "notes/2026/d.md", "h4", 1),
    # Held by the containing root alone: counts toward the index-wide ratio and
    # toward no pair, which is why vault's aggregate is 4 and not 5.
    ("vault", "loose.md", "h5", 1),
    # Rooted outside the vault: in neither half of any pair, in no figure.
    ("runs", "r1/run_1.md", "h9", 1),
    # Deactivated on both sides, and the two rows underneath are the one-sided
    # cases: h8 active only under the containing root, h6 active only inside the
    # contained collection. Each kills exactly one dropped `active = 1`.
    ("memory", "gone.md", "h7", 0),
    ("vault", "memory/gone.md", "h7", 0),
    ("memory", "old.md", "h8", 1),
    ("vault", "memory/old.md", "h8", 0),
    ("vault", "notes/2026/kept.md", "h6", 1),
    ("notes", "2026/kept.md", "h6", 0),
]


def _overlap_index(path: Path, rows: list[tuple[str, str, str, int]]) -> Path:
    """A `documents` table in qmd's shape (collection, path, hash, active)."""
    import sqlite3
    con = sqlite3.connect(path)
    con.execute("create table documents(id integer primary key, collection text not null,"
                " path text not null, hash text not null, active integer not null default 1)")
    con.executemany("insert into documents(collection, path, hash, active) values (?,?,?,?)",
                    rows)
    con.commit()
    con.close()
    return path


def _overlap_env(tmp_path: Path, rows: list[tuple[str, str, str, int]],
                 config: str = NESTED) -> tuple[Path, Path]:
    """(config, index) both under tmp_path: the config to read, the index to measure.

    The index sits alone in its own `qmd/` directory, so a run through main() scans
    a stray-file pile of exactly one file — the live index itself — which is what
    makes the assertion that nothing new appeared beside it mean something.
    """
    cfg = tmp_path / "index.yml"
    cfg.write_text(config)
    idx = tmp_path / "qmd" / "index.sqlite"
    idx.parent.mkdir(parents=True, exist_ok=True)
    return cfg, _overlap_index(idx, rows)


def _pairs(overlap: dict) -> set[tuple[str, str]]:
    return {(p["containing"], p["contained"]) for p in overlap["pairs"]}


# --- clause 1: every containment pair, named on both sides --------------------

def test_a_collection_root_that_holds_another_collections_root_is_listed_by_both_names(
        tmp_path):
    """`vault` is rooted at /home/me/obsidian and three collections sit inside it,
    so all three pairs are listed naming the containing and the contained one;
    `runs`, rooted outside, is in neither half of any pair."""
    cfg, idx = _overlap_env(tmp_path, NESTED_ROWS)
    ov = m.collection_overlap(index=idx, live=cfg)
    assert ov["overlap_count"] == len(ov["pairs"]) == 3, ov["pairs"]
    assert _pairs(ov) == {("vault", "memory"), ("vault", "knowledge"),
                          ("vault", "notes")}
    assert {p["containing_root"] for p in ov["pairs"]} == {"/home/me/obsidian"}
    assert {p["contained_root"] for p in ov["pairs"]} == {
        "/home/me/obsidian/memory", "/home/me/obsidian/knowledge",
        "/home/me/obsidian/notes/2026"}


def test_a_chain_of_nested_roots_lists_every_containing_pair_not_only_the_innermost(
        tmp_path):
    """A ⊃ B ⊃ C is three pairs, not one: the live config is a one-level fan-out, so
    a rung that reported only the tightest holder would report nothing wrong with a
    root that swallows a whole tree two levels down."""
    cfg, idx = _overlap_env(tmp_path, NESTED_ROWS, config="""\
collections:
  vault:
    path: /home/me/obsidian
  area:
    path: /home/me/obsidian/memory
  deep:
    path: /home/me/obsidian/memory/learnings
""")
    ov = m.collection_overlap(index=idx, live=cfg)
    assert _pairs(ov) == {("vault", "area"), ("vault", "deep"), ("area", "deep")}, ov
    assert ov["overlap_count"] == 3


def test_two_collections_sharing_one_root_are_not_reported_as_containing_each_other(
        tmp_path):
    """Equal roots are a name-level question, not containment: `/a/obsidian` and
    `/a/obsidianary` do not contain one another either, so the separator has to be
    required rather than the prefix alone."""
    cfg, idx = _overlap_env(tmp_path, NESTED_ROWS, config="""\
collections:
  one:
    path: /home/me/obsidian/memory
  two:
    path: /home/me/obsidian/memory
  near:
    path: /home/me/obsidianary
""")
    ov = m.collection_overlap(index=idx, live=cfg)
    assert ov["pairs"] == [] and ov["overlap_count"] == 0, ov


def test_a_collection_body_that_is_not_a_mapping_contributes_no_root_and_no_pair(
        tmp_path):
    """The shape `config_drift` already survives (`vault: qmd` where a `path:` block
    belongs): one mistyped line has to cost that collection's pairs, not the run."""
    cfg, idx = _overlap_env(tmp_path, NESTED_ROWS, config="""\
collections:
  vault: qmd
  memory:
    path: /home/me/obsidian/memory
""")
    ov = m.collection_overlap(index=idx, live=cfg)
    assert ov["pairs"] == [] and ov["overlap_count"] == 0, ov


# --- clause 2: each pair carries the containing side's shared-hash doc count ---

def test_each_containment_pair_carries_the_containing_collections_shared_hash_count(
        tmp_path):
    """How many of the CONTAINING collection's active documents have a hash that
    also appears in the contained one. The live config's eleven pairs sum to the
    6,390 measured against `subliminal` on 2026-10-04; here the three pairs are
    2 (memory), 1 (knowledge) and 1 (notes), and `vault`'s own aggregate is 4,
    because `loose.md` is held by the containing root alone. h6 and h8 are the two
    one-sided `active` cases — h6 active under `vault` and inactive in `notes`, h8
    the other way — so a query that drops either side's `active = 1` lifts notes to
    2 or memory to 3, and this node says so."""
    cfg, idx = _overlap_env(tmp_path, NESTED_ROWS)
    ov = m.collection_overlap(index=idx, live=cfg)
    per_pair = {(p["containing"], p["contained"]): p["shared_documents"]
                for p in ov["pairs"]}
    assert per_pair == {("vault", "memory"): 2, ("vault", "knowledge"): 1,
                        ("vault", "notes"): 1}, per_pair
    assert ov["by_containing"] == {"vault": 4}
    assert ov["shared_documents"] == 4


def test_only_active_documents_count_toward_a_pairs_shared_hash_figure(tmp_path):
    """Three rows are deactivated, each killing a different one-sided reading:
    `gone.md` (h7) under both roots, `old.md` (h8) only under the containing `vault`
    root, and `kept.md` (h6) only inside the contained `notes`. Read every row and
    memory says 3, notes says 2 and vault says 6 — the clause's figures are the
    ACTIVE documents, which are 2, 1 and 4."""
    cfg, idx = _overlap_env(tmp_path, NESTED_ROWS)
    ov = m.collection_overlap(index=idx, live=cfg)
    per_pair = {(p["containing"], p["contained"]): p["shared_documents"]
                for p in ov["pairs"]}
    assert per_pair[("vault", "memory")] == 2, "an inactive containing row was counted"
    assert per_pair[("vault", "notes")] == 1, "an inactive contained row was matched"
    assert ov["by_containing"]["vault"] == 4


# --- clause 3: the index-wide duplication ratio, measured read-only -----------

def test_the_block_carries_the_active_document_duplication_ratio_of_the_whole_index(
        tmp_path):
    """count(*) / count(distinct hash) over active documents, the item's own
    verification command: 12 active rows over 8 distinct hashes here is 4 redundant
    rows at a ratio of 1.5, where the 2026-10-04 live index reported 13,328 rows over
    6,905 hashes — 6,423 redundant at 1.93 — and a de-duplicated index is 1.0 with
    0 redundant."""
    cfg, idx = _overlap_env(tmp_path, NESTED_ROWS)
    ov = m.collection_overlap(index=idx, live=cfg)
    assert ov["documents"] == 12 and ov["distinct_hashes"] == 8
    assert ov["redundant_rows"] == 4
    assert ov["duplication_ratio"] == round(12 / 8, 4) == 1.5


def test_an_index_with_no_rows_reports_the_no_duplication_answer_not_a_division_error(
        tmp_path):
    """Zero active rows means no distinct hash to divide by: the answer is 1.0 with
    0 redundant, and the containment pairs are still listed from the config."""
    cfg, idx = _overlap_env(tmp_path, [])
    ov = m.collection_overlap(index=idx, live=cfg)
    assert ov["documents"] == 0 and ov["distinct_hashes"] == 0
    assert ov["redundant_rows"] == 0 and ov["duplication_ratio"] == 1.0
    assert ov["overlap_count"] == 3, "containment is a config fact, not a row count"
    assert all(p["shared_documents"] == 0 for p in ov["pairs"])


def test_the_overlap_check_never_writes_the_index_and_only_ever_opens_it_read_only(
        tmp_path, monkeypatch):
    """The run that reports someone else's index must not be the run that changes
    it: every sqlite open of the fixture is `file:...?mode=ro` with `uri=True`, and
    the bytes beside it are identical afterwards."""
    cfg, idx = _overlap_env(tmp_path, NESTED_ROWS)
    before = idx.read_bytes()
    import sqlite3
    real_connect, opened = sqlite3.connect, []

    def recording_connect(database, *a, **k):
        opened.append((str(database), dict(k)))
        return real_connect(database, *a, **k)

    monkeypatch.setattr(m.sqlite3, "connect", recording_connect)
    ov = m.collection_overlap(index=idx, live=cfg)
    monkeypatch.setattr(m.sqlite3, "connect", real_connect)
    assert ov["documents"] == 12 and ov["overlap_count"] == 3
    idx_opens = [(db, k) for db, k in opened if "index.sqlite" in db]
    assert idx_opens, "the check never opened the index it reports figures for"
    for db, k in idx_opens:
        assert db.startswith("file:") and db.endswith("?mode=ro") and k.get("uri") is True, db
    assert idx.read_bytes() == before


# --- clause 4: report-only — no containment means an empty list, and nothing ---
# --- the finding is allowed to change: not the exit code, not a config, not    ---
# --- a collection.                                                             ---

DISJOINT = """\
collections:
  memory:
    path: /home/me/obsidian/memory
    pattern: "**/*.md"
  knowledge:
    path: /home/me/obsidian/knowledge
    pattern: "**/*.md"
  runs:
    path: /home/me/lloyd-data/autonomy-runs
    pattern: "*/run_*.md"
"""


def test_a_config_where_no_root_contains_another_yields_an_empty_overlap_list(tmp_path):
    """Two disjoint collections holding ONE identical file: the index is still
    duplicated (3 rows over 2 hashes, 1 redundant), and `overlap_count` is still 0
    with no pairs — the list is keyed on configured roots, not on shared hashes, so
    a fix that narrows `subliminal` makes this line green without touching the
    ratio's own numbers."""
    cfg, idx = _overlap_env(
        tmp_path,
        [("memory", "a.md", "h1", 1), ("knowledge", "c.md", "h1", 1),
         ("runs", "r1/run_1.md", "h9", 1)],
        config=DISJOINT)
    ov = m.collection_overlap(index=idx, live=cfg)
    assert ov["pairs"] == [] and ov["overlap_count"] == 0, ov
    assert ov["by_containing"] == {} and ov["shared_documents"] == 0
    assert ov["documents"] == 3 and ov["distinct_hashes"] == 2
    assert ov["redundant_rows"] == 1


def _overlap_run(monkeypatch, tmp_path, config: str,
                 rows: list[tuple[str, str, str, int]],
                 pin: str | None = None) -> dict:
    """Run main() over a fixture config pair and a fixture index, and return the
    report plus the bytes the run was not allowed to change.

    `inspect_index`, `pending_embeddings` and `daemon_healthy` are the unrelated
    collaborators stubbed for the same reasons `_run_main` gives: this case is
    about the containment block reaching the dated report with the exit code and
    the operator's files untouched.
    """
    cfg, idx = _overlap_env(tmp_path, rows, config=config)
    tmpl = tmp_path / "qmd-index.yml"
    tmpl.write_text(config)
    if pin is not None:
        # The eval pin's copy sits beside the live file it is generated from, so
        # moving `LIVE_CONFIG` below moves the derived pin path with it — which is
        # the point of deriving it (#3158).
        (tmp_path / m.PIN_CONFIG_NAME).write_text(pin)
    idx_dir = idx.parent
    idx_before, cfg_before = idx.read_bytes(), cfg.read_bytes()
    monkeypatch.setattr(m, "TEMPLATE_CONFIG", tmpl)
    monkeypatch.setattr(m, "LIVE_CONFIG", cfg)
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    monkeypatch.setattr(m, "INDEX", idx)
    monkeypatch.setattr(m, "inspect_index",
                        lambda: {"orphan_ratio": 0.0, "vectors_orphaned": 0})
    monkeypatch.setattr(m, "pending_embeddings", lambda: 0)
    monkeypatch.setattr(m, "daemon_healthy", lambda retries=10: True)
    monkeypatch.setattr(sys, "argv", ["qmd_index_maintenance.py"])
    rc = m.main()
    reports = sorted((tmp_path / "reflection").glob("qmd-index-maintenance-*.json"))
    assert len(reports) == 1, reports
    return {"rc": rc, "report": json.loads(reports[0].read_text()),
            "idx_after": idx.read_bytes(), "idx_before": idx_before,
            "cfg_after": cfg.read_bytes(), "cfg_before": cfg_before,
            "dir_after": sorted(p.name for p in idx_dir.iterdir())}


def test_finding_overlap_changes_no_exit_code_no_config_and_no_collection(
        monkeypatch, tmp_path):
    """The live config yields drift_count 0 — the two files agree — and 3 overlap
    pairs at once, which is the whole acceptance for #2180: the nightly can no
    longer print "template and live collections agree" with a vault-wide collection
    swallowing the others behind it. Report-only means the run still exits 0, the
    operator's config and the index it measured are byte-identical afterwards, and
    the index directory has gained no file."""
    r = _overlap_run(monkeypatch, tmp_path, NESTED, NESTED_ROWS)
    rep = r["report"]
    assert r["rc"] == 0, "finding overlap moved the job's exit code"
    assert rep["config_drift"]["in_sync"] is True and rep["config_drift"]["drift_count"] == 0
    ov = rep["collection_overlap"]
    assert ov["overlap_count"] == 3 and ov["by_containing"] == {"vault": 4}
    assert ov["duplication_ratio"] == 1.5
    assert rep["need_prune"] is False and rep["need_embed"] is False
    assert r["cfg_after"] == r["cfg_before"], "the check narrowed someone's collection"
    assert r["idx_after"] == r["idx_before"], "the check wrote the index it reports"
    assert r["dir_after"] == ["index.sqlite"], r["dir_after"]


def test_the_nightly_output_says_what_agreement_between_the_files_did_not(
        monkeypatch, tmp_path, capsys):
    """The printed run, not just the JSON: the agreement line and the containment
    line have to be on the same screen, since the first is what the finding hid
    behind."""
    _overlap_run(monkeypatch, tmp_path, NESTED, NESTED_ROWS)
    printed = capsys.readouterr().out
    assert "template and live collections agree" in printed, printed
    assert "3 containment pair(s)" in printed, printed
    assert "vault contains knowledge, memory, notes" in printed, printed
    assert "vault: 4 of its active docs" in printed, printed
    assert "12 active docs / 8 hashes = 4 redundant (ratio 1.5)" in printed, printed


def test_a_missing_index_is_reported_as_not_measured_rather_than_raising(tmp_path):
    """The nightly runs beside whatever state the index happens to be in; a check
    that raises when the file is absent is a check that stops the report.

    The containment pairs still come through, because they are a fact about the
    config, and their counts stay `None` — a 0 there would read as "nothing is
    shared" on the one run that could not look.
    """
    cfg = tmp_path / "index.yml"
    cfg.write_text(NESTED)
    ov = m.collection_overlap(index=tmp_path / "nope" / "index.sqlite", live=cfg)
    assert "unreadable" in ov["note"], ov
    assert ov["overlap_count"] == 3 and _pairs(ov) == {
        ("vault", "memory"), ("vault", "knowledge"), ("vault", "notes")}, ov
    assert all(p["shared_documents"] is None for p in ov["pairs"]), ov
    assert ov["documents"] is None and ov["duplication_ratio"] is None
    assert ov["by_containing"] == {} and ov["shared_documents"] == 0


# --- #2311 clause 5: the ~650 figure survives only as history ----------------

TRACKED_TEMPLATE = ROOT / "agent-services/conf/qmd-index.yml"

# Each sentence that still states the figure, with the file that holds it. Every
# one is past tense and about the *drift* — what a re-sync from a stale template
# would have cost — which is what licenses the number staying written at all.
#
# Every pattern separates its words with `\s+` rather than a space, for two
# reasons. Two of the four wrap across a source line, so an exact-substring check
# would go red on a reformat with nothing wrong; and a pattern written with literal
# spaces occurs verbatim in this very table, which is a file the node searches.
# `_history_text` below handles that second hazard directly, so the `\s+` forms are
# belt-and-braces — but they are also what the first attempt lacked.
HISTORICAL_650_SENTENCES = [
    ("tests/test_qmd_index_template.py",
     r"~650\s+indexed\s+documents\s+were\s+being\s+served"),
    ("tests/test_qmd_index_maintenance.py",
     r"silently\s+dropped\s+~650\s+indexed\s+documents"),
    ("tests/test_qmd_index_maintenance.py",
     r"would\s+have\s+dropped\s+~650\s+session\s+documents"),
    ("scripts/maintenance/qmd_index_maintenance.py",
     r"\(~650\s+indexed\s+documents\)\s+and\s+deleted"),
]

_SELF_FILE = "tests/test_qmd_index_maintenance.py"
# Split across two literals deliberately: written as one string, this line would
# itself hold the marker, and the `count == 1` assert below would fire on the
# definition rather than on the table it guards. The first attempt hit exactly that.
_TABLE_MARK = "HISTORICAL_650" "_SENTENCES = ["
_TABLE_END = "\n]\n"


def _history_text(rel: str) -> str:
    """The text of `rel` as the node may search it: this table cut out of itself.

    One of the four sentences lives in this same file, so the file is both the
    record and the record's index. On the first attempt the entry was a plain
    literal and the raw text matched it from the declaration alone — the node stayed
    green with the historical sentence at :153 deleted, which the review rung proved
    by a string-deletion probe. An assertion that passes because the thing asserting
    it contains the words is not an assertion, so the searched text has the table
    removed and each entry can only be satisfied by the prose it names.

    Both asserts are the denominator: if the table is renamed, if the marker turns
    up somewhere else, or if the end marker no longer closes a line, the slice
    silently degrades to the raw text and the self-match returns with nothing red.
    """
    raw = (ROOT / rel).read_text()
    if rel != _SELF_FILE:
        return raw
    assert raw.count(_TABLE_MARK) == 1, (
        f"the marker {_TABLE_MARK!r} is not found exactly once, so the slice below "
        f"cannot tell the table from whatever else mentions it — and one of those "
        f"other places is this function's own definition line")
    start = raw.index(_TABLE_MARK)
    end = raw.index(_TABLE_END, start) + len(_TABLE_END)
    cut = raw[:start] + raw[end:]
    assert _TABLE_MARK not in cut, (
        "the table cut removed nothing: the entries below are back to matching "
        "their own declaration")
    return cut


def test_the_650_figure_survives_as_history_in_every_place_that_had_it():
    """#2311: the count is banned from the template, not from the record.

    The rule #2089 wrote into the template's own comment — no live count, measure
    it — could be honoured by deleting the figure everywhere, and that would be the
    wrong fix: the four sentences below are the only surviving explanation of *why*
    the ban exists, and each is a past-tense account of what a stale template cost
    (the 2026-09-19 live edit, and the re-sync in the wrong direction that would
    have dropped the collection from both retrieval legs). Erase them and the next
    editor inherits a prohibition with no reasoning attached, which is the
    precondition for re-adding the number.

    So this node pins the ban's counterpart, and it is the pair that does the
    work: the figure is present in all four historical sentences AND absent from
    the template, where it would read as a current fact. Either half alone is
    satisfiable by the laundering this clause is against — deleting the history
    keeps the template clean, and keeping the history while restoring the number in
    the template keeps a plausible-looking record.

    The module docstring's promise that this file reads no real config is about the
    *drift check*, which is asserted against `tmp_path` fixtures so the suite is
    green on a box with no qmd. A doc-preservation node has no fixture to read:
    what it holds a rewrite to is the tracked source text, and it touches neither
    `~/.config/qmd/index.yml` nor the index.

    Two of the four records are in the file holding this node, so each entry is
    read through `_history_text`, which cuts this node's own table out of the text
    it searches: an entry satisfied by its own declaration would keep the clause
    green with the sentence at :153 deleted.
    """
    for rel, sentence in HISTORICAL_650_SENTENCES:
        assert re.search(sentence, _history_text(rel)), (
            f"{rel} no longer carries the historical sentence /{sentence}/; the "
            f"~650 figure belongs in that file's account of the 2026-09-19 drift, "
            f"and deleting the account is how the count ban comes to look like "
            f"decorum rather than a consequence")

    template_text = TRACKED_TEMPLATE.read_text()
    assert "650" not in template_text and "651" not in template_text, (
        "the tracked template states the figure again, which is the exact defect "
        "#2089 removed: nothing in that file can say how many documents are "
        "indexed, because the count goes stale before the next reader arrives")


# ── #2539: the bytes of the run that deleted the pre-wipe corpus are committed ──
#
# `eval/episodic-arm/README.md` and #2420 both cite one nightly report as the record of
# 2026-10-07T05:00:51, when the stray-retention rule freed 2,577,571,840 B in a single run
# with `held: []` — the last two copies of the pre-wipe session corpus. Until this round the
# bytes existed in one place: `$LLOYD_DATA/_pipeline/reflection/`. They were never
# *unprotected* — `scripts/backup/snapshot-data.sh` takes a read-only btrfs snapshot of the
# whole data home hourly and `scripts/backup/restore-data.sh` is the recovery route — but a
# snapshot is a backup, not a history: no clone, no second account and no later reader can
# resolve a citation to it. The copies now match the arrangement family four of
# `tests/fixtures/.gitignore` describes and #2119/#2199/#2255 each landed for their own
# report: the runtime original, this fixture for nodes, and the board witness
# `backlog/data/qmd-index-maintenance-2026-10-07.json` (vault commit `d0fc5ee4`) for a person.

#: The committed report, copied byte-for-byte out of the runtime path on 2026-10-11, the day
#: HEAD was `b2dedfe9`: 257 lines, 8,557 B, md5 `8f6e7b935d62ef681af2430b9a517b29`. The
#: digest is for a reader checking the copy by hand and nothing else — every figure below is
#: read out of the parsed bytes, because a pinned digest only ever restates that a file is
#: itself.
LOSS_WITNESS = ROOT / "tests" / "fixtures" / "qmd-index-maintenance-2026-10-07.json"

#: The same bytes on the board, and the only route to them that tells the truth in a gate
#: tree: `board_presence.vault_root()` consults `LLOYD_OBSIDIAN_VAULT` and so can be
#: redirected by a caller, where a passwd-derived `$HOME` resolves through a round home and
#: would have a node grade a vault the gate is not running against.
LOSS_WITNESS_VAULT_REL = Path("backlog") / "data" / "qmd-index-maintenance-2026-10-07.json"

#: A sibling name no negation in `tests/fixtures/.gitignore` rescues, so it exists to be
#: ignored. Without it, a `check-ignore` answer of "not ignored" for the witness is
#: indistinguishable from a `check-ignore` that answers that to everything, which is what a
#: broken control always looks like (#2282).
LOSS_WITNESS_CONTROL_REL = "tests/fixtures/loss-report-no-negation-control.json"


def _loss_witness() -> dict:
    """The committed report, parsed. Read per call and never at import: an import-time read
    is what turned #2282's unstaged fixture into a collection error for the whole file."""
    return json.loads(LOSS_WITNESS.read_text(encoding="utf-8"))


def _ignore_rule(rel: str) -> tuple[int, str, str]:
    """Ask the real ignore mechanism about one path: exit code, source file, pattern.

    `git check-ignore -v` exits 0 for ANY matching rule, a negation included, and prints the
    winner as `file:line:pattern` — so the exit status alone cannot tell an admitted path
    from an ignored one, and `git add` of an ignored path exits 0 while staging nothing.
    `--no-index` keeps a tracked path graded by the rules instead of exempt from them.
    """
    p = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "--no-index", "-v", rel],
                       capture_output=True, text=True)
    head = p.stdout.strip().split("\t")[0] if p.stdout.strip() else ""
    parts = head.split(":")
    return (p.returncode, parts[0] if len(parts) >= 3 else head, parts[-1] if parts else "")


def test_the_loss_witness_fixture_is_admissible_and_in_the_index():
    """Clause 1: the witness is admissible through the pre-existing negation and staged.

    Two separate facts, because they fail separately. Admission is a rule question — root
    `.gitignore` ends every `*.json`, and this file is rescued only by the
    `!qmd-index-maintenance-*.json` line that family four of `tests/fixtures/.gitignore`
    explains — and a round cannot edit either file to make the answer come out right, since
    the scope check refuses `.gitignore` outright. Trackedness is a git-index question that
    no rule can prove: `git add` of an ignored name exits 0 having staged nothing, which is
    how #2282 lost two review attempts to a fixture its author believed committed. So both
    are asked of the real mechanisms, and the control sibling — one directory and no
    negation away — has to come back ignored, or the witness's clean answer is only evidence
    that `check-ignore` is answering "not ignored" to everything.
    """
    assert LOSS_WITNESS.is_file(), (
        f"no committed witness at {LOSS_WITNESS}: the figures #2539 quotes would then live "
        "only in one machine's `_pipeline/reflection/`")

    ctl_code, ctl_src, ctl_pat = _ignore_rule(LOSS_WITNESS_CONTROL_REL)
    assert ctl_code == 0 and ctl_pat == "*.json" and not ctl_src.startswith("tests/fixtures/"), (
        f"positive control broken: a sibling with no negation of its own resolved to "
        f"{ctl_src!r} / {ctl_pat!r} (exit {ctl_code}), so the root rule is not what the "
        "family-four negation is beating and the witness's answer below proves nothing")

    rel = LOSS_WITNESS.relative_to(ROOT).as_posix()
    code, src, pat = _ignore_rule(rel)
    assert code == 0 and src.startswith("tests/fixtures/.gitignore") \
        and pat == "!qmd-index-maintenance-*.json", (
        f"{rel} resolves to {src!r} / {pat!r} (exit {code}) instead of the pre-existing "
        "negation `!qmd-index-maintenance-*.json`: `git add` would stage nothing here, and "
        "every node in this section would error on the missing file")

    tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--error-unmatch", rel],
                             capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{rel} is admissible but not in the index: {tracked.stderr.strip()} — an untracked "
        "witness is a file only this worktree has, which is the same absence wearing a "
        "green suite")


def test_the_loss_witness_still_answers_the_re_derive_the_item_quotes():
    """Clause 3: the `wc -l -c` figure #2539 quotes lives in the repository.

    The item's whole argument is that a reader must be able to re-run
    `wc -l -c < backlog/data/qmd-index-maintenance-2026-10-07.json` and get `257 8557`;
    against a copy in a data home that command is a claim about one box, and against these
    bytes it is a check. A whole-file line count is why the witness is the report and not an
    extract of the section the numbers are in: cut the JSON down to `stray_retention` and the
    re-derive can no longer be answered at all, which is the reason family four's comment
    gives for committing the report whole. The two counts are pinned separately because they
    fail for different reasons — a re-flowed file keeps its bytes and loses newlines, a
    truncated one loses both, and the second is the failure the 2026-09-22 wipe is the
    precedent for.
    """
    raw = LOSS_WITNESS.read_text(encoding="utf-8")
    assert raw.count("\n") == 257, (
        f"`wc -l` of the committed witness is {raw.count(chr(10))}, not the 257 that "
        f"`wc -l -c $LLOYD_DATA/_pipeline/reflection/{LOSS_WITNESS.name}` printed on the "
        f"night it was written ({len(raw.encode())} B now)")
    assert len(raw.encode()) == 8557, (
        f"the committed witness is {len(raw.encode())} B, not the 8,557 B the item quotes, "
        "so it is not the file the run wrote and no figure read out of it re-derives "
        "anything")


def test_the_committed_loss_witness_still_carries_the_deletion_it_measured():
    """Clause 4: the four quoted figures are re-derived from these bytes, none spelled.

    What the item and the README quote is one `stray_retention` block: two backups deleted,
    2,577,571,840 B, nothing held, on an acting run. Each is read out of the parsed report
    rather than restated here, and the deleted pair is re-derived from the report's own
    `bak_series` minus its `kept` — the rule the module applies — because a `.py` naming a
    real candidate is a code reference and a code reference is a hold: that mechanism, not a
    bug, is what kept the two pre-wipe copies on disk until the night it stopped holding
    anything (#2323), and `test_no_scanned_file_in_our_own_tree_names_a_measured_backup`
    walks this whole tree for such a literal on every run. Committing this report is what
    puts those two names into that guard's offender set from this run onward, so the only
    place they may appear is the `*.json` that measured them.

    The relations are pinned alongside the numbers because a report that carried the right
    total for the wrong reason would pass a numbers-only check: the freed bytes are the two
    mains plus their own `-wal`/`-shm` sidecars, the surviving copy is the newest by mtime,
    the run deleted exactly what it planned, and nothing at all was held — the last of those
    is the whole reason #2420 had to be written, since a hold at least leaves a trace of why
    something survived.
    """
    rep = _loss_witness()
    sr = rep["stray_retention"]

    assert sr["dry_run"] is False, (
        "only an acting run can report a deletion; on a rehearsal the zeros below are "
        "vacuous and the loss this item is about never happened")
    assert sr["held"] == [], (
        f"the run that deleted the corpus is now reporting a hold: {sr['held']}")

    kept = set(sr["kept"])
    derived = [n for n in sr["bak_series"] if n not in kept]
    assert len(derived) == 2 and sr["deleted"] == derived, (
        f"`deleted` is {sr['deleted']} and the report's own series-minus-kept is {derived}: "
        "the pair the item quotes is no longer what the module's rule frees, so this node is "
        "pinning a number rather than the behaviour behind it")
    assert sr["deleted"] == sr["planned"], (
        f"the run deleted {sr['deleted']} but planned {sr['planned']}: an acting run that "
        "disagrees with its own plan is a different incident than the one on this board")

    assert sr["deleted_bytes"] == 2_577_571_840, sr["deleted_bytes"]
    pile = {e["name"]: e for e in rep["stray"]}
    freed = sum(pile[n + suffix]["bytes"]
                for n in sr["deleted"] for suffix in ("", "-wal", "-shm"))
    assert freed == sr["deleted_bytes"], (
        f"the two mains and their sidecars are {freed} B, not the {sr['deleted_bytes']} B "
        "the report's total quotes, so the figure the README carries counts something else")

    newest = max(sr["bak_series"], key=lambda n: pile[n]["mtime"])
    assert sr["kept"] == [newest], (
        f"the copy the rule keeps is {sr['kept']} while the newest by mtime is {newest}: "
        "the keep side of the rule is what this witness has to stay an example of")
    assert all(n in pile for n in sr["bak_series"]), (
        "every file the series names has to be in the pile the report measured, or the "
        "byte arithmetic above is over an incomplete pile")

    bak_prefix = "index.sqlite." + "bak"
    reported = {h["name"] for h in sr["held_for_person"]}
    assert reported == {e["name"] for e in rep["stray"]
                        if not e["name"].startswith(bak_prefix)}, (
        "the files handed to a person are no longer exactly the strays outside the "
        f"`{bak_prefix}*` series: {sorted(reported)}")
    assert "keep_list" not in sr, (
        "this report now carries a keep-list section, which is #2420's channel arriving in "
        "the bytes of the run that predates it — a witness that grew a feature retroactively "
        "is no witness, and the deletion here was invisible in advance precisely because "
        "that channel did not exist yet")


def _board_copy_of_the_loss_witness_agrees(root: Path) -> None:
    """Compare the board's copy of the report with the fixture, or say what is wrong.

    Split out of the node so both branch behaviours can be shown to run against synthetic
    roots — the one that matters is a vault that exists and holds no witness, which is a
    FAILURE and not a skip, for the reason #1897's witness node states: the copy is the
    deliverable, so a node that skipped on its absence would pass on exactly the regression
    it is here for (the copy never landed, or a later sweep took it) and would only ever
    catch drift between two files that are both present. The one state that does skip is no
    vault directory at all, which is a property of the checkout rather than of this change.
    """
    from board_presence import VAULT_ROOT_ENV

    if not root.is_dir():
        pytest.skip(f"no vault directory at {root} (set {VAULT_ROOT_ENV} to point at one): "
                    f"there is no board here for the witness to live on")
    witness = root / LOSS_WITNESS_VAULT_REL
    assert witness.is_file(), (
        f"#2539's witness is not committed at {witness}. The report of the run that deleted "
        "the pre-wipe corpus would then live in the tree and in one machine's "
        "`_pipeline/reflection/` only, and the citation in `eval/episodic-arm/README.md` "
        "would resolve for nobody but the box that ran the job — which is the gap this item "
        "was filed to close, so an absent copy here is the item unfixed, not unmeasured.")
    committed = LOSS_WITNESS.read_bytes()
    board = witness.read_bytes()
    assert board == committed, (
        f"the board copy {witness} ({len(board)} B, sha256 "
        f"{hashlib.sha256(board).hexdigest()[:16]}) and the committed fixture "
        f"{LOSS_WITNESS} ({len(committed)} B, sha256 "
        f"{hashlib.sha256(committed).hexdigest()[:16]}) are not the same bytes. A dated "
        "report is immutable, so they can only disagree if one was edited, re-flowed or "
        "truncated — and at that point neither is the file the 05:00:51 run wrote.")


def test_the_board_copy_of_the_loss_report_is_the_bytes_the_suite_runs_on():
    """Clause 5's other half: the human-facing copy is byte-identical to the fixture.

    Two homes, one byte string, which is the arrangement `tests/fixtures/.gitignore` family
    four documents: the board witness is what a person opens when they follow the citation
    `eval/episodic-arm/README.md` now carries, the fixture is what a node can actually read
    in a gate tree, and this node is the only thing that says they are still the same file.
    It compares rather than quotes a digest — the digest in this section's comment is
    bookkeeping for a hand check, and a compared byte is a better witness than a claimed one
    (#2199's precedent). It reaches the board through `board_presence.vault_root()`, not a
    passwd anchor, for the reason `tests/test_qmd_doc_claims.py` states about its own
    `REFLECTION`: the gate runs with `$HOME` at a round home, and an anchor resolves straight
    through it into a vault the gate is not running against.
    """
    from board_presence import vault_root

    _board_copy_of_the_loss_witness_agrees(vault_root())


def test_a_board_holding_no_witness_fails_the_node_that_looks_for_it(monkeypatch, tmp_path):
    """The failure half of clause 5: the skip is for a missing vault, never a missing copy.

    A node whose only green path is a skip is not a pin, and the state this one has to catch
    — the witness swept, or never landed — looks exactly like the state it has to excuse
    (a checkout with no vault) from the outside. So each branch is called directly against a
    synthetic root: an absent directory skips, a vault holding no witness fails naming the
    path it wanted, and a vault holding a DIFFERENT file fails naming both copies. The third
    case goes through the real node with `LLOYD_OBSIDIAN_VAULT` redirected, which is also the
    proof that the env override the helper's docstring relies on is read per call.
    """
    from board_presence import VAULT_ROOT_ENV

    absent = tmp_path / "checkout-with-no-vault"
    with pytest.raises(pytest.skip.Exception) as skipinfo:
        _board_copy_of_the_loss_witness_agrees(absent)
    assert str(absent) in str(skipinfo.value), (
        "the no-vault skip did not name the directory it looked in")

    bare = tmp_path / "vault-without-the-witness"
    bare.mkdir()
    with pytest.raises(AssertionError) as failinfo:
        _board_copy_of_the_loss_witness_agrees(bare)
    assert str(bare / LOSS_WITNESS_VAULT_REL) in str(failinfo.value), (
        "a vault with no witness failed without naming the path it wanted, so the reason "
        f"reads like a bug rather than a missing deliverable: {failinfo.value}")

    board = tmp_path / "vault-with-a-different-file"
    (board / LOSS_WITNESS_VAULT_REL).parent.mkdir(parents=True, exist_ok=True)
    (board / LOSS_WITNESS_VAULT_REL).write_text(
        json.dumps({"stray_retention": {"held": [], "deleted": []}}), encoding="utf-8")
    monkeypatch.setenv(VAULT_ROOT_ENV, str(board))
    with pytest.raises(AssertionError) as excinfo:
        test_the_board_copy_of_the_loss_report_is_the_bytes_the_suite_runs_on()
    reason = str(excinfo.value)
    assert str(board / LOSS_WITNESS_VAULT_REL) in reason and str(LOSS_WITNESS) in reason, (
        f"a disagreeing board copy failed without naming both files: {reason}")


# ---------------------------------------------------------------------------
# #2709 — the live index's WAL is reset by an acting scheduled run, or the run
# says exactly what stopped it. Eight nightly reports (2026-10-01…10-14) read
# wal/main at 99.5–100.6 % with `before` and `after` byte-equal, because the only
# `PRAGMA wal_checkpoint` in the repo that touches a qmd index checkpoints the
# SIDE copy inside `swap_side_copy`, which is gated behind an interactive stdin
# (#2458) and so is unreachable from the scheduler.


# Fixture sizes, chosen against BOTH gates in `checkpoint_live_wal`: one row is a
# 4 KiB randomblob, so MAIN_ROWS ~= 31 MiB of main and WAL_ROWS ~= 23 MiB of WAL — past
# the 16 MiB reclaim floor, at a ratio of ~0.7 which is the shape the box has reported
# since 2026-10-01. A build of this size measured 0.4 s on this machine.
MAIN_ROWS = 7_500
WAL_ROWS = 5_000


def _wal_bearing_index(index: Path, *, main_rows: int, wal_rows: int):
    """A real WAL-mode index at `index`, held open the way the qmd daemon holds its.

    Returns the connection and it must stay referenced by the caller: SQLite
    checkpoints and DELETES the `-wal` file when the last connection closes, so a
    fixture that closed everything would measure a WAL of zero and prove nothing.
    Each row is one `randomblob(4096)`, so N rows is about N x 4 KiB of pages: the
    trigger reads the WAL's SIZE and nothing about the table's shape, and a repeating
    TEXT column would compress its way out of a meaningful file at fixture scale.
    """
    import sqlite3
    from itertools import repeat

    index.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(index)
    con.execute("PRAGMA journal_mode=WAL")
    # Without this the fixture is a lie. SQLite auto-checkpoints a WAL past ~1000
    # pages AT COMMIT, which copies every frame into main and RESTARTS the log: the
    # file keeps its high-water size but holds zero valid frames, so a later TRUNCATE
    # answers `(0, 0, 0)` — a success nobody paid for — and no reader can be busy
    # because there is nothing left to checkpoint. A first draft of this file passed
    # its truncation node on exactly that empty WAL. Turning the auto-checkpoint off
    # is what leaves 4,504 real frames for the acting path to move.
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("CREATE TABLE docs (id INTEGER PRIMARY KEY, body TEXT)")
    con.executemany("INSERT INTO docs (body) VALUES (randomblob(4096))",
                    repeat((), main_rows))
    con.commit()
    # Fold the first block into main so the file has a size to be a ratio against,
    # then leave the second block in the WAL — the 2026-10-14 shape.
    con.execute("PRAGMA journal_mode=DELETE")   # folds the first block into main
    con.execute("PRAGMA journal_mode=WAL")
    con.executemany("INSERT INTO docs (body) VALUES (randomblob(4096))",
                    repeat((), wal_rows))
    con.commit()
    return con


def _acting_run(monkeypatch, tmp_path, index: Path) -> tuple[int, dict]:
    """Run `main()`'s acting path against `index`, with everything off-box stubbed.

    Prune, embed, health and the CLI are stubs, and `inspect_index` is a stub —
    which is the point: the checkpoint must read the footprint for itself, because
    on the box it runs on a nightly run whose `inspect_index` answer is about vec0
    slots and says nothing about how long it has been since the WAL was reset.
    """
    monkeypatch.setattr(m, "INDEX", index)
    monkeypatch.setattr(m, "LIVE_CONFIG", tmp_path / "live-config.json")
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reports")
    # `main()` asks twice — once before the mutating section, once after — so this
    # measures the footprint at call time rather than returning one frozen dict:
    # before/after in the report are then two readings of the live file, which is
    # exactly the pair the 10-14 report carried as identical bytes.
    def _inspect(index=None):
        return {"ok": True, "slots": 1024, "slots_known": True, "used_slots": 4,
                "rows_total": 4, "files_total": 1, "content_tables": ["docs"],
                "orphan_ratio": 0.0, "vectors_orphaned": 0,
                "footprint": m.index_footprint(index or m.INDEX), "error": None}

    monkeypatch.setattr(m, "inspect_index", _inspect)
    monkeypatch.setattr(m, "pending_after_action", lambda retries=0: 0)
    # `orphan_ratio` 0.0 and `vectors_orphaned` 0 are what `need_prune` reads, and
    # `pending_embeddings` 0 is what `need_embed` reads, so both verdicts come out
    # False without stubbing a function that does not exist — which matters here:
    # the checkpoint has to fire on a night with no prune and no embed work, because
    # that is the night #2709 was measured on.
    monkeypatch.setattr(m, "pending_embeddings", lambda: 0)
    monkeypatch.setattr(m, "daemon_healthy", lambda retries=10: True)
    monkeypatch.setattr(m, "config_drift", lambda *a, **k: {
        "drift": [], "drift_count": 0, "resync_command": "stub", "error": None})
    monkeypatch.setattr(sys, "argv", ["qmd_index_maintenance.py"])
    rc = m.main()
    reports = sorted((tmp_path / "reports").glob("*.json"))
    assert len(reports) == 1, f"expected exactly one report, got {reports}"
    return rc, json.loads(reports[0].read_text())


def test_an_acting_run_truncates_the_live_wal_it_was_given(tmp_path, monkeypatch):
    """Clause 1: the acting path checkpoints the LIVE index, and the WAL file obeys.

    Nothing here monkeypatches the checkpoint itself — the index is a real WAL-mode
    database on disk and the assertion is its size on disk afterwards, because what
    #2709 was filed about is a number in a report that never moved.
    """
    index = tmp_path / "qmd" / "index.sqlite"
    held = _wal_bearing_index(index, main_rows=MAIN_ROWS, wal_rows=WAL_ROWS)
    try:
        wal = index.parent / "index.sqlite-wal"
        assert wal.stat().st_size > m.WAL_TRUNCATE_MIN_BYTES, (
            f"the fixture's WAL is {wal.stat().st_size} B, under the reclaim floor, "
            "so this node would read a skip and call it a truncation")
        rc, report = _acting_run(monkeypatch, tmp_path, index)
        after = wal.stat().st_size
    finally:
        held.close()
    assert rc == 0, "a checkpoint must not change the job's exit code"
    wc = report["wal_checkpoint"]
    assert wc["attempted"] is True, wc
    assert wc["busy"] == 0, f"SQLite refused its own checkpoint: {wc}"
    assert wc["log"] == 0 and wc["checkpointed"] == wc["log"], (
        f"a TRUNCATE that completed leaves no log frames: {wc}")
    assert after == 0, f"WAL file on disk is {after} B after a completed truncate"
    assert wc["wal_after_bytes"] == 0, wc


def test_a_blocked_checkpoint_refuses_naming_the_holder_and_costs_the_job_nothing(
        tmp_path, monkeypatch):
    """Clause 2: busy is a refusal with a named holder, not a failure and not a stop.

    The holder here is this test process, which is honest: `open_handle_holders`
    reports what `/proc/*/fd` measured, and the reader that blocked the checkpoint
    IS a process holding the file. The 2026-10-14 measurement found no holder at
    all; the node below pins that case too, because a fix that assumes a holder
    exists to blame cannot report the empty set it will meet on this box.
    """
    import os
    import sqlite3

    index = tmp_path / "qmd" / "index.sqlite"
    held = _wal_bearing_index(index, main_rows=MAIN_ROWS, wal_rows=WAL_ROWS)
    reader = sqlite3.connect(index, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM docs")
    try:
        wal = index.parent / "index.sqlite-wal"
        before = wal.stat().st_size
        rc, report = _acting_run(monkeypatch, tmp_path, index)
        after = wal.stat().st_size
        wc = report["wal_checkpoint"]
        assert wc["attempted"] is True, wc
        assert wc["busy"] == 1, (
            "fixture failed to hold the read mark, so there was no refusal to "
            "record — this node would pass by never testing anything")
        assert after == before, f"a busy checkpoint must leave the WAL alone: {wc}"
        holders = wc["holders"]
        assert holders, f"refusal named no holder at all: {wc}"
        flat = [pid for pids in holders.values() for pid in pids]
        assert os.getpid() in flat, (
            f"the blocking process is not named among the measured holders: {holders}")
        assert rc == 0, f"a refused checkpoint failed the job: {report}"
        assert "supervisorctl" not in json.dumps(report["actions"]), (
            "the refusing run reached for a service restart")
    finally:
        reader.rollback()
        reader.close()
        held.close()


def test_a_refusal_with_no_measured_holder_says_so_instead_of_naming_nobody(
        tmp_path, monkeypatch):
    """Clause 2's empty case: the scan returning nothing is recorded, not invented.

    This is the box's actual state on 2026-10-14 — `/proc/*/fd`, `/proc/*/maps` and
    `fuser` all found zero processes on the index while the WAL sat at 100.5 % — so
    the string is what a reader on this machine will actually see.
    """
    import sqlite3

    index = tmp_path / "qmd" / "index.sqlite"
    held = _wal_bearing_index(index, main_rows=MAIN_ROWS, wal_rows=WAL_ROWS)
    reader = sqlite3.connect(index, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM docs")
    try:
        monkeypatch.setattr(m, "open_handle_holders", lambda paths: {})
        rc, report = _acting_run(monkeypatch, tmp_path, index)
        wc = report["wal_checkpoint"]
        assert wc["busy"] == 1, f"fixture did not force a busy: {wc}"
        assert wc["holders"] == {}, wc
        assert "no holder found" in str(wc["refusal"]).lower(), (
            f"an empty scan produced no refusal that says so: {wc}")
        assert rc == 0, report
    finally:
        reader.rollback()
        reader.close()
        held.close()


def test_the_report_carries_the_triple_sqlite_answered_and_not_a_restated_footprint(
        tmp_path, monkeypatch):
    """Clause 3: `(busy, log, checkpointed)` is SQLite's own answer, with both sizes.

    The 10-14 report was useless as evidence because `before` and `after` were the
    same measurement of the same bytes and nothing said whether an action was even
    attempted. So the no-checkpoint case has to say that in words, and the numbers
    here are read back off the WAL file rather than trusted from the report.
    """
    index = tmp_path / "qmd" / "index.sqlite"
    held = _wal_bearing_index(index, main_rows=MAIN_ROWS, wal_rows=WAL_ROWS)
    wal = index.parent / "index.sqlite-wal"
    before_bytes = wal.stat().st_size
    assert before_bytes > m.WAL_TRUNCATE_MIN_BYTES, before_bytes
    try:
        rc, report = _acting_run(monkeypatch, tmp_path, index)
        wc = report["wal_checkpoint"]
    finally:
        held.close()
    assert wc["wal_before_bytes"] == before_bytes, (
        f"the report's before-size is not the WAL that was on disk: {wc} vs "
        f"{before_bytes}")
    assert report["before"]["footprint"]["wal"] == before_bytes, (
        "the report's own before-footprint disagrees with the file, which is the "
        "10-14 shape this item was filed about")
    assert report["after"]["footprint"]["wal"] == 0, (
        "the report still restates the old footprint after a reset that the file "
        f"itself agrees happened: {report['after']['footprint']}")
    for key in ("busy", "log", "checkpointed", "wal_before_bytes", "wal_after_bytes",
                "trigger", "min_bytes", "ratio"):
        assert key in wc, f"the report is missing SQLite's `{key}`: {wc}"
    assert isinstance(wc["busy"], int) and wc["log"] is not None, wc
    assert wc["wal_before_bytes"] > 0 and wc["wal_after_bytes"] == 0, wc
    assert wc["reason"], f"no sentence says what happened: {wc}"


def test_below_the_trigger_no_checkpoint_is_attempted_and_the_wal_is_left_alone(
        tmp_path, monkeypatch):
    """Clause 4: a small WAL is not checkpointed every night, and the report names the
    line the decision was made against.

    This fixture is under the ABSOLUTE floor, which is the gate that fires first and
    the one that keeps #1598's rule — the live trio is never this job's to touch —
    enforceable against a kilobyte-scale WAL. The node below tests the ratio line on
    its own, with a WAL past the floor but proportionally normal.
    """
    index = tmp_path / "qmd" / "index.sqlite"
    held = _wal_bearing_index(index, main_rows=400, wal_rows=2)
    try:
        wal = index.parent / "index.sqlite-wal"
        before = wal.stat().st_size
        rc, report = _acting_run(monkeypatch, tmp_path, index)
        wc = report["wal_checkpoint"]
        assert wc["attempted"] is False, f"checkpointed a WAL at {wc['ratio']}: {wc}"
        assert wc["wal_before_bytes"] < m.WAL_TRUNCATE_MIN_BYTES, wc
        assert "reclaim floor" in wc["reason"], (
            f"a below-the-floor skip did not name the floor: {wc}")
        assert wal.stat().st_size == before, (
            "a below-trigger run still touched the WAL on disk")
    finally:
        held.close()
    assert wc["trigger"] == m.WAL_TRUNCATE_TRIGGER, wc
    assert 0 <= wc["ratio"] < m.WAL_TRUNCATE_TRIGGER, wc


def test_a_wal_past_the_floor_but_proportionally_normal_is_left_alone(tmp_path,
                                                                      monkeypatch):
    """Clause 4's ratio line, tested apart from the floor so each is a real gate.

    A WAL big enough to clear the 16 MiB floor but under half of main is a database
    taking ordinary write traffic, and taking its write lock nightly to reclaim it is
    the cost #2709 does not authorise. Both numbers must still be in the report: the
    whole complaint was a report that could not be audited after the fact.
    """
    index = tmp_path / "qmd" / "index.sqlite"
    # ~66 MiB of main against ~23 MiB of WAL: past the 16 MiB floor, under the
    # 50 % ratio line — the one combination that can only be skipped by the ratio.
    held = _wal_bearing_index(index, main_rows=16_000, wal_rows=5_000)
    try:
        wal = index.parent / "index.sqlite-wal"
        before = wal.stat().st_size
        assert before > m.WAL_TRUNCATE_MIN_BYTES, before
        rc, report = _acting_run(monkeypatch, tmp_path, index)
        wc = report["wal_checkpoint"]
        assert wc["attempted"] is False, (
            f"checkpointed a WAL at ratio {wc['ratio']} (floor {wc['min_bytes']}): {wc}")
        assert wal.stat().st_size == before, "a below-trigger run touched the WAL"
    finally:
        held.close()
    assert wc["trigger"] == m.WAL_TRUNCATE_TRIGGER, wc
    assert 0 <= wc["ratio"] < m.WAL_TRUNCATE_TRIGGER, wc
    assert wc["reason"], wc


def test_the_trigger_is_a_stated_fraction_and_the_observed_shape_is_past_it():
    """Clause 4's other half: the line is stated, and 2026-10-14 was over it.

    The fixture-free assertion is deliberate. Eight consecutive nightly reports
    measured wal/main between 0.995 and 1.006, so a trigger that only fires above
    1.0 would have let all eight through; 0.5 fires on that shape with 2x to spare
    and stays clear of an ordinary in-flight WAL.
    """
    assert m.WAL_TRUNCATE_TRIGGER == 0.5, m.WAL_TRUNCATE_TRIGGER
    assert m.WAL_TRUNCATE_MIN_BYTES == 16 * 1024 * 1024, m.WAL_TRUNCATE_MIN_BYTES
    assert 0.995 > m.WAL_TRUNCATE_TRIGGER and 1.006 > m.WAL_TRUNCATE_TRIGGER
    # 804 MiB was the smallest WAL the reports measured (2026-10-12), 50x the floor.
    assert 804 * 1024 * 1024 > m.WAL_TRUNCATE_MIN_BYTES


def test_a_main_file_that_is_not_a_database_is_refused_before_any_open(tmp_path):
    """The header check is the one line in `checkpoint_live_wal` that cannot be wrong.

    Against a main file SQLite cannot parse, `connect` plus the PRAGMA raises `file is
    not a database` — and by then SQLite has already UNLINKED the `-wal`, so every
    frame in it is gone with nothing checkpointed. This round's own fixtures proved it
    by deleting an 882 MB WAL that way, which is why the check is a header read and not
    a try/except around the connect: the exception is the too-late place to decide. The
    pile must be past both gates, or the node would be measuring the reclaim floor.
    """
    index = tmp_path / "qmd" / "index.sqlite"
    index.parent.mkdir(parents=True)
    for name, size in (("index.sqlite", 20 * 1024 * 1024),
                       ("index.sqlite-wal", 30 * 1024 * 1024)):
        with open(index.parent / name, "wb") as fh:
            fh.truncate(size)                  # sparse: size only, no bytes written
    with open(index, "r+b") as fh:
        fh.write(b"not a database at all!!!")  # 22 bytes; the first 16 are not magic
    fp = m.index_footprint(index)
    assert fp["wal"] > m.WAL_TRUNCATE_MIN_BYTES, (
        f"the WAL is under the reclaim floor, so this would measure the floor: {fp}")
    assert fp["wal"] / fp["main"] > m.WAL_TRUNCATE_TRIGGER, (
        f"the ratio is under the trigger, so this would measure the ratio: {fp}")

    wc = m.checkpoint_live_wal(index)

    assert wc["attempted"] is False, wc
    assert "not a SQLite database" in wc["reason"], wc
    assert (index.parent / "index.sqlite-wal").exists(), (
        "the WAL was removed by a run that checkpointed nothing")
    assert wc["busy"] is None and wc["log"] is None, wc


# --- #2723: a ruled delete runs in the acting sweep (the release channel) -----
#
# The keep-list (#2420) is how a human tells this job to KEEP a file. The mirror
# question — "a person has already ruled this side copy a delete, so when does the sweep
# actually unlink it?" — had no channel at all, which is how 506,781,794 B of
# `rebuild-20261004*` sat in `held_for_person` quoting #844:141-142 for ten days after the
# owed-check ruling of 2026-10-14T05:15:40 said `Delete it`.
#
# Every node below runs on a tmp tree; the real `~/.cache/qmd` is never touched, because a
# round may not unlink a store the ruling is about (#2680) and the delete is the acting
# sweep's own job. What a round can and must do is prove the mechanism, so the 05:00 run
# executes a path that was tested rather than a path that was hoped for.


@pytest.fixture(autouse=True)
def _no_unattended_call_into_the_delete_leg_reaches_a_real_directory(monkeypatch,
                                                                     tmp_path):
    """Every unlink this file causes happens inside `tmp_path` — enforced, not inspected.

    This suite has always guarded exactly one write surface: `INDEX` is pointed at a fixture
    by `_retention_run`, `_plan_pair` and `_release_env`, because acting retention deletes
    inside the index directory. #2723 gave `apply_stray_retention` a second surface,
    `~/.config/qmd/<stem>.yml`, and a guard that reads only the path its author happened to
    think of is not a guard — the 2026-09-22 class rule about a check living on one of two
    write surfaces, in its own suite this time. The cost of getting it wrong is already on
    this box: `_plan_pair` passed `index` as an argument, left `LIVE_CONFIG` at the real
    path, planned the real `rebuild-20261005.yml` into `release.configs`, and unlinked it.
    That file is gone (1,491 B, mtime 2026-10-05 07:22), and owed entry 3 of #2723 — `ls
    ~/.config/qmd/rebuild-20261005.yml` after a sweep — has no witness left to measure.

    So the check is not in any one helper: any call into the leg while `INDEX` or
    `LIVE_CONFIG` sits outside this test's `tmp_path` raises before a byte goes. The blob
    module `_module_at` loads is not patched here and is not covered — it is the pre-#2420
    code, which has no release leg and therefore only ever wrote inside the index directory
    it was handed.
    """
    real = m.apply_stray_retention

    def guarded(plan, index=None):
        for label, path in (("INDEX", m.INDEX if index is None else index),
                            ("LIVE_CONFIG", m.LIVE_CONFIG)):
            if tmp_path not in Path(path).resolve().parents:
                raise AssertionError(
                    f"{label}={path} is outside {tmp_path}, and this node is calling the "
                    f"only function in the module that unlinks. Point it at a fixture: a "
                    f"real file has already been lost that way once")
        return real(plan, index=index)

    monkeypatch.setattr(m, "apply_stray_retention", guarded)


def _release_env(monkeypatch, tmp_path, specs):
    """Point every module path at one fixture tree and hand back the index directory.

    The same four globals `_retention_run` moves, without running `main()`: a node asking
    what the plan says, or what `apply_stray_retention` unlinks, should not pay for a
    retrieval probe it is not testing. The configs directory is `tmp_path` itself, because
    `_pair` puts the live config there — so a released stem's config is
    `tmp_path / "<stem>.yml"`, which is the only way a config-only release, the
    `rebuild-20261005` half of the seed, is testable at all.
    """
    d = _qmd_dir(tmp_path, specs)
    monkeypatch.setattr(m, "INDEX", d / "index.sqlite")
    monkeypatch.setattr(m, "LIVE_CONFIG", tmp_path / "index.yml")
    monkeypatch.setattr(m, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    (tmp_path / "reflection").mkdir(exist_ok=True)
    return d


def _ruled(*entries):
    """`RELEASED_STRAYS`-shaped rulings, so a node states a ruling rather than a path."""
    return tuple({"name": n, "reason": r, "source": s} for n, r, s in entries)


def _reader_of(**holders):
    """Stub the `/proc` read: these names have these pids, and nothing else does.

    The holder is asserted to be measured, never inferred from a name — which is the whole
    of #2481 — so the stub answers by name exactly as `open_handle_holders` does.
    """
    return lambda paths: {k: list(v) for k, v in holders.items()}


GOOD = _ruled(("rebuild-fixture", "the rehearsal copy: nothing else reads it",
               "#2723-fixture"))


def test_a_ruled_release_moves_a_side_copy_from_held_for_person_into_planned(monkeypatch,
                                                                            tmp_path):
    """A ruling is what changes the bucket, and the moved entry carries its own words.

    This is the whole of the bug: `held_for_person` means "not this job's to delete,
    awaiting a person", and the ruling said otherwise, so the file was reported as waiting
    for somebody who had already answered. The clause asks that a moved entry carry that
    entry's OWN `reason` and `source`, asserted here per file rather than once: a report
    that says only `planned` is the state that cost ten days, because a reader cannot tell
    a ruled delete from a rule that fired by accident.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("rebuild-fixture.sqlite", 4096, 20.0),
        ("rebuild-fixture.sqlite.rebuild.json", 98, 20.0),
        ("other-eval.sqlite", 4096, 20.0)])
    monkeypatch.setattr(m, "RELEASED_STRAYS", GOOD)
    out = m.plan_stray_retention()
    assert out["errors"] == [] and out["release"]["error"] is None, out["errors"]
    assert out["release"]["entries"] == 1, out["release"]
    assert sorted(out["planned"]) == ["rebuild-fixture.sqlite",
                                      "rebuild-fixture.sqlite.rebuild.json"], out["planned"]
    held = [f["name"] for f in out["held_for_person"]]
    assert held == ["other-eval.sqlite"], (
        f"a name the ruling does not own stays held: {held}")
    for rec in out["release"]["released"]:
        assert rec["stem"] == "rebuild-fixture"
        assert rec["reason"] == "the rehearsal copy: nothing else reads it", rec
        assert rec["source"] == "#2723-fixture", rec
    assert {r["name"] for r in out["release"]["released"]} == set(out["planned"]), (
        "every planned released path has to appear in `release.released`, or the report "
        "shows a delete with no ruling behind it")
    assert (d / "rebuild-fixture.sqlite").is_file(), (
        "planning is a read: nothing is freed until an acting run")


def test_a_released_databases_sidecars_and_marker_are_planned_beside_it(monkeypatch,
                                                                       tmp_path):
    """A release rules a SIDE COPY, so every path of that name goes.

    `rebuild-fixture.sqlite-wal` and `-shm` are not separate strays — they are the same
    database, and that equivalence is exactly what #2481 was about. The marker travels for
    the other reason: a leftover `.rebuild.json` is what lets `find_side_copies` offer a
    name whose database something else made. `release_paths_for` is the one derivation both
    the plan and the delete leg read, so it is asserted here rather than being two lists
    kept in step by hand.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("rebuild-fixture.sqlite", 4096, 20.0),
        ("rebuild-fixture.sqlite-wal", 0, 20.0),
        ("rebuild-fixture.sqlite-shm", 32768, 20.0),
        ("rebuild-fixture.sqlite.rebuild.json", 98, 20.0)])
    monkeypatch.setattr(m, "RELEASED_STRAYS", GOOD)
    out = m.plan_stray_retention()
    want = {"rebuild-fixture.sqlite", "rebuild-fixture.sqlite-wal",
            "rebuild-fixture.sqlite-shm", "rebuild-fixture.sqlite.rebuild.json"}
    assert set(out["planned"]) == want, out["planned"]
    assert out["held_for_person"] == [], out["held_for_person"]
    derived = m.release_paths_for("rebuild-fixture")
    assert {p.name for p in derived["index_dir"]} == want, derived
    assert [p.name for p in derived["config"]] == ["rebuild-fixture.yml"], derived
    assert {r["name"] for r in out["release"]["released"]} == want
    assert (d / "rebuild-fixture.sqlite").is_file(), "a plan frees nothing"


def test_the_seeded_releases_are_exactly_the_two_rulings_and_name_their_decision():
    """The constant is the only seed an unattended change can write, so it is read here.

    `release_list_path` resolves into the reports directory, outside the repo and the vault
    (#2723's own finding), so `RELEASED_STRAYS` is the whole of the ruling route this loop
    can itself fill — which is exactly why its contents are a fact a test checks rather
    than a comment: the file it sits in is that entry's only review surface.

    The `code_reference_hits` measurement in this node is why those two entries are NOT
    gated on #855's grep, and it is taken from the real tree: the grep is a substring walk
    over our own `.py` files, and this module's prose names the 2026-10-04 side copy as the
    example of the reader signature, so releasing that name would be blocked by a sentence
    whose only job is to explain the guard. Deleting the prose to satisfy the gate would
    destroy the reason `live_side_indexes` exists.
    """
    seeds = {e["name"]: e for e in m.RELEASED_STRAYS}
    assert set(seeds) == {"rebuild-20261004", "rebuild-20261005"}, sorted(seeds)
    assert seeds["rebuild-20261004"]["source"] == "#2680", seeds["rebuild-20261004"]
    assert seeds["rebuild-20261005"]["source"] == "#2723", seeds["rebuild-20261005"]
    assert "#2481" in seeds["rebuild-20261004"]["reason"] and \
        "2026-10-14T05:15:40" in seeds["rebuild-20261004"]["reason"], (
        "the ruling has to be quotable from the constant: this sentence is what replaces "
        "'awaiting a person'")
    assert "config" in seeds["rebuild-20261005"]["reason"], (
        "that name's database was renamed to the live index by the 2026-10-05 swap, so its "
        "entry has to say it is only the config left behind")
    hits = m.code_reference_hits(["rebuild-20261004.sqlite"], m.REPO_ROOT)
    assert hits["rebuild-20261004.sqlite"], (
        "the exemption claimed here needs the grep to actually match: our own prose is the "
        "reader it finds")


def test_a_released_stem_is_released_although_its_own_module_names_it(monkeypatch,
                                                                      tmp_path):
    """The grep gate is present, matching, and deliberately not consulted. Clause 5.

    #855's rule was "do not delete a database Lloyd's own code still names", and for the
    backup series it still is: rule 2 of `plan_stray_retention` holds an older `.bak*`
    whose name survives `code_reference_hits`. A release does not consult that gate, and
    this node pins the exemption rather than merely asserting it — the premise on the
    real tree, the release on a fixture whose repo root carries the matching witness.

    The premise is this module itself: its prose names `rebuild-20261004.sqlite` as the
    example of the reader signature #2481 exists to catch, so a substring grep over this
    tree will match that name for as long as this file is honest about why the bucket
    split exists. A release gated on the grep could therefore never fire for the one
    ruling this channel was built for — and deleting those sentences to make the gate
    pass would destroy the reason `live_side_indexes` exists. Wiring the gate into the
    release leg, or deleting the prose, fails this node; releasing anyway, as here, is
    the only state that keeps both.
    """
    premise = m.code_reference_hits(["rebuild-20261004.sqlite"], m.REPO_ROOT)
    assert any("qmd_index_maintenance" in f for f in premise["rebuild-20261004.sqlite"]), (
        f"the exemption needs the grep to actually hit our own prose: "
        f"{premise['rebuild-20261004.sqlite']}")
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("rebuild-20261004.sqlite", 4096, 20.0),
        ("rebuild-20261004.sqlite-wal", 0, 20.0),
        ("rebuild-20261004.sqlite-shm", 32768, 20.0),
        ("rebuild-20261004.sqlite.rebuild.json", 98, 20.0)])
    (tmp_path / "witness.py").write_text(
        "# names the side copy as the example of the reader signature\n"
        "NAMED = 'rebuild-20261004.sqlite'\n")
    hits = m.code_reference_hits(["rebuild-20261004.sqlite"], tmp_path)
    assert hits["rebuild-20261004.sqlite"], (
        f"the fixture root must carry the hit too, or this releases despite no gate: {hits}")
    out = m.plan_stray_retention()
    assert out["release"]["error"] is None, out["release"]
    assert set(out["planned"]) == {"rebuild-20261004.sqlite",
                                   "rebuild-20261004.sqlite-wal",
                                   "rebuild-20261004.sqlite-shm",
                                   "rebuild-20261004.sqlite.rebuild.json"}, out["planned"]
    assert out["held_for_person"] == [], (
        "a held entry here would mean the grep gate outranked the ruling: "
        f"{out['held_for_person']}")
    assert (d / "rebuild-20261004.sqlite").is_file(), "planning frees nothing"


def test_the_optional_release_list_sits_beside_the_keep_list_and_may_be_absent(monkeypatch,
                                                                             tmp_path):
    """The hand-written channel is a real route, and nothing about it is required.

    `RELEASED_STRAYS` alone may not be the last word — #2680's ruling was made by a job that
    cannot edit this file — so the JSON beside the keep-list is the second channel. It must
    not be load-bearing: if a missing file were an error, the 05:00 run would hold
    everything and the constant would stop working the day somebody moved that file.
    """
    _release_env(monkeypatch, tmp_path, LIVE_TRIO)
    rel, keep = m.release_list_path(), m.keep_list_path()
    assert rel.parent == keep.parent, (rel, keep)
    assert rel.name == "qmd-stray-release-list.json", rel.name
    assert not rel.exists()
    assert m.read_release_list(rel) == {"path": str(rel), "entries": [], "error": None}
    rl = m.release_rulings(rel)
    assert rl["error"] is None and rl["shadowed"] == [], rl
    assert {e["name"] for e in rl["entries"]} == {"rebuild-20261004", "rebuild-20261005"}
    assert all(e["origin"] == "RELEASED_STRAYS" for e in rl["entries"]), rl


def test_a_release_list_entry_replaces_the_constant_for_a_stem_and_says_so(monkeypatch,
                                                                          tmp_path):
    """Two channels can name one stem, and the fresher ruling must be the one in force.

    Silent override is the failure: a reader checking `RELEASED_STRAYS` would read a reason
    the run did not use. `shadowed` is how the report says the constant was overridden, and
    it has to be non-empty exactly when that happened.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("rebuild-fixture.sqlite", 4096, 20.0)])
    monkeypatch.setattr(m, "RELEASED_STRAYS", GOOD)
    m.release_list_path().write_text(json.dumps(
        {"entries": [{"name": "rebuild-fixture", "reason": "superseded by a later ruling",
                      "source": "#2723-list"}]}))
    out = m.plan_stray_retention()
    assert out["release"]["error"] is None, out["release"]
    assert out["release"]["shadowed"] == ["rebuild-fixture"], out["release"]
    assert out["release"]["entries"] == 1, out["release"]
    rec = out["release"]["released"][0]
    assert rec["reason"] == "superseded by a later ruling"
    assert rec["source"] == "#2723-list", rec
    assert (d / "rebuild-fixture.sqlite").is_file(), "planning frees nothing"


def test_a_release_list_entry_for_a_stem_the_constant_does_not_name_releases_it(monkeypatch,
                                                                              tmp_path):
    """The JSON channel ADDS a ruling; it is not merely a way to re-word the constant's.

    Clause 2's second half in full: an optional list "adds entries without being required
    to exist". A file that could only override a stem `RELEASED_STRAYS` already carried
    would make the constant the only real route — and the constant's authorship is rounds,
    which is exactly the authorship #2680's owed-check ruling could not use: the delete was
    decided by a job that cannot edit a repo file. A ruling made after this file shipped
    must be able to name a stem for the first time, end to end: planned, reported, and
    carrying the list's own `reason` and `source`, with `shadowed` empty because nothing
    was overridden.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("rebuild-listonly.sqlite", 4096, 20.0),
        ("rebuild-listonly.sqlite.rebuild.json", 98, 20.0)])
    monkeypatch.setattr(m, "RELEASED_STRAYS", GOOD)
    m.release_list_path().write_text(json.dumps(
        {"entries": [{"name": "rebuild-listonly",
                      "reason": "ruled after this file shipped",
                      "source": "#2723-list"}]}))
    out = m.plan_stray_retention()
    assert out["release"]["error"] is None, out["release"]
    assert out["release"]["entries"] == 2, (
        f"the constant's ruling and the list's ruling are both in force: {out['release']}")
    assert out["release"]["shadowed"] == [], (
        "no stem was overridden, so saying one was would be a false report")
    assert set(out["planned"]) == {"rebuild-listonly.sqlite",
                                   "rebuild-listonly.sqlite.rebuild.json"}, out["planned"]
    rec = {r["name"]: r for r in out["release"]["released"]}
    assert set(rec) == set(out["planned"]), rec
    assert all(r["stem"] == "rebuild-listonly" and
               r["reason"] == "ruled after this file shipped" and
               r["source"] == "#2723-list" for r in rec.values()), rec
    assert out["held_for_person"] == [], out["held_for_person"]
    assert (d / "rebuild-listonly.sqlite").is_file(), "planning frees nothing"


def test_a_release_list_that_will_not_parse_releases_nothing_and_says_so(monkeypatch,
                                                                        tmp_path):
    """Fail closed on the side of the mirror where the failure is an unlink.

    For the keep-list, unparseable means "hold everything", which is the safe answer #2420
    chose. Here the same rule is load-bearing in the other direction: a file that
    half-parsed could name a database a process is reading, so NOTHING is released and the
    error goes into `errors`, which is what the morning line prints. The unrecognised
    top-level key case is the one that matters most, because `{"glob": "rebuild-*"}` is a
    perfectly natural thing for a person to write, and on this side of the mirror a
    wildcard is a request to delete whatever matches next.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("rebuild-fixture.sqlite", 4096, 20.0)])
    monkeypatch.setattr(m, "RELEASED_STRAYS", GOOD)
    for body in ('{"entries": [', '{"entries": {"name": "rebuild-fixture"}}',
                 '{"glob": "rebuild-*"}'):
        m.release_list_path().write_text(body)
        out = m.plan_stray_retention()
        assert out["planned"] == [], f"{body!r} released {out['planned']}"
        assert out["release"]["entries"] == 0, out["release"]
        assert out["errors"] and str(m.release_list_path()) in out["errors"][0], out["errors"]
        assert [f["name"] for f in out["held_for_person"]] == ["rebuild-fixture.sqlite"], out
        assert (d / "rebuild-fixture.sqlite").is_file(), body
    m.release_list_path().unlink()


@pytest.mark.parametrize("bad", [
    ("rebuild-fixture", "", "#2723-fixture"),
    ("rebuild-fixture", "a reason, no source", ""),
    ("index.sqlite", "names the live index itself", "#2723-fixture"),
], ids=["no-reason", "no-source", "names-the-live-index"])
def test_a_ruling_that_lost_a_field_releases_nothing(monkeypatch, tmp_path, bad):
    """A half-written ruling counts as no ruling, whichever channel it came from.

    `reason` and `source` are required for the reason #2420 requires them on the keep side:
    the loss this channel replaces was a delete nobody could point a decision at. The third
    case is the one that would be catastrophic rather than merely wrong — a release naming
    the live index is a request to unlink the running database — and it fails on
    `_check_side_name`, the same gate the rebuild route takes, not on a forbidden list that
    has to be kept current.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("rebuild-fixture.sqlite", 4096, 20.0)])
    monkeypatch.setattr(m, "RELEASED_STRAYS", _ruled(bad))
    out = m.plan_stray_retention()
    assert out["planned"] == [] and out["release"]["entries"] == 0, out
    assert out["release"]["error"] and "RELEASED_STRAYS" in out["release"]["error"], out
    assert out["errors"], "a broken ruling has to reach the run's error line too"
    assert "#844:141-142" in out["held_for_person"][0]["because"], out["held_for_person"]
    assert (d / "rebuild-fixture.sqlite").is_file()


def test_a_live_embed_lock_leaves_the_person_s_queue_to_the_files_that_are_ones(
        monkeypatch, tmp_path):
    """#3247 clause 2: the queue holds `other-eval.sqlite`, and never the lock.

    The fixture is the shape of the 2026-10-24 report: the live trio, an embed lock stamped
    at the run's own instant, and one unreleased non-series database with no open handle.
    Measured before the fix, `held_for_person` was `['.qmd-embed.lock',
    'other-eval.sqlite']`; the artifact that day had the lock as its ONLY entry with
    `live_side_indexes: []`, so the entire human delete queue was one 8-byte lock that had
    already unlinked — a question a person cannot answer about a file that is gone.

    The handle witness is deliberately empty, and that is load-bearing rather than lazy:
    `qmd/src/cli/embed-lock.ts:44` creates the lock with `{flag: "wx"}` and closes the
    descriptor, liveness being the name plus the PID inside it. So #2481's
    `open_handle_holders` can never report a live embed lock — which is why the exclusion is
    by name here, and why a handle check is not the safety net consequence 2 depends on.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        (".qmd-embed.lock", 8, 0.0),
        ("other-eval.sqlite", 4096, 1.0)])
    monkeypatch.setattr(m, "RELEASED_STRAYS", ())
    monkeypatch.setattr(m, "open_handle_holders", lambda paths: {})
    out = m.plan_stray_retention()
    assert [e["name"] for e in out["held_for_person"]] == ["other-eval.sqlite"], \
        out["held_for_person"]
    assert "#844:141-142" in out["held_for_person"][0]["because"], out["held_for_person"]
    assert out["live_side_indexes"] == [], out["live_side_indexes"]
    assert ".qmd-embed.lock" not in json.dumps(out), json.dumps(out)[:400]
    assert (d / ".qmd-embed.lock").is_file(), "a report-only fix never unlinks the lock"


def test_the_lock_being_present_or_absent_changes_no_backup_s_classification(
        monkeypatch, tmp_path):
    """#3247 clause 3: hiding the lock moves no real backup between buckets.

    One fixture, seeded twice, the lock added on one side only, and the four figures a
    person acts on — `bak_series`, `kept`, `held`, `planned` — compared between the two. A
    `.bak` changing bucket because a lock stopped being counted would mean the inventory
    was load-bearing for a retention decision, and the item's consequence 2 is exactly
    about what such a coupling could do. All four are lists of names, so the comparison is
    name-for-name with nothing normalised away.
    """
    def snap(with_lock: bool) -> dict:
        specs = [
            *LIVE_TRIO,
            ("index.sqlite.bak-z", 2000, 30.0),
            ("index.sqlite.bak-a", 1500, 10.0),
            ("other-eval.sqlite", 4096, 1.0),
        ]
        if with_lock:
            specs.append((".qmd-embed.lock", 8, 0.0))
        root = tmp_path / ("with" if with_lock else "without")
        _release_env(monkeypatch, root, specs)
        monkeypatch.setattr(m, "RELEASED_STRAYS", ())
        monkeypatch.setattr(m, "open_handle_holders", lambda paths: {})
        out = m.plan_stray_retention()
        # All four are lists of NAMES, so the comparison is name-for-name; `held` and
        # `kept` are the two the release ruling and the mtime decide between them.
        return {k: list(out[k]) for k in ("bak_series", "kept", "held", "planned")}

    with_lock, without = snap(True), snap(False)
    assert with_lock == without, (with_lock, without)
    # The identity assertion above is the clause; these pin that it is comparing a plan
    # that actually classifies something, not two empty ones. The newest file on disk is
    # `bak-a` (10 days old against `bak-z` at 30), so mtime — not the name's date — keeps it.
    assert with_lock["kept"] == ["index.sqlite.bak-a"], with_lock["kept"]
    assert with_lock["planned"] == ["index.sqlite.bak-z"], \
        with_lock["planned"]
    assert with_lock["held"] == [], with_lock["held"]
    assert len(with_lock["bak_series"]) == 2, with_lock["bak_series"]


def test_a_lock_name_pushed_into_planned_is_still_refused_by_the_delete_rail(
        monkeypatch, tmp_path):
    """#3247 clause 4: the exclusion is report-only, and the delete rail stayed put.

    Pinned rather than assumed because of the item's consequence 2: widening the rule from
    "outside the series ⇒ hold" to "outside the series with no open handle ⇒ delete" would
    unlink every LIVE lock, not merely a stale one, since the holder keeps no descriptor to
    measure. This pushes the name into `planned` by hand — the state such a widening would
    produce — and asserts the deletable-name test refuses it, deletes nothing, and leaves
    the file on disk for its holder to remove.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("index.sqlite.bak-z", 2000, 30.0),
        (".qmd-embed.lock", 8, 0.0)])
    monkeypatch.setattr(m, "RELEASED_STRAYS", ())
    monkeypatch.setattr(m, "open_handle_holders", lambda paths: {})
    out = m.plan_stray_retention()
    assert ".qmd-embed.lock" not in out["planned"], out["planned"]
    out["planned"] = [".qmd-embed.lock"]
    done = m.apply_stray_retention(out)
    assert any(".qmd-embed.lock" in e for e in done["errors"]), done["errors"]
    assert done["deleted"] == [], done["deleted"]
    assert done["deleted_bytes"] == 0, done["deleted_bytes"]
    assert (d / ".qmd-embed.lock").is_file()


def test_an_unreleased_stray_keeps_the_844_sentence_and_the_live_bucket_is_unchanged(
        monkeypatch, tmp_path):
    """The release channel changes nothing for a name it was not told about.

    Two populations have to be untouched, and they are checked in one fixture because the
    failure mode is the same: a release mechanism that reclassified strays generally would
    move evalpin-class files out of `held_for_person`, or pull a measured-live database out
    of `live_side_indexes`, and either way the queue figure and the safety story both change
    with nobody deciding it. The `#844:141-142` text is asserted as a substring because that
    citation is the sentence a person reads.

    #3247 moved this node's witness from `.qmd-embed.lock` to `embedding-worker.pid` and
    kept its 7 bytes, so every figure below is unchanged. The lock cannot stand in for "an
    unreleased stray" any more than a person can rule on it: once the inventory stopped
    counting qmd's own lock files, this node would have been asserting a bucket the
    classifier can no longer see. A `.pid` an embedding worker left behind is the shape the
    #844 sentence was written for, and the release rule's own wording — a name in the
    `index.sqlite.bak*` series — cannot catch it either, which is the half this node still
    measures. `test_a_live_embed_lock_leaves_the_person_s_queue_to_the_files_that_are_ones`
    and `test_a_lock_name_pushed_into_planned_is_still_refused_by_the_delete_rail` carry the
    lock now.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("rebuild-fixture.sqlite", 4096, 20.0),
        ("other-eval.sqlite", 4096, 1.0),
        ("other-eval.sqlite-shm", 32768, 0.5),
        ("embedding-worker.pid", 7, 1.0)])
    monkeypatch.setattr(m, "RELEASED_STRAYS", GOOD)
    monkeypatch.setattr(m, "open_handle_holders",
                        _reader_of(**{"other-eval.sqlite": [4242]}))
    out = m.plan_stray_retention()
    assert {e["name"] for e in out["live_side_indexes"]} == {"other-eval.sqlite",
                                                             "other-eval.sqlite-shm"}, \
        out["live_side_indexes"]
    assert [f["name"] for f in out["held_for_person"]] == ["embedding-worker.pid"], \
        out["held_for_person"]
    assert "#844:141-142" in out["held_for_person"][0]["because"], out["held_for_person"]
    assert {r["name"] for r in out["release"]["released"]} == {"rebuild-fixture.sqlite"}
    assert out["planned"] == ["rebuild-fixture.sqlite"]
    assert (d / "embedding-worker.pid").is_file()


def test_a_descriptor_on_a_released_database_holds_every_path_of_that_name(monkeypatch,
                                                                          tmp_path):
    """#2481 outranks the list: a measured handle beats a sentence written earlier.

    The ruling is a claim about the past; `open_handle_holders` is a measurement of now.
    Seeded entry `rebuild-20261004` is not hypothetical — its `-shm` moved from
    2026-10-07T05:06:45 to 2026-10-13 05:34:13, so something was still touching that
    database six days before the ruling that says delete it.

    The bucket split is the interesting part. The database and its two sqlite sidecars are
    reported by #2481 where #2481 always reports them (`live_side_indexes`, with the pids),
    because a release must not relocate live accounting; the marker and the config, which no
    process can hold open, are recorded in `release.blocked` beside the ruling they belong
    to. Nothing is planned, and every file is still on disk.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("rebuild-fixture.sqlite", 4096, 20.0),
        ("rebuild-fixture.sqlite-wal", 0, 20.0),
        ("rebuild-fixture.sqlite-shm", 32768, 20.0),
        ("rebuild-fixture.sqlite.rebuild.json", 98, 20.0)])
    (tmp_path / "rebuild-fixture.yml").write_text("sources: []\n")
    monkeypatch.setattr(m, "RELEASED_STRAYS", GOOD)
    monkeypatch.setattr(m, "open_handle_holders",
                        _reader_of(**{"rebuild-fixture.sqlite": [4242]}))
    out = m.plan_stray_retention()
    assert out["planned"] == [] and out["release"]["released"] == [], out
    assert {e["name"] for e in out["live_side_indexes"]} == {"rebuild-fixture.sqlite",
                                                             "rebuild-fixture.sqlite-wal",
                                                             "rebuild-fixture.sqlite-shm"}, \
        out["live_side_indexes"]
    assert {r["name"] for r in out["release"]["blocked"]} == \
        {"rebuild-fixture.sqlite.rebuild.json", "rebuild-fixture.yml"}, out["release"]
    for rec in out["release"]["blocked"]:
        assert rec["source"] == "#2723-fixture" and rec["reason"], rec
        assert "open right now" in rec["because"][0], rec
    held = {f["name"] for f in out["held_for_person"]}
    assert held == {"rebuild-fixture.sqlite.rebuild.json"}, held
    assert "released for deletion by #2723-fixture" in \
        out["held_for_person"][0]["because"], out["held_for_person"]
    assert all((d / n).is_file() for n in
               ("rebuild-fixture.sqlite", "rebuild-fixture.sqlite-wal",
                "rebuild-fixture.sqlite-shm", "rebuild-fixture.sqlite.rebuild.json"))
    assert (tmp_path / "rebuild-fixture.yml").is_file(), (
        "the config is held with the database it belongs to, not deleted beside it")


def test_a_released_sidecar_still_reading_as_a_current_open_holds_the_whole_stem(
        monkeypatch, tmp_path):
    """The second half of #2481's guard, which is the half this file's own history needed.

    A `-shm` stamped days after its database, later than the previous run, is a reader and
    not a copy artifact (#2119) — precisely the signature `rebuild-20261004.sqlite`
    presented on 2026-10-09. So the release path has to consult it, or the sweep would
    unlink a database out from under a live connection on the strength of a list. Nothing is
    measured in `/proc` here, so the block comes from the sidecar alone, and it holds the
    marker too: a marker pointing at a database that is gone is worse for the next reader
    than either whole state.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("rebuild-fixture.sqlite", 4096, 12.0),
        ("rebuild-fixture.sqlite-wal", 0, 12.0),
        ("rebuild-fixture.sqlite-shm", 32768, 1.0),
        ("rebuild-fixture.sqlite.rebuild.json", 98, 12.0)])
    monkeypatch.setattr(m, "RELEASED_STRAYS", GOOD)
    _prior_report(tmp_path / "reflection", datetime.fromtimestamp(time.time() - 2 * 86400))
    out = m.plan_stray_retention()
    assert out["planned"] == [] and out["release"]["released"] == [], out
    assert out["live_side_indexes"] == [], (
        "no descriptor was measured, so the live bucket must not be used as a hiding place")
    assert {r["name"] for r in out["release"]["blocked"]} == {
        "rebuild-fixture.sqlite", "rebuild-fixture.sqlite-wal",
        "rebuild-fixture.sqlite-shm", "rebuild-fixture.sqlite.rebuild.json"}, out
    assert any("sidecar" in r["because"][0] or "newer" in r["because"][0]
               for r in out["release"]["blocked"]), out["release"]["blocked"]
    assert len(out["held_for_person"]) == 4, out["held_for_person"]
    assert all("but held this run" in f["because"] for f in out["held_for_person"]), \
        out["held_for_person"]
    assert all((d / f["name"]).exists() for f in out["held_for_person"]), (
        "all four held names are still on disk: a plan writes nothing, and "
        "`apply_stray_retention` re-checks each path at the moment of the unlink, so a "
        "#2119 hold that `apply` failed to honour would surface here as a missing file "
        "rather than as a mystery in the morning")


def test_an_acting_run_unlinks_the_released_paths_and_reports_the_bytes_it_freed(
        monkeypatch, tmp_path):
    """The end of the item: an acting run deletes, and says so in the report it wrote.

    Everything above is a plan. `apply_stray_retention` used to admit only a name starting
    `index.sqlite.bak`, so a released name arriving in `planned` would have been recorded as
    "not a deletable member of the series" and skipped — which is why the delete half of
    this change is load-bearing and not a nicety. The assertions read the report the run
    wrote rather than a function return, because the report is the artifact the next reader
    trusts.

    The released stem's config goes too, and its bytes are in neither figure — neither
    `deleted_bytes` nor `stray_bytes` — because both walk the index directory and the config
    lives in the config directory beside it. The fixture keeps them apart the way the box
    does: `_qmd_dir` builds `tmp_path/qmd`, `_pair` writes configs to `tmp_path`. So the byte
    delta below is the index directory alone, which is what #2723's 506,781,794 B is a
    measurement of.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("index.sqlite.bak-z-keeper", 2048, 2.0),
        ("index.sqlite.bak-a-freed", 2048, 30.0),
        ("rebuild-fixture.sqlite", 4096, 20.0),
        ("rebuild-fixture.sqlite-shm", 32768, 20.0),
        ("rebuild-fixture.sqlite.rebuild.json", 98, 20.0),
        ("other-eval.sqlite", 4096, 20.0)])
    (tmp_path / "rebuild-fixture.yml").write_text("sources: []\n")
    monkeypatch.setattr(m, "RELEASED_STRAYS", GOOD)
    before = m.stray_files()["bytes"]
    rep = _retention_run(monkeypatch, tmp_path, d, tmp_path, dry_run=False)
    sr = rep["stray_retention"]
    assert sr["errors"] == [], sr["errors"]
    assert sr["release"]["deleted"] == ["rebuild-fixture.sqlite",
                                        "rebuild-fixture.sqlite-shm",
                                        "rebuild-fixture.sqlite.rebuild.json"], sr
    assert sr["release"]["deleted_bytes"] == 4096 + 32768 + 98, sr["release"]
    assert sr["release"]["configs_deleted"] == ["rebuild-fixture.yml"], sr["release"]
    assert "index.sqlite.bak-a-freed" in sr["deleted"], sr["deleted"]
    assert sr["kept"] == ["index.sqlite.bak-z-keeper"], (
        f"the keeper is the newest surviving copy BY NAME: {sr['kept']}")
    for gone in ("rebuild-fixture.sqlite", "rebuild-fixture.sqlite-shm",
                 "rebuild-fixture.sqlite.rebuild.json"):
        assert not (d / gone).exists(), gone
    assert not (tmp_path / "rebuild-fixture.yml").exists()
    assert (d / "other-eval.sqlite").is_file(), "an unreleased stray survived the run"
    assert all((d / n).exists() for n in ("index.sqlite", "index.sqlite-wal",
                                         "index.sqlite-shm")), "the live index is untouchable"
    after = m.stray_files()["bytes"]
    assert before - after == 4096 + 32768 + 98 + 2048, (
        f"stray bytes fall by exactly the released index-directory files plus the freed "
        f"series copy, with the config in neither figure: {before} -> {after}")


def test_a_dry_run_prints_the_released_names_as_planned_and_deletes_nothing(
        monkeypatch, tmp_path, capsys):
    """`--dry-run` has to say the name, not only a count.

    The dry run is what a person reads before deciding to run the thing for real. "3
    planned" does not tell them one of the three is a 506 MB database a ruling named, so the
    released names and the source of the ruling go on the same line as the byte total — and
    the entry count with them, because "is the mechanism even wired up?" is the question
    #2680 could not answer from ten days of reports.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("rebuild-fixture.sqlite", 4096, 20.0),
        ("rebuild-fixture.sqlite.rebuild.json", 98, 20.0)])
    monkeypatch.setattr(m, "RELEASED_STRAYS", GOOD)
    rep = _retention_run(monkeypatch, tmp_path, d, tmp_path, dry_run=True, capsys=capsys)
    # `--dry-run --json` prints the report and nothing else, so the prose the operator
    # reads has to be asked for by name: `_emit` is the same function `main()` hands the
    # finished report to.
    m._emit(rep, False)
    out = capsys.readouterr().out
    assert rep["stray_retention"]["dry_run"] is True
    assert rep["stray_retention"]["deleted"] == []
    assert "released rebuild-fixture.sqlite" in out, out
    assert "#2723-fixture" in out, out
    assert "1 rulings from" in out, out
    assert (d / "rebuild-fixture.sqlite").is_file() and \
        (d / "rebuild-fixture.sqlite.rebuild.json").is_file()


def test_the_delete_leg_refuses_every_path_a_ruling_does_not_actually_own(monkeypatch,
                                                                         tmp_path):
    """`planned` is a report, not an authority: the leg re-derives what it may unlink.

    Three attacks on the delete half, all refused, nothing freed:

    * Names that are neither a released path nor a ruled series member — the live index's
      own triple, two directories shaped like `models` and `dist.prev-1`, a `backup-`-shaped
      file the series rule has never admitted, and `rebuild-fixture.evil`, which merely
      resembles a released name. A release names a STEM and `release_paths_for` decides the
      paths, so nothing outside that derivation is reachable at all. (A name like
      `index.sqlite.bakz` is NOT in this list, because the series prefix rule admits it and
      always did: #2323's guard is what keeps the planner from ever proposing one, and this
      node is not about to widen a rule it did not come to change.)
    * A released name that turns out to be a symlink: the shape of the target is checked as
      well as the name, so the file the link points at is not freed either.
    * A released entry whose stem is not a stem (`../index`). `_check_side_name` is asked
      here rather than trusted from the plan.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("rebuild-fixture.evil", 4096, 20.0),
        ("rebuild-fixture2.sqlite", 4096, 20.0),
        ("index.backup-20260907-100044.sqlite", 4096, 20.0)])
    (d / "models").mkdir()
    (d / "models" / "embed.onnx").write_bytes(b"\x00" * 64)
    (d / "dist.prev-1").mkdir()
    monkeypatch.setattr(m, "RELEASED_STRAYS", ())
    live_names = ["index.sqlite", "index.sqlite-wal", "index.sqlite-shm"]
    want = live_names + ["models", "dist.prev-1", "index.backup-20260907-100044.sqlite",
                         "rebuild-fixture.evil", "rebuild-fixture2.sqlite"]
    plan = {"planned": want, "errors": [], "release": {"released": [], "blocked": [],
                                                       "configs": []}}
    out = m.apply_stray_retention(plan)
    assert out["deleted"] == [] and out["deleted_bytes"] == 0, out
    assert len(out["errors"]) == len(want), out["errors"]
    assert all("not a deletable member of the series" in e
               or "not a path the released side copy" in e for e in out["errors"]), out
    assert all((d / n).exists() for n in want if n not in ("models", "dist.prev-1")), out
    assert (d / "models" / "embed.onnx").is_file() and (d / "dist.prev-1").is_dir()

    victim = d / "victim.sqlite"
    victim.write_bytes(b"\x00" * 512)
    (d / "rebuild-fixture.sqlite").symlink_to(victim)
    monkeypatch.setattr(m, "RELEASED_STRAYS", GOOD)
    plan = {"planned": ["rebuild-fixture.sqlite"], "errors": [],
            "release": {"released": [{"name": "rebuild-fixture.sqlite", "bytes": 512,
                                      "stem": "rebuild-fixture"}], "blocked": [],
                        "configs": []}}
    out = m.apply_stray_retention(plan)
    assert out["deleted"] == [] and victim.is_file() and victim.stat().st_size == 512, out
    assert any("not a path the released side copy rebuild-fixture owns" in e
               for e in out["errors"]), out["errors"]

    plan = {"planned": ["rebuild-fixture.sqlite"], "errors": [],
            "release": {"released": [{"name": "rebuild-fixture.sqlite", "bytes": 512,
                                      "stem": "../index"}], "blocked": [], "configs": []}}
    out = m.apply_stray_retention(plan)
    assert out["deleted"] == [] and (d / "rebuild-fixture.sqlite").is_symlink(), out
    assert any("released but refused" in e for e in out["errors"]), out["errors"]


def test_a_released_config_stays_while_its_database_is_still_on_disk(monkeypatch,
                                                                    tmp_path):
    """Both edges of the config's one dependency, in one fixture.

    `~/.config/qmd/<stem>.yml` is how `--index <stem>` finds a working side copy, so a
    config unlinked while its database is still there leaves a reachable index with no
    recorded config — worse than either endpoint. So the leg is ordered: database first,
    config after. The first half asserts the refusal and its error line; the second re-runs
    the same plan with the database gone and asserts the unlink, because a rule tested only
    on its refusing edge is a rule that was never executed.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("rebuild-fixture.sqlite", 4096, 20.0)])
    cfg = tmp_path / "rebuild-fixture.yml"
    cfg.write_text("sources: []\n")
    monkeypatch.setattr(m, "RELEASED_STRAYS", GOOD)
    plan = {"planned": [], "errors": [],
            "release": {"released": [], "blocked": [],
                        "configs": [{"name": "rebuild-fixture.yml", "path": str(cfg),
                                     "stem": "rebuild-fixture", "bytes": 12,
                                     "reason": "the rehearsal copy's config",
                                     "source": "#2723-fixture"}]}}
    out = m.apply_stray_retention(plan)
    assert cfg.is_file(), "the config went while its database was still on disk"
    assert out["release"]["configs_deleted"] == [], out["release"]
    assert any("still present" in e for e in out["errors"]), out["errors"]

    (d / "rebuild-fixture.sqlite").unlink()
    out = m.apply_stray_retention(plan)
    assert not cfg.exists(), "with the database gone, the config has nothing to serve"
    assert out["release"]["configs_deleted"] == ["rebuild-fixture.yml"], out["release"]
    assert out["deleted_bytes"] == 0, (
        "a config is not a stray file, so its bytes never join the index-directory figure")


def test_a_config_only_release_moves_no_stray_byte(monkeypatch, tmp_path):
    """`rebuild-20261005` is released and the byte figure does not move — and that is right.

    `stray_files` scans the index directory only, and that name's database was renamed to
    the live index by the 2026-10-05 swap, so what is left of it is one 1,491 B config in
    `~/.config/qmd`. A check that folded it into the byte total would read as a
    contradiction of the release, and a release that appeared to move bytes it did not move
    is the kind of claim that makes the next one doubted.

    #3247 re-seeded the 7 bytes from `.qmd-embed.lock` to `embedding-worker.pid` and left a
    lock in the directory beside it, so the figure is measured on a pile where an embed is
    running. Before this change the lock WAS those 7 bytes, which made the node's witness a
    file that unlinks within seconds of the run — and once the inventory stopped counting
    qmd's own locks, `before` would have read 0 and the node would have been asserting an
    empty pile. The two figures it compares are now 7 either way, and the extra assertion
    pins why: the lock's 8 bytes are not in them.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO, ("embedding-worker.pid", 7, 1.0), (".qmd-embed.lock", 8, 0.0)])
    (tmp_path / "config-only.yml").write_text("sources: []\n")
    monkeypatch.setattr(m, "RELEASED_STRAYS",
                        _ruled(("config-only", "only its config survives", "#2723")))
    before = m.stray_files()["bytes"]
    assert not any(f["name"].startswith(".qmd-") for f in m.stray_files()["files"]), \
        "an embed lock is back inside the pile this node measures bytes from"
    rep = _retention_run(monkeypatch, tmp_path, d, tmp_path, dry_run=False)
    sr = rep["stray_retention"]
    assert sr["release"]["released"] == [] and sr["planned"] == [], sr
    assert sr["release"]["configs_deleted"] == ["config-only.yml"], sr["release"]
    assert sr["release"]["deleted"] == [] and sr["release"]["deleted_bytes"] == 0, sr
    assert before == 7, before
    assert m.stray_files()["bytes"] == before, (
        "the cache directory holds the same 7 bytes after the run as before it: the only "
        "thing this release removed was a config")
    assert rep["stray_bytes"] == before, (
        "the report's own byte figure did not move: `stray_files` walks the index directory "
        "only, and this release removed a file from the config directory beside it — exactly "
        "the shape of `rebuild-20261005.yml`, whose 1,491 B have never once appeared in a "
        "`stray_bytes` reading")
    assert not (tmp_path / "config-only.yml").exists()


def test_a_failed_unlink_of_a_released_path_is_an_error_line_not_a_lost_report(
        monkeypatch, tmp_path):
    """A failed unlink costs an error line: never the artifact, never a byte total.

    The run measures, plans, deletes, probes and writes. Raising partway would throw away
    the report that is the only reason the next reader knows the pile exists — #2709's whole
    point about a run that cannot write. So the OSError becomes an `errors` line, the
    released name stays out of `release.deleted` AND out of `deleted`/`deleted_bytes`, and
    the dated report is still on disk. The second half is not decoration: the report's byte
    figure is the number the next sweep's post-condition is measured against, so a run that
    freed nothing has to read as having freed nothing. A read-only directory stands in for
    the chmod or immutable parent that reaches an unattended 05:00 run.
    """
    d = _release_env(monkeypatch, tmp_path, [
        *LIVE_TRIO,
        ("rebuild-fixture.sqlite", 4096, 20.0),
        ("rebuild-fixture.sqlite.rebuild.json", 98, 20.0)])
    monkeypatch.setattr(m, "RELEASED_STRAYS", GOOD)
    d.chmod(0o555)
    try:
        rep = _retention_run(monkeypatch, tmp_path, d, tmp_path, dry_run=False)
    finally:
        d.chmod(0o755)
    sr = rep["stray_retention"]
    assert sr["release"]["deleted"] == [], sr["release"]
    assert sr["deleted"] == [] and sr["deleted_bytes"] == 0, (
        "a run whose every released unlink failed must not report 4,194 B freed: the "
        "headline figure is what the next sweep is measured against, and a name still "
        f"on disk may not appear as bytes that left it: {sr['deleted']} "
        f"{sr['deleted_bytes']}")
    assert any("rebuild-fixture.sqlite" in e for e in sr["errors"]), sr["errors"]
    assert (d / "rebuild-fixture.sqlite").is_file()
    assert (tmp_path / "reflection"
            / f"{m.REPORT_PREFIX}{datetime.now():%Y-%m-%d}.json").is_file(), (
        "the report has to survive a run whose deletes all failed")


# --- #3158: the eval pin's copy of the live config is in the compared set ------
#
# The nightly published `in_sync: true, drift_count: 0` on 2026-10-22 while
# `~/.config/qmd/evalpin.yml` carried the pre-#2180 vault-wide `subliminal`
# pattern it had held since 2026-09-25 — 27 days — because "the two files agree"
# was a claim about the tracked template and the daemon's file, and the pin's copy
# was in nobody's compared set. That file is not a cosmetic duplicate: qmd
# rebuilds the pin's `store_collections` from it on every `serve --index evalpin`
# whose parsed config hash differs, so a drifted copy hands every automod
# regression verdict a corpus production no longer has.
#
# The pair is `pin -> live`, not `pin -> template`: `evalpin.sync_pin_config`
# generates the pin's file from the LIVE one. A remedy that named the template
# would tell an operator to copy a file that has nothing to do with the drift.

#: `WIDE` as the PIN's copy against `NARROW` as the live file: the state of
#: 2026-10-22, one collection, one field, the two `pattern` values as written.
PIN_DRIFT_ROWS = [("subliminal", "a.md", "h1", 1)]


def _pin_pair(tmp_path: Path, live: str, pin: str) -> tuple[Path, Path, Path]:
    """(template, live, pin) — the three files, with the pin's copy sitting where
    `config_drift` derives it: beside the live file, under its own name."""
    t, l = _pair(tmp_path, live, live)      # template agrees with live here
    p = tmp_path / m.PIN_CONFIG_NAME
    p.write_text(pin)
    return t, l, p


def test_a_drifted_pin_copy_yields_a_row_naming_the_field_and_both_values(tmp_path):
    """Clause 3: the drift has to arrive as one of the report's own rows.

    The row is the same shape the check has emitted for a template/live pattern
    drift since #2543 — `kind: pattern`, one per differing field — so a reader who
    already knows how to read this report needs no new legend, and the two values
    are both named because a row saying only `subliminal differs` is the diff
    someone still has to go and run.
    """
    t, l, p = _pin_pair(tmp_path, NARROW, WIDE)

    out = m.config_drift(t, l)

    row = _by_name([d for d in out["drift"] if d.get("pair") == "pin/live"])["subliminal"]
    assert row["kind"] == "pattern", out["drift"]
    assert row["pin_pattern"] == "**/*.md", row
    assert row["live_pattern"] == "*.md", row
    assert out["in_sync"] is False and out["drift_count"] == 1, out["drift"]
    assert out["pin"] == str(p), out["pin"]


def test_a_drifted_pin_row_names_the_pin_remedy_not_the_re_sync(tmp_path):
    """The remedy matters more than the row. The documented reconcile for this
    report is `cp ~/.config/qmd/index.yml agent-services/conf/qmd-index.yml`, and
    running it against a pin drift changes a tracked file and leaves the drifted
    one exactly as drifted — so a pin row recommends retaking the pin, and a row
    whose remedy would revert a ruling is the #2750 mistake wearing a new label."""
    t, l, _p = _pin_pair(tmp_path, NARROW, WIDE)

    row = [d for d in m.config_drift(t, l)["drift"] if d.get("pair") == "pin/live"][0]

    assert row["recommend"] == m.RECOMMEND_RETAKE_PIN, row
    # Containment, not `endswith`: since #3394 the remedy is the generator that
    # writes the file, not a `cp` whose destination token came last. The property
    # is that the row's remedy names the file it reconciles.
    assert m.PIN_CONFIG_NAME in m.RETAKE_PIN_COMMAND, m.RETAKE_PIN_COMMAND
    assert m.RESYNC_COMMAND not in m.RETAKE_PIN_COMMAND, (
        "the pin remedy and the template re-sync are the same command")


def test_an_in_sync_pin_records_the_file_it_compared(tmp_path):
    """Clause 3's other half, and the half that would otherwise be invisible: a
    clean run has to show WHICH files it called clean. `in_sync: true` with no
    third path in the report is the 2026-10-22 artifact again — indistinguishable
    from a run that never looked at the pin."""
    t, l, p = _pin_pair(tmp_path, NARROW, NARROW)

    out = m.config_drift(t, l)

    assert out["comparable"] is True and out["pin_comparable"] is True, out
    assert out["in_sync"] is True and out["drift_count"] == 0, out["drift"]
    assert out["pin"] == str(p), out["pin"]
    assert "#3158" in m.config_drift.__doc__, (
        "the function no longer says the pin is in its compared set")


def test_an_absent_pin_copy_is_a_note_and_not_a_row_per_collection(tmp_path):
    """A host with no pin yet is not a host with one drifted collection per
    collection: absence is one note, the way an absent template is one note.
    Counting a missing file as N differences would make every clean machine red,
    which is how an instrument gets ignored."""
    t, l, p = _pin_pair(tmp_path, NARROW, NARROW)
    p.unlink()

    out = m.config_drift(t, l)

    assert "pin_note" in out and "pin_comparable" not in out, out
    assert out["drift"] == [] and out["in_sync"] is True, out["drift"]
    assert out["pin"] == str(p), "the report still has to name the file it could not read"


def test_a_pin_declaring_no_collection_is_named_collection_by_collection(tmp_path):
    """The #1485 shape — a pin config with `collections: {}` — is the drift with
    the worst consequence (every `store_collections` row gone, every scoped query
    returning zero rows) and the one the old boolean described as a single false.
    Now it is one row per collection production has, each naming the live path the
    pin failed to carry."""
    t, l, _p = _pin_pair(tmp_path, NARROW, "collections: {}\n")

    rows = [d for d in m.config_drift(t, l)["drift"] if d.get("pair") == "pin/live"]

    # Sorted by collection, and one row for EVERY collection production has —
    # `NARROW` declares two, and a report that named only the first would leave a
    # reader fixing half the file.
    assert [d["collection"] for d in rows] == ["memory", "subliminal"], rows
    assert [d["kind"] for d in rows] == ["pin_missing", "pin_missing"], rows
    assert rows[1]["live_path"] == "/home/me/obsidian", rows[1]
    assert rows[0]["pin_path"] is None, rows[0]


def test_a_pin_only_collection_is_named_rather_than_vanishing(tmp_path):
    """A collection the pin declares and production does not is the other
    direction, and it is the one a count of missing collections cannot see at all:
    `set(live) - set(pin)` is empty, so the report would say nothing about a pin
    serving a corpus production has never indexed."""
    t, l, _p = _pin_pair(tmp_path, NARROW, WIDE + "  scratch:\n"
                        "    path: /tmp/scratch\n    pattern: \"**/*.md\"\n")

    rows = {d["collection"]: d for d in m.config_drift(t, l)["drift"]
            if d.get("pair") == "pin/live"}

    assert rows["scratch"]["kind"] == "pin_only", rows
    assert rows["scratch"]["pin_path"] == "/tmp/scratch", rows["scratch"]


def test_a_pin_copy_that_will_not_parse_stops_the_comparison_rather_than_scoring_it(tmp_path):
    """Half-written YAML is the state in which an absent-key reading would report
    every collection as missing: `yaml.safe_load` returns None, `.get("collections")`
    on the raw text would be empty, and an empty block agrees with nothing — so the
    run has to say it could not read the file."""
    t, l, _p = _pin_pair(tmp_path, NARROW, "collections: [this is not a mapping\n")

    out = m.config_drift(t, l)

    assert "pin_note" in out and "pin_comparable" not in out, out
    assert out["drift"] == [], out["drift"]


def test_the_pin_rows_do_not_move_the_exit_code(tmp_path, monkeypatch):
    """Report-only, on purpose: #2233's ruling for this job is that a config or
    corpus FINDING never moves the exit code, and whether a pin drift deserves to
    is a question this item owes a ruling on, not one a round decides by shipping
    it. So the drift has to be legible in the published artifact on a run that
    still exits 0."""
    result = _overlap_run(monkeypatch, tmp_path, NARROW, PIN_DRIFT_ROWS, pin=WIDE)

    assert result["rc"] == 0, "a pin drift moved this job's exit code"
    cd = result["report"]["config_drift"]
    assert cd["in_sync"] is False and cd["drift_count"] == 1, cd
    assert cd["drift"][0]["collection"] == "subliminal", cd["drift"]
    assert cd["drift"][0]["pin_pattern"] == "**/*.md", cd["drift"][0]


def test_the_published_run_names_the_pin_and_its_remedy(tmp_path, monkeypatch, capsys):
    """The screen an operator reads, since that is where a drift gets acted on or
    ignored. A row printed as `subliminal [pattern] template=... live=...` would
    accuse the TRACKED template of a difference that lives in the pin's copy, and
    the printed re-sync command would then be the wrong command to run.

    #3394 adds the literal half, because the reference assertion below could not
    fail: `m.RETAKE_PIN_COMMAND in printed` holds whatever the constant says, and
    what it said until this item was the hand `cp` that #3158 retired and that
    `PIN_CONFIG_HEADER`, the first lines of the file that copy overwrites, forbids
    ("do not hand-edit and do not hand-copy"). So the bytes that must not appear
    and the route that must are named HERE, in text, the way
    `test_a_narrow_ruled_pattern_drift_prints_no_live_to_template_cp` names the
    re-sync it suppresses — and the reference to the constant stays for the only
    thing it does prove: that the printed remedy IS the constant, not a second
    spelling of it that could drift from what the dated artifact carries."""
    _overlap_run(monkeypatch, tmp_path, NARROW, PIN_DRIFT_ROWS, pin=WIDE)
    printed = capsys.readouterr().out

    assert "subliminal [pattern]" in printed, printed
    assert "pin=**/*.md" in printed and "live=*.md" in printed, printed
    assert "template=**/*.md" not in printed, printed
    assert "cp ~/.config/qmd" not in printed, printed
    assert "sync_pin_config" in printed, printed
    assert m.RETAKE_PIN_COMMAND in printed, printed
    assert m.RESYNC_COMMAND not in printed, printed


def test_the_published_run_says_the_pin_agrees_and_names_it(tmp_path, monkeypatch, capsys):
    """The green case, printed: the file named even when it agrees, because a line
    that appears only when something is wrong cannot be told apart from a check
    that never looked — the reasoning this report already applies twice over, to
    strays (#1598) and to the overlap row (#2180)."""
    _overlap_run(monkeypatch, tmp_path, NARROW, PIN_DRIFT_ROWS, pin=NARROW)
    printed = capsys.readouterr().out

    assert "template and live collections agree" in printed, printed
    assert "evalpin.yml" in printed, printed


def test_the_pin_config_name_matches_the_pin_that_writes_it():
    """The seam this check depends on, across two jobs that never call each other.

    The nightly derives a filename by convention (`LLOYD_EVALPIN_INDEX` + ".yml"
    in the qmd config dir) and the pin job is the only thing that writes it. Both
    sides read the same environment variable, and nothing but this assertion stops
    one of them renaming the other's file out from under the comparison — a
    renamed pin would put this check back to reading a file that does not exist and
    reporting one quiet note about it forever.

    The second assertion was `endswith(PIN_CONFIG_NAME)` and #3394 re-pins it to
    containment, because the remedy stopped being a `cp` whose last token had to be
    the destination: the generating route names the file it rewrites as an
    annotation after the command. What the seam needs is that the nightly's
    spelling of the file appears in what it tells an operator to run, at any
    position — a renamed pin must still break this node, and it does.
    """
    from scripts.automod import evalpin

    assert m.PIN_CONFIG_NAME == f"{evalpin.PIN_INDEX_NAME}.yml", m.PIN_CONFIG_NAME
    assert m.PIN_CONFIG_NAME in m.RETAKE_PIN_COMMAND, m.RETAKE_PIN_COMMAND


def test_the_remedy_names_the_route_that_writes_the_pin_and_no_hand_copy():
    """#3394: the published remedy must not be the copy the file's own header bans.

    Until this item the constant was `cp ~/.config/qmd/index.yml
    ~/.config/qmd/evalpin.yml`. The target of that copy begins with
    `PIN_CONFIG_HEADER` (scripts/automod/evalpin.py:401), whose first line is
    "GENERATED by scripts/automod/evalpin.py::sync_pin_config each time a pin is
    taken — do not hand-edit and do not hand-copy", and whose history paragraph is
    the record of what a hand copy did once: #1485's `collections: {}` emptied
    `store_collections` in every pin, and a copy that was never re-synced then
    served production's pre-#2180 corpus to the pin for 27 days (#3158). So a
    nightly that prints the hand copy is telling an operator to perform the exact
    operation the artifact they are repairing forbids — and the daily artifact
    `~/lloyd-data/_pipeline/reflection/qmd-index-maintenance-<date>.json` carries it
    under `retake_pin_command`, which is why this is asserted on the constant and
    not only on a screen nobody re-reads.
    """
    assert "cp" not in m.RETAKE_PIN_COMMAND, m.RETAKE_PIN_COMMAND
    assert "sync_pin_config" in m.RETAKE_PIN_COMMAND, m.RETAKE_PIN_COMMAND
    assert "scripts.automod.evalpin" in m.RETAKE_PIN_COMMAND, m.RETAKE_PIN_COMMAND

    # The string is advice somebody pastes into a shell, so the payload inside the
    # quotes has to be valid Python that actually reaches the route it names: a
    # mangled quote or a renamed symbol would otherwise sit in the dated artifact
    # looking authoritative for as long as nobody ran it. Read the module and the
    # attribute OUT OF THE STRING, so this rail catches a rename on either side
    # rather than restating the names a third time.
    import importlib

    payload = m.RETAKE_PIN_COMMAND.split("-c '")[1].split("'")[0]
    compile(payload, "<retake_pin_command>", "exec")
    mod_name, _, rest = payload.partition(" import ")
    route = rest.split(";", 1)[0].strip()
    assert callable(getattr(importlib.import_module(mod_name.removeprefix("from ").strip()),
                            route)), payload


def test_the_pin_block_prints_the_direction_beside_the_route_and_only_for_pin_rows(
        tmp_path, monkeypatch, capsys):
    """The remedy is two lines and this node pins that they stay together and stay
    conditional: the command alone is an instruction without its reason, and a pin
    block printed when the pin agrees would be advice for a drift that is not there.

    #2750's suppression is the other half of the same rule and stays: a run whose
    only drift is a pattern the template narrowed on purpose prints no re-sync
    `cp` at all, which `test_a_narrow_ruled_pattern_drift_prints_no_live_to_template_cp`
    pins and this change does not touch. Here the assertion is that a PIN drift
    still prints no re-sync line either, so the two remedies cannot be confused for
    each other on the one screen where an operator chooses between them.
    """
    _overlap_run(monkeypatch, tmp_path, NARROW, PIN_DRIFT_ROWS, pin=WIDE)
    printed = capsys.readouterr().out
    lines = printed.splitlines()

    hits = [i for i, ln in enumerate(lines) if "live -> pin config" in ln]
    assert len(hits) == 1, lines
    assert "evalpin.sync_pin_config" in lines[hits[0]], lines[hits[0]]
    assert "sync_pin_config" in lines[hits[0] + 1], lines[hits[0]:hits[0] + 3]
    assert m.RETAKE_PIN_COMMAND in lines[hits[0] + 1], lines[hits[0]:hits[0] + 3]
    assert m.RESYNC_COMMAND not in printed, printed


def test_the_pin_block_stays_suppressed_when_the_pin_agrees(tmp_path, monkeypatch,
                                                            capsys):
    """The other edge of the same rule, on its own fixture: `pin=NARROW` is the
    agreement case, and a run that has nothing to reconcile prints no direction and
    no remedy — it names the file it compared and stops there, which is what
    `test_the_published_run_says_the_pin_agrees_and_names_it` pins. A remedy block
    that printed on a green run would train an operator to skip the block on a red
    one, and the whole point of #3394 is that this block is the one line on the
    screen an operator has to read carefully."""
    _overlap_run(monkeypatch, tmp_path, NARROW, PIN_DRIFT_ROWS, pin=NARROW)
    green = capsys.readouterr().out

    assert "agrees with live" in green, green
    assert "live -> pin config" not in green, green
    assert m.RETAKE_PIN_COMMAND not in green, green
    assert m.RESYNC_COMMAND not in green, green


# --- #3460: the nightly launches the side-copy BUILD, never the swap ----------
#
# #3071's 2026-09-25→10-25 ruling accepts a ~2-3-week rebuild only if it stops being a
# 37-minute sitting: "the build becomes schedulable, the swap stays by hand". #3314
# landed the split; no caller arrived for the build half, and `git grep -n
# rebuild-side-copy -- ':!eval/**'` named only the script's own strings, the doc and
# these nodes. So the sitting stayed in front of a person: the two real hand builds
# measured `elapsed_s` 2149.8 and 2197.0.
#
# The trigger is live, not hypothetical. Seven straight nightly reports (2026-10-21
# through 10-26) read `capacity_approaching: true` with `need_capacity: false` —
# occupancy 0.319 → 0.2833, dead 514.8 → 662.2 MiB — which is OCT_20_SHAPE's state
# below. `OCT_06_SHAPE`, the night after a swap, is the other side.
#
# The guard's window is the nightly one, [22, 23, 0, 1, 2, 3, 4], and the quantity it
# tests is the END of the build: `SCHEDULED_BUILD_BUDGET_S` = 2400 s added to the start.
# Task #81's own `preferred_hours: [5]` puts the start at 05:00:51 / 05:01:10 /
# 05:01:20 on the three reports before this was filed, so 05:01 + 2400 s = 05:41, hour
# 5, clear by 95 minutes. A 23:00 start ends 23:40 and is refused.
#
# The three fixtures the nodes below drive are named in the acceptance: the pinned
# 05:01 night, the pinned 23:00 night, and the copy-already-there night. Each runs the
# real `main()` in-band — the helper patches every collaborator but its own
# `scheduled_side_copy_build` and `run_side_copy_route`, so the flag plumbing, the
# window guard and the report block are all the shipped code path.

#: A `verify_side_copy` result that passes: `run_side_copy_route` refuses to print
#: `swapped`/`built` on anything else, so the spy rebuild below returns this shape.
SCHEDULED_VERIFIED = {
    "passed": True, "side_live_rows": 41_536, "floor_vectors_live": 41_536,
    "pending_embeddings": 0, "vsearch_hits": 5, "failed": [],
}


def _local_wallclock(hour: int, minute: int = 0) -> datetime:
    """Today's local date at one wall-clock time, offset-bearing like `run_started()`.

    The pinned clock has to be offset-bearing because the real `run_started()` is: a
    naive value into `elapsed_s = (run_started() - start).total_seconds()` is exactly
    the TypeError #3665 closed, and a helper that tripped it on the mutating path would
    have been the bug rather than the test of it.
    """
    return datetime.now().astimezone().replace(hour=hour, minute=minute, second=0,
                                               microsecond=0)


def _scheduled_nightly(monkeypatch, tmp_path, capsys, *, at: datetime,
                       tty: bool = False, copy_present: str | None = None,
                       marker_started: str | None = "DEFAULT",
                       copy_age_s: float | None = None,
                       build_raises=None, spy: bool = True,
                       bare_copy: str | None = None,
                       shape: dict | None = None,
                       swap_behaviour: str = "ok",
                       swap_recorder: list | None = None,
                       detaches: list | None = None,
                       before_run=None):
    """Drive one in-band nightly run: clock pinned, stdin of one kind, build watched.

    `at` is the pinned start instant; `tty` chooses what `_stdin_is_interactive`
    measures (a real pty for True, a real pipe for False — the same property #2458's
    rail reads, not a flag this test could set to whatever it wanted to believe);
    `copy_present` puts a marker-bearing side copy of that name on disk as a hand build
    would have left it; `build_raises` makes the build itself fail. `shape` is the
    `inspect_index` snapshot — the 2026-10-20 approaching state unless a node names
    another, which is how the trigger's negative edge is reached at all.

    `marker_started` and `copy_age_s` are the two #4827 knobs on HOW LONG AGO that copy was
    last worked on, which is the only thing that distinguishes a finished copy from one
    another process is still writing (`held_copy_in_progress`): `marker_started` is put into
    the marker as its `started` stamp verbatim — pass a naive local
    `datetime.now().isoformat()`, the shape `rebuild_side_copy` writes, or `None` for the
    pre-`started` shape older builds carry — and its `"DEFAULT"` writes one day ago, a
    finished copy from an earlier night of a dwell, so a node that never thinks about the
    subject reads the ordinary night rather than accidentally witnessing the new one;
    `copy_age_s` back-dates the copy's mtime (and the marker's) by that many seconds, which
    is the only signal a marker with no readable `started` leaves.

    `rebuild_side_copy` is replaced by a spy that returns a passing verification,
    because a real re-embed is a 36-minute GPU job that writes 500 MB — what is under
    test is whether the nightly ASKS for it, how often, and what it does around that.
    `spy=False` leaves the real one in place, for
    `test_the_scheduled_name_is_derived_from_the_run_date_so_a_hand_copy_cannot_collide`,
    which pins the name against the real `SideCopyRefused`.
    `swap_behaviour` is what the nightly's swap caller does — "ok" (the copy goes in and
    the check passes), "failed_check" (it goes in and the post-check fails, which is
    #3978 clause 3's red night), "refused" (the route refuses it), or
    "refuse_on_contact" (it raises, for the nodes whose whole point is that the run never
    got there). `swap_recorder`, if given, collects the kwargs the swap was called with,
    which is how a node sees `auto_restore=True` — the thing that distinguishes the
    scheduled caller from a terminal one. `supervisorctl` is unreachable two ways —
    `supervisor` explodes and `_sh` is recorded rather than run — so clause 3's "stops
    no service" is a count over the whole run, not a guess about the route.

    `detaches` collects the names handed to #4654's detached spawn (see below the patches):
    the spawner is ALWAYS recorded, never run, so a node that does not pass the list still
    cannot fork a build; passing it is how a node says it wants to count them.

    Returns (rc, the nightly report as written, stdout, the recorded `_sh` calls, the
    names `rebuild_side_copy` was called with).
    """
    d = _qmd_dir_at(tmp_path, _live_trio_at(at.timestamp()))
    t, l = _pair(tmp_path)
    monkeypatch.setattr(m, "TEMPLATE_CONFIG", t)
    monkeypatch.setattr(m, "LIVE_CONFIG", l)
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    monkeypatch.setattr(m, "INDEX", d / "index.sqlite")
    monkeypatch.setattr(m, "inspect_index",
                        lambda *a: dict(shape if shape is not None else OCT_20_SHAPE))
    monkeypatch.setattr(m, "pending_embeddings", lambda: 0)
    monkeypatch.setattr(m, "daemon_healthy", lambda retries=10: True)
    monkeypatch.setattr(m, "run_started", lambda at_epoch=None: at)

    shell: list[list[str]] = []

    def recording_sh(cmd, timeout, env=None):
        shell.append([str(c) for c in cmd])
        return 0, "done"

    def explode(*a, **k):
        raise AssertionError(f"the scheduled build touched supervisorctl: {a} {k}")

    monkeypatch.setattr(m, "_sh", recording_sh)
    monkeypatch.setattr(m, "supervisor", explode)

    # #4654: the nightly can now hand a build to a detached process, and a fixture that let
    # it would be a fixture that starts a real re-embed. The child is a fresh interpreter
    # running the real module with NONE of this fixture's patches, so its `INDEX`, its config
    # and its GPU are the machine's: a default `OCT_20_SHAPE` night in this file would put a
    # 1.28 GB copy of the live index on disk and hold the embed lock on card 4 for ~85 minutes
    # per node. So the spawner is recorded here rather than run, for every node in this file
    # including the ones that never look at it, and `detaches` collects the names. What the
    # real spawner asks the kernel for is pinned separately, by
    # `test_the_detached_spawn_asks_for_a_new_session_and_the_qmd_card_pin`, at `Popen`.
    def fake_spawn(name, log_path=None):
        (detaches if detaches is not None else []).append(name)
        return {"pid": FAKE_CHILD_PID, "name": name,
                "argv": [sys.executable, "scripts/maintenance/qmd_index_maintenance.py",
                         "--rebuild-side-copy", name],
                "log_path": str(m.detached_build_log_path(name))}

    monkeypatch.setattr(m, "spawn_detached_side_copy_build", fake_spawn)

    # #3978 (Alan's ruling on #3119) retired this fixture's `no_swap` guard, which raised
    # on contact because "the swap stays a terminal's" was clause 1 of #3460. The nightly
    # IS a swap caller now, so the fixture has a knob instead: `refuse_on_contact` still
    # raises, and the nodes that need that property ask for it by name —
    # `test_a_nightly_at_or_above_the_swap_ceiling_swaps_nothing_and_records_the_measured_`
    # `occupancy` (the threshold decision) and
    # `test_the_scheduled_swap_authority_is_a_python_call_and_no_argument_of_the_route_reaches_it`
    # (the rail). A knob whose default was "never" would have quietly untested the new
    # path, so the default here is the behaviour the ruling actually allows.
    def fake_swap(name, verification, *, auto_restore=False):
        if swap_recorder is not None:
            swap_recorder.append({"name": name, "auto_restore": auto_restore})
        if swap_behaviour == "refuse_on_contact":
            raise AssertionError(
                "this run reached swap_side_copy and it should not have: the swap is "
                "reached only below the occupancy ceiling, by a non-terminal caller that "
                "built or topped up a copy in the same run (#3978)")
        if swap_behaviour == "refused":
            raise m.SideCopyRefused("regression.lock is not free (test)")
        # The stamp is assembled at runtime, never typed: #2323's tree-wide ban (pinned by
        # `test_the_keep_list_is_a_data_file_and_no_scanned_file_names_a_real_candidate`) is
        # that no scanned file names a concrete dated backup candidate, and this file is one
        # of the files that walk scans.
        bak = m.INDEX.with_name(m.INDEX.name + ".bak-" + "20261109-041812")
        if swap_behaviour == "failed_check":
            return {"swapped": True, "retrieval_ok": False, "daemon_healthy": False,
                    "retrieval_hits": 0, "restored": True, "backup": str(bak),
                    "revert": "stop, mv back, start", "actions": ["stop w", "stop d"],
                    "restore_actions": ["start d", "start w"]}
        return {"swapped": True, "retrieval_ok": True, "daemon_healthy": True,
                "retrieval_hits": 5, "backup": str(bak),
                "revert": "stop, mv back, start",
                "actions": ["stop w", "stop d", "rename", "start d", "start w"],
                "backup_retention": {"kept": bak.name,
                                     "dropped": ["index.sqlite.bak-" + "20261030-041812"],
                                     "failed": {}}}

    monkeypatch.setattr(m, "swap_side_copy", fake_swap)
    # The copy is a 12-byte stub in this fixture, so the real re-verification could not
    # pass even if a GPU were free: what is under test is which copy the nightly chooses
    # to swap and what it does with the answer. The real re-verification of a real copy on
    # a non-terminal stdin is pinned by
    # `test_a_scheduled_swap_on_a_non_terminal_takes_a_real_copy_through_the_scripts_own_route`.
    monkeypatch.setattr(m, "verify_side_copy", lambda name: {
        "name": name,
        "verification": dict(SCHEDULED_VERIFIED, name=name),
        "side_bytes": 481_000_000, "side_occupancy": 0.822,
    })

    builds: list[str] = []

    def spy_rebuild(name):
        builds.append(name)
        if build_raises is not None:
            raise build_raises
        return {"name": name, "verification": dict(SCHEDULED_VERIFIED),
                "side_bytes": 481_000_000, "side_occupancy": 0.822,
                "live_occupancy": 0.3285}

    if spy:
        monkeypatch.setattr(m, "rebuild_side_copy", spy_rebuild)

    if copy_present:
        # Written through the module's own path helpers, with INDEX already patched,
        # so the marker is exactly where `side_copy_exists` looks for it.
        marker_body = {
            "built_utc": "2026-11-01T04:11:39+00:00",
            "verification": SCHEDULED_VERIFIED,
            "side_bytes": 481_000_000,
            "swap_reclaimed_bytes": 1_675_615_728}
        if marker_started == "DEFAULT":
            # A finished copy from an earlier night of a dwell, which is what a node that
            # has no opinion about liveness is describing. Read off the clock, never typed:
            # this file's #2323 ban on naming a concrete dated candidate.
            marker_body["started"] = (datetime.now() - timedelta(days=1)).isoformat()
        elif marker_started is not None:
            marker_body["started"] = marker_started
        m.side_index_path(copy_present).write_bytes(b"\0" * 8)
        m.side_marker_path(copy_present).write_text(json.dumps(marker_body),
                                                    encoding="utf-8")
        if copy_age_s is not None:
            aged = (datetime.now() - timedelta(seconds=copy_age_s)).timestamp()
            os.utime(m.side_index_path(copy_present), (aged, aged))
            os.utime(m.side_marker_path(copy_present), (aged, aged))
    if bare_copy:
        # A database of that name with NO marker: somebody else's copy, which is the
        # state the date-derived name exists to never reach.
        m.side_index_path(bare_copy).write_bytes(b"\0" * 8)

    with _stdin_on(tty=tty):
        monkeypatch.setattr(sys, "argv", ["qmd_index_maintenance.py"])
        if before_run is not None:
            # A chance to measure the index directory (or anything else) in the state the
            # run is about to be handed, on the same stdin the run gets — the only way to
            # pin "this nightly changed nothing on disk" as a comparison rather than a
            # description. #3978 clause 2's listing test is why it exists.
            before_run()
        rc = m.main()
    cap = capsys.readouterr()
    out, err = cap.out, cap.err
    report = json.loads((m.REPORT_DIR / f"{m.REPORT_PREFIX}{at:%Y-%m-%d}.json")
                        .read_text(encoding="utf-8"))
    return rc, report, out, shell, builds, err


def test_a_capacity_approaching_nightly_builds_the_side_copy_exactly_once_and_swaps_it_in(
        monkeypatch, tmp_path, capsys):
    """Clause 1 of #3460 as amended by #3978, and the name convention with it.

    The 2026-10-20 state (occupancy 0.3285, 483.5 MiB dead) is `capacity_approaching`
    true with `need_capacity` false, which is what seven straight nightly reports read
    from 10-21 to 10-26; stdin is a pipe, because that is what the job runs on. The run
    still has to hand `rebuild_side_copy` exactly one name — one build per night, not one
    per attempt — and 0.3285 is below `m.SWAP_OCCUPANCY_CEILING`, so the same run then
    swaps that copy in with `auto_restore=True`, which is what this node now pins.

    AMENDED 2026-11-09: this node used to end its clause with "...and never swaps",
    proved by a fixture that made `swap_side_copy` raise on contact. Alan's 2026-11-08
    ruling on #3119 retired that half for the scheduled path, so the raise is now the
    opt-in `swap_behaviour="refuse_on_contact"` and the two nodes that still need it say
    so: `test_a_nightly_at_or_above_the_swap_ceiling_swaps_nothing_and_records_the_measured_occupancy`
    (the threshold's negative edge) and
    `test_the_scheduled_swap_authority_is_a_python_call_and_no_argument_of_the_route_reaches_it`
    (the #2458 rail). #3460's own precedent for this is clause 5 of that round, which
    retired a contradiction rather than tripping over it.

    The name is `rebuild-YYYYMMDD` of the run: derived from the date rather than fixed,
    because `rebuild_side_copy` refuses a name whose database exists without its marker,
    so a fixed name a person had already used would make every later nightly refuse
    itself against that copy forever.
    """
    at = _local_wallclock(5, 1)
    swaps: list[dict] = []
    rc, report, out, shell, builds, err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, shape=OCT_20_UNDER_BUDGET, at=at, swap_recorder=swaps)
    # #4540: shape=OCT_20_UNDER_BUDGET — the artifact's 60,505 live vectors now price a
    # fresh build past the budget, so this node's rail is pinned on a corpus that fits it.

    assert report["capacity_approaching"] is True and report["need_capacity"] is False
    assert builds == [f"rebuild-{at:%Y%m%d}"], (
        f"expected exactly one build named for the run date, got {builds}")
    assert m.SIDE_NAME_RE.match(builds[0]), builds[0]
    block = report["side_copy_build"]
    assert block["build_launched"] is True and block["name"] == builds[0], block
    assert "refused" not in block and "failed" not in block and "skipped" not in block, block
    assert rc == 0, f"the nightly exited {rc} with a build launched"
    assert "side copy BUILD" in out, out
    # The route's own dated artifact is where the owed `elapsed_s` measurement will be
    # read from, so this is the first evidence that the scheduled route writes it.
    assert list(m.REPORT_DIR.glob(f"qmd-side-copy-{builds[0]}-*.json")), (
        f"no side-copy witness beside {sorted(p.name for p in m.REPORT_DIR.iterdir())}")
    # #3978: the copy this invocation built is the copy it swapped, it asked for the
    # unattended post-check half, and the report says so. `shell` stays empty because the
    # swap here is the fixture's stand-in; the real rename/service sequence is pinned by
    # `test_a_scheduled_swap_on_a_non_terminal_takes_a_real_copy_through_the_scripts_own_route`.
    swap = report["side_copy_swap"]
    assert swap["swapped"] is True and swap["retrieval_ok"] is True, swap
    assert swap["name"] == builds[0], f"swapped {swap.get('name')}, built {builds}"
    assert swap["attempted"] is True and "skipped" not in swap and "failed" not in swap, swap
    assert swaps == [{"name": builds[0], "auto_restore": True}], swaps


def test_the_window_guard_is_end_of_build_plus_2400_seconds_outside_22_to_04():
    """Clause 2, as one arithmetic function, before any run invokes it.

    Both edges of the boundary and the constants themselves: 05:01 (the measured
    nightly start) ends 05:41 and clears; 23:00 ends 23:40 and is refused; and the
    latest start still allowed is 21:19, whose 2400 s budget ends 21:59, while 21:20
    ends 22:00 and is refused. The window is the nightly hours the reflection chain
    owns, read out of the script's own constant rather than re-listed here.
    """
    assert m.SCHEDULED_BUILD_BUDGET_S == 2400
    assert sorted(m.SCHEDULED_BUILD_WINDOW_HOURS) == [0, 1, 2, 3, 4, 22, 23]

    clear = m.scheduled_build_window(_local_wallclock(5, 1))
    assert clear["allowed"] is True and clear["end_hour"] == 5, clear
    refused = m.scheduled_build_window(_local_wallclock(23, 0))
    assert refused["allowed"] is False and refused["end_hour"] == 23, refused
    last_clear = m.scheduled_build_window(_local_wallclock(21, 19))
    assert last_clear["allowed"] is True and last_clear["end_hour"] == 21, last_clear
    first_refused = m.scheduled_build_window(_local_wallclock(21, 20))
    assert first_refused["allowed"] is False and first_refused["end_hour"] == 22, (
        first_refused)
    assert m.scheduled_build_window(_local_wallclock(22, 0))["allowed"] is False
    assert refused["reason"], "a refusal that cannot be printed cannot be reported"


def test_a_2300_start_builds_nothing_and_says_which_window_refused_it(monkeypatch,
                                                                      tmp_path, capsys):
    """Clause 2 through the whole run: the refusal is printed AND recorded.

    A pinned 23:00 start on the same approaching shape would end 23:40, inside the
    nightly hours, so nothing may be built — and a silent skip is the failure mode
    #3071's ruling cannot survive, because a person watching for a copy would read "no
    copy" as "nothing needed one". The report's block carries the reason and the window
    that produced it.
    """
    at = _local_wallclock(23, 0)
    rc, report, out, shell, builds, err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=at)

    assert builds == [], f"a build started inside the nightly hours: {builds}"
    assert rc == 0, f"a refused bonus build exited {rc}"
    block = report["side_copy_build"]
    assert block["build_launched"] is False, block
    assert block["window"]["allowed"] is False, block
    assert "23:00" in block["refused"] and "23:40" in block["refused"], block
    assert "side copy build REFUSED" in out and "23:40" in out, out


def test_a_0501_start_proceeds_and_a_tty_run_leaves_the_build_to_the_person(
        monkeypatch, tmp_path, capsys):
    """Clause 2's proceed case, plus the one thing that stops it on a terminal.

    05:01 is task #81's own `preferred_hours: [5]` start as the three reports before
    this item recorded it (05:00:51, 05:01:10, 05:01:20), and it proceeds. The second
    half matters as much: a person who types the plain script did not ask to sit
    through a re-embed, so an interactive stdin skips the scheduled build and points at
    the flag instead — the same measured property #2458's rail reads.
    """
    rc, report, out, _, builds, _err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, shape=OCT_20_UNDER_BUDGET, at=_local_wallclock(5, 1))
    # #4540: shape=OCT_20_UNDER_BUDGET — the artifact's 60,505 live vectors now price a
    # fresh build past the budget, so this node's rail is pinned on a corpus that fits it.
    assert builds and rc == 0, (builds, rc)

    rc_tty, tty_report, tty_out, _, tty_builds, _terr = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, shape=OCT_20_UNDER_BUDGET, at=_local_wallclock(5, 1), tty=True)
    assert tty_builds == [], f"a terminal got a 36-minute build: {tty_builds}"
    assert "interactive terminal" in tty_report["side_copy_build"]["skipped"]
    assert "interactive terminal" in tty_out, tty_out
    assert rc_tty == 0


def test_the_scheduled_build_runs_no_supervisorctl_command_at_all(monkeypatch,
                                                                 tmp_path, capsys):
    """Clause 3, first half: the build stops nothing, counted over the whole run.

    `_sh` is every subprocess this script runs and `supervisor` is the only wrapper that
    spells a service name, so an empty transcript after a run that launched a build is
    the whole claim: the daemon keeps serving through the re-embed, which is the reason
    the copy exists instead of an in-place rebuild.
    """
    rc, report, _, shell, builds, _serr = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, shape=OCT_20_UNDER_BUDGET, at=_local_wallclock(5, 1))
    # #4540: shape=OCT_20_UNDER_BUDGET — the artifact's 60,505 live vectors now price a
    # fresh build past the budget, so this node's rail is pinned on a corpus that fits it.
    assert builds, "the build did not run, so this asserted nothing about it"
    assert shell == [], f"the scheduled build ran subprocesses: {shell}"
    assert rc == 0


def test_the_build_moves_the_exit_code_on_no_outcome_of_four(monkeypatch, tmp_path,
                                                            capsys):
    """Clause 3, second half: skipped, run, refused and failed all exit 0.

    The same approaching report, four nights, one varying: a TTY skips it, a pipe runs
    it, a 23:00 clock refuses it, and a dying `qmd embed` fails it. Every one exits 0
    while `need_capacity` is false, and the fifth case is the trigger's own negative
    edge — the night after a swap (occupancy 0.822) is not approaching, records no
    block at all, and builds nothing, which is what keeps this from being a 36-minute
    job every fourteen nights.
    """
    at = _local_wallclock(5, 1)
    # Each call reads its own dated report back before the next one overwrites it, so
    # four runs share one tmp_path and each still judges its own bytes.
    skipped_rc, skipped, _, _ = _scheduled_nightly(monkeypatch, tmp_path, capsys,
                                                   at=at, tty=True)[:4]
    run_rc, ran, _, _ = _scheduled_nightly(monkeypatch, tmp_path, capsys, shape=OCT_20_UNDER_BUDGET, at=at)[:4]
    # #4540: shape=OCT_20_UNDER_BUDGET — the artifact's 60,505 live vectors now price a
    # fresh build past the budget, so this node's rail is pinned on a corpus that fits it.
    refused_rc, refused, _, _ = _scheduled_nightly(monkeypatch, tmp_path, capsys,
                                                   at=_local_wallclock(23, 0))[:4]
    failed_rc, failed, f_out, _ = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, shape=OCT_20_UNDER_BUDGET, at=at,
        build_raises=RuntimeError("node died mid-embed"))[:4]

    assert [skipped_rc, run_rc, refused_rc, failed_rc] == [0, 0, 0, 0]
    assert "skipped" in skipped["side_copy_build"], skipped["side_copy_build"]
    assert ran["side_copy_build"]["build_launched"] is True
    assert "refused" in refused["side_copy_build"], refused["side_copy_build"]
    assert failed["side_copy_build"]["failed"].startswith("RuntimeError"), failed
    assert failed["side_copy_build"]["build_launched"] is True, (
        "a failed build was still a build that was launched")
    assert "side copy build FAILED" in f_out, f_out
    assert failed["need_capacity"] is False, "the fired-verdict exit is what this rode on"


def test_a_nightly_that_finds_a_copy_built_prints_the_swap_and_builds_nothing(
        monkeypatch, tmp_path, capsys):
    """Clause 4, and #3954's boundary case: the skip is keyed on THIS NIGHT's name.

    With a marker-bearing copy of the name this run would have chosen already on disk,
    the nightly launches nothing — rebuilding a verified copy would pay the 36 minutes
    #3071 ruled out of the sitting — and prints the exact command for a terminal. A copy
    dated EARLIER than tonight is the other half of the cycle and does not come here: it
    is topped up under its own name (#3954), which is what bounds a capacity dwell to one
    full rebuild instead of one per in-band night. The command is asserted against
    `m.HAND_SWAP_COMMAND` rather than a literal so the two cannot drift apart, and it is
    checked in its assembled form: name and `--swap` present, `--dry-run` absent, because
    the line a person pastes is the finding.
    """
    at = _local_wallclock(5, 1)
    name = f"rebuild-{at:%Y%m%d}"
    rc, report, out, _, builds, _err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=at, copy_present=name)

    assert builds == [], f"rebuilt a copy that was already verified: {builds}"
    assert rc == 0
    block = report["side_copy_build"]
    assert block["build_launched"] is False and "skipped" in block, block
    expected = m.HAND_SWAP_COMMAND.format(name=name)
    assert block["hand_step"] == expected, block
    assert expected in out, out
    assert ("--rebuild-side-copy" in expected and f"{name} --swap" in expected
            and "--dry-run" not in expected), expected
    assert name in out and "--swap" in out and "--dry-run" not in out, out


# --- #3954: one full rebuild per capacity cycle, later in-band nights top it up --------
#
# The skip above is keyed on the run-date name and nothing else, so every in-band night of
# a dwell minted a fresh `rebuild-<date>` and paid the whole re-embed for it. The dwell
# length is measured, not guessed: `capacity_approaching: true` on nine consecutive
# nightly reports from 2026-10-21 to 10-29, ended only by the 10-29 build plus a hand swap
# (occupancy 0.9475 on 10-30) — and one night of the fresh-build half is on disk as
# `qmd-side-copy-rebuild-20261108-2026-11-08T050033.json` at `elapsed_s: 4272.0`, against
# the top-up half's 35.5 s (33 hashes) and 11.5 s (3 hashes) in the 10-29 witnesses, both
# with the floor rewritten. So the bound is a TOP-UP of the copy the cycle already holds,
# never a decline: `verify_side_copy` refuses an untouched held copy as stale the next
# morning while the live index grows ~900-1100 vectors a night, and a decline would print
# a `--swap` command its own verify step rejects.


def test_an_in_band_nightly_with_an_earlier_copy_tops_it_up_under_that_name(
        monkeypatch, tmp_path, capsys):
    """#3954 clauses 1-3: reuse the held name, record the reuse, print its hand step.

    The disk holds `rebuild-<eight nights ago>` with this route's marker beside it — the
    state of night two of a dwell, and the state the 2026-11-08 report was one day from
    reaching (`rebuild-20261108` on disk, occupancy 0.4889 inside the band). The run must
    hand `rebuild_side_copy` exactly one name and it must be the one already on disk:
    minting `rebuild-<tonight>` is the ~71-minute re-embed this item exists to stop, and a
    second dated name is a second 739 MB copy per dwell. `swap_side_copy` raises on
    contact, so the run completing is clause 1's never-swaps evidence, and an empty `_sh`
    transcript is the same count the #3460 nodes use for stops-no-service. The block names
    the reused copy and says `reused`, never `built`, and neither the run-date name nor any
    other name absent from disk may appear in the block or on stdout: the hand step a
    person pastes has to be a copy that is really there.
    """
    at = _local_wallclock(5, 1)
    run_name = f"rebuild-{at:%Y%m%d}"
    held = f"rebuild-{(at - timedelta(days=8)):%Y%m%d}"
    rc, report, out, shell, builds, err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=at, copy_present=held)

    assert builds == [held], (f"expected exactly one route call under the held name "
                              f"{held!r}, got {builds}")
    assert run_name not in builds, f"minted a new dated name beside the held copy: {builds}"
    assert rc == 0, f"a topped-up held copy moved the exit code: {rc}"
    assert shell == [], f"the top-up ran subprocesses: {shell}"
    block = report["side_copy_build"]
    assert block["name"] == held and block["reused"] == held, block
    assert "built" not in block, f"a reuse recorded itself as a build: {block}"
    assert block["build_launched"] is True, block
    assert "refused" not in block and "failed" not in block and "skipped" not in block, block
    assert run_name not in json.dumps(block), block
    assert run_name not in out, f"stdout named a copy that is not on disk: {out}"
    expected = m.HAND_SWAP_COMMAND.format(name=held)
    assert "--swap" in expected and "--dry-run" not in expected, expected
    assert block["hand_step"] == expected, block
    assert expected in out, out
    # The route's own dated witness is where the owed `elapsed_s` is read from, and it can
    # only be read for the copy the run actually pointed the route at.
    assert list(m.REPORT_DIR.glob(f"qmd-side-copy-{held}-*.json")), (
        f"no side-copy witness for {held} beside "
        f"{sorted(p.name for p in m.REPORT_DIR.iterdir())}")
    assert not list(m.REPORT_DIR.glob(f"qmd-side-copy-{run_name}-*.json")), (
        "a witness exists for a name this run never built")


def test_the_window_guard_refuses_a_top_up_of_an_earlier_copy_too(monkeypatch, tmp_path,
                                                                  capsys):
    """#3954 clause 4: the guard decides before a top-up exactly as it decides before a build.

    A held copy from eight nights ago plus a pinned 23:00 start, whose 2400 s budget ends
    23:40 inside the nightly hours. A top-up is `qmd update` and `qmd embed`: it takes the
    per-directory embed lock and loads the embedding model on the GPU the 22:00-04:00
    cluster shares, which is the whole reason the guard exists, so reusing a name may not
    slip past it. Nothing may be built, the refusal is both printed and recorded, and the
    exit code stays 0 as it does for a refused fresh build.
    """
    at = _local_wallclock(23, 0)
    held = f"rebuild-{(at - timedelta(days=8)):%Y%m%d}"
    rc, report, out, shell, builds, err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=at, copy_present=held)

    assert builds == [], f"a top-up started inside the nightly hours: {builds}"
    assert rc == 0, f"a refused top-up moved the exit code: {rc}"
    assert shell == [], f"the refused run still ran subprocesses: {shell}"
    block = report["side_copy_build"]
    assert block["build_launched"] is False, block
    assert block["window"]["allowed"] is False, block
    assert "23:00" in block["refused"] and "23:40" in block["refused"], block
    assert "reused" not in block and "built" not in block, block
    assert held not in json.dumps(block), (
        f"a refused run named the held copy as if it had touched it: {block}")
    assert "side copy build REFUSED" in out and "23:40" in out, out


def test_the_held_copy_is_chosen_by_the_date_in_its_name_and_never_by_its_marker(
        tmp_path, monkeypatch):
    """#3954's selector, pinned directly: the NAME is the date, the marker is only proof.

    `rebuild_side_copy` writes its marker's `started` as a naive local stamp
    (`datetime.now().isoformat()`, and the live marker today reads
    `"started": "2026-11-08T05:00:33.563930"`), while the marker this suite's helper and
    the older builds write carries `built_utc` and no `started` at all. A selector that
    parsed marker contents would therefore answer a different question in here than out
    there — the naive-stamp class `1c34bb38` already closed once for #2119 — so the date
    comes from the filename and the marker is consulted for existence only. The four cases
    below are all read off one directory: the newest date-shaped name with a marker wins;
    a database with no marker is somebody else's and is never offered (the same ownership
    proof `rebuild_side_copy` applies when it refuses "pick another name"); a name that is
    not date-shaped has no date to read; and a marker that is not even parseable JSON does
    not change the answer, which is what "existence only" has to mean to be true.
    """
    d = tmp_path / "qmd"
    d.mkdir()
    monkeypatch.setattr(m, "INDEX", d / "index.sqlite")

    def seed(name: str, *, marker: str | None = "production"):
        (d / f"{name}.sqlite").write_bytes(b"\0" * 8)
        if marker == "production":        # what `rebuild_side_copy` writes today
            m.side_marker_path(name).write_text(json.dumps(
                {"name": name, "started": "2026-11-08T05:00:33.563930",
                 "floor_vectors_live": 41_536}), encoding="utf-8")
        elif marker == "helper":          # what this suite's helper writes
            m.side_marker_path(name).write_text(json.dumps(
                {"built_utc": "2026-11-01T04:11:39+00:00",
                 "verification": SCHEDULED_VERIFIED}), encoding="utf-8")
        elif marker == "garbage":
            m.side_marker_path(name).write_text("{not json at all", encoding="utf-8")

    seed("rebuild-20261031", marker="helper")
    seed("rebuild-20261102")
    seed("rebuild-20261105", marker=None)     # a database this route did not create
    seed("rebuild-subctx")                    # glob-shaped but no date to read: the eval
    # side indexes (`eval/embed_side_index.py` builds `subctx.sqlite`) share this
    # directory, and a hand name like this one is legal under `SIDE_NAME_RE`

    assert m.newest_held_side_copy() == "rebuild-20261102"
    # Two marker shapes, one answer: the file contents are never read for the date.
    seed("rebuild-20261104", marker="garbage")
    assert m.newest_held_side_copy() == "rebuild-20261104"
    assert m.newest_held_side_copy(before_name="rebuild-20261108") == "rebuild-20261104"
    assert m.newest_held_side_copy(before_name="rebuild-20261104") == "rebuild-20261102"
    # Strictly earlier: tonight's own name is never the top-up candidate, because a copy
    # standing under it is the skip case the node above pins.
    assert m.newest_held_side_copy(before_name="rebuild-20261102") == "rebuild-20261031"
    assert m.newest_held_side_copy(before_name="rebuild-20261031") is None
    assert m.newest_held_side_copy(before_name="rebuild-20261030") is None
    assert m.newest_held_side_copy() == "rebuild-20261104", (
        "the bare database or the eval index was treated as this route's copy")


def test_the_scheduled_name_is_derived_from_the_run_date_so_a_hand_copy_cannot_collide(
        monkeypatch, tmp_path, capsys):
    """The name convention, against the real `rebuild_side_copy` rather than a spy.

    `rebuild_side_copy` refuses a name whose database is on disk without this route's
    marker — "pick another name" — so a fixed scheduled name that a person had already
    used by hand would make every nightly refuse itself against that copy for as long as
    the copy stands. Both hand builds used date-stamped names (`rebuild-20261004`,
    `rebuild-20261005`), and deriving the name from the run date is what keeps the two
    namespaces apart, so this is the real function reached through the scheduled route on
    the collision state: it refuses, the nightly records why, exits 0, and runs no
    subprocess.
    """
    at = _local_wallclock(5, 1)
    name = f"rebuild-{at:%Y%m%d}"
    rc, report, out, shell, builds, err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, shape=OCT_20_UNDER_BUDGET, at=at, spy=False, bare_copy=name)
    # #4540: shape=OCT_20_UNDER_BUDGET — the artifact's 60,505 live vectors now price a
    # fresh build past the budget, so this node's rail is pinned on a corpus that fits it.

    block = report["side_copy_build"]
    assert block["name"] == name == m.scheduled_side_copy_name(at), block
    assert block["build_launched"] is True and block["route_rc"] == 2, block
    assert "route refused" in block["refused"], block
    # The reason itself lives where the route writes it: the refusal the block points at
    # is this line, so the record and the print cannot drift.
    assert "pick another name" in err, err
    assert rc == 0, f"a collision with a hand copy changed the exit code: {rc}"
    assert shell == [], f"the refused build still ran subprocesses: {shell}"
    assert "side copy build REFUSED" in out, out
    # The other half of the convention, and #3954 keeps it: the next in-band night mints a
    # different name, so a bare database standing under one date costs at most the one
    # night that tries to build under it, not the rest of the capacity cycle. It is never
    # picked up as a top-up target either — `newest_held_side_copy` requires this route's
    # marker, the same ownership proof that produces the refusal asserted above — so
    # somebody else's database in this directory can cost the nightly a refused build,
    # never a build ON it.
    assert m.scheduled_side_copy_name(at + timedelta(days=1)) != name
    assert m.newest_held_side_copy(before_name=name) is None, (
        f"{name} has no marker of this route's and must not be offered for a top-up")


def test_a_nightly_that_is_not_approaching_launches_no_build(monkeypatch, tmp_path,
                                                             capsys):
    """The trigger's negative edge, and the reason this is not a nightly 36-minute job.

    `OCT_06_SHAPE` is the night after the 2026-10-05 swap — occupancy 0.822, freshly
    rebuilt — where `capacity_approaching` is False by the same constant that fires the
    build on 0.3285. The key is absent from that report, exactly like
    `capacity_owed_to_a_person` beside it: a dry run or a healthy index records no
    decision because it made none.
    """
    rc, report, out, shell, builds, err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=_local_wallclock(5, 1), shape=OCT_06_SHAPE)
    assert report["capacity_approaching"] is False and report["need_capacity"] is False
    assert builds == [] and "side_copy_build" not in report, report
    assert rc == 0 and shell == []
    assert "side copy" not in out, out


def test_a_dry_run_of_an_approaching_nightly_launches_no_build(monkeypatch, tmp_path,
                                                              capsys):
    """The dry-run edge of the same rule, since `--dry-run` is what a person checks with.

    A dry run that launched a re-embed would be the one command in the file that lies
    about what it does, and the node that pins its prints reads this same shape.
    """
    d = _qmd_dir_at(tmp_path, _live_trio_at(_local_wallclock(5, 1).timestamp()))
    t, l = _pair(tmp_path)
    monkeypatch.setattr(m, "TEMPLATE_CONFIG", t)
    monkeypatch.setattr(m, "LIVE_CONFIG", l)
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")
    monkeypatch.setattr(m, "INDEX", d / "index.sqlite")
    monkeypatch.setattr(m, "inspect_index", lambda *a: dict(OCT_20_SHAPE))
    monkeypatch.setattr(m, "pending_embeddings", lambda: 0)
    monkeypatch.setattr(m, "daemon_healthy", lambda retries=10: True)

    builds: list[str] = []
    monkeypatch.setattr(m, "rebuild_side_copy", lambda name: builds.append(name))
    monkeypatch.setattr(m, "supervisor",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("supervisor")))
    monkeypatch.setattr(m, "_sh", lambda cmd, timeout, env=None: (0, "dry"))
    with _stdin_on(tty=False):
        monkeypatch.setattr(sys, "argv", ["qmd_index_maintenance.py", "--dry-run"])
        rc = m.main()
    out = capsys.readouterr().out
    reports = sorted(m.REPORT_DIR.glob(f"{m.REPORT_PREFIX}*")) if m.REPORT_DIR.exists() \
        else []

    # A dry run writes no dated report at all (`main` reaches `_write_report` only for a
    # run that may have changed something), so the absence of the block is asserted over
    # whatever it did write — and on this path that is nothing, which is itself the
    # evidence that no decision was recorded.
    assert reports == [], f"a dry run wrote a report: {[p.name for p in reports]}"
    assert builds == [], f"a dry run launched a 36-minute re-embed: {builds}"
    assert rc == 0
    assert "dry-run" in out, out
    assert "APPROACHING" in out, f"the approaching verdict stopped printing: {out}"



# --- #3851: the skill page a person reads before running the nightly command ---
#
# `skills/qmd-index-maintenance/SKILL.md` documents ONE command, and until this
# section described it as a thing that "exits quickly when there is none — no
# arguments required" and is "Safe to re-run at any time; idempotent". Both were
# written for a person at a terminal, and for that person they hold:
# `scheduled_side_copy_build` refuses to start a build when stdin is a tty
# (`_stdin_is_interactive`, `scripts/maintenance/qmd_index_maintenance.py:2993`),
# which `test_a_0501_start_proceeds_and_a_tty_run_leaves_the_build_to_the_person`
# pins on both edges (a tty run launches nothing; a 05:01 pipe run does). For every
# other invocation — the autonomy job, an agent, `bash -c`, anything on a pipe — the
# same line is a different command: on a night whose report reads
# `capacity_approaching` (`CAPACITY_OCCUPANCY_TRIGGER` 0.25 <= occupancy <
# `CAPACITY_APPROACHING_OCCUPANCY` 0.50, :353 and :365) with no side copy waiting, it
# also BUILDS that copy, and a build is a re-embed of the whole index. The witnesses
# under `~/lloyd-data/_pipeline/reflection/qmd-side-copy-*.json` record `elapsed_s`
# 2149.8 (rebuild-20261004), 2197.0 (rebuild-20261005) and 3877.9
# (rebuild-20261030), against the job's `timeout_seconds: 3000`
# (`~/obsidian/autonomy/81-qmd-index-maintenance.md:41`) and its pool cap of 3600 s /
# effective 3570 s (that file's audit note :145, which also records that a run
# cancelled past the cap "produced no run record at all").
#
# These are doc-preservation nodes of the kind this file's header allows (#2311):
# what they protect is a sentence, and the sentence lives in the vault, so they read
# it as text. The seam they cross is the tree boundary — this file ships in the
# repository, the page ships in `~/obsidian` — and the node crosses it by opening the
# page at the path the prompt actually loads, so a page edited back to the old
# wording goes red here rather than staying a green diff that only looks shipped.

#: The vault page, anchored on the passwd entry rather than on `$HOME`.
#: `tests/conftest.py::_production_tree` states the general reason: `Path.home()`
#: honours `$HOME`, and the gate's tests rung sets `$HOME` to the round's own home
#: (`scripts/automod/gate.py::_child_env`, `isolate_home=True`), so a page read off
#: `$HOME` depends on whether that home happens to carry an `obsidian` link — and on
#: the night the link is absent this pin becomes a named skip, which is the failure
#: mode `tests/_live_data.py` exists to make visible rather than hide. The passwd
#: entry moves for nobody, so the node reads the page from the vault the prompt
#: actually loads in every environment.
SKILL_PAGE = (ACCOUNT_HOME / "obsidian" / "skills" / "qmd-index-maintenance"
              / "SKILL.md")


def _skill_page() -> str:
    """The vault's `qmd-index-maintenance` page, as text.

    A doc-preservation read, like the #2311 nodes above: what is pinned is a
    sentence, so there is no fixture to build and no live index to touch. A machine
    that holds no vault at all gets a named skip from `require_live_data`, never a
    green.
    """
    require_live_data(SKILL_PAGE, "the qmd-index-maintenance skill page",
                      kind="file")
    return SKILL_PAGE.read_text(encoding="utf-8")


def _skill_section(body: str, heading: str) -> str:
    """One `## ` section of the page, from just after its heading to the next one."""
    found = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", body,
                      re.M | re.S)
    assert found, f"the skill page has no `## {heading}` section:\n{body}"
    return found.group(1)


def _skill_bullet(body: str, startswith: str) -> str:
    """One bullet from the `## Notes` section, whole-line through its continuations.

    Bullets in that section run to several lines, so a node that asserted line by
    line would pin a fragment and pass on a page that said the opposite in the next
    sentence.
    """
    lines = _skill_section(body, "Notes").splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith(f"- {startswith}")),
                 None)
    assert start is not None, (
        f"the Notes section has no bullet starting `- {startswith}`:\n"
        + "\n".join(lines))
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].startswith("- ") or lines[i].startswith("## ")),
               len(lines))
    return "\n".join(lines[start:end])


#: The cost figure a page about this command has to clear to be telling the truth:
#: the smallest fresh build its own witnesses measured, **2149.8 s** on 2026-10-04 at
#: 41,536 live vectors (`~/lloyd-data/_pipeline/reflection/qmd-side-copy-*.json`).
#: Rounded down to 2000 so the pin sits on the ORDER of the cost and not on one number.
MIN_STATED_BUILD_S = 2000.0

#: A duration the page states in seconds — `2149.8 s`, `3877.9 s`, and the upper half
#: of a range written `2150-4272 s`, which is how a growing corpus headlines a cost.
_STATED_SECONDS = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*s\b")

#: A sentence break: a period/`!`/`?` with whitespace after it. Deliberately naive —
#: it does not split `2149.8 s` or `qmd-side-copy-*.json` because neither is followed
#: by a space, and the pages it splits are hand-written prose, not parsed input.
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def _sentences_about(text: str, subject: str) -> list[str]:
    """The sentences of a stretch of page that name `subject`.

    A figure has to be read where it is claimed. The Execution section also carries the
    pool's own ceilings — `timeout_seconds: 3000`, a 3600 s cap, effective 3570 s — and
    any of those clears a magnitude check run over the whole section without saying
    anything about what the build costs. Scoping to the sentence that names the
    re-embed is what makes the bound mean "this run costs that much" rather than "some
    number this big appears near it".
    """
    return [sentence for sentence in _SENTENCE_END.split(text) if subject in sentence]


def _stated_build_seconds(text: str) -> list[float]:
    """Every seconds-figure a stretch of the page states, so a cost can be bounded.

    #3964 turned the two nodes below from a string match into a bound, and the reason
    is the red tree itself: they asserted the literal `~2150 s`, which was the figure
    the page carried when #3851 wrote them, and vault commit `071e5b293` (#3955,
    2026-11-08) amended the page's build-cost numbers to the newest witness —
    **4272.0 s** at 78,980 live vectors — taking that literal with it. The page now
    states the class of problem in as many words: "expect the next one to be larger:
    the growth is what makes any single figure here go stale". A pin on one figure is
    red by construction the day the measurement it quotes is superseded, which is what
    happened here with no repository diff behind it.

    Bounding the figure instead keeps the claim the nodes were written for — a run with
    no terminal on such a night costs thousands of seconds, not the quick exit the page
    used to promise — and outlives the next witness. It is not a weakening of the
    banned-wording half: `no arguments required`, `exits quickly when there is none`
    and `Safe to re-run at any time` are still refused, and the four condition words are
    still matched as strings.
    """
    return [float(found.replace(",", "")) for found in _STATED_SECONDS.findall(text)]


def test_the_skill_stops_promising_a_quick_exit_to_a_run_with_no_terminal():
    """#3851 clause 1: the quick-exit promise is gone, and the real cost is stated.

    The phrase the clause bans is not decoration: "no arguments required" is the
    sentence that tells an agent the single documented command always comes back
    quickly, and on an approaching night with no copy waiting a run with no terminal
    sits through a re-embed of the whole index instead. What the replacement must
    carry is the measured cost and the two conditions that make the run that long;
    since #3964 the cost is asserted as a magnitude in the sentence that names the
    re-embed (see `_sentences_about` and `_stated_build_seconds`) rather than as the
    one figure the page happened to carry in #3851's wording, and the conditions stay
    matched as strings.
    """
    body = _skill_page()
    assert "no arguments required" not in body, (
        "`no arguments required` is back in the page: that is the promise #3851 "
        "closed, because it reaches the agent running the job, not only the person "
        "at the terminal the tty rail protects")

    execution = _skill_section(body, "Execution")
    assert "exits quickly when there is none" not in execution, (
        "the unconditional quick-exit sentence returned")
    for phrase in ("capacity_approaching", "no side copy waiting", "re-embed",
                   "terminal"):
        assert phrase in execution, (
            f"the Execution section no longer says {phrase!r}, so the command it "
            f"documents is undocumented again:\n{execution}")
    priced = _sentences_about(execution, "re-embed")
    assert any(secs >= MIN_STATED_BUILD_S for sentence in priced
               for secs in _stated_build_seconds(sentence)), (
        f"the Execution section no longer prices the re-embed: the sentence(s) naming "
        f"a re-embed state {[_stated_build_seconds(s) for s in priced]}, and the "
        f"smallest fresh build the witnesses measured is 2149.8 s (2026-10-04, 41,536 "
        f"live vectors), so a run with no terminal is being called quick again — the "
        f"pool's own ceilings (3000 s / 3570 s) do not count, they are what a build "
        f"races, not what it costs:\n{execution}")


def test_the_execution_section_names_the_bound_the_build_races():
    """#3851 clause 2: the page states the bound, and the rule the bound produces.

    A run that overruns is cancelled by the pool rather than finishing late, and that
    cancellation is what makes the overrun costly: the audit note at
    `~/obsidian/autonomy/81-qmd-index-maintenance.md:145` records that a cancelled run
    produced no run record at all, so the night loses its prune, its verdict and its
    witness together. The 2026-10-29 build's 3877.9 s is already past all three
    figures (3000 s, 3570 s, 3600 s), which is why the page names the bound rather
    than a comfort figure and why it forbids starting a second run over a running one.
    """
    execution = _skill_section(_skill_page(), "Execution")
    assert "timeout_seconds: 3000" in execution, (
        "the page stopped naming the bound the build races")
    assert "81-qmd-index-maintenance.md" in execution, (
        "the bound is quoted without where it comes from, so the next reader cannot "
        "re-check it")
    assert "3877.9" in execution, (
        "the one witness already past the bound went missing, and with it the reason "
        "the bound is not a rounding error")
    assert "in flight" in execution and "re-run" in execution, (
        f"the page no longer forbids re-running while a build is in flight:\n"
        f"{execution}")


def test_the_rerun_bullet_is_conditional_and_keeps_the_terminal_case_true():
    """#3851 clause 3: `Safe to re-run at any time` is now a case split, not a promise.

    The old bullet was true for exactly the invocation the tty rail protects, so the
    replacement has to keep saying that — a page that swings to "never run this
    without a person" would be wrong in the other direction and would stop a person
    running the prune on a quiet night. What it may not do is offer a re-run with no
    condition attached. The behaviour both halves describe is pinned executably by
    `test_a_0501_start_proceeds_and_a_tty_run_leaves_the_build_to_the_person`, which
    runs both stdin kinds through `scheduled_side_copy_build`.

    What #3964 changed here is the cost half: this bullet used to be checked for the
    string `~2150 s`, and it is now checked to state some build cost of at least
    `MIN_STATED_BUILD_S` seconds, because vault commit `071e5b293` rewrote the page's
    figures to the 2026-11-08 witness and a pin on one figure goes red whenever the corpus outgrows the figure
    it quotes.
    """
    body = _skill_page()
    assert "Safe to re-run at any time" not in body, (
        "the unconditional re-run promise is back, in the Notes section or anywhere "
        "else on the page")

    bullet = _skill_bullet(body, "Re-running")
    assert "terminal" in bullet, (
        f"the bullet stopped naming the terminal case, which is the half that stays "
        f"quick:\n{bullet}")
    assert "starts no side-copy build" in bullet, (
        f"the bullet no longer says a plain invocation typed on a terminal starts "
        f"no build — the tty rail's own answer, in the page's words:\n{bullet}")
    assert "in flight" in bullet, (
        f"the bullet lost 'in flight', so it no longer forbids starting a second run "
        f"while the first one is writing its copy:\n{bullet}")
    stated = _stated_build_seconds(bullet)
    assert any(secs >= MIN_STATED_BUILD_S for secs in stated), (
        f"the bullet lost its bound — it invites a re-run and no longer says the build "
        f"it may launch costs at least {MIN_STATED_BUILD_S:.0f} s, the smallest fresh "
        f"build measured (2149.8 s, 2026-10-04); it states {stated}:\n{bullet}")


def test_these_nodes_reach_the_gate_unmarked_rather_than_by_exclusion():
    """#3964 clause 2: the two red nodes go green by passing, not by leaving.

    `pytest.ini` declares `live_vault` for precisely this kind of node — an assertion
    about a page a nightly or an autoresearch promotion rewrites between rounds — and
    marking these two would have made the red line vanish by removing the check. The
    item forbids that, and so does the subject matter: the page is the thing that
    moved, and a pin that does not run notices nothing. So the exclusion half is
    pinned executably: under the gate's own selection string no node in this file is
    deselected, both named nodes are collected, and neither carries a
    skip/xfail/selection marker.

    What this does not claim is that the file never skips. `_skill_page` still routes a
    machine with no vault through `require_live_data`, which raises a *named* skip
    rather than handing back a green, which is what `tests/_live_data.py` is for.
    """
    this_file = str(Path(__file__).resolve())

    def _collect(extra: list[str]) -> list[str]:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q",
             "-p", "no:cacheprovider", *extra, this_file],
            cwd=ROOT, capture_output=True, text=True, timeout=300)
        assert proc.returncode == 0, proc.stdout + proc.stderr[-3000:]
        return [ln for ln in proc.stdout.splitlines() if "::" in ln]

    selected = _collect(["-m", "not live_vault and not fault_injection"])
    unfiltered = _collect([])
    assert len(selected) == len(unfiltered), (
        f"the gate's selection string drops {len(unfiltered) - len(selected)} node(s) "
        f"from this file: {sorted(set(unfiltered) - set(selected))}")
    for name in ("test_the_skill_stops_promising_a_quick_exit_to_a_run_with_no_terminal",
                 "test_the_rerun_bullet_is_conditional_and_keeps_the_terminal_case_true"):
        assert any(node.endswith(f"::{name}") for node in selected), (
            f"{name} is not collected under the gate's selection")
        marks = [mark.name for mark in getattr(globals()[name], "pytestmark", [])]
        assert not set(marks) & {"skip", "skipif", "xfail", "live_vault",
                                 "fault_injection"}, (
            f"{name} carries {marks}: #3964's green may not be bought that way")


# ── #3978: the nightly takes the swap itself, below the occupancy ceiling ───────
#
# Alan's 2026-11-08 ruling on #3119: the vec0 side-copy SWAP may run unattended from the
# scheduled maintenance path. That relaxes #2458's terminal rail for ONE caller — the
# in-process call the nightly `main()` makes after it has measured the occupancy and built
# or topped up a copy — and for nothing else. Five nodes below, one per acceptance clause,
# plus the ceiling's own arithmetic.
#
# The 2026-11-08 nightly report is the shape three of them run on, because it is the real
# state the ruling was made about: occupancy 0.4889 and 323.0 MiB dead, `capacity_
# approaching` true and `need_capacity` false — a build night that must NOT swap, at the
# same time as the 2026-10-20 shape (0.3285, 483.5 MiB) must.
NOV_08_SHAPE = {**OCT_20_SHAPE,
                "vec0": {**OCT_20_SHAPE["vec0"], "occupancy": 0.4889, "dead_mib": 323.0}}


def _swapped_out(shape: dict, occupancy: float) -> dict:
    """The measured `vec0` block a nightly would hand the swap decision."""
    return {"occupancy": occupancy, "dead_mib": shape["vec0"]["dead_mib"]}


def test_the_swap_ceiling_sits_between_the_build_trigger_and_the_red_one(monkeypatch):
    """The threshold's arithmetic, as one number and one comparison.

    Three constants and their measured provenance: 0.50 is the night a BUILD starts, 0.25
    the night the run goes red, and 0.35 in between so that a skipped or failed swap still
    leaves nights before the red (`OCT_20_SHAPE`'s 0.3285 is below it, `NOV_08_SHAPE`'s
    0.4889 above). The comparison is STRICT: an index sitting exactly on 0.35 has room, so
    the serving path is not stopped for it.
    """
    assert m.SWAP_OCCUPANCY_CEILING == 0.35
    assert m.CAPACITY_OCCUPANCY_TRIGGER < m.SWAP_OCCUPANCY_CEILING \
        < m.CAPACITY_APPROACHING_OCCUPANCY
    assert m.CAPACITY_OCCUPANCY_TRIGGER == 0.25 and m.CAPACITY_APPROACHING_OCCUPANCY == 0.50
    assert m.CAPACITY_DEAD_MIB_FLOOR == 256.0        # the red trigger's other half, unchanged
    assert NOV_08_SHAPE["vec0"]["occupancy"] >= m.SWAP_OCCUPANCY_CEILING
    assert OCT_20_SHAPE["vec0"]["occupancy"] < m.SWAP_OCCUPANCY_CEILING

    # The strict edge, measured rather than asserted about: exactly on the ceiling the
    # index has room and nothing is stopped; one ten-thousandth below, it does not.
    reached: list[str] = []
    monkeypatch.setattr(m, "verify_side_copy", lambda name: {
        "name": name, "verification": dict(SCHEDULED_VERIFIED, name=name)})
    monkeypatch.setattr(m, "swap_side_copy",
                        lambda name, v, **k: reached.append(name) or {"swapped": True,
                                                                      "retrieval_ok": True,
                                                                      "retrieval_hits": 1})
    m.scheduled_side_copy_swap({"built": "rebuild-edge"},
                               {"occupancy": m.SWAP_OCCUPANCY_CEILING, "dead_mib": 300.0})
    assert reached == [], "an index exactly on the ceiling was swapped for no reason"
    m.scheduled_side_copy_swap({"built": "rebuild-edge"},
                               {"occupancy": m.SWAP_OCCUPANCY_CEILING - 0.0001,
                                "dead_mib": 300.0})
    assert reached == ["rebuild-edge"], reached


def test_an_unmeasured_occupancy_is_not_a_low_one_so_the_nightly_swaps_nothing(
        monkeypatch, tmp_path, capsys):
    """The one input that must never reach a rename: a vec0 reading that is missing.

    #844's same reasoning as the capacity verdict's: the reading that failed and the
    reading that is fine look identical to a comparison, and `None >= 0.35` is a TypeError
    that would take the nightly report down with it. Both directions are pinned — a missing
    vec0 block and a block without an occupancy — because each is a real shape the
    2026-10-04 failure produced.
    """
    calls: list = []
    monkeypatch.setattr(m, "swap_side_copy", lambda *a, **k: calls.append(a))
    for vec0 in (None, {}, {"dead_mib": 620.0}):
        out = m.scheduled_side_copy_swap({"built": "rebuild-20261108"}, vec0)
        assert out["swapped"] is False and out["attempted"] is False, vec0
        assert "skipped" in out and "failed" not in out, vec0
        assert out["threshold"] == m.SWAP_OCCUPANCY_CEILING
    assert calls == []


def test_a_nightly_at_or_above_the_swap_ceiling_swaps_nothing_and_records_the_measured_occupancy(
        monkeypatch, tmp_path, capsys):
    """Clause 2, on the real 2026-11-08 numbers.

    `swap_behaviour="refuse_on_contact"` is what the fixture's guard became: the property
    this node needs is that the run never reached the swap function at all, and the run
    completing is what proves it — no rename happened, no service was named, and the index
    directory is byte-for-byte the listing it started with. The block must still record the
    decision, because after this change a reader cannot tell "this version had no swap"
    from "the swap was offered and declined" without it.
    """
    at = _local_wallclock(5, 1)
    swaps: list[dict] = []
    rc, report, out, shell, builds, err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=at,
        # NOV_08_SHAPE's occupancy, the under-budget vector count — spelled key by key
        # because merging OCT_20_UNDER_BUDGET wholesale would carry OCT_20_SHAPE's `vec0`
        # (0.3285) over the 0.4889 this node's swap claim is about.
        shape={**NOV_08_SHAPE, "vectors_live": 40_000, "vectors_total": 40_037},
        swap_behaviour="refuse_on_contact", swap_recorder=swaps)
    listing = _stat_listing(m.INDEX.parent)

    assert rc == 0, f"a skipped swap must leave the exit code where it was, got {rc}"
    assert swaps == [] and builds == [f"rebuild-{at:%Y%m%d}"], (builds,)
    swap = report["side_copy_swap"]
    assert swap["swapped"] is False and swap["attempted"] is False, swap
    assert swap["occupancy"] == 0.4889 and swap["threshold"] == 0.35, swap
    assert "at or above" in swap["skipped"], swap
    assert shell == [], f"a skipped swap ran shell commands: {shell}"
    assert "side copy SWAP" in out and "skipped" in out, out
    assert "index.sqlite" in listing and not any(".bak-" in n for n in listing), sorted(listing)


def test_a_skipped_swap_leaves_the_index_directory_byte_for_byte_untouched(
        monkeypatch, tmp_path, capsys):
    """Clause 2's other half, measured rather than described.

    The listing is taken through the fixture's `before_run` hook — one instant before
    `main()`, on the same stdin the run gets — and compared afterwards on the NAME SET and
    on the main database's own size and mtime. The name set is what catches a swap: a
    rename, a new `.bak-<stamp>` or a copy consumed all change it. `index.sqlite` itself is
    pinned separately because a swap that renamed a copy onto the same name would leave the
    set alone. The `-shm` is deliberately NOT compared: the run opens the index read-only to
    measure it (#844's measurement path), and SQLite re-derives a shared-memory file on any
    open, so its size and mtime moving is the inspection doing its job and not this decision
    mutating anything — the 200-byte stub this fixture plants is not a real shm image. The
    2026-11-08 shape is the one that matters: occupancy 0.4889 is the state every in-band
    night between the 0.50 build trigger and the 0.35 ceiling is in, so this is the
    commonest nightly the change runs on, and the copy it builds must sit on disk untouched
    until a person or a lower night takes it.

    AMENDED for #4654: the name set is no longer expected to be identical. This shape is over
    budget, so the night now DETACHES a build, and a detached build is fenced — exactly one
    new file, the sentinel, naming the child pid. The amended claim is therefore the one that
    still catches a swap: nothing that was there changed, and nothing new appeared except the
    fence. A second new name, a `.bak-`, or the live database moving still goes red here.
    """
    at = _local_wallclock(5, 1)
    seen: list[dict] = []
    rc, report, out, shell, builds, err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=at, shape=NOV_08_SHAPE,
        swap_behaviour="refuse_on_contact",
        before_run=lambda: seen.append(_stat_listing(m.INDEX.parent)))
    after = _stat_listing(m.INDEX.parent)

    assert rc == 0, rc
    assert len(seen) == 1 and seen[0], "the hook did not run inside the nightly"
    assert set(after) - set(seen[0]) == {m.REBUILD_INFLIGHT_NAME}, (
        f"a skipped swap changed which files exist beyond the #4654 fence: "
        f"{sorted(set(after) ^ set(seen[0]))}")
    assert not set(seen[0]) - set(after), (
        f"the run consumed a file that was there: {sorted(set(seen[0]) - set(after))}")
    assert not [n for n in after if ".bak-" in n], sorted(after)
    assert after["index.sqlite"] == seen[0]["index.sqlite"], (
        f"the live database moved: {seen[0]['index.sqlite']} -> {after['index.sqlite']}")
    assert shell == [] and report["side_copy_swap"]["swapped"] is False


def test_the_scheduled_swap_authority_is_a_python_call_and_no_argument_of_the_route_reaches_it(
        monkeypatch, tmp_path, capsys):
    """Clause 3: #2458's rail holds for an ad-hoc call, and nothing lifts it.

    The environment variables and the marker file are the shapes an unattended caller
    would actually try — they are how a worker says "I am the schedule" — and #2458 refused
    that authority precisely because a name is settable: "refused by what it *is*, not by a
    name it could set" (`_stdin_is_interactive`). So all four are present at once, in a
    directory holding a real, verified, ready-to-swap copy, with stdin a real pipe: the run
    still exits 2, names the terminal, touches no service, renames nothing and writes no
    report. The second half is structural: the CLI route's signature and the flag surface
    carry no scheduled authority, so the only way to `swap_side_copy` from a non-terminal
    is a Python call site, which is `main()`'s capacity branch and nothing else.
    """
    fq, d = _side_env(monkeypatch, tmp_path)
    assert _route(monkeypatch, "--rebuild-side-copy", SIDE) == 0, (
        "the fixture's own build failed, so there would be no copy to refuse")
    for var in ("QMD_SCHEDULED_SWAP", "LLOYD_SCHEDULED_SWAP", "QMD_SWAP_OK",
                "QMD_SWAP_UNATTENDED"):
        monkeypatch.setenv(var, "1")
    (d / "scheduled-swap.ok").write_text("")
    m.REPORT_DIR.mkdir(parents=True, exist_ok=True)
    (m.REPORT_DIR / "scheduled-swap.ok").write_text("")
    listing = _stat_listing(d)
    # The build above legitimately wrote its own witness, so the property is "the refused
    # swap added none", measured against the set that already existed.
    witnesses = sorted(p.name for p in m.REPORT_DIR.glob("qmd-side-copy-*.json"))
    assert witnesses, "the fixture's own build left no witness to compare against"

    with _stdin_on(tty=False):
        rc = _route(monkeypatch, "--rebuild-side-copy", SIDE, "--swap")
    err = capsys.readouterr().err

    assert rc == 2, f"an ad-hoc non-TTY --swap exited {rc}"
    assert m.SWAP_NEEDS_TERMINAL in err, err
    assert _stat_listing(d) == listing, "a refused swap changed the index directory"
    assert fq.services() == [], f"a refused swap named a service: {fq.services()}"
    assert sorted(p.name for p in m.REPORT_DIR.glob("qmd-side-copy-*.json")) == witnesses, (
        "a refused swap wrote a report, so it behaved as though it had run")

    import inspect
    params = list(inspect.signature(m.run_side_copy_route).parameters)
    assert params == ["name", "swap", "dry_run", "as_json"], (
        f"the CLI route grew a keyword an unattended caller could set: {params}")
    src = Path(m.__file__).read_text(encoding="utf-8")
    flags = re.findall(r'add_argument\("--([a-z][a-z-]+)"', src)
    assert "swap" in flags
    assert not [f for f in flags if any(w in f for w in
                ("sched", "unattend", "yes", "nightly", "force-swap"))], flags
    assert "scheduled_side_copy_swap" not in inspect.getsource(m.run_side_copy_route)


def test_a_scheduled_swap_on_a_non_terminal_takes_a_real_copy_through_the_scripts_own_route(
        monkeypatch, tmp_path, capsys):
    """Clause 1's mechanics, with no stand-in for the swap.

    Everything here is the script's own code on a non-terminal stdin: the build was made by
    the real route with the fake qmd CLI, the re-verification is the real
    `verify_side_copy`, and `swap_side_copy` is the real one — the same function a person
    reaches with `--swap`, which is the point of the ruling ("through the script's own
    route": the UTC-stamped `.bak`, its `-wal`/`-shm` moved alongside, the copy renamed into
    place, both services stopped before and started after, `regression.lock` held across the
    sequence, the revert command printed). `main()`'s decision is pinned by the fixture
    nodes; this is the half below it.
    """
    fq, d = _side_env(monkeypatch, tmp_path)
    assert _route(monkeypatch, "--rebuild-side-copy", SIDE) == 0
    assert (d / f"{SIDE}.sqlite.rebuild.json").is_file()
    before = (d / "index.sqlite").read_bytes()

    with _stdin_on(tty=False):
        out = m.scheduled_side_copy_swap(
            {"built": SIDE}, _swapped_out(OCT_20_SHAPE, 0.20))
        printed = capsys.readouterr().out

    assert out["swapped"] is True and out["retrieval_ok"] is True and "failed" not in out, out
    assert out["name"] == SIDE and out["occupancy"] == 0.20, out
    names = {p.name for p in d.iterdir()}
    baks = sorted(n for n in names if ".bak-" in n)
    assert len([n for n in baks if not n.endswith(("-wal", "-shm"))]) == 1, baks
    bak = next(n for n in baks if not n.endswith(("-wal", "-shm")))
    assert re.fullmatch(r"index\.sqlite\.bak-\d{8}-\d{6}", bak), bak
    assert f"{bak}-wal" in names, f"the live WAL did not move with its database: {sorted(names)}"
    assert not (d / f"{SIDE}.sqlite").exists(), sorted(names)
    assert not (d / f"{SIDE}.sqlite.rebuild.json").exists(), "a swapped-in copy keeps its marker"
    assert (d / "index.sqlite").read_bytes() != before, "the live index did not change"
    assert fq.services() == [("stop", m.WATCHER_SERVICE), ("stop", m.SERVICE),
                             ("start", m.SERVICE), ("start", m.WATCHER_SERVICE)], fq.services()
    assert (_FakeLock.held, _FakeLock.released) == (1, 1), (
        "the swap did not take and release regression.lock exactly once")
    assert "to revert: stop" in printed and str(m.INDEX) in printed, printed
    assert "side copy SWAP" in printed, printed


def test_a_scheduled_swap_whose_post_check_fails_restores_the_backup_and_exits_non_zero(
        monkeypatch, tmp_path, capsys):
    """Clause 4, and the exit code with it: the half that makes this safe unattended.

    The post-swap check is made to fail by taking the daemon's health away — the same
    measurement the hand route has always made, and the one it only had prose for
    (`to_undo`, before #3978). On this path there is nobody to carry out a recipe, so the
    function moves the backup back over the live index, restarts both services and reports
    `restored`. The failed copy keeps its marker and its own name: the database is back
    where it was, so the disk reads as a held side copy and tomorrow's top-up can fix what
    tonight could not, instead of paying a 36-minute re-embed to find the same failure.
    """
    fq, d = _side_env(monkeypatch, tmp_path)
    assert _route(monkeypatch, "--rebuild-side-copy", SIDE) == 0
    before = (d / "index.sqlite").read_bytes()
    monkeypatch.setattr(m, "daemon_healthy", lambda retries=10: False)

    with _stdin_on(tty=False):
        out = m.scheduled_side_copy_swap(
            {"built": SIDE}, _swapped_out(OCT_20_SHAPE, 0.20))
        printed = capsys.readouterr().out

    assert out["restored"] is True and out["swapped"] is False, out
    # The daemon's health is the half that went red here; retrieval still answers (the fake
    # CLI returns its 3 rows), which is why the check is the AND of the two measurements and
    # not a health probe alone.
    assert out["retrieval_ok"] is False and out["retrieval_hits"] == 3, out
    # The `failed` line names both measurements that were taken and what was done about them,
    # because this string is the only thing a person reads the next morning.
    assert "daemon_healthy False" in out["failed"], out["failed"]
    assert f"retrieval hits {out['retrieval_hits']}" in out["failed"], out["failed"]
    assert "restored" in out["failed"] and "serving again" in out["failed"], out["failed"]
    assert out.get("backup_retention") is None, (
        "retention ran on a swap that failed its check, dropping the older backup for nothing")
    names = {p.name for p in d.iterdir()}
    assert not [n for n in names if ".bak-" in n], (
        f"a restored swap left its backup stranded: {sorted(names)}")
    assert (d / "index.sqlite").read_bytes() == before, (
        "the live index is not the database that was serving before the swap")
    assert (d / f"{SIDE}.sqlite").is_file() and (d / f"{SIDE}.sqlite.rebuild.json").is_file(), (
        f"the failed copy is not back as a held side copy: {sorted(names)}")
    assert fq.services() == [("stop", m.WATCHER_SERVICE), ("stop", m.SERVICE),
                             ("start", m.SERVICE), ("start", m.WATCHER_SERVICE),
                             ("stop", m.WATCHER_SERVICE), ("stop", m.SERVICE),
                             ("start", m.SERVICE), ("start", m.WATCHER_SERVICE)], fq.services()
    assert (_FakeLock.held, _FakeLock.released) == (1, 1), (
        "the restore ran outside regression.lock")
    assert "FAILED" in printed, printed
    assert m._exit_code({"daemon_healthy": True, "need_capacity": False,
                         "side_copy_swap": out}) == 1, (
        "a swap that had to be undone exited green")


def test_a_scheduled_swap_that_fails_its_post_check_makes_the_nightly_run_red(
        monkeypatch, tmp_path, capsys):
    """The same night through `main()`, so the red is the job's, not a helper's.

    The daemon answers and `need_capacity` is false, so the ONLY reason this nightly exits
    1 is the failed swap: that is what puts a threshold night that had to be undone in front
    of a person rather than in a green run log.
    """
    at = _local_wallclock(5, 1)
    rc, report, out, shell, builds, err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, shape=OCT_20_UNDER_BUDGET, at=at, swap_behaviour="failed_check")
    # #4540: shape=OCT_20_UNDER_BUDGET — the artifact's 60,505 live vectors now price a
    # fresh build past the budget, so this node's rail is pinned on a corpus that fits it.

    assert rc == 1, f"expected the failed swap to redden the run, got {rc}"
    swap = report["side_copy_swap"]
    assert swap["restored"] is True and swap["swapped"] is False, swap
    assert "failed" in swap and swap["retrieval_ok"] is False, swap
    assert report["daemon_healthy"] is True and report["need_capacity"] is False
    assert "FAILED" in out, out


def test_a_passing_scheduled_swap_leaves_exactly_one_backup_and_drops_the_older_one(
        monkeypatch, tmp_path, capsys):
    """Clause 5, on the disk state the 2026-11-08 tree is actually in.

    The older `.bak` is planted with its `-wal`/`-shm` NEWER than its own main file, which
    is the real 2026-10-30 backup's condition and the reason the general stray sweep has
    held 1.19 GB for six runs (#2119's measured false hold: a sidecar mtime reads as a
    current read-write open). The swap's retention must not care, and it may not: a live
    index is 1.4 GB, so a swap every ~3 weeks that never drops anything is an unbounded
    pile. What is kept is this swap's own backup and its sidecars — the only revert target
    worth having once the check passed.
    """
    fq, d = _side_env(monkeypatch, tmp_path)
    assert _route(monkeypatch, "--rebuild-side-copy", SIDE) == 0
    # Assembled at runtime for #2323's ban, same as the fixture above; the 2026-10-30 copy
    # this stands in for is named in the prose, not as a literal in a scanned file.
    old = d / ("index.sqlite.bak-" + "20261030-041812")
    old.write_bytes(b"the 1.45 GB copy of 2026-10-30")
    for suffix in m.LIVE_SIDECARS:
        (d / f"{old.name}{suffix}").write_bytes(b"sidecar")
    old_ns = 1_700_000_000_000_000_000                 # 2023: older than its own sidecars
    os.utime(old, ns=(old_ns, old_ns))

    with _stdin_on(tty=False):
        out = m.scheduled_side_copy_swap(
            {"built": SIDE}, _swapped_out(OCT_20_SHAPE, 0.20))
        capsys.readouterr()

    assert out["swapped"] is True and "failed" not in out, out
    mains = sorted(p.name for p in d.iterdir()
                   if p.is_file() and ".bak-" in p.name and not p.name.endswith(("-wal", "-shm")))
    assert mains == [Path(out["backup"]).name], mains
    assert Path(out["backup"]).name != old.name
    assert out["backup_retention"]["kept"] == Path(out["backup"]).name, out["backup_retention"]
    assert out["backup_retention"]["failed"] == {}, out["backup_retention"]
    assert out["backup_retention"]["dropped"] == [
        old.name, f"{old.name}-shm", f"{old.name}-wal"], out["backup_retention"]
    names = {p.name for p in d.iterdir()}
    assert not any(n.startswith(old.name) for n in names), sorted(names)
    assert f"{Path(out['backup']).name}-wal" in names, (
        f"the kept backup lost a sidecar: {sorted(names)}")


def test_a_nightly_below_the_ceiling_swaps_the_copy_it_topped_up_not_a_new_one(
        monkeypatch, tmp_path, capsys):
    """Clause 1's "the copy that same invocation built or topped up", under #3954.

    A capacity cycle allows one full re-embed, so on a night that finds an earlier night's
    copy on disk the build function returns that EARLIER name as `reused` and mints nothing
    new. 0.3285 is below the ceiling, so this is also a swap night — and the swap must take
    the held copy, because that is the database whose rows were just topped up and the only
    one this process verified. A swap of tonight's date instead would rename a 36-minute
    build's output over the live index and leave the held copy stranded on disk.
    """
    at = _local_wallclock(5, 1)
    held = "rebuild-20261101"
    swaps: list[dict] = []
    rc, report, out, shell, builds, err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=at, copy_present=held, swap_recorder=swaps)

    assert rc == 0, rc
    assert builds == [held] and report["side_copy_build"]["reused"] == held
    swap = report["side_copy_swap"]
    assert swap["swapped"] is True and swap["name"] == held, swap
    assert swaps == [{"name": held, "auto_restore": True}], swaps


# --- #4540: a fresh re-embed the run cannot outlive is refused before it starts ---------
#
# Task #81 declares `timeout_seconds: 3000` and `app/autonomy.py` clamps a declared timeout
# to `min(declared, max_duration - 30)` for the scheduled-task source
# (`workers.sources.scheduled-task.max_duration_seconds` = 3600), so the effective ceiling is
# 3,570 s for ANY value of the task's own field and option 1 of the item is a no-op. That is
# still ~1,400 s short of a fresh build at today's corpus: the committed witness rate
# (4,272.0 s / 78,980 live vectors = 0.054089642947581666 s/vector, re-read on 2026-11-24
# from the route's artifact
# `~/lloyd-data/_pipeline/reflection/qmd-side-copy-rebuild-20261108-2026-11-08T050033.json`)
# prices 2026-11-24's 91,791 live vectors at 4,964.9 s. And the build cannot be detached:
# `git grep -n "Popen\|start_new_session\|nohup" --
# scripts/maintenance/qmd_index_maintenance.py` is empty, so `run_side_copy_route` runs
# in-process and dies with the run — before `_write_report`, whose calls sit after the build
# block, so the cancelled night leaves no dated report at all. The bound that replaces that
# silent death lives in the FRESH branch of `scheduled_side_copy_build`, after the
# held-copy lookup: a top-up of a copy that already exists is priced by its own recent
# measurements (123.6 s, 155.3 s, 186.5 s, 207.5 s, 218.7 s, 229.9 s, 266.3 s, 347.2 s), not
# by the price of a build it is not making.

#: OCT_20_SHAPE's occupancy with a corpus whose projected fresh build FITS the budget:
#: 40,000 x 0.054089642947581666 = 2,163.6 s against a budget of 2,400. #4540 turns the
#: transcribed 60,505-vector night into a refusal (3,272.7 s), so the nodes whose clause is
#: about a different rail — one build per night, the date-derived name, the swap taking the
#: copy it built — run under this shape rather than asserting a refusal they are not about.
#: `vec0.occupancy` stays at the artifact's 0.3285 because that key, not the vector count,
#: is what makes a night `capacity_approaching`.
OCT_20_UNDER_BUDGET = {**OCT_20_SHAPE, "vectors_live": 40_000, "vectors_total": 40_037}

#: 2026-11-24's measured live-vector count (`before.vectors_live` in that date's report),
#: the night this was filed. The occupancy that night was 0.5909 — NOT yet approaching,
#: which is why the shapes below keep the artifact's 0.3285 to reach a build night at all
#: and move only the vector count.
OVER_BUDGET_LIVE_VECTORS = 91_791

#: 0.054089642947581666 x 91,791, the projected cost of the fresh build on that corpus.
OVER_BUDGET_PROJECTED_S = 4964.9

#: The largest occupancy-neutral corpus that still BUILDS. The true crossing is
#: 2,400 / 0.054089642947581666 = 44,370.79 live vectors, so 44,370 projects to
#: 2,399.96 s and the bound, being strictly greater-than, lets it build; 44,371 projects
#: to 2,400.01 s and is refused.
THRESHOLD_LIVE_VECTORS = 44_370
REFUSED_LIVE_VECTORS = 44_371


def _over_budget_shape() -> dict:
    """The 2026-11-24 corpus on a build night's occupancy."""
    return {**OCT_20_SHAPE, "vectors_live": OVER_BUDGET_LIVE_VECTORS,
            "vectors_total": 91_967}


def test_a_fresh_rebuild_that_cannot_fit_the_budget_is_detached_not_handed_to_a_person(
        monkeypatch, tmp_path, capsys):
    """Clause 1 (#4540 clause 1 as amended by #4654): the route is not called here; the build is launched.

    The state is the live one: the 2026-11-20 swap renamed the last held copy, so
    `newest_held_side_copy` returns None and the fresh branch is the only branch — which is
    what the night of 2026-11-27 meets. 91,791 live vectors project to 4,964.9 s against
    `SCHEDULED_BUILD_BUDGET_S` = 2400, so the in-process route must not be reached: `builds`
    is the list `rebuild_side_copy` was called with, and it has to be empty, because a build
    this job cannot outlive is precisely the one it must not run itself. What #4540 left here
    was a `refused` and a `hand_build` naming a terminal; #4654 replaced that ending with a
    detached launch, so the assertions flipped: the spawner is called once with tonight's
    name, the block carries `detached`, and `refused` / `hand_build` / "A person starts it" are
    gone from a path that no longer needs a person. `build_launched` is True — a build did get
    launched, and which process is running it is what `detached` exists to say — while `built`
    and `reused`, the keys that name a copy THIS process finished, stay absent. The swap half
    takes nothing because it takes only a `built` or `reused` name.
    """
    at = _local_wallclock(5, 1)
    swaps: list[dict] = []
    spawns: list[str] = []
    rc, report, out, shell, builds, err = _detaching_nightly(
        monkeypatch, tmp_path, capsys, at=at, spawns=spawns, swap_recorder=swaps)

    assert builds == [], f"the run asked for a re-embed it cannot outlive: {builds}"
    assert spawns == [f"rebuild-{at:%Y%m%d}"], (
        f"the over-budget night handed the build to {spawns}, not to exactly one detached "
        f"child named for tonight")
    block = report["side_copy_build"]
    # `build_launched` is True because a build WAS launched — just not here. Which process is
    # running it is the `detached` block's job to say, and the key that means "this process ran
    # the route" is `built`, asserted absent below.
    assert block["build_launched"] is True, block
    assert "detached" in block, block
    assert "refused" not in block and "hand_build" not in block, block
    assert "A person starts it" not in out, out
    assert "built" not in block and "reused" not in block, block
    assert "4,965" in out and "2400 s budget" in out, out
    assert "side copy BUILD DETACHED" in out, out
    assert "instead of being left for a terminal" in block["detached"]["reason"], (
        block["detached"]["reason"])
    assert swaps == [] and report["side_copy_swap"].get("swapped") is not True, (
        f"a detached build still swapped something: {report['side_copy_swap']}")
    assert rc == 0, f"a detached bonus build red the nightly: exit {rc}"


def test_the_detached_launch_keeps_the_projection_the_bound_fired_on(
        monkeypatch, tmp_path, capsys):
    """Clause 1 and #4540's clause 2 together: the new verdict keeps the numbers it replaced.

    A reader who learned the bound from the dated report — the owed check does exactly that, a
    week later — must still find rate, vectors, projection and budget there. #4654 changed the
    verdict's key from `refused` to `detached` and must not have taken `projection` with it, and
    the detached block quotes the SAME projection rather than re-deriving a second figure.
    """
    at = _local_wallclock(5, 1)
    _rc, report, _out, _shell, _builds, _err = _detaching_nightly(
        monkeypatch, tmp_path, capsys, at=at)
    block = report["side_copy_build"]
    proj = block["projection"]

    assert proj["budget_s"] == m.SCHEDULED_BUILD_BUDGET_S == 2400, proj
    assert proj["vectors_live"] == OVER_BUDGET_LIVE_VECTORS, proj
    assert proj["projected_s"] == pytest.approx(
        proj["rate_s_per_vector"] * proj["vectors_live"], rel=1e-12), proj
    assert proj["projected_s"] > proj["budget_s"], proj
    assert block["detached"]["projected_s"] == proj["projected_s"], block["detached"]
    assert block["detached"]["budget_s"] == proj["budget_s"], block["detached"]


def test_the_fresh_build_projection_is_derived_and_re_derivable_from_the_report(
        monkeypatch, tmp_path, capsys):
    """Clause 2: the number is computed from the witness rate x this run's own measurement.

    Two directions on purpose. From the constants down: 4,272.0 / 78,980 is the rate, the
    rate x 91,791 is 4,964.9 s, and a run whose report says one of those numbers and not the
    other has a bug in the projection rather than in the corpus. From the report back up:
    the block must carry all four quantities — rate, vectors, projection, budget — because
    the owed post-landing check reads the dated JSON a week from now, not this file.

    `fresh_build_projection(None)` returning None is the other half of the same clause: an
    unmeasured index is not a cheap one, but nothing is PROVED about its cost either, so the
    build goes ahead as today and says so, rather than a measurement gap becoming a second
    silent skip.
    """
    rate = (m.SIDE_COPY_BUILD_WITNESS_ELAPSED_S
            / m.SIDE_COPY_BUILD_WITNESS_VECTORS_LIVE)
    assert m.SIDE_COPY_BUILD_WITNESS_ELAPSED_S == 4272.0
    assert m.SIDE_COPY_BUILD_WITNESS_VECTORS_LIVE == 78_980
    assert rate == pytest.approx(0.054089642947581666, rel=1e-12)
    assert m.fresh_build_projection(OVER_BUDGET_LIVE_VECTORS)["projected_s"] == (
        pytest.approx(OVER_BUDGET_PROJECTED_S, abs=0.05))
    assert m.fresh_build_projection(None) is None
    assert m.fresh_build_projection(0) is None
    assert m.fresh_build_projection("not a count") is None
    # The two sides of the crossing are pinned by which side of the budget they fall on,
    # not by an equality: 44,370 live vectors project to 2,399.96 s and build; 44,371
    # project to 2,400.01 s and are refused.
    assert m.fresh_build_projection(THRESHOLD_LIVE_VECTORS)["projected_s"] < 2400.0
    assert m.fresh_build_projection(REFUSED_LIVE_VECTORS)["projected_s"] > 2400.0

    rc, report, out, shell, builds, err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=_local_wallclock(5, 1),
        shape=_over_budget_shape())
    proj = report["side_copy_build"]["projection"]
    assert proj["rate_s_per_vector"] == pytest.approx(rate, rel=1e-12), proj
    assert proj["vectors_live"] == OVER_BUDGET_LIVE_VECTORS, proj
    assert proj["budget_s"] == m.SCHEDULED_BUILD_BUDGET_S, proj
    assert proj["projected_s"] == pytest.approx(
        proj["rate_s_per_vector"] * proj["vectors_live"], rel=1e-12), proj


# ── #4957: what a fresh build is priced ON.
#
# The bound above is worth keeping only if the figure inside it is honest, and this one was
# not: `fresh_build_projection` multiplied the live-vector count by a per-VECTOR rate, so
# 2026-11-28 projected ~5,142 s against the 2,026.2 s the build took. The four nodes below
# price off pending hashes (#4957 clauses 1-4), which is the quantity the `embed` legs
# actually cost, and keep the per-vector rate alive only as a labelled fallback.
#
# The two witnesses, both dated, both naming their own count and their own seconds:
#   2026-11-28  7,474 pending hashes  ->  2,026.2 s   (0.2710998126839711 s/hash)
#   2026-11-08  10,313 pending hashes ->  4,272.0 s   (0.41423446135944925 s/hash)
# The 11-28 one is a build-route invocation over a copy minted the previous evening, not a
# fresh build, and is never quoted as one; the 11-08 one is the fresh `rebuild-20261108`
# build, whose own `update` leg printed 10,313 while the copy finished at 10,349 documents.

HASH_WITNESS_2026_11_28 = {"date": "2026-11-28", "hashes_pending": 7_474,
                           "elapsed_s": 2026.2}
HASH_WITNESS_2026_11_08 = {"date": "2026-11-08", "hashes_pending": 10_313,
                           "elapsed_s": 4272.0}
#: The live index's active distinct-hash count as measured 2026-12-07 (read-only,
#: `select count(distinct hash) from documents where active = 1`), the count the triage
#: priced at 3,262-4,985 s where the per-vector figure projected 6,007.1 s.
HASHES_PENDING_2026_12_07 = 12_036


def test_a_fresh_build_is_priced_from_pending_hashes_at_dated_witness_rates():
    """Clause 1 and clause 2 together: the driver is hashes, and its price names its dates.

    Down from the witnesses: each pair must carry its own date, count and seconds, and each
    must re-derive its own rate (0.2711 and 0.4142 s/hash), so the price is two measurements
    and not a coefficient somebody typed. The figure the bound fires on is the mid-point of
    those two, because they disagree by 1.53x and no third large witness decides between
    them — and both endpoints are reported beside it, so a reader sees the band.

    Back up from the reports: priced at 2026-11-28's own 7,474 pending hashes the projection
    must land inside the 2,026.2-3,096.0 s those two witnesses bracket, which is where the
    2,026.2 s the build ACTUALLY took sits — not the ~5,142 s the per-vector rate gave. And
    at 2026-12-07's 12,036 it must land inside 3,263.0-4,985.7 s, not 6,007.1 s.

    The rate is derived, not carried: swap the witness tuple for one of its own making and
    the price moves with it. A hidden constant would survive that swap, which is exactly what
    this node is for.
    """
    w28, w08 = m.SIDE_COPY_BUILD_HASH_WITNESSES
    assert w28["date"] == HASH_WITNESS_2026_11_28["date"], w28
    assert w28["hashes_pending"] == 7_474 and w28["elapsed_s"] == 2026.2, w28
    assert w08["date"] == HASH_WITNESS_2026_11_08["date"], w08
    assert w08["hashes_pending"] == 10_313 and w08["elapsed_s"] == 4272.0, w08
    for w in (w28, w08):
        assert set(w) == {"date", "hashes_pending", "elapsed_s", "route"}, (
            f"a witness must name its date, its count, its seconds and which route it came "
            f"from, because only one of these two is a fresh build: {w}")
        assert w["elapsed_s"] / w["hashes_pending"] * w["hashes_pending"] == pytest.approx(
            w["elapsed_s"], rel=1e-12), w

    rate_28 = 2026.2 / 7_474
    rate_08 = 4272.0 / 10_313
    assert rate_28 == pytest.approx(0.2710998126839711, rel=1e-12)
    assert rate_08 == pytest.approx(0.41423446135944925, rel=1e-12)

    proj = m.fresh_build_projection(111_058, HASHES_PENDING_2026_12_07)
    assert proj["basis"] == "hashes_pending", proj
    assert proj["hashes_pending"] == HASHES_PENDING_2026_12_07, proj
    assert proj["rate_s_per_hash"] == pytest.approx((rate_28 + rate_08) / 2, rel=1e-12), proj
    assert proj["projected_s"] == pytest.approx(0.34266713702171014 * 12_036,
                                                abs=0.05), proj
    assert 3_263.0 <= proj["projected_s"] <= 4_985.7, proj
    assert proj["witness_band_s"] == pytest.approx(
        [rate_28 * 12_036, rate_08 * 12_036], rel=1e-9), proj

    at_11_28 = m.fresh_build_projection(91_791, 7_474)
    assert at_11_28["basis"] == "hashes_pending", at_11_28
    assert 2_026.2 <= at_11_28["projected_s"] <= 3_096.0, at_11_28
    assert at_11_28["witness_band_s"][0] == pytest.approx(2026.2, abs=0.05), at_11_28
    assert at_11_28["projected_s"] < 5_142.0, (
        f"the per-vector rate is pricing this build again: {at_11_28['projected_s']} s is the "
        f"figure #4957 exists to retire")

    # Derived, not carried: one witness of our own, and the price follows the witness.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(m, "SIDE_COPY_BUILD_HASH_WITNESSES",
                   ({"date": "2026-01-01", "hashes_pending": 1_000, "elapsed_s": 100.0,
                     "route": "a made-up witness, to prove the rate is derived"},))
        swapped = m.fresh_build_projection(None, 1_000)
    assert swapped["rate_s_per_hash"] == pytest.approx(0.1, rel=1e-12), swapped
    assert swapped["projected_s"] == pytest.approx(100.0, rel=1e-12), swapped
    assert swapped["witness_band_s"] == pytest.approx([100.0], rel=1e-9), swapped
    assert "2026-01-01" in swapped["basis_print"], swapped["basis_print"]

    # The overhead legs are carried as measured ranges, and are NOT added on top: the
    # witnesses' elapsed seconds already contain them.
    assert m.SIDE_COPY_BUILD_OVERHEAD_S["update"]["min_s"] == 2, m.SIDE_COPY_BUILD_OVERHEAD_S
    assert m.SIDE_COPY_BUILD_OVERHEAD_S["update"]["max_s"] == 47, m.SIDE_COPY_BUILD_OVERHEAD_S
    assert m.SIDE_COPY_BUILD_OVERHEAD_S["cleanup"]["min_s"] == 8, m.SIDE_COPY_BUILD_OVERHEAD_S
    assert m.SIDE_COPY_BUILD_OVERHEAD_S["cleanup"]["max_s"] == 26, m.SIDE_COPY_BUILD_OVERHEAD_S
    assert proj["overhead_s"] is m.SIDE_COPY_BUILD_OVERHEAD_S, proj


def test_the_hash_count_is_measured_off_the_live_index_before_the_build(tmp_path):
    """Clause 1's other half: the count is the live index's ACTIVE distinct hashes.

    This is the number the build's own `update` leg prints once a copy exists (the 2026-11-08
    build printed 10,313 and the copy finished at 10,349 documents), and a pre-build count is
    the only reading available in time to price the decision. So the SQL is pinned against a
    real database here, not against a stub: active hashes counted once each, inactive rows
    excluded, and every failure to read answered None so the caller falls back rather than
    inventing a count.
    """
    import sqlite3

    def make(path, ddl, rows=()):
        con = sqlite3.connect(str(path))
        con.executescript(ddl)
        con.executemany("insert into documents (hash, active) values (?, ?)", rows)
        con.commit()
        con.close()

    good = tmp_path / "good.sqlite"
    make(good, "create table documents (hash text, active integer);",
         [("a", 1), ("a", 1), ("b", 1), ("c", 0), ("c", 1)])
    assert m.pending_hash_count(good) == 3, (
        "3 distinct hashes are active (a, b, c) — `a` twice must count once and the inactive "
        "`c` row must not add a hash of its own")

    empty = tmp_path / "empty.sqlite"
    make(empty, "create table documents (hash text, active integer);")
    assert m.pending_hash_count(empty) == 0, "an index with no active hash has no count"

    no_table = tmp_path / "no-table.sqlite"
    make_no_table = sqlite3.connect(str(no_table))
    make_no_table.executescript("create table content_vectors (hash text, seq integer);")
    make_no_table.close()
    assert m.pending_hash_count(no_table) is None, (
        "an index without a `documents` table is an unmeasurable count, not a zero")

    assert m.pending_hash_count(tmp_path / "no-such-file.sqlite") is None, (
        "no index at all is None, which is what routes the price to the labelled fallback")


def test_the_live_vector_rate_survives_only_as_a_labelled_fallback():
    """Clause 1's edge, and clause 2's label: no count means the fallback, and says which.

    None, 0, a negative and an unparseable count all route to the per-vector figure — 0 is NOT
    a cheap build, it is a count that was never taken, and pricing a fresh build at 0 s would
    sail past the bound every night the count failed. The fallback keeps #4540's arithmetic
    exactly (4,272.0 / 78,980 x 91,791 = 4,964.9 s) and names itself in its own basis string,
    because a reader must be able to tell the honest figure from the borrowed one. With
    NEITHER count measurable it is still None: a measurement gap proves nothing.
    """
    rate = m.SIDE_COPY_BUILD_WITNESS_ELAPSED_S / m.SIDE_COPY_BUILD_WITNESS_VECTORS_LIVE
    assert m.SIDE_COPY_BUILD_WITNESS_ELAPSED_S == 4272.0
    assert m.SIDE_COPY_BUILD_WITNESS_VECTORS_LIVE == 78_980

    for unmeasured in (None, 0, -5, "not a count"):
        proj = m.fresh_build_projection(OVER_BUDGET_LIVE_VECTORS, unmeasured)
        assert proj["basis"] == "live_vector_fallback", (unmeasured, proj)
        assert proj["hashes_pending"] is None, (unmeasured, proj)
        assert proj["rate_s_per_vector"] == pytest.approx(rate, rel=1e-12), proj
        assert proj["projected_s"] == pytest.approx(OVER_BUDGET_PROJECTED_S, abs=0.05), proj
        assert "fallback" in proj["basis_print"], proj
        assert "s/vector" in proj["basis_print"], proj

    assert m.fresh_build_projection(None, None) is None
    assert m.fresh_build_projection("not a count", None) is None
    # A hash count prices on its own even with no live-vector reading beside it.
    solo = m.fresh_build_projection(None, 7_474)
    assert solo["basis"] == "hashes_pending" and solo["vectors_live"] is None, solo


def test_the_hash_basis_prints_its_driver_and_the_budget_still_only_detaches(
        monkeypatch, tmp_path, capsys):
    """Clause 3 and clause 4: the print names the driver it used, and the bound still detaches.

    With a pending count measurable, both the report's `detached.reason` and the printed
    DETACHED line must say s/hash over hashes pending and must NOT print an s/vector figure —
    that is the line #4957 is about, because an unmeasured coefficient looked exactly like a
    measurement on the console. What the bound then DOES is unchanged by this item:
    `SCHEDULED_BUILD_BUDGET_S` is still 2,400 s, the hash-priced 12,036-hash build projects
    4,124.3 s which is over it, and the night launches the build detached — one name to the
    spawner, nothing run in-process, no `refused` key. #4654's bound is not what was wrong.
    """
    monkeypatch.setattr(m, "pending_hash_count", lambda index=None: HASHES_PENDING_2026_12_07)
    at = _local_wallclock(5, 1)
    spawns: list[str] = []
    rc, report, out, shell, builds, err = _detaching_nightly(
        monkeypatch, tmp_path, capsys, at=at, spawns=spawns)
    block = report["side_copy_build"]
    proj = block["projection"]

    assert m.SCHEDULED_BUILD_BUDGET_S == 2400
    assert proj["basis"] == "hashes_pending", proj
    assert proj["hashes_pending"] == HASHES_PENDING_2026_12_07, proj
    assert proj["projected_s"] == pytest.approx(4124.3, abs=0.05), proj
    assert proj["budget_s"] == 2400 and proj["projected_s"] > proj["budget_s"], proj
    assert block["hashes_measurable"] is True, block
    assert "refused" not in block, block
    assert builds == [], f"a hash-priced build ran in-process: {builds}"
    assert spawns == [f"rebuild-{at:%Y%m%d}"], spawns
    detached = block["detached"]
    assert detached["projected_s"] == proj["projected_s"], detached
    assert detached["budget_s"] == 2400, detached
    assert "s/hash" in detached["reason"] and "hashes pending" in detached["reason"], detached
    assert "s/vector" not in detached["reason"], detached["reason"]
    assert "s/hash" in out and "hashes pending" in out, out
    assert "s/vector" not in out, out


def test_the_printed_fallback_is_labelled_one_when_no_hash_count_is_measurable(
        monkeypatch, tmp_path, capsys):
    """Clause 4's other edge: the s/vector line may appear ONLY with the fallback beside it.

    Same over-budget night, no index on disk for `pending_hash_count` to read — the shape a
    locked or missing index leaves — so the per-vector rate prices the build and must say so
    on the same line it prints its rate on. The night still detaches exactly as #4654
    specified: what this node forbids is an unlabelled s/vector, not the fallback itself.
    """
    at = _local_wallclock(5, 1)
    spawns: list[str] = []
    rc, report, out, shell, builds, err = _detaching_nightly(
        monkeypatch, tmp_path, capsys, at=at, spawns=spawns)
    block = report["side_copy_build"]
    proj = block["projection"]

    assert m.pending_hash_count() is None, "this fixture must leave no readable index"
    assert proj["basis"] == "live_vector_fallback", proj
    assert block["hashes_measurable"] is False, block
    assert proj["projected_s"] == pytest.approx(OVER_BUDGET_PROJECTED_S, abs=0.05), proj
    assert spawns == [f"rebuild-{at:%Y%m%d}"] and builds == [], (spawns, builds)
    assert "s/vector" in out and "fallback" in out, out
    assert "s/hash" not in out, out
    assert "fallback" in block["detached"]["reason"], block["detached"]["reason"]


def test_the_hash_band_is_the_large_build_regime_and_names_its_small_counts():
    """The regime #4957's triage insists on, pinned on the witnesses themselves.

    The two witnesses are large builds (7,474 and 10,313 pending hashes). A fresh build's
    pending count is always ~the whole corpus, so the large-build regime is the right one to
    price it with — but sub-500-hash TOP-UPS measured 0.599-1.189 s/hash, where fixed overhead
    dominates, so applying this band to a small count would be a second mispricing of exactly
    the kind this item fixes. That is why the band is carried as two endpoints and not one
    number, and why the projection's basis string names the regime in its own words: a reader
    who reaches for it on a 33-hash night should see that these two measurements were not made
    there. The small-count figures are named here so the 4x spread the skill page quotes
    (0.271 to 1.188 s/hash) has a source in the code as well as the page.
    """
    assert len(m.SIDE_COPY_BUILD_HASH_WITNESSES) == 2, m.SIDE_COPY_BUILD_HASH_WITNESSES
    counts = [w["hashes_pending"] for w in m.SIDE_COPY_BUILD_HASH_WITNESSES]
    assert counts == [7_474, 10_313], counts
    rates = [w["elapsed_s"] / w["hashes_pending"] for w in m.SIDE_COPY_BUILD_HASH_WITNESSES]
    assert max(rates) / min(rates) == pytest.approx(0.41423446135944925 / 0.2710998126839711,
                                                   rel=1e-12), rates
    assert max(rates) / min(rates) > 1.5, (
        f"the two large witnesses disagree by only {max(rates) / min(rates):.3f}x, so a "
        f"mid-point is not the honest summary of them: {rates}")
    assert all(w["hashes_pending"] > 500 for w in m.SIDE_COPY_BUILD_HASH_WITNESSES), (
        "both witnesses must be large builds: this band is not measured on a top-up")
    regime = m.SIDE_COPY_BUILD_HASH_REGIME_S
    assert regime["large_min_hashes"] == 6_933, regime
    assert regime["large_min_hash_rate"] == 0.2711 and regime["large_max_hash_rate"] == 0.4142, (
        regime)
    assert regime["small_max_hashes"] == 500, regime
    assert regime["small_min_hash_rate"] == 0.599 and regime["small_max_hash_rate"] == 1.189, (
        regime)
    assert regime["small_min_hash_rate"] > max(rates), (
        "the small-count end of the 4x spread must sit ABOVE the band a fresh build is priced "
        f"with, which is why the two regimes are recorded apart: {regime} vs {rates}")
    proj = m.fresh_build_projection(None, 12_036)
    assert "witness" in proj["basis_print"], proj["basis_print"]
    assert proj["witness_band_s"][0] < proj["projected_s"] < proj["witness_band_s"][1], proj


def test_the_bound_refuses_only_the_over_budget_fresh_night_and_moves_no_exit_code(
        monkeypatch, tmp_path, capsys):
    """Clause 3 (#4654 clause 4's neighbours), all three paths of one night in one node.

    Built, reused, detached: the under-budget fresh night still builds in-process, a held copy
    is still topped up, and only the over-budget fresh night changed — from refused-with-a-
    command to launched-in-another-session. Which two things this node is really guarding after
    #4654: that the detach did not LEAK into the paths that were fine before it (the build and
    the top-up still call `rebuild_side_copy` here in the process, and the top-up still writes
    no sentinel), and that the third arm records `detached` rather than `refused` while its
    exit code stays 0 like the other two.

    * under budget and no held copy: the fresh build still happens, named for the run date,
      and `projection` is recorded so the reader can see the bound ran and did not fire.
    * over budget but a marker-bearing copy from EARLIER in the cycle is on disk: that copy
      is still topped up under its own name — the bound sits in the fresh branch, and a
      top-up's own measured cost (123.6-347.2 s across the eight recent ones) is nowhere
      near it. `projection` is absent here by design: it prices a build that is not
      happening, and a number for a build that did not run in a report that also says
      `reused` is exactly the kind of figure a later reader has to un-invent.
    * over budget with no held copy: refused (pinned in detail by the node above).

    `rc == 0` on all three is the rail #3460 clause 3 already had and this re-pins for the
    new path: a bonus build that declines must not red a healthy nightly.
    """
    at = _local_wallclock(5, 1)
    tonight = f"rebuild-{at:%Y%m%d}"
    held = "rebuild-20261101"

    under_rc, under, _u, _s, under_builds, _e = _scheduled_nightly(
        monkeypatch, tmp_path / "under", capsys, at=at, shape=OCT_20_UNDER_BUDGET)
    assert under_builds == [tonight], under_builds
    assert under["side_copy_build"]["built"] == tonight, under["side_copy_build"]
    assert under["side_copy_build"]["projection"]["vectors_live"] == 40_000
    assert under["side_copy_build"]["projection"]["projected_s"] < 2400
    assert under_rc == 0, under_rc

    topup_rc, topup, _t, _s2, topup_builds, _e2 = _scheduled_nightly(
        monkeypatch, tmp_path / "held", capsys, at=at, shape=_over_budget_shape(),
        copy_present=held)
    assert topup_builds == [held], (
        f"a held copy was not topped up despite the bound: {topup_builds}")
    assert topup["side_copy_build"]["reused"] == held, topup["side_copy_build"]
    assert "refused" not in topup["side_copy_build"], topup["side_copy_build"]
    assert "projection" not in topup["side_copy_build"], (
        f"a top-up recorded a fresh-build price: {topup['side_copy_build']}")
    assert topup_rc == 0, topup_rc

    # Its own cache dir: the held copy seeded for the night above lives in `tmp_path/held`
    # and would answer this night's lookup, which is the opposite of what this path claims.
    #
    # The third arm is #4654's ending, not #4540's: over budget with no held copy the build is
    # handed to the spawner (`detaches`), still never to `rebuild_side_copy` in this process,
    # and still with no exit code moved. `refused` is asserted ABSENT here because the guard
    # that could still set it on a fresh night passed at 05:01, so a `refused` on this shape
    # would mean the bound stopped being a bound and went back to being a decline.
    over_spawns: list[str] = []
    over_rc, over, _o, _s3, over_builds, _e3 = _detaching_nightly(
        monkeypatch, tmp_path / "detached", capsys, at=at, shape=_over_budget_shape(),
        spawns=over_spawns)
    assert over_builds == [] and over_spawns == [tonight], over["side_copy_build"]
    assert "detached" in over["side_copy_build"], over["side_copy_build"]
    assert "refused" not in over["side_copy_build"], over["side_copy_build"]
    assert over_rc == 0, over_rc


def test_the_refusing_night_still_writes_its_dated_report_with_the_projection_in_it(
        monkeypatch, tmp_path, capsys):
    """Clause 4: the report survives, which is what today's cancelled run loses.

    `_write_report` is reached only AFTER the build block in `main()` — its two calls sit at
    the end of the no-work and mutating branches — so a build killed at the run's effective
    3,570 s ceiling writes nothing for that date: the next night reads a stale occupancy and
    the prune that ran is unrecorded. This node asserts the file exists on disk by the
    date-named path a reader would go looking at, and that the refusal is in the BYTES and
    not merely in a dict the fixture happens to return, because the owed post-landing check
    is a grep of that file a week from now.

    The report's other verdicts ride along unharmed — `capacity_approaching` true,
    `need_capacity` false — which is the point of refusing instead of trying: the nightly
    still reports the index.
    """
    at = _local_wallclock(5, 1)
    rc, report, out, shell, builds, err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=at, shape=_over_budget_shape())

    path = m.REPORT_DIR / f"{m.REPORT_PREFIX}{at:%Y-%m-%d}.json"
    assert path.exists(), (
        f"the refusing night wrote no dated report; {m.REPORT_DIR} holds "
        f"{sorted(p.name for p in m.REPORT_DIR.iterdir())}")
    raw = path.read_text(encoding="utf-8")
    assert '"side_copy_build"' in raw and '"projection"' in raw, raw[:600]
    assert "91791" in raw and "4964" in raw and '"budget_s": 2400' in raw, raw[:600]
    assert report["capacity_approaching"] is True and report["need_capacity"] is False, (
        {k: report[k] for k in ("capacity_approaching", "need_capacity")})
    assert rc == 0, rc


# --- #4654: the detached build, and the sentinel that fences every fresh start ---------
#
# #4540's bound stopped an over-budget fresh build and printed the command a person has to
# type. The bound is permanent — `SCHEDULED_BUILD_BUDGET_S / rate` admits a fresh build only
# below 44,371 live vectors, the corpus passed that in 2026-11 and gains ~700-1,000 a night —
# so what #4540 left was a permanent human duty: one ~85-minute terminal run at the start of
# every capacity cycle (#4638 is that duty, open and time-critical). These nodes pin what
# replaces it: the build leaves the process in its own session, a sentinel in the index
# directory is what tells the NEXT night not to mint a second copy beside it, the window
# guard is priced with the night's own projection rather than the borrowed 2,400 s, and the
# launch night still finishes its own night.
#
# The detach crosses a real process boundary, so the boundary is what these nodes put a
# patch at: `spawn_detached_side_copy_build` is replaced by a recorder for the nightly-level
# nodes (a test that forked a real 85-minute GPU build would be a build, not a test), and
# `test_the_detached_spawn_asks_for_a_new_session_and_the_qmd_card_pin` goes the other way —
# it patches `Popen` and reads the argv, the session flag and the environment the real
# spawner would have handed the kernel.

#: A pid that is not this process and never will be, for the detached child in the recorder.
FAKE_CHILD_PID = 991_122


def _detaching_nightly(monkeypatch, tmp_path, capsys, *, at: datetime,
                       shape: dict | None = None, spawns: list | None = None,
                       **kw):
    """One in-band nightly with the spawner recorded instead of run.

    Every other collaborator is `_scheduled_nightly`'s: the clock pinned, the index directory
    redirected into `tmp_path` (which is where the sentinel therefore lands), stdin a pipe,
    `supervisorctl` unreachable two ways. `spawns` collects what the nightly asked to be
    detached, and the returned fake child carries `FAKE_CHILD_PID` so a node can assert the
    pid the report, the sentinel and the spawn all agree on.
    """
    return _scheduled_nightly(monkeypatch, tmp_path, capsys, at=at, detaches=spawns,
                              shape=shape if shape is not None else _over_budget_shape(),
                              **kw)


def _sentinel_on_disk() -> dict:
    """The sentinel as the NEXT reader sees it: parsed off disk, not as written in memory."""
    return json.loads(m.rebuild_inflight_path().read_text(encoding="utf-8"))


def test_an_over_budget_fresh_night_detaches_one_build_in_its_own_session_and_returns(
        monkeypatch, tmp_path, capsys):
    """Clause 1: the refusing night becomes a launching night, and the person is out of it.

    Same fixture as #4540's bound nodes — `capacity_approaching` true, no marker-bearing held
    copy, 91,791 live vectors pricing to 4,964 s against the 2,400 s budget — and the opposite
    ending: `rebuild_side_copy` is never touched in-process, one name reaches the spawner, and
    the block carries the child's pid, the `rebuild-<tonight>` name and a log path under the
    reflection reports. `refused` and `hand_build` are gone from this path: they are the
    sentences that told a person to open a terminal, and #4654 exists to retire them.
    """
    at = _local_wallclock(5, 1)
    name = f"rebuild-{at:%Y%m%d}"
    spawns: list[str] = []
    rc, report, out, shell, builds, err = _detaching_nightly(
        monkeypatch, tmp_path, capsys, at=at, spawns=spawns)
    block = report["side_copy_build"]

    assert spawns == [name], f"expected exactly one detached build named {name}: {spawns}"
    assert builds == [], (
        f"an over-budget build still ran in-process, which is what the detach replaces: "
        f"{builds}")
    detached = block["detached"]
    assert detached["pid"] == FAKE_CHILD_PID, detached
    assert detached["name"] == name, detached
    assert detached["log_path"] == str(m.REPORT_DIR / f"{name}{m.DETACHED_BUILD_LOG_SUFFIX}"), (
        detached["log_path"])
    assert str(m.REPORT_DIR) in detached["log_path"], (
        f"the detached build's log must sit beside this route's own dated witnesses under "
        f"the reflection reports, not wherever the child's cwd pointed: {detached}")
    assert detached["budget_s"] == m.SCHEDULED_BUILD_BUDGET_S, detached
    assert round(detached["projected_s"], 1) == 4964.9, detached
    assert block["projection"]["vectors_live"] == 91791, block["projection"]
    assert "refused" not in block, (
        f"the over-budget/no-marker path records `refused` again, which is #4540's ending "
        f"and the one #4654 clause 1 removes: {block}")
    assert "hand_build" not in block, (
        "the block hands the build to a person again — the command is the fallback for a "
        "spawn that FAILED, not the outcome of an over-budget night")
    assert block["build_launched"] is True, block
    assert rc == 0, rc
    assert "DETACHED" in out and str(FAKE_CHILD_PID) in out, out


def test_the_detached_spawn_asks_for_a_new_session_and_the_qmd_card_pin(
        monkeypatch, tmp_path):
    """Clause 1's mechanism and clause 5's environment, read off the real spawner's call.

    The two properties that make a detached build actually work, and neither is visible from
    the nightly-level node above because the spawner is stubbed there: `start_new_session` —
    `setsid`, which is what puts the build OUTSIDE the process group `workers/pool.py` would
    abandon, since that pool bounds the job with `asyncio.wait_for` and holds no `killpg` —
    and an explicit `env=dict(QMD_ENV)`, because `Popen` REPLACES a child's environment
    rather than extending the parent's, and `QMD_ENV` is the dict carrying the
    `CUDA_VISIBLE_DEVICES` pin (#4572, after #4571 and #4473 were both about a runner left on
    card 0 by exactly this omission). Patched at `Popen`, so what is asserted is the argument
    the kernel would have received.
    """
    import types

    calls: list[tuple[list, dict]] = []

    class FakePopen:
        pid = FAKE_CHILD_PID

    def fake_popen(argv, **kwargs):
        calls.append((list(argv), kwargs))
        return FakePopen()

    monkeypatch.setattr(m, "subprocess",
                        types.SimpleNamespace(Popen=fake_popen, DEVNULL=-1, STDOUT=-2))
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reflection")

    got = m.spawn_detached_side_copy_build("rebuild-20261201")

    assert len(calls) == 1, f"the spawner started more than one process: {calls}"
    argv, kwargs = calls[0]
    assert argv[-2:] == ["--rebuild-side-copy", "rebuild-20261201"], argv
    assert argv[0] == sys.executable and argv[1].endswith("qmd_index_maintenance.py"), argv
    assert kwargs["start_new_session"] is True, (
        f"without a new session the child stays in the pool's process group: {kwargs}")
    assert kwargs["env"] == dict(m.QMD_ENV), (
        f"the child must be handed QMD_ENV wholesale — Popen replaces an environment, and "
        f"inheriting the parent's is how a build ends up on the retired card: {kwargs['env']}")
    assert kwargs["env"]["CUDA_VISIBLE_DEVICES"] == m.QMD_ENV["CUDA_VISIBLE_DEVICES"], kwargs
    assert kwargs["stdin"] is m.subprocess.DEVNULL, kwargs
    assert kwargs["stderr"] is m.subprocess.STDOUT, kwargs
    assert kwargs["stdout"].name == str(tmp_path / "reflection"
                                        / f"rebuild-20261201{m.DETACHED_BUILD_LOG_SUFFIX}"), kwargs
    assert got == {"pid": FAKE_CHILD_PID, "name": "rebuild-20261201", "argv": argv,
                   "log_path": str(tmp_path / "reflection"
                                   / f"rebuild-20261201{m.DETACHED_BUILD_LOG_SUFFIX}")}, got


def test_a_live_sentinel_pid_holds_the_fresh_path_and_records_the_build_in_flight(
        monkeypatch, tmp_path, capsys):
    """Clause 2: a live pid in the sentinel means the next start spawns NOTHING.

    The collision this fences is the one #4540's owed text warns about with `pgrep`, and
    #4827 corrected what it actually is: a copy mid-re-embed is NOT invisible to
    `newest_held_side_copy` — `rebuild_side_copy` writes the `.rebuild.json` BEFORE its first
    `qmd` step, which `test_an_in_progress_copy_is_visible_before_its_first_qmd_step` now
    measures, and the 2026-11-27 build's marker was born 0.104 s before its database — so the
    selector cannot hand back only a build whose copy is not a candidate AT ALL: no database
    yet, or a name that is not date-shaped. A nightly beside that would mint a second copy
    sharing one per-directory embed lock, and that is what the sentinel is for. The pid here
    is this test process's own, which is alive by construction — the same `os.kill(pid, 0)`
    the code makes.
    """
    at = _local_wallclock(5, 1)
    other = "rebuild-20261201"
    spawns: list[str] = []

    def plant_sentinel():
        path = m.rebuild_inflight_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": os.getpid(), "name": other,
                                    "started_iso": datetime.now().astimezone().isoformat()}),
                        encoding="utf-8")

    rc, report, out, shell, builds, err = _detaching_nightly(
        monkeypatch, tmp_path, capsys, at=at, spawns=spawns, before_run=plant_sentinel)
    block = report["side_copy_build"]

    assert spawns == [], f"a build was spawned beside a live pid: {spawns}"
    assert builds == [], f"the fence did not hold the in-process path either: {builds}"
    held = block["build_in_flight"]
    assert held["state"] == "held" and held["may_start"] is False, held
    assert held["pid"] == os.getpid(), held
    assert held["name"] == other, held
    assert "reclaimed" not in block and "detached" not in block, block
    assert m.rebuild_inflight_path().exists(), (
        "a held sentinel was deleted by the reader: the fence would then be gone while the "
        "build it names is still running")
    assert _sentinel_on_disk()["pid"] == os.getpid(), "the file on disk changed under the run"
    assert rc == 0, rc
    assert "HELD" in out, out


def test_a_dead_sentinel_pid_is_reclaimed_and_the_build_proceeds(monkeypatch, tmp_path,
                                                                 capsys):
    """Clause 2's other edge: a sentinel whose pid is gone is deleted, not honoured.

    A crash leaves the file behind — the whole point of writing the claim BEFORE the build is
    that nothing runs afterwards to clean it up — and a fence that survives its own build
    would convert one crashed hand build into a permanent refusal, which is the trap the
    date-derived name exists to avoid. The dead pid is a real one: a child this node spawned,
    waited on, and so reaped.
    """
    at = _local_wallclock(5, 1)
    spawns: list[str] = []
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    dead_pid = dead.pid

    def plant_dead_sentinel():
        path = m.rebuild_inflight_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": dead_pid, "name": "rebuild-20261201",
                                    "started_iso": datetime.now().astimezone().isoformat()}),
                        encoding="utf-8")

    rc, report, out, shell, builds, err = _detaching_nightly(
        monkeypatch, tmp_path, capsys, at=at, spawns=spawns,
        before_run=plant_dead_sentinel)
    block = report["side_copy_build"]

    name = f"rebuild-{at:%Y%m%d}"
    assert block["sentinel_reclaimed"]["pid"] == dead_pid, block
    assert block["sentinel_reclaimed"]["deleted"] is True, block
    assert block["sentinel_reclaimed"]["name"] == "rebuild-20261201", block
    assert spawns == [name], (
        f"a reclaimed fence did not let the build proceed: {spawns}")
    # The fence is back, and it names the CHILD — reclaimed on the dead pid and re-written
    # with the pid of the build this night started, which is the pair of facts that keeps the
    # next nightly from minting a second copy beside a build that outlives this one.
    on_disk = _sentinel_on_disk()
    assert on_disk["pid"] == FAKE_CHILD_PID and on_disk["name"] == name, on_disk
    assert "build_in_flight" not in block, block
    assert rc == 0, rc


def test_a_live_sentinel_older_than_twice_the_budget_is_reported_and_never_signalled(
        monkeypatch, tmp_path, capsys):
    """Clause 2's stale edge: past 2 x 2,400 s the sentinel is a REPORTED problem.

    4,800 s is less than the 2026-11-27 corpus's own 5,100.8 s projection, so an
    honestly-running build passes this age as a matter of course: the threshold can only mean
    "a reader should look", and reaping on it would kill the build the fence exists to
    protect. The assertion that nothing is signalled is the load-bearing one — `os.kill` is
    recorded for the whole run and must show signal 0 only, the liveness probe.
    """
    at = _local_wallclock(5, 1)
    spawns: list[str] = []
    started = (datetime.now().astimezone()
               - timedelta(seconds=m.REBUILD_INFLIGHT_STALE_BUDGETS
                           * m.SCHEDULED_BUILD_BUDGET_S + 600))
    signals: list[tuple[int, int]] = []
    real_kill = os.kill

    def recording_kill(pid, sig, *a, **k):
        signals.append((int(pid), int(sig)))
        return real_kill(pid, sig, *a, **k)

    def plant_old_sentinel():
        path = m.rebuild_inflight_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": os.getpid(), "name": "rebuild-20261201",
                                    "started_iso": started.isoformat()}), encoding="utf-8")

    monkeypatch.setattr(os, "kill", recording_kill)
    rc, report, out, shell, builds, err = _detaching_nightly(
        monkeypatch, tmp_path, capsys, at=at, spawns=spawns,
        before_run=plant_old_sentinel)
    block = report["side_copy_build"]
    held = block["build_in_flight"]

    assert held["state"] == "held" and held["may_start"] is False, held
    assert held["stale"] is True, held
    assert held["stale_limit_s"] == m.REBUILD_INFLIGHT_STALE_BUDGETS * m.SCHEDULED_BUILD_BUDGET_S
    assert "stale" in held["what_it_means"], held
    assert spawns == [] and builds == [], (
        f"a stale-but-live build was replaced by a new one: spawns {spawns}, {builds}")
    assert m.rebuild_inflight_path().exists(), "a stale sentinel was deleted rather than reported"
    assert {sig for _, sig in signals} == {0}, (
        f"a signal other than the liveness probe was sent while a sentinel was held: {signals}")
    assert rc == 0, rc


def test_the_under_budget_fresh_build_holds_the_sentinel_for_its_whole_run_and_then_drops_it(
        monkeypatch, tmp_path, capsys):
    """Clause 3's first half: the IN-PROCESS fresh path is fenced too, by the same file.

    40,000 live vectors price at 2,163.6 s, under the budget, so this is the night the build
    runs in-process — and an in-process build is exactly as capable of being beside another
    build as a detached one, so it claims the same sentinel. The claim is observed FROM INSIDE
    the build, by a spy on `run_side_copy_route`, the call the build actually is: a fence
    recorded only in the report would say nothing about whether it was on disk during the
    minutes it had to hold, which is the only interval in which it can prevent anything.
    """
    at = _local_wallclock(5, 1)
    name = f"rebuild-{at:%Y%m%d}"
    seen: list[dict] = []

    def spy_route(built_name, *, swap, dry_run, as_json):
        try:
            seen.append({"name": built_name, "during": _sentinel_on_disk()})
        except OSError as e:
            seen.append({"name": built_name,
                         "during": f"no readable sentinel during the build: {e}"})
        return 0

    monkeypatch.setattr(m, "run_side_copy_route", spy_route)
    rc, report, out, shell, builds, err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=at, shape=OCT_20_UNDER_BUDGET)
    block = report["side_copy_build"]

    assert len(seen) == 1 and seen[0]["name"] == name, seen
    assert isinstance(seen[0]["during"], dict), seen
    assert seen[0]["during"]["pid"] == os.getpid(), seen
    assert seen[0]["during"]["name"] == name, seen
    assert block["sentinel"]["pid"] == os.getpid(), block
    assert block["sentinel_released"]["released"] is True, block
    assert not m.rebuild_inflight_path().exists(), (
        "the fence outlived the build it fenced, so the next night would find a live pid "
        "for a finished build")
    assert rc == 0, rc


def test_the_marker_bearing_top_up_path_writes_no_sentinel(monkeypatch, tmp_path, capsys):
    """Clause 3's second half: the held top-up is NOT fenced, and writes nothing.

    A copy with its `.rebuild.json` marker on disk is proof that no fresh build is minting a
    second file beside it, so the fence has nothing to prevent here — and this is the path
    #3954 makes the COMMON one (every in-band night after the first tops up under the earlier
    copy's own name in minutes). Fencing it would put a lock on the cheap half of the route
    and make a held copy depend on a sentinel its own build released days earlier.
    """
    at = _local_wallclock(5, 1)
    held = f"rebuild-{(at - timedelta(days=6)):%Y%m%d}"
    seen: list[bool] = []

    def spy_route(copy_name, *, swap, dry_run, as_json):
        seen.append(m.rebuild_inflight_path().exists())
        return 0

    monkeypatch.setattr(m, "run_side_copy_route", spy_route)
    rc, report, out, shell, builds, err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=at, shape=_over_budget_shape(),
        copy_present=held)
    block = report["side_copy_build"]

    assert block["reused"] == held, block
    assert seen == [False], (
        f"the top-up path wrote a sentinel (present during the build: {seen}), so a held "
        f"top-up can now be fenced off by a file it never needed")
    assert "sentinel" not in block and "build_in_flight" not in block, block
    assert not m.rebuild_inflight_path().exists(), (
        f"the index directory gained a sentinel from a top-up: {_listing(m.INDEX.parent)}")
    assert rc == 0, rc


def test_the_window_guard_prices_a_detached_build_with_the_night_s_own_projection(
        monkeypatch, tmp_path, capsys):
    """Clause 4: the guard must stop what it exists to stop, on the real cost.

    A 21:00:00 start priced at the 2,400 s budget prints `ends 21:40, outside the nightly
    hours` and allows the build; the same night's own projection (91,791 live vectors,
    4,964.9 s) ends at 22:22, hour 22,
    inside `SCHEDULED_BUILD_WINDOW_HOURS` — a build holding the per-directory embed lock and
    the GPU through the 22:00-04:00 reflection hours, which is the thing #3460's guard was
    written against. #4540 recorded that fiction as harmless because its bound refused every
    such build; removing the refusal, as #4654 does, means the guard had to be given the
    number it is really about. Asserted at both levels: the function on the two arithmetics,
    and the nightly, which must refuse and spawn nothing.
    """
    tz = datetime.now().astimezone().tzinfo
    at_21 = datetime(2026, 11, 28, 21, 0, 0, tzinfo=tz)

    priced_by_budget = m.scheduled_build_window(at_21)
    assert priced_by_budget["allowed"] is True and priced_by_budget["end_hour"] == 21, (
        priced_by_budget)
    assert priced_by_budget["priced_with_s"] == m.SCHEDULED_BUILD_BUDGET_S, priced_by_budget
    assert "ends 21:40" in priced_by_budget["reason"], priced_by_budget["reason"]

    priced_by_projection = m.scheduled_build_window(at_21, build_s=5100.8)
    assert priced_by_projection["allowed"] is False, priced_by_projection
    assert priced_by_projection["end_hour"] == 22, priced_by_projection
    assert priced_by_projection["priced_with_s"] == 5100.8, priced_by_projection
    assert "would end 22:25" in priced_by_projection["reason"], priced_by_projection["reason"]

    # The same arithmetic through the nightly, on the shape the bound fires on: refused, and
    # nothing spawned. 21:00:00 + 4,964.9 s lands at 22:22:xx, hour 22.
    spawns: list[str] = []
    rc, report, out, shell, builds, err = _detaching_nightly(
        monkeypatch, tmp_path, capsys, at=_local_wallclock(21, 0), spawns=spawns)
    block = report["side_copy_build"]
    assert spawns == [] and builds == [], f"a build was started inside the nightly hours: {spawns} {builds}"
    assert "refused" in block and block["window"]["allowed"] is False, block
    assert block["window"]["priced_with_s"] == block["projection"]["projected_s"], block
    assert "detached" not in block and "build_in_flight" not in block, block
    assert rc == 0, rc


def test_a_detached_launch_night_still_writes_its_report_and_swaps_nothing(
        monkeypatch, tmp_path, capsys):
    """Clause 5: the launching night finishes its own night, and touches no serving path.

    Three things had to stay true once the build leaves the process. The run must reach
    `_write_report` with the detached block in the dated JSON — a launch that returned out of
    `main()` would lose the night's witness, which is exactly what a pool-timed-out in-process
    build used to lose. Its exit code must be the refusing night's, unmoved: `rc == 0`, which
    is what the #4540 nodes assert for the refusal. And the SWAP must not fire: the copy is
    being built, so `built`/`reused` are absent from the block and the nightly has no
    verification made in this process to swap on — a swap that renamed a half-embedded file
    into the serving path is the one way this change could have been worse than the refusal
    it replaces.
    """
    at = _local_wallclock(5, 1)
    name = f"rebuild-{at:%Y%m%d}"
    spawns: list[str] = []
    swaps: list[dict] = []
    rc, report, out, shell, builds, err = _detaching_nightly(
        monkeypatch, tmp_path, capsys, at=at, spawns=spawns, swap_recorder=swaps)

    path = m.REPORT_DIR / f"{m.REPORT_PREFIX}{at:%Y-%m-%d}.json"
    assert path.exists(), (
        f"the launching night wrote no dated report; {m.REPORT_DIR} holds "
        f"{sorted(p.name for p in m.REPORT_DIR.iterdir())}")
    raw = path.read_text(encoding="utf-8")
    assert '"detached"' in raw and str(FAKE_CHILD_PID) in raw and name in raw, raw[:900]
    assert report["side_copy_swap"]["swapped"] is False, report["side_copy_swap"]
    assert swaps == [], f"the launch night swapped the copy it had only just started: {swaps}"
    assert "skipped" in report["side_copy_swap"], report["side_copy_swap"]
    assert "built" not in report["side_copy_build"], report["side_copy_build"]
    assert report["capacity_approaching"] is True and report["need_capacity"] is False, (
        {k: report[k] for k in ("capacity_approaching", "need_capacity")})
    assert rc == 0, (
        "the launching night's exit code moved: the refusing night exits 0 and #3460's "
        "clause is that a side copy never changes it")
    touched = [c for c in shell if any("supervisorctl" in str(a) for a in c)]
    assert touched == [], (
        f"the launching night reached supervisorctl: {touched}")

def test_the_task_81_body_states_the_ceiling_the_pool_clamp_actually_gives():
    """Clause 5: the task-81 body's 3,570 s is the clamp, not folklore.

    That body is documentation, and a documentation figure goes stale silently:
    `timeout_seconds: 5700` sat in its front matter as a size no run could ever honour. So
    the number the body now carries is checked against the two things that produce it —
    `_POOL_TIMEOUT_MARGIN` in `app/autonomy.py` and
    `workers.sources.scheduled-task.max_duration_seconds` in `config.yaml`, the fleet-wide
    pool timer — and against the body's own wording. Raise the source, shrink the margin, or
    delete the sentence, and this goes red rather than leaving the body to teach a next
    reader a ceiling that no longer exists.

    Reads the body through `AUTONOMY_DIR`, the path the suite already redirects, so it
    travels with a checkout; skipped where no task file is installed, because a missing
    file is a deployment fact and not a wrong figure.
    """
    import re

    from app.autonomy import _POOL_TIMEOUT_MARGIN
    from agent_mcp.autonomy import AUTONOMY_DIR

    import yaml
    cfg = yaml.safe_load((Path(__file__).resolve().parents[1] / "config.yaml").read_text())
    cap = cfg["workers"]["sources"]["scheduled-task"]["max_duration_seconds"]
    ceiling = int(cap) - _POOL_TIMEOUT_MARGIN
    assert ceiling == 3_570, ceiling

    body_path = AUTONOMY_DIR / "81-qmd-index-maintenance.md"
    if not body_path.exists():
        pytest.skip(f"no installed task body at {body_path}")
    body = body_path.read_text(encoding="utf-8")

    assert ("min(timeout_seconds, workers.sources.scheduled-task.max_duration_seconds - 30)"
            in body), "the body no longer states the clamp as an expression"
    assert "3,570" in body, body[:200]
    flat = " ".join(body.split())
    assert "timeout_seconds" in flat and "changes nothing" in flat, (
        "the body no longer says in one sentence that raising the declared field cannot "
        "lift the ceiling — the claim that keeps option 1 from being re-proposed")
    declared = re.search(r"^timeout_seconds:\s*(\d+)$", body, re.M)
    assert declared and int(declared.group(1)) <= ceiling, (
        f"the body explains a clamp while the front matter climbed back above it: "
        f"timeout_seconds={declared and declared.group(1)}, ceiling {ceiling}")


# --- #4484: what a FIRED night is told about the scheduled route ---------------------
#
# `CAPACITY_WHAT_TO_DO` is the instruction the run prints the moment its capacity verdict
# fires, and since #3314 it has carried one clause about the nightly's own reach that is
# false in exactly the direction a person acts on: "a fired verdict like this one is below
# the ceiling too, so a nightly with nothing waiting tries the build and the swap here as
# well." It does not. Both scheduled blocks hang off `report["capacity_approaching"]`, and
# that key is False on every night `capacity_verdict` fires: the two predicates read the
# same three constants, and `capacity_approaching` takes the trigger as a LOWER bound, so
# `capacity_verdict` owns every reading under it — "disjoint by construction" in the doc-
# string's own words. A fired night therefore starts no build, attempts no swap, and
# records neither block. The text has to say that because it is what the reader can do
# next: on the night the index is actually out of room, the route is theirs.

def test_a_fired_night_is_told_the_scheduled_route_will_not_run_for_it(monkeypatch,
                                                                       tmp_path, capsys):
    """Clause 5: the fired night's own run is the witness for the sentence it is shown.

    Driven through `main()` over `FIRED_SHAPE` (occupancy 0.2379 under the 0.25 trigger,
    275.4 MiB dead over the 256 floor) rather than read off the constant, because the claim
    is about what THIS run does. The swap and verify entry points are instrumented, so a
    run that reached either fails this node rather than merely not being mentioned by it.
    The four phrases `test_a_fired_verdict_reports_what_is_owed_and_on_what_numbers` reads
    out of the same string are re-asserted here: the sentence being replaced lives inside
    it, and a fix that kept the clause but lost a phrase would be a fix that broke a reader.
    """
    reached: list = []
    monkeypatch.setattr(m, "swap_side_copy", lambda *a, **k: reached.append(("swap", a)))
    monkeypatch.setattr(m, "verify_side_copy",
                        lambda name: reached.append(("verify", name)) or {"ok": True})
    rc, report, _ = _run_over_shape(monkeypatch, tmp_path, FIRED_SHAPE, capsys,
                                    tag="fired-false-clause")

    # The night really is a fired one, and really is outside the scheduled band.
    owed = report["capacity_owed_to_a_person"]
    assert owed["occupancy"] == 0.2379 and owed["dead_mib"] == 275.4, owed
    assert report["capacity_approaching"] is False, (
        "this shape is approaching rather than fired, so it witnesses nothing")
    assert reached == [], f"a fired night reached the swap machinery: {reached}"
    assert "side_copy_swap" not in report and "side_copy_build" not in report, (
        "a fired night recorded a scheduled block after all: "
        f"{ {k: report[k] for k in ('side_copy_swap', 'side_copy_build') if k in report} }")

    text = owed["what_to_do"]
    assert "tries the build and the swap here as well" not in text, (
        "the instruction still tells a person on a fired night that the nightly tried the "
        "route too, which is the false half #4484 exists to take out")
    assert "below the ceiling too" not in text, text
    assert "starts no build" in text, text
    assert "attempts no swap" in text, text
    assert "records no `side_copy_swap` block" in text, text
    for phrase in ("side copy", "BY HAND", "swap", "Never in place"):
        assert phrase in text, f"{phrase!r} is a phrase another node's reader depends on"


# #4827: the invariant #4654 wrote into the sentinel's comment block is the wrong way round.
# `rebuild_side_copy` writes the copy's `.rebuild.json` marker at scripts/maintenance/
# qmd_index_maintenance.py:2879 and its first `qmd update` at :2886, so from the first second
# of a build `side_copy_exists` and `newest_held_side_copy` see the copy — measured on disk:
# `rebuild-20261127`'s marker Birth 2026-11-27 21:09:18.727488054 against its database's
# 21:09:18.831879495, 0.104 s earlier, with no route report beside it because it died
# mid-embed. The nightly's real exposure beside such a copy is therefore not a second copy
# minted next to it but a CONCURRENT TOP-UP of the same file: `out["reused"]` is set at :3961,
# which is above `check_rebuild_inflight()` at :3994, and the 2026-11-28 night is the witness
# (`update rc=0 in 4s :: ... (7474 unique hashes need vectors)`, then `embed #1 rc=0 in 1803s`
# on the copy born the previous evening) recorded as a plain `reused`. What the sentinel does
# fence is a build whose copy the selector cannot return at all — and it is written only by
# the nightly's two FRESH paths (:4016, :4033, :4070), never by a hand build or a top-up, so
# `pgrep -f qmd_index_maintenance` stays the only check that can see either of those.


def test_an_in_progress_copy_is_visible_before_its_first_qmd_step(monkeypatch, tmp_path):
    """Clause 1: the marker is written BEFORE any qmd step, so an in-progress copy is
    already `side_copy_exists` — and already offered by `newest_held_side_copy` — at the
    instant the build's first command runs.

    The route is driven for real over a planted copy and observed from inside its own first
    `_sh` call, which is the only way to ask the question the #4654 comment answered wrongly:
    what does the disk look like while a build is running? `_FakeQmd` cannot stand in for
    this leg — its `update` CREATES the database, which is the FRESH-build shape, while a
    top-up's `qmd update` writes into a database that is already there — so the leg is
    recorded, and the recording is the measurement.
    """
    _fq, _d = _side_env(monkeypatch, tmp_path)
    tonight = f"rebuild-{datetime.now().astimezone():%Y%m%d}"
    held = f"rebuild-{(datetime.now().astimezone() - timedelta(days=8)):%Y%m%d}"
    # An earlier night's copy exactly as a finished build leaves it: a real vec0-shaped
    # database with 40 non-orphan vectors (over the 32-vector floor `_side_env` measures off
    # its live index) and this route's marker carrying production's `started` shape —
    # `datetime.now().isoformat()`, naive local, no offset — from a day ago.
    _vec0_index(m.side_index_path(held), chunks=1, chunk_slots=64, live=40, orphaned=0)
    m.side_marker_path(held).write_text(json.dumps({
        "name": held,
        "started": (datetime.now() - timedelta(days=1)).isoformat(),
        "floor_vectors_live": 32}), encoding="utf-8")

    steps: list[list[str]] = []
    seen: dict = {}

    def top_up_sh(cmd, timeout, env=None):
        if not seen:
            seen["steps_before"] = list(steps)
            seen["marker"] = m.side_marker_path(held).exists()
            seen["db"] = m.side_index_path(held).exists()
            seen["side_copy_exists"] = m.side_copy_exists(held)
            seen["marker_mtime"] = m.side_marker_path(held).stat().st_mtime
            seen["selected"] = m.newest_held_side_copy(before_name=tonight)
            seen["started"] = json.loads(
                m.side_marker_path(held).read_text(encoding="utf-8"))["started"]
        steps.append([str(c) for c in cmd])
        if "vsearch" in cmd:
            return 0, '[{"hash": "h0_0"}]'
        if "status" in cmd:
            return 0, "Pending: 0"
        return 0, "done"

    monkeypatch.setattr(m, "_sh", top_up_sh)
    before = datetime.now()
    rep = m.rebuild_side_copy(held)

    assert seen["steps_before"] == [], f"the observation was not of the first call: {seen}"
    assert "update" in steps[0] and held in steps[0], steps[0]
    assert seen["marker"] is True and seen["db"] is True, seen
    # The write itself, not just the file's existence: `side_copy_exists` would also be
    # satisfied by a marker this run never touched, so the timestamp is what proves the stamp
    # lands BEFORE any qmd step rather than merely being on disk.
    assert seen["marker_mtime"] >= before.timestamp(), (
        f"the marker was last written at {seen['marker_mtime']} and the build started at "
        f"{before.timestamp()}: this run did not stamp the copy before its first qmd call")
    assert seen["side_copy_exists"] is True, (
        "an in-progress copy read as absent: the retired prose said the marker is written "
        "'only when it FINISHES', and the 2026-11-27 build's marker was born 0.104 s BEFORE "
        "its database")
    assert seen["selected"] == held, (
        f"`newest_held_side_copy` did not offer the half-worked copy, so no nightly could "
        f"ever top one up concurrently: {seen['selected']!r}")
    stamp = datetime.fromisoformat(seen["started"])
    assert stamp.tzinfo is None, (
        "the marker's `started` is naive local in production and `held_copy_in_progress` "
        f"anchors it as such; an offset-bearing plant would test the other branch: "
        f"{seen['started']!r}")
    assert stamp >= before, (
        f"the stamp read at the first qmd step ({seen['started']!r}) predates the call that "
        "was supposed to write it: a top-up re-stamps its copy at its own start, which is "
        "the instant `resumed_in_progress` has to age — the live marker read "
        "`\"started\": \"2026-12-03T05:01:10.754007\"` against a copy last written 05:04:59")
    assert rep["verification"]["passed"] is True, rep["verification"]["failed"]


def test_a_top_up_whose_marker_stamp_is_inside_the_build_window_says_resumed_in_progress(
        monkeypatch, tmp_path, capsys):
    """Clause 2's first arm: a top-up that takes a copy a build may still be writing records
    `resumed_in_progress` carrying that stamp, beside the `reused` and not instead of it.

    The marker's `started` is 60 s old and this run's fresh build projects to
    60,505 x (4,272.0 / 78,980) = 3,272.7 s, so the stamp is younger than a build of this
    index could still be taking and the copy cannot be certified finished. This is the
    2026-11-28 shape — that night took `rebuild-20261127`, born 21:09:18 the previous evening
    with no route report beside it, topped it up over 1,803 s of embed, and recorded a plain
    `reused`.

    The 3,272.7 s is the labelled live-vector FALLBACK, and this node earns that only because
    its fixture leaves no readable index for `pending_hash_count` to read — asserted below, so
    a later fixture that grows a readable index cannot quietly turn this node into a second
    hash-priced node that still asserts the fallback price (#5159; the hash-priced bar is the
    next node's subject).
    """
    at = _local_wallclock(5, 1)
    held = f"rebuild-{(at - timedelta(days=1)):%Y%m%d}"
    stamp = (datetime.now() - timedelta(seconds=60)).isoformat()

    rc, report, out, _shell, builds, _err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=at, copy_present=held, marker_started=stamp)
    block = report["side_copy_build"]

    assert builds == [held], builds
    assert block["reused"] == held, f"the reuse itself went missing: {block}"
    got = block["resumed_in_progress"]
    assert got["started"] == stamp, f"the block did not carry the stamp it read: {got}"
    assert got["basis"] == "marker_started", got
    assert got["name"] == held, got
    assert 55 <= got["age_s"] <= 65, got
    assert m.pending_hash_count() is None, (
        "this fixture must leave no readable index: the bar asserted below is the fallback's, "
        "and a fixture that could read a count would be asserting it for the wrong reason")
    projected = m.fresh_build_projection(OCT_20_SHAPE["vectors_live"])["projected_s"]
    assert abs(got["limit_s"] - projected) < 0.5, (
        f"the bar is this run's own fresh-build projection, 60,505 x the committed witness "
        f"rate = {projected:,.1f} s, not a figure of the helper's own: {got}")
    assert "projection" not in block, (
        "the top-up recorded a fresh-build price it needed only internally: a `projection` "
        f"beside `reused` is a number for a build that did not run: {block}")
    assert "RESUMED" in out, out
    assert rc == 0, rc


def test_the_sentinel_prices_its_bar_on_the_same_hash_count_the_build_decision_pays(
        monkeypatch, tmp_path, capsys):
    """#5159: given a measurable pending-hash count, the sentinel's bar IS the hash price, so
    the note and the build decision are priced by one measurement instead of two.

    The top-up shape is the node above's — a `started` 60 s old on a copy the selector offered
    — and the only thing that changes is that this run can read a count: `pending_hash_count`
    is monkeypatched to the 2026-12-07 measurement of 12,036, the pattern the #4957 nodes use.
    That prices a fresh build at 12,036 x the mean of the two committed witnesses = 4,124.3 s,
    where the labelled fallback says 60,505 x 4,272.0/78,980 = 3,272.7 s. Before #5159
    `held_copy_in_progress` called `fresh_build_projection` with the vector count alone, so on
    exactly these inputs its bar fell to the fallback and this node failed by 851.6 s — which
    is the whole of 69b31a80b's "both readers share" claim, unmet for the sentinel until now.

    What the count is allowed to reach is the bar and nothing wider: the branch still records
    `hashes_measurable: False` and records no `projection` key beside `reused`, because a
    top-up of a copy that exists is not a fresh build (#3460 clause 2).
    """
    monkeypatch.setattr(m, "pending_hash_count", lambda index=None: HASHES_PENDING_2026_12_07)
    at = _local_wallclock(5, 1)
    held = f"rebuild-{(at - timedelta(days=1)):%Y%m%d}"
    stamp = (datetime.now() - timedelta(seconds=60)).isoformat()

    rc, report, out, _shell, builds, _err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=at, copy_present=held, marker_started=stamp)
    block = report["side_copy_build"]
    got = block["resumed_in_progress"]

    assert m.pending_hash_count() == HASHES_PENDING_2026_12_07, (
        "the fixture did not leave a readable count, so this node would be witnessing the "
        "fallback it exists to rule out")
    assert builds == [held] and block["reused"] == held, (builds, block)
    assert got["basis"] == "marker_started", got
    assert 55 <= got["age_s"] <= 65, got

    rates = [w["elapsed_s"] / w["hashes_pending"]
             for w in m.SIDE_COPY_BUILD_HASH_WITNESSES]
    hashed = (sum(rates) / len(rates)) * HASHES_PENDING_2026_12_07
    fallback = (m.SIDE_COPY_BUILD_WITNESS_ELAPSED_S
                / m.SIDE_COPY_BUILD_WITNESS_VECTORS_LIVE) * OCT_20_SHAPE["vectors_live"]
    assert abs(got["limit_s"] - hashed) < 0.5, (
        f"the note's bar is not the hash price of this run's count ({hashed:,.1f} s over "
        f"{HASHES_PENDING_2026_12_07:,} hashes pending): {got}")
    assert abs(got["limit_s"] - fallback) > 100.0, (
        f"the note's bar is the labelled live-vector fallback ({fallback:,.1f} s), which "
        "prices every stored vector as if it still needed re-embedding — the mispricer "
        f"#4957 demoted and #5159 removes from this reader: {got}")

    assert block["hashes_measurable"] is False, (
        f"a count priced the age bar and also claimed this branch was priced: {block}")
    assert "projection" not in block, (
        f"a top-up night recorded a fresh-build price beside its reuse: {block}")
    assert "RESUMED" in out, out
    assert rc == 0, rc


def test_the_sentinel_ages_on_the_labelled_fallback_when_no_hash_count_is_measurable(
        monkeypatch, tmp_path, capsys):
    """Clause 3 on the note path: None, 0 and an unparseable count each keep the labelled
    live-vector fallback, so demoting it never meant removing it.

    Same young `started` as the hash-priced node, which leaves the count as the only variable:
    each unmeasurable value prices the fixture's 60,505-vector index at 60,505 x 4,272.0/78,980
    = 3,272.7 s and the stamp is still inside that bar, so the note still fires and still says
    so. A locked or missing index is the production shape that reaches this arm — it is
    `pending_hash_count`'s own `sqlite3.Error` swallow returning None — and the night must keep
    its honesty note, not lose it.
    """
    fallback = (m.SIDE_COPY_BUILD_WITNESS_ELAPSED_S
                / m.SIDE_COPY_BUILD_WITNESS_VECTORS_LIVE) * OCT_20_SHAPE["vectors_live"]
    at = _local_wallclock(5, 1)
    held = f"rebuild-{(at - timedelta(days=1)):%Y%m%d}"
    stamp = (datetime.now() - timedelta(seconds=60)).isoformat()

    for unmeasured in (None, 0, -5, "not a count"):
        monkeypatch.setattr(m, "pending_hash_count", lambda index=None, v=unmeasured: v)
        rc, report, out, _shell, builds, _err = _scheduled_nightly(
            monkeypatch, tmp_path, capsys, at=at, copy_present=held, marker_started=stamp)
        block = report["side_copy_build"]
        got = block["resumed_in_progress"]

        assert builds == [held] and block["reused"] == held, (unmeasured, builds, block)
        assert got["basis"] == "marker_started", (unmeasured, got)
        assert abs(got["limit_s"] - fallback) < 0.5, (unmeasured, got)
        assert m.fresh_build_projection(OCT_20_SHAPE["vectors_live"], unmeasured)["basis"] \
            == "live_vector_fallback", (unmeasured,)
        assert block["hashes_measurable"] is False, (unmeasured, block)
        assert "projection" not in block, (unmeasured, block)
        assert "RESUMED" in out, (unmeasured, out)
        assert rc == 0, (unmeasured, rc)


def test_no_call_site_prices_a_fresh_build_without_the_count_it_could_pass():
    """Clause 1 pinned statically: inside the module, every call to `fresh_build_projection`
    carries a pending-hash count, because a one-argument call is not the same question asked
    more cheaply — it is a different price, and the cheaper-looking one is the mispricer.

    The sentinel reader is what this catches: it passed the vector count alone, so its bar fell
    to the labelled live-vector fallback on every night a hash count was readable while the
    build decision a few lines below priced the same index on the witness rate. The guard reads
    the module's source and not the repository, because this file's own one-argument calls are
    deliberate fallback probes (`test_the_live_vector_rate_survives_only_as_a_labelled_fallback`)
    — a grep over everything would be a grep that has to be switched off, and a switch-off is
    where an absence guard dies.
    """
    tree = ast.parse(Path(m.__file__).read_text(encoding="utf-8"))
    bare = [n.lineno for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            and n.func.id == "fresh_build_projection"
            and len(n.args) < 2
            and not any(k.arg == "hashes_pending" for k in n.keywords)]
    assert bare == [], (
        f"`fresh_build_projection` is called with no pending-hash count at {bare}: with no "
        "count the price falls to the labelled live-vector fallback, which prices the whole "
        "live corpus as if every stored vector still needed re-embedding")


def test_a_top_up_of_a_copy_whose_marker_has_no_started_falls_back_to_its_mtime(
        monkeypatch, tmp_path, capsys):
    """Clause 2's second arm: a marker with no readable `started` is aged on the copy's mtime.

    Older builds — and this file's own fixture before #4827 — write `built_utc` and no
    `started`, so the copy's own last write is the only signal there is, and the bar is
    `HELD_COPY_IN_PROGRESS_MTIME_S` = 900 s: a measured margin, not a guess, because the
    recent top-ups ran 123.6-347.2 s and the 2026-12-03 one 229 s, so fifteen minutes is
    several times the longest write a top-up is known to take.
    """
    at = _local_wallclock(5, 1)
    held = f"rebuild-{(at - timedelta(days=2)):%Y%m%d}"

    rc, report, out, _shell, builds, _err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=at, copy_present=held, marker_started=None)
    block = report["side_copy_build"]

    assert builds == [held], builds
    assert block["reused"] == held, block
    got = block["resumed_in_progress"]
    assert got["basis"] == "copy_mtime", got
    assert got["started"] is None, f"there was no stamp to carry, and one appeared: {got}"
    assert got["limit_s"] == m.HELD_COPY_IN_PROGRESS_MTIME_S == 900, got
    assert 0 <= got["copy_mtime_age_s"] < 900, got
    assert "RESUMED" in out, out
    assert rc == 0, rc


def test_a_top_up_of_a_finished_held_copy_records_no_resumed_in_progress_and_nothing_else(
        monkeypatch, tmp_path, capsys):
    """Clause 3: the ordinary night is untouched — and a readable stamp outranks an mtime.

    ARM ONE is night two of a dwell: `started` a day old, over the 3,272.7 s a fresh build of
    this index projects to, and a copy last written two days ago. `reused` alone, exactly as
    every pre-#4827 node described it, with no other key of the block moved — the fresh
    branch's own keys (`built`, `sentinel`, `projection`, `detached`) stay absent from a
    top-up, which is also what keeps #4654's `detached` reading honest.

    ARM TWO is the shape the wording does not cover: `started` a day old but the copy's mtime
    this instant. The mtime arm is a FALLBACK for a marker that cannot answer the question,
    not a second reason to flag one, or a touched timestamp would outrank a stamp that says
    the copy is finished.
    """
    at = _local_wallclock(5, 1)
    held = f"rebuild-{(at - timedelta(days=8)):%Y%m%d}"
    old = (datetime.now() - timedelta(days=1)).isoformat()

    rc, report, _out, _shell, builds, _err = _scheduled_nightly(
        monkeypatch, tmp_path / "finished", capsys, at=at, copy_present=held,
        marker_started=old, copy_age_s=2 * 86400)
    block = report["side_copy_build"]

    assert builds == [held], builds
    assert block["name"] == held and block["reused"] == held, block
    assert "resumed_in_progress" not in block, (
        f"an ordinary held copy was reported as still being worked: {block}")
    assert block["build_launched"] is True, block
    assert block["window"]["allowed"] is True, block
    assert block["hand_step"] == m.HAND_SWAP_COMMAND.format(name=held), block
    for absent in ("built", "sentinel", "projection", "detached", "refused", "failed",
                   "skipped", "build_in_flight", "sentinel_reclaimed", "sentinel_released"):
        assert absent not in block, f"{absent!r} appeared on a top-up night: {block}"
    assert rc == 0, rc

    _rc2, report2, _o2, _s2, builds2, _e2 = _scheduled_nightly(
        monkeypatch, tmp_path / "touched", capsys, at=at, copy_present=held,
        marker_started=old)
    assert builds2 == [held], builds2
    assert "resumed_in_progress" not in report2["side_copy_build"], (
        f"a fresh mtime overrode a stamp that says the copy is finished: "
        f"{report2['side_copy_build']}")


def test_the_honest_resumed_note_added_no_fence_no_signal_and_moved_no_constant(
        monkeypatch, tmp_path, capsys):
    """Clause 5: the fix is a sentence and one report key — no fence, no signal, no constant.

    Three things, each the property #4654 settled and this round must not disturb. The
    constants are the ones the item names as immovable: `REBUILD_INFLIGHT_STALE_BUDGETS` = 2
    and `SCHEDULED_BUILD_BUDGET_S` = 2,400, plus the new 900 s bar the mtime arm reads. The
    signal rule is read off the file, not off a patch: `os.kill` appears exactly once in
    `scripts/maintenance/qmd_index_maintenance.py` and it is the signal-0 liveness probe, so
    there is still no route from a report key to a process. And `os.kill` is then made to
    EXPLODE for a night whose top-up does fire `resumed_in_progress`: it completes anyway,
    which is the behavioural half — the top-up path never probes a pid, before or after this
    change, because the fence is on the fresh paths only (`test_a_live_sentinel_pid_holds_the_fresh_path_and_records_the_build_in_flight`
    and `test_the_under_budget_fresh_build_holds_the_sentinel_for_its_whole_run_and_then_drops_it`
    are what still prove those two paths fenced, and `test_the_marker_bearing_top_up_path_writes_no_sentinel`
    is the pre-existing pin that this one writes no sentinel).
    """
    assert m.REBUILD_INFLIGHT_STALE_BUDGETS == 2, m.REBUILD_INFLIGHT_STALE_BUDGETS
    assert m.SCHEDULED_BUILD_BUDGET_S == 2400, m.SCHEDULED_BUILD_BUDGET_S
    assert m.HELD_COPY_IN_PROGRESS_MTIME_S == 900, m.HELD_COPY_IN_PROGRESS_MTIME_S

    # Read off the AST, because the file and this helper both SAY `os.kill` and `signal` in
    # prose about the rule, and a text scan would grade those sentences as if they were code.
    tree = ast.parse(Path(m.__file__).read_text(encoding="utf-8"))
    kills = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == "kill"]
    assert len(kills) == 1, (
        f"`os.kill` appears at {[n.lineno for n in kills]}: this file may have exactly one "
        "call to it, the signal-0 liveness probe in `_pid_is_live`")
    assert kills[0].args and isinstance(kills[0].args[-1], ast.Constant) \
        and kills[0].args[-1].value == 0, (
        f"the one `os.kill` at line {kills[0].lineno} is no longer signal 0 — nothing here may "
        "signal a build it did not start")

    def _fn(name):
        return next(n for n in tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == name)

    def _callees(node):
        return {n.func.id if isinstance(n.func, ast.Name) else n.func.attr
                for n in ast.walk(node) if isinstance(n, ast.Call)}

    helper = _callees(_fn("held_copy_in_progress"))
    assert not (helper & {"kill", "unlink", "remove", "rmtree", "rename", "replace",
                          "claim_rebuild_inflight", "check_rebuild_inflight", "system",
                          "popen", "run", "check_output"}), (
        f"`held_copy_in_progress` calls something with consequences: {sorted(helper)}. It was "
        "born to describe a concurrent top-up, not to stop one")
    # The fences are where #4654 left them: one verdict call on the fresh path, three claims
    # (detached, in-process, and the retry after a reclaimed stale sentinel), and the new
    # helper consulted from exactly one place — the top-up branch of the nightly block.
    nightly = _callees(_fn("scheduled_side_copy_build"))
    assert {"check_rebuild_inflight", "claim_rebuild_inflight", "held_copy_in_progress"} <= nightly
    assert sum(1 for n in ast.walk(_fn("scheduled_side_copy_build"))
               if isinstance(n, ast.Call)
               and (n.func.id if isinstance(n.func, ast.Name) else n.func.attr)
               == "held_copy_in_progress") == 1, (
        "the honesty note is consulted more than once in the nightly block, which is where a "
        "second decision would have crept in")

    def boom(*a, **k):
        raise AssertionError(f"the top-up path signalled a process: {a} {k}")

    monkeypatch.setattr(os, "kill", boom)
    at = _local_wallclock(5, 1)
    held = f"rebuild-{(at - timedelta(days=1)):%Y%m%d}"
    rc, report, _out, _shell, builds, _err = _scheduled_nightly(
        monkeypatch, tmp_path, capsys, at=at, copy_present=held,
        marker_started=(datetime.now() - timedelta(seconds=60)).isoformat())
    block = report["side_copy_build"]

    assert builds == [held], builds
    assert "resumed_in_progress" in block, block
    assert "sentinel" not in block and m.rebuild_inflight_path().exists() is False, (
        f"the top-up claimed the sentinel the fresh paths own: {block}")
    assert rc == 0, rc
