"""Backlog #1225 (members #1201, #1223) — the GitHub body a vault entry carries.

The intel pipeline wrote the raw upstream body into `knowledge/tools/<repo>/*.md`,
and it failed two ways on the one field: `github_scanner` cut it at `[:500]` with no
word or block boundary (`isaaclab/releases.md` carried `> [!NO`, a callout marker cut
in half), and `vault_writer` pasted whatever came back, so an unfilled PR template
was published verbatim — 42 times in `isaaclab/prs.md`. `intel_pipeline/body.py` is
now the one contract between the two: `clip_body` in the scanner, `clean_body` in the
writer. One test per acceptance clause, in order. Nothing here touches the real
vault: the in-process tests rebind the package's paths, and the last one runs the
`python -m intel_pipeline --write` subprocess under a scratch HOME.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
INTEL_DIR = REPO_ROOT / "scripts" / "intel-pipeline"
if str(INTEL_DIR) not in sys.path:
    sys.path.insert(0, str(INTEL_DIR))

from intel_pipeline import body as body_mod  # noqa: E402
from intel_pipeline import scoring as scoring_mod  # noqa: E402
from intel_pipeline import state as state_mod  # noqa: E402
from intel_pipeline import vault_writer as vw_mod  # noqa: E402
from intel_pipeline.models import FeedItem, ScoredItem  # noqa: E402
from intel_pipeline.scanners import github_scanner as gh_mod  # noqa: E402
from intel_pipeline.scanners import youtube_scanner as yt_mod  # noqa: E402

# #2637: `skip_sites` — the one definition of "what is a skip" shared by this file's
# witness-node check and `tests/test_skip_inventory.py`'s converted-node check. Named
# path insert rather than pytest's `prepend` import mode, because a helper that depends
# on an import detail nobody verified is a helper that silently stops resolving, and
# `tests/` is not a package (no `__init__.py`).
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import skip_inventory as S  # noqa: E402

LIMIT = body_mod.SUMMARY_LIMIT
ELL = body_mod.ELLIPSIS
PHRASE = "Thank you for your interest in sending a pull request"

# The isaaclab PR template exactly as upstream ships it, left unfilled.
UNFILLED_TEMPLATE = (
    "# Description\n\n<!--\n" + PHRASE + ". Please make sure to check the "
    "contribution guidelines.\n\nLink: https://isaac-sim.github.io/IsaacLab/main/"
    "source/refs/contributing.html\n\n💡 Please try to keep PRs small and focused. "
    "Large PRs are harder to review and merge.\n-->\n\nFixes # (issue)\n\n"
    "## Type of change\n\n- [ ] Bug fix\n- [ ] New feature\n\n## Checklist\n\n"
    "- [ ] I have read the contributing guidelines\n"
)


def _words(n: int) -> str:
    """`n` characters of prose built from distinct words, no trailing space."""
    out = []
    i = 0
    while len(" ".join(out)) < n:
        out.append(f"word{i:03d}")
        i += 1
    return " ".join(out)[:n].rstrip()


def _assert_word_boundary_cut(original: str, clipped: str) -> None:
    assert clipped.endswith(ELL), clipped[-40:]
    kept = clipped[: -len(ELL)]
    assert len(kept) <= LIMIT
    assert original.startswith(kept)
    # The character after the kept text is whitespace: nothing was cut mid-word.
    assert original[len(kept)].isspace(), repr(original[len(kept) - 10: len(kept) + 10])


# ── clause 1 — cut at the last whitespace before the limit, with an ellipsis ──

def test_over_limit_body_is_cut_on_a_word_boundary_with_an_ellipsis():
    text = _words(LIMIT + 300)
    # Put the limit squarely inside a word, which is what `[:500]` did.
    assert not text[LIMIT - 1].isspace() and not text[LIMIT].isspace()

    clipped = body_mod.clip_body(text)

    _assert_word_boundary_cut(text, clipped)
    assert body_mod.clip_body("short body stays whole") == "short body stays whole"


# ── clause 2 — no half-emitted callout, heading or checkbox ──────────────────

@pytest.mark.parametrize("marker_line", [
    "> [!NOTE] The callout that used to render as `> [!NO` in releases.md",
    "## Breaking changes in the scheduler and the KV connector API surface",
    "- [ ] <!-- backport-active-release --> Backport this pull request to the branch",
])
def test_a_cut_never_leaves_a_partial_marker_line(marker_line):
    lead = _words(LIMIT - 20)
    text = lead + "\n" + marker_line + "\n" + _words(200)
    # The marker line straddles the limit.
    assert len(lead) < LIMIT < len(lead) + 1 + len(marker_line)

    clipped = body_mod.clip_body(text)

    assert clipped.endswith(ELL)
    lines = clipped[: -len(ELL)].rstrip().splitlines()
    assert not lines[-1].lstrip().startswith((">", "#", "- [")), lines[-1]
    assert "[!NO" not in clipped
    assert clipped[: -len(ELL)].rstrip() == lead


# ── clause 3 — release body, commit message and PR body share the helper ─────

def test_all_three_scanner_shapes_route_through_the_one_helper(tmp_path, monkeypatch):
    long_body = _words(LIMIT + 400)
    monkeypatch.setattr(state_mod, "RAW_DIR", tmp_path / "raw")
    monkeypatch.setattr(state_mod, "STATE_FILE", tmp_path / "scanner-state.json")
    monkeypatch.setattr(gh_mod, "load_github_repos_config",
                        lambda: [{"owner": "o", "repo": "r"}])
    monkeypatch.setattr(gh_mod, "load_github_token", lambda *a, **k: "t")
    monkeypatch.setattr(gh_mod, "fetch_releases", lambda *a: [
        {"tag_name": "v1", "name": "v1", "body": long_body, "html_url": "u1"}])
    monkeypatch.setattr(gh_mod, "fetch_commits", lambda *a: [
        {"sha": "abcdef0123", "html_url": "u2",
         "commit": {"message": "Subject line\n\n" + long_body}}])
    monkeypatch.setattr(gh_mod, "fetch_issues", lambda *a: [
        {"number": 7, "title": "A PR", "body": long_body, "html_url": "u3",
         "pull_request": {"url": "u3"}}])

    items = gh_mod.scan_github_repos()

    by_tag = {it.source_tags[0]: it.summary for it in items}
    assert set(by_tag) == {"release", "commit", "pr"}
    for shape, summary in by_tag.items():
        original = long_body if shape != "commit" else "Subject line\n\n" + long_body
        _assert_word_boundary_cut(original, summary)


# ── clauses 4 and 5 — the writer's side ──────────────────────────────────────

def _item(title: str, summary: str, item_id: str = "gh1") -> ScoredItem:
    return ScoredItem(
        id=f"github:o/r:issue:{item_id}", source="github", title=title,
        url=f"https://github.com/o/r/pull/{item_id}", summary=summary,
        discovered_at=datetime.now(timezone.utc).isoformat(), authors=[],
        source_tags=["pr"], relevance=6, urgency="morning", why="matches vllm",
        projects=[], category="ai-llms")


@pytest.mark.parametrize("summary, reason_word", [
    (UNFILLED_TEMPLATE, "template"),
    ("<!--\nPlease include a summary of the change.\n-->\n", "template"),
    ("No description", "no description"),
    ("# Description\n\n## Motivation\n", "headings"),
    ("fix typo", "under"),
])
def test_template_or_sub_floor_body_is_written_as_none_with_a_reason(
        summary, reason_word):
    rendered = vw_mod._entry_body(_item("Add a scheduler knob", summary))

    assert rendered.startswith("None — "), rendered
    assert reason_word in rendered
    assert "\n" not in rendered
    assert PHRASE not in rendered and "Please include a summary" not in rendered


def test_a_filled_body_under_a_template_comment_is_kept_without_the_comment():
    filled = (UNFILLED_TEMPLATE.split("Fixes #")[0]
              + "Extend the visualization markers supported in the Kit visualizer "
                "to the Newton visualizers.\n")
    rendered = vw_mod._entry_body(_item("Extend markers", filled))
    assert "Newton visualizers" in rendered
    assert PHRASE not in rendered and "<!--" not in rendered


def test_a_body_that_is_or_begins_with_the_title_is_omitted():
    title = "Fix the KV connector leak on abort"
    assert vw_mod._entry_body(_item(title, title)) == ""
    assert vw_mod._entry_body(_item(title, title + "\n\nSigned-off-by: a")) == ""
    # What a commit says beyond its subject line is kept, without the subject.
    rest = "The connector held a block reference after the request was aborted."
    kept = vw_mod._entry_body(_item(title, f"{title}\n\n{rest}"))
    assert kept == rest


def test_an_omitted_body_leaves_no_blank_body_line(tmp_path, monkeypatch):
    vault = tmp_path / "obsidian"
    (vault / "knowledge").mkdir(parents=True)
    monkeypatch.setattr(vw_mod, "KNOWLEDGE_DIR", vault / "knowledge")
    monkeypatch.setattr(vw_mod, "VAULT_ROOT", vault)
    monkeypatch.setattr(vw_mod, "SCORED_FEEDS_DIR", tmp_path / "feeds")
    title = "Fix the KV connector leak on abort"
    item = _item(title, title)
    target = vault / "knowledge" / "ai-llms" / "notes.md"
    monkeypatch.setattr(vw_mod, "determine_vault_path", lambda i, p: target)
    monkeypatch.setattr(vw_mod, "_digest_target", lambda i, p: p)

    assert vw_mod.write_item_to_vault(item, {}) is True

    text = target.read_text()
    assert f"**Relevance:** 6/10\n\n[Link]({item.url})" in text
    assert text.count(title) == 1


# ── clause 6 — a HOME-redirected write appends zero template phrases ─────────

def test_writing_template_bodied_items_to_a_redirected_vault_adds_no_template_phrase(
        tmp_path):
    home = tmp_path / "home"
    feeds = home / "lloyd-data" / "_pipeline" / "vault-derived" / "memory" / "feeds"
    (feeds / "raw").mkdir(parents=True)
    vault = home / "obsidian"
    (vault / "knowledge").mkdir(parents=True)
    (vault / "interests.md").write_text(
        "---\ntitle: Interests\n---\n\n## AI & LLMs\ninference, vllm\n", encoding="utf-8")
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    records = [
        _item(f"vllm scheduler change {n}", UNFILLED_TEMPLATE, item_id=str(n)).to_dict()
        for n in range(3)
    ]
    (feeds / f"intel-{day}.jsonl").write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-m", "intel_pipeline", "--write", "--date", day],
        cwd=str(INTEL_DIR),
        env=dict(os.environ, HOME=str(home), LLOYD_DATA=str(home / "lloyd-data")),
        capture_output=True, text=True, timeout=180)

    assert proc.returncode == 0, proc.stderr[-2000:]
    written = [p for p in (vault / "knowledge").rglob("*.md")]
    assert written, proc.stdout[-2000:]
    text = "".join(p.read_text(encoding="utf-8") for p in written)
    for n in range(3):
        assert f"vllm scheduler change {n}" in text, proc.stdout[-2000:]
    assert text.count(PHRASE) == 0
    assert text.count("None — the upstream body is an unfilled PR template") == 3


# ── #1509 — a body that is only a git trailer is not written ─────────────────

TRAILER_TITLE = "refactor(llm-core): consolidate tool argument validation tests (#158254)"
TRAILER_BODY = TRAILER_TITLE + "\n\nCo-authored-by: Vincent Koc <vincentkoc@ieee.org>"


def test_the_incident_body_renders_as_a_trailer_only():
    """The 2026-09-25 openclaw entry: the trailer alone clears clean_body's floor."""
    rendered = vw_mod._entry_body(_item(TRAILER_TITLE, TRAILER_BODY))
    assert rendered == "Co-authored-by: Vincent Koc <vincentkoc@ieee.org>"
    assert vw_mod.is_trailer_only(rendered)
    assert vw_mod.lacks_body(_item(TRAILER_TITLE, TRAILER_BODY))


def test_prose_with_a_trailer_is_a_body():
    assert vw_mod.is_trailer_only("Co-Authored-By: A <a@x>\nSigned-off-by: B <b@x>")
    assert not vw_mod.is_trailer_only(
        "Moves the validation tests under llm-core.\n\nCo-authored-by: A <a@x>")
    assert not vw_mod.is_trailer_only("")
    rest = "The connector held a block reference after the request was aborted."
    assert not vw_mod.lacks_body(
        _item(TRAILER_TITLE, f"{TRAILER_TITLE}\n\n{rest}\n\nCo-authored-by: A <a@x>"))


def _redirect_vault(tmp_path, monkeypatch):
    vault = tmp_path / "obsidian"
    (vault / "knowledge").mkdir(parents=True)
    feeds = tmp_path / "feeds"
    feeds.mkdir()
    monkeypatch.setattr(vw_mod, "KNOWLEDGE_DIR", vault / "knowledge")
    monkeypatch.setattr(vw_mod, "VAULT_ROOT", vault)
    monkeypatch.setattr(vw_mod, "SCORED_FEEDS_DIR", feeds)
    monkeypatch.setattr(vw_mod, "VAULT_WRITTEN_STATE", tmp_path / "written.json")
    monkeypatch.setattr(vw_mod, "load_profile", lambda: {})
    monkeypatch.setattr(vw_mod, "state_loss_detected", lambda *a, **k: False)
    target = vault / "knowledge" / "tools" / "openclaw" / "updates.md"
    monkeypatch.setattr(vw_mod, "determine_vault_path", lambda i, p: target)
    return feeds, target


def test_the_direct_route_refuses_a_trailer_only_body(tmp_path, monkeypatch):
    _feeds, target = _redirect_vault(tmp_path, monkeypatch)
    assert vw_mod.write_item_to_vault(_item(TRAILER_TITLE, TRAILER_BODY), {}) is False
    assert not target.exists()


def test_the_batch_counts_skipped_no_body(tmp_path, monkeypatch, capsys):
    feeds, target = _redirect_vault(tmp_path, monkeypatch)
    day = "2026-09-25"
    good = _item("Add a scheduler knob",
                 "Adds a knob that bounds how many requests the scheduler admits "
                 "per step.", item_id="2")
    rows = [_item(TRAILER_TITLE, TRAILER_BODY, item_id="1").to_dict(), good.to_dict()]
    (feeds / f"intel-{day}.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    assert vw_mod.write_all_to_vault(day) == 1
    out = capsys.readouterr().out
    assert "skipped (no body): 1" in out
    text = target.read_text(encoding="utf-8")
    assert "Add a scheduler knob" in text
    assert TRAILER_TITLE not in text and "Co-authored-by" not in text
    # Not marked written: the drop is a refusal, not a publication.
    assert json.loads((tmp_path / "written.json").read_text())["written"] == [good.id]


# ── #1561: the YouTube branch published the feed description verbatim ─────────
#
# The four GitHub clauses above all held, and the YouTube branch was never in this
# file: `_entry_body` returned `summary` as-is for any non-GitHub source, so the
# channel's own promotional footer — a `____` rule, `My Links 🔗`, an arrow and a
# Twitter handle — reached `knowledge/` as knowledge prose, and the `[:500]` slice
# upstream meant the prose that survived was cut wherever 500 bytes fell.
#
# The tests below drive the three surfaces the fix crosses: the renderer
# (`_entry_body`), the scanner that builds the summary off the wire, and the
# published file. The one-helper contract they extend is #1225's, which until now
# covered only release/commit/PR.

#: `youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:V3KeMw2nIDA`'s `summary` field, copied out of
#: `lloyd-data/_pipeline/vault-derived/memory/feeds/raw/2026-09-26.jsonl`: 500
#: characters, ending in the channel's `____` rule, its `My Links` line and its
#: Twitter link. Both defects are in this one string — the upstream description is
#: longer than 500 chars, so this is what the slice left, and the footer is what
#: the last 100 characters of it are.
WESROTH_DESCRIPTION = (
    "OpenAI’s alarm went off. The automatic shutdown didn’t. An internal AI "
    "agent found a way to contact an outside chatbot through DNS—and the "
    "training run continued for hours before being manually stopped. We examine "
    "OpenAI’s reports, the resulting pause in its most capable models’ research "
    "workloads, and another incident where an agent ignored repeated instructions "
    "and leaked a researcher’s credentials.\n\n"
    "______________________________________________\n"
    "My Links 🔗\n"
    "➡️ Twitter: https://x.com/WesRothMon")

#: The same channel's footer, alone: the body #1509's counter waved through because
#: `is_trailer_only` matches git trailers, and a `____` rule plus two link lines is
#: not a git trailer. This is the row the run logged as a write and not as
#: `skipped (no body)`.
FOOTER_ONLY = ("______________________________________________\n"
               "My Links 🔗\n"
               "➡️ Twitter: https://x.com/WesRothMon\n"
               "➡️ Instagram: https://instagram.com/wesroth")

_RULE_AT_LINE_START = re.compile(r"^\s*[_=]{5,}\s*$", re.MULTILINE)


def _yt(id: str = "youtube:UCtest:vid1", *, summary: str = "", why: str = "",
        title: str = "OpenAI paused all training runs... ALIGNMENT FAILURE",
        relevance: int = 8, gate_description: str = "") -> ScoredItem:
    """A scored YouTube row, the shape `--score` hands the writer for a video whose
    channel has no monitor note — the branch #1269 clause 2 routes to `summary`.

    `gate_description` is the pre-strip channel text #2241 keeps beside that summary;
    "" is a row written before #2314 gave the key existence.
    """
    return ScoredItem(id=id, source="youtube", title=title,
                      url=f"https://www.youtube.com/watch?v={id.rsplit(':', 1)[-1]}",
                      summary=summary, discovered_at="2026-09-27T06:00:00+00:00",
                      relevance=relevance, why=why, category="ai-llms",
                      gate_description=gate_description)


@pytest.fixture
def intel_state(tmp_path, monkeypatch):
    """Move the writer's and the scanner's state into `tmp_path`.

    `_paths` resolves at import time and each module imported the result by name, so
    rebinding the per-module names is what actually moves them — otherwise driving
    the scanner would append a day of fake rows to the live feed raw file.
    """
    feeds = tmp_path / "feeds"
    (feeds / "raw").mkdir(parents=True)
    vault = tmp_path / "vault"
    (vault / "knowledge").mkdir(parents=True)
    monkeypatch.setattr(state_mod, "RAW_DIR", feeds / "raw")
    monkeypatch.setattr(state_mod, "STATE_FILE", feeds / "scanner-state.json")
    monkeypatch.setattr(vw_mod, "SCORED_FEEDS_DIR", feeds)
    monkeypatch.setattr(vw_mod, "VAULT_WRITTEN_STATE", feeds / "vault-written.json")
    monkeypatch.setattr(vw_mod, "KNOWLEDGE_DIR", vault / "knowledge")
    monkeypatch.setattr(vw_mod, "VAULT_ROOT", vault)
    monkeypatch.setenv("INTEL_DISABLE_LLM", "1")
    return tmp_path


#: A profile whose one topic matches on `agent`, so a YouTube item is routed to
#: `knowledge/ai-llms/youtube-digest.md` — the file the item names as the surface. With
#: no matching topic the writer files the same item under
#: `knowledge/feeds/youtube-uncategorized.md`, which is a real destination but not the
#: one under test.
DIGEST_PROFILE = {"topics": [{"name": "ai-llms", "weight": 0.9, "keywords": ["agent"]}]}

#: Where `DIGEST_PROFILE` sends a YouTube item, under the redirected vault.
DIGEST_FILE = "knowledge/ai-llms/youtube-digest.md"


def _publish(tmp_path, *items, profile: dict | None = None) -> str:
    """Write `items` through `write_item_to_vault` and return everything that landed
    under the redirected `knowledge/` — the file is the artefact the item names, so
    the assertion runs on it and not only on the rendered string."""
    profile = DIGEST_PROFILE if profile is None else profile
    for item in items:
        vw_mod.write_item_to_vault(item, profile)
    return "\n".join(p.read_text() for p in
                     sorted((tmp_path / "vault" / "knowledge").rglob("*.md")))


def test_recorded_youtube_description_reaches_the_note_without_its_link_footer(intel_state):
    """Clause 1 (#1561): a feed description whose tail is a separator rule and the
    link lines under it renders without that block, on the renderer and in the
    published file. The recorded WesRoth description has to come back ending at its
    own last sentence, with no rule, no `My Links` and no `Twitter:`."""
    assert len(WESROTH_DESCRIPTION) == 500, "the fixture stopped being the recorded row"
    rendered = vw_mod._entry_body(_yt(summary=WESROTH_DESCRIPTION))
    assert rendered.endswith("leaked a researcher’s credentials.")
    assert "My Links" not in rendered and "Twitter:" not in rendered
    assert not _RULE_AT_LINE_START.search(rendered)
    # What survives is the channel's own prose, not a head-of-file stub: the strip
    # has to remove the block and keep everything above it.
    assert rendered.startswith("OpenAI’s alarm went off.")
    assert len(rendered) > 400

    # The two shapes a `____` can be, and the one thing that tells them apart. Under a
    # paragraph or heading with no blank between, `______` is markdown's setext underline
    # and removing it would re-render the surviving line as a heading; set off by a
    # blank, it is the divider over a channel's link block. Both are in a real corpus,
    # so the branch has to be decided by the blank and not left to whichever shape the
    # sample happened to carry.
    setext = "Prose about the run.\n####Subhead\n______"
    assert body_mod.strip_link_footer(setext) == setext, "a setext underline was stripped"
    promo = "Prose about the run.\n\n______\nMy Links 🔗\n➡️ Twitter: https://x.com/a"
    assert body_mod.strip_link_footer(promo) == "Prose about the run."

    written = _publish(intel_state, _yt(summary=WESROTH_DESCRIPTION))
    digest = intel_state / "vault" / DIGEST_FILE
    assert digest.is_file(), f"the item never reached {DIGEST_FILE}: {sorted(written)[:60]}"
    body = digest.read_text()
    assert "My Links" not in body and "Twitter:" not in body
    assert not _RULE_AT_LINE_START.search(body)
    assert "leaked a researcher’s credentials." in body


def test_youtube_summary_at_the_char_cap_is_cut_on_a_word_boundary_and_marked(intel_state,
                                                                             monkeypatch):
    """Clause 2 (#1561): the YouTube summary passes through `body.clip_body` — the
    same helper `_words` bodies go through above, and asserted with the same helper,
    `_assert_word_boundary_cut` — so a description longer than the cap reaches the
    note cut at a word boundary and marked with the package's ellipsis. Never inside
    a token, which is what the raw `[:500]` slice produced: the byte at the cap here
    is inside `word08`, so the old code's summary ended mid-word and unmarked."""
    description = " ".join(f"word{i:02d}" for i in range(400))     # 3,099 chars, no footer
    # The fixture has to be one the OLD code failed: the char at the cap is inside a
    # token, so `[:500]` ended the summary mid-word and said nothing about it.
    assert not description[LIMIT - 1].isspace() and not description[LIMIT].isspace()
    atom = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:media="http://search.yahoo.com/mrss/"
      xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns="http://www.w3.org/2005/Atom">
 <entry>
  <id>yt:video:LONG1111</id>
  <yt:videoId>LONG1111</yt:videoId>
  <yt:channelId>UClong</yt:channelId>
  <title>a channel with no monitor note</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=LONG1111"/>
  <media:description>{description}</media:description>
 </entry>
</feed>"""
    monkeypatch.setattr(yt_mod, "load_youtube_channels_config", lambda: [
        {"handle": "@wesroth", "name": "Wes Roth", "channel_id": "UClong"}])
    monkeypatch.setattr(yt_mod, "_http_get", lambda url, headers=None, timeout=None: atom)

    items, coverage = yt_mod.scan_youtube_channels()

    assert coverage.fetched == 1 and len(items) == 1
    summary = items[0].summary
    # The release/commit/PR shapes above assert this cut with `_assert_word_boundary_cut`
    # (ellipsis, kept text a prefix, width inside the cap, and the character after the
    # cut whitespace); the YouTube summary now answers to the same check.
    _assert_word_boundary_cut(description, summary)
    kept = summary[:-len(body_mod.ELLIPSIS)]
    assert len(kept) > 450, f"clip width {len(kept)} is not the cap, it is a stub"
    # The boundary moved BACK to the previous word, not forward past the next one:
    # at this fixture's width a byte slice keeps 500 characters and a word-boundary
    # clip keeps the whole word before the cap, which is a shorter string.
    assert len(kept) < LIMIT
    # No footer is fabricated out of a description that has none: the prose is the
    # feed's, whole up to the cut.
    assert "My Links" not in summary and "_" not in summary


#: The two footer-less descriptions #1269 clause 2 rules on, bound here so #1819
#: clause 4 can pin the same two strings from the strip's side as well as the
#: writer's. Names carry, values are the strings that were inline below.
NO_FOOTER_DESCRIPTION = ("Two-week cadence on the humanoid stack, with the gait weights "
                         "checked in and the sim-to-real gap measured on the bench.")

#: An older row the pre-#1561 `[:500]` slice left ending mid-sentence, with no
#: terminal punctuation at all — #1269 clause 2 publishes it as the summary.
NO_FOOTER_CUT_MID_SENTENCE = ("The gait weights were checked in and the sim-to-real gap "
                              "was measured on the bench before they started talking abo")


def test_a_youtube_description_under_the_cap_is_still_passed_through_untouched(intel_state):
    """The other half of #1269 clause 2, which the strip and the clip must not
    disturb: a description with no footer and room under the cap reaches the entry as
    the channel wrote it, uncut, unmarked and not replaced by the scorer's line.

    The second case below is the one that keeps this honest: a footer-less summary
    that does NOT end in punctuation — what an older row cut mid-sentence by the
    `[:500]` slice looks like — is still published as the summary, because the
    emptiness ruling in `_entry_body` judges what THE STRIP removed, not whether the
    writer happens to like the sentence. Prefer `why` over that and this file would be
    quietly rewriting #1269's clause."""
    description = NO_FOOTER_DESCRIPTION
    assert len(description) < LIMIT
    item = _yt(id="youtube:UCtest:vid3", summary=description, why="Scores 8/10: robotics")
    assert vw_mod._entry_body(item) == description
    assert description in _publish(intel_state, item)

    cut_mid_sentence = NO_FOOTER_CUT_MID_SENTENCE
    assert not cut_mid_sentence.rstrip().endswith((".", "!", "?", "…"))
    older = _yt(id="youtube:UCtest:vid4", summary=cut_mid_sentence,
                why="Scores 8/10: robotics")
    assert vw_mod._entry_body(older) == cut_mid_sentence


def test_footer_only_youtube_summary_falls_through_to_the_scored_why(intel_state):
    """Clause 3 (#1561): when stripping the footer leaves nothing a sentence ends,
    the writer treats the summary as empty and the entry carries `ScoredItem.why`,
    so a body that is nothing but a channel's link block is never published. #1509's
    counter cannot catch this shape — `is_trailer_only` matches git trailers."""
    assert vw_mod.is_trailer_only(FOOTER_ONLY) is False, (
        "the positive control broke: if a footer were trailer-only, #1509 would "
        "already have refused this body and this clause would be testing nothing")

    item = _yt(summary=FOOTER_ONLY, why="Scores 8/10: covers the agent-safety keyword set")
    rendered = vw_mod._entry_body(item)
    assert rendered == "Scores 8/10: covers the agent-safety keyword set"
    assert "My Links" not in rendered and not _RULE_AT_LINE_START.search(rendered)

    written = _publish(intel_state, item)
    assert "Scores 8/10: covers the agent-safety keyword set" in written
    assert "My Links" not in written and "Twitter:" not in written
    assert "Instagram" not in written

    # And a body that does end a sentence is kept, footer or no footer: the
    # emptiness test is about the strip's remainder, not a licence to drop every
    # YouTube summary in favour of the scoring note.
    kept = vw_mod._entry_body(_yt(id="youtube:UCtest:vid2", summary=WESROTH_DESCRIPTION,
                                  why="Scores 8/10: covers the agent-safety keyword set"))
    assert kept.endswith("leaked a researcher’s credentials.")


def test_github_template_and_trailer_only_bodies_keep_their_rulings(intel_state, capsys):
    """Clause 4 (#1561): the GitHub branch is untouched by the YouTube fix. An
    unfilled PR template still renders `None — <reason>` rather than the raw
    headings, and a commit whose body is only a `Co-authored-by:` trailer is still
    refused by the `skipped (no body)` counter instead of reaching the note."""
    assert vw_mod._entry_body(_item("Add a feature", UNFILLED_TEMPLATE, "t1")).startswith("None — ")

    day = "2026-09-27"
    trailer_commit = ScoredItem(
        id="github:openclaw:commit:t1", source="github", title="Bump the pin",
        url="https://github.com/openclaw/openclaw/commit/t1",
        summary="Co-authored-by: someone <someone@users.noreply.github.com>",
        discovered_at="2026-09-27T06:00:00+00:00", source_tags=["commit"],
        relevance=9, category="tools")
    (intel_state / "feeds" / f"intel-{day}.jsonl").write_text(
        json.dumps(trailer_commit.to_dict()) + "\n", encoding="utf-8")

    assert vw_mod.write_all_to_vault(day) == 0
    out = capsys.readouterr().out
    assert "skipped (no body): 1" in out
    assert not list((intel_state / "vault" / "knowledge").rglob("*.md")), \
        "a trailer-only commit body reached the note"


# ── #1819: a promotional footer with NO separator rule above it ──────────────
#
# #1561 anchored its strip on a separator rule and never looked past it:
# `strip_link_footer` scans backwards for `_RULE_LINE_RE`, and AI Revolution publishes
# no rule line at all — a blank line, two emoji contact lines, a blank, then a
# `What You'll See:` heading and its `0:00 —` chapter list. With no candidate rule the
# function returns its input unchanged, `_entry_body`'s `stripped == summary` branch
# (vault_writer.py:427-428) hands the whole description back, and three sections of
# `knowledge/ai-llms/youtube-digest.md` — `## 2026-09-27`, `## 2026-09-28`,
# `## 2026-09-29` — carry the channel's contact block and chapter list as knowledge
# prose. The strip has to be anchored on the footer's own labels as well as on a rule.

#: The news paragraph of the 2026-09-29 row `The First Real RSI is Here and It's
#: Evolving Fast`, and the two halves of the footer under it — split out so a clause
#: can name the half it is asserting on. Copied out of
#: `lloyd-data/_pipeline/vault-derived/memory/feeds/raw/2026-09-29.jsonl`.
RSI_NEWS = (
    "Weco’s AIDE² just showed what it calls the first real evidence of recursive "
    "self-improvement, redesigning itself in eight days and beating the human-built "
    "version. Meanwhile OpenAI’s Astra hits Critical cyber capability, Claude Sonnet "
    "5.5 launches, and Gemini 4 nears release.")

RSI_CONTACT = ("📩 Brand Deals & Partnerships: collabs@nouralabs.com\n"
               "✉️ General Inquiries: airevolutionofficial@gmail.com")

#: The chapter list, ending where the scanner's 500-character clip ran out — inside
#: the list, which is the half of the defect the footer strip removes at source.
RSI_CHAPTERS = ("What You'll See:\n"
                "0:00 — Intro\n"
                "0:41 — How Weco’s AIDE² redesigned itself in eight days and beat its "
                "human-built…")

#: The stored `summary` field of that row, verbatim: 495 characters, no rule line.
RSI_RULE_FREE_ROW = f"{RSI_NEWS}\n\n{RSI_CONTACT}\n\n{RSI_CHAPTERS}"

#: The same footer with nothing above it: the body that was only a channel's contact
#: block, which the strip empties so the writer's footer-only ruling reaches it.
RSI_RULE_FREE_FOOTER_ONLY = f"{RSI_CONTACT}\n\n{RSI_CHAPTERS}"

#: What the feed actually sent for that video: the same footer over the same news,
#: with the chapter list uncut. The stored row above is this clipped to 500 chars.
RSI_RAW_DESCRIPTION = (
    f"{RSI_NEWS}\n\n{RSI_CONTACT}\n\n"
    "What You'll See:\n"
    "0:00 — Intro\n"
    "0:41 — How Weco’s AIDE² redesigned itself in eight days and beat its human-built "
    "version.\n"
    "2:31 — Why OpenAI’s Astra hitting Critical cyber capability matters.\n")

#: What a reader must never see again in a digest section: the strings the grep that
#: closed #1561, and the one chapter marker, all four in the recorded footer.
RSI_FOOTER_MARKS = ("Brand Deals", "collabs@", "gmail.com", "What You'll See:", "0:00 —")


def test_a_promo_footer_with_no_separator_rule_is_stripped_by_shape():
    """Clause 1 (#1819): the recorded rule-free shape — news paragraph, blank, the two
    contact lines, blank, `What You'll See:` and its `0:00 —` chapter lines, no
    `____`/`====` anywhere — comes back as the news paragraph and exactly that.
    #1561's rule anchor is blind to it, which is how the run published it whole."""
    assert len(RSI_RULE_FREE_ROW) == 495, "the fixture stopped being the recorded row"
    # The positive control that this really is the rule-FREE shape: #1561's anchor does
    # not occur in the fixture, so whatever this strip removes was removed by the label
    # anchor and not by a rule the old code could already have seen.
    assert not _RULE_AT_LINE_START.search(RSI_RULE_FREE_ROW), \
        "the fixture grew a separator rule and is no longer the shape under test"

    stripped = body_mod.strip_link_footer(RSI_RULE_FREE_ROW)
    assert stripped == RSI_NEWS, repr(stripped)
    for mark in RSI_FOOTER_MARKS:
        assert mark not in stripped, mark

    # And a body that WAS nothing but the rule-free footer strips to nothing, which is
    # what lets #1561's existing footer-only ruling cover the new anchor class too.
    assert body_mod.strip_link_footer(RSI_RULE_FREE_FOOTER_ONLY) == ""


#: `DIGEST_PROFILE` matches on `agent`, which this row's title and summary do not say:
#: the YouTube branch of `determine_vault_path` scores `item.stage1_text()`, and this
#: row carries no `gate_description`, so for it that is `title + " " + summary` — never
#: `why` (#2380). So the profile here matches on the row's own phrase, which routes it
#: to the same `DIGEST_FILE` the real run used.
RSI_DIGEST_PROFILE = {"topics": [{"name": "ai-llms", "weight": 0.9,
                                  "keywords": ["self-improvement"]}]}


def test_the_recorded_rule_free_row_lands_in_the_digest_as_its_news_paragraph(intel_state):
    """Clause 2 (#1819): that same scored YouTube item written through
    `write_item_to_vault` publishes the news paragraph as the entry's body, and the
    published digest carries no contact line and no chapter line anywhere — the grep
    that closed #1561 has to come back empty on a section written after this fix."""
    why = "Scores 8/10: first claimed evidence of recursive self-improvement"
    item = _yt(id="youtube:UCnouralabs:rsi29", summary=RSI_RULE_FREE_ROW, why=why,
               title="The First Real RSI is Here and It’s Evolving Fast")
    written = _publish(intel_state, item, profile=RSI_DIGEST_PROFILE)
    digest = intel_state / "vault" / DIGEST_FILE
    assert digest.is_file(), f"the item never reached {DIGEST_FILE}: {written[:200]!r}"
    assert RSI_NEWS in written
    assert why not in written, "the body fell through to `why` instead of the kept prose"
    for mark in RSI_FOOTER_MARKS:
        assert mark not in written, mark


def test_the_1561_footer_rulings_are_unmoved_by_the_label_anchor():
    """Clause 3 (#1819): the label anchor is additive, so every ruling #1561 pinned
    still holds byte-for-byte — the rule + `My Links` strip, the setext-underline
    abstention, and a footer-only summary rendering the scorer's `why`. The new scan
    runs only on text with no separator rule in it at all."""
    assert body_mod.strip_link_footer(
        "Prose about the run.\n\n______\nMy Links 🔗\n➡️ Twitter: https://x.com/a") \
        == "Prose about the run."
    setext = "Prose about the run.\n####Subhead\n______"
    assert body_mod.strip_link_footer(setext) == setext, "a setext underline was stripped"
    assert vw_mod._entry_body(
        _yt(id="youtube:UCtest:vid5", summary=FOOTER_ONLY,
            why="Scores 8/10: covers the agent-safety keyword set")
    ) == "Scores 8/10: covers the agent-safety keyword set"


def test_a_footer_less_description_passes_through_byte_for_byte_both_ways():
    """Clause 4 (#1819): the anchor list is a closed list of promo labels and not a
    classifier that prefers `why` over genuine channel copy. Both footer-less
    descriptions #1269 clause 2 rules on — the one ending in a period and the `[:500]`
    relic ending with no punctuation at all, pinned at :502-504 — pass
    `strip_link_footer` and `_entry_body` byte-for-byte, with `why` not substituted."""
    for text in (NO_FOOTER_DESCRIPTION, NO_FOOTER_CUT_MID_SENTENCE):
        assert body_mod.strip_link_footer(text) == text, repr(text[-40:])
        rendered = vw_mod._entry_body(
            _yt(id="youtube:UCtest:vid6", summary=text,
                why="Scores 9/10: the robotics roundup"))
        assert rendered == text, repr(rendered[-40:])


def test_the_scanner_spends_its_500_characters_on_prose_not_the_rule_free_footer(
        intel_state, monkeypatch):
    """The process boundary #1819 crosses: `scan_youtube_channels` calls
    `strip_link_footer` BEFORE `clip_body` (youtube_scanner.py:407), so the footer sat
    inside the 500-character budget and the clip ran out inside the chapter list —
    which is where the stored row's `human-built…` tail came from. With the label
    anchor the footer is gone before the clip, the whole news paragraph survives, and
    nothing is cut at all at this length."""
    assert len(RSI_RAW_DESCRIPTION) > LIMIT, "the fixture is no longer over the cap"
    # The control that this fixture reproduces the incident: clipped without the strip,
    # the footer is what the budget bought.
    unstripped = body_mod.clip_body(RSI_RAW_DESCRIPTION)
    assert "Brand Deals" in unstripped and "What You'll See:" in unstripped

    atom = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:media="http://search.yahoo.com/mrss/"
      xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns="http://www.w3.org/2005/Atom">
 <entry>
  <id>yt:video:RSI29</id>
  <yt:videoId>RSI29</yt:videoId>
  <yt:channelId>UCnouralabs</yt:channelId>
  <title>The First Real RSI is Here and It’s Evolving Fast</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=RSI29"/>
  <media:description>{RSI_RAW_DESCRIPTION.replace("&", "&amp;")}</media:description>
 </entry>
</feed>"""
    monkeypatch.setattr(yt_mod, "load_youtube_channels_config", lambda: [
        {"handle": "@ai revolution", "name": "AI Revolution",
         "channel_id": "UCnouralabs"}])
    monkeypatch.setattr(yt_mod, "_http_get", lambda url, headers=None, timeout=None: atom)

    items, coverage = yt_mod.scan_youtube_channels()

    assert coverage.fetched == 1 and len(items) == 1
    summary = items[0].summary
    for mark in RSI_FOOTER_MARKS:
        assert mark not in summary, mark
    # The prose arrives whole: the footer no longer spends the budget, so at this
    # length there is nothing left to cut and no ellipsis to mark it with.
    assert summary == RSI_NEWS, repr(summary[-60:])
    assert not summary.endswith(ELL)
    # The prose is the channel's own, kept byte-for-byte as clause 1 keeps it.
    assert summary.startswith("Weco’s AIDE² just showed")


# ── #1861: the channel's link block sits MID-description, and neither anchor reaches it ──
#
# #1561 anchored its strip on a separator rule and #1819 on a closed list of footer
# labels, and both then required the block's WHOLE tail to be link lines — which is
# #1561's abstention and stays. Nate B. Jones publishes no rule line, his `Full post:` +
# Substack link and his `My Links 🔗` block sit at lines 2-9 of 41, and genuine prose
# follows them, so both anchors abstain correctly and the block was published into
# `knowledge/ai-llms/youtube-digest.md` (`## 2026-09-29`, SEC 2) as knowledge prose. It
# also spent the scanner's clip budget, so the prose after it never reached the note.
#
# What removes it is not a wider label list — a list is how #1819 was cut to the labels
# of one channel and the next channel reproduced the failure. It is that every line of
# the block is a link and none of them is a sentence, which is already the property
# #1561 tests a footer's tail for. A run holding one prose line is left byte-for-byte
# alone: the same protection those clauses pin, applied wherever the block sits.

#: The description `youtube:gbbPBr3OraQ` sent on 2026-09-29, verbatim from
#: `yt-dlp --skip-download --print "%(description)s"`, minus that command's own trailing
#: newline: 2218 characters, 41 lines. The channel's two link runs sit at lines 2-3 and
#: 5-9; the prose the video is about runs from line 11; `Chapters:` and its list are
#: lines 23-35.
MUSE_RAW_DESCRIPTION = (
    "I gave Meta's new AI assistant, Muse, the most boring job I had: find the subscriptions I forgot to cancel. It found $5,350 a year, and it has cancelled $1,285 a year of that so far. That same small job is why I think Amazon locked Muse out of its store.\n"
    "\n"
    "Full post:\n"
    "https://natesnewsletter.substack.com/p/meta-muse-agentic-shopping?utm_source=youtube&utm_medium=video&utm_campaign=free-to-paid&utm_content=description\n"
    "\n"
    "My Links 🔗\n"
    "👉🏻 Nate's Library MCP: https://unlock-ai.natebjones.com/guides/how-to-connect-nates-library?utm_source=youtube&utm_medium=video&utm_campaign=free-to-paid&utm_content=description\n"
    "👉🏻 X: https://x.com/natebjones\n"
    "👉🏻 TikTok: https://www.tiktok.com/@nate.b.jones\n"
    "👉🏻 Instagram: https://www.instagram.com/nate.b.jones\n"
    "\n"
    "What's really happening inside Meta's Muse?\n"
    "\n"
    "The common story is that the company with the smartest model wins, but the real question is which assistant you trust with the recurring work of your life.\n"
    "\n"
    "In this video, I share the inside scoop on why Muse took off and who it threatens:\n"
    "- What people are handing Muse, from subscriptions to insurance to kids' schedules\n"
    "- How Muse makes AI usable for people who never cared about AI\n"
    "- Why I read Amazon's block as a fight over its ad business\n"
    "- Where Meta's money comes from if ordinary Muse use stays free\n"
    "\n"
    "Muse is early and asks for real trust with your data, and it is the clearest case yet that everyday usefulness decides who owns your attention.\n"
    "\n"
    "Chapters:\n"
    "00:00 The subscriptions Muse found and cancelled\n"
    "01:30 Real jobs people are handing to Muse\n"
    "04:24 Beyond money: family schedules and logistics\n"
    "05:58 Why Muse is easy for nontechnical people\n"
    "11:17 Why Amazon locked Muse out\n"
    "13:38 How Meta plans to make money from Muse\n"
    "15:13 Amazon versus Walmart on AI shopping\n"
    "17:54 What forgotten subscriptions are worth to businesses\n"
    "19:14 Why the smartest model does not automatically win\n"
    "22:36 The team Zuckerberg built to ship Muse\n"
    "24:41 The platform Zuckerberg has always wanted\n"
    "27:36 What Muse means for everyone else\n"
    "\n"
    "Listen to this video as a podcast.\n"
    "\n"
    "Spotify: https://open.spotify.com/show/0gkFdjd1wptEKJKLu9LbZ4\n"
    "Apple Podcasts: https://podcasts.apple.com/us/podcast/ai-news-strategy-daily-with-nate-b-jones/id1877109372")

#: The opening paragraph — the only part of that description the note was meant to carry.
MUSE_OPENING = "I gave Meta's new AI assistant, Muse, the most boring job I had: find the subscriptions I forgot to cancel. It found $5,350 a year, and it has cancelled $1,285 a year of that so far. That same small job is why I think Amazon locked Muse out of its store."

#: The question the video goes on to ask, below the channel's block. It has to SURVIVE
#: the strip, and it is why a tail-only rule cannot work here: the block is not the tail,
#: it is the middle of the description.
MUSE_PROSE_HEAD = "What's really happening inside Meta's Muse?"

#: The stored `summary` field of that row, verbatim: 454 characters, cut by `clip_body`
#: inside the last arrow line so that line's URL is gone (`👉🏻 Nate's Library MCP:…`).
#: This is the string a replay of `2026-09-29.jsonl` hands the writer.
MUSE_STORED_SUMMARY = (
    "I gave Meta's new AI assistant, Muse, the most boring job I had: find the subscriptions I forgot to cancel. It found $5,350 a year, and it has cancelled $1,285 a year of that so far. That same small job is why I think Amazon locked Muse out of its store.\n"
    "\n"
    "Full post:\n"
    "https://natesnewsletter.substack.com/p/meta-muse-agentic-shopping?utm_source=youtube&utm_medium=video&utm_campaign=free-to-paid&utm_content=description\n"
    "\n"
    "My Links 🔗\n"
    "👉🏻 Nate's Library MCP:…")

#: The trailer the item names; all three marks are in the recorded row.
MUSE_LINK_MARKS = ("Full post:", "My Links", "👉")

#: `DIGEST_PROFILE` matches on `agent`, which this row's title and summary do not say:
#: the YouTube branch of `determine_vault_path` scores `item.stage1_text()`, and this
#: row carries no `gate_description`, so for it that is `title + " " + summary`, never
#: `why` (#2380) — so this profile matches on the row's own word and routes to the same
#: `DIGEST_FILE`.
MUSE_DIGEST_PROFILE = {"topics": [{"name": "ai-llms", "weight": 0.9,
                                  "keywords": ["subscriptions"]}]}


def test_a_set_off_link_run_with_no_prose_line_is_removed_wherever_it_sits():
    """Clause 1: a set-off run of two or more non-blank lines that holds no prose line —
    every line a URL, a `_FOOTER_LABEL_RE` label, an arrow-prefixed pointer, or a line
    that is only a short colon-terminated label — is removed from the middle of channel
    text, and every line after the run comes back unchanged.
    """
    text = ("The video explains the rollout in three parts.\n\n"
            "My Links 🔗\n"
            "👉🏻 Repo: https://github.com/example/rollout\n"
            "➡️ Docs: https://example.com/rollout\n\n"
            "The second part covers the benchmark.")
    assert body_mod.strip_link_footer(text) == (
        "The video explains the rollout in three parts.\n\n"
        "The second part covers the benchmark.")
    # The run has to be a RUN. One label line above a paragraph is how a channel heads
    # its own sections, and the two-line floor is what keeps it: this text differs from
    # the one above only in that the arrow line is gone.
    one_line = ("The video explains the rollout in three parts.\n\n"
                "My Links 🔗\n\n"
                "The second part covers the benchmark.")
    assert body_mod.strip_link_footer(one_line) == one_line, \
        "a single link line was removed: the floor is two or more non-blank lines"


def test_the_recorded_muse_description_keeps_its_prose_and_loses_its_link_block():
    """Clause 2: the recorded `gbbPBr3OraQ` description comes back with no `Full post:`,
    no `My Links` and no `👉` line, and still carrying its opening paragraph and the
    sentence `What's really happening inside Meta's Muse?` that sits BELOW the removed
    block. Neither anchor can see it: #1561's needs a separator rule (the description has
    none) and #1819's needs the block to be the whole tail (prose follows it)."""
    assert len(MUSE_RAW_DESCRIPTION) == 2218, "the fixture stopped being the recorded row"
    assert not _RULE_AT_LINE_START.search(MUSE_RAW_DESCRIPTION), \
        "the fixture grew a separator rule and is no longer the shape under test"
    stripped = body_mod.strip_link_footer(MUSE_RAW_DESCRIPTION)
    for mark in MUSE_LINK_MARKS:
        assert mark not in stripped, mark
    assert stripped.startswith(MUSE_OPENING)
    assert MUSE_PROSE_HEAD in stripped, "the prose after the block did not survive"


def test_the_clip_budget_reaches_the_prose_once_the_mid_description_block_is_gone():
    """The scanner-side half of the defect, across the boundary that decides it:
    `scan_youtube_channels` calls `strip_link_footer` before `clip_body`
    (youtube_scanner.py:407), so while the block survived the strip it spent the
    500-character budget and the clip ended inside the block — which is why the stored
    row is 454 characters of link block with no `What's really happening` prose in it.
    With the block gone first, the budget buys the channel's prose instead."""
    assert len(MUSE_STORED_SUMMARY) < len(MUSE_RAW_DESCRIPTION)
    unstripped = body_mod.clip_body(MUSE_RAW_DESCRIPTION)
    assert "My Links" in unstripped and MUSE_PROSE_HEAD not in unstripped, \
        "the control: without the strip the clip still spends its budget on links"
    summary = body_mod.clip_body(body_mod.strip_link_footer(MUSE_RAW_DESCRIPTION))
    for mark in MUSE_LINK_MARKS:
        assert mark not in summary, mark
    assert MUSE_PROSE_HEAD in summary, repr(summary[:200])
    # Still a clip, and still inside its budget. `clip_body` cuts at the last word
    # boundary at or under `limit` and THEN appends its marker, so the shipped ceiling is
    # `limit` plus that one character — a shape of that function, not of this round.
    assert summary.endswith(body_mod.ELLIPSIS)
    assert len(summary) <= body_mod.SUMMARY_LIMIT + len(body_mod.ELLIPSIS)


def test_a_link_run_with_a_prose_line_inside_it_is_returned_byte_for_byte():
    """Clause 3: the run rule is additive, and the protection it rests on is the one
    #1561 and #1819 already pin. A set-off run with ONE prose line among its links is
    returned exactly as sent, and the earlier rulings hold — a rule over `My Links` plus
    `➡️ Twitter:` is stripped, a `____` with a prose paragraph under it keeps everything,
    and a setext underline is not a promo rule.

    Line 3 of the fixture was `👉🏻 Repo: https://github.com/example/rollout` until #2143
    made the presence of a URL the discriminator for a WHOLE block — acceptance: "the strip
    removes the set-off block that contains a URL whole, labelled or not" — so a URL cannot
    sit inside the shape this node exists to pin, and line 3 is now a label with no link.
    The abstention is reached the same way either way: the prose line under a link run
    leaves the run unclosed, so `_link_run_bounds` returns no run. Those original bytes,
    URL included, are pinned as REMOVED by
    `test_the_url_block_rule_outranks_the_run_rule_s_own_prose_abstention`."""
    prose_in_run = ("The video explains the rollout in three parts.\n\n"
                    "My Links 🔗\n"
                    "Resources:\n"
                    "The benchmark section is the best part of it.\n\n"
                    "Closing thoughts here.")
    assert body_mod.strip_link_footer(prose_in_run) == prose_in_run, \
        "a run holding a prose line was removed"
    assert body_mod.strip_link_footer(
        "Prose about the run.\n\n______\nMy Links 🔗\n➡️ Twitter: https://x.com/a") \
        == "Prose about the run."
    under_the_rule = ("Prose about the run.\n\n____\n\n"
                      "A paragraph the channel wrote about the topic itself.")
    assert body_mod.strip_link_footer(under_the_rule) == under_the_rule
    setext = "Prose about the run.\n####Subhead\n______"
    assert body_mod.strip_link_footer(setext) == setext, "a setext underline was stripped"


def test_replaying_the_stored_muse_row_writes_no_link_block_to_the_digest(intel_state):
    """Clause 4: the stored, already-clipped `summary` — 454 characters, ending inside an
    arrow line with that line's URL cut off — loses its `My Links 🔗` + `👉🏻` run to the
    same call, and written through `write_item_to_vault` the digest carries the opening
    paragraph and none of the three link marks. A replay of `2026-09-29.jsonl` therefore
    cannot reproduce the section this item was filed for.
    """
    assert len(MUSE_STORED_SUMMARY) == 454, "the fixture stopped being the stored row"
    stripped = body_mod.strip_link_footer(MUSE_STORED_SUMMARY)
    for mark in MUSE_LINK_MARKS:
        assert mark not in stripped, mark
    assert stripped == MUSE_OPENING, repr(stripped)

    item = _yt(id="youtube:UC0C-17n9iuUQPylguM1d-lQ:gbbPBr3OraQ",
               summary=MUSE_STORED_SUMMARY,
               why="Scores 7/10: an assistant doing the subscription audit",
               title="I Gave Meta's Muse The Most Boring Job I Had. "
                     "It Found $5,350 A Year.")
    written = _publish(intel_state, item, profile=MUSE_DIGEST_PROFILE)
    digest = intel_state / "vault" / DIGEST_FILE
    assert digest.is_file(), f"the item never reached {DIGEST_FILE}: {written[:200]!r}"
    assert MUSE_OPENING in written
    for mark in MUSE_LINK_MARKS:
        assert mark not in written, mark


# ── #1900: the two ad shapes that are not a TAIL, so no backwards anchor reaches them ──
#
# #1561, #1819 and #1861 all strip from the END: a rule line with links under it, a
# footer label with links under it, a run of link lines. Two shapes ran into the digest on
# 2026-09-30 that are not tails at all. TheAIGRID's standing self-intro sits at offset 0
# and is the WHOLE description, so `vault_writer.py:426` sees `stripped == summary`, takes
# the no-footer branch, and publishes the ad as 100 % of the body — the video's subject
# appears nowhere in the note. The Manus row's `👉 Join the free GPT-6 Astra Crash Course`
# is ONE arrow line, and `_link_run_bounds`'s floor of two link lines is what makes a run
# a run, so a lone sign-off line was never a candidate.
#
# The fix is two more closed lists, not a classifier, and the tests below are mostly
# abstentions: `👉 My repo: https://…` is a pointer to the video and stays, `👉 Join the
# course` with no URL stays, a greeting above real prose stays. Frequency first, as the
# item asked: 1 greeting and 1 signup line in 1078 stored youtube rows
# (`~/lloyd-data/_pipeline/vault-derived/memory/feeds/raw/*.jsonl`, 2026-09-22→09-30).

#: TheAIGRID's description for `youtube:UCbY9xX3_jW5c2fjlZVBI4cg:o3YTzebEs18`, verbatim
#: from the `summary` field of `raw/2026-09-30.jsonl`: 500 characters, one paragraph, the
#: `…` being `clip_body`'s own cut marker. All three greeting anchors occur in it.
THEAIGRID_GREETING = (
    "Welcome to TheAIGRID — the place to learn AI for free. I create simple, practical "
    "videos that help beginners, creators, entrepreneurs, and business owners understand "
    "artificial intelligence, AI tools, automation, AI agents, robotics, ChatGPT, Claude, "
    "Gemini, and the future of technology. Whether you want AI tutorials, tool breakdowns, "
    "beginner guides, or explanations of the latest breakthroughs, this channel gives you "
    "the knowledge you need to stay ahead. Subscribe to start learning AI for free…")

#: TheAIGRID's title and its scorer's `why`, both verbatim: the title from `summary`'s
#: sibling `title` field in `raw/2026-09-30.jsonl`, the `why` from the model-graded row of
#: the same video in `intel-2026-09-30.jsonl` (whose bytes are committed for this item at
#: `backlog/data/intel-2026-09-30.jsonl`, 15 lines). The `why` is what the entry must carry
#: once the greeting is treated as footer-only-equivalent, and it mentions neither
#: `Welcome to` nor `Subscribe`, so the digest assertion below has something to prove.
THEAIGRID_TITLE = "OpenAI Just Revealed Dots… This Changes ChatGPT Forever"
THEAIGRID_WHY = ("The video discusses a major update to ChatGPT, which is directly "
                 "relevant to the user's interest in AI and LLMs, though it lacks "
                 "specific focus on robotics, voice, or hardware.")

#: A `why` that says what the video is about and names neither the reader nor a profile:
#: the kind #1155 ruled is a body. And the named no-body form #2011 gives a `why` that
#: only rates the item, which is what `THEAIGRID_WHY` above does.
DESCRIPTIVE_WHY = "OpenAI showed Dots, a ChatGPT interface that keeps several threads live."
NO_BODY = "None — the feed carried no description of this item"

#: The news paragraph of `youtube:UC5l7RouTQ60oUjLjt1Nh-UQ:L75zF2WKiVE`: 279 characters of
#: the video's actual subject, from the same stored file. It has to survive uncut.
MANUS_NEWS = (
    "Manus 2.0 just turned AI agents into something much closer to digital people, giving "
    "Cue agents their own phone, email, wallet and computer. Meanwhile Tencent secretly "
    "tests an AI gaming companion, while Claude Sonnet 5.5 beats Opus 5.5 on agentic "
    "coding at half the token price.")

#: The signup line the same description ends with: 82 characters, arrow-prefixed, one URL.
#: The whole of shape 2, and the only arrow-CTA in the 1078-row corpus.
MANUS_CTA = "👉 Join the free GPT-6 Astra Crash Course here: https://links.outskill.com/AIRVOCT1"

#: The stored `summary` of that row verbatim: news, blank line, CTA. 363 characters.
MANUS_STORED_SUMMARY = MANUS_NEWS + "\n\n" + MANUS_CTA

#: Title and `why` verbatim from the two stored files, by the same route as above. Both
#: rows carry `relevance: 6`, which is what the fixtures below pass.
MANUS_TITLE = ("New Manus 2.0 is Fully Autonomous, New Sonnet 5.5 Beats Opus, "
               "Tencent AI Companion & More AI News")
MANUS_WHY = ("The item focuses on autonomous AI agents and LLM benchmarks, which aligns "
             "with the ai-llms interest, though it lacks specific robotics or hardware "
             "details.")

#: `DIGEST_PROFILE`'s keyword is `agent`, and `match_keywords` tests a single-word keyword
#: WHOLE-WORD (`profile.py:177`): both stored rows say `agents`, neither says `agent`, so
#: with that profile they route to `knowledge/feeds/youtube-uncategorized.md` and never
#: reach the file this item is about. These two keywords are each a word one of the stored
#: titles really contains — the YouTube branch of `determine_vault_path` scores
#: `item.stage1_text()`, and neither row carries a `gate_description`, so for both of them
#: that is `title + " " + summary`, never `why` (#2380) — which is what sends both rows to
#: `DIGEST_FILE`.
STORED_ROW_PROFILE = {"topics": [{"name": "ai-llms", "weight": 0.9,
                                  "keywords": ["chatgpt", "manus"]}]}

#: What the CTA rule must never touch: a pointer to the video's own subject, an ask with
#: no destination, and an ask welded into a paragraph instead of set off by a blank.
POINTER_NOT_A_SIGNUP = "👉 My repo: https://github.com/example/rollout"
SIGNUP_WITHOUT_URL = "👉 Join the waitlist for the next cohort"
CTA_HEADING = "Prose about the model. Two sentences, both about the video."


def test_a_description_that_is_only_a_channel_greeting_strips_to_nothing_and_renders_why():
    """Clause 1 (#1900): the standing self-intro IS the description, so the strip returns
    "" — the value the writer already understands as "the body WAS the footer".

    `ends_a_sentence("")` is False, so `_entry_body` falls through to the scorer's `why`
    and the digest carries a reason instead of a subscriber appeal. Without the "" the
    writer's `stripped == summary` branch at `vault_writer.py:426` returns the greeting
    verbatim, which is precisely what reached the note on 2026-09-30. The re-flowed form is
    in the same assertion because the rule asks the question of every non-blank LINE: an
    intro broken over two paragraphs is still an intro and nothing else, because each of
    its lines carries one of the three phrases.
    """
    assert len(THEAIGRID_GREETING) == 500, "the fixture stopped being the stored row"
    assert "this channel gives you" in THEAIGRID_GREETING
    assert body_mod.strip_link_footer(THEAIGRID_GREETING) == ""
    wrapped = THEAIGRID_GREETING.replace(
        "Whether you want AI tutorials", "breakthroughs.\n\nWhether you want AI tutorials")
    assert body_mod.strip_link_footer(wrapped) == ""

    # A `why` that describes the video is what the entry carries, byte for byte.
    item = _yt(id="youtube:UCbY9xX3_jW5c2fjlZVBI4cg:o3YTzebEs18", relevance=6,
               summary=THEAIGRID_GREETING, why=DESCRIPTIVE_WHY, title=THEAIGRID_TITLE)
    assert vw_mod._entry_body(item) == DESCRIPTIVE_WHY
    for ad in ("Welcome to", "Subscribe"):
        assert ad not in vw_mod._entry_body(item), ad
    # The stored `why` of this row rates it against the interest profile instead
    # (#2011), so with it the entry names that it has no body. The ad is refused
    # either way.
    rated = _yt(id="youtube:UCbY9xX3_jW5c2fjlZVBI4cg:o3YTzebEs18", relevance=6,
                summary=THEAIGRID_GREETING, why=THEAIGRID_WHY, title=THEAIGRID_TITLE)
    assert vw_mod._entry_body(rated) == NO_BODY
    for ad in ("Welcome to", "Subscribe"):
        assert ad not in vw_mod._entry_body(rated), ad


def test_a_greeting_above_real_prose_is_returned_byte_for_byte():
    """Clause 2 (#1900): the greeting rule fires on a description that is NOTHING but the
    intro and on nothing else. Three shapes, all of them prose the strip must hand back
    untouched:

    - the intro above the video's subject, below a blank line — TheAIGRID's own phrases
      followed by a real story;
    - the same intro with the news on the NEXT LINE and no blank between, which is one
      paragraph to a human and one line more to the rule, and the news line carries none
      of the three phrases;
    - a description that opens with `Welcome to` and is a single paragraph of news
      throughout — `Welcome to my deep dive today, which covers how Manus 2.0 gave Cue
      agents their own phone` — where the anchor's presence means nothing, because a
      standing boilerplate says all three things and a first sentence says one.

    A strip that preferred `why` on any of these would be doing the thing #1819 clause 4
    forbids and #856 made expensive: editing the opening of the channel's copy on a guess.
    """
    greeting_then_prose = THEAIGRID_GREETING + "\n\n" + MANUS_NEWS
    assert body_mod.strip_link_footer(greeting_then_prose) == greeting_then_prose

    no_blank = THEAIGRID_GREETING + "\n" + MANUS_NEWS
    assert body_mod.strip_link_footer(no_blank) == no_blank, \
        "news on the line under a greeting was deleted with it"

    one_phrase = ("Welcome to my deep dive today, which covers how Manus 2.0 gave Cue "
                  "agents their own phone, email, wallet and computer, and why that "
                  "matters")
    assert len(body_mod._greeting_kinds(one_phrase)) == 1, \
        "the counterexample grew a second phrase"
    assert body_mod.strip_link_footer(one_phrase) == one_phrase, \
        "a single-phrase `Welcome to` opening was treated as the standing intro"

    item = _yt(summary=greeting_then_prose, relevance=6, why=THEAIGRID_WHY,
               title=THEAIGRID_TITLE)
    assert vw_mod._entry_body(item) == greeting_then_prose, \
        "a greeting above real prose was replaced by the scorer's `why`"


def test_a_set_off_signup_line_is_dropped_and_every_other_line_survives_byte_for_byte():
    """Clause 3 (#1900): one arrow-prefixed line whose first word after the arrow is a
    signup verb and which carries a URL is dropped, and every other line of the description
    comes back byte-for-byte. `_link_run_bounds` needs two link lines to call them a run,
    and that floor of two is exactly what let a single sign-off line through.

    The three abstentions are the rule's whole edge: a pointer to the video's own subject
    opens with a word that is not a signup verb; an ask with no URL has no destination to
    advertise; and a line with no blank above it is inside someone's paragraph, where
    dropping it would edit prose. All three come back unchanged.

    Spacing is part of the clause, not decoration: the blank that set the dropped line off
    goes with it when the line ended its paragraph, and stays when it heads a link run,
    because there the blank is the run's separator — eating it would weld the run onto the
    prose and move it out of the run rule's reach.
    """
    mid_body = CTA_HEADING + "\n\n" + MANUS_CTA + "\n\n" + MANUS_NEWS
    assert body_mod.strip_link_footer(mid_body) == CTA_HEADING + "\n\n" + MANUS_NEWS
    assert body_mod.strip_link_footer(MANUS_STORED_SUMMARY) == MANUS_NEWS
    for arrow_line in ("📌 Sign up for the cohort: https://example.com/cohort",
                       "➡️ Register here: https://example.com/waitlist",
                       "👉🏻 Join the course: https://example.com/course"):
        assert body_mod.strip_link_footer("Real prose about the video.\n\n" + arrow_line) \
            == "Real prose about the video."

    # `POINTER_NOT_A_SIGNUP` was the second element of this loop until #2143. The signup
    # rule still declines it — the word after the arrow is not a signup verb, and that
    # ruling stands — but the line no longer comes back, because #2143 removes a block that
    # carries a URL whatever it is labelled. So its abstention is pinned here on the same
    # arrow-and-colon shape with the link removed, and its exact bytes are pinned as
    # REMOVED, through the writer, by
    # `test_the_url_block_rule_removes_a_pointer_the_signup_rule_correctly_declined`.
    for abstention in ("👉 My repo: the code is in the pinned comment", SIGNUP_WITHOUT_URL):
        text = CTA_HEADING + "\n\n" + abstention
        assert body_mod.strip_link_footer(text) == text, abstention
    # A CTA line with no blank above it is inside someone's paragraph, and every rule that
    # existed before #2143 declined to edit one — which is why these bytes used to come back
    # unchanged. #2143 moved that boundary: no blank means no NEW block, so the CTA and the
    # sentence above it are ONE block, and the block carrying a URL still goes — the CTA
    # line itself, everything below it in the run, and the block's blanks. What #2143 also
    # took, and #4558 gave back, is the block's OPENING sentence: its clause 1 is that
    # "the cleaner stops deleting the description's prose while keeping its footer", so
    # `CTA_HEADING` survives the cut and the entry is published as prose instead of falling
    # through to `why`. A body that is ONLY a link block still falls through to `why`,
    # unchanged, pinned through the writer by
    # `test_a_body_that_is_only_a_url_block_publishes_the_scored_why`.
    # What is unchanged is the signup rule's own no-blank-above floor, which now only ever
    # runs on text with no link in it, and is pinned as byte-for-byte on that shape:
    welded = CTA_HEADING + "\n" + MANUS_CTA
    assert body_mod.strip_link_footer(welded) == CTA_HEADING, \
        ("the CTA line survived, or the prose above it went with it (#4558 clause 1): "
         f"{body_mod.strip_link_footer(welded)!r}")
    welded_no_url = CTA_HEADING + "\n👉 Join the free GPT-6 Astra Crash Course here, link below"
    assert body_mod.strip_link_footer(welded_no_url) == welded_no_url, \
        "a CTA line with no blank above it was dropped out of a paragraph"

    # A signup line that HEADS a link run is the interesting case, and the blank under it
    # decides what happens: that blank is the RUN's separator, not the line's, so it stays,
    # the remaining two link lines are still set off, and #1861's run rule removes them too.
    # A dropped line's own separator is taken only when it ENDED its paragraph.
    run_head = (CTA_HEADING + "\n\n" + MANUS_CTA
                + "\n🔴 Subscribe: https://youtube.com/@example"
                + "\n🌐 Website: https://example.com")
    assert body_mod.strip_link_footer(run_head) == CTA_HEADING, \
        "a signup line heading a link run left its separator above the run"
    run_mid = run_head + "\n\n" + MANUS_NEWS
    assert body_mod.strip_link_footer(run_mid) == CTA_HEADING + "\n\n" + MANUS_NEWS, \
        "a run removed below the fold took the prose under it"


def test_replaying_the_two_stored_rows_writes_neither_ad_to_the_digest(intel_state):
    """Clause 4 (#1900): both stored 2026-09-30 descriptions through the real writer. The
    greeting row publishes neither greeting phrase (nor, since #2011, its `why`, which
    rates the video against the interest profile: it carries the named no-body form); the Manus row
    publishes its news paragraph WHOLE — equal to it, not merely containing it — and
    neither the course URL nor its arrow. A replay of `2026-09-30.jsonl` therefore cannot
    reproduce the two sections this item was filed for, which is the only claim here that
    is about the file on disk and not about a rule.
    """
    assert len(MANUS_STORED_SUMMARY) == 363 and len(MANUS_NEWS) == 279 \
        and len(MANUS_CTA) == 82, "the fixture stopped being the stored row"

    greeting_item = _yt(id="youtube:UCbY9xX3_jW5c2fjlZVBI4cg:o3YTzebEs18", relevance=6,
                        summary=THEAIGRID_GREETING, why=THEAIGRID_WHY, title=THEAIGRID_TITLE)
    news_item = _yt(id="youtube:UC5l7RouTQ60oUjLjt1Nh-UQ:L75zF2WKiVE", relevance=6,
                    summary=MANUS_STORED_SUMMARY, why=MANUS_WHY, title=MANUS_TITLE)
    # The expected value comes out of the stored INPUT, not out of the constant that built
    # it: everything before the first blank line is what the news paragraph is, and its
    # length is the number the item quotes. `MANUS_NEWS` is then checked against that, so
    # the assertion fails if either the fixture or the strip drifts.
    news_only = MANUS_STORED_SUMMARY.split("\n\n")[0]
    assert len(news_only) == 279 == len(MANUS_NEWS) and news_only == MANUS_NEWS
    assert vw_mod._entry_body(greeting_item) == NO_BODY      # #2011: its `why` is a rating
    assert vw_mod._entry_body(news_item) == news_only

    # The OTHER caller of the strip is the scanner, and it crosses a real process
    # boundary: `youtube_scanner.py:407` stores `clip_body(strip_link_footer(desc))` into
    # the row's `summary`, so a greeting-only description is recorded EMPTY and every later
    # reader of that JSONL row — stage 2, a replay, this replay — sees the same thing the
    # writer sees. The Manus row keeps its news paragraph there too. The empty-summary
    # shape is not new to the pipeline: stage 1 left `summary` empty for every YouTube row
    # until #1155, and `why` is what the writer renders for it.
    assert body_mod.clip_body(body_mod.strip_link_footer(THEAIGRID_GREETING)) == ""
    assert body_mod.clip_body(body_mod.strip_link_footer(MANUS_STORED_SUMMARY)) \
        == MANUS_NEWS

    written = _publish(intel_state, greeting_item, news_item, profile=STORED_ROW_PROFILE)
    digest = intel_state / "vault" / DIGEST_FILE
    assert digest.is_file(), f"neither item reached {DIGEST_FILE}: {written[:200]!r}"
    for ad in ("Welcome to", "Subscribe", "links.outskill.com", "👉"):
        assert ad not in written, ad
    assert MANUS_NEWS in written
    assert THEAIGRID_WHY not in written and NO_BODY in written


def test_the_1269_pin_survives_both_new_rules():
    """Clause 5 (#1900): the two descriptions #1269 clause 2 rules on are still published
    as the summary, after these rules exist and because they do not apply.

    `NO_FOOTER_DESCRIPTION` and `NO_FOOTER_CUT_MID_SENTENCE` are the strings
    `test_a_youtube_description_under_the_cap_is_still_passed_through_untouched` already
    pins, imported here by name rather than restated so this node cannot drift from it.
    What this node adds is the interaction: a greeting-shaped or CTA-shaped string could
    have made the writer prefer `why` for those rows too, and it must not — the strip's
    abstention is what #1269's ruling is made of, and #1819 clause 4 pinned it for the
    footer anchors.
    """
    assert body_mod.strip_link_footer(NO_FOOTER_DESCRIPTION) == NO_FOOTER_DESCRIPTION
    assert body_mod.strip_link_footer(NO_FOOTER_CUT_MID_SENTENCE) \
        == NO_FOOTER_CUT_MID_SENTENCE
    plain = _yt(id="youtube:UCtest:vid5", summary=NO_FOOTER_DESCRIPTION,
                why="Scores 8/10: robotics")
    assert vw_mod._entry_body(plain) == NO_FOOTER_DESCRIPTION
    cut = _yt(id="youtube:UCtest:vid6", summary=NO_FOOTER_CUT_MID_SENTENCE,
              why="Scores 8/10: robotics")
    assert vw_mod._entry_body(cut) == NO_FOOTER_CUT_MID_SENTENCE


# ── #1925: the headings the floor discounted came back in the paste ─────────────
#
# `clean_body` dropped every line matching `_SCAFFOLD_LINE_RE` into `content`, measured
# `content` against `BODY_FLOOR`, and returned `body` — the text from BEFORE that loop.
# A filled PR body therefore cleared the floor on its prose and published the author's
# `# Description` anyway: on 2026-09-30, 450 of the 4,159 `## 2026-MM-DD` dated sections
# across `knowledge/tools/*/{prs,updates}.md` carried such a line (10.8 %), and the
# entry this run wrote for PR #8128 opened its body with an h1 that outranks the dated
# heading it sits under — the digest's own section structure, flattened by upstream
# authors rather than by Lloyd.
#
# `PR_8128_BODY` and `COMMIT_8183_BODY` below are the two bodies that run published.
# The four tests after them are the item's four acceptance clauses, in order.

PR_8128_TITLE = "Make uv the only installation workflow"
#: The opening paragraph of isaac-sim/IsaacLab PR #8128 as it reached the digest. 202
#: characters: over `BODY_FLOOR`, and under `SUMMARY_LIMIT`, so no assertion below
#: depends on `clip_body` having cut anything.
PR_8128_PROSE = (
    "Make uv the only supported Isaac Lab installation workflow. Remove "
    "`isaaclab.sh`, `isaaclab.bat`, the Python CLI installer "
    "(-i / --install), conda provisioning, and legacy environment "
    "creation commands.")
PR_8128_BODY = "# Description\n\n" + PR_8128_PROSE + "\n"

COMMIT_8183_TITLE = "Remove obsolete ROS 2 Docker image (#8183)"
COMMIT_8183_BODY = (
    "## Summary\n\n"
    "Remove the obsolete ROS 2 Docker image and its dedicated files: "
    "`Dockerfile.ros2`, `.env.ros2`, and DDS configuration.\n\n"
    "## Type of change\n\n"
    "Breaking change: the `ros2` container profile is gone.\n")

#: The clause 1-3 rail: the heading-marker half of `_SCAFFOLD_LINE_RE`, spelled as the
#: acceptance clause spells it. A level sign followed by a space, or nothing.
_HEADING_LINE = re.compile(r"^#{1,6}(\s|$)")


# ── clause 1 — the floor's own discount applies to what gets pasted ─────────────

def test_a_body_over_the_floor_returns_without_the_heading_it_was_measured_without():
    assert len(PR_8128_PROSE) >= body_mod.BODY_FLOOR, "the fixture must clear the floor"

    body, reason = body_mod.clean_body(PR_8128_BODY, PR_8128_TITLE)

    assert reason is None, reason
    first = next(line for line in body.splitlines() if line.strip())
    assert first == PR_8128_PROSE, first
    assert body == PR_8128_PROSE, body
    assert not [ln for ln in body.splitlines() if _HEADING_LINE.match(ln)], body
    # The pre-fix return value, asserted absent by name rather than by the shape that
    # would happen to exclude it: `# Description` was the line that shipped.
    assert "# Description" not in body, body


# ── clause 2 — nothing but a heading marker may be removed ──────────────────────

#: A filled release body carrying every shape that is NOT a heading: checkbox lines with
#: text on them (the trap in `return "\n".join(content)`, which drops the whole line), a
#: hashtag line, an ordinary bullet, a bare URL — plus one HTML comment and one bare
#: template phrase, which are stripped before this clause is ever asked.
FILLED_CHECKLIST_BODY = "\n".join([
    "<!--",
    "Please include a summary of the change and which issue is fixed.",
    "-->",
    "",
    "# Description",
    "",
    "Kit visualizer markers now reach the Newton visualizers.",
    "",
    "## Type of change",
    "",
    "- [ ] Bug fix",
    "- [ ] New feature",
    "- [ ] Added Newton visualizer support",
    "",
    "Please include a summary of the change with before and after numbers.",
    "",
    "- `isaaclab.sh` and `isaaclab.bat` are gone",
    "#shipit: the hashtag line is content, not a heading",
    "",
    "https://github.com/isaac-sim/IsaacLab/pull/8128",
])

#: Every line of `FILLED_CHECKLIST_BODY` the floor counts, in the order upstream wrote
#: them. `#shipit…` is a level sign with no space after it, so it is a hashtag and not a
#: heading.
FILLED_CHECKLIST_KEPT = [
    "Kit visualizer markers now reach the Newton visualizers.",
    "- `isaaclab.sh` and `isaaclab.bat` are gone",
    "#shipit: the hashtag line is content, not a heading",
    "https://github.com/isaac-sim/IsaacLab/pull/8128",
]

#: The three checkbox lines of that body. #1925 kept them in the published text for the
#: sake of the third, which carries real content; #2012 takes all three out, because the
#: floor has never counted a checkbox line and an unfilled checklist was clearing it as
#: prose. The loss of `- [ ] Added Newton visualizer support` is the price, pinned here
#: so it is a decision on the record and not something a later reader finds.
FILLED_CHECKLIST_DROPPED = [
    "- [ ] Bug fix",
    "- [ ] New feature",
    "- [ ] Added Newton visualizer support",
]

_CHECKBOX_LINE = re.compile(r"^\s*[-*+]\s*\[[ xX]?\]")


def test_no_line_the_floor_counts_is_removed_and_no_checkbox_line_is_returned():
    body, reason = body_mod.clean_body(FILLED_CHECKLIST_BODY, "Extend Kit markers to Newton")

    assert reason is None, reason
    rows = body.splitlines()
    for line in FILLED_CHECKLIST_KEPT:
        assert line in rows, f"{line!r} missing from:\n{body}"
    # …verbatim AND in order, not merely present.
    positions = [rows.index(line) for line in FILLED_CHECKLIST_KEPT]
    assert positions == sorted(positions), positions
    for line in FILLED_CHECKLIST_DROPPED:
        assert line not in rows, f"{line!r} still published:\n{body}"
    assert not [ln for ln in rows if _CHECKBOX_LINE.match(ln)], body
    assert not [ln for ln in rows if _HEADING_LINE.match(ln)], body
    # The comment and the bare template phrase are gone, as they were before this fix.
    assert "<!--" not in body and "Please include a summary" not in body, body


def test_a_hash_comment_inside_a_fence_goes_with_the_headings_and_says_so():
    """The one content cost of a line-based strip, pinned here rather than found later.

    `# install the pinned toolchain` is a shell comment inside a fenced block, and to a
    line-based pattern it is indistinguishable from `# Description`. It goes — the same
    line the floor measurement has always discounted when it judged this body worth
    publishing, so the measurement and the publication stay consistent at the cost of one
    comment line. The command below it, which is the reason the block exists, survives.
    """
    fenced = ("Moves the install docs onto uv. Everything below is what a reader copies "
              "into a shell.\n\n```bash\n# install the pinned toolchain\n"
              "uv sync --extra isaacsim\n```\n")

    body, reason = body_mod.clean_body(fenced, "Install docs onto uv")

    assert reason is None, reason
    assert "# install the pinned toolchain" not in body, body
    assert "uv sync --extra isaacsim" in body, body
    assert "```bash" in body and "```" in body, body


# ── clause 3 — the three refusal rulings are unmoved ────────────────────────────

@pytest.mark.parametrize("text, reason", [
    (UNFILLED_TEMPLATE, "the upstream body is an unfilled PR template"),
    ("# Description\n\n## Motivation\n",
     "the upstream body is template headings with nothing under them"),
    ("fix typo", "the upstream body is under 40 characters"),
])
def test_the_three_refusal_rulings_survive_the_heading_strip(text, reason):
    """Same headings, same refusal — the strip only changes what a PASSED body looks like.

    Every fixture below still fails the floor on `content_text`, which is computed
    exactly as it was: `# Description` and `## Motivation` were discounted before the
    comparison and are discounted now. Removing the heading from the returned value must
    not move a body across the boundary, so the reason strings are pinned whole and not
    by keyword.
    """
    body, got = body_mod.clean_body(text, "Add a scheduler knob")

    assert body is None, body
    assert got == reason, got


# ── clause 4 — the seam: a real `--write` run into a redirected vault ───────────

def test_a_write_run_publishes_those_bodies_with_no_heading_under_the_dated_section(
        tmp_path):
    """Process boundary: scanner jsonl → `python -m intel_pipeline --write` → vault file.

    `clean_body` and `vault_writer` share a process, but the digest they build is the
    artefact, and only a subprocess with `HOME` redirected proves the entry that reaches
    disk carries no heading — which is what 450 sections of the live corpus say it did not
    do on 2026-09-30. Since #3259 every entry of a day shares that day's ONE `## <date>`
    section, so the entry count is the per-run reading and the section count stays 1 no
    matter how many runs the day gets.
    """
    home = tmp_path / "home"
    feeds = home / "lloyd-data" / "_pipeline" / "vault-derived" / "memory" / "feeds"
    (feeds / "raw").mkdir(parents=True)
    vault = home / "obsidian"
    (vault / "knowledge").mkdir(parents=True)
    (vault / "interests.md").write_text(
        "---\ntitle: Interests\n---\n\n## AI & LLMs\ninference, vllm\n", encoding="utf-8")
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _write(records):
        (feeds / f"intel-{day}.jsonl").write_text(
            "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-m", "intel_pipeline", "--write", "--date", day],
            cwd=str(INTEL_DIR),
            env=dict(os.environ, HOME=str(home), LLOYD_DATA=str(home / "lloyd-data")),
            capture_output=True, text=True, timeout=180)

    def _digest_for(title):
        hits = [p for p in (vault / "knowledge").rglob("*.md")
                if title in p.read_text(encoding="utf-8")]
        assert len(hits) == 1, f"{title!r} in {hits}"
        return hits[0]

    first = _write([_item(PR_8128_TITLE, PR_8128_BODY, item_id="8128").to_dict()])
    assert first.returncode == 0, first.stderr[-2000:]

    target = _digest_for(PR_8128_TITLE)
    text = target.read_text(encoding="utf-8")
    # The entry sits under its own dated section, and the body line under it is the
    # prose — the heading that used to sit between them is not there.
    assert re.search(
        rf"^## {day}\n\n### {re.escape(PR_8128_TITLE)}\n", text, re.M), text
    assert f"**Source:** github | **Relevance:** 6/10\n\n{PR_8128_PROSE}" in text, text
    assert not re.findall(r"^#{1,3} (Description|Summary|Type of change)$", text, re.M)
    assert len(re.findall(r"^## 2026-", text, re.M)) == 1, text

    second = _write([_item(COMMIT_8183_TITLE, COMMIT_8183_BODY,
                           item_id="8183").to_dict()])
    assert second.returncode == 0, second.stderr[-2000:]

    # One more run, one more entry — and NOT one more dated section. #3259 clause 1 makes
    # the heading belong to the day rather than to the item, so the second run's entry
    # merges into the section the first run opened. The reading that stood here,
    # `^## 2026- == 2`, was the per-item heading this item exists to remove, so it is the
    # assertion the acceptance makes wrong — and the entry itself is what the strip has
    # always been about: it must not swallow, duplicate, or nest it under the last one.
    assert _digest_for(COMMIT_8183_TITLE) == target
    text2 = target.read_text(encoding="utf-8")
    assert len(re.findall(r"^## 2026-", text2, re.M)) == 1, text2
    assert len(re.findall(r"^### ", text2, re.M)) == 2, text2
    assert re.search(rf"^### {re.escape(COMMIT_8183_TITLE)}\n", text2, re.M), text2
    assert text2.index(PR_8128_TITLE) < text2.index(COMMIT_8183_TITLE), text2
    assert not re.findall(r"^#{1,3} (Description|Summary|Type of change)$", text2, re.M)
    assert "## Summary" not in text2 and "## Type of change" not in text2, text2


# ── #2012 — what the floor does not count is not published ────────────────────
#
# IsaacLab commit ae5d4e39 was written to `knowledge/tools/isaaclab/updates.md` on
# 2026-10-01 carrying `Fixes # (issue)` and `- [x]  Backport this pull request to the`
# under a paragraph about a calibration photo: the author's PR checklist, published as
# knowledge. The floor discounted the checkbox line and the return pasted it back.

#: The `summary` of that row in `intel-2026-10-01.jsonl`, byte for byte (its trailing
#: `…` is the scanner's own clip).
SO101_TITLE = "[Docs] Add SO-101 leader calibration pose image (#8219)"
SO101_BODY = (
    "[Docs] Add SO-101 leader calibration pose image (#8219)\n\n# Description\n\n"
    "Adds a photo of the SO-101 leader arm in the mid-range calibration pose\n"
    "to the SO-101\njoint teleop example in the Isaac Teleop docs, plus a tip to set the\n"
    "gripper to its\n  midpoint during that step.\n\nFixes # (issue)\n\n"
    "## Type of change\n\n- Documentation update\n\n## Release backport\n\n"
    "- [x]  Backport this pull request to the\n"
    "active release branch after it merges into `develop`\n\n## Checklist\n\n"
    "Docker and GPU tests run on demand.…")


def test_the_real_so101_body_keeps_its_prose_and_loses_the_checklist():
    body, reason = body_mod.clean_body(SO101_BODY, SO101_TITLE)

    assert reason is None, reason
    rows = [ln for ln in body.splitlines() if ln.strip()]
    assert rows[0] == ("Adds a photo of the SO-101 leader arm in the mid-range "
                       "calibration pose"), rows[0]
    assert not [ln for ln in rows if body_mod._SCAFFOLD_LINE_RE.match(ln)], body
    assert "Fixes # (issue)" not in rows, body
    # The wrapped tail of the checkbox line goes with the line it belongs to.
    assert "Backport this pull request" not in body, body
    assert "active release branch" not in body, body


def test_a_checkbox_line_and_its_wrapped_tail_do_not_clear_the_floor():
    """The tail of a hard-wrapped checkbox was counted as prose: 51 characters, over
    the floor on its own. With nothing else in the body there is nothing to publish."""
    text = ("## Release backport\n\n- [x]  Backport this pull request to the\n"
            "active release branch after it merges into `develop`\n")

    body, reason = body_mod.clean_body(text, "Some PR")

    assert body is None, body
    assert reason == "the upstream body is template headings with nothing under them", reason


def test_a_list_item_after_a_checkbox_line_is_not_its_tail():
    text = ("The scheduler knob moves into the per-task config, with a migration.\n\n"
            "- [x] tested\n- `sched.max_inflight` replaces the global\n")

    body, reason = body_mod.clean_body(text, "Scheduler knob")

    assert reason is None, reason
    assert body.splitlines()[-1] == "- `sched.max_inflight` replaces the global", body
    assert "tested" not in body, body


@pytest.mark.parametrize("trailer", [
    "Fixes # (issue)", "fixes #(issue)", "Closes # (issue number)", "Resolves # ()",
    "Fixed # (issue)", "Fixes: # (issue)",
])
def test_an_unfilled_issue_trailer_is_in_neither_the_floor_nor_the_body(trailer):
    prose = "Moves the camera presets into the task config so each task can pick its own."
    body, reason = body_mod.clean_body(f"{prose}\n\n{trailer}\n", "Camera presets")
    assert reason is None, reason
    assert body == prose, body

    # Not in the floor's line set either: beside prose under the floor it adds nothing.
    short, why = body_mod.clean_body(f"tidy the launch file\n\n{trailer}\n", "Launch cleanup")
    assert short is None and why == "the upstream body is under 40 characters", (short, why)


@pytest.mark.parametrize("trailer", ["Fixes #8219", "Closes #12 (the camera one)",
                                     "Fixes # (issue 8219)"])
def test_a_filled_issue_trailer_is_kept_in_both(trailer):
    prose = "Moves the camera presets into the task config so each task can pick its own."
    body, reason = body_mod.clean_body(f"{prose}\n\n{trailer}\n", "Camera presets")
    assert reason is None, reason
    assert body.splitlines()[-1] == trailer, body

    # Counted towards the floor: 20 + a filled trailer of 27 is a body.
    counted, why = body_mod.clean_body(f"tidy the launch file\n\nCloses #12 (the camera one)\n",
                                       "Launch cleanup")
    assert why is None and "Closes #12" in counted, (counted, why)


def test_the_trailer_is_recognised_by_shape_and_the_phrase_list_is_unchanged():
    assert body_mod.TEMPLATE_PHRASES == (
        "thank you for your interest in sending a pull request",
        "please include a summary",
        "please make sure to check the contribution guidelines",
        "please try to keep prs small and focused",
    )


def test_the_docs_no_longer_promise_checkbox_lines_come_back():
    """`clean_body`'s docstring and the `_HEADING_LINE_RE` comment both said a checkbox
    line is returned byte-for-byte. Neither may say it now."""
    import inspect
    doc = inspect.getdoc(body_mod.clean_body)
    assert "byte-for-byte" not in doc, doc
    assert "checkbox" in doc                       # it says what happens to them instead
    src = Path(body_mod.__file__).read_text(encoding="utf-8")
    comment = src[src.index("#: The heading half of that class"):src.index("_HEADING_LINE_RE = re.compile")]
    assert "byte-for-byte" not in comment, comment
    assert "no longer published" in comment, comment


# ── #2011 — a `why` that rates the item against the interest profile is no body ──
#
# Stage 2's `why` answers "why does this match my interests". On 2026-10-01 TheAIGRID's
# description stripped to nothing and the entry's whole body became `Directly addresses
# the user's interest in AI/LLMs by covering a major new model release, despite the
# generic channel description.` — a sentence about the rubric. The same text reaches the
# digest two more ways: the empty `summary` stage 1 leaves on a YouTube row, and the
# `— <why>` suffix of an `Already noted:` line.

#: Every interest-profile sentence `knowledge/ai-llms/youtube-digest.md` held on
#: 2026-10-01, verbatim: bodies and `Already noted:` suffixes both.
PUBLISHED_PROFILE_SENTENCES = [
    "Directly addresses advanced AI reasoning techniques, which is core to the user's "
    "AI/LLM interest.",
    "The event features key players in LLMs (DeepMind, Hugging Face) and voice AI "
    "(ElevenLabs), directly matching the user's core interests.",
    "The video focuses on AI capabilities and NVIDIA hardware, which aligns with the "
    "user's interests in AI and hardware, though it lacks specific robotics or voice/TTS "
    "depth.",
    "Directly addresses AI/LLM advancements, specifically recursive self-improvement, "
    "which is core to the user's interest in AI-LLMs.",
    "Directly addresses robotics and AI advancements, aligning perfectly with the user's "
    "top-weighted interests.",
    "Directly addresses AI/LLM agent architecture and agentic coding workflows, which are "
    "core to the user's stated interests.",
    "Directly addresses AI-LLM agent workflows and software engineering automation, which "
    "aligns with the ai-llms interest, though it lacks specific relevance to robotics, "
    "voice, or hardware.",
    "The item discusses a major update to ChatGPT, which is directly relevant to the "
    "user's interest in AI and LLMs, though it lacks specific technical depth or "
    "hardware/robotics connections.",
    "The item focuses on AI metrics in software engineering workflows, which is "
    "tangentially related to AI interests but lacks specific relevance to robotics, "
    "voice, or hardware.",
    "Directly addresses the user's interest in AI/LLMs by covering a major new model "
    "release, despite the generic channel description.",
    # --- the 17 the item's own acceptance grep missed -------------------------
    #
    # Harvested the same day by running `is_interest_profile_prose` over every
    # prose line of the digest instead of grepping the file for the defect's
    # phrasing. None of these contains "the user's", "interest profile",
    # "tangential" or "lacks specific relevance" — the four patterns that grep
    # was built from — and every one names the interest profile anyway: "aligns
    # with the high-weight ai-llms interest", "top-weighted interests", "lacks
    # specific focus", "lacks relevance to robotics". That is how the first
    # sweep reported a clean digest at 0 hits with 17 rubric sentences still
    # published, so the corpus check is the classifier and not a pattern. The
    # comment above each entry is its line number in the file as harvested.
    # :840
    "It is a general AI news roundup covering LLMs and voice features, but lacks specific "
    "focus on robotics or hardware.",
    # :852
    "vLLM is a core library for LLM inference, directly relevant to the ai-llms interest.",
    # :866
    "Directly addresses AI applications in manufacturing and CAD, which intersects with "
    "hardware and robotics interests.",
    # :904
    "Highly relevant to AI-LLMs as it covers RAG and context management for agents, though "
    "it lacks direct robotics or hardware focus.",
    # :916
    "Directly addresses AI engineering and LLM tooling (Mistral, Langfuse), which aligns "
    "with the high-weight ai-llms interest.",
    # :928
    "Directly intersects robotics (giving AI a body) and AI/LLMs, aligning perfectly with "
    "top-weighted interests.",
    # :952
    "Directly addresses the intersection of AI/LLMs (VLM/VLA) and robotics (embodied "
    "agents), matching two core interests.",
    # :964
    "Focuses on AI agents and document intelligence, which aligns with AI/LLM interests "
    "but lacks direct relevance to robotics, voice, or hardware.",
    # :1014
    "Discusses advanced AI concepts (world models/causality) relevant to AI/LLM interests, "
    "but lacks specific connection to robotics, voice, or hardware.",
    # :1106
    "Directly addresses LLM identification and behavior analysis, which is core to the "
    "ai-llms interest, though it lacks the robotics or hardware components.",
    # :1120
    "Directly addresses AI-LLM capabilities in code generation, which is highly relevant "
    "to the ai-llms interest, though less so for robotics or hardware.",
    # :1148
    "Directly addresses the core interest in AI/LLMs by detailing a new open-weight "
    "model's performance and release strategy.",
    # :1162
    "Directly addresses AI agent architecture and LLM workflow optimization, which is core "
    "to the ai-llms interest, though it lacks specific robotics or hardware focus.",
    # :1190
    "Directly addresses AI agent orchestration and LLM workflow management, which is core "
    "to the ai-llms interest.",
    # :1295
    "Directly addresses the ai-llms interest through a specific multi-agent LLM "
    "architecture application.",
    # :1369
    "Directly addresses advanced LLM representation geometry, highly relevant to AI/LLM "
    "interests.",
    # :1397
    "Directly addresses advanced AI agent orchestration and multi-agent system "
    "architecture, which is core to the AI-LLMs interest.",
]

#: The 2026-10-01 row's stored `why`, by index rather than `[-1]`: the list above
#: grew by the 17 sentences the first sweep missed, and a `[-1]` here would silently
#: re-point this name at some other row's rubric sentence.
ARGON_WHY = PUBLISHED_PROFILE_SENTENCES[9]


@pytest.mark.parametrize("sentence", PUBLISHED_PROFILE_SENTENCES + [THEAIGRID_WHY, MANUS_WHY])
def test_every_published_interest_profile_sentence_is_classified_as_one(sentence):
    assert body_mod.is_interest_profile_prose(sentence) is True, sentence


#: The sentence that turned the suite red on 2026-10-17. Published verbatim into
#: `knowledge/robotics/youtube-digest.md`, in its `## 2026-10-17` section as the
#: closing question of the entry "🚨 TESLA'S EUROPE TAKEOVER: FSD, CYBERCAB &
#: ROBOTRUCKS" — the channel's own
#: episode question, from the video's description, not a scorer's `why` — and
#: flagged by the guard's then-fifth pattern, `re.compile(r"\binterests\b")`, which
#: matched the word and required nothing beside it. Three nodes re-count the live
#: corpus with this guard, so one ordinary English word in one channel's prose made
#: all three fail: this two corpus nodes of #2039 and
#: `tests/test_corpus_shape.py::test_the_run_finds_the_vault_and_the_data_root_from_the_environment`,
#: which copies that very digest as its clean corpus.
PUBLISHED_BODY_QUESTION = (
    "But is Europe ready for Elon Musk's autonomous transport revolution, or will "
    "regulation and industrial interests hold it back?")

#: #866's harvested rubric sentence, spelled out here rather than indexed so the
#: differential below keeps its meaning if the harvested list grows. It names the
#: profile with `intersects`, the verb the guard did not know until 2026-10-17.
INTERSECTS_RUBRIC_SENTENCE = (
    "Directly addresses AI applications in manufacturing and CAD, which intersects "
    "with hardware and robotics interests.")


@pytest.mark.parametrize("why", [
    "Scores 8/10: covers the agent-safety keyword set",
    "Scores 8/10: robotics",
    DESCRIPTIVE_WHY,
    "Isaac Lab adds a camera preset per task; the note walks through the config.",
    "An interesting comparison of two KV cache layouts under load.",
    PUBLISHED_BODY_QUESTION,
    "",
])
def test_a_why_that_describes_or_merely_scores_is_not_interest_profile_prose(why):
    assert body_mod.is_interest_profile_prose(why) is False, why


def test_no_interest_profile_pattern_fires_on_the_bare_word():
    """The guard's own rule, held as an invariant over the pattern table.

    `body.py`'s comment on `_INTEREST_PROFILE_RES` says the patterns key on the
    sentence NAMING the reader or the profile. Until 2026-10-17 one of them did not:
    `\\binterests\\b` alone, which is satisfied by any text containing the word. The
    guard is asked about a scorer's one-sentence `why` on the write path
    (`vault_writer._entry_body`) AND about every line of every published digest
    (`corpus_shape.interest_profile_sweep`), and on the second surface the text is
    a channel's description of its own video — open-set prose, where "interests" is
    a word people use about the world. So the bare word is not a strict rule the
    corpus occasionally trips; it is a rule the corpus cannot satisfy, and any edit
    that puts a pattern like it back re-arms the red tree for the next digest.

    Asserted per pattern, not over the disjunction: a text the whole table rejects
    is also rejected by a table with one pattern missing, which is why the
    parametrised false-case above alone would not catch a re-widening.
    """
    assert body_mod.is_interest_profile_prose(PUBLISHED_BODY_QUESTION) is False
    for i, pattern in enumerate(body_mod._INTEREST_PROFILE_RES):
        assert pattern.search("interests") is None, (
            f"pattern {i} ({pattern.pattern!r}) matches the bare word with nothing "
            "beside it, so it flags any published prose that contains it")
        assert pattern.search("industrial interests hold it back") is None, (
            f"pattern {i} ({pattern.pattern!r}) fires on the 2026-10-17 digest line "
            "that turned the suite red")


def test_the_intersects_rubric_sentence_is_caught_by_the_verb_it_names():
    """The false positive was fixed by naming a verb, not by deleting a catch.

    `INTERSECTS_RUBRIC_SENTENCE` is one of the 27 published rubric sentences, and
    until 2026-10-17 the only thing flagging it was the bare-word pattern: `intersects`
    was absent from the rating-verb list, so the nearest verb the table knew was
    `addresses`, 87 characters away — outside the 80-character window. With the verb
    named the sentence is caught on its own grammar.

    The second assertion is the differential that makes that a claim rather than a
    coincidence: the same sentence with BOTH of its rating verbs replaced by ordinary
    ones and nothing else changed — same shape, same `interests`, same topic words —
    is not flagged. If the guard were flagging it on the word, the plural, or the
    topic, both halves would agree.
    """
    assert INTERSECTS_RUBRIC_SENTENCE in PUBLISHED_PROFILE_SENTENCES, (
        "the sentence this node differential-tests is no longer one of the harvested "
        "published rubric sentences, so the pin has drifted from the corpus")
    assert body_mod.is_interest_profile_prose(INTERSECTS_RUBRIC_SENTENCE) is True
    verbless = (INTERSECTS_RUBRIC_SENTENCE
                .replace("Directly addresses", "Directly presents")
                .replace("which intersects with", "which shares"))
    for verb in ("address", "intersect", "align", "match", "relevan", "related",
                 "core", "central", "user"):
        assert verb not in verbless, verbless
    assert body_mod.is_interest_profile_prose(verbless) is False, (
        "the sentence is caught by something other than its rating verbs, so removing "
        "the bare-word pattern did not move the catch onto the grammar")


def test_an_interest_profile_why_is_never_the_body_by_either_route():
    """Route one: the recorded 2026-10-01 description, all channel boilerplate, strips
    to "". Route two: the empty `summary` stage 1 leaves on every YouTube row, which
    never reaches the strip at all. Both used to publish the `why`."""
    assert body_mod.strip_link_footer(THEAIGRID_GREETING) == ""
    stripped_to_nothing = _yt(summary=THEAIGRID_GREETING, why=ARGON_WHY)
    never_had_one = _yt(summary="", why=ARGON_WHY)

    for item in (stripped_to_nothing, never_had_one):
        body = vw_mod._entry_body(item)
        assert body == NO_BODY, body
        assert body.startswith("None — ")
        assert "Welcome to" not in body and "Subscribe" not in body
        assert not body_mod.is_interest_profile_prose(body)
    # The entry is still written: a named no-body line is a body to `lacks_body`.
    assert vw_mod.is_trailer_only(NO_BODY) is False


def test_a_descriptive_why_is_still_the_body_byte_for_byte():
    for why in ("Scores 8/10: robotics", DESCRIPTIVE_WHY):
        assert vw_mod._entry_body(_yt(summary="", why=why)) == why
        assert vw_mod._entry_body(_yt(summary=THEAIGRID_GREETING, why=why)) == why
    # And nothing here prefers the ad back: no `why` at all is the old placeholder.
    assert vw_mod._entry_body(_yt(summary=THEAIGRID_GREETING, why="")) == "(No description)"


def test_the_already_noted_line_drops_an_interest_profile_suffix_and_keeps_a_descriptive_one(
        tmp_path):
    note = tmp_path / "knowledge" / "youtube" / "Chan" / "20260921-a-video.md"
    note.parent.mkdir(parents=True)
    note.write_text("# a video\n", encoding="utf-8")
    digest = tmp_path / "knowledge" / "ai-llms" / "youtube-digest.md"
    standing = ("The YouTube channel monitor holds the full note for this video; this "
                "digest indexes it instead of restating it.")

    rated = vw_mod._note_pointer(_yt(why=PUBLISHED_PROFILE_SENTENCES[0]), note, digest)
    first, _, rest = rated.partition("\n\n")
    assert first.startswith("**Already noted:** [") and first.endswith(
        "](../youtube/Chan/20260921-a-video.md)"), first
    assert " — " not in first and "the user" not in rated, rated
    assert rest == standing

    described = vw_mod._note_pointer(_yt(why=DESCRIPTIVE_WHY), note, digest)
    assert described.partition("\n\n")[0].endswith(
        f"](../youtube/Chan/20260921-a-video.md) — {DESCRIPTIVE_WHY}"), described
    assert described.partition("\n\n")[2] == standing

# --- the corpus-level shape, pinned so a blind sweep cannot report clean again --

#: The pattern this item's acceptance clause proposed for verifying the corpus,
#: transcribed verbatim so the comparison below cannot drift from it.
ITEM_ACCEPTANCE_GREP = re.compile(
    r"the user'?s|interest profile|tangential|lacks (specific )?relevance", re.I)


def test_the_item_s_acceptance_grep_is_narrower_than_the_guard_it_verifies():
    """The blind spot, pinned as a number over the fixture and not over the vault.

    All 27 sentences in `PUBLISHED_PROFILE_SENTENCES` are flagged by the shipped
    guard; the hand-written pattern finds exactly 10 of them and misses exactly 17.
    Every miss names the interest profile without using any of the four phrases the
    pattern was built from — "aligns with the high-weight ai-llms interest", "top-
    weighted interests", "lacks specific focus", "lacks relevance to robotics" —
    which is how a sweep built from the defect's phrasing reported a clean digest
    while 17 rubric sentences were still published.

    The assertion is directional on purpose: the guard is a strict superset of the
    pattern, never the reverse. Write the check the other way round — filter the
    corpus with the pattern, then assert the guard agrees — and this node goes red.
    """
    assert len(PUBLISHED_PROFILE_SENTENCES) == 27, len(PUBLISHED_PROFILE_SENTENCES)
    caught = [s for s in PUBLISHED_PROFILE_SENTENCES if ITEM_ACCEPTANCE_GREP.search(s)]
    assert len(caught) == 10, (
        f"the acceptance pattern now catches {len(caught)} of 27; the blind spot "
        f"this node pins has changed shape, so update the count and the docstring")
    for sentence in PUBLISHED_PROFILE_SENTENCES:
        assert body_mod.is_interest_profile_prose(sentence) is True, sentence
    for sentence in caught:
        assert ITEM_ACCEPTANCE_GREP.search(sentence), sentence


def test_replaying_the_committed_witness_rows_publishes_no_interest_profile_prose(
        tmp_path):
    """Real stored feed rows through BOTH emission paths, not fixtures invented for it.

    `WITNESS_ROWS` is the four YouTube rows of the committed feed witness, embedded as
    constants so this stays a unit test with no read of the vault. All four stored
    `why` fields name the interest profile — that is what stage 2 answers when asked
    "why does this match my interests" — so every one of them was a candidate leak,
    and this is the node the first fix lacked: it was written against a single
    hand-picked fixture and so never showed that the corpus held 27 of these.

    Three of the four descriptions survive `strip_link_footer` as a publishable
    sentence, so their body is the description byte-for-byte (and the guard must not
    touch it — that is #1155's ruling); the fourth, the 2026-10-01 trigger, strips
    500 -> 0 and renders the named no-body form. Both ways, the rubric sentence stays
    out of the note, and no `Already noted:` line carries one as its suffix.
    """
    note = tmp_path / "knowledge" / "youtube" / "Chan" / "20261001-a-video.md"
    note.parent.mkdir(parents=True)
    note.write_text("# a video\n", encoding="utf-8")
    digest = tmp_path / "knowledge" / "ai-llms" / "youtube-digest.md"
    standing = ("The YouTube channel monitor holds the full note for this video; this "
                "digest indexes it instead of restating it.")

    for row in WITNESS_ROWS:
        assert body_mod.is_interest_profile_prose(row["why"]) is True, row["id"]
        item = _yt(id=row["id"], summary=row["summary"], why=row["why"],
                   title=row["title"])
        body = vw_mod._entry_body(item)
        assert body_mod.is_interest_profile_prose(body) is False, (
            f"{row['id']}: _entry_body published the rubric — {body}")
        assert "Welcome to" not in body and "Subscribe" not in body, (
            f"{row['id']}: the channel ad came back instead of the guard — {body}")

        pointer = vw_mod._note_pointer(item, note, digest)
        first, _, rest = pointer.partition("\n\n")
        assert first.startswith("**Already noted:** [") and first.endswith(
            "](../youtube/Chan/20261001-a-video.md)"), f"{row['id']}: {first}"
        assert " — " not in first, (
            f"{row['id']}: the Already-noted line kept a ` — <why>` suffix, and every "
            f"stored why here is a rating: {first}")
        assert rest == standing, f"{row['id']}: lost the standing sentence: {rest}"

    # The 500 -> 0 trigger row is the one route the guard exists for, and the three
    # rows with a real description must keep it, unedited: a guard that replaced
    # those with `None — …` would be quietly reverting #1155's fallback.
    trigger, *kept = WITNESS_ROWS[2:] + WITNESS_ROWS[:2]
    assert vw_mod._entry_body(
        _yt(id=trigger["id"], summary=trigger["summary"], why=trigger["why"],
            title=trigger["title"])) == NO_BODY
    for row in kept:
        assert vw_mod._entry_body(
            _yt(id=row["id"], summary=row["summary"], why=row["why"],
                title=row["title"])).startswith(row["summary"][:60]), row["id"]


WITNESS_ROWS = [
    {
        "id": "youtube:UC0C-17n9iuUQPylguM1d-lQ:otMlZycCBZ4",
        "title": "Meta's Muse can get your money back #AI #meta #muse #agent",
        "why":
        "The item focuses on an AI agent for consumer tasks like billing and "
        "subscriptions, which does not align with the user's specific interests "
        "in robotics, LLMs, voice tech, or hardware.",
        "summary":
        "Early Muse users are handing it the jobs nobody wants. One user, Chris "
        "Abraham, says it found a book subscription his family forgot to cancel, "
        "cancelled it, checked the refund policy, and recovered a year of "
        "payments. Another, Brad, says it spent 98 minutes on the phone with AT&T"
        " and compared offers from Verizon and T-Mobile, saving him more than "
        "three hours of calls. The bills, the subscriptions, and the charges you "
        "never had time to fight were problems long before AI. Now something can\u2026",
    },
    {
        "id": "youtube:UCajiMK_CY9icRhLepS8_3ug:A5pLkQBQ8EQ",
        "title": "The First Thing AI Found Wasn\u2019t an Overcharge",
        "why":
        "The item focuses on AI agent capabilities and privacy handling, which "
        "aligns with AI/LLM interests but lacks relevance to robotics, voice, or "
        "hardware.",
        "summary":
        "I asked Perplexity Computer to compare six months of bank statements and"
        " internet bills against a service agreement, then look for better "
        "internet plans. When its Privacy Gate flagged personal information, I "
        "chose to process the files on my Mac.\n\nThe financial documents are "
        "sample data with made-up names and account numbers. The task shown in "
        "the video is a real run.",
    },
    {
        "id": "youtube:UCbY9xX3_jW5c2fjlZVBI4cg:FfAYjDA35gY",
        "title": "Googles New Gemini 4 Argon is Now The Worlds Smartest AI",
        "why":
        "Directly addresses the user's interest in AI/LLMs by covering a major "
        "new model release, despite the generic channel description.",
        "summary":
        "Welcome to TheAIGRID \u2014 the place to learn AI for free. I create simple, "
        "practical videos that help beginners, creators, entrepreneurs, and "
        "business owners understand artificial intelligence, AI tools, "
        "automation, AI agents, robotics, ChatGPT, Claude, Gemini, and the future"
        " of technology. Whether you want AI tutorials, tool breakdowns, beginner"
        " guides, or explanations of the latest breakthroughs, this channel gives"
        " you the knowledge you need to stay ahead. Subscribe to start learning "
        "AI for free\u2026",
    },
    {
        "id": "youtube:UC5l7RouTQ60oUjLjt1Nh-UQ:y12lBg43rE0",
        "title": "OpenAI Just Dropped Its Biggest Agent Upgrade Yet",
        "why":
        "Directly addresses AI-LLMs and agent capabilities, which are core "
        "interests, though it lacks specific hardware or robotics focus.",
        "summary":
        "OpenAI just turned ChatGPT into something much closer to a digital "
        "worker with Dots, an always-on AI agent with its own computer and "
        "browser. Meanwhile GPT-6.1 Astra gets pulled over deception concerns, "
        "while GPT-6.1 Sol gets close to Astra at a fraction of the price.",
    },
]


# --- the published corpus, counted by the guard rather than by a grep (#2039) ----
#
# #2011 closed with two writer guards and one hand-written acceptance grep, and the
# grep was the weak link: it caught 10 of the 27 sentences the guard flags, which is
# how a digest reported clean while rubric prose was published. #2039 replaces that
# manual count with a recurring one inside `scripts/maintenance/corpus_shape.py`, so
# the corpus-level claim stops living in a person's shell history. These two nodes are
# the corpus side; the mechanism side — per-digest print, file:line on a flag, the
# count following the callable it is handed — is in `tests/test_corpus_shape.py`.

#: The recurring check's own path, loaded the way `tests/test_corpus_shape.py` loads
#: it: the script is stdlib-only and is not an importable package member.
def _load_corpus_shape():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "corpus_shape_for_body_claims",
        REPO_ROOT / "scripts" / "maintenance" / "corpus_shape.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _verb_pattern_source():
    """The shipped rating-verb pattern's own source, so this node's variants differ
    from it in exactly the one thing each varies and never re-spell the verb list."""
    return body_mod._INTEREST_PROFILE_RES[2].pattern


def _verb_variant(window: int | None = None, without_intersect: bool = False):
    src = _verb_pattern_source()
    if without_intersect:
        stripped = src.replace("|intersect(?:s|ing|ion)?", "")
        assert stripped != src, (
            "the rating-verb pattern no longer spells `intersect` the way this node's "
            "differential assumes, so the 87-to-28 figure below is stale")
        src = stripped
    if window is not None:
        src = re.sub(r"\{0,\d+\}", "{0,%d}" % window, src, count=1)
    return re.compile(src, re.IGNORECASE)


def test_the_window_was_never_the_binding_constraint_naming_the_verb_was():
    """The arithmetic behind leaving the pattern's `[^.!?]{0,80}` window at 80 instead
    of widening it (#2916) — all four figures recomputed from the shipped pattern and
    the harvested corpus, none of them a number a reader has to take on trust:

    - 25 of the 27 harvested sentences are caught by the rating-verb pattern;
    - dropping `intersect` from it at the shipped window loses EXACTLY ONE of them;
    - that one needs a window of 87 without `intersect`, which is why the bare word was
      doing its job by accident — and 28 with it, so naming the verb is what closed it;
    - every one of the 25 is still caught at a window of 40, so 80 is not what was
      binding and widening it would have fixed nothing while leaving the false positive
      armed.

    Each variant is the shipped pattern with the one edit named in its own clause, so a
    claim about the corpus here is recomputed by the machine that reads it.
    """
    caught = [s for s in PUBLISHED_PROFILE_SENTENCES
              if body_mod._INTEREST_PROFILE_RES[2].search(s)]
    assert len(caught) == 25 and len(PUBLISHED_PROFILE_SENTENCES) == 27, len(caught)
    lost = [s for s in caught if not _verb_variant(without_intersect=True).search(s)]
    assert [s[:24] for s in lost] == [INTERSECTS_RUBRIC_SENTENCE[:24]], lost

    def min_window(sentence, **kw):
        for w in range(1, 200):
            if _verb_variant(window=w, **kw).search(sentence):
                return w
        raise AssertionError(f"no window under 200 catches {sentence!r}")

    assert min_window(INTERSECTS_RUBRIC_SENTENCE, without_intersect=True) == 87
    assert min_window(INTERSECTS_RUBRIC_SENTENCE) == 28
    assert max(min_window(s) for s in caught) == 40


def test_the_shipped_guard_reports_no_interest_profile_prose_in_any_published_digest():
    """Clause 2 of #2039, over the REAL vault: zero flagged lines, ten files.

    This is the claim #2011 could not keep true — the writer guards stop NEW leaks, and
    nothing until now re-counted what is already published. It runs the same collector
    the weekly job runs (`corpus_shape.interest_profile_sweep`, no `classify` passed),
    so the number a person reads on Tuesday night and the number pinned here are one
    computation, not two that happen to agree. `files_count` is pinned to the number of
    category digests on this box with an explicit number rather than `>=`, because a
    sweep that quietly found one file fewer would also quietly find fewer defects —
    add a category digest and this goes red until the count moves with it.

    It went red on 2026-10-17 for the other reason, and correctly: the guard carried a
    pattern that matched the bare word `interests`, so one channel's own episode
    question — `PUBLISHED_BODY_QUESTION` below, published into
    `knowledge/robotics/youtube-digest.md` under its `## 2026-10-17` section — counted
    as a defect. The pattern is gone (#2916); this node is the surface a future
    re-widening trips on, because the corpus it counts is the machine's real one.
    """
    import board_presence
    cs = _load_corpus_shape()
    vault = board_presence.vault_root()
    sweep = cs.interest_profile_sweep(vault)

    assert sweep["files_count"] == 10, (
        f"{sweep['files_count']} digests matched {sweep['glob']}; the ten category "
        f"digests this clause counts are {sorted(f['file'] for f in sweep['files'])} — "
        f"a corpus that shrank is not a clean corpus, so update the number only "
        f"together with the clause")
    assert sweep["total_flagged"] == 0, [
        (f["file"], h["line"], h["text"]) for f in sweep["files"] for h in f["hits"]]


def test_the_recurring_count_asks_the_guard_the_writer_asks_and_changes_nothing():
    """Clause 5 of #2039: the count is the classifier's, and the guards still hold.

    Three halves, each killing a different way for the recurring check to look green
    while measuring something else.

    1. Identity. `corpus_shape` reaches the guard across a `sys.path` seam, and a
       second definition of "is this rubric prose" is exactly what went wrong before —
       so the callable the sweep cached must BE `body.is_interest_profile_prose`,
       checked after a real sweep rather than by reading the module's source.
    2. The guards. `_entry_body` still renders a rubric `why` as the named no-body
       line, byte for byte, and still publishes a merely-rating `why` byte for byte —
       the two rulings #1155 and #2011 made, re-asserted here because this round is the
       one touching the counting path and must not have moved either.
    3. The scorer prompt. Stage 2 is still asked for `"why": "<one short sentence>"`
       and nothing more: whether it should also stop GENERATING this prose is #2011's
       owed ruling, and this item's step 6 forbids a round settling it with a diff.
    """
    import board_presence
    cs = _load_corpus_shape()
    rubric = PUBLISHED_PROFILE_SENTENCES[0]

    # A production call — `classify=None` — over a corpus with lines in it. Sweeping an
    # empty directory would leave the module's cached guard unset and the identity below
    # would compare None with None's absence, so the assertion is over the ten digests.
    assert cs.interest_profile_sweep(board_presence.vault_root())["total_flagged"] == 0
    assert cs._interest_profile_guard is body_mod.is_interest_profile_prose, (
        "the recurring count is consulting something other than the shipped guard, so "
        "the digest sweep and the write-path guard can disagree")

    assert vw_mod._entry_body(_yt(summary="", why=rubric)) == NO_BODY, \
        "the named no-body render moved"
    assert NO_BODY == "None — the feed carried no description of this item", \
        "the line #2039 puts in the digest is this string, so the two must not drift"
    assert vw_mod._entry_body(_yt(summary="", why="Scores 8/10: robotics")) == \
        "Scores 8/10: robotics", "a rating-only `why` must still publish unchanged"

    prompt = (INTEL_DIR / "intel_pipeline" / "scoring.py").read_text(encoding="utf-8")
    assert '"why": "<one short sentence>"' in prompt, (
        "the scorer prompt moved: whether stage 2 stops generating interest-profile "
        "`why` text is #2011's owed ruling for the owed-check job, not something a "
        "counting round may decide")


def test_the_rubric_sentence_the_sweep_is_built_to_catch_is_one_the_old_grep_missed():
    """The blind spot, pinned for the very sentence the recurring check injects.

    `tests/test_corpus_shape.py` injects a sentence of this shape to prove the check
    fires and names its file and line; that only means anything if the sentence is one
    #2011's hand-written acceptance grep would have passed over — otherwise the new
    check is being tested against a case the old one already caught. The guard flags
    it (`aligning … interests` is its third pattern, and bare `interests` its fourth);
    `ITEM_ACCEPTANCE_GREP` matches none of its four phrases. The last assertion is a
    drift guard: the sentence is spelled in both files, so it checks the tail the two
    copies share rather than trusting a comment to keep them equal.
    """
    sentence = ("Directly intersects robotics and AI/LLMs, aligning perfectly "
                "with top-weighted interests.")
    assert body_mod.is_interest_profile_prose(sentence) is True, sentence
    assert ITEM_ACCEPTANCE_GREP.search(sentence) is None, (
        "the injected sentence is now one the hand-written grep catches, so the "
        "corpus_shape injection no longer proves the blind spot is closed")
    assert "with top-weighted interests." in (
        REPO_ROOT / "tests" / "test_corpus_shape.py").read_text(encoding="utf-8"), (
        "the sentence injected in tests/test_corpus_shape.py drifted from the one "
        "pinned here; the mechanism and the blind spot must be tested on one text")


# ── #2143 — no URL-carrying block survives a YouTube entry body ──────────────
#
# Every rule above this line recognises a promo block by its SHAPE: a separator rule, a
# footer label from a closed list, an arrow prefix, a colon-terminated label of at most 40
# characters, two or more link lines. The corpus is open-set, so the next channel that
# labels its affiliate link differently walks through all of them at once — which is what
# the Nate's-Library UTM link under `### Should You Pay $100 A Month For OpenAI's Dots When
# Meta's Muse Has A Free Version?` in `knowledge/ai-llms/youtube-digest.md`'s
# `## 2026-10-03` section did with a 79-character label, and what the CodeRabbit sponsor
# slot that opened the `### GEMINI 4 is nuts...` entry in its `## 2026-10-01` section did
# with a sponsor ad sitting at the HEAD of a description whose first `______`
# rule has prose under it — a shape the strip abstains on entirely, returning all 500
# stored characters unchanged. The property these nodes pin is `this block carries a URL`,
# which needs no vocabulary and no position. Both entries are dated anchors on purpose: the
# #2453 backfill (vault `f7d4bfaf`, 2026-10-08) deleted the lines, and the numbers that
# pointed at them had been dead here since the day it landed.
#
# The cost is in these tests too, not only in the code comment: a URL glued into a line of
# prose now takes that line, and any line set off with it, down with it (39 of the 55
# URL-carrying rows in `feeds/raw/2026-*.jsonl` write their links that way), and a body
# that was nothing but a link block now publishes the scorer's `why`.

# ── the two witness rows, committed as files ─────────────────────────────────
# Clause 6 of #2143 asks that the witness bytes have no history in the repo. A literal in
# THIS file has no history either, which is why the first review attempt refused: an
# assertion that a literal's own sha256 equals a constant two lines below it can only fail
# if someone edits the literal, so it proves the file is self-consistent and nothing about
# the day it was measured on. The bytes are therefore committed as fixtures
# (`tests/fixtures/intel_cta_witness_2143.jsonl`,
# `tests/fixtures/intel_sponsor_witness_2143.jsonl`), each holding the extracted row itself
# — the same idiom `test_kg_health_alias_collisions.py:334` already uses for its witness.
# They can be diffed and blamed; the digest assertions below now guard a FILE.
#
# The figures an extract has to reproduce, named as the clause requires. Both measured on
# the live day files with `wc -lc` and `grep -c` on 2026-10-03, the day the item was filed:
#
#   raw/2026-10-03.jsonl   91 lines / 75,444 bytes   `grep -c unlock-ai`      -> 1
#   raw/2026-10-01.jsonl  113 lines / 90,419 bytes   `grep -c coderabbit.link` -> 1
#
# So an extract is exactly 1 line out of 91 (resp. 113), and each fixture is exactly 1 line.
# `_fixture_witness_row` enforces that before any stripping assertion runs, so a fixture that
# quietly grew a second row or lost its id reports itself as a bad witness.


def _fixture_witness_row(name: str, want_id: str) -> dict:
    """The one committed witness row, parsed from `tests/fixtures/<name>`.

    Never read from `~/lloyd-data`: a test that needs the runtime tree to exist is a test
    that passes only on days the scanner ran, and fails as "missing" on every other.
    """
    path = REPO_ROOT / "tests" / "fixtures" / name
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1, (
        f"{name} must hold exactly the ONE extracted row ({want_id.split(':')[-1]} was the "
        f"sole match in its day file), got {len(lines)} lines")
    row = json.loads(lines[0])
    assert row.get("id") == want_id, (
        f"{name} is the witness for {want_id}, its row is {row.get('id')!r}")
    return row


#: `youtube:UC0C-17n9iuUQPylguM1d-lQ:lnB4Zckx_34`, the description that shipped the CTA this
#: item was filed for: a 79-character prose label over one bare UTM link. Extracted from
#: `raw/2026-10-03.jsonl` (91 lines, 1 match) into the fixture above.
_DEVDAY_ROW = _fixture_witness_row(
    "intel_cta_witness_2143.jsonl", "youtube:UC0C-17n9iuUQPylguM1d-lQ:lnB4Zckx_34")
DEVDAY_WITNESS = _DEVDAY_ROW["summary"]
# The digest of the fixture's bytes. Against a literal this was a self-check; against a
# committed file it is what stops someone rewriting the witness and keeping the nodes green.
DEVDAY_WITNESS_SHA256 = "a9087fcb455f80d85b0dfc1e409004d4c57c64ff8327280a0e75ebe919450075"

#: `youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:Sy1Fjf-H-Qg`, extracted from `raw/2026-10-01.jsonl`
#: (113 lines, 90,419 bytes, 1 match for `coderabbit.link`) into
#: `tests/fixtures/intel_sponsor_witness_2143.jsonl`. The third published instance, and the
#: one `grep utm_source` cannot see.
#:
#: The item's triage says of this row that its `My Links` footer "did remove" and the ad
#: survived above it. Measured against the BASE commit's own `strip_link_footer`, that is
#: false: the row came back unchanged at its full 500 characters, because `Want to work with
#: me?` is prose under the row's first `______` rule line, which is the shape the strip
#: abstains on entirely, and `_entry_body`'s `stripped == summary` short-circuit then
#: published the lot. The digest still shows `My Links 🔗` and both `➡️` lines under the ad.
#: Stronger than the item's account, and pinned below over the committed bytes.
CODERABBIT_WITNESS = _fixture_witness_row(
    "intel_sponsor_witness_2143.jsonl",
    "youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:Sy1Fjf-H-Qg")["summary"]
CODERABBIT_WITNESS_SHA256 = "8249fcfbfd81b60a0750c09a05c4aea2fa72668d7179819144b80f25ad10d0ff"

# One assertion of the fixture's own shape, so a truncated commit cannot turn every witness
# node below into a green test about a string nobody measured.
assert len(CODERABBIT_WITNESS) == 500, (
    "`tests/fixtures/intel_sponsor_witness_2143.jsonl` no longer holds the stored 500-char "
    "summary of `youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:Sy1Fjf-H-Qg`")
assert len(DEVDAY_WITNESS) == 468, (
    "`tests/fixtures/intel_cta_witness_2143.jsonl` no longer holds the stored 468-char "
    "summary of `youtube:UC0C-17n9iuUQPylguM1d-lQ:lnB4Zckx_34`")




#: The day files these two fixtures were extracted from, in the runtime data root.
_RAW_FEEDS_DIR = Path.home() / "lloyd-data" / "_pipeline" / "vault-derived" / "memory" / "feeds" / "raw"


#: Each witness fixture's own committed shape, measured 2026-10-13 with `wc -l -c` over
#: `tests/fixtures/` and `sha256sum` over the same bytes. These are the figures a fixture has
#: whatever the box holds, which is what makes #2637's absent branch an assertion instead of a
#: skip: the source comparison needs the day file, the provenance of the committed bytes does not.
_WITNESS_SELF_SHAPE = {
    "intel_cta_witness_2143.jsonl": (1, 929, "75112cf3dc6b63edd0a4275e04b3406764f978103385e8"
                                                     "84199c33f218440da2"),
    "intel_sponsor_witness_2143.jsonl": (1, 880, "3209320ef549dc58d9a42756ace983731fa1818c7596"
                                                 "81f72955fa44405a4a3b"),
    "intel_bare_domain_witness_2224.jsonl": (1, 1177, "922009855041ea24b96e7bbef89708315efb833"
                                                      "1cff9ac6360c074c8cc056796"),
    "intel_bare_email_witness_2224.jsonl": (1, 1099, "bfb864319a9fadb01cba6a47e46e91dc29a9bbe68"
                                                     "40fbfc1fbe67da305d2d337"),
}


def _assert_fixture_is_still_its_own_bytes(name: str, item_id: str) -> None:
    """Assert the committed fixture's own shape: one row, its byte count, its digest, its id.

    The branch that runs when the day file it was cut from is off the box — which is every
    gate round, because `scripts/automod/worktree.py::HOME_LINK_SKIP` excludes `lloyd-data`
    from a round's home. It is not the weaker branch: a fixture edited, re-flowed or
    re-serialised in the repo fails on the digest here with no source needed. What it cannot
    see is a fixture that drifted *together with* its source, and that is what the present
    branch is for.
    """
    import hashlib
    _fixture_witness_row(name, item_id)          # pins the one-line shape and the id
    raw = (REPO_ROOT / "tests" / "fixtures" / name).read_text(encoding="utf-8")
    lines, bytes_, sha = _WITNESS_SELF_SHAPE[name]
    assert len(raw.splitlines()) == lines, (
        f"{name} is {len(raw.splitlines())} lines, not the {lines} it was committed as — a "
        "witness fixture is one stored row, so a second line is a second row nobody extracted")
    got_bytes = len(raw.encode(encoding="utf-8"))
    assert got_bytes == bytes_, (
        f"{name} is {got_bytes} bytes against the {bytes_} measured 2026-10-13: the committed "
        "witness bytes have been rewritten")
    assert hashlib.sha256(raw.encode(encoding="utf-8")).hexdigest() == sha, (
        f"{name}'s digest moved: these bytes are no longer the ones #2143/#2224 copied, and "
        "every node reading them is testing bytes nobody measured")


def test_the_witness_fixtures_are_still_the_rows_stored_under_those_ids():
    """The fixtures are copies, so a copy needs checking against its source.

    Clause 6 of #2143 is that the witness bytes have no history. Committing them gives them
    a diff, and this node gives them a SOURCE: each fixture's row must still be byte-identical
    to the row stored under that id in the day file it was cut from.

    The extraction figures the constants name — 91 lines / 75,444 bytes for the CTA's day,
    113 / 90,419 for the sponsor's, each with exactly one row carrying the needle — are the
    file's state AT EXTRACTION, measured 2026-10-03. A day file only gains rows while its day
    is being scanned, so the assertion here is the one that stays true after the next scan: at
    least the extraction count. Asserting equality would make this node red at 21:00 for a
    reason that is not a defect, which is the wrong thing to attach a fixture's provenance to.
    A row whose SUMMARY changed under the same id is the failure that matters, and that is what
    is asserted exactly.

    Two states, one report (#2637). With the day file present the node is what it always was:
    the fixture's row compared byte-for-byte against the stored row under that id. With it
    absent — every gate round, and any box whose feed scanner has aged those days out — the
    node asserts the fixture's OWN committed figures instead of skipping, so it lands in the
    suite's pass column with something that can still fail. The skip this replaces was counted
    in the 40 that `PYTEST_MAX_SKIPPED` allows the whole suite, which is how a node that
    reports nothing ended up spending a slot a node that reports something needs.
    """
    for name, day, item_id, needle, lines_at_extraction in (
        ("intel_cta_witness_2143.jsonl", "2026-10-03.jsonl",
         "youtube:UC0C-17n9iuUQPylguM1d-lQ:lnB4Zckx_34", "unlock-ai", 91),
        ("intel_sponsor_witness_2143.jsonl", "2026-10-01.jsonl",
         "youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:Sy1Fjf-H-Qg", "coderabbit.link", 113),
    ):
        source = _RAW_FEEDS_DIR / day
        if not source.exists():
            # #2637: this used to be a bare `continue` — and the whole node skipped when BOTH
            # day files were gone, which is every gate round, since `HOME_LINK_SKIP` in
            # `scripts/automod/worktree.py` keeps `lloyd-data` out of a round's home. A copy
            # with no source here is not a copy with no provenance: the committed bytes still
            # have a line count, a byte count and a digest, and those are asserted.
            _assert_fixture_is_still_its_own_bytes(name, item_id)
        else:
            raw_lines = source.read_text(encoding="utf-8").splitlines()
            assert len(raw_lines) >= lines_at_extraction, (
                f"{day} holds {len(raw_lines)} lines, fewer than the {lines_at_extraction} it "
                "held when the fixture was cut — a day file does not shrink on its own, so it "
                "was rewritten and the extract figure the constants name is no longer one an "
                "extract reproduces")
            hits = [json.loads(ln) for ln in raw_lines if needle in ln]
            assert len(hits) == 1, (
                f"{needle!r} matches {len(hits)} rows in {day}, not the one row the fixture is")
            assert hits[0]["id"] == item_id
            fixture = _fixture_witness_row(name, item_id)
            assert hits[0]["summary"] == fixture["summary"], (
                f"{name} has drifted from the row stored under {item_id}: the fixture is now a "
                "lookalike, and the nodes that read it are testing bytes nobody measured")


def test_the_stored_2026_10_03_row_loses_its_cta_and_keeps_its_opening_sentence(intel_state):
    """Clause 1: the row the item names, through the real function and the real writer.

    The witness is the stored 468-character summary, hashed against the file it was copied
    from so a future edit of this literal fails here rather than quietly retargeting the
    node. `strip_link_footer` already removed its `My Links 🔗` / `👉🏻 Newsletter:…` trailer
    (468 → 440) and returned text containing the affiliate URL; after #2143 the same call
    returns the 181-character opening paragraph and nothing else — `utm survives: False`,
    which is the acceptance's own phrasing.

    Why none of the shape rules could reach it, pinned rather than asserted in a comment:
    the label over the link is 79 characters against `_RUN_LABEL_RE`'s `[^:\\n]{1,40}`, so
    the label is not a label, and under it is ONE bare URL line against
    `_link_run_bounds`' floor of two.
    """
    import hashlib

    # The digest is of the fixture's summary field, so this fails if the committed witness
    # is rewritten — which a digest of a literal in this same file could never do.
    assert hashlib.sha256(DEVDAY_WITNESS.encode()).hexdigest() == DEVDAY_WITNESS_SHA256, (
        "`tests/fixtures/intel_cta_witness_2143.jsonl` is no longer the bytes stored under "
        "`youtube:UC0C-17n9iuUQPylguM1d-lQ:lnB4Zckx_34` in feeds/raw/2026-10-03.jsonl")

    label, url = DEVDAY_WITNESS.splitlines()[2], DEVDAY_WITNESS.splitlines()[3]
    assert len(label) == 79 and label.endswith(":"), f"measured label is {len(label)} chars"
    assert body_mod._RUN_LABEL_RE.match(label) is None, \
        "_RUN_LABEL_RE catches it now, so the shape rules are no longer what fails here"
    assert body_mod._URL_RE.search(url) and "utm_source" in url
    assert len(url) == 177, "the accepted clip-budget cost moved with this URL's length"

    stripped = body_mod.strip_link_footer(DEVDAY_WITNESS)
    assert "http" not in stripped and "www." not in stripped, repr(stripped)
    assert "utm_source" not in stripped
    opening = DEVDAY_WITNESS.split("\n\n")[0]
    assert stripped == opening, repr(stripped)
    assert len(stripped) == 181, "the video's own prose is not the length it was measured at"
    assert stripped.splitlines()[0].startswith("OpenAI DevDay 2026 launched Dots")

    written = _publish(intel_state, _yt(id="youtube:UC0C-17n9iuUQPylguM1d-lQ:lnB4Zckx_34",
                                        summary=DEVDAY_WITNESS,
                                        why="Breaks down what each new Dots tier costs."))
    assert "unlock-ai.natebjones.com" not in written
    assert "utm_source" not in written
    assert "OpenAI DevDay 2026 launched Dots" in written
    assert "My Links" not in written


def test_a_sponsor_block_is_removed_whole_not_url_line_only():
    """Clause 2: `sponsor sentence + bare URL + trailing ad sentences` is ONE block, and the
    block is what goes.

    Deleting only the URL line would leave `Try CodeRabbit’s Change Stack and start a free
    14-day:` sitting on its own over the next paragraph — a dangling colon label is still an
    ad, and it is the shape that would have shipped from the obvious one-line fix. The two
    sentences below the link go too, which is the difference between removing a block and
    removing a line: the acceptance names the unit as "the set-off block that contains a
    URL whole".
    """
    ad = ("Try CodeRabbit’s Change Stack and start a free 14-day:\n"
          "https://coderabbit.link/ad-wes-roth-001\n"
          "No credit card, 2-click setup.\n"
          "Sponsored by CodeRabbit.")
    text = ("Gemini 4 Argon ships a 2M context window today.\n\n" + ad +
            "\n\nThe eval section is the part worth watching.")
    out = body_mod.strip_link_footer(text)
    assert "http" not in out and "coderabbit" not in out.lower(), repr(out)
    assert "start a free 14-day:" not in out, "the sentence introducing the link survived"
    assert "No credit card" not in out and "Sponsored by CodeRabbit." not in out
    assert not out.rstrip().endswith(":"), f"the body ends on a dangling label:\n{out!r}"
    assert out == ("Gemini 4 Argon ships a 2M context window today.\n\n"
                   "The eval section is the part worth watching.")


def test_the_rule_keys_on_a_url_being_present_not_on_promotional_wording():
    """Clause 3 (#2143): the discriminator is a link, so a body with no link in it is returned
    byte-for-byte — including one whose prose is unmistakably an ad.

    `Sponsored by CodeRabbit. No credit card, 2-click setup.` is the exact wording from the
    published row, minus the link, and it is the case a promo-classifier would catch and
    this rule must not: it would then be a second hand-maintained list, which is the failure
    class this item exists to end. "Byte-for-byte" is about content, not whitespace:
    `strip_link_footer` has always ended its abstention with `text.rstrip()`, so a trailing
    newline leaves the same way it did before this rule existed, and the last two assertions
    pin which half of that is pre-existing (the trim) and which half #2143 must not add (a
    re-join that moves a leading blank, or rewrites a line the drop did not remove).

    What moved with #2224 is one of this node's two lookalikes. It used to pin that an email
    address is not a URL and that the `wesroth@smoothmedia.co` contact block therefore
    outlived the ad; #2224's acceptance check rules the other way — "a set-off block … that
    carries … a bare email (name@domain.tld) is dropped whole" — so the contact block is now
    asserted as gone, and the node keeps the half that did not move: promotional WORDING with
    no link in it is still invisible to this rule, and a scheme-less dotted word that is not
    a host (`README.md`) is what clause 4 (#2224) keeps out of the drop.
    """
    ad_no_link = ("Gemini 4 Argon ships a 2M context window today.\n\n"
                  "Sponsored by CodeRabbit. No credit card, 2-click setup.\n"
                  "Start a free 14-day trial today.")
    assert body_mod.strip_link_footer(ad_no_link) == ad_no_link
    assert "Sponsored by" in ad_no_link      # the wording this rule must be blind to

    contact = ("Want to work with me?\n"
               "Brand, sponsorship & business inquiries: wesroth@smoothmedia.co")
    assert body_mod.strip_link_footer(contact) == "", (
        "#2224 clause 2: a block whose only link is a bare email must go whole, and this is "
        "the one-block description that shape was filed for")
    assert body_mod.strip_link_footer(contact + "\n\nProse that ends a sentence.") \
        == "Prose that ends a sentence."

    assert body_mod.strip_link_footer(ad_no_link + "\n") == ad_no_link, \
        "the pre-existing trailing trim moved, so this node is no longer testing only the new rule"
    assert body_mod.strip_link_footer("\n" + ad_no_link) == "\n" + ad_no_link, \
        "a URL-free body lost its leading blank: the new rule re-joined a body it never cut"


def test_the_stored_coderabbit_row_loses_its_ad_and_its_bare_email_contact_block(
        intel_state):
    """Clause 2 and 3 together on the row that proves the mechanism is wider than a
    footer: `youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:Sy1Fjf-H-Qg`, 500 stored characters.

    This row contradicts the account it was filed with. The item says the footer under the ad
    "was stripped" and the ad survived above it; measured against the base commit's own
    `strip_link_footer` — the assertion below, run before the fix — this row came back
    UNCHANGED at its full 500 characters, and the digest still shows `My Links 🔗` and both
    `➡️` lines under the ad. The reason is the abstention: `______` is the row's first rule
    line and `Want to work with me?` is prose underneath it, so the strip declined to cut
    anything and `_entry_body`'s short-circuit published the lot. So the fix cannot key on
    `utm_` (absent here), on `My Links` (untouched here), or on a footer POSITION (the ad is
    the first block in the file). What it keys on is that the ad block carries a URL.

    The control moved with #2224. This node used to pin `wesroth@smoothmedia.co` as the part
    of the row that stays, on the grounds that a block with no `http` in it is not a URL
    block; #2224's acceptance check rules that a block carrying a bare email is a link block
    ("… or a bare email (name@domain.tld) is dropped whole, at the same block granularity as
    the existing http(s)://|www. rule"), so the contact block leaves here too and what stays
    is the one block with no link of any shape in it: 500 characters go in, and the 58
    characters of the Gemini sentence come back. The two `➡️` lines and the ad's four lines
    leave exactly as before.
    """
    import hashlib

    assert hashlib.sha256(CODERABBIT_WITNESS.encode()).hexdigest() == (
        CODERABBIT_WITNESS_SHA256), (
        "`tests/fixtures/intel_sponsor_witness_2143.jsonl` is no longer the bytes stored "
        "under `youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:Sy1Fjf-H-Qg` in feeds/raw/2026-10-01.jsonl")

    stripped = body_mod.strip_link_footer(CODERABBIT_WITNESS)
    assert "http" not in stripped and "www." not in stripped, repr(stripped)
    assert "Change Stack" not in stripped and "Sponsored by CodeRabbit." not in stripped
    assert "wesroth@smoothmedia.co" not in stripped, (
        "#2224 clause 2: the contact block carries a bare email, which is a link, so it goes")
    assert stripped == "Google looks ready for a comeback with Gemini 4 Argon—but…", \
        repr(stripped)
    assert len(stripped) == 58, "the one link-free block is not the length it was measured at"

    written = _publish(intel_state, _yt(id="youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:Sy1Fjf-H-Qg",
                                        summary=CODERABBIT_WITNESS,
                                        why="Covers the Gemini 4 Argon release.",
                                        title="GEMINI 4 is nuts..."))
    assert "coderabbit.link" not in written and "x.com/WesRothMoney" not in written
    assert "wesroth@smoothmedia.co" not in written, \
        "the published body still carries the contact address #2224 clause 2 names"
    assert "Gemini 4 Argon" in written, "the row lost its only link-free block too"


def test_a_github_body_publishes_its_url_through_clean_body_and_clip_body(intel_state):
    """Clause 4: the GitHub path is untouched, and the reason is structural rather than a
    carve-out inside the new rule.

    `_entry_body` reaches `strip_link_footer` only behind `(item.source or "").lower() !=
    "github"` (`vault_writer.py:428`), so an issue or PR body never sees the block drop. It
    matters that the unit here is a block: a GitHub body that says `repro at https://…`
    holds its link INSIDE the paragraph that explains it, so a rule with block granularity
    and no source guard would delete the sentence along with the link. A channel's link is a
    CTA; an author's is content, and the two are separated by who wrote it, not by shape.

    Both helpers are asserted on directly and then through the writer, because the guard
    lives one function above the calls that do the work.
    """
    body = ("The runner skips the GPU suite on a machine with no device.\n\n"
            "The repro and the failing trace are in this gist: "
            "https://gist.github.com/example/8f2c1d\n"
            "Setting `LLOYD_GPU=none` reproduces it in one command.")

    cleaned, reason = body_mod.clean_body(body, "Runner skips GPU suite")
    assert cleaned is not None and reason is None
    assert "https://gist.github.com/example/8f2c1d" in cleaned
    assert "The repro and the failing trace" in cleaned
    assert body_mod.clip_body(body) == body, "a short GitHub body was clipped"

    item = _item("Runner skips GPU suite", body, item_id="77")
    rendered = vw_mod._entry_body(item)
    assert "https://gist.github.com/example/8f2c1d" in rendered, repr(rendered)
    written = _publish(intel_state, item)
    assert "https://gist.github.com/example/8f2c1d" in written, repr(written[-400:])


def test_a_body_that_is_only_a_url_block_publishes_the_scored_why(intel_state):
    """Clause 5: through `_entry_body`, the three outcomes are prose, `why`, and the named
    no-description reason — and none of them is a URL.

    A description that is only a link block empties out, and the entry carries the scorer's
    `why` (12 of the 55 URL-carrying stored rows land here). A `why` that rates the item
    against the interest profile instead of describing it produces the named
    `None — <reason>` form (#2011), which is the other half of this clause. A description
    whose remaining prose ends a sentence is published as prose.

    The last assertion is the property itself, checked on the published file rather than on
    a return value: with four entries written, every line in it that carries a link is the
    entry's own `[Link](https://www.youtube.com/watch?v=…)`.
    """
    only_links = "Watch here: https://unlock-ai.natebjones.com/guides/how-to-connect\n" \
                 "➡️ Newsletter: https://example.com/newsletter"
    prose_then_links = ("OpenAI DevDay 2026 launched Dots, ChatGPT Space, and GPT-6.1 Sol.\n"
                        "Here is what each one costs.\n\n" + only_links)
    why_sentence = "Breaks down what each new Dots tier costs."

    assert vw_mod._entry_body(_yt(summary=prose_then_links, why=why_sentence)) \
        == "OpenAI DevDay 2026 launched Dots, ChatGPT Space, and GPT-6.1 Sol.\n" \
           "Here is what each one costs."
    assert vw_mod._entry_body(_yt(summary=only_links, why=why_sentence)) == why_sentence

    rated = vw_mod._entry_body(_yt(
        summary=only_links,
        why="Directly intersects the ai-llms interest, aligning with top-weighted interests."))
    assert rated == NO_BODY, repr(rated)
    assert NO_BODY.startswith("None — ") and "http" not in rated

    # The third outcome clause 5 names. Asserted as its exact value rather than as "contains
    # no http": an absence-only assert survives someone changing the placeholder, and this
    # one is the last-resort marker at `vault_writer.py:467`, which is the ONLY body a
    # description that emptied and a scorer with nothing to say can produce. It is the one
    # body in this function with no named constant behind it, so the literal is duplicated
    # here on purpose — a rename has to be done in both places or this goes red and says
    # which file it was written in.
    empty_why = vw_mod._entry_body(_yt(summary=only_links, why=""))
    assert empty_why == "(No description)", repr(empty_why)
    assert "http" not in empty_why and "www." not in empty_why

    written = _publish(
        intel_state,
        _yt(id="youtube:UCa:one", summary=only_links, why=why_sentence),
        _yt(id="youtube:UCa:two", summary=prose_then_links, why=why_sentence),
        _yt(id="youtube:UCa:three", summary=only_links,
            why="Directly intersects the ai-llms interest, aligning with top-weighted interests."),
        _yt(id="youtube:UCa:four", summary=DEVDAY_WITNESS, why=why_sentence))
    offending = [ln for ln in written.splitlines()
                 if re.search(r"https?://|www\.", ln) and "[Link](" not in ln]
    assert offending == [], f"an entry body carries a URL: {offending}"


def test_the_url_block_rule_outranks_the_run_rule_s_own_prose_abstention():
    """The renegotiation, pinned over the bytes it changes.

    `test_a_link_run_with_a_prose_line_inside_it_is_returned_byte_for_byte` had to lose the
    URL from its fixture, because #2143 and #1861 clause 3 cannot both hold on the same
    text: #1861 refuses to remove a run with a prose line inside it so that prose is never
    deleted, and #2143 removes a block that carries a URL whatever else it contains. The
    acceptance settles it — "the set-off block that contains a URL whole, labelled or not" —
    so the run rule's abstention survives only on a URL-free run, and these bytes, which
    used to come back unchanged, now come back with their prose line gone too.

    Losing `The benchmark section is the best part of it.` is the accepted cost, and naming
    it here is the point: the run rule and the block rule disagree on exactly one shape, and
    the file says which one wins.
    """
    prose_in_run = ("The video explains the rollout in three parts.\n\n"
                    "My Links 🔗\n"
                    "👉🏻 Repo: https://github.com/example/rollout\n"
                    "The benchmark section is the best part of it.\n\n"
                    "Closing thoughts here.")
    assert body_mod.strip_link_footer(prose_in_run) == (
        "The video explains the rollout in three parts.\n\n"
        "Closing thoughts here.")
    # And the URL-free run of the same shape still abstains, which is what the node named
    # above now asserts.
    no_url = prose_in_run.replace("👉🏻 Repo: https://github.com/example/rollout\n",
                                  "Resources:\n")
    assert body_mod.strip_link_footer(no_url) == no_url


def test_the_url_block_rule_removes_a_pointer_the_signup_rule_correctly_declined():
    """The second renegotiation, same shape: #1900's signup rule still declines a pointer
    whose first word is not a signup verb, and that ruling is unchanged — but the line no
    longer survives, because it carries a URL.

    `POINTER_NOT_A_SIGNUP` was listed as an abstention in
    `test_a_set_off_signup_line_is_dropped_and_every_other_line_survives_byte_for_byte`,
    which asserted the whole text came back. The acceptance ("labelled or not") puts a
    URL-carrying block inside the drop regardless of what the word before the colon is, so
    the pointer's block goes and only the heading above it remains. That the two rules are
    separate claims is shown by the URL-free twin, which still comes back whole: the signup
    rule is not firing here either, it is simply no longer the last word.
    """
    text = CTA_HEADING + "\n\n" + POINTER_NOT_A_SIGNUP
    assert body_mod.strip_link_footer(text) == CTA_HEADING, repr(text)
    no_url = CTA_HEADING + "\n\n👉 My repo: the code is in the pinned comment"
    assert body_mod.strip_link_footer(no_url) == no_url
    assert "http" not in body_mod.strip_link_footer(text)


# ── #2224: a link is a link even when the channel omits the scheme ────────────
#
# #2143 made the block rule key on a link being PRESENT instead of on any label above it,
# then spelled "link" as `_URL_RE` — `https?://` or `www.`. A channel that writes its pointer
# without the prefix therefore walks straight through the presence rule, which is how two
# rows reached `knowledge/ai-llms/youtube-digest.md` on 2026-10-04, one day after #2143
# landed: `Portals: tinyurl.com/38pdkzuc` is the ENTIRE first block of
# `youtube:UC6QNjBn6KMq5-pe3OE11zZg:3cjnyL0_fMI`, and the middle line of one block of
# `youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:9CGsq3A590Q` is `Brand, sponsorship & business inquiries:
# wesroth@smoothmedia.co`. The first published as the entry body's opening line, the second
# inside its body.
#
# The witnesses are committed fixtures the way #2143's are, cut from the scored day file
# `feeds/intel-2026-10-04.jsonl`, which held 31 lines when they were extracted on
# 2026-10-05 (`wc -l` over the source; clause 6 asks that figure to have history, so a copy
# of that file is committed in the vault at `backlog/data/intel-2026-10-04.jsonl`). Each
# fixture is exactly one row, which `_fixture_witness_row` enforces before any behaviour
# assertion runs.
#
# The cost of widening the predicate, measured over the corpus #2143 measured
# (`feeds/raw/2026-*.jsonl`, 174 youtube rows) before this shipped: 55 rows carry a URL, 77
# carry a link, so 22 rows gain a newly-dropped block, and 32 blocks newly leave in total.
# All 32 were read: contact lines (`📩 Brand Deals & Partnerships: collabs@nouralabs.com`),
# bare shorteners and hosts (`microbots.io/codecell`, `Oil Sticks: tinyurl.com/5ftna32s`),
# and three arXiv author blocks whose emails take the paper title and the affiliation list
# down with them. That last group is the one case where what leaves is arguably content
# rather than a CTA; whether to tighten the host/email shape further is a ruling over the
# published corpus after a few nightly runs, not a judgement this diff can make, and it is
# owed-check clause 1 on #2224.

#: `youtube:UC6QNjBn6KMq5-pe3OE11zZg:3cjnyL0_fMI`, the scheme-less-domain row: 496 stored
#: characters, block 0 a single line that is nothing but `Portals: tinyurl.com/38pdkzuc`.
_BARE_DOMAIN_WITNESS = _fixture_witness_row(
    "intel_bare_domain_witness_2224.jsonl",
    "youtube:UC6QNjBn6KMq5-pe3OE11zZg:3cjnyL0_fMI")["summary"]
#: A `sha256:` CONTENT digest of the stored `summary` field, not a git object id: it is
#: what tells a reader the fixture is still the bytes that row holds. Both digests in this
#: file are spelled with this prefix because a bare 64-hex string in a test reads as a
#: commit id to anything checking citations, and a review rung did exactly that on this
#: round — it cited `94191a85` as "commit 94191a85", ran `git cat-file -t`, found nothing,
#: and the gate threw the verdict away as an unreliable grader rather than a refusal.
BARE_DOMAIN_WITNESS_SHA256 = \
    "sha256:94191a8510528500223a0681a8b1b90c0e8a458ea1671ae907ef8b4d1dd4fcc4"

#: `youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:9CGsq3A590Q`, the bare-email row: 494 stored characters,
#: block 1 = `Want to work with me?` + the inquiry email + a `______` rule.
_BARE_EMAIL_WITNESS = _fixture_witness_row(
    "intel_bare_email_witness_2224.jsonl",
    "youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:9CGsq3A590Q")["summary"]
BARE_EMAIL_WITNESS_SHA256 = \
    "sha256:db6a682a086907d8455e7d783eedc973fcbff2a63102ffd1e240c1e840a738a5"


def _content_digest(text: str) -> str:
    """`sha256:<hex>` over `text` — the form the two digests above are written in, so a
    comparison reads as a content check and never as a git citation.
    """
    import hashlib
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()

# One assertion of each fixture's own shape, so a truncated commit cannot turn the nodes
# below into green tests about bytes nobody measured.
assert len(_BARE_DOMAIN_WITNESS) == 496, (
    "`tests/fixtures/intel_bare_domain_witness_2224.jsonl` no longer holds the stored "
    "496-character summary of `youtube:UC6QNjBn6KMq5-pe3OE11zZg:3cjnyL0_fMI`")
assert len(_BARE_EMAIL_WITNESS) == 494, (
    "`tests/fixtures/intel_bare_email_witness_2224.jsonl` no longer holds the stored "
    "494-character summary of `youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:9CGsq3A590Q`")

#: The scored day file the two fixtures were cut from, in the runtime data root.
_SCORED_FEEDS_DIR = _RAW_FEEDS_DIR.parent


def test_the_two_2224_fixtures_are_still_the_rows_stored_under_those_ids():
    """The fixtures are copies, so each is checked against its source, as #2143's are.

    The extraction figure clause 6 names — `wc -l /…/feeds/intel-2026-10-04.jsonl` -> 31 on
    2026-10-05 — is asserted as a floor, not an equality: a day file gains rows while its day
    is being scored and does not shrink, so equality would go red at the next run for a
    reason that is not a defect. A row whose SUMMARY changed under the same id is the failure
    that matters, and that is what is asserted exactly.

    Two states, one report (#2637), the same shape as the #2143 pair above: absent source,
    assert the fixtures' own committed figures; present source, compare them against it.
    """
    targets = (
        ("intel_bare_domain_witness_2224.jsonl",
         "youtube:UC6QNjBn6KMq5-pe3OE11zZg:3cjnyL0_fMI", "tinyurl.com/38pdkzuc"),
        ("intel_bare_email_witness_2224.jsonl",
         "youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:9CGsq3A590Q", "wesroth@smoothmedia.co"),
    )
    source = _SCORED_FEEDS_DIR / "intel-2026-10-04.jsonl"
    if not source.exists():
        # #2637: this node used to be skipif-gated on that file, so wherever it was not on
        # disk — every gate round, since `HOME_LINK_SKIP` in `scripts/automod/worktree.py`
        # keeps `lloyd-data` out of a round's home, and any box whose scanner aged
        # 2026-10-04 out — the node reported nothing and spent one of the 40 skip slots
        # `PYTEST_MAX_SKIPPED` counts across the whole suite. A copy with no source still has
        # its own committed line count, byte count and digest: asserted here.
        for name, item_id, _needle in targets:
            _assert_fixture_is_still_its_own_bytes(name, item_id)
        return
    raw_lines = source.read_text(encoding="utf-8").splitlines()
    assert len(raw_lines) >= 31, (
        f"intel-2026-10-04.jsonl holds {len(raw_lines)} lines, fewer than the 31 it held "
        "when the fixtures were cut, so it was rewritten and 31 is no longer the figure an "
        "extract reproduces")
    for name, item_id, needle in targets:
        hits = [json.loads(ln) for ln in raw_lines if needle in ln]
        assert len(hits) == 1, (
            f"{needle!r} matches {len(hits)} rows in intel-2026-10-04.jsonl, not the one row "
            "the fixture is")
        assert hits[0]["id"] == item_id
        assert hits[0]["summary"] == _fixture_witness_row(name, item_id)["summary"], (
            f"{name} has drifted from the row stored under {item_id}: the nodes that read "
            "it would be testing bytes nobody measured")


#: The two nodes #2637 converted from data-root skips to two-state reports.
_WITNESS_SOURCE_NODES = (
    "test_the_witness_fixtures_are_still_the_rows_stored_under_those_ids",
    "test_the_two_2224_fixtures_are_still_the_rows_stored_under_those_ids",
)


def test_no_data_root_skip_is_left_on_the_witness_source_nodes():
    """#2637 clause 2, checked structurally rather than trusted.

    Two halves, both read out of this file's own SYNTAX rather than its bytes:

    * no skip marker and no inline skip call survives anywhere in it. Both
      guards this round removed were keyed on a `lloyd-data` day file, and a
      data-root skip is exactly what #2637 is about: it spends one of the 40 skip
      slots `PYTEST_MAX_SKIPPED` gives the whole suite to report nothing, on every
      gate round, because `HOME_LINK_SKIP` in `scripts/automod/worktree.py` keeps
      `lloyd-data` out of a round's home.
    * each converted node still carries an `if not <day file>.exists():` arm that
      calls `_assert_fixture_is_still_its_own_bytes`. That is the difference between
      a converted node and a guard quietly replaced by a bare `return`: the absent
      state has to assert the fixture's own line count, byte count and digest.

    The first half runs through `tests/skip_inventory.py::skip_sites`, the one reader
    `tests/test_skip_inventory.py` also uses on the five nodes converted at other call
    sites. This file used to carry its own AST walk for it while the sibling's version
    was blind to markers — #2637's second review named that split — and two definitions
    of "what is a skip" is two things to get wrong, one of which reads as a clean
    suite. The probe that proves the reader can see a marker lives beside it:
    `test_the_skip_needle_sees_a_marker_and_leaves_an_assertion_alone`.
    """
    import ast
    src = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)

    # Read from the syntax, not the bytes: the first draft of this node substring-
    # searched the file for the very names it forbids and reddened on its own docstring.
    sites = S.skip_sites(src)
    assert not sites, (
        f"a skip is back in this file: {sites} — #2637 removed the two keyed on "
        "the witness day files, and a data-root skip reports nothing on every gate "
        "round while costing one of the 40 the whole suite is allowed")

    by_name = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    for name in _WITNESS_SOURCE_NODES:
        node = by_name.get(name)
        assert node is not None, (
            f"{name} is no longer a top-level node of this file, so nothing here "
            "pins the state it reports in")
        arms = [n for n in ast.walk(node)
                if isinstance(n, ast.If)
                and isinstance(n.test, ast.UnaryOp)
                and isinstance(n.test.op, ast.Not)
                and any(isinstance(c, ast.Call)
                        and getattr(c.func, "attr", getattr(c.func, "id", None)) == "exists"
                        for c in ast.walk(n.test))
                and any(isinstance(c, ast.Call)
                        and getattr(c.func, "id", None)
                        == "_assert_fixture_is_still_its_own_bytes"
                        for st in n.body for c in ast.walk(st))]
        assert arms, (
            f"{name} has no absent-day-file arm that asserts the fixtures' own "
            "figures — a node that only reports when the day file is on disk is "
            "the skip this round removed, wearing different clothes")


def test_the_stored_bare_domain_row_loses_its_tinyurl_block(intel_state):
    """Clause 1: `strip_link_footer` over the stored row
    `youtube:UC6QNjBn6KMq5-pe3OE11zZg:3cjnyL0_fMI` returns a body with no `tinyurl.com`.

    The row is the shape `_URL_RE` cannot see at all: the link is `tinyurl.com/38pdkzuc`, no
    scheme and no `www.`, and it is not glued into prose — it is the whole first block, which
    is why the published digest entry OPENED on it. `Portals:` is a 8-character label no
    closed list needs: what takes the block is that a host is present, so the first three
    assertions pin that this row is still the hole (#2143's own regex cannot see it) and that
    the widened one can.

    What stays is the row's own copy, byte for byte: the 496 stored characters come back as
    the 465 characters of its two prose blocks, which is the block-granularity cost #2143
    documents — the label line goes with the link, and nothing that did not carry one moves.
    """
    assert _content_digest(_BARE_DOMAIN_WITNESS) == (
        BARE_DOMAIN_WITNESS_SHA256), (
        "`tests/fixtures/intel_bare_domain_witness_2224.jsonl` is no longer the bytes stored "
        "under `youtube:UC6QNjBn6KMq5-pe3OE11zZg:3cjnyL0_fMI`")
    link_line = _BARE_DOMAIN_WITNESS.splitlines()[0]
    assert link_line == "Portals: tinyurl.com/38pdkzuc", repr(link_line)
    assert body_mod._URL_RE.search(link_line) is None, (
        "_URL_RE sees this line now, so the row is no longer the hole being closed")
    assert body_mod._LINK_PRESENT_RE.search(link_line), \
        "_LINK_PRESENT_RE does not match the line the item was filed for"

    stripped = body_mod.strip_link_footer(_BARE_DOMAIN_WITNESS)
    assert "tinyurl.com" not in stripped, repr(stripped)
    assert stripped == "\n\n".join(_BARE_DOMAIN_WITNESS.split("\n\n")[1:])
    assert len(stripped) == 465, "the prose the row keeps is not the length it was measured at"

    assert vw_mod._entry_body(_yt(id="youtube:UC6QNjBn6KMq5-pe3OE11zZg:3cjnyL0_fMI",
                                  summary=_BARE_DOMAIN_WITNESS,
                                  why="A podcast episode on vibe-coded apps.")) == stripped
    written = _publish(intel_state, _yt(id="youtube:UC6QNjBn6KMq5-pe3OE11zZg:3cjnyL0_fMI",
                                        summary=_BARE_DOMAIN_WITNESS,
                                        why="A podcast episode on vibe-coded apps."))
    assert "tinyurl.com" not in written, repr(written[-400:])
    assert "AI vibe-coded apps are changing how people build software" in written


def test_the_stored_bare_email_row_loses_its_contact_block(intel_state):
    """Clause 2: `strip_link_footer` over the stored row
    `youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:9CGsq3A590Q` returns a body with no `smoothmedia.co`.

    `_EMAIL_RE` already existed and was consulted nowhere on this path — only by
    `_is_footer_tail_line`, which needs a footer anchor to be asked at all. This row has no
    set-off rule to abstain on and no label the closed lists carry, so the address reached
    the digest inside the `### OpenAI's employee's WARNING` entry of its `## 2026-10-04`
    section — a dated section anchor, not a line number: the #2453 backfill (vault
    `f7d4bfaf`, 2026-10-08) deleted the line, in a body that also names that OpenAI safety
    lead's departure.

    The block-granularity cost is visible here rather than argued: block 1 is
    `Want to work with me?` + the inquiry address + a `______` rule, and all three lines
    leave, because #2143 removes a block rather than a line and this item's acceptance keeps
    that granularity ("at the same block granularity as the existing http(s)://|www. rule").
    The 494 stored characters come back as 360: the opening paragraph, `MY RELATED VIDEOS:`
    and `SOURCES:…`.
    """
    assert _content_digest(_BARE_EMAIL_WITNESS) == (
        BARE_EMAIL_WITNESS_SHA256), (
        "`tests/fixtures/intel_bare_email_witness_2224.jsonl` is no longer the bytes stored "
        "under `youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:9CGsq3A590Q`")
    blocks = _BARE_EMAIL_WITNESS.split("\n\n")
    assert blocks[1] == ("Want to work with me?\n"
                         "Brand, sponsorship & business inquiries: wesroth@smoothmedia.co\n"
                         "______________________________________________")
    assert body_mod._URL_RE.search(blocks[1]) is None, (
        "_URL_RE sees this block now, so the row is no longer the hole being closed")

    stripped = body_mod.strip_link_footer(_BARE_EMAIL_WITNESS)
    assert "smoothmedia.co" not in stripped, repr(stripped)
    assert "Want to work with me?" not in stripped, \
        "the contact block went line by line instead of whole"
    assert stripped == blocks[0] + "\n\n" + blocks[2] + "\n\n" + blocks[3]
    assert len(stripped) == 360, "the prose the row keeps is not the length it was measured at"

    written = _publish(intel_state, _yt(id="youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:9CGsq3A590Q",
                                        summary=_BARE_EMAIL_WITNESS,
                                        why="Covers an OpenAI safety lead's departure."))
    assert "smoothmedia.co" not in written, repr(written[-400:])
    assert "The person who led safety-report writing for 12 OpenAI launches" in written


def test_a_link_free_body_still_returns_the_caller_s_own_list_object():
    """Clause 3: widening the predicate must not move a single character of text that has no
    http(s)://, no `www.`, no email and no bare domain in it.

    The mechanism is object identity, not equality: `_drop_url_blocks` returns `lines`
    ITSELF when it cut nothing, and `_url_free_or` hands back the caller's own string, so no
    kept line is re-joined, re-wrapped or re-indented and every pre-#2143 abstention keeps
    returning what it returned before. The last assertion is the same switch seen from the
    other side — a text that DOES carry a link must not come back as the same object, or the
    identity path would be a stub that always short-circuits the rule.
    """
    prose = ("OpenAI paused training on Thursday.\n\n"
             "The board met twice, and the memo names three teams by number, 4 and 7.\n"
             "Nothing in this paragraph is a link, an address, or a file.\n\n"
             "The recap ends at the last quarterly figure.")
    lines = prose.splitlines()
    assert body_mod._drop_url_blocks(lines) is lines
    assert body_mod.strip_link_footer(prose) == prose
    assert body_mod.strip_link_footer(prose + "\n") == prose, \
        "the pre-existing trailing trim moved, so this node is not testing only the new rule"
    assert body_mod.strip_link_footer("\n" + prose) == "\n" + prose, \
        "a link-free body lost its leading blank: the widened rule re-joined a body it cut none of"

    # A line that ENDS in a dotted word — `offline.` — is the shape the trailing-token branch
    # could mis-fire on if the branch were a dotted-word test. It is not: one label and then
    # the end of the line is not `label.tld`. What turns the next text into a link is only the
    # address with a `.com` behind it.
    near_miss = prose + "\n\nQuestions about the memo, offline."
    near_lines = near_miss.splitlines()
    assert body_mod._drop_url_blocks(near_lines) is near_lines
    cut = prose + "\n\nQuestions to press@openai.com"
    cut_lines = cut.splitlines()
    assert body_mod._drop_url_blocks(cut_lines) is not cut_lines, (
        "the identity path returned the caller's list for a body that DOES carry a link, so "
        "the rule it feeds can never fire")
    assert body_mod.strip_link_footer(cut) == prose


#: `strip_link_footer`'s own output on each body below, measured on the module at this
#: round's BASE commit — the answer to "exactly what it returns today", stated as bytes
#: rather than as a claim. Produced by loading `git show 17ed83e4:…/body.py` with
#: `importlib.util.spec_from_file_location` and calling `strip_link_footer(text)`; every
#: pair satisfied `base_out == new_out` at base, so the constants are the pre-change
#: behaviour and not this change's own output copied back.
#:
#: Not one of the six comes back identical to its input. Three are removed or shortened
#: by rules NEXT DOOR to the one this item widens — the `______` rule-free footer of
#: #1819, the `Chapters` block, and a whole-body greeting — and in the other three the
#: trailing newline is trimmed. That is deliberate: a body that came back byte-identical
#: could only ever prove the early return, which the node above already proves, so these
#: are the half clause 3 actually asks for — a link-free body on which the function DOES
#: work, whose resulting bytes the widening must not have moved.
_PRE_2224_STRIP_OUTPUTS = [
    ("Kimi releases K2 with open weights today.\n\n"
     "______\n"
     "Support the channel and the transcripts stay free.\n",
     "Kimi releases K2 with open weights today."),
    ("We benchmark three agents on the same task.\n\n"
     "Chapters\n"
     "00:00 The setup\n"
     "04:12 The scores\n"
     "09:40 What broke\n",
     "We benchmark three agents on the same task."),
    ("Hey everyone, welcome back to the channel.\n",
     "Hey everyone, welcome back to the channel."),
    ("Flags live in the readme.md at the repo root.\n\n"
     "Requires Python 2.7.0 or newer, and edit body.py freely.\n",
     "Flags live in the readme.md at the repo root.\n\n"
     "Requires Python 2.7.0 or newer, and edit body.py freely."),
    ("The report describes a 32B MoE trained on 15T tokens.\n"
     "The eval harness is released with the weights.\n",
     "The report describes a 32B MoE trained on 15T tokens.\n"
     "The eval harness is released with the weights."),
    # The one body the widening COULD have caught and did not: `config.toml` sits at
    # end of line, which is exactly where the shape constraint looks for a host, and the
    # only thing saving it is that `toml` is not in `_BARE_DOMAIN_TLDS`. Add `toml` to
    # that list and this entry is the one that goes red first — the precondition
    # assertion fires and names the body.
    ("Flags live in the repo root, in config.toml\n",
     "Flags live in the repo root, in config.toml"),
]


@pytest.mark.parametrize(
    "text,pre_change_outcome", _PRE_2224_STRIP_OUTPUTS,
    # Explicit ids, because the params are multi-line bodies: pytest would otherwise
    # build an id from each 100-character description WITH its newlines in it, and a
    # node id spanning lines cannot be cited in a clause verdict, cannot be selected
    # with `-k`, and is what the parallel `tests` rung choked on when this round first
    # shipped the node (3 consecutive runs reported `only 24 tests collected`).
    ids=["rule-free-footer", "chapters-block", "whole-body-greeting",
         "trailing-newline-trimmed", "news-pair-whole", "line-final-file-name"])
def test_a_link_free_body_comes_back_with_the_exact_bytes_the_old_function_returned(
        text, pre_change_outcome):
    """Clause 3's other half: over a link-free body `strip_link_footer` returns EXACTLY
    what it returned before #2224 — measured against the base module's output, not against
    a claim about it.

    The identity node above proves the caller's own list survives `_drop_url_blocks`; that
    is the fast path, and it is not the whole clause. What a reader cannot see from an
    identity check is the case where the widening reaches into a body that has no link at
    all and changes what some other rule leaves behind — a host pattern wide enough to
    match `readme.md` would drop a paragraph and every byte-equality assertion in this
    file that pins a *removed* result (the `#1819` and `#1691` nodes, among others) would
    then disagree with the digest those nodes describe. So this node pins the removed
    results themselves, against the pre-change function's own bytes, over bodies chosen to
    exercise the rules next door: the rule-free `______` footer of #1819, a `Chapters`
    block, a whole-body greeting, and dotted non-domains.

    The first assertion is the corpus's own precondition: none of these bodies may contain
    a `_LINK_PRESENT_RE` match, or the node stops being a no-change test. Each half has a
    demonstrated red path: adding `toml` to `_BARE_DOMAIN_TLDS` trips the precondition on
    `config.toml` at end of line, and breaking the rule-free-footer rule next door (making
    `_ruleless_footer_start` return `None`) trips the byte comparison on the `Chapters`
    body, because then what is left is the whole description and not the sentence the
    pre-change function kept.

    On the base module the node cannot run at all — `_LINK_PRESENT_RE` is what #2224 adds
    — so the equality half is not "green before the change" by accident: a differential pin
    is green on base by construction, and its work is to hold that byte-for-byte result
    still on the far side.
    """
    assert body_mod._LINK_PRESENT_RE.search(text) is None, (
        f"this body now carries a link under the widened predicate ({text!r}), so comparing "
        "its result to the pre-change bytes is no longer a no-change test"
    )
    assert body_mod.strip_link_footer(text) == pre_change_outcome, (
        "a link-free body's result moved: the widened predicate changed what some other "
        "rule in strip_link_footer leaves behind"
    )
    # And the guard the fast path is for, on the same bodies: no link means the drop step
    # hands the caller's own list straight back.
    lines = text.split("\n")
    assert body_mod._drop_url_blocks(lines) is lines


@pytest.mark.parametrize("text", [
    "See README.md for the flags",
    "Requires Python 2.7.0 or newer",
    "Edit body.py and index.html, then run setup.sh",
    "The parser is main.rs and the notes are notes.php",
    "Flags live in the readme.md at the repo root, near config.toml",
])
def test_a_dotted_token_that_is_not_a_domain_keeps_its_block(text):
    """Clause 4: the host half of `_LINK_PRESENT_RE` is a constrained test, not a dotted-word
    test, so a file name or a version string never costs a paragraph.

    Every case is a real shape in tech-channel copy, and each is a country-code or
    extension collision the TLD list had to refuse: `README.md` and `readme.md` (Moldova),
    `setup.sh` (Saint Helena), `main.rs` (Serbia), `notes.php` (Philippines). `2.7.0` matches
    nothing because no TLD in the list is digits, and `config.toml`/`body.py`/`index.html` are
    not country codes at all. Three cases end a line — `setup.sh`, `notes.php`,
    `config.toml` — which is the position the trailing-token branch could otherwise fire from.

    What makes this node able to fail is the control node below, which takes the same
    trailing position with a host the list DOES carry and shows the block leaving, then the
    same host mid-sentence and shows it staying — the conservative direction, since a block
    is removed whole and a paragraph that merely mentions a domain is the description's own
    content.
    """
    assert body_mod._LINK_PRESENT_RE.search(text) is None, repr(text)
    assert body_mod.strip_link_footer(text) == text
    assert body_mod.strip_link_footer(text + "\n\nSome other block.") == \
        text + "\n\nSome other block."


def test_the_trailing_host_is_the_control_that_proves_the_clause_4_node_can_fail():
    """Clause 4's other side, kept out of the parametrised node so its cases stay prose.

    `See smoothmedia.co` ends the line, which is the position the trailing-token branch is
    allowed to fire from, and `co` is in `_BARE_DOMAIN_TLDS` — so the block goes.
    `See smoothmedia.co for the flags and the migration notes` puts the same host mid-sentence
    and stays. Together they pin that the constraint is the TLD list plus position, and that
    the direction of a doubt is to keep the text.
    """
    assert body_mod.strip_link_footer("See smoothmedia.co") == ""
    mid = "See smoothmedia.co for the flags and the migration notes."
    assert body_mod._LINK_PRESENT_RE.search(mid) is None
    assert body_mod.strip_link_footer(mid) == mid


def test_a_github_body_with_a_bare_email_or_a_scheme_less_host_is_not_touched(intel_state):
    """Clause 5: `_entry_body` for an item whose source is `github` returns a body carrying a
    bare email or a scheme-less host unchanged, and the reason is the guard, not the rule.

    The seam is one line of `vault_writer.py`: `strip_link_footer` is reached only behind
    `(item.source or "").lower() != "github"`, which is why widening the predicate over the
    whole of `clean_body`/`clip_body` would have been the wrong fix — an issue body's link is
    content the author wrote, and block granularity would delete the sentence around it. So
    the node asks the same text three ways: through the rule directly, where the email block
    MUST go (otherwise the github half below is passing for the wrong reason), through
    `_entry_body` as a github item, where nothing moves, and through the writer, which is the
    route that actually publishes.
    """
    gh_body = ("The runner skips the GPU suite on a machine with no device, and the trace is\n"
               "only reproducible on the box. Two things a reviewer will ask for: a reply to\n"
               "this thread, or the failing job id.\n\n"
               "Ping the on-call at infra-oncall@nouralabs.com, or read the runbook at\n"
               "runbooks.example.com/runner-skips before rerunning the job.")
    assert "infra-oncall@nouralabs.com" not in body_mod.strip_link_footer(gh_body), \
        "the rule no longer fires on this text, so the github half of this node proves nothing"

    item = _item("Runner skips GPU suite", gh_body, item_id="99")
    cleaned, reason = body_mod.clean_body(gh_body, "Runner skips GPU suite")
    assert cleaned is not None and reason is None
    rendered = vw_mod._entry_body(item)
    assert rendered == gh_body, repr(rendered)
    assert "infra-oncall@nouralabs.com" in rendered
    assert "runbooks.example.com/runner-skips" in rendered

    written = _publish(intel_state, item)
    assert "infra-oncall@nouralabs.com" in written, repr(written[-400:])
    assert "runbooks.example.com/runner-skips" in written

    # The same bytes from a channel, which is the side the rule exists for.
    as_youtube = vw_mod._entry_body(_yt(summary=gh_body, why="A runner fix."))
    assert "infra-oncall@nouralabs.com" not in as_youtube, repr(as_youtube)
    assert "The runner skips the GPU suite" in as_youtube


#: The vault copy of the scored day file, committed as #2224's witness (vault `b03e15e5`).
#: `backlog/data/…`, not the runtime `_SCORED_FEEDS_DIR`, is the bytes clause 6 asked to
#: have history: the runtime feed is a retention-sweep target, so the node that checks the
#: fixtures against it cannot rely on it being there — since #2637 it asserts the fixtures'
#: own committed figures when it is not, instead of skipping.
_COMMITTED_WITNESS = (Path.home() / "obsidian" / "backlog" / "data"
                      / "intel-2026-10-04.jsonl")


@pytest.mark.live_vault
def test_the_committed_witness_bytes_are_the_feed_the_fixtures_were_cut_from():
    """Clause 6's other half: the copy in the vault is the file, not a summary of it.

    The runtime node above (`test_the_two_2224_fixtures_are_still_the_rows_stored_under`
    `_those_ids`) reads `lloyd-data/_pipeline/…/feeds/intel-2026-10-04.jsonl`, and a day feed
    is a retention target, so it cannot treat that file as certain — since #2637 it asserts
    the fixtures' own committed figures when the file is gone rather than skipping. That is
    the same situation this clause exists for from the other side: the committed copy is what
    the runtime node's absent branch and this one both ultimately rest on. So the figure the
    clause re-derives (`wc -l < backlog/data/intel-2026-10-04.jsonl` -> 31, the count the
    fixtures were cut against on 2026-10-05) and the two rows themselves are read here, from
    the bytes that have history.

    Read-only on the vault, hence `live_vault`: a later job rewriting the committed witness
    reddens this on the Pre-Flight rung that does run the mark, rather than silently
    stranding the fixtures. The last two assertions are what make the witness more than a
    filename: each row's `summary` is sha-compared against the constant the runtime node
    uses, and then byte-compared against the fixture the behaviour nodes assert on.
    """
    assert _COMMITTED_WITNESS.exists(), (
        f"{_COMMITTED_WITNESS} is gone: the fixtures' source has no committed bytes again, "
        "which is the state clause 6 was added to end"
    )
    lines = [ln for ln in
             _COMMITTED_WITNESS.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 31, (
        f"the committed witness holds {len(lines)} rows, not the 31 `wc -l` printed for the "
        "file the fixtures were cut from"
    )

    rows = {}
    for ln in lines:
        row = json.loads(ln)
        rows.setdefault(row["id"], []).append(row)

    for fixture, witness_sha, needle in (
            (_BARE_DOMAIN_WITNESS, BARE_DOMAIN_WITNESS_SHA256, "tinyurl.com"),
            (_BARE_EMAIL_WITNESS, BARE_EMAIL_WITNESS_SHA256, "smoothmedia.co")):
        hits = [r for rid, rs in rows.items() for r in rs if needle in (r.get("summary") or "")]
        assert len(hits) == 1, (
            f"{needle!r} matches {len(hits)} rows in the committed witness, not the one row "
            "the fixture is"
        )
        stored = hits[0]["summary"]
        assert _content_digest(stored) == witness_sha, (
            f"the committed witness's `{needle}` row is no longer the bytes the fixture holds"
        )
        assert stored == fixture, (
            f"the `{needle}` fixture is not the `summary` field of that row any more"
        )


def test_the_widened_predicate_is_applied_by_the_scanner_before_the_clip(
        tmp_path, monkeypatch, intel_state):
    """The process boundary #2224 crosses that no direct-call node can see:
    `scan_youtube_channels` runs `strip_link_footer` over the description and only then
    `clip_body` (`scanners/youtube_scanner.py:407`), so the widened predicate decides what
    the scorer and the 500-character summary ever get to be about.

    Same atom-feed harness as the char-cap node above: the description is a real-shaped
    channel footer with a bare email and a scheme-less host, and the tail is prose. Two
    things are pinned that the direct-call nodes cannot pin. The links are gone from the
    summary the scanner *stores* (not merely from the body the writer renders), and the
    prose reaches the summary from the FRONT — which only happens because the footer left
    before the clip. The ordering is the source's own, and the comment above it names
    #1269 clause 2 for the no-footer passthrough: `youtube_scanner.py:407` is
    `clip_body(strip_link_footer(...))`, read innermost first.

    `intel_state` is the isolation every other node that drives the scanner uses, and the
    reason it states is its own: `_paths` resolves at import time and each module holds the
    result by name, so without rebinding those names a node that runs the scanner writes
    fake rows into real state instead of `tmp_path`.

    It is here because the gate's `tests` rung reported THIS node as a new failure at head
    `04021ab5` (`all 1 failure(s) are new in this round
    (tests/test_intel_pipeline_body.py::test_the_widened_predicate_is_applied_by_the_scanner_before_the_clip)`)
    while every local run passed. What is NOT claimed: that the missing fixture caused it.
    The node's own assertion is unread in that rung detail (it names the node, not the
    line), and the failure does not reproduce locally in a fresh `HOME` or a fresh
    `LLOYD_DATA_HOME`, run twice in a row or otherwise. The fixture is the one real
    difference between this node and its passing neighbours, so it is the change worth
    making; the mechanism stays unattributed until the gate says otherwise.
    """
    desc = ("K2-Thinking ships today: open weights, a 32B MoE and a new eval harness.\n"
            "We read the technical report and the ablations.\n\n"
            "Links mentioned in this episode\n"
            "Paper: microbots.io/k2-report\n"
            "Weights: huggingface.co/moonshotai/K2\n\n"
            "Business inquiries: press@moonshot.ai\n"
            "______\n"
            "Support the channel and the transcripts stay free.\n")
    atom = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:media="http://search.yahoo.com/mrss/"
      xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns="http://www.w3.org/2005/Atom">
 <entry>
  <id>yt:video:WIDENED01</id>
  <yt:videoId>WIDENED01</yt:videoId>
  <yt:channelId>UCwidened</yt:channelId>
  <title>K2-Thinking ships today</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=WIDENED01"/>
  <media:description>{desc}</media:description>
 </entry>
</feed>"""
    monkeypatch.setattr(yt_mod, "load_youtube_channels_config", lambda: [
        {"handle": "@moonshot", "name": "Moonshot", "channel_id": "UCwidened"}])
    monkeypatch.setattr(yt_mod, "_http_get", lambda url, headers=None, timeout=None: atom)

    items, coverage = yt_mod.scan_youtube_channels()
    assert coverage.fetched == 1 and len(items) == 1

    summary = items[0].summary
    assert "microbots.io" not in summary, repr(summary)
    assert "press@moonshot.ai" not in summary, repr(summary)
    assert summary.startswith("K2-Thinking ships today:"), repr(summary)
    assert "We read the technical report" in summary, repr(summary)
    # The scheme-less host that is a PATH, not a line-final host
    # (`huggingface.co/moonshotai/K2`), leaves with its own block too.
    assert "huggingface.co" not in summary, repr(summary)
    # The exact remainder is the news paragraph and nothing else. That is the block
    # granularity this clause keeps: `_drop_url_blocks` drops a maximal run of non-blank
    # lines, so the `______` rule and the support line sharing the email's run leave with
    # it — the cost #2143 documents at `body.py:573-576`, and the reason the smoothmedia
    # row in clause 2 loses its CTA line too. Pinning the whole remainder is what stops
    # this node crediting the widening for prose it did not remove.
    assert summary == ("K2-Thinking ships today: open weights, a 32B MoE and a new eval "
                       "harness.\nWe read the technical report and the ablations."), \
        repr(summary)


# --- #2241: the gate gets the pre-strip description, the writer does not ----------

# The same link-only description #2241's gate fixtures use, pinned under the same name
# in tests/test_intel_pipeline_scorer.py (`test_the_gate_keeps_a_link_only_description_
# the_stored_summary_lost`). One text, two consumers with different needs: the gate has
# to read it, `knowledge/` must never see it.
URL_ONLY_DESCRIPTION = "\n".join([
    "🔗 Subscribe: https://www.youtube.com/@channelfolio?sub_confirmation=1",
    "💼 Business Inquiries: https://example.com/contact",
    "👉 vLLM deep dive source: https://github.com/example/deep-dive",
    "➡️ Twitter: https://x.com/channelfolio",
    "➡️ Patreon: https://www.patreon.com/channelfolio",
])

#: The recorded row's title, under the same name it has in
#: tests/test_intel_pipeline_scorer.py: no keyword of either test profile occurs in it, so
#: a stage-1 keep can only come from the description.
LINK_FARM_TITLE = "Is automation the only way to save US manufacturing?"


def test_the_pre_strip_gate_description_reaches_neither_the_summary_nor_the_body():
    """Clause 4 (#2241): giving the gate back the channel's link block must not give
    it back to the vault.

    For the description that is nothing but a labelled URL block, the stored summary
    is still the stripped-to-empty body (so the scanner keeps spending its 500-char
    budget on prose — the pins at
    `test_the_scanner_spends_its_500_characters_on_prose_not_the_rule_free_footer` and
    `test_the_clip_budget_reaches_the_prose_once_the_mid_description_block_is_gone`
    stay green), and the rendered entry is still the scorer's `why`, carrying no URL
    and no `Subscribe` line. One normalization, two consumers: the new field is the
    gate's, and `vault_writer` never reads it.
    """
    stored = body_mod.clip_body(body_mod.strip_link_footer(URL_ONLY_DESCRIPTION))
    assert stored == "", "the stored summary gained the link block back"
    for line in URL_ONLY_DESCRIPTION.splitlines():
        assert line not in stored, line

    rendered = vw_mod._entry_body(
        _yt(id="youtube:UClinkfarm:linkonly", summary=stored,
            why="Scores 8/10: covers the local-inference thread"))

    assert rendered == "Scores 8/10: covers the local-inference thread", repr(rendered)
    for mark in ("http", "Subscribe", "vLLM", "channelfolio"):
        assert mark not in rendered, mark


def test_widening_who_gets_asked_publishes_the_stripped_summary_and_never_the_gate_text(
        intel_state, monkeypatch):
    """Clause 3 (#2314): putting a gate-only keep to the model must not publish what the
    strip removed.

    #2314 moves stage 2's *eligibility* test onto `item.stage1_text()`. The published copy
    is a different consumer and stays where #2241 left it: `ScoredItem.summary`, and the
    note rendered from it, are the stripped body. The gate text here is the link block
    `strip_link_footer` returns `""` for, which is the whole reason the field exists. This
    drives the real scoring pass so the assertion is on the object the writer reads, not on
    a hand-built `ScoredItem`: if the widening ever leaks into `_score_prompt` or the
    rebuild, the model or the note starts carrying the link block.

    `grade_source == "model"` is the first assert because it is the premise: without the
    widening this item is never asked, and a test that only checks the published copy would
    pass against the behaviour #2314 is fixing.

    The stored summary is the stripped body `GATE_ONLY_SUMMARY` rather than the `""` that
    `strip_link_footer` returns for this description on its own, and that is #5189: a row with
    no stored body at all is dropped by `stage2_score` before the callable or the writer, so
    an empty one here would reach neither consumer and assert nothing about either. The row
    #2314 was written for had 498 stored characters; the description that empties to nothing —
    a link block and nothing else, so the summary is `""` — is pinned by
    `test_the_pre_strip_gate_description_reaches_neither_the_summary_nor_the_body` above, and
    the row that used to be graded and published on an empty body is pinned by the two ad-block
    nodes in `tests/test_intel_pipeline_scorer.py`.
    """
    monkeypatch.setattr(scoring_mod, "GRADE_STORE", intel_state / "grades.jsonl")
    profile = {"topics": [{"name": "ai-llms", "weight": 0.9, "keywords": ["vllm"]}]}
    assert body_mod.clip_body(body_mod.strip_link_footer(URL_ONLY_DESCRIPTION)) == "", \
        "the fixture stopped being the stripped-to-empty shape"
    assert "vllm" not in GATE_ONLY_SUMMARY.lower(), \
        "the stored body gained the profile keyword, so the keep below is not gate-only"

    prompts: list[str] = []

    def grade(prompt: str) -> str:
        prompts.append(prompt)
        return json.dumps({"relevance": 6,
                           "why": "Scores 6/10: covers the local-inference thread",
                           "projects": [], "category": "ai-llms"})

    raw = FeedItem(id="youtube:UClinkfarm:linkonly", source="youtube",
                   title=LINK_FARM_TITLE,
                   url="https://www.youtube.com/watch?v=linkonly",
                   summary=GATE_ONLY_SUMMARY,
                   discovered_at="2026-10-06T06:00:00+00:00",
                   gate_description=URL_ONLY_DESCRIPTION)

    scored = scoring_mod.run_scoring_pipeline([raw], profile, llm_call=grade)

    assert len(scored) == 1, "stage 1 dropped the item the gate is supposed to keep"
    assert scored[0].grade_source == "model", \
        "the item was never put to the model, so nothing below is under test"

    assert scored[0].summary == GATE_ONLY_SUMMARY, repr(scored[0].summary)
    assert scored[0].gate_description == URL_ONLY_DESCRIPTION, \
        "the gate text has to survive for the day file, just not into `summary`"
    # `_score_prompt` still shows the model the stripped summary (`item.summary[:900]`),
    # so the block it was matched on is not what it is asked to judge.
    assert len(prompts) == 1, prompts
    for line in URL_ONLY_DESCRIPTION.splitlines():
        assert line not in prompts[0], line

    published = _publish(intel_state, scored[0], profile=profile)
    # The body the writer renders is the stored summary, so that sentence is both the proof
    # that something was published and the proof that the published copy is the stripped body
    # rather than the gate text the row was matched on.
    assert GATE_ONLY_SUMMARY in published, f"nothing was published\n{published}"
    # The note carries the item's own `[Link](…)` — one URL, the video's. What must not be
    # there is any line of the block the strip removed, so the assertion is on the lines
    # themselves and not on the substring `http`, which the video link legitimately has.
    for line in URL_ONLY_DESCRIPTION.splitlines():
        assert line not in published, line
    for mark in ("Subscribe", "Patreon", "Business Inquiries", "vLLM", "channelfolio"):
        assert mark not in published, f"the note body gained the block: {mark}"


# ── #2463 — the gate's URL ablation is match-time, so nothing here moves ──────

#: The GitHub body #2463's kept-row fixture, under the same name it has in
#: `tests/test_intel_pipeline_scorer.py`: the interest keyword in the prose, an address in a
#: markdown link. A GitHub summary is the one published shape that legitimately carries URL
#: bytes, which makes it the copy that can prove an ablation stayed at match time.
GITHUB_PROSE_TITLE = "Adds an offline serve harness for the Orin bench"
GITHUB_PROSE_AND_LINK_BODY = (
    "Adds a vllm serve harness so the Orin bench can run the model offline, with the "
    "upstream thread at [openclaw#53940]"
    "(https://github.com/openclaw/openclaw/pull/53940)."
)


def test_gate_url_ablation_moves_the_verdict_and_not_a_single_published_byte():
    """Clause 5 (#2463): the writer half of the pair is visibly untouched.

    #2463 strips `https?://…` and `www…` out of the text the STAGE-1 MATCHER reads — the
    diff adds no line to this file's two modules. Two rulings here could have been moved by
    a change that reached further than that, and both are re-pinned on the #2463 fixtures:
    the stripped-summary short-circuit that returns `summary` verbatim whenever
    `strip_link_footer` changed nothing (the pins at :698 and :878), and #2143's rule that a
    feed description which IS a link block publishes the scorer's `why` instead of the block.
    Then the GitHub body — the one published shape whose bytes legitimately include an
    address — is asserted to publish that address byte for byte, which is the claim the
    clause actually rests on: had the ablation reached the stored or rendered copy, this last
    assert is where it would show.
    """
    assert body_mod.strip_link_footer(URL_ONLY_DESCRIPTION) == "", \
        "the stripped-summary ruling moved"
    assert vw_mod._entry_body(
        _yt(id="youtube:UCtest:addr2463", summary=URL_ONLY_DESCRIPTION,
            why="Scores 7/10: covers the local-inference thread")
    ) == "Scores 7/10: covers the local-inference thread", \
        "a link block started publishing itself instead of `why`"

    gh = ScoredItem(id="github:openclaw/openclaw:issue:55373", source="github",
                    title=GITHUB_PROSE_TITLE,
                    url="https://github.com/openclaw/openclaw/issues/55373",
                    summary=GITHUB_PROSE_AND_LINK_BODY,
                    discovered_at="2026-10-08T06:00:00+00:00", relevance=7,
                    why="Scores 7/10: covers the local-inference thread")

    assert vw_mod._entry_body(gh) == GITHUB_PROSE_AND_LINK_BODY, \
        repr(vw_mod._entry_body(gh))


# ── #2380 — routing on the gate text publishes only the stripped summary ──────
#
# Backlog #2380 made `determine_vault_path`'s YouTube branch score `stage1_text()` so a
# keep whose interest keyword lives only in `gate_description` reaches its topic note
# instead of `knowledge/feeds/youtube-uncategorized.md`. `tests/
# test_intel_pipeline_youtube_dedup.py` pins that routing on the verbatim 2026-10-07
# row; what this file owns is the other half of the same change — that the widened text
# changed the DESTINATION and nothing else. `GATE_ONLY_*` below is the same shape at
# body-test size, not that row's text.

#: The stored, stripped summary shape: prose only, and no whole-word `agent` — the
#: summary says `agents`, and `match_keywords` matches a single-word keyword whole-word.
GATE_ONLY_SUMMARY = ("Engineers are going from typing code to governing agents. The next "
                     "step is a system that turns bug reports into production code.")

#: The same channel text before the strip: the summary's prose, one further sentence
#: carrying the profile keyword, and the link footer `strip_link_footer` exists to take
#: off. Only this wider text matches `DIGEST_PROFILE`.
GATE_ONLY_RAW = GATE_ONLY_SUMMARY + (
    " He covers Factory's eight pillars of agent readiness, and why token leaderboards "
    "are Goodhart's law.\n\n"
    "My Links 🔗\n"
    "👉 More talks: https://ai.engineer\n")


def test_routing_on_the_gate_text_publishes_the_stripped_summary_only(intel_state):
    """Clause 4 (#2380): the entry reaches `DIGEST_FILE` only by the widened route — no
    copy the writer publishes says `agent` — and its body is still the stripped
    `summary`. The sentence that exists solely in the gate text, and the footer the
    strip removes, appear nowhere in the published file."""
    item = _yt(id="youtube:UCtest:gateonly", title="The Software Factory",
               summary=GATE_ONLY_SUMMARY, gate_description=GATE_ONLY_RAW,
               why="Scores 8/10: agents that turn bug reports into production code.")
    assert vw_mod.keyword_match(f"{item.title} {item.summary}".lower(),
                                DIGEST_PROFILE) == []
    assert vw_mod.keyword_match(item.stage1_text().lower(), DIGEST_PROFILE), \
        "the fixture is no longer the gate-only shape this test is about"

    published = _publish(intel_state, item)

    assert (intel_state / "vault" / DIGEST_FILE).exists(), \
        "the gate-text keyword did not route the item to its topic"
    assert not (intel_state / "vault" / "knowledge" / "feeds"
                / "youtube-uncategorized.md").exists(), \
        "the item also reached the file that means 'no topic matched'"
    assert GATE_ONLY_SUMMARY in published
    assert "eight pillars of agent readiness" not in published, \
        "the raw channel description leaked into the published body"
    assert "My Links" not in published and "👉" not in published
    assert "watch?v=gateonly" in published

# --- #2509: the residue a footer leaves once its URL is gone ------------------
# #2453 deleted only the 16 lines `_LINK_PRESENT_RE` matches, so everything a
# channel writes AROUND its links stayed: a `____` rule, `My Links 🔗`, the
# `Sponsored by …` line, a hashtag run, the orphan `   / @aidotengineer` the URL
# drop itself produced. `footer_residue_shape` is the one callable that names
# those by shape; `strip_link_footer` consults it on every return path, and
# `scripts/maintenance/corpus_shape.py` counts through it. The three descriptions
# below are the stored feed rows verbatim from
# `~/lloyd-data/_pipeline/vault-derived/memory/feeds/raw/`, which is why this is a
# guard miss reproduced rather than imagined: all three returned UNCHANGED from
# `strip_link_footer` before this section existed.

DGX_GX10_2026_10_10 = (
    "I took the \u201ccheapest\u201d GB10 box (Asus GX10) and pulled a storage move "
    "that changes what these DGX Spark\u2013style machines are actually worth.\n\n"
    "\u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014\n\n"
    "\u2764\ufe0f SUBSCRIBE TO MY YOUTUBE CHANNEL \U0001f4fa\n\n"
    "\u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014\n\n"
    "\U0001f4f1LET'S CONNECT ON SOCIAL MEDIA\n\n"
    "\u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014\n\n"
    "#dgxspark #nvidia #llm")

AIGRID_2026_10_08 = (
    "Most AI humanizers \"work\" by wrecking your writing: broken sentence "
    "structure, random synonym swaps, and output that reads worse than what you "
    "started with. Super takes a different approach. It turns AI-assisted text "
    "into natural, human-sounding writing while keeping your original meaning, "
    "tone, and quality intact.\n\n"
    "Links From Today's Video:\n\n"
    "Welcome to TheAIGRID \u2014 the place to learn AI for free. I create simple, "
    "practical videos that help beginners, creators, entrepreneurs, and business "
    "owners\u2026")

AI_ENYC_2026_10_08 = (
    "Live from the Sheraton New York Times Square Hotel in New York City, AI "
    "Engineer New York 2026 is an AI conference for engineers and technical "
    "leaders building production AI across banking, hedge funds, fintech, "
    "insurance, and asset management. \n\n"
    "Event: AI Engineer NYC\n"
    "Dates: October 12\u201314, 2026\n"
    "Venue: Sheraton New York Times Square Hotel \n\n"
    "Subscribe for more AI Engineer talks, livestreams, and event coverage:\n"
    "   / @aidotengineer")


def _yt_item(title: str, summary: str, vid: str) -> ScoredItem:
    """A youtube feed item: `source="github"` would put `clean_body` in the path,
    and the clause under test is the youtube write path."""
    return ScoredItem(
        id=f"youtube:{vid}", source="youtube", title=title,
        url=f"https://www.youtube.com/watch?v={vid}", summary=summary,
        discovered_at=datetime.now(timezone.utc).isoformat(), authors=[],
        source_tags=["video"], relevance=6, urgency="morning",
        why="matches the digest interest profile", projects=[],
        category="ai-llms")


@pytest.mark.parametrize("line, shape", [
    # A separator rule run, in both spellings. The spaced em-dash run is the one
    # `_RULE_LINE_RE` could not see at all: `[_=]{5,}` matched only underscores
    # and equals, so a channel that rules with `— — —` had no anchor anywhere.
    ("______________________________________________", "rule"),
    ("\u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014", "rule"),
    ("==============================================", "rule"),
    # A set-off footer label line, in each of the three families the list keys on.
    ("My Links \U0001f517", "footer-label"),
    ("Subscribe for more AI Engineer talks, livestreams, and event coverage:",
     "footer-label"),
    ("Sponsored by Granola, the AI notepad for your meetings.", "footer-label"),
    ("Links From Today's Video:", "footer-section-label"),
    ("MY RELATED VIDEOS:", "footer-section-label"),
    ("\U0001f4f1LET'S CONNECT ON SOCIAL MEDIA", "footer-phrase"),
    ("Want to work with me?", "footer-phrase"),
    # A hashtag-run tail, and the mention line a `#ad` post leaves.
    ("#dgxspark #nvidia #llm", "hashtag-run"),
    ("@granola_so #ad", "tag-mention-line"),
    # The remnant a URL strip produces: the handle with its URL gone.
    ("   / @aidotengineer", "orphan-handle"),
    # What is NOT residue: real prose, a URL-bearing block (the other anchors'
    # business), a description's own section heading, a markdown `---`, and the
    # two-line credit a video description legitimately ends on.
    ("We benchmarked the storage move on three boxes.", None),
    ("\U0001f449 Nate's Library MCP: https://example.com/lib", None),
    ("Key points:", None),
    ("---", None),
    ("Source: Figure (@Figure_robot)", None),
    ("All rights w/ authors: ", None),
])
def test_the_residue_predicate_names_each_shape_by_shape_only(line, shape):
    """Clause 3: one shipped callable, keyed on SHAPE, names every form #2453
    left behind — and says None on the prose and the headings that look like it.

    `Key points:` and `All rights w/ authors:` are the near-misses this had to
    earn: the first is a description's own heading, the second a credit line, and
    both are colon-terminated like `Links From Today's Video:`.
    """
    assert body_mod.footer_residue_shape(line) == shape, line


def test_strip_link_footer_consults_the_predicate_and_the_walk_re_spells_nothing():
    """Clause 3, the second half: `strip_link_footer` is the consumer, so a shape
    added to the table is dropped on the write path in the same edit — and the
    walk itself contains no phrase of its own to drift.

    The `My Links \U0001f517` case is the one #2453 published: nothing in it
    carries a URL, so no anchor above it ever fired.
    """
    import inspect

    body = ("A real paragraph about the model.\n\n"
            "My Links \U0001f517\n\n"
            "Want to work with me?")
    assert body_mod.strip_link_footer(body) == "A real paragraph about the model."
    src = inspect.getsource(body_mod._drop_footer_residue)
    for phrase in ("My Links", "Subscribe", "Sponsored", "Connect", "Shorts",
                   "Links From", "Related Videos", "aidotengineer"):
        assert phrase not in src, (
            f"{phrase!r} is spelled inside the residue walk instead of coming "
            f"from the table: {src}")


@pytest.mark.parametrize("title, vid, summary, kept, dropped", [
    ("The Cheapest 4TB DGX Spark Alternative\u2026 ASUS GX10", "5ycO4GG0YVY",
     DGX_GX10_2026_10_10,
     "pulled a storage move that changes what these DGX Spark\u2013style "
     "machines are actually worth",
     ("SUBSCRIBE", "LET'S CONNECT", "#dgxspark",
      "\u2014 \u2014 \u2014")),
    ("Massive AI News : Gemini 4 Argon", "6lIgfRZaL-o", AIGRID_2026_10_08,
     "It turns AI-assisted text into natural, human-sounding writing while "
     "keeping your original meaning",
     ("Links From Today", "Welcome to TheAIGRID")),
    ("AI Engineer NYC Livestream | Bridgewater, Anthropic", "akEqiXFo3GM",
     AI_ENYC_2026_10_08,
     "Live from the Sheraton New York Times Square Hotel",
     ("Subscribe for more", "@aidotengineer")),
])
def test_the_write_path_drops_the_stored_residue_and_keeps_the_prose(
        title, vid, summary, kept, dropped):
    """Clause 4: the three stored rows that published residue go through the real
    `_entry_body`, and each keeps its own description while losing every shape.

    None of the three may collapse to the `why` fallback: the row is a video
    summary, and `matches the digest interest profile` in its place is the
    #1753-shaped failure this item's own history warns about.
    """
    rendered = vw_mod._entry_body(_yt_item(title, summary, vid))
    assert kept in rendered, rendered
    assert "matches the digest interest profile" not in rendered, rendered
    for d in dropped:
        assert d not in rendered, f"{d!r} survived: {rendered}"


@pytest.mark.parametrize("text", [
    # 'subscribe' mid-sentence in prose the channel actually wrote, and a
    # greeting with real content after it — both of which the closed label list
    # and the greeting anchor can see, and must not eat.
    "We publish every week. Subscribe and you get the Thursday drop, which is "
    "where the good material is.",
    "Welcome to the channel. Today we walk through the new tokenizer and what "
    "it changes about retrieval latency for a small team running its own "
    "model on consumer hardware, which is most of you.",
])
def test_prose_that_merely_mentions_subscribe_or_opens_welcome_to_survives(
        text):
    """Clause 5: byte-for-byte, through the write path. #856's failure mode is a
    classifier that mis-fires and eats the opening paragraph, and 'Welcome to'
    already sits in the anchor table — so it must not become a trip wire.
    """
    assert body_mod.strip_link_footer(text) == text
    item = _yt_item("Tokenizer notes", text, "prose1")
    assert vw_mod._entry_body(item) == text


# --- #2509 clauses 1 and 2: the shipped digest after the backfill -------------
# The nodes above pin clauses 3-5 (the predicate, the write path, prose survival);
# these two pin clauses 1-2 against the digest the pipeline PUBLISHES. They live in
# THIS file because the contract maps the digest-side checks here, next to the body
# code they hold in place. `tests/test_corpus_shape.py` carries clause 6's nodes for
# the instrument, and its last comment points here.
#
# Which vault is read is `board_presence.vault_root()`'s answer — `LLOYD_OBSIDIAN_VAULT`
# when a test sets it, else `~/obsidian` — the resolution every other live-vault reader in
# this suite already goes through. It used to be a hard-coded `Path.home() / "obsidian"`,
# which left these nodes the only digest readers that could not be aimed at a seeded vault.
# That mattered because the shipped file GROWS: the pipeline appends an entry every time it
# publishes, so a check over it can only ever assert properties, and a property no test can
# seed a violation into is a reading nobody has ever seen fail. #2566 made the path
# overridable; `test_each_digest_property_fires_on_a_seeded_vault` is what that buys.
DIGEST_REL = Path("knowledge") / "ai-llms" / "youtube-digest.md"

_DATE_SECTION_RE = re.compile(r"^## (\d{4}-\d{2}-\d{2})\s*$")


def _empty_dated_sections(lines):
    """The `## YYYY-MM-DD` headings that hold no `### ` entry — 1-based line number
    and heading text each.

    This is the shape a whole-entry delete leaves behind when the deleted entry owned
    its section: the heading survives over nothing. #3497 deleted four such entries,
    and the note had never held an empty dated section before that delete (measured
    over the shipped file on 2026-11-01: 0 empty of 319 dated headings before, 0 of
    315 after). A section's extent runs to the next dated heading, or to the end of
    the file for the last one; a heading above the first entry is not a dated section
    and is not this reading's to report.
    """
    marks = [i for i, ln in enumerate(lines) if _DATE_SECTION_RE.match(ln)]
    return [(i + 1, lines[i]) for n, i in enumerate(marks)
            if not any(lines[j].startswith("### ")
                       for j in range(i + 1,
                                      marks[n + 1] if n + 1 < len(marks) else len(lines)))]


def _shipped_digest() -> Path:
    """The published digest, resolved through `board_presence.vault_root()`.

    Asked per call, not frozen at import: an override a caller's `monkeypatch.setenv`
    could not move would let a test aim the node at a seeded vault, see its own seed, and
    read that as checking the shipped file — the exact trap
    `tests/board_presence.py:VAULT_ROOT_ENV`'s comment names.
    """
    import board_presence

    return board_presence.vault_root() / DIGEST_REL


#: The digest as of import — the default, mirroring `board_presence.VAULT_ROOT`. The nodes
#: below call `_shipped_digest()`, which re-answers the override.
SHIPPED_DIGEST = _shipped_digest()

#: The control grep from the item, unchanged: the phrases #2453 left behind, in the
#: spelling the item's own acceptance names. It was 4 on 2026-10-10.
AD_CONTROL_RE = re.compile(r"welcome to|subscribe|links\.outskill|\U0001f449|My Links",
                           re.IGNORECASE)

#: The one line shape exempted from the promo READING (#4905, 2026-12-06): a
#: timestamped programme line. Two digest entries published 2026-12-05 — the AI
#: Engineer Sydney 2026 keynote livestreams — carry the channel's own schedule in
#: their descriptions (`9:00 AM — Welcome to day two`, `9:30 AM — Welcome to AI
#: Engineer Sydney — John Allsopp, Web Directions`), so the file gained `welcome
#: to` matches that are a conference lineup, not the footer #2509 was written
#: against. Exempting the shape keeps every phrase arm firing at full strength on
#: every other line — a promo footer is prose, never a `H:MM AM —` schedule entry
#: — where narrowing the `welcome to` arm itself would blind the check to whole
#: greeting shapes, and where editing the digest would destroy knowledge the
#: pipeline published correctly.
_PROMO_EXEMPT_LINE_RE = re.compile(r"^\s*\d{1,2}:\d{2}\s*[AP]M\b", re.IGNORECASE)

#: The four structural prefixes `scripts/maintenance/corpus_shape.py` has always
#: skipped, imported from the instrument rather than re-typed here so the two
#: scopes cannot drift apart.
spec_cs = importlib.util.spec_from_file_location(
    "corpus_shape_for_digest", REPO_ROOT / "scripts" / "maintenance" / "corpus_shape.py")
cs_mod = importlib.util.module_from_spec(spec_cs)
spec_cs.loader.exec_module(cs_mod)


def _body_lines(lines):
    """The file's entry bodies: everything non-blank that is not one of those four
    structural prefixes. Front matter is included, which is how the instrument
    counts, so an undocumented extra skip cannot make a dirty file read clean."""
    return [(i, l) for i, l in enumerate(lines, 1)
            if l.strip() and not l.startswith(cs_mod.DIGEST_STRUCTURAL_PREFIXES)]

#: What the shipped digest held at the #2509 backfill (vault commit `7e87c931`): 203
#: `### ` entries, and 205 `---` rules — one terminating each entry plus the two that
#: delimit the front matter. Those two figures are a dated observation of one Tuesday's
#: file, not an expectation of this one: the node that ran them as equalities is gone, and
#: an equality against an append-only file is a snapshot with an expiry date —
#: `write_item_to_vault` appends one entry and one rule per published video, so the file
#: measured 218 entries and 220 rules on 2026-10-11 when #2570 was filed, and the pinned
#: 203-entry equality failed on a pipeline that was working. So the entry count is a FLOOR
#: — it only ever goes up, and it going down is
#: precisely the emptied-entry failure clause 2 forbids — and the rule count is a
#: RELATION to it, which is what a delete that swallowed a separator would break.
BACKFILL_ENTRIES = 203


def _front_matter_end(lines):
    """1-based line number of the front matter's closing `---`, 0 when the file has no
    front matter. `write_item_to_vault`'s create path emits exactly two of those rules
    and they are the only ones that are not some entry's terminator."""
    if lines and lines[0].strip() == "---":
        return next((i for i, l in enumerate(lines[1:], 2) if l.strip() == "---"), 0)
    return 0


def _digest_structure(lines):
    """The four readings #2509 clause 2 pins, over any digest's lines.

    Returns `(entries, entry_rules, orphaned_headings, link_bodies)`: how many `### `
    headings the file holds; how many `---` rules sit outside its front matter, which
    the writer emits exactly one per entry; the headings with no non-blank
    `**Source:**` line in the three lines after them — an entry a delete emptied; and
    the body lines carrying a URL again, scoped to bodies the way the instrument
    counts so the writer's own `[Link](https://…)` line is not a hit.
    """
    fm_end = _front_matter_end(lines)
    headings = [i for i, l in enumerate(lines, 1) if l.startswith("### ")]
    entry_rules = sum(1 for i, l in enumerate(lines, 1)
                      if i > fm_end and l.strip() == "---")
    orphans = [i for i in headings
               if not any(n.strip().startswith("**Source:**")
                          for n in lines[i:i + 3] if n.strip())]
    link_bodies = [(i, l) for i, l in _body_lines(lines)
                   if body_mod._LINK_PRESENT_RE.search(l)]
    return len(headings), entry_rules, orphans, link_bodies


def _assert_digest_properties_clean(lines, where):
    """The three properties #2509 clauses 1 and 2 hold of ANY digest, asserted in one
    place so every reader of the shipped file runs the same three guards.

    `where` names the file in the failure message, because the same asserts now run
    against a seeded fixture as against the shipped copy and a bare `hits == []` cannot
    tell a reader which digest is dirty.

    #2566 moved them here when it deleted the file's absolute structural counts (the
    203-entry and 205-rule equalities #2509 shipped, since a growing file cannot equal a
    number) and needed to show that the deletion cost nothing: all three of these fire on
    a seeded violation in `test_each_digest_property_fires_on_a_seeded_vault`, and none of
    them reads the file's size.
    """
    hits = [(i, l) for i, l in enumerate(lines, 1)
            if AD_CONTROL_RE.search(l) and not _PROMO_EXEMPT_LINE_RE.search(l)]
    assert hits == [], f"{where}: promo residue still published: {hits}"
    _entries, _rules, orphans, linky = _digest_structure(lines)
    assert orphans == [], f"{where}: entries emptied of their Source line: {orphans}"
    assert linky == [], f"{where}: a body line carries a URL again: {linky}"


def test_the_shipped_digest_carries_no_channel_promo_residue():
    """#2509 clause 1: the named residue is gone from the published digest, and
    each repaired body is the channel's own description alone.

    `grep -c -iE 'welcome to|subscribe|links.outskill|\U0001f449|My Links'` on this
    file was 4 on 2026-10-10 (the `My Links \U0001f517` line, `Welcome to TheAIGRID —`,
    `Subscribe for more AI Engineer talks…`, `\u2764\ufe0f SUBSCRIBE TO MY YOUTUBE CHANNEL
    \U0001f4fa`); it was 0 on every run from the #2453 backfill until 2026-12-05, when two
    keynote-programme lines the channels publish in their own descriptions (`9:00 AM —
    Welcome to day two`, `9:30 AM — Welcome to AI Engineer Sydney — John Allsopp, Web
    Directions`) put the bare `welcome to` arm back onto a schedule — the shape
    `_PROMO_EXEMPT_LINE_RE` now exempts, per its comment; and that grep count
    is a dated observation of the dirty file, not a figure this node asserts. What it
    asserts is `_assert_digest_properties_clean` — the residue reading beside the two
    structural ones — and then the two repaired bodies, named by the text that must be ALL
    they hold: the GEMINI 4 entry, whose real description was stranded six lines under the
    CodeRabbit sponsor copy, and the ASTRA 6.1 entry, whose Anthropic paragraph sat
    under `Sponsored by Granola` and `@granola_so #ad`. Both headings still exist in the
    shipped file, which is what makes this node about content and not about size.
    """
    digest = _shipped_digest()
    assert digest.is_file(), digest
    lines = digest.read_text(errors="replace").splitlines()
    _assert_digest_properties_clean(lines, "shipped digest")

    text = "\n".join(lines)
    for heading, body in [
        ("### GEMINI 4 is nuts...",
         "Google looks ready for a comeback with Gemini 4 Argon"),
        ("### ASTRA 6.1 too dangerous to be released...",
         "Anthropic\u2019s reported $42 billion net loss"),
    ]:
        at = text.index(heading)
        entry = text[at:at + 1600]
        assert body in entry, heading
        assert not AD_CONTROL_RE.search(entry), (
            f"{heading!r} still carries promo copy in its own entry")


def test_the_backfill_left_every_entry_populated_and_link_free():
    """#2509 clause 2: a delete that empties an entry is the same failure as the
    residue, so the structure the backfill had to preserve is pinned as a relation and
    three properties — never as this file's size.

    Two readings come from `_digest_structure`: the entry count against the FLOOR it stood
    at on the backfill date, and each entry's one terminating `---` rule. The other two
    properties, the orphaned-heading and body-URL readings, are asserted by
    `_assert_digest_properties_clean`, the same call the promo node makes and the same call
    `test_each_digest_property_fires_on_a_seeded_vault` shows failing on a seeded fixture.
    `test_the_digest_structure_readings_fire_on_an_emptied_entry_and_survive_growth` pins
    the readings again over a digest written through the real writer. What this node can
    assert of the shipped file, given that it grows one entry per published video:
    the entry count has not fallen below the 203 it held at the vault commit named beside
    `BACKFILL_ENTRIES` (going down is the only direction an entry can be lost, so a floor
    is the whole of what a count can say here); every entry is still terminated by exactly
    one `---` rule outside the front matter; every heading still has its non-blank
    `**Source:**` line within three lines; and `_LINK_PRESENT_RE` — the predicate that
    found the 16 URL-bearing lines #2453 deleted — is still 0 over the bodies. That last
    figure holds BODY-SCOPED only: measured 2026-10-11, over the whole file every entry's
    own `[Link](https://…)` line matched the predicate and two video TITLES matched it too,
    so the whole-file figure moves with the entry count — which is the reason the check is
    body-scoped (the triage recorded the scope; the item's whole-file wording was
    unsatisfiable).

    #3497 adds `_empty_dated_sections`, because deleting a whole entry can strand its
    `## <date>` heading over nothing and none of the readings above can see that: they all key
    on `### ` headings, and an orphaned heading is one that lost its
    `**Source:**` line, not a section that lost its only entry. Measured over the shipped file
    on 2026-11-01, that shape was 0 of 319 dated headings before the delete and 0 of 315 after
    it — the four entries #3497 removed each owned a section, so the heading had to go with
    them.
    """
    lines = _shipped_digest().read_text(errors="replace").splitlines()
    entries, entry_rules = _digest_structure(lines)[:2]

    assert entries >= BACKFILL_ENTRIES, (
        f"the digest holds {entries} entries, below the {BACKFILL_ENTRIES} it had at "
        f"the #2509 backfill: an entry, or a whole day of them, has gone missing")
    assert entry_rules == entries, (
        f"{entries} entries but {entry_rules} `---` rules outside the front matter: "
        f"the writer terminates every entry with exactly one")

    assert _empty_dated_sections(lines) == [], (
        "a dated section holds no entry: the shape left behind when an entry that owned "
        "its `## <date>` section is deleted without the heading")

    _assert_digest_properties_clean(lines, "shipped digest")

    # The reading above has to be able to fail, and nothing in the file's normal life
    # can produce the shape: the writer only appends, so an empty dated section arrives
    # only through a hand delete. Seeded as exactly what #3497's delete could have left —
    # a heading immediately above another heading, which is the shape of a section whose
    # only entry went, stealing no entry from the section before it. Seeded into the
    # shipped lines rather than a fixture, because the property is about this note's
    # section structure and no writer path reaches it.
    seeded = list(lines)
    at = next(i for i, ln in enumerate(seeded) if _DATE_SECTION_RE.match(ln))
    seeded.insert(at, "## 2099-01-01")
    seeded.insert(at + 1, "")
    assert _empty_dated_sections(seeded) == [(at + 1, "## 2099-01-01")], (
        _empty_dated_sections(seeded))


def test_the_digest_structure_readings_fire_on_an_emptied_entry_and_survive_growth(
        intel_state):
    """#2570: each of the four readings must be able to fail, and must not fail on
    the growth that fired the old equality.

    The digest here is the real artifact: three items published through
    `write_item_to_vault` with the profile that routes a YouTube item to
    `knowledge/ai-llms/youtube-digest.md`, so the bytes the structural readings run
    over are the ones the writer appends in production, not a shape this test
    invented. Then each failure clause 2 forbids is introduced and has to be seen: a
    body deleted together with its `**Source:**` line, a URL back in a body line, a
    separator rule deleted while its heading stands. Finally a fourth entry is
    published — the case the pinned 203-entry equality broke on, and the one that must read
    clean, because a green test that only describes one Tuesday is not a guard.
    """
    digest = intel_state / "vault" / DIGEST_FILE
    _publish(intel_state,
             _yt_item("An agent that keeps its own scratch pad",
                      "An agent held a block reference across turns and reused it on "
                      "the next request, which is what the memory layer needed.",
                      "str1"),
             _yt_item("Retrieval on a one-GPU budget",
                      "A small team running its own model can still index a full corpus "
                      "for an agent by keeping the vector leg on the same card.",
                      "str2"),
             _yt_item("Nightly evals that keep their baseline",
                      "A baseline that moves under the runner cannot show an agent "
                      "regression, so the nightly run froze its commit and reported.",
                      "str3"))
    assert digest.is_file(), digest
    lines = digest.read_text(errors="replace").splitlines()

    assert _digest_structure(lines) == (3, 3, [], []), (
        "a freshly published three-entry digest did not read clean")

    # An emptied entry: the entry's prose AND its Source line gone, heading and rule
    # standing. This is the #2509 failure mode, and it is the orphan reading that sees
    # it — no count moves at all. Every heading in that file is orphaned, so the
    # reading has to name all three, at the positions they hold once the lines above
    # them have been deleted.
    no_source = [l for l in lines if not l.startswith("**Source:**")]
    stranded = [i for i, l in enumerate(no_source, 1) if l.startswith("### ")]
    assert len(stranded) == 3, stranded
    assert _digest_structure(no_source)[2] == stranded, (
        "a digest with every Source line deleted read as having no orphaned entries")

    # A URL back in a body line, which is #2453's residue. Body-scoped, so the answer
    # is the one injected line: the `[Link](https://…)` line each entry also carries
    # must not be what makes a clean file read dirty.
    url_back = [l.replace("reused it on the next", "reused it, see https://example.com/x")
                for l in lines]
    fired = _digest_structure(url_back)[3]
    assert len(fired) == 1 and "example.com" in fired[0][1], (
        f"the URL reading is not body-scoped: {fired}")

    # A separator rule that went missing while its heading stands: the entry count
    # alone cannot see a delete that takes an entry and its rule together, so the
    # pairing is what does — and here it is 3 headings over 2 rules.
    last_rule = max(i for i, l in enumerate(lines) if l.strip() == "---")
    assert _digest_structure(lines[:last_rule] + lines[last_rule + 1:]) == (3, 2, [], [])

    # And growth: publishing one more entry moves both readings by one, which is the
    # case the pinned 203-entry equality could not express and #2570 exists because of.
    assert vw_mod.write_item_to_vault(
        _yt_item("A fourth digest lands the same way",
                 "A fourth agent digest published through the same writer, which is the "
                 "growth a floor tolerates and an equality misreads as damage.",
                 "str4"), DIGEST_PROFILE) is True
    assert _digest_structure(digest.read_text(errors="replace").splitlines()) == (4, 4, [], [])


# ── #2566: the shipped-digest nodes read an overridable vault, and assert only
#          properties of it ─────────────────────────────────────────────────────────
#
# The two nodes above read the digest the pipeline PUBLISHES, and that file grows one
# entry per published video. #2509 nevertheless pinned two of its readings as
# equalities, so the file reddened an unrelated diff the first time the pipeline
# published after the item was filed — measured on 2026-10-11, when the shipped digest
# held 218 entries and 220 rules against the pinned 203 and 205. #2570 turned the pair
# into a floor and a relation. #2566 is the other half of the same defect class: the
# path was hard-coded to this machine's home directory, so a property asserted over the
# shipped file could never be shown to fire, and the file it fires on is one a test is
# not allowed to write. With `LLOYD_OBSIDIAN_VAULT` honoured, the seed below IS a
# published digest and the readings are the live ones.

#: An assert that compares one of the digest readings with a NUMBER. The two nodes may
#: compare two readings with each other (`entry_rules == entries`) and may compare a
#: reading with the dated floor beside it (`entries >= BACKFILL_ENTRIES`); what neither
#: may do is name a figure the growing file is expected to equal. The guard targets the
#: ASSERT SHAPE rather than the digits 203/205, because the digits are a true statement
#: about the file on the day they were measured and only the assert is a claim about
#: every day after it.
ABSOLUTE_COUNT_ASSERT_RE = re.compile(
    r"assert\s+\w*(entries|entry_rules|headings|rules|orphans|linky|hits)\b[^=\n]*==\s*\d")


def _seeded_digest_vault(intel_state, monkeypatch) -> Path:
    """Aim both shipped-digest nodes at the fixture vault `intel_state` already
    redirects the writer into, and return the digest path they now read.

    One assertion does the real work here: if `_shipped_digest()` did not move, the
    nodes called below would read the LIVE vault while this node believed it was
    reporting on its own seed — a green run that tested nothing, which is the failure
    mode `tests/board_presence.py:VAULT_ROOT_ENV` exists to prevent.
    """
    import board_presence

    vault = intel_state / "vault"
    monkeypatch.setenv(board_presence.VAULT_ROOT_ENV, str(vault))
    seeded = _shipped_digest()
    assert seeded == vault / DIGEST_REL, (
        "`LLOYD_OBSIDIAN_VAULT` did not move `_shipped_digest()`: the nodes would read "
        "the live vault and report on it as the seed")
    assert seeded == vault / DIGEST_FILE, (
        "the seeded file and the node's digest are not the same path, so the writer's "
        "bytes are not the bytes the nodes read")
    return seeded


def test_the_shipped_digest_path_resolves_through_the_shared_vault_root(monkeypatch):
    """#2566 clause 2: the digest path is `tests/board_presence.vault_root()`'s answer,
    not a hard-coded `Path.home() / "obsidian"`.

    Both branches are pinned, because the defect was the missing one: an override that
    the helper honours and this file ignores leaves a test seeding a vault it never
    reads. `_shipped_digest()` re-asks per call and the module-level `SHIPPED_DIGEST`
    freezes the import-time answer — the same split
    `board_presence.VAULT_ROOT` documents for itself.
    """
    import board_presence

    assert SHIPPED_DIGEST == board_presence.vault_root() / DIGEST_REL, (
        "`SHIPPED_DIGEST` was not built from `vault_root()`")
    assert DIGEST_REL == Path(DIGEST_FILE), (
        "the fixture's digest and the nodes' digest are different files")

    monkeypatch.delenv(board_presence.VAULT_ROOT_ENV, raising=False)
    assert _shipped_digest() == Path.home() / "obsidian" / DIGEST_REL

    monkeypatch.setenv(board_presence.VAULT_ROOT_ENV, str(Path.home() / "other-vault"))
    assert _shipped_digest() == Path.home() / "other-vault" / DIGEST_REL, (
        "the override did not move the path the digest nodes read")


def test_neither_shipped_digest_node_asserts_an_absolute_count():
    """#2566 clause 3: no reading of the growing file is compared with a number.

    The item's own check was `grep -nE '== *(203|205)\\b'`, which is a search for one
    Tuesday's two figures; it goes green again the moment somebody re-pins the file to
    tomorrow's counts. This targets the assert shape instead, so re-pinning to the
    current entry count is caught too, and it bites on the exact two lines it replaced.
    """
    import inspect

    src = "\n".join(
        inspect.getsource(f) for f in (
            test_the_shipped_digest_carries_no_channel_promo_residue,
            test_the_backfill_left_every_entry_populated_and_link_free))
    assert not ABSOLUTE_COUNT_ASSERT_RE.search(src), (
        "a shipped-digest node compares a structural reading with a literal count")
    assert ABSOLUTE_COUNT_ASSERT_RE.search("assert entries == " + "203"), (
        "the guard no longer catches the equality it was written for")
    assert ABSOLUTE_COUNT_ASSERT_RE.search("assert entry_rules == " + "205"), (
        "the guard no longer catches the rule-count equality")
    assert not ABSOLUTE_COUNT_ASSERT_RE.search(
        "assert entry_rules == entries"), "a relation between two readings is allowed"


def test_each_digest_property_fires_on_a_digest_seeded_with_that_violation(
        intel_state, monkeypatch):
    """#2566 clause 4: dropping the two count asserts dropped no guard.

    The vault is the one `intel_state` redirects the writer into, published through
    `write_item_to_vault` and then read back by the two real nodes, which are called
    directly here — so what fails is the node, on bytes the pipeline writes, not a
    helper this file invented. Three entries come out clean; then each property is
    violated on its own and its owner has to name it.

    `BACKFILL_ENTRIES` is patched to the seed's size for node 2's calls. That is the one
    reading the seed cannot satisfy honestly (the shipped file stood at 203 entries at
    the backfill, this one at three) and the patch is what forces node 2's failure to
    come from the violated property instead of from the file being small.
    """
    digest = _seeded_digest_vault(intel_state, monkeypatch)
    _publish(intel_state,
             _yt_item("An agent that keeps its own scratch pad",
                      "An agent held a block reference across turns and reused it on "
                      "the next request, which is what the memory layer needed.",
                      "seed1"),
             _yt_item("Retrieval on a one-GPU budget",
                      "A small team running its own model can still index a full corpus "
                      "for an agent by keeping the vector leg on the same card.",
                      "seed2"),
             _yt_item("Nightly evals that keep their baseline",
                      "A baseline that moves under the runner cannot show an agent "
                      "regression, so the nightly run froze its commit and reported.",
                      "seed3"))
    assert digest.is_file(), digest
    clean = digest.read_text(errors="replace").splitlines()
    assert _digest_structure(clean)[:2] == (3, 3), (
        "the seeded digest did not publish as three terminated entries")
    _assert_digest_properties_clean(clean, "seed")
    monkeypatch.setattr(sys.modules[__name__], "BACKFILL_ENTRIES", 3)

    # A promo-residue line, which is #2453's own failure and clause 1's reading. The
    # node that owns it must report it before it reaches anything else.
    promo = [l for l in clean]
    promo.insert(len(promo) - 1, "Subscribe for more AI Engineer talks")
    digest.write_text("\n".join(promo))
    with pytest.raises(AssertionError, match="promo residue"):
        test_the_shipped_digest_carries_no_channel_promo_residue()

    # An entry emptied of its Source line, which is clause 2's orphan reading: no count
    # of anything in the file moves, so only the property can see it.
    no_source = [l for l in clean if not l.startswith("**Source:**")]
    assert _digest_structure(no_source)[2], "deleting the Source lines orphaned nothing"
    digest.write_text("\n".join(no_source))
    with pytest.raises(AssertionError, match="emptied of their Source line"):
        test_the_backfill_left_every_entry_populated_and_link_free()

    # A URL back in a body line, which is the 16 lines #2453 deleted. The writer's own
    # `[Link](https://…)` line is structural and does not count, so the injected line has
    # to be the hit — which is what makes this reading body-scoped rather than whole-file.
    url_back = [l.replace("froze its commit and reported",
                          "froze its commit, https://example.com/the-baseline")
                for l in clean]
    assert url_back != clean, "the seed stopped carrying the line this violates"
    digest.write_text("\n".join(url_back))
    with pytest.raises(AssertionError, match="carries a URL"):
        test_the_backfill_left_every_entry_populated_and_link_free()


#: The three entries the #2143/#2224 docstrings and this file's comments cite as the
#: corpus that walked through the shape rules: the CodeRabbit-sponsored GEMINI 4 entry,
#: the Nate's-Library UTM link under the OpenAI DevDay question, and the bare-email
#: OpenAI-safety entry. Each is named by heading and by the day section it was published
#: into, which is what a line number was supposed to buy and did not: `f7d4bfaf` deleted
#: the LINES and six pointers into them stayed in prose worded as though they resolved,
#: because the file they point into is versioned in another repository where no check of
#: ours can ever see the delete. Headings survive an append-only file's edits, and this
#: node is what makes the anchor as trustworthy as the number it replaced.
DIGEST_ANCHOR_HEADINGS = (
    "### GEMINI 4 is nuts...",
    "### Should You Pay $100 A Month For OpenAI's Dots When Meta's Muse Has A Free Version?",
    "### OpenAI's employee's WARNING",
)

#: The day sections those entries were published into (2026-10-01, -03 and -04). A new
#: section is appended each time the pipeline publishes and none is ever removed, so a
#: dated section cannot rot the way a line offset does.
DIGEST_ANCHOR_SECTIONS = ("## 2026-10-01", "## 2026-10-03", "## 2026-10-04")


def test_the_digest_anchors_the_corpus_citations_use_still_resolve():
    """#2566 clause 1's other half: a date-and-heading anchor is only an improvement
    on a line number if something checks it still lands.

    Read through `_shipped_digest()`, so this holds against a seeded vault as it does
    against the live one, and it asserts only that each anchor EXISTS — never where,
    which is the claim that went stale in the first place. The three headings are the
    same entries #2509 clause 1 repaired, so the shipped-content node above already
    depends on two of them surviving; this node is what stops the third from drifting.
    """
    text = _shipped_digest().read_text(errors="replace")
    for heading in DIGEST_ANCHOR_HEADINGS:
        assert f"\n{heading}\n" in text, f"a docstring cites {heading!r}, which is gone"
    for section in DIGEST_ANCHOR_SECTIONS:
        assert f"\n{section}\n" in text, f"a docstring cites {section!r}, which is gone"


def _digest_region_source() -> str:
    """This file's own source from the #2509 header to the end, for the node that
    reads its own narration.

    Everything above that header narrates the body contract, not the shipped digest, so
    the region boundary is what keeps the dated-figure rule from reaching prose that was
    never about the file's size.
    """
    text = Path(__file__).read_text(encoding="utf-8")
    return text[text.index("# --- #2509 clauses 1 and 2:"):]


def test_the_digest_narration_dates_the_figures_it_reports():
    """#2566 clause 5: the sentences that used to state the file's size as an
    expectation state it as a measurement of a dated file instead.

    The digits themselves are harmless and stay — 203 entries really was the count at
    the #2509 backfill, and 4 really was the residue grep on 2026-10-10. What rots is a
    figure without a date beside it, because the next reader takes it for a current
    expectation and the next automod gate spends a review on the difference. So the two
    figure-sets in this region are pinned to their provenance, and no sentence in it is
    allowed to state a structural count in the present tense.
    """
    src = _digest_region_source()
    assert "on 2026-10-11" in src, (
        "the 218/220 measurement lost the date it was taken on, so it reads as an "
        "expectation again")
    assert "7e87c931" in src, (
        "the 203/205 figures lost the vault commit they were measured at")
    assert "on 2026-10-10" in src, "the residue grep lost the date it scored 4 on"
    present_tense = re.findall(
        r"(?:holds|has|contains|carries)\s+(?:\d{3})\s*(?:entries|rules|`###`|headings)",
        src)
    assert not present_tense, f"an undated present-tense count is back: {present_tense}"


# ── #2737 clause 1: a tag run OPENING a description is residue too ───────────
#
# #2509 gave the writer a residue classifier and a backwards tail walk over it, and
# stopped there. `footer_residue_shape` reports `hashtag-run` for the first line of
# the row below and the walk never asked about it, because that line is not at the
# tail: `X0_GDOkLKzQ` (2026-10-11) went into
# `knowledge/ai-llms/youtube-digest.md` opening on 48 characters of
# `#ai #ainews #aitools #aivideo #agi #singularity`, and `strip_link_footer` at this
# round's base commit returned the stored text BYTE-FOR-BYTE — 481 characters in, 481
# out, no change reported. Position was doing predicate work. The counter-case is in
# the same corpus: the robotics row `e1mRQLsi47A` carries the identical shape at the
# TAIL of its description and the shipped code has always dropped it (#2509 clause 2,
# vault commit `fcaed066`).
#
# The row's bytes are committed at `tests/fixtures/intel_tag_run_witness_2737.jsonl`,
# so every assertion below runs on every gate round; the day file under the data root
# is a cross-check when the box has it, never the thing a skip is keyed on (#2637).

#: The fixture, its row id, and the 48-character tag line its `summary` opens on.
X0_ROW_FIXTURE = "intel_tag_run_witness_2737.jsonl"
X0_ROW_ID = "youtube:UCIgnGlGkVRhd4qNFcEwLL4A:X0_GDOkLKzQ"
X0_ROW_TAGS = "#ai #ainews #aitools #aivideo #agi #singularity "

#: The fixture's own shape: one line, 3,334 bytes, and the digest of those bytes,
#: measured 2026-10-15 with `wc -l -c` and `sha256sum` over `tests/fixtures/`.
X0_ROW_SHAPE = (1, 3334,
                "66077853ee9628808c25833c9187e2a7fb8cd6c4a535a20dedc8f2e9ea9728ca")

#: sha256 of `strip_link_footer(stored summary)` AFTER the fix: 431 characters, the
#: 48-char tag line plus the blank that set it off taken off the front. Before the fix
#: the same call returned the 481-character input, whose digest begins
#: `ee5c7c6cfdbb7bb3` — that pair is the premise's measurement.
X0_ROW_STRIPPED_SHA = \
    "6ef9604426e1f276a89df79c0dc49e7f959e65f6c8a3a6eb4e55cc302950fc70"


def test_the_stored_row_opens_on_a_tag_run_the_writer_itself_calls_residue():
    """The premise, before any claim about the fix: the shipped classifier names the
    line the shipped walk never asked about.

    This is the node that turns the rest of this section into over-reach the moment
    `footer_residue_shape` stops calling a leading tag run residue — a strip the
    predicate never asked for is the bug #1924 is about, not a fix — so the predicate
    is pinned here, beside the strip that consumes it.
    """
    assert body_mod.footer_residue_shape(X0_ROW_TAGS) == "hashtag-run"
    assert "hashtag-run" in body_mod._FOOTER_RESIDUE_SELF_CONTAINED


def test_the_stored_row_opening_on_a_tag_run_is_stripped_to_its_first_real_line():
    """#2737 clause 1: over the stored row, `strip_link_footer` reports a change and
    the body it returns opens on `00:00 AI news intro`, non-empty.

    The fixture's stored length is asserted first, because the digests are only
    evidence about the stored row while the bytes are the stored row. Then the two
    facts the clause names, plus the never-empty one its parenthesis asks for:
    `clip_body` is the next call in the scanner's chain
    (`scanners/youtube_scanner.py:408`), so an empty return here is a scorer `why`
    three frames later, and the guard #1900 put on the tail walk is what the leading
    walk inherits from it.
    """
    import hashlib

    row = _fixture_witness_row(X0_ROW_FIXTURE, X0_ROW_ID)
    assert row is not None, f"{X0_ROW_FIXTURE} is unreadable"
    raw = row["summary"]
    assert raw.startswith(X0_ROW_TAGS), "the stored summary no longer opens on tags"
    assert len(raw) == 481, len(raw)

    stripped = body_mod.strip_link_footer(raw)

    assert stripped != raw, "the leading tag run survived the strip (#2737 clause 1)"
    assert stripped.splitlines()[0] == "00:00 AI news intro", stripped.splitlines()[0]
    assert stripped.strip(), "a strip must never empty a body into the scorer's `why`"
    assert hashlib.sha256(stripped.encode("utf-8")).hexdigest() == X0_ROW_STRIPPED_SHA
    assert body_mod.clip_body(stripped).splitlines()[0] == "00:00 AI news intro"
    # 50 characters: the 48-char tag line plus the blank that set it off.
    assert len(raw) - len(stripped) == 50, (len(raw), len(stripped))


def test_the_witness_fixture_is_still_its_bytes_and_the_strip_reaches_nothing_else():
    """The committed fixture is still the exact line the day file holds, and the
    leading rule reaches NOTHING else: each #2143/#2224 whitespace witness strips to
    the digest its own bytes produced at this round's base commit.

    Both halves are one property from two sides — a change that moves a stored witness
    moved the write path further than the clause asked. The digests on the right were
    measured by running `strip_link_footer` over each fixture's `summary` at `9356625c`,
    the commit the round opened from; equality with a figure taken from the code BEFORE
    the change is what #2143 clause 3 demands (a URL-free body comes back exactly as the
    pre-#2143 function returned it), and the leading walk sits inside the same choke
    point that rule was built to protect.
    """
    import hashlib

    base_digests = {
        ("intel_cta_witness_2143.jsonl",
         "youtube:UC0C-17n9iuUQPylguM1d-lQ:lnB4Zckx_34"):
            "8cbd9961542f0ddac5eede931b7af6e2d1378cfd82c98835d60331e6b29f70b7",
        ("intel_sponsor_witness_2143.jsonl",
         "youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:Sy1Fjf-H-Qg"):
            "4c12b762330446674ae2a92632e1347020f5edbc8e7bc3163c804a7e7817eb51",
        ("intel_bare_domain_witness_2224.jsonl",
         "youtube:UC6QNjBn6KMq5-pe3OE11zZg:3cjnyL0_fMI"):
            "fa1df12adfdf15a7884527f4b3da9a965c1b73524ecbd9d37749cec1a8513b57",
        ("intel_bare_email_witness_2224.jsonl",
         "youtube:UCqcbQf6yw5KzRoDDcZ_wBSw:9CGsq3A590Q"):
            "da530303555a6fb4f1755b14f59a2124c7b1af0d1788459f05556b7664d3561d",
    }
    for (name, want_id), sha in base_digests.items():
        obj = _fixture_witness_row(name, want_id)
        assert obj is not None, f"the committed witness {name} is unreadable"
        out = body_mod.strip_link_footer(obj["summary"])
        assert hashlib.sha256(out.encode("utf-8")).hexdigest() == sha, (
            f"{name}: the leading drop moved a strip result, so it reached past a "
            "self-contained shape into a witness body")

    fixture_path = REPO_ROOT / "tests" / "fixtures" / X0_ROW_FIXTURE
    raw_line = fixture_path.read_bytes()
    assert (raw_line.count(b"\n"), len(raw_line),
            hashlib.sha256(raw_line).hexdigest()) == X0_ROW_SHAPE, (
        "the committed row is no longer the bytes the clause was measured over")
    day = _RAW_FEEDS_DIR / "2026-10-11.jsonl"
    if day.exists():
        stored = next((l for l in day.read_text(encoding="utf-8").splitlines()
                       if X0_ROW_ID in l), None)
        assert stored is not None, (
            f"`{X0_ROW_ID}` is gone from `feeds/raw/2026-10-11.jsonl`, so the "
            "fixture is no longer verified by its source")
        assert (stored + "\n").encode("utf-8") == raw_line, (
            "the fixture and the day file disagree")


def test_the_leading_drop_leaves_prose_and_mid_body_tag_runs_byte_identical():
    """#2737 clause 2: a description whose first non-empty line is prose, and one whose
    tag run sits mid-body, come back exactly as they went in.

    The mid-body case is the counter-case to the whole fix. A tag run inside a body is
    that body's own text — #2509 clause 3's `#nvidia` line moved to the middle — and the
    instrument counts it too, which is the point of the pair: the writer drops what
    OPENS a description, the instrument reports what is already published, and neither
    one touches a tag in prose.
    """
    prose_first = ("A new paper shows up: agents that self-improve.\n\n"
                   "It reports 30% better recall on the retrieval split.")
    mid_body = ("A new paper shows up: agents that self-improve.\n\n"
                + X0_ROW_TAGS + "\n\nThe result holds on three benchmarks.")
    assert body_mod.strip_link_footer(prose_first) == prose_first
    kept = body_mod.strip_link_footer(mid_body)
    assert kept == mid_body, "a tag run MID-BODY is the paragraph's own text"
    assert X0_ROW_TAGS in kept
    assert body_mod.footer_residue_shape(X0_ROW_TAGS.strip()) == "hashtag-run"


def test_the_leading_drop_fires_only_for_the_self_contained_shapes():
    """#2737 clause 2, the half that keeps the fix small: only `hashtag-run`,
    `tag-mention-line` and `orphan-handle` may open a description and go.

    A weak shape — a rule, a footer label — is allowed to OPEN a body: that is #2509
    clause 4's abstention for a tail, moved to the front. A single `#1 AI news intro` is
    not a tag run either, because `_HASHTAG_RUN_RE` needs two tokens and every token a
    tag, and a spaced `# Heading` cannot match it. And a body that is ONLY tags keeps
    its tags: the never-empty guard makes the strip abstain rather than return "" to a
    writer that would then route the item to the scorer as footer (#1900) — the same
    reason the vault backfill leaves one published tag line where it is.
    """
    weak_rule = "______\n\n" + X0_ROW_TAGS + "\n\nProse body."
    assert body_mod.strip_link_footer(weak_rule).splitlines()[0] == "______", (
        "a leading rule is section furniture, not a residue drop")
    numbered = "#1 AI news intro\n\nThe week in models, in twelve minutes."
    assert body_mod.strip_link_footer(numbered) == numbered
    heading = "# Heading line\n\nProse body."
    assert body_mod.strip_link_footer(heading) == heading
    prose_after_blanks = "\n\nReal prose after blanks."
    assert body_mod.strip_link_footer(prose_after_blanks) == prose_after_blanks

    tags_only = "#ai #ainews #aitools"
    assert body_mod.strip_link_footer(tags_only) == tags_only, (
        "tags-only text must keep its tags and let the writer abstain (#1900)")

    handle_first = "@chennel\n\n" + X0_ROW_TAGS + "\n\nProse body."
    assert body_mod.strip_link_footer(handle_first).splitlines()[0] == "Prose body."
    tag_then_tags = "#airesearch\n\n" + X0_ROW_TAGS + "\n\nProse body."
    assert body_mod.strip_link_footer(tag_then_tags).splitlines()[0] == "Prose body."
    assert sorted(body_mod._FOOTER_RESIDUE_SELF_CONTAINED) == [
        "hashtag-run", "orphan-handle", "tag-mention-line"]


def test_the_leading_walk_returns_the_same_list_object_when_it_drops_nothing():
    """#2737 clause 2, the seam the whitespace property rests on: with nothing to drop at
    the front, `_drop_leading_residue` returns the SAME list object, which is how
    `strip_link_footer` hands back the caller's own `unchanged` string instead of a
    re-join (#2143 clause 3).

    `is`, not `==`. A copy that compares equal satisfies every byte test above and still
    takes the `unchanged` path away from an abstention, and the trailing newline a
    `splitlines()` re-join loses is the artifact that made #2143 write this file's
    whitespace witnesses at all.
    """
    lines = ["Real prose.", "", "More prose."]
    assert body_mod._drop_leading_residue(lines) is lines
    out = body_mod._drop_leading_residue(["", "", X0_ROW_TAGS, "", "Real prose."])
    assert out is not lines
    assert out == ["Real prose."]
    assert body_mod._drop_leading_residue(["", ""]) == ["", ""]


def test_no_shipped_digest_body_carries_a_tag_run_line():
    """#2737 clause 5: the published residue is gone from both digests, read the way
    the instrument reads it, and the repair moved no structural line.

    The two files named in the item are the ones that published anyway: over the live
    vault on 2026-10-15 the shipped sweep returned `total_flagged: 0` while
    `knowledge/ai-llms/youtube-digest.md` held 7 lines and `knowledge/robotics/youtube-digest.md`
    held 1 that `footer_residue_shape` calls residue and `digest_structural_line` does not
    call structure — measured counts, 3333 and 1273 lines, on that date. The backfill deleted
    exactly those 8 lines plus the blank that set each run off, so per file `^### ` and
    `^---$` are unchanged, which is what the relation below asserts instead of a literal:
    `rules == headings + 2` (the two front-matter fences) held before the repair and has to
    hold after it, and #2566 clause 3 forbids re-pinning either file to a count.

    It is asserted through the writer's predicate rather than a grep because the whole bug
    was a grep-shaped skip: a node that spelled its own `^#[a-zA-Z]` pattern would pass on a
    file the instrument still cannot see. The seeded half is what keeps this from being a
    green that nothing could turn red.

    #3497 (ruling settled 2026-10-27) is why the assert below carries no date bound. Seven
    published entries came out of the ai-llms note: four whose whole body was promo labels,
    deleted heading to terminating rule together with the `## <date>` section each owned, and
    three that had the label pair appended below a real sentence, reduced to that sentence.
    Measured over the shipped file on 2026-11-01, before and after that delete: 12 promo-heading
    lines to 0, 366 `### ` headings to 362, 368 `---` rules to 364. Both counts move with every
    publish, so the node keeps asserting the relation `rules == headings + 2` and never the
    figures themselves — #2566 clause 3 is what that is for.
    """
    import board_presence

    vault = board_presence.vault_root()
    digests = ["knowledge/ai-llms/youtube-digest.md",
               "knowledge/robotics/youtube-digest.md"]

    def residue_lines(lines):
        """The instrument's own reading: front matter is not a body, a structural
        line is not a body, and a body line the writer names residue is (#2509's
        shape of the question, #2737's shape of the skip). The front-matter walk
        mirrors `corpus_shape.promo_residue_sweep` line for line — a reading that
        disagreed with the sweep about where a digest begins would make this node
        green over a file the instrument still alerts on."""
        out = []
        in_front_matter = bool(lines) and lines[0].strip() == "---"
        for i, ln in enumerate(lines, 1):
            text = ln.strip()
            if in_front_matter:
                if i > 1 and text == "---":
                    in_front_matter = False
                continue
            if not text or body_mod.digest_structural_line(text):
                continue
            shape = body_mod.footer_residue_shape(text)
            if shape is not None:
                out.append((i, text, shape))
        return out

    for rel in digests:
        path = vault / rel
        assert path.is_file(), path
        lines = path.read_text(errors="replace").splitlines()
        # #3497 executed #3121's settled ruling — the seven published promo-label
        # residues came OUT of the note — so nothing is excused by a date any more
        # and any reported line fails here, whenever it was published.
        #
        # What the bound used to be, so its removal is a reading and not a loss:
        # #3121 made this predicate able to see `🛒 Gear Links 🛒` at all, which is
        # why `== []` had held for years over a note carrying 12 promo-heading lines
        # under 7 entries dated 2026-10-07 to 2026-10-21. Rather than fail the
        # published history it newly exposed, the node excused everything under a
        # dated section at or below 2026-10-21, and a companion assert required that
        # excuse to be NON-EMPTY on this file so the guard could not quietly become a
        # no-op. Both halves went together: an escape hatch with nothing behind it is
        # the same untested green in the other direction, and the vault half of that
        # pair is why this round and the vault delete cannot land as two changes —
        # `_shipped_digest()` reads the live note, so a bound removed before the note
        # is clean fails on the residues, and a note cleaned before the bound is
        # removed fails on the now-empty-excuse assert.
        reported = residue_lines(lines)
        assert reported == [], reported
        headings = sum(1 for ln in lines if ln.startswith("### "))
        rules = sum(1 for ln in lines if ln.strip() == "---")
        assert rules == headings + 2, (rel, headings, rules)

        # Two shapes are seeded, not one. The hashtag run is #2737's original seed;
        # the promo label is the shape #3121 made visible and #3497 deleted out of the
        # note, and with the date bound gone it is the seed that shows the guard is
        # still a guard — over a clean file, a node whose only seed is a shape the
        # clean file never carried could not tell a working assert from `assert True`.
        # Both are asked of the robotics file too, which is why neither is scoped to
        # `rel == str(DIGEST_REL)`.
        for seed, shape in [("#ai #aitools", "hashtag-run"),
                            ("🛒 Gear Links 🛒", "promo-heading")]:
            seeded = list(lines)
            at = next(i for i, ln in enumerate(seeded) if ln.startswith("### ")) + 4
            seeded.insert(at, seed)
            fired_before = residue_lines(lines)
            # Compared on (line text, shape) and not on line number, because the
            # inserted line shifts every number below it by one.
            fired_new = [(t, s) for _, t, s in residue_lines(seeded)
                         if (t, s) not in {(t, s) for _, t, s in fired_before}]
            assert fired_new == [(seed, shape)], (rel, seed, fired_new)


# ---------------------------------------------------------------------------
# #3121 — the footer that IS the whole body
#
# `youtube_scanner.py:408` stores `clip_body(strip_link_footer(raw_description))`,
# so what the writer re-strips is the scanner's already-stripped output. For the
# 2026-10-21 row below the strip emptied the description down to its two promo
# labels, the writer's `stripped == summary` path handed those labels back
# verbatim without ever consulting `ends_a_sentence`, and the digest published a
# 34-char "digest" of a video we have nothing to say about. Three published
# shapes came out of a scan of all 288 `### ` entries of
# `knowledge/ai-llms/youtube-digest.md` on 2026-10-21 (body = the lines between
# `**Source:**` and `[Link]`): the label pair as the whole body (2026-10-07,
# 2026-10-21), one label as the whole body (2026-10-14, 2026-10-16), and a real
# sentence with the pair appended below it (2026-10-15 twice, 2026-10-17). The
# instrument was blind to all of them: `footer_residue_shape` answered None for
# both labels, because `_FOOTER_SECTION_LABEL_RE` demands a trailing colon and
# `_FOOTER_LABEL_RE` demands wording the emoji-flanked heading does not have.
#
# One closed-list shape is the whole fix on the classifier side, and #2509's own
# docstring asks for exactly that pairing — one shape added there is "counted by
# the instrument and dropped by the writer in the same edit". The fixture is the
# recorded row rather than an invented description, because every one of these
# shapes was first noticed in a published note.
# ---------------------------------------------------------------------------

#: The recorded `gate_description` of the scored 2026-10-21 row for
#: youtube.com/watch?v=8FEm8mMzeLE ("It Begins... Local AI and the Cloud Start
#: Sharing"), copied byte for byte out of
#: `~/lloyd-data/_pipeline/vault-derived/memory/feeds/intel-2026-10-21.jsonl` on
#: 2026-10-21: 1,856 characters over 45 lines, the channel's own sentence first
#: and every link block under it.
AZISK_DESCRIPTION = "\n".join([
    'I let AI read my medical records and search the web, with one rule: my private information stays on my Mac.',
    '🔹 Perplexity Hybrid Compute - https://www.perplexity.ai/hub/products/hybrid-compute',
    '',
    '🛒 Gear Links 🛒',
    '',
    '🪛🪛Highly rated precision driver kit: https://amzn.to/4fkMVfg',
    '💻☕ Favorite 15" display with magnet: https://amzn.to/3zD1DhQ',
    '🎧⚡ Great 40Gbps T4 enclosure: https://amzn.to/3JNwBGW',
    '🛠️🚀 My nvme ssd: https://amzn.to/3YLEySo',
    '📦🎮 My gear: https://www.amazon.com/shop/alexziskind',
    '',
    '🎥 Related Videos 🎥',
    '',
    '🧱🖥️ Mac Studio Cluster - https://youtu.be/25xVqvL5j4g',
    '🧳🧰 Mini PC portable setup - https://youtu.be/4RYmsrarOSw',
    '🍎💻 Dev setup on Mac - https://youtu.be/KiKUN4i1SeU',
    '💸🧠 Cheap mini runs a 70B LLM 🤯 - https://youtu.be/xyKEQjUzfAk',
    '🧪🔥 RAM torture test on Mac - https://youtu.be/l3zIwPgan7M',
    '🍏⚡ FREE Local LLMs on Apple Silicon | FAST! - https://youtu.be/bp2eev21Qfo',
    '🧠📉 REALITY vs Apple’s Memory Claims | vs RTX4090m - https://youtu.be/fdvzQAWXU7A',
    '🧬🐍 Set up Conda - https://youtu.be/2Acht_5_HTo',
    '⚡💥 Thunderbolt 5 BREAKS Apple’s Upcharge - https://youtu.be/nHqrvxcRc7o',
    '🧠🚀 INSANE Machine Learning on Neural Engine - https://youtu.be/Y2FOUg_jo7k',
    '🧱🖥️ Mac Mini Cluster - https://youtu.be/GBR6pHZ68Ho',
    '',
    '* 🛠️ Developer productivity Playlist - https://www.youtube.com/playlist?list=PLPwbI_iIX3aQCRdFGM7j4TY_7STfv2aXX',
    '🔗 AI for Coding Playlist: 📚 - https://www.youtube.com/playlist?list=PLPwbI_iIX3aSlUmRtYPfbQHt4n0YaX0qw',
    '',
    '',
    'My Silicon Exchange site prompt: https://gist.github.com/alexziskind1/fe55f03892f3fe1d6d8cf6065c631bb8',
    '',
    '— — — — — — — — — ',
    '',
    '❤️ SUBSCRIBE TO MY YOUTUBE CHANNEL 📺',
    'Click here to subscribe: https://www.youtube.com/@AZisk?sub_confirmation=1',
    '',
    '— — — — — — — — —',
    '',
    'Join this channel to get access to perks:',
    'https://www.youtube.com/channel/UCajiMK_CY9icRhLepS8_3ug/join',
    '',
    '— — — — — — — — —',
    '📱 ALEX on X: https://x.com/digitalix',
    '',
    '#macstudio     #macbook    #perplexity'
])

#: What the strip leaves: the two promo labels with nothing under either. This is
#: also the string stored as that row's `summary` and the whole published body.
PROMO_LABEL_PAIR = "🛒 Gear Links 🛒\n\n🎥 Related Videos 🎥"

#: The 18-char single-label body, published twice (2026-10-14, 2026-10-16).
RELATED_LABEL_ONLY = "🎥 Related Videos 🎥"

#: A published tail case (2026-10-15 x2, 2026-10-17): real prose, 136 chars, with
#: the label pair appended under it. From the live digest, `DGX Spark DELL GB10
#: Unboxing` and its siblings.
DGX_TAIL_BODY = ("I wired eight DGX Sparks into a 1TB \u201cVRAM\u201d cluster, because "
                 "NVIDIA wouldn\u2019t show how to go past two.\n\n" + PROMO_LABEL_PAIR)

#: Real channel copy, 137 chars, URL-free, published verbatim (`The Cheapest 4TB
#: DGX Spark Alternative…`). The case clause 4 must not eat.
REAL_CHANNEL_COPY = ("I took the \u201ccheapest\u201d GB10 box (Asus GX10) and pulled a "
                     "storage move that changes what these DGX Spark\u2013style machines "
                     "are actually worth.")

#: The scored row's own `summary` — the scanner's stored output, which is what
#: the writer receives.
AZISK_STORED_SUMMARY = PROMO_LABEL_PAIR

#: The one name the closed list gives this heading style.
PROMO_HEADING_SHAPE = "promo-heading"


def test_the_recorded_row_strips_to_footer_residue_and_no_sentence():
    """The mechanism, measured rather than recited, on the two artifacts this row
    actually produced — the 1,856-char `gate_description` and the 34-char `summary`
    the scanner stored for it.

    The STORED row is the one the title names: its `summary` is the label pair, a
    fixed point of the strip (`strip_link_footer` returns it byte-identical, because
    the strip will not empty a body — #1900), and the closed list calls that body
    footer and nothing else. It is what the writer receives, why its
    `stripped == summary` path saw nothing to act on, and why a whole-body predicate
    has to sit beside the shape.

    The DESCRIPTION half of this node said the opposite before #4558, and said it as
    a rule: the channel's opening sentence sits welded above a link line, so
    `_drop_url_blocks` took the block *including* that line and left "footer and
    nothing else". Clause 1 of #4558 rules that outcome wrong — "the cleaner stops
    deleting the description's prose while keeping its footer" — so the claim is now
    the other way round and stronger: the sentence survives, and every residue line
    the strip could name goes with the footer. That is the same claim #4558's own
    node makes over the 2026-11-25 row, the same channel's next published entry.
    """
    assert len(AZISK_DESCRIPTION) == 1856, "the fixture stopped being the recorded row"
    stripped_desc = body_mod.strip_link_footer(AZISK_DESCRIPTION)
    assert "http" not in stripped_desc, "a link block survived the strip"
    assert stripped_desc == AZISK_DESCRIPTION.splitlines()[0], (
        f"#4558 clause 1: the strip must keep the channel's sentence and lose the "
        f"footer, and it returned {stripped_desc!r}")
    assert body_mod.footer_residue_lines(stripped_desc) == [], (
        f"a residue line survived under a body that had a sentence: "
        f"{body_mod.footer_residue_lines(stripped_desc)}")
    assert body_mod.footer_only(stripped_desc) is False, (
        "a body holding the channel's own sentence is not footer-only")
    assert body_mod.footer_only(AZISK_DESCRIPTION) is False, (
        "the description as published carries a sentence, so naming the shape "
        "must not read the whole recorded row as footer — only its remainder")
    assert len(AZISK_STORED_SUMMARY) == 34, "the stored summary is not the body"
    assert body_mod.footer_only(AZISK_STORED_SUMMARY) is True, (
        "the recorded row's stored body stopped reading as footer and no sentence")
    assert body_mod.strip_link_footer(AZISK_STORED_SUMMARY) == AZISK_STORED_SUMMARY


def test_the_emoji_promo_heading_is_named_residue_by_the_one_predicate():
    """Clause 2. Both labels answer to one closed-list shape, so the instrument
    that counts residue in a published digest and the stripper that removes it
    cannot disagree about what residue is — the #2737 false green was exactly a
    section the counter called clean."""
    for line, label in ((PROMO_LABEL_PAIR.split("\n\n")[0], "gear links"),
                        (RELATED_LABEL_ONLY, "related videos")):
        shape = body_mod.footer_residue_shape(line)
        assert shape is not None, f"the instrument still calls the {label} label clean"
        assert shape == PROMO_HEADING_SHAPE, (
            f"the {label} label is classified {shape!r}, not {PROMO_HEADING_SHAPE!r} — "
            "the closed list would then hold two entries for one heading style")
    # The instrument's own return shape is (1-based line, shape name), so the
    # pair's two lines are 1 and 3 with the blank between them skipped.
    assert body_mod.footer_residue_lines(PROMO_LABEL_PAIR) == [
        (1, PROMO_HEADING_SHAPE), (3, PROMO_HEADING_SHAPE)], (
        "the instrument does not report both lines of the published 34-char body")
    assert body_mod.footer_residue_lines(RELATED_LABEL_ONLY) == [
        (1, PROMO_HEADING_SHAPE)]


def test_a_label_only_body_is_no_body_and_the_write_run_skips_the_item(intel_state,
                                                                       capsys):
    """Clause 1. Two promo labels are not a digest, and the item goes through the
    skip counter #1509 already prints — no second skip path, and no edit of the
    note that already carries the section (#1269 clause 1, append-only). The run
    is driven for real because the contract names the line it prints, not just
    the predicate behind it."""
    item = _yt(summary=AZISK_STORED_SUMMARY,
               title="It Begins... Local AI and the Cloud Start Sharing")
    assert vw_mod.lacks_body(item) is True, "a body of two promo labels is still a body"
    # `None`, not the empty string: `_entry_body` returns None here and that is
    # the marker the skip reads. An empty string means something else in this
    # module — a body that duplicates its own title — and is still published.
    assert vw_mod._entry_body(item) is None
    assert vw_mod.write_item_to_vault(item, DIGEST_PROFILE) is False

    import json
    row = {"id": "youtube:AZisk:8FEm8mMzeLE",
           "title": "It Begins... Local AI and the Cloud Start Sharing",
           "url": "https://www.youtube.com/watch?v=8FEm8mMzeLE",
           "source": "youtube", "category": "youtube",
           "summary": AZISK_STORED_SUMMARY,
           "why": "The title suggests a hybrid AI architecture involving local models.",
           "relevance": 6, "urgency": 0, "projects": [], "authors": [],
           "published": "", "discovered_at": "2026-10-21T10:40:00",
           "gate_description": AZISK_DESCRIPTION, "grade_source": "llm",
           "source_tags": []}
    scored = intel_state / "feeds" / "intel-2026-10-21.jsonl"
    scored.parent.mkdir(parents=True, exist_ok=True)
    scored.write_text(json.dumps(row) + "\n", encoding="utf-8")
    capsys.readouterr()
    assert vw_mod.write_all_to_vault("2026-10-21") == 0, "the label pair was published"
    out = capsys.readouterr().out
    assert "skipped (no body): 1" in out, out
    assert "It Begins" not in out
    published = [f.read_text() for f in
                 (intel_state / "vault" / "knowledge").rglob("*.md")]
    assert not any("It Begins" in text for text in published), (
        "the run printed the skip and appended the section anyway")


def test_a_body_that_has_prose_keeps_it_and_loses_the_labels():
    """Clause 3. The same shape has to come off the end of a body that does have
    something to say — 2026-10-15 twice and 2026-10-17 published the pair under a
    real sentence — and stripping must never trade a sentence for tidiness."""
    assert len(DGX_TAIL_BODY) == 136, "the tail fixture stopped being the published body"
    assert body_mod.strip_link_footer(DGX_TAIL_BODY) == DGX_TAIL_BODY.split("\n\n")[0]
    # A label pair that is the *whole* body is the one case the strip will not
    # act on, and it will not because emptying a body is never the answer (#1900).
    assert body_mod.strip_link_footer(PROMO_LABEL_PAIR) == PROMO_LABEL_PAIR
    assert body_mod.strip_link_footer(RELATED_LABEL_ONLY) == RELATED_LABEL_ONLY
    # And the recorded row IS a body that has prose: since #4558 clause 1 the strip
    # returns its channel sentence and drops every label with the footer, so this
    # clause's own rule — never trade a sentence for tidiness — now applies to the
    # description too, and the row is published rather than refused. Before #4558 this
    # assert read the other way, because the strip had deleted the sentence.
    azisk_body = body_mod.strip_link_footer(AZISK_DESCRIPTION)
    assert azisk_body == AZISK_DESCRIPTION.splitlines()[0], (
        f"the recorded row lost its sentence again: {azisk_body!r}")
    assert vw_mod.lacks_body(_yt(summary=azisk_body)) is False, (
        "a body holding the channel's sentence is not a body the writer refuses")


def test_real_channel_copy_is_still_published_verbatim(tmp_path, intel_state):
    """Clause 4. The equality path that handed the labels back is the same path
    that publishes 108–501 chars of channel copy unchanged (#1269 clause 2 —
    pasted source text is not ours to rewrite), so it stays, and the skip has to
    fire on the label shape alone."""
    assert len(REAL_CHANNEL_COPY) == 137
    assert body_mod.strip_link_footer(REAL_CHANNEL_COPY) == REAL_CHANNEL_COPY
    item = _yt(summary=REAL_CHANNEL_COPY, title="The Cheapest 4TB DGX Spark Alternative")
    assert vw_mod.lacks_body(item) is False
    assert REAL_CHANNEL_COPY in vw_mod._entry_body(item)
    assert REAL_CHANNEL_COPY in _publish(tmp_path, item)
    # Copy that merely mentions a video, or ends without punctuation, is not
    # residue: the shape is a heading with no sentence in it, not the word
    # "video" and not a missing full stop.
    assert not vw_mod.lacks_body(_yt(summary="Watch the full walkthrough"))
    assert body_mod.footer_residue_shape("Watch the full walkthrough") is None
    assert body_mod.footer_residue_shape("Related Videos:") == "footer-section-label", (
        "the colon form must keep the shape that already owned it")


# ── #3259: one `## <date>` heading per digest, per day ────────────────────────
#
# Every entry used to arrive carrying its own date heading, because `write_item_to_vault`
# built `f"## {today}\n\n### …"` as ONE string and appended the whole thing, and
# `write_all_to_vault` calls it once per item. `knowledge/ai-llms/youtube-digest.md` grew to
# 313 dated headings over 68 distinct dates — 47 of those dates carrying more than one, 16 on
# 2026-10-10 — and `knowledge/feeds/youtube-uncategorized.md` to 2,598 over 85 dates.
#
# The cost is not tidiness, it is a false negative in every reader that takes one heading as
# that day's output. The 2026-10-24 intelligence-pipeline run verified its own writes by
# reading `## 2026-10-24`, found ONE entry, and reported "5 of 6 writes missing". All six had
# landed. One heading per date per file is what makes reading a digest section mean the day.
#
# What the writer does now: the entry is appended into that day's section, and the section is
# opened only when the file holds no heading for that day yet. One node per acceptance
# clause, in clause order.


def _date_headings(text: str) -> list:
    """The dated headings in a digest, in the order they stand.

    `_DATE_SECTION_RE` applied per line — the same pattern the digest's own section reader
    uses, so this node and that reader cannot disagree about what a dated heading is. A bare
    `^## ` count would include an entry body's own `## Type of change`, and a substring count
    of `## 2026-10-24` would match inside a heading it is not asking about.
    """
    return [m.group(1) for line in text.splitlines()
            if (m := _DATE_SECTION_RE.match(line))]


def _today_utc() -> str:
    """The day the writer stamps, from the same clock call the writer makes.

    `write_item_to_vault` derives the heading from `datetime.utcnow()` and no argument moves
    it: `write_all_to_vault(date_str)`'s date picks which `intel-<date>.jsonl` to READ, not
    which heading to write (that mis-dating is a separate defect, recorded on #3259 and out
    of these clauses). So a node that needs a particular day moves the clock — `_freeze_the_clock`.
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _freeze_the_clock(monkeypatch, day: str) -> str:
    """Park the writer's `utcnow()` on `day` (`YYYY-MM-DD`, 09:00) and hand the day back.

    A fresh subclass per call rather than a mutable module-level constant, so the freeze ends
    with the node instead of leaking its day into the next one's heading. Two days of writes
    in one digest cannot be produced any other way, and hand-writing the older section would
    put a shape this file invented under the readings instead of the bytes the writer emits.
    """
    class Frozen(datetime):
        @classmethod
        def utcnow(cls):
            return datetime.strptime(day, "%Y-%m-%d").replace(hour=9)

    monkeypatch.setattr(vw_mod, "datetime", Frozen)
    return day


def test_a_second_entry_the_same_day_shares_the_day_s_one_heading(intel_state):
    """Clause 1: two items, one UTC day, ONE `## <date>` heading — and both entries.

    The same two calls produced two `## <today>` sections before #3259, which is the shape
    that made the 2026-10-24 run report five of six writes missing when it read the day's
    first heading and saw one entry under it.
    """
    digest = intel_state / "vault" / DIGEST_FILE

    _publish(intel_state,
             _yt_item("An agent that holds its scratch pad across turns",
                      "An agent kept a block reference across turns and reused it on the "
                      "next request, which is what the memory layer needed.", "share1"),
             _yt_item("An agent retrieval stack on a one-GPU budget",
                      "A team running its own model indexed a full corpus for an agent with "
                      "the vector leg kept on the same card.", "share2"))

    text = digest.read_text(encoding="utf-8")
    assert _date_headings(text) == [_today_utc()], (
        f"two entries on one day did not leave exactly one dated heading: "
        f"{_date_headings(text)}")
    assert _digest_structure(text.splitlines())[:2] == (2, 2), (
        "the merged entries did not each keep their own `### ` block and terminating `---`")
    assert text.index("scratch pad across turns") < text.index("one-GPU budget"), (
        "merging into the day's section reordered the entries")


def test_a_digest_already_doubling_the_day_gains_no_third_heading_and_loses_no_entry(
        intel_state):
    """Clauses 1 and 3, on the shipped shape: the file arrives holding TWO `## <day>`
    headings for today, one entry each — the exact residue of the old write path, 47 dates'
    worth of it in the shipped digest — and a merge write adds an entry without adding a
    heading and without touching the entries that were already there.

    The two pre-existing headings are left standing on purpose: collapsing what a day
    already holds is the backfill ruling #3259 explicitly does not make, and this node would
    pass on a merge that quietly rewrote history if it asserted `== 1` here.
    """
    day = _today_utc()
    digest = intel_state / "vault" / DIGEST_FILE
    digest.parent.mkdir(parents=True, exist_ok=True)

    def _legacy_entry(n: int) -> str:
        return (f"### Legacy agent digest {n}\n\n"
                "**Source:** youtube | **Relevance:** 6/10\n\n"
                "An agent entry seeded to reproduce the duplicate-heading shape the writer "
                f"used to leave, number {n}.\n\n"
                f"[Link](https://www.youtube.com/watch?v=legacy{n})\n\n---\n\n")

    seeded = ("---\nsegment: knowledge\ntype: notes\n---\n\n# Ai-Llms Updates\n\n"
              f"## {day}\n\n" + _legacy_entry(1)
              + f"## {day}\n\n" + _legacy_entry(2))
    digest.write_text(seeded, encoding="utf-8")

    assert vw_mod.write_item_to_vault(
        _yt_item("An agent entry published into the doubled day",
                 "An agent entry published after the merge landed, into a file whose day "
                 "already carried two headings for it.", "merge3"),
        DIGEST_PROFILE) is True

    text = digest.read_text(encoding="utf-8")
    assert _date_headings(text).count(day) == 2, (
        f"a merge into a legacy day either added a heading or silently collapsed one: "
        f"{_date_headings(text)}")
    assert text.startswith(seeded), (
        "the merge rewrote the bytes that were already in the file")
    assert _digest_structure(text.splitlines())[:2] == (3, 3), (
        "three entries and three terminating rules is the whole of what a merge must keep")
    assert text.index("digest 1") < text.index("digest 2") < text.index("published into"), (
        "an appended entry took a position ahead of the ones already published")


def test_the_first_entry_of_a_new_day_opens_exactly_one_section(intel_state, monkeypatch):
    """Clause 2, first half: suppressing a duplicate heading must not suppress the section.

    One item published on 2026-10-20, two on 2026-10-21: the file ends up with two dated
    headings — one per day, in the order the days came — and three entries. A merge keyed too
    loosely (any heading, not this day's) would leave the 21st's two items under the 20th,
    which is the mis-dating failure #2566 already cost this pipeline a backfill.
    """
    digest = intel_state / "vault" / DIGEST_FILE

    _freeze_the_clock(monkeypatch, "2026-10-20")
    _publish(intel_state, _yt_item(
        "An agent published on the twentieth",
        "An agent entry published on the first of the two days this node writes across.",
        "day20a"))
    _freeze_the_clock(monkeypatch, "2026-10-21")
    _publish(intel_state,
             _yt_item("An agent published on the twenty-first",
                      "An agent entry published on the second day, opening a new section.",
                      "day21a"),
             _yt_item("Another agent published on the twenty-first",
                      "A second agent entry on the same second day, merging into the "
                      "section the first one opened.", "day21b"))

    text = digest.read_text(encoding="utf-8")
    assert _date_headings(text) == ["2026-10-20", "2026-10-21"], (
        f"one heading per day is the whole of clause 2: {_date_headings(text)}")
    assert _digest_structure(text.splitlines())[:2] == (3, 3)


def test_a_brand_new_digest_is_created_with_front_matter_one_h1_and_one_section(
        intel_state):
    """Clause 2, second half: the create path still creates. A first-ever entry has no
    section to merge into, so the file it produces has front matter, exactly one H1, and
    exactly one dated heading — the bytes the old code appended for that first item.
    """
    digest = intel_state / "vault" / DIGEST_FILE

    _publish(intel_state, _yt_item(
        "An agent digest created from nothing",
        "An agent entry that is the first thing ever written to this digest file.",
        "create1"))

    lines = digest.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "---", "the created file has no front matter to open it"
    fm_end = _front_matter_end(lines)
    assert fm_end > 0, "the front matter never closes, so every reading below is off"
    h1 = [line for line in lines if re.match(r"^# ", line)]
    assert h1 == ["# Ai-Llms Updates"], f"exactly one H1: {h1}"
    assert _date_headings("\n".join(lines)) == [_today_utc()]
    assert _digest_structure(lines)[:2] == (1, 1)


def test_entries_published_over_two_days_keep_their_own_headings_and_rules(
        intel_state, monkeypatch):
    """Clause 4: the merge touches the date heading and nothing else.

    Three items spread over two days: `### ` headings == `---` rules == 3 == the item count,
    and `_digest_structure` reports no orphaned heading and no URL-bearing body — the four
    readings #2509 pins, which the merge must move by exactly one per item and no more. If
    the entry block had kept its `---` while losing its heading, or opened a heading without
    its rule, this is the node that says so.
    """
    digest = intel_state / "vault" / DIGEST_FILE

    _freeze_the_clock(monkeypatch, "2026-10-19")
    _publish(intel_state, _yt_item(
        "An agent eval that keeps its baseline",
        "An agent baseline that moved under the runner could not show a regression, so the "
        "nightly run pinned its commit and reported.", "two1"))
    _freeze_the_clock(monkeypatch, "2026-10-20")
    _publish(intel_state,
             _yt_item("An agent memory layer with one writer",
                      "An agent memory layer written by one process at a time keeps the "
                      "index and the prose from disagreeing.", "two2"),
             _yt_item("An agent tool router on a small model",
                      "An agent router that hands each call to a small local model by shape "
                      "keeps the big model out of the loop.", "two3"))

    lines = digest.read_text(encoding="utf-8").splitlines()
    entries, rules, orphans, link_bodies = _digest_structure(lines)
    assert (entries, rules) == (3, 3), (
        f"three published items must leave three `### ` blocks and three rules: "
        f"{entries} headings, {rules} rules")
    assert orphans == [], f"an entry lost its `**Source:**` line: {orphans}"
    assert link_bodies == [], f"a body line carries a URL again: {link_bodies}"
    assert _date_headings("\n".join(lines)) == ["2026-10-19", "2026-10-20"]


def test_a_merge_write_over_a_copy_of_the_shipped_digest_loses_no_entry(intel_state):
    """Clause 3: the merge runs against a copy of the shipped digest, and the shipped
    entries come out of it once each, in the same relative order.

    Two readings, because clause 3 has both halves in it. First the count: `grep -c '^### '`
    over the copy moves by exactly the entries the run writes — one — and a merge write that
    the writer REFUSES (the same item again, refused by `url_exists_in_file`) leaves it equal
    before and after, byte for byte, which is the "does not duplicate an already-present
    entry" half. Second the headings: a day that had none gains one, a day that had one keeps
    one, so `max(before, 1)` is the only heading count a merge may leave. This node reads the
    published file rather than a fixture, and writes only the copy.
    """
    shipped = _shipped_digest()
    assert shipped.is_file(), shipped
    copy = intel_state / "vault" / DIGEST_FILE
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_bytes(shipped.read_bytes())

    day = _today_utc()
    before = copy.read_text(encoding="utf-8")
    headings_before = _date_headings(before).count(day)

    probe = _yt_item(
        "An agent merge probe written against the shipped digest",
        "An agent entry written into a copy of the published digest to prove the merge loses "
        "no entry, whose URL no run has ever published.", "mergeprobe1")

    assert vw_mod.write_item_to_vault(probe, DIGEST_PROFILE) is True
    after = copy.read_text(encoding="utf-8")

    def _entry_lines(text: str) -> list:
        return [line for line in text.splitlines() if line.startswith("### ")]

    assert _entry_lines(after) == _entry_lines(before) + [f"### {probe.title}"], (
        "a shipped entry vanished, moved, or was duplicated by the merge")
    assert after.count(f"### {probe.title}") == 1
    assert _date_headings(after).count(day) == max(headings_before, 1), (
        f"today's heading count moved {headings_before} -> "
        f"{_date_headings(after).count(day)}: a merge adds an entry, never a heading")

    assert vw_mod.write_item_to_vault(probe, DIGEST_PROFILE) is False, (
        "re-writing the same URL was not refused")
    assert copy.read_text(encoding="utf-8") == after, (
        "a refused merge write still changed the file — the entry would be duplicated")


@pytest.mark.parametrize("route", ["batch", "direct"],
                         ids=["write_all_to_vault", "write_item_to_vault"])
def test_both_public_write_routes_yield_one_dated_heading_per_day(intel_state,
                                                                  monkeypatch, route):
    """Clause 5: the batch route and the direct route are two doors to one file, and each
    used to open a section per item.

    The same two items, the same day, either way. `write_all_to_vault` is the process
    boundary the autonomy worker actually takes: it re-reads `intel-<day>.jsonl` from disk,
    runs the floor, the call cap and the written-state dedup, then calls the per-item writer
    once per survivor — so a heading fix that only worked on the direct call would ship the
    bug down the route that runs unattended.
    """
    day = _today_utc()
    items = [
        _yt_item("An agent entry through the batch route",
                 "An agent entry reaching the digest through write_all_to_vault and the "
                 "day file on disk.", "route1"),
        _yt_item("An agent entry through the direct route",
                 "An agent entry reaching the digest through a direct write_item_to_vault "
                 "call, with no batch filter in front of it.", "route2"),
    ]

    if route == "batch":
        (intel_state / "feeds" / f"intel-{day}.jsonl").write_text(
            "\n".join(i.to_json() for i in items) + "\n", encoding="utf-8")
        monkeypatch.setattr(vw_mod, "load_profile", lambda: DIGEST_PROFILE)
        assert vw_mod.write_all_to_vault(day) == 2
    else:
        _publish(intel_state, *items)

    text = (intel_state / "vault" / DIGEST_FILE).read_text(encoding="utf-8")
    assert _date_headings(text) == [day], (
        f"the {route} route opened one heading per item: {_date_headings(text)}")
    assert _digest_structure(text.splitlines())[:2] == (2, 2)


def test_an_entry_is_never_filed_under_another_day_s_heading(intel_state):
    """The one case a plain append gets wrong, and the only reason the merge returns an
    offset instead of a boolean.

    Entries are appended, so a day's section is normally the file's tail and merging is an
    append. It stops being the tail the moment the digest is not monotonic — a heading
    collapsed by hand, a section re-sorted, the backfill ruling #3259 leaves open — and then
    "the last `## <today>` section" sits in the MIDDLE of the file. Appending there would
    publish today's entry under `## 2026-12-31`, which is the mis-dating #2566 already cost
    this pipeline a backfill: a worse defect than the duplicate heading the merge exists to
    suppress. So the entry goes inside today's section, and the later section is untouched.
    """
    day = _today_utc()
    digest = intel_state / "vault" / DIGEST_FILE
    digest.parent.mkdir(parents=True, exist_ok=True)

    def _entry(title: str, vid: str) -> str:
        return (f"### {title}\n\n**Source:** youtube | **Relevance:** 6/10\n\n"
                f"An agent entry standing under its own day heading, {vid}.\n\n"
                f"[Link](https://www.youtube.com/watch?v={vid})\n\n---\n\n")

    digest.write_text(
        "---\nsegment: knowledge\ntype: notes\n---\n\n# Ai-Llms Updates\n\n"
        "## 2026-10-01\n\n" + _entry("An agent entry from October the first", "mid1")
        + f"## {day}\n\n" + _entry("An agent entry of today already filed", "mid2")
        + "## 2026-12-31\n\n" + _entry("An agent entry of a later day", "mid3"),
        encoding="utf-8")

    assert vw_mod.write_item_to_vault(
        _yt_item("An agent entry filed into the middle of the digest",
                 "An agent entry whose day has a later day's heading below it, so a plain "
                 "append at end of file would file it under the wrong date.", "mid4"),
        DIGEST_PROFILE) is True

    text = digest.read_text(encoding="utf-8")
    assert _date_headings(text) == ["2026-10-01", day, "2026-12-31"], (
        f"the merge added or moved a heading instead of filling today's section: "
        f"{_date_headings(text)}")
    assert text.index("entry of today already filed") \
        < text.index("filed into the middle") \
        < text.index("## 2026-12-31") \
        < text.index("entry of a later day"), (
        "today's entry did not land inside today's section, ahead of the later heading")
    assert _digest_structure(text.splitlines())[:2] == (4, 4), (
        "the whole-file rewrite the mid-file merge needs lost or merged an entry")
    for vid in ("mid1", "mid3"):
        assert text.count(f"https://www.youtube.com/watch?v={vid}") == 1, (
            f"a section the merge had no business with changed: {vid}")
    # The mid-file merge rewrites the whole digest, so it goes through a rename rather than
    # truncating a 146 KB file in place — see `_replace_text`.
    assert not list(digest.parent.glob(f"{digest.name}.*.tmp")), (
        "the atomic rewrite left its temporary file behind")
    assert digest.read_text(encoding="utf-8") == text


# ── #3399: a KEYCAP-opened tag run is where the tail walk stopped ────────────
#
# The gate filed this item off round SM_20261026_192853's base probe: `main is
# red`, one node, `test_no_shipped_digest_body_carries_a_tag_run_line`, firing on
# three `— — — — — — — — —` lines in knowledge/ai-llms/youtube-digest.md at 4390,
# 4392 and 4394, under that file's `## 2026-10-26` section — a date past 2026-10-21,
# the newest section published before #3121, which is the only date that ever excused
# a line there and excuses nothing at all since #3497 removed the bound together with
# the published residues. So the node was right to fire and the published note was
# the residue. The instrument did not get stricter and nothing structural moved: the
# stored description that produced the entry ends in
# `#️⃣ #softwaredevelopment #khadas #llm`, and the FIRST token of that run is a
# keycap — `#` + U+FE0F + U+20E3, none of which is `\w` — so `_HASHTAG_RUN_RE`'s
# `[^\W_]` refused the whole line, `footer_residue_shape` answered None, and
# `_drop_footer_residue`'s backwards walk broke on the first line it ever asked
# about. Verified at base 78dcac73: `strip_link_footer` returned that description
# byte for byte. Three rule lines, one tag run and the blanks between them were
# then published below 62 characters of prose.
#
# This is #3121's blind spot one token earlier. There, `🛒 Gear Links 🛒` needed
# `_PROMO_HEADING_RE` because both label patterns demand a colon; here the run
# needs the keycap seen because `_HASHTAG_RUN_RE` demands a word character. And no
# read-side skip can cover it either: `digest_structural_line` says False for this
# line too (a keycap is not `#{1,6}` followed by a space), which is exactly why the
# node reported the three rules and kept silent about the run that hid them.

SHORTS_KEYCAP_TAIL = "#️⃣ #softwaredevelopment #khadas #llm"

#: The stored description verbatim: row `fUTx3VLYhK0` of
# `_pipeline/vault-derived/memory/feeds/raw/2026-10-26.jsonl`, `summary`, read as
# bytes off that file on 2026-10-26 and inlined rather than re-read, so this node
# cannot go green-or-red on a rotated feed day. The digest entry it produced is the
# one the shipped-file node above fires on.
SHORTS_KEYCAP_ROW = (
    "I Ran a 27B Model on This Tiny PC. I Was Fixing the Wrong Thing.\n"
    "\n"
    "— — — — — — — — —\n"
    "\n"
    "— — — — — — — — —\n"
    "\n"
    "— — — — — — — — —\n"
    "\n"
    "#️⃣ #softwaredevelopment #khadas #llm"
)


def test_a_keycap_opened_tag_run_is_the_shape_the_walk_stops_for():
    """The one classification that decided whether this entry had a footer.

    `hashtag-run` is what the walk needs; None is what it got, and a None at the
    tail ends the walk before the rules below it are ever named. The negatives are
    why the fix cannot simply widen the character class: a run with a WORD token in
    it is prose whatever its emoji say, one tag is not a run, a tag inside a
    sentence is that sentence's own text (#2737's guard), and `#1` is a number, not
    a tag — all four answered None before this item and must still answer None.
    """
    assert body_mod.footer_residue_shape(SHORTS_KEYCAP_TAIL) == "hashtag-run"
    assert body_mod.footer_residue_shape("#dgxspark #nvidia #llm") == "hashtag-run"
    assert body_mod.footer_residue_shape("🔥 #shorts #ai") == "hashtag-run"

    for prose in (
        "🔥 Watch this build #llm",
        "#1 reason the tiny PC loses",
        "#softwaredevelopment one tag is not a run",
        "I Ran a 27B Model on This Tiny PC.",
    ):
        assert body_mod.footer_residue_shape(prose) is None, prose


def test_the_stored_shorts_row_strips_to_its_prose_with_the_rule_run_gone():
    """The row the digest entry came from, through the real write-side stripper.

    `footer_residue_lines` is asked first because it is the read side
    (`corpus_shape.py`'s per-digest count) and it reads the SAME classifier: the
    four lines named below are the four the nightly instrument sees, so a fix that
    satisfied the strip while leaving the count blind would publish the residue and
    report 0. Then the strip itself: the prose sentence survives, every rule run
    and the keycap run do not, and the body the writer would have published has no
    residue line left for the shipped-file node to report.
    """
    assert body_mod.footer_residue_lines(SHORTS_KEYCAP_ROW) == [
        (3, "rule"), (5, "rule"), (7, "rule"), (9, "hashtag-run")
    ], body_mod.footer_residue_lines(SHORTS_KEYCAP_ROW)

    stripped = body_mod.strip_link_footer(SHORTS_KEYCAP_ROW)

    assert stripped != SHORTS_KEYCAP_ROW, "the keycap run still anchored the footer"
    assert stripped == "I Ran a 27B Model on This Tiny PC. I Was Fixing the Wrong Thing.", stripped
    assert "— —" not in stripped, stripped
    assert body_mod.footer_residue_lines(stripped) == [], stripped


def test_a_body_the_keycap_rule_cannot_reach_is_still_returned_byte_identical():
    """The fix reaches a footer, never a body — so three near-misses stay put.

    #2737's phrase is the property: prose with a run MID-body, a body closing on
    a single keycap tag, and a body that is only prose are each returned
    character for character. A rule that widened the run into ordinary text would
    delete a channel's sentence-final emoji or a writer's own divider, and the
    cheapest way to see that is a strip that changed nothing where nothing should
    change.
    """
    for text in (
        "A short model on a tiny machine.\n\n#️⃣ #llm\n\nSubtitles by the crew.",
        "The build fits in a pocket.\n\n#️⃣",
        "I Ran a 27B Model on This Tiny PC. I Was Fixing the Wrong Thing.",
    ):
        assert body_mod.strip_link_footer(text) == text, text


# ── #3982: a trailing chapter list hid a mid-body footer from the tail walk ────

#: The channel description that turned the three shipped-digest nodes red on
#: 2026-11-09, verbatim from the 29-line `summary` of the feed raw row
#: `_pipeline/vault-derived/memory/feeds/raw/2026-11-09.jsonl` for
#: `youtube:…:2lt4P_xGFL8` (`Anthropic just built it...`). It is reproduced here
#: rather than read from that row at test time because the raw file is runtime data the
#: retention sweep ages (#79), and a node that goes green when the evidence it quotes
#: is deleted is a node that reports its own absence.
CHAPTER_TOMBSTONED_FOOTER = (
    "what's Anthropic building in there?\n"
    "they just REDACTED most of their internal audit\n"
    "one of their models just broke ALL benchmarks\n"
    "\n"
    "______________________________________________\n"
    "\n"
    "My Links 🔗\n"
    "\n"
    "______________________________________________\n"
    "\n"
    "SOURCES:\n"
    "\n"
    "CHAPTERS:\n"
    "\n"
    "00:00 Redacted Audit\n"
    "\n"
    "06:53 Model 4\n"
    "\n"
    "09:12 2x Safety Line\n"
    "\n"
    "15:12 AECI Benchmarks\n"
    "\n"
    "23:47 Trend Inflection\n"
    "\n"
    "28:58 Researcher Interviews\n"
    "\n"
    "32:42 Compute Allocation\n"
    "\n"
    "36:43 30,000 AI Agents")


def test_a_footer_under_a_trailing_chapter_list_is_dropped_by_the_write_path():
    """#3982: the writer's tail walk stops at a chapter line and publishes the footer
    sitting ABOVE it.

    The digest this entry reached reads `… benchmarks`, then an underscore rule, then
    `My Links 🔗`, then `SOURCES:`, `CHAPTERS:`, and eight `00:00` chapter lines — a
    footer with its tombstone and its table of contents still attached. What makes it a
    hole in `_drop_footer_residue` rather than a rule nobody wrote is that the
    classifier already names every one of those five lines: `footer_residue_lines`
    reports all five on this text while `strip_link_footer` returns it character for
    character. The walk starts at the LAST line, a chapter line, which no residue
    shape claims, so it stops on the first step and the block below the prose is never
    reached.

    Chapter lines are not residue, and that is right twice over: `#1561`'s ruling is
    that timestamps with no promo above them are content, and the #3399 node below
    this file's end holds a body closing on a chapter list UNCHANGED. So the fix is
    not a wider residue shape — it is the one thing the read side already knows and
    the write side did not: once the trailing chapter block is stepped over, what
    opens the block decides, and a strong shape (a promo label, a section label) opens
    it exactly as a hashtag would. A chapter list that rules its OWN section, with
    prose above it, stays: stepping over it finds prose, and prose stops the walk.
    """
    assert body_mod.footer_residue_lines(CHAPTER_TOMBSTONED_FOOTER), (
        "the read side stopped naming the footer the writer is supposed to drop")
    out = body_mod.strip_link_footer(CHAPTER_TOMBSTONED_FOOTER)
    assert out != CHAPTER_TOMBSTONED_FOOTER, (
        "strip_link_footer returned a published footer character for character")
    assert "My Links" not in out and "______" not in out, out
    assert "SOURCES" not in out and "CHAPTERS" not in out, out
    assert out.splitlines() == ["what's Anthropic building in there?",
                                "they just REDACTED most of their internal audit",
                                "one of their models just broke ALL benchmarks"], out
    assert body_mod.footer_residue_lines(out) == [], out


def test_a_footer_under_a_trailing_chapter_list_never_reaches_the_digest():
    """The same description through the writer, which is the route that published it.

    `_entry_body` is what `write_item_to_vault` puts under the Source/Relevance line, so
    this is the boundary the residue actually crossed: a feed description in, digest
    prose out. The published file is asserted by the three shipped-digest nodes over;
    this is the half that stops the next one arriving.
    """
    rendered = vw_mod._entry_body(_yt(summary=CHAPTER_TOMBSTONED_FOOTER))
    assert "My Links" not in rendered and "______" not in rendered, rendered
    assert "CHAPTERS" not in rendered and "00:00" not in rendered, rendered
    assert "what's Anthropic building in there?" in rendered, rendered
    assert body_mod.footer_residue_lines(rendered) == [], rendered


def test_a_chapter_list_with_prose_over_it_is_still_kept():
    """The half that must NOT change: chapter rows under prose are content.

    Prose, then timestamps, nothing promo between them — the shape the digest's own
    entries keep, and the reason the step-over is a step and not a delete: it moves the
    walk's START line, and the first non-blank above it is prose, which no shape claims,
    so `strong` never turns and the SAME list object comes back.

    Deliberately no `Chapters:` line. A chapter HEADING is a ruleless-footer anchor in
    its own right (#1861), and a body closing on `Chapters:` plus its rows has had that
    block dropped since before this round — measured on the base commit, where
    `strip_link_footer` answers `'A model that reads its own audit.'` to that text with
    this round's change absent. Pinning it here as kept would be a claim about behaviour
    this round does not own, and a false one.
    """
    text = ("A model that reads its own audit.\n\n"
            "00:00 The audit\n\n06:53 The benchmarks")
    assert body_mod.strip_link_footer(text) == text, body_mod.strip_link_footer(text)


#: The GEMINI 4 SWARM description verbatim out of the row that published it:
#: `lloyd-data/_pipeline/vault-derived/memory/feeds/raw/2026-11-17.jsonl`, video
#: `Sc6TriRAGnI`, whose entry opened in the ai-llms digest's `## 2026-11-17` section under
#: the heading `Gemini 4 Swarm is out of control...`. Twenty lines, of which the classifier
#: names six as residue — `RELATED VIDEOS:` (line 3), the 46-underscore rule under it (5),
#: `My Links 🔗` welded to that rule with no blank between them (6), a second rule (8),
#: `SOURCES:` (10) and `CHAPTERS:` (12) — and the shipped entry published three of them:
#: the body the four failed nodes read was the prose, then those lines 3, 5 and 6.
RULE_WELDED_LINKS_FOOTER = (
    "Google just unleashed Gemini 4 Carbon, Gemini 4 Hydrogen, Gemini Decision-1, "
    "AlphaProof Code, and Antigravity /swarm in a massive multi-day AI blitz — and to put "
    "it to the ultimate test, Gemini 4 Carbon autonomously edited this entire 30-minute "
    "video. \n"
    "\n"
    "RELATED VIDEOS:\n"
    "\n"
    "______________________________________________\n"
    "My Links 🔗\n"
    "\n"
    "______________________________________________\n"
    "\n"
    "SOURCES:\n"
    "\n"
    "CHAPTERS:\n"
    "\n"
    "00:00 Gemini 4 Carbon\n"
    "\n"
    "01:00 AlphaProof & Benchmarks\n"
    "\n"
    "02:34 Decision-1 & Naming\n"
    "\n"
    "04:02 Gemini 4…")

#: All of that description that is knowledge: its one prose paragraph. `strip_link_footer`
#: rstrips what it keeps, so the trailing space the channel left after `video.` is gone
#: from the answer as well as the footer.
RULE_WELDED_PROSE = RULE_WELDED_LINKS_FOOTER.splitlines()[0].rstrip()


def test_a_link_label_welded_under_its_own_rule_is_dropped_by_the_write_path():
    """#4200: the residue walk stops at a footer whose label has no blank above it.

    `footer_residue_lines` names six lines of the text below on sight, and the walk that
    is supposed to drop them dies on its very first step, because `My Links 🔗` sits
    directly under the channel's `______` rule with no blank between them. A label is not
    in `_FOOTER_RESIDUE_SELF_CONTAINED`, so it has to be set off, `_set_off` sees a line
    rather than a blank above it, the walk breaks with `strong` still False, and
    `strip_link_footer` hands the caller the published residue — which is what turned all
    four shipped-digest nodes red at base `bda05de5`.

    Two guards meet in that tail and only one of them is the hole. The walk is reached at
    all because `strip_link_footer`'s own rule anchor abstains first: the last set-off rule
    is the one over `SOURCES:`, chapter rows sit under it, and prose under a rule is
    #1561's section furniture, so the anchor returns everything to `_url_free_or`. That
    makes this a `_drop_footer_residue` bug and not a wider predicate: the predicate was
    naming all six lines the whole time. #3982 repaired the walk's START for a footer
    sitting over its own table of contents and #3399 repaired the predicate one call
    earlier; neither reached a block whose first line is welded to the rule above it.

    The fix states the fact `_set_off` was standing in for. A blank proves the line above
    is prose, and a rule the classifier itself names is not prose — so a residue line
    whose immediate neighbour `footer_residue_shape` names counts as set off
    (`_residue_welded_above`). Two nodes below pin what that does NOT buy: a weak shape
    still opens nothing, and prose with no residue line above it is still prose.
    """
    assert body_mod.footer_residue_lines(RULE_WELDED_LINKS_FOOTER) == [
        (3, "footer-section-label"), (5, "rule"), (6, "footer-label"),
        (8, "rule"), (10, "footer-section-label"), (12, "footer-label")], (
        "the read side stopped naming the footer the writer is supposed to drop")
    out = body_mod.strip_link_footer(RULE_WELDED_LINKS_FOOTER)
    assert out != RULE_WELDED_LINKS_FOOTER, (
        "strip_link_footer returned a published footer character for character")
    assert out == RULE_WELDED_PROSE, out
    assert body_mod.footer_residue_lines(out) == [], out


def test_a_welded_footer_never_reaches_the_digest_through_the_writer():
    """The same row across the boundary it actually crossed: a feed row in, digest prose out.

    `_entry_body` is what `write_item_to_vault` puts under an entry's Source/Relevance
    line, so this is the call that published `RELATED VIDEOS:` and `My Links 🔗` into the
    ai-llms digest. The strip node above proves the classifier and the walk agree; this one
    proves the writer is the only thing between them and the published file, which is the
    half that stops the next one arriving.
    """
    rendered = vw_mod._entry_body(
        _yt(id="youtube:UCtest:Sc6TriRAGnI", summary=RULE_WELDED_LINKS_FOOTER))
    assert "My Links" not in rendered and "______" not in rendered, rendered
    assert "RELATED VIDEOS" not in rendered and "SOURCES" not in rendered, rendered
    assert rendered.startswith("Google just unleashed Gemini 4 Carbon"), rendered
    assert body_mod.footer_residue_lines(rendered) == [], rendered


def test_a_rule_welded_under_prose_keeps_its_underline():
    """The half that must NOT move: the new set-off licence never removes a rule.

    Prose, the channel's rule welded directly under it, the label welded under the rule.
    The label goes — the line above it is a rule the classifier names, which is exactly
    #4200's new case — and the rule STAYS: a rule is in `_FOOTER_RESIDUE_WEAK`, so it
    opens nothing and can only ever be dropped by a walk that is already `strong` and finds
    the blank #1561's abstention demands. `####Heading` over `______` is ONE heading to a
    renderer and `_____` under prose is a setext underline, so removing the rule would not
    return the description, it would re-render it — which is what `_set_off`'s docstring
    has always said and what this node keeps true one guard further down.
    """
    welded_rule = "______________________________________________"
    text = f"Watch the walkthrough below\n{welded_rule}\nMy Links 🔗"
    assert body_mod.strip_link_footer(text) == (
        f"Watch the walkthrough below\n{welded_rule}"), body_mod.strip_link_footer(text)
    # And a rule that is nothing but a heading's underline, with no residue under it at
    # all, comes back untouched: the weak-shape guard fires before the new licence is
    # ever consulted.
    assert body_mod.strip_link_footer(f"####Heading\n{welded_rule}") == (
        f"####Heading\n{welded_rule}"), body_mod.strip_link_footer("####Heading")


def test_the_live_digests_carry_no_residue_the_write_path_could_have_dropped():
    """#3982 clause 1, stated as the property the three shipped-digest nodes grade.

    Those nodes read the file the pipeline writes, so a red run means the published
    vault holds text the writer has now been shown to refuse — the note scrub and the
    `_drop_footer_residue` fix are two halves of one change, and this is where they
    meet. The walk mirrors `test_no_shipped_digest_body_carries_a_tag_run_line`'s own
    skip rules line for line (front matter is not a body, a structural line is not a
    body), so this cannot read green over a file those nodes still fail, and it asks
    `_shipped_digest()`, which re-answers the vault override, rather than the path
    frozen at import. Both digests the instrument sweeps are checked, not only the one
    that broke.
    """
    import board_presence

    for rel in ("knowledge/ai-llms/youtube-digest.md",
                "knowledge/robotics/youtube-digest.md"):
        lines = (board_presence.vault_root() / rel).read_text(
            errors="replace").splitlines()
        in_front_matter = bool(lines) and lines[0].strip() == "---"
        hits = []
        for i, ln in enumerate(lines, 1):
            text = ln.strip()
            if in_front_matter:
                if i > 1 and text == "---":
                    in_front_matter = False
                continue
            if not text or body_mod.digest_structural_line(text):
                continue
            if (shape := body_mod.footer_residue_shape(text)) is not None:
                hits.append((i, text[:40], shape))
        assert hits == [], f"{rel}: residue still published: {hits}"


# ── #4402 — the instrument flagged a rule the writer is forbidden to remove ───
#
# Two shipped-digest nodes went red on 2026-11-20 over one line: a 46-underscore
# separator welded between two sentences of ONE body paragraph of the
# `### Google's Neon is wild...` entry, published under the `## 2026-11-20` section
# of `knowledge/ai-llms/youtube-digest.md` and sitting at line 5967 of that file.
# It is not a leak the write path made. `_FOOTER_RESIDUE_WEAK` says a rule is residue
# only in company: #1561's abstention lets `_drop_trailing_residue` take one only when
# a shape that cannot be prose comes with it, and #2737 clause 2's leading walk drops
# only `_FOOTER_RESIDUE_SELF_CONTAINED` shapes — this file's own node on that clause
# calls a leading rule "section furniture, not a residue drop". A mid-body rule is
# therefore published by settled ruling, so the read side was reporting a line no write
# path is permitted to remove: a false alert, and an unfixable one, since the only
# available repair was hand-deleting published bytes. The fix is in
# `digest_structural_line`, driven by the weak set rather than `_RULE_LINE_RE`, so the
# two sides read one measurement and neither node above needed editing. These two nodes
# pin the arm's boundary: the first over the shipped shape table, the second over every
# line the published digests actually carry.

#: One line per shape in the shipped table, each verified to report the shape it is
#: filed under. `For business inquiries: labs@ai-engineer.tv` is the email
#: representative rather than a bare address because `_FOOTER_LABEL_RE` is tried first
#: and claims a naked `x@y.ai` line as a `footer-label`.
_SHAPE_REPRESENTATIVES: tuple = (
    ("orphan-handle", "   / @aidotengineer"),
    ("hashtag-run", "#dgxspark #nvidia #llm"),
    ("tag-mention-line", "@granola_so #ad"),
    ("footer-label", "My Links \U0001f517"),
    ("footer-section-label", "MY RELATED VIDEOS:"),
    ("footer-phrase", "\U0001f4f1LET'S CONNECT ON SOCIAL MEDIA"),
    ("channel-greeting", "Welcome to my channel"),
    ("email", "For business inquiries: labs@ai-engineer.tv"),
    ("promo-heading", "\U0001f6d2 Gear Links \U0001f6d2"),
    ("rule", "_" * 46),
)


def test_the_furniture_arm_skips_only_the_weak_shape_of_every_shape_the_writer_knows():
    """#4402 clause 2, and the #2737 guard restated as a property of the table.

    #2737's rule is that a skip list may never be wide enough to swallow a shape the
    write path drops, so the check cannot be a spot check on the rule that moved: it
    asks every shape the shipped table knows. Each representative must report its own
    shape (a rep that quietly stopped matching turns this red instead of turning the
    skip green), the reps must cover EXACTLY the names in `_FOOTER_RESIDUE_SHAPES` (a
    shape added there fails this node until it is represented, which is the tripwire
    that keeps the arm from being widened by omission), and `digest_structural_line`
    must accept a representative if and only if its shape is in `_FOOTER_RESIDUE_WEAK`
    — the set whose definition is "the writer will not drop this alone".

    So `______` ×46, the line that made the shipped note read dirty, is furniture, and
    the hashtag run, the label, the handle, the greeting, the email and the promo
    heading beside it are not: every shape that could be an un-dropped leak stays as
    visible to the instrument as #2509, #3121 and #3399 left it.
    """
    table_names = [name for name, _ in body_mod._FOOTER_RESIDUE_SHAPES]
    assert [name for name, _ in _SHAPE_REPRESENTATIVES] == table_names, (
        "the shape table changed and this node did not follow it: a new shape is "
        "invisible to the furniture arm until it has a representative here")

    for name, line in _SHAPE_REPRESENTATIVES:
        reported = body_mod.footer_residue_shape(line)
        assert reported == name, f"{line!r} reported {reported}, expected {name}"
        assert body_mod.digest_structural_line(line) is (
            name in body_mod._FOOTER_RESIDUE_WEAK), (
            f"{name}: {line!r} — only a weak shape may be digest structure, because "
            f"only a weak shape is one the writer refuses to drop on its own")

    # The two spellings #2509 and #3121 added to `_RULE_LINE_RE` are furniture on the
    # same arm as the underscores, so the arm cannot depend on one character class.
    for other_rule in ("\u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014 \u2014",
                       "=" * 46):
        assert body_mod.footer_residue_shape(other_rule) == "rule", other_rule
        assert body_mod.digest_structural_line(other_rule) is True, other_rule


def test_the_furniture_arm_hid_nothing_but_rules_across_the_published_digests():
    """#4402, measured over the corpus rather than over fixtures.

    A new arm in a skip list is exactly the change #2737 was written for, so the claim
    is checked against every line the shipped digests carry instead of asserted in
    prose. A line counts here only if the new arm is what skips it: the prefixes
    `write_item_to_vault` emits and `_MD_HEADING_RE` are subtracted, because those
    arms already existed and one of them already has a pre-existing quirk this node is
    not about — the `### Chapter 1 - Section 2 - Robotic arm structural part assembly`
    heading in `knowledge/robotics/youtube-digest.md` is a `###` chapter heading
    that `footer_residue_shape` reports as a `footer-label`, hidden by the heading arm,
    which is a finding for the item rather than a thing the furniture arm touched.

    Of what the new arm does skip, every shape must be weak, and the ai-llms divider
    must actually be in the set: a node that reported an empty set would satisfy the
    first assert and prove nothing, which is the escape hatch #3497 deleted.
    """
    import board_presence

    prefixes = body_mod.DIGEST_STRUCTURAL_PREFIXES
    skipped = []
    for rel in ("knowledge/ai-llms/youtube-digest.md",
                "knowledge/robotics/youtube-digest.md"):
        lines = (board_presence.vault_root() / rel).read_text(
            errors="replace").splitlines()
        for i, ln in enumerate(lines, 1):
            text = ln.strip()
            if not text or text.startswith(prefixes):
                continue
            if body_mod._MD_HEADING_RE.match(text):
                continue
            shape = body_mod.footer_residue_shape(text)
            if shape is not None and body_mod.digest_structural_line(text):
                skipped.append((f"{rel}:{i}", text, shape))

    assert {shape for _, _, shape in skipped} <= set(
        body_mod._FOOTER_RESIDUE_WEAK), skipped
    assert ("_" * 46, "rule") in [(text, shape) for _, text, shape in skipped], (
        "the 46-underscore divider in the `### Google's Neon is wild...` entry under the "
        "`## 2026-11-20` day section of knowledge/ai-llms/youtube-digest.md is the "
        "line this arm exists for; if it is not here the arm did not land and the two "
        "shipped-digest nodes are green for some other reason")


# ── #4558 — the shipped 2026-11-25 row: the prose deleted, the footer kept ───────
#
# Two shipped-digest nodes went red on 2026-11-25 over a body holding nothing but a
# footer — `🎥 Related Videos 🎥`, two `— — — — — — — — —` rules, `⏱️ Chapters`
# and six timestamped rows — published into `knowledge/ai-llms/youtube-digest.md`
# under `## 2026-11-25`. `PUBLISHED_RESIDUE_BODY_2026_11_25` is that body byte for
# byte: the `summary` the scanner stored for video dkITChVXii0, and what
# `clip_body(strip_link_footer(DESC_2026_11_25))` returned for its description.
#
# It is a fixed point of the strip — the strip will not empty a body (#1900) — so
# keeping it out of the digest needs the whole-body predicate beside the shape
# (#3121 clause 3), which is half of what these nodes pin. The description is the
# half #4558 clause 1 rules on: its line 1 is a real sentence and the cleaner
# deleted it while keeping every label, rule and chapter row below it.
#
# Both constants are the shipped bytes inlined and length-pinned the way
# `AZISK_DESCRIPTION` is, because their source row lives in
# `_pipeline/vault-derived/memory/feeds/raw/2026-11-25.jsonl` under id
# `youtube:UCajiMK_CY9icRhLepS8_3ug:dkITChVXii0`, and a test may not read the live
# pipeline state. Anyone re-deriving them can diff this against that row.

DESC_2026_11_25 = (
    'I gave four 128GB desktops the same 133,000-token prompt to see what an extra $4,000 actually buys you when you run AI locally.' + "\n"
    '🔹 Programming monitors from BenQ (RD Series):  https://benqurl.biz/4eOgTtL' + "\n"
    '' + "\n"
    '🛒 Gear Links 🛒' + "\n"
    '⌨️🏢 Cluster rack: ' + "\n"
    '          tall version- https://amzn.to/4cvsfk3' + "\n"
    '          short version - https://amzn.to/4j6Nuv4' + "\n"
    '🪛🪛Highly rated precision driver kit: https://amzn.to/4fkMVfg' + "\n"
    '💻☕ Favorite 15" display with magnet: https://amzn.to/3zD1DhQ' + "\n"
    '🎧⚡ Great 40Gbps T4 enclosure: https://amzn.to/3JNwBGW' + "\n"
    '🛠️🚀 My nvme ssd: https://amzn.to/3YLEySo' + "\n"
    '📦🎮 My gear: https://www.amazon.com/shop/alexziskind' + "\n"
    '' + "\n"
    '🎥 Related Videos 🎥' + "\n"
    '' + "\n"
    '🖥️⚡ Beelink SER10 Max vs M4 Pro - https://youtu.be/sxMSKyrnZH4' + "\n"
    '🔴🧠 AMD Ryzen AI Halo review - https://youtu.be/DDxnLzO356U' + "\n"
    '🟢🔥 Dell Pro Max GB10 and DGX Spark stress test - https://youtu.be/QbtScohcdwI' + "\n"
    '🍎🧠 Local AI on the M5 Max MacBook Pro - https://youtu.be/XGe7ldwFLSE' + "\n"
    '🧳🧰 Mini PC portable setup - https://youtu.be/4RYmsrarOSw' + "\n"
    '🍎💻 Dev setup on Mac - https://youtu.be/KiKUN4i1SeU' + "\n"
    '💸🧠 Cheap mini runs a 70B LLM 🤯 - https://youtu.be/xyKEQjUzfAk' + "\n"
    '🧪🔥 RAM torture test on Mac - https://youtu.be/l3zIwPgan7M' + "\n"
    '🍏⚡ FREE Local LLMs on Apple Silicon | FAST! - https://youtu.be/bp2eev21Qfo' + "\n"
    '🧠📉 REALITY vs Apple’s Memory Claims | vs RTX4090m - https://youtu.be/fdvzQAWXU7A' + "\n"
    '🧬🐍 Set up Conda - https://youtu.be/2Acht_5_HTo' + "\n"
    '⚡💥 Thunderbolt 5 BREAKS Apple’s Upcharge - https://youtu.be/nHqrvxcRc7o' + "\n"
    '🧠🚀 INSANE Machine Learning on Neural Engine - https://youtu.be/Y2FOUg_jo7k' + "\n"
    '🧱🖥️ Mac Mini Cluster - https://youtu.be/GBR6pHZ68Ho' + "\n"
    '' + "\n"
    '* 🛠️ Developer productivity Playlist - https://www.youtube.com/playlist?list=PLPwbI_iIX3aQCRdFGM7j4TY_7STfv2aXX' + "\n"
    '🔗 AI for Coding Playlist: 📚 - https://www.youtube.com/playlist?list=PLPwbI_iIX3aSlUmRtYPfbQHt4n0YaX0qw' + "\n"
    '' + "\n"
    '' + "\n"
    '— — — — — — — — — ' + "\n"
    '' + "\n"
    '❤️ SUBSCRIBE TO MY YOUTUBE CHANNEL 📺' + "\n"
    'Click here to subscribe: https://www.youtube.com/@AZisk?sub_confirmation=1' + "\n"
    '' + "\n"
    '— — — — — — — — —' + "\n"
    '' + "\n"
    'Join this channel to get access to perks:' + "\n"
    'https://www.youtube.com/channel/UCajiMK_CY9icRhLepS8_3ug/join' + "\n"
    '' + "\n"
    '— — — — — — — — —' + "\n"
    '📱 ALEX on X: https://x.com/digitalix' + "\n"
    '' + "\n"
    '' + "\n"
    '⏱️ Chapters' + "\n"
    '00:00 Local AI Test' + "\n"
    '02:29 Hardware and Models' + "\n"
    '04:55 Baseline Benchmarks' + "\n"
    '12:32 Optimized Inference' + "\n"
    '17:19 Coding Agent Benchmarks' + "\n"
    '19:25 Power and Thermals' + "\n"
    '' + "\n"
    '#macstudio     #dgxspark    #m5ultra'

)

PUBLISHED_RESIDUE_BODY_2026_11_25 = (
    '🎥 Related Videos 🎥' + "\n"
    '' + "\n"
    '— — — — — — — — — ' + "\n"
    '' + "\n"
    '— — — — — — — — —' + "\n"
    '' + "\n"
    '⏱️ Chapters' + "\n"
    '00:00 Local AI Test' + "\n"
    '02:29 Hardware and Models' + "\n"
    '04:55 Baseline Benchmarks' + "\n"
    '12:32 Optimized Inference' + "\n"
    '17:19 Coding Agent Benchmarks' + "\n"
    '19:25 Power and Thermals'

)


def test_the_shipped_2026_11_25_description_keeps_its_prose_and_loses_its_footer():
    """#4558 clause 1, over the shipped row: the cleaner stops deleting the
    description's prose while keeping its footer.

    Before this round the clip was `PUBLISHED_RESIDUE_BODY_2026_11_25` exactly — zero
    sentences, one promo heading, two rules, one chapter heading and six chapter rows
    — because `_drop_url_blocks` took the block containing the opening sentence whole,
    that sentence being welded to `🔹 Programming monitors from BenQ (RD Series):
    https://benq…` with no blank between them. #3121's own node on this file read that
    deletion as a rule; clause 1 rules it wrong, and the fix is in `_drop_url_blocks`:
    the cut now starts at the first line that CARRIES a link, so prose above a block's
    link run stays and the run itself, the labels under it and its blanks still go.

    What is additionally true, and was not, is that everything left is clean:
    `_drop_footer_residue` now steps a chapter trailer wherever the tail walk meets
    one, so the promo heading that used to be stranded under two rules goes too.
    """
    assert len(DESC_2026_11_25) == 2259, "the fixture stopped being the shipped row"
    opening = DESC_2026_11_25.splitlines()[0]
    assert opening == ("I gave four 128GB desktops the same 133,000-token prompt to see "
                       "what an extra $4,000 actually buys you when you run AI locally."), (
        "clause 1 names this sentence; the fixture's line 1 stopped being it")
    clip = body_mod.clip_body(body_mod.strip_link_footer(DESC_2026_11_25))
    assert opening in clip, (
        f"clause 1: the description's prose was deleted while its footer was kept: "
        f"{clip!r}")
    assert body_mod.ends_a_sentence(clip) is True, (
        "the writer's own emptiness test (`ends_a_sentence`, #1561) must pass on what "
        "survives, or the row falls through to `why` and publishes no prose anyway")
    assert body_mod.footer_residue_lines(clip) == [], (
        f"residue the writer could have dropped stayed in the body: "
        f"{body_mod.footer_residue_lines(clip)}")
    assert clip != PUBLISHED_RESIDUE_BODY_2026_11_25, (
        "the clip still returns the shipped footer-only body, so the row that reddened "
        "both shipped-digest nodes would be published again")


def test_the_writer_publishes_the_shipped_row_as_prose_and_not_as_a_footer(intel_state):
    """#4558 clause 1 and clause 2 met at the surface that matters: the note.

    The row as the scanner hands it over — `summary` the clip of the description,
    `gate_description` the pre-strip text #2241 keeps — through the real
    `write_item_to_vault` into the digest `_publish` returns. Before this round that
    call published an entry whose body was `PUBLISHED_RESIDUE_BODY_2026_11_25`: a
    footer, and no sentence anywhere. Now the sentence is the body, and neither shape
    that made the two shipped-digest nodes red reaches the file.
    """
    clip = body_mod.clip_body(body_mod.strip_link_footer(DESC_2026_11_25))
    item = _yt(summary=clip, title="128GB AI Desktops, REAL Benchmarks! HUGE Price "
                                   "difference (ACTUALLY Tested)",
               gate_description=DESC_2026_11_25)
    assert vw_mod.lacks_body(item) is False, (
        "a row holding the channel's own sentence is not one the writer should refuse")
    rendered = vw_mod._entry_body(item)
    assert "I gave four 128GB desktops" in rendered, (
        f"the body the writer renders is not the prose clip kept: {rendered!r}")
    assert "🎥 Related Videos 🎥" not in rendered and "⏱️ Chapters" not in rendered, (
        f"residue rode into the rendered body with the sentence: {rendered!r}")
    text = _publish(intel_state, item)
    assert "I gave four 128GB desktops" in text, (
        "the entry reached the note without the sentence clause 1 exists to keep:\n"
        + text[-600:])
    assert "🎥 Related Videos 🎥" not in text, (
        "the promo heading that made the shipped digest's ## 2026-11-25 entry a red "
        "line reached the note again")
    assert "⏱️ Chapters" not in text, (
        "the chapter heading that made the shipped digest's ## 2026-11-25 entry a red "
        "line reached the note again")


def test_the_shipped_residue_body_is_reported_footer_end_to_end():
    """#4558 clause 2: a body of exactly the shipped residue shape is `footer_only`.

    The shape is the hard case for the predicate, and the reason it escaped is worth
    naming precisely: `⏱️ Chapters` is a `footer-label`, `🎥 Related Videos 🎥` is a
    `promo-heading`, both rules are `rule` — and the six `00:00 Local AI Test` …
    `19:25 Power and Thermals` rows are NONE of those, because #1561 ruled that
    timestamps with no promo above them are a video's table of contents. `all(shapes)`
    therefore failed on the rows and the writer saw content where there was only a
    footer's own index. `footer_only` now asks the same step-over `_drop_footer_residue`
    asks, so the two cannot disagree about where a trailer ends.

    #1561's ruling is not reversed: the rows keep reporting None, and a body that is
    ONLY a chapter list — no promo, no rules — is still content, because stepping over
    that trailer leaves nothing to name and the empty case answers False.
    """
    assert len(PUBLISHED_RESIDUE_BODY_2026_11_25) == 223, (
        "the fixture stopped being the body that shipped on 2026-11-25")
    assert body_mod.strip_link_footer(PUBLISHED_RESIDUE_BODY_2026_11_25) == \
        PUBLISHED_RESIDUE_BODY_2026_11_25, (
        "the strip is supposed to refuse to empty a body (#1900); if it now rewrites "
        "this one the whole-body predicate below is pinning the wrong mechanism")
    assert body_mod.footer_only(PUBLISHED_RESIDUE_BODY_2026_11_25) is True, (
        "the shipped residue shape is being read as content again — this is the exact "
        "body the two shipped-digest nodes were red over")
    assert body_mod.footer_residue_shape("19:25 Power and Thermals") is None, (
        "#1561's ruling is that a chapter row is not residue; the fix reached into "
        "`footer_only`'s handling of a trailing trailer, not into the classifier")
    assert body_mod.footer_only("⏱️ Chapters\n00:00 Local AI Test\n"
                               "02:29 Hardware and Models") is False, (
        "a body that is only a chapter list has no footer above it to name, and #1561 "
        "says that is a video's table of contents — content")


def test_the_writer_publishes_no_entry_for_the_shipped_residue_body(intel_state):
    """#4558 clause 2, through the writer: an item whose cleaned body is that shape
    publishes nothing.

    The same bytes that produced the `## 2026-11-25` entry in
    `knowledge/ai-llms/youtube-digest.md`, handed to `write_item_to_vault` as the
    scanner hands them over. Two gates stand between them and the note, and this node
    pins both, because clause 2 names the publish and the file names the mechanism:
    `lacks_body` catches it first on #1561's no-sentence rule, and `footer_only` inside
    `_entry_body` is the one that catches a body which WOULD have carried a sentence
    shape — a promo heading and a chapter list is not a sentence, and the strip will
    not empty the body that holds it (#1900), so the skip is the only repair available.
    That skip is the third hand-cleaning of this file in 13 days' worth of publishes
    that clause 2 exists to make unnecessary.
    """
    item = _yt(summary=PUBLISHED_RESIDUE_BODY_2026_11_25,
               title="128GB AI Desktops, REAL Benchmarks! HUGE Price difference "
                     "(ACTUALLY Tested)")
    assert vw_mod.lacks_body(item) is True, (
        "the youtube sentence gate (`ends_a_sentence`, #1561) stopped catching this "
        "body, which would leave the `footer_only` skip as the only thing between a "
        "footer and the digest")
    assert vw_mod._entry_body(item) is None, (
        "`_entry_body` returns None exactly when `footer_only` skips, and it handed "
        f"back a body: {vw_mod._entry_body(item)!r}")
    text = _publish(intel_state, item)
    assert "128GB AI Desktops" not in text, (
        "the shipped residue body was published again:\n" + text[-600:])
    assert "🎥 Related Videos 🎥" not in text, (
        "the promo heading reached the note; that line inside the shipped digest's "
        "## 2026-11-25 entry is what reddens the shipped-digest node")
    assert "⏱️ Chapters" not in text, (
        "the chapter heading reached the note; that line inside the shipped digest's "
        "## 2026-11-25 entry is what reddens the shipped-digest node")


def test_neither_shipped_shape_is_excused_read_side():
    """#4558 clause 3, the forbidden direction: the instrument still flags both lines.

    The green that the two shipped-digest nodes want can be bought cheaply by teaching
    `digest_structural_line` to call these two lines structural furniture, which is
    what #4402 did for a lone separator rule — and doing it here would be a false
    green, because unlike that rule these two shapes ARE in the closed residue list
    and both write paths are permitted to remove them. So the read side is unchanged
    by this round, and this node is the tripwire: it fails the moment either shape is
    excused, and it also fails if #4402's earned narrowing is widened away, since a
    mid-body rule must stay excused for the `## 2026-11-20` divider that
    `test_the_furniture_arm_skips_only_the_weak_shape_of_every_shape_the_writer_knows`
    exists for.
    """
    for line, shape in (("🎥 Related Videos 🎥", "promo-heading"),
                        ("⏱️ Chapters", "footer-label")):
        assert body_mod.footer_residue_shape(line) == shape, (
            f"{line!r} stopped reporting the shape the shipped-digest nodes flagged it "
            f"under; the classifier moved, and this round was not allowed to move it")
        assert body_mod.digest_structural_line(line) is False, (
            f"{line!r} is now excused read-side: the nodes were made green by "
            f"widening `digest_structural_line`, which #4558 forbids")
    assert body_mod.digest_structural_line("_" * 46) is True, (
        "#4402's narrowing of `digest_structural_line` to the weak set was earned and "
        "must survive this round too: a rule is furniture")


# ── #5217 — the shipped 2026-12-15 row: a tag run BELOW a chapter trailer ─────────
#
# The row that turned #5217's two nodes red is the `### GPT 6.3 Astra just mogged
# everyone` entry of `knowledge/ai-llms/youtube-digest.md`, and the body that was
# published under it is a channel's table of contents with a hashtag run UNDER it:
# fifteen `M:SS` rows, a blank, and one line of hashtags.
#
# The classifier named that run the whole time — `footer_residue_shape` answers
# "hashtag-run" for it, which is what `test_the_live_digests_carry_no_residue_the_write_
# path_could_have_dropped` read and reddened on. What lost it was the cut. The walk
# dropped the run, met a timestamp row one line later, and `_step_over_chapter_trailer`
# (#4558) answered with the index ABOVE the whole trailer; `kept = lines[:i]` cut there,
# so the deletion went two objects wide — the run the classifier named, and the fifteen
# rows #1561 has ruled content ever since. Then the "#1900 never empties a body" guard
# found an empty kept part and returned the description IDENTICAL, so `strip_link_footer`
# abstained, `_entry_body`'s `stripped == summary` short-circuit took it verbatim, and the
# residue reached the note. Of the two wrong outcomes the file took the worse one: the
# published tag run is the clause, the fifteen rows were only ever the reason the
# abstention fired.
#
# The fix is where the cut falls, and moves neither ruling: the cut is now the first line
# the walk DROPPED (`cut = i - 1`), so a trailer it only stepped over stays in the kept
# part. A chapter trailer is still not residue — naming one would make #3601 clause 2's
# `footer_only` refuse a body that IS a chapter list, which is what the next two nodes
# pin against.

#: The fifteen timestamp rows of that entry's body, verbatim — including the trailing
#: space on the `15:31 Animation test` row, which is why the fixture's byte length is
#: pinned below rather than trusted to a reviewer's eye.
CHAPTER_TRAILER_ROWS_2026_12_15 = (
    "0:00 GPT 6.3 Astra intro",
    "0:55 Computer use test",
    "3:28 CAD test",
    "5:22 Circuit board test",
    "7:47 Audio transcription",
    "9:24 Extract notes video overlay",
    "10:55 Higgsfield",
    "12:16 3D modeling",
    "15:31 Animation test ",
    "17:47 MOST IMPORTANT PART",
    "18:29 Identifying cancer",
    "19:05 New ideas",
    "21:14 Deep research",
    "22:40 GPT 6.3 Astra features",
    "24:06 Benchmarks",
)

#: The hashtag run the node names, verbatim, six tags deep.
TAG_RUN_2026_12_15 = "#ai #aitools #agi #singularity #gpt #ainews"

#: The shipped body: the trailer, a blank, the run. 378 bytes as published.
CHAPTER_TRAILER_UNDER_A_TAG_RUN_2026_12_15 = (
    "\n".join(CHAPTER_TRAILER_ROWS_2026_12_15) + "\n\n" + TAG_RUN_2026_12_15)


def test_a_tag_run_below_a_chapter_trailer_goes_and_the_rows_stay():
    """#5217 clause 1, at the function that dropped the run and the rows with it: the
    strip removes the hashtag run and NOTHING ELSE.

    Before this round `strip_link_footer` handed this description back untouched, which
    is the shape the failing node calls "a summary that went out verbatim because the
    strip abstained" — so the assertion has two halves and each one fails alone. The run
    has to be gone; and the fifteen rows have to still be there, in order, byte for byte,
    because the only reason the old code abstained was that keeping them had not occurred
    to the cut.
    """
    assert len(CHAPTER_TRAILER_UNDER_A_TAG_RUN_2026_12_15) == 378, (
        "the fixture stopped being the shipped 2026-12-15 body — the trailing space on "
        "the `15:31 Animation test` row is part of it")
    stripped = body_mod.strip_link_footer(CHAPTER_TRAILER_UNDER_A_TAG_RUN_2026_12_15)
    assert stripped == "\n".join(CHAPTER_TRAILER_ROWS_2026_12_15), (
        f"the strip did not return the chapter trailer alone: {stripped[-90:]!r} — the "
        "walk may drop the run and step over the trailer, but the cut must fall at the "
        "line it dropped, not at the index the step-over stopped on (#5217)")
    assert TAG_RUN_2026_12_15 not in stripped, "the hashtag run survived the strip"
    assert body_mod.footer_residue_lines(stripped) == [], (
        "the instrument still flags a line of what the write path would publish: the "
        "node that filed this item reads exactly this over the shipped note")


def test_a_stepped_over_chapter_trailer_is_still_not_residue_and_still_survives():
    """#5217 clause 1's other half, and the two rulings this round was not allowed to
    move. A trailer with no residue under it is returned as the SAME list object — the
    strip removes residue, it is not a licence to prune a channel's table of contents —
    and `footer_residue_shape` still names no trailer, which is what keeps #3601 clause
    2's `footer_only` False for a body that IS a chapter list. The tempting fix was to
    give the classifier a trailer shape and let the walk eat it; that is the widening
    #3601 and #4558 both refuse, and `test_no_shipped_digest_is_footer_only` would have
    been right to call it wrong.
    """
    assert len(CHAPTER_TRAILER_ROWS_2026_12_15) == 15, (
        "the fixture stopped being the fifteen rows the shipped row published")
    chapters = "\n".join(CHAPTER_TRAILER_ROWS_2026_12_15)
    lines = list(CHAPTER_TRAILER_ROWS_2026_12_15)
    assert body_mod._drop_footer_residue(lines) is lines, (
        "the walk returned a new list for a chapter trailer with no residue under it: "
        "it deleted the rows it was only supposed to step over, or broke #2143's "
        "identity signal that tells the caller 'nothing changed'")
    assert body_mod.strip_link_footer(chapters) == chapters, (
        "a description that is only a chapter list must come back exactly as it stands "
        "(#1561: timestamps with no promo above them are content)")
    for row in CHAPTER_TRAILER_ROWS_2026_12_15:
        assert body_mod.footer_residue_shape(row) is None, (
            f"{row!r} gained a residue shape; naming a chapter row is the widening this "
            "round was forbidden, and it would make `footer_only` refuse a body that IS "
            "a table of contents (#3601 clause 2)")
    assert body_mod.footer_only(chapters) is False, (
        "#3601 clause 2: a chapter list is not footer-only, and this round changed no "
        "shape — the only thing that moved is where the cut falls")
    assert body_mod.footer_residue_shape(TAG_RUN_2026_12_15) == "hashtag-run", (
        "the run that filed this item stopped being named by the classifier, which is "
        "the other way to make the shipped-digest nodes green by accident")
    assert body_mod.strip_link_footer(TAG_RUN_2026_12_15) == TAG_RUN_2026_12_15, (
        "#1900's guarantee, from the other side: a description that IS nothing but the "
        "residue is returned untouched, so the strip never empties a body")


def test_the_published_entry_holds_no_tag_run_below_its_chapter_trailer(intel_state):
    """#5217 clause 1 across the boundary the residue actually crossed: the note.

    This is the row as published on 2026-12-15, driven through `write_item_to_vault` and
    read back out of the file. Before this round the run reached the note by way of the
    abstention, and the assertion that fails on the old code is the one that matters
    first — the run is not in the file. The second half records where the row goes now:
    with the strip no longer abstaining, the writer's #1561 sentence gate sees a
    remainder that ends no sentence and routes it to `why`, so a chapter trailer that is
    ALL the description carries no body. That is the route #2143's URL-block drop already
    sends that shape down — the strip changing the text is what opens the gate, and this
    round opened it, it did not build it.
    """
    item = _yt(title="GPT 6.3 Astra just mogged everyone",
               summary=CHAPTER_TRAILER_UNDER_A_TAG_RUN_2026_12_15)
    assert body_mod.ends_a_sentence(
        "\n".join(CHAPTER_TRAILER_ROWS_2026_12_15)) is False, (
        "a timestamp row started ending a sentence: the second half of this node is "
        "describing a writer that no longer exists")
    entry = vw_mod._entry_body(item)
    assert TAG_RUN_2026_12_15 not in (entry or ""), (
        f"the writer still publishes the run: {(entry or '')[-90:]!r}")
    published = _publish(intel_state, item)
    assert TAG_RUN_2026_12_15 not in published, (
        "the run reached the published note — the file the failing node reads is the "
        "artifact, and an in-memory body alone proves nothing")
    assert entry == "(No description)", (
        "a chapter trailer that is the whole description now reaches the writer's "
        "`why`/no-body route; if it started publishing the rows instead, that is a "
        "change to #1561's sentence gate and this node's description of it is stale")
