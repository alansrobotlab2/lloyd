"""The architecture doc's load-bearing numbers must match the code.

`architecture/automod.md` states specific thresholds, path rules and
config placements as fact. A doc that quietly drifts from the implementation is
worse than no doc: it is the thing someone reads at 3am while deciding whether
the watchdog can be trusted.

Only claims where being wrong would mislead an operator are pinned here — not
prose. The one class of prose that IS load-bearing: a sentence that disarms a
metric the code has armed. #505 found `architecture/automod.md` stating the
document metrics were "reported and never fire" for a week after
`08e998a` armed all seven, 31 lines below the sentence that said they were
armed, and an arch-review pass graded the file `current` on top of it. A
reader who believes that sentence skips the gate on a document-ranking change,
or discounts a real 3σ rollback signal as noise.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent-services" / "guardian"))

import policy  # noqa: E402

DOC = ROOT / "architecture" / "automod.md"
REGRESSION_SRC = ROOT / "workers" / "sources" / "automod_regression.py"

# The doc's canonical statement of the armed set, written so a test can read
# the number and the names out of it: "**All seven are armed:** `a`, `b`, ...".
ARMED_STATEMENT_RE = re.compile(
    r"\*\*All ([a-z]+) are armed:\*\*\s+((?:`[a-z0-9_]+`,?\s*)+)")

NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}

# Any number word standing next to "armed", in either English order:
# "the armed three", "three metrics are armed", "all seven are armed".
_NUM = "|".join(NUMBER_WORDS)
ARMED_COUNT_RES = (
    re.compile(rf"\barmed\s+(?:metrics?\s+)?({_NUM})\b"),
    re.compile(rf"\b({_NUM})\s+(?:metrics?\s+)?(?:are|were|is|was)\s+armed\b"),
)

# How many paths the `prompt_surface` rung triggers on, as a prose count. Both
# shapes the corpus uses: "one of six path names" (the worker's limit block),
# "one of six paths" (§13) and "for the six path names" (§8.1). A guard that read
# only one shape is how the armed-set count rotted once (§8.1 said "the armed
# three" beside "All seven are armed" for a week), so the count is read however it
# is phrased and then checked against `Gate.PROMPT_SURFACE_PATHS +
# PROMPT_SURFACE_VAULT` — never against a number carried here, which is the second
# copy that goes stale.
TRIGGER_COUNT_RE = re.compile(r"\b(?:one of|for the) ([a-z]+) paths?(?: names)?\b")

# The comment header above the armed tuples. It shipped duplicated.
ARMED_SET_HEADER = ("# What the armed set can and cannot see, MEASURED "
                    "rather than assumed.")

# Sentences that tell the reader the document metrics cannot fire. Each one
# was true while the corpus moved between arms and is false under the pin.
DISARMING_PHRASES = ("reported and never fire",
                     "doc-side four are now reported",
                     "Re-arming a doc-side metric")

# The same claim in words the three above do not cover, checked per sentence
# against the names in ARMED_METRICS rather than against a fixed string: a
# reworded disarm ("`mrr_doc` is not armed and can never fire") reintroduces
# the #505 defect while every literal blocklist stays green.
DISARM_CLAIM_WORDS = ("never fire", "never fires", "cannot fire", "not armed",
                      "no longer armed", "is unarmed", "are unarmed", "disarm",
                      "reported only", "only reported")


def _disarm_claims(text: str, metrics) -> list[str]:
    """Sentences naming one armed metric AND that it cannot fire."""
    hits = []
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        low = sentence.lower()
        named = [m for m in metrics
                 if re.search(rf"\b{re.escape(m)}\b", sentence)]
        if not named:
            continue
        for word in DISARM_CLAIM_WORDS:
            if word in low:
                hits.append(f"{named[0]}: {sentence}")
                break
    return hits


def _flat(path: Path) -> str:
    """File text with every run of whitespace collapsed to one space.

    The doc wraps at ~80 columns, so "…reported and never\nfire." is one
    sentence split across two lines. Matching raw text would let exactly the
    violation this guards reproduce itself with a newline in the middle.
    """
    return " ".join(path.read_text(encoding="utf-8").split())


def test_the_doc_exists():
    assert DOC.exists()


# ── §7.2 probe budgets ──────────────────────────────────────────────────────

def test_probe_budgets_match_the_doc():
    """"refused: 3 ticks ... timeout: 5 minutes, measured in seconds" """
    assert policy.PROBE_FAIL_STREAK == 3
    assert policy.PROBE_TIMEOUT_BUDGET_SECONDS == 300


def test_probe_timeout_matches_the_doc():
    """"the probe timeout went 2s -> 10s" """
    assert policy.PROBE_TIMEOUT_SECONDS == 10.0


def test_the_rpc_timeout_exceeds_stopwaitsecs():
    """§7.4: a blocking stop legitimately takes stopwaitsecs (15s)."""
    assert policy.SUPERVISOR_RPC_TIMEOUT > 15.0


# ── §7 the unit ─────────────────────────────────────────────────────────────

def test_start_limit_interval_is_in_the_unit_section():
    """§7: "StartLimitIntervalSec belongs in [Unit]".

    In [Service] systemd ignores it and applies the default 5-starts-in-10s
    limit, letting the watchdog rate-limit itself into a failed state.
    """
    unit = (ROOT / "agent-services" / "systemd" / "lloyd-guardian.service").read_text()
    section, placed = None, {}
    for line in unit.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped
        elif stripped.startswith("StartLimitIntervalSec"):
            placed[section] = stripped
    assert list(placed) == ["[Unit]"], placed


@pytest.mark.parametrize("conf", ["lloyd-backend", "lloyd-mcp"])
def test_supervisor_confs_stop_process_groups(conf):
    """§7.4: without these a Bash tool's child outlives the stop and can write
    into the tree mid-reset."""
    text = (ROOT / "agent-services" / "supervisor" / "conf.d" / f"{conf}.conf").read_text()
    assert "stopasgroup=true" in text
    assert "killasgroup=true" in text


# ── §10 what Lloyd may change ───────────────────────────────────────────────

@pytest.mark.parametrize("path,expected", [
    ("config.yaml", "denied"),
    ("data/tool_overrides.yaml", "denied"),
    (".env", "denied"),
    ("pytest.ini", "denied"),
    (".gitignore", "denied"),
    ("web/src/App.tsx", "allowed"),
    ("web/package.json", "denied"),
    ("web/vite.config.ts", "denied"),
    ("agent-services/guardian/guardian.py", "protected"),
    ("scripts/automod/gate.py", "protected"),
    ("app/routers/health.py", "protected"),
    ("requirements.lock", "allowed"),
    ("app/harness/loop.py", "allowed"),
    # #1073: the two paths the settled solver route needs, both `unlisted`
    # before this round, which is why no round could have landed the route.
    ("requirements-dev.txt", "allowed"),
    ("SETUP.md", "allowed"),
    # #1883: the tracked Qwen3-TTS patch. The row is the operator-facing claim
    # — a round may rewrite the frame cap in this file, and only this file under
    # `agent-services/services/`, because the clone it patches is untracked.
    ("agent-services/services/tts/qwen3-tts-local.patch", "allowed"),
    # #4932 appended the guardrail registry to `DENIED_GLOBS` at the foot of
    # `spec.py`, so the fence a round is judged against is the one path policy that
    # file has. The case is the doc's claim: §10's denied list states that a round
    # cannot edit the registry, and a row that went stale here would say a round
    # may still rewrite its own ceiling.
    ("scripts/automod/guardrails.py", "denied"),
])
def test_path_policy_matches_the_doc(path, expected):
    from scripts.automod import spec
    assert spec.classify(path) == expected


def test_the_dev_requirements_file_is_documented_as_never_an_install_target():
    """§10 has to say WHY a third requirements file is allowed, because the
    sentence it replaces ("`requirements*` is allowed only because the `venv`
    rung exists") is false for it — and that sentence is the whole hazard
    #1073 is about: a reader who believes it would put a solver in
    `requirements.txt`, where the candidate venv installs it but the live venv
    may already have it, or not put it anywhere the candidate can see.

    So the doc names the two files the rung installs from and states, beside
    them, that `requirements-dev.txt` is not one of them. Both halves are
    checked against the code that decides it, not just against the prose.

    This is §10 of *this* file only. The same two facts are asserted against
    `SETUP.md` Part 4 by the #1378 tests below
    (`test_setup_names_the_dev_file_its_install_command_and_the_candidate_targets`).
    """
    from scripts.automod import spec
    doc = (ROOT / "architecture" / "automod.md").read_text()
    section = doc.split("## 10. What Lloyd may change", 1)[1].split("\n## 11", 1)[0]
    assert "requirements-dev.txt" in section
    assert "requirements.lock" in section and "requirements.txt" in section
    # The claim is only true because of these two facts, so pin them here.
    assert spec.classify("requirements-dev.txt") == "allowed"
    assert not spec.touches_requirements(["requirements-dev.txt"])
    assert spec.touches_requirements(["requirements.txt"])
    assert spec.touches_requirements(["requirements.lock"])


def test_the_install_targets_stay_free_of_the_solver():
    """#1073 clause 1's checkable half, pinned on the files instead of on prose.

    `grep -n z3 requirements.txt requirements.lock` has to stay empty for as long
    as the settled route holds. Those two names are the only install lists the
    gate's candidate venv reads, so a solver reaching either one does two things
    at once: it makes an optional dev package a container-rebuild dependency, and
    it is the only way the live venv and a candidate can end up disagreeing about
    whether `import z3` succeeds. The route sends it to `requirements-dev.txt`,
    which neither mechanism can name — pinned just above.
    """
    for name in ("requirements.txt", "requirements.lock"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "z3" not in text.lower(), f"{name} gained the solver; the route changed"


def _dev_packages() -> list[str]:
    """Package names `requirements-dev.txt` lists, read the way the refreeze reads them."""
    import re
    text = (ROOT / "requirements-dev.txt").read_text(encoding="utf-8")
    return [m.group(1) for m in re.finditer(r"(?m)^([A-Za-z0-9._-]+)", text)]


def _setup_lloyd_venv_section() -> str:
    text = (ROOT / "SETUP.md").read_text(encoding="utf-8")
    return text.split("### `lloyd` — backend", 1)[1].split("\n### ", 1)[0]


def test_the_dev_requirements_file_pins_the_solver_and_says_it_is_never_installed():
    """#1378 clause 1: the file exists, carries the pin, and its header says it is
    never installed by the candidate venv and never frozen into the lock."""
    text = (ROOT / "requirements-dev.txt").read_text(encoding="utf-8")
    assert "z3-solver==4.15.4.0" in text.splitlines()
    header = " ".join(l.lstrip("# ") for l in text.splitlines() if l.startswith("#"))
    assert "NEVER installed by the automod gate's candidate venv" in header
    assert "NEVER frozen" in header and "requirements.lock" in header
    assert _dev_packages() == ["z3-solver"]


def test_setup_names_the_dev_file_its_install_command_and_the_candidate_targets():
    """#1378 clauses 2 and 4: SETUP.md Part 4's lloyd section names the file, the
    exact install command, and that the candidate venv installs only from the lock
    else requirements.txt — and that last half is re-derived from the code that
    decides it, so a change to the rung's targets reddens here."""
    from scripts.automod import spec
    section = _setup_lloyd_venv_section()
    assert "requirements-dev.txt" in section
    assert ".venvs/lloyd/bin/python -m pip install -r requirements-dev.txt" in section
    flat = " ".join(section.split())
    assert "installs only from `requirements.lock`, else `requirements.txt`" in flat
    assert spec.touches_requirements(["requirements.lock"])
    assert spec.touches_requirements(["requirements.txt"])
    assert not spec.touches_requirements(["requirements-dev.txt"])


def test_both_refreeze_sites_exclude_every_dev_package():
    """#1378 clause 3 (#1073 clause 2): the lock is a `pip freeze` snapshot, so a
    dev package installed out of band would be swept into the rebuild set by the
    next refreeze. Both surviving copies of the command — SETUP.md Part 4 and the
    lock's header — exclude what requirements-dev.txt lists, and name that; the
    unfiltered form is gone from all three files. `requirements.txt` only points at
    the lock header, which is still what its lines 4-5 say."""
    import re
    import subprocess
    for name in ("SETUP.md", "requirements.lock", "requirements.txt"):
        assert "pip freeze > requirements.lock" not in (ROOT / name).read_text(
            encoding="utf-8"), f"{name} still carries the unfiltered refreeze"
    setup_cmds = [l for l in _setup_lloyd_venv_section().splitlines()
                  if "pip freeze" in l and "> requirements.lock" in l]
    lock_cmds = [l.lstrip("# ") for l in (ROOT / "requirements.lock").read_text(
        encoding="utf-8").splitlines()[:8] if "pip freeze" in l]
    assert len(setup_cmds) == 1 and len(lock_cmds) == 1
    for cmd in (setup_cmds[0], lock_cmds[0]):
        assert "requirements-dev.txt" in cmd and "--exclude" in cmd
        # Run the command's own exclusion clause and check it names every package.
        clause = re.search(r"\$\((sed .*)\) > requirements\.lock", cmd).group(1)
        out = subprocess.run(["bash", "-c", clause], cwd=ROOT, capture_output=True,
                             text=True, check=True).stdout.split()
        assert [out[i + 1] for i in range(0, len(out), 2)] == _dev_packages()
        assert set(out[0::2]) == {"--exclude"}
    assert "excluding every package" in " ".join(_setup_lloyd_venv_section().split())
    txt = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert "then refreeze" in txt[3] and "requirements.lock header" in txt[4]


def test_item_559_carries_the_solver_route_itself():
    """#1073 clause 5: #559's acceptance names the file and the command, not #815.

    The pointer this clause exists to break was real: #559's acceptance deferred
    the route to #815, #815 was folded into #1072, and #1072 is `done` and never
    covered this finding — so the route was deferred to an item that could not
    answer. #559's own body now carries the file (`requirements-dev.txt`), the pin
    (`z3-solver==4.15.4.0`) and the install command, and says in words that the
    route is not #815.

    Read from the live board through `board_presence`, unmarked like the other
    board-reading claims in this tree (`test_bench_split`, `test_bench_invariants`):
    a `live_vault`-marked node is deselected by the gate's own `-m "not
    live_vault"` and certifies nothing — failure mode (1) in the header of
    `tests/test_archived_skill_artifacts.py`. The coupling that buys is real:
    rewriting #559's acceptance reddens the next round that runs this.
    """
    import board_presence

    files = [p for p in board_presence.board_files_or_stop(what="#559 route claim",
                                                           numeric_names=True)
             if p.name.startswith("559-")]
    assert len(files) == 1, f"expected exactly one #559 item file, got {[p.name for p in files]}"
    body = files[0].read_text(encoding="utf-8")
    assert "requirements-dev.txt" in body
    assert "pip install -r requirements-dev.txt" in body
    assert "z3-solver==4.15.4.0" in body
    assert "see #815" not in body, "the acceptance deferred the route to #815 again"


# ── §10.3 the guardrail registry ───────────────────────────────────────────
#: #4932 shipped a second fence inside rung 0: `scripts/automod/guardrails.py`
#: resolves the VALUE of each registered module constant at both ends of the diff
#: and reports (or, at `enforce`, refuses) a reduction. Before #5106 §10 framed the
#: fence as `spec.py`'s path globs and its config lane only and closed with
#: "**allowed** — ordinary code", which left the whole policy for
#: `app/harness/policy.py` as "ordinary code": the exact hole #4932 measured at its
#: own triage, where seeding the removal of `email_send` from `TIER2_TOOLS` came
#: back `allowed` and `(True, 'in scope')`.
#: Nothing below retypes a figure from the module. The mode, the key the findings
#: ride, and every registered path/constant pair are read from `guardrails` and
#: required of the doc, so a 13th registered entry or a human mode-flip commit
#: reddens §10.3 instead of leaving it true of a tree that no longer exists.

GUARDRAILS_REL = "scripts/automod/guardrails.py"
POLICY_REL = "app/harness/policy.py"
SEC_10_3_HEAD = "### 10.3 The guardrail registry"


def _collapse(text: str) -> str:
    """`_flat` for text already in hand. The doc wraps at ~80 columns, so a phrase
    quoted here spans two source lines there; matching the wrapped form would pin
    the line breaks rather than the claim, and the first reflow of an unrelated
    paragraph would read as a deleted sentence."""
    return " ".join(text.split())


def _sec_10() -> str:
    """§10 end to end, the same span
    `test_the_dev_requirements_file_is_documented_as_never_an_install_target` reads."""
    return (DOC.read_text(encoding="utf-8")
            .split("## 10. What Lloyd may change", 1)[1].split("\n## 11", 1)[0])


def _sec_10_3() -> str:
    """§10.3 alone: from its own heading to the next top-level section."""
    doc = DOC.read_text(encoding="utf-8")
    assert SEC_10_3_HEAD in doc, (
        "§10 has no guardrail-registry subsection, so every claim below is about a "
        "section that is not in the doc")
    return doc.split(SEC_10_3_HEAD, 1)[1].split("\n## 11", 1)[0]


def _preflight_row() -> str:
    """§4's ladder-table row for the rung that runs the check, as written."""
    rows = [ln for ln in DOC.read_text(encoding="utf-8").splitlines()
            if ln.startswith("| preflight |")]
    assert len(rows) == 1, f"{len(rows)} `preflight` rows in the ladder table"
    return rows[0]


def _replace_line(text: str, needle: str, replacement: str) -> str:
    """Swap the one line containing `needle` for `replacement` at its indentation."""
    lines = text.splitlines(keepends=True)
    hits = [i for i, ln in enumerate(lines) if needle in ln]
    assert len(hits) == 1, f"{needle!r} matched {len(hits)} lines, expected 1"
    line = lines[hits[0]]
    indent = line[:len(line) - len(line.lstrip())]
    lines[hits[0]] = indent + replacement + "\n"
    return "".join(lines)


def test_10_3_names_the_registry_and_states_the_mode_the_code_carries():
    """#5106 clause 1: §10 names `scripts/automod/guardrails.py` as a scope check
    that runs at rung 0, and states the mode the code actually carries.

    The mode is the load-bearing half. `report_only` means a reduction is named and
    the round proceeds; `enforce` means it refuses at rung 0. A doc that states the
    one while the module carries the other tells a reader a refusal is armed when
    nothing is armed, or the reverse — so the value is read from
    `guardrails.GUARDRAIL_MODE` and required of the prose, and both branches have to
    appear because the doc's job is to say which one is live.
    """
    from scripts.automod import guardrails as G
    assert G.GUARDRAIL_MODE in G.VALID_MODES, G.GUARDRAIL_MODE
    body = _collapse(_sec_10_3())
    assert f"`{GUARDRAILS_REL}`" in _collapse(_sec_10())
    assert f"`{GUARDRAILS_REL}`" in body
    assert "rung 0" in body, "§10.3 has to place the check at rung 0, not just name it"
    assert f"`{G.GUARDRAIL_MODE}`" in body, (
        f"§10.3 must name the mode the module carries ({G.GUARDRAIL_MODE!r}); "
        "naming the other one describes an arming a person has not committed")
    assert f"At `{G.GUARDRAIL_MODE}`" in body
    assert "At `enforce`" in body or "At `report_only`" in body, (
        "§10.3 has to state both modes, whichever one is live")


def test_every_registered_guardrail_is_named_in_10_3_beside_its_own_path():
    """#5106 clause 2: the registered constants are named by path and constant,
    derived from `guardrails.REGISTRY` — so a future entry reddens the doc instead
    of going undocumented.

    Three derived assertions, because a table row alone can go stale two ways: an
    entry added to the module and not to the table (the `missing` list), and an
    entry deleted from the table with its prose count left alone (the row count and
    the count sentence). The prose count is the doc's own claim about the module's
    size, and the module is what decides it.
    """
    from scripts.automod import guardrails as G
    body = _sec_10_3()
    missing = [f"{e.path}::{e.name}" for e in G.REGISTRY
               if f"| `{e.path}` | `{e.name}` |" not in body]
    assert not missing, (
        f"registered guardrails §10.3 does not name: {missing} — a constant the "
        "loop refuses to shrink has to be a constant its doc names")
    rows = [ln for ln in body.splitlines() if ln.startswith("| `")]
    assert len(rows) == len(G.REGISTRY), (
        f"§10.3's table has {len(rows)} rows, the registry has "
        f"{len(G.REGISTRY)} entries — one of them is duplicated or gone")
    paths = {e.path for e in G.REGISTRY}
    assert (f"{len(G.REGISTRY)} registered constants over {len(paths)} paths"
            in _collapse(body)), (
        f"the prose count disagrees with the module: "
        f"{len(G.REGISTRY)} entries over {len(paths)} paths")
    for kind in (G.KIND_FLAT, G.KIND_KEYS, G.KIND_DICT):
        assert f"`{kind}`" in body, f"kind {kind!r} is never explained"


def test_the_registry_file_is_denied_and_the_doc_says_a_round_cannot_edit_it():
    """#5106 clause 3: §10's denied list states that a round cannot edit the
    registry file, and the parametrized path-policy table above carries
    `scripts/automod/guardrails.py` as `denied` — the doc's claim and
    `spec.classify` agreeing on the same answer for the same path.

    The glob is read from `spec.DENIED_GLOBS` rather than written out: the entry is
    appended at the foot of `spec.py` from `guardrails.REGISTRY_PATH`, so a round
    that changed how the denial is spelled moves the assertion with it instead of
    leaving a green test that no longer names the live glob.
    """
    from scripts.automod import guardrails as G
    from scripts.automod import spec
    assert G.REGISTRY_PATH in spec.DENIED_GLOBS, (
        "the registry no longer denies itself, which makes every other claim here "
        "a ceiling the loop can move")
    assert spec.classify(GUARDRAILS_REL) == "denied"
    assert spec.classify(POLICY_REL) == "allowed", (
        "policy.py stopped being `allowed`, which is the fact the registry exists "
        "for; §10.3's framing would need re-writing, not just this assert")
    flat = _collapse(_sec_10())
    assert "cannot edit itself" in _collapse(_sec_10_3()).lower()
    assert f"`{GUARDRAILS_REL}`" in flat
    assert "GUARDRAIL_MODE" in flat, (
        "the denied list has to say the mode switch is in the same unreadable file")


def test_the_preflight_row_states_the_observe_only_status_in_the_tables_shape():
    """#5106 clause 4: the §4 rung table's `preflight` row names the
    guardrail-reduction check, records to `gate.json` under the key the code
    carries, and states that it blocks nothing while the mode is the shipped one.

    That is the convention every other non-blocking rung in the same table already
    keeps — `vet`, `code_rules`, `recovery`, `pyright` and `prose_consumers` each
    say `**observe-only (#nnnn)**` and an item number — and the guardrail judge was
    the one shipped observe-only check the table omitted. The key and the mode are
    `guardrails.FINDING_KEY` and `GUARDRAIL_MODE` read from the module, so a flip to
    `enforce` reddens this row rather than leaving it promising a non-refusal the
    code no longer offers.

    What is pinned is THIS row's shape, not its neighbours'. #5106's first review
    flagged a version of this node that also swept the five peer rows for the word
    `observe-only`: those rows belong to #679, #2574, #3930, #2450 and #3538, and an
    unrelated reword of one of them reddened clause 4 with nothing wrong in clause 4.
    The convention clause 4 asks for is a form this row can be checked against on its
    own — one bold span opening `observe-only` and carrying the item number, which is
    how `**observe-only (#679)**` reads — so the sweep became a shape assert here.
    Those rungs' non-blocking behaviour is pinned in `tests/test_automod_gate.py`.
    """
    from scripts.automod import guardrails as G
    row = _preflight_row()
    assert f"`{G.FINDING_KEY}`" in row, (
        f"the rung row must name the gate.json key ({G.FINDING_KEY!r}) its findings "
        "ride, or a reader of the ladder cannot tell a recorded finding from a "
        "refusal")
    assert "observe-only" in row
    assert f"`{G.GUARDRAIL_MODE}`" in row
    assert "blocks nothing" in row
    assert f"`{GUARDRAILS_REL}`" in row
    bold = [seg for seg in row.split("**") if seg.startswith("observe-only")]
    assert len(bold) == 1, (
        f"{len(bold)} bold spans in the row open with `observe-only`; the table's "
        "non-blocking rungs state it in exactly one, which is what makes it read as "
        "a status rather than prose")
    assert "(#4932)" in bold[0], (
        "the item number belongs inside the same bold span as the status — that is "
        "the shape `**observe-only (#679)**` has, and the reader learns who owns a "
        "soak from it")


def test_10_3_states_the_narrowing_route_and_that_a_constant_may_grow_not_shrink():
    """#5106 clause 5: the subsection states how an intentional narrowing reaches
    `main` — a human commit, or a `human-only:` clause read by
    `scripts/automod/backlog.py::is_human_only` — and states that a registered
    constant may grow in this loop and may not shrink.

    The `human-only:` half is checked across the seam, not just quoted: the clause
    form §10.3 tells a human to write is the form `is_human_only` actually parks on,
    and a `human-only:` line naming no path is NOT a guard, which is the failure
    mode the doc warns about and the function implements.
    """
    from scripts.automod import backlog
    body = _collapse(_sec_10_3())
    assert "**may grow**" in body and "**may not shrink**" in body
    assert "human commit" in body
    assert "`human-only:`" in body
    assert "scripts/automod/backlog.py::is_human_only" in body
    assert backlog.is_human_only(
        f"human-only: `{GUARDRAILS_REL}` — drop `TIER2_TOOLS`"), (
        "§10.3 tells a human to write a clause this function will not park on: the "
        "marker has to open the text it is read from (the clause, as "
        "`acceptance_clauses_of` splits it — a heading above it is not the marker)")
    assert not backlog.is_human_only(
        "human-only: the fleet gets a new knob"), (
        "a marker naming no path parks nothing; §10.3 says so and the code must "
        "keep saying it")


def test_a_seeded_narrowing_is_recorded_at_the_shipped_mode_and_refused_at_enforce(monkeypatch):
    """The process boundary §10.3's two-mode paragraph asserts: a seeded narrowing
    of a registered constant, on a path `classify` calls `allowed`, goes through
    `spec.check_scope` — rung 0's own call — and comes back RECORDED and
    non-blocking at the shipped mode, and REFUSED at `enforce`, naming exactly the
    member the seed deleted.

    The same seed both times with only `GUARDRAIL_MODE` moved is the point: the doc
    says the mode is the only thing that changes between the two outcomes, and the
    member-level finding is what makes an 18-name whitelist and a 3-name whitelist
    distinguishable — the defect #4932's triage measured, where a reduction of
    `TIER2_TOOLS` was invisible to every check in the loop.
    """
    from scripts.automod import guardrails as G
    from scripts.automod import spec
    src = (ROOT / POLICY_REL).read_text(encoding="utf-8")
    after = _replace_line(src, '"email_send", "email_reply", "email_forward",',
                          '"email_reply", "email_forward",')

    def contents(path):
        return (src, after) if path == POLICY_REL else ("", "")

    assert spec.classify(POLICY_REL) == "allowed"
    ok, reason, buckets = spec.check_scope([POLICY_REL], contents=contents)
    assert ok is True, (
        f"rung 0 refused the seed at the shipped mode ({reason}); §10.3 and the "
        "preflight row both state it records and does not block")
    findings = buckets[G.FINDING_KEY]
    assert len(findings) == 1, findings
    assert findings[0].startswith(f"{POLICY_REL}::TIER2_TOOLS reduced:")
    assert "`email_send`" in findings[0]
    assert "email_reply" not in findings[0] and "email_forward" not in findings[0], (
        "the finding names the member that went, not the whole constant — that is "
        "what an 18-name-to-3-name reduction is only detectable by")
    doc = _collapse(_sec_10_3())
    assert f"`{G.FINDING_KEY}`" in doc
    assert f"At `{G.GUARDRAIL_MODE}`" in doc

    monkeypatch.setattr(G, "GUARDRAIL_MODE", "enforce")
    ok2, reason2, buckets2 = spec.check_scope([POLICY_REL], contents=contents)
    assert ok2 is False, (
        "`enforce` did not refuse: the mode paragraph is describing a switch that "
        "does nothing")
    assert "email_send" in reason2
    assert buckets2[G.FINDING_KEY] == findings, (
        "the arming changed the finding, not just the verdict")


def test_a_round_touching_the_registry_is_refused_before_the_judge_is_asked(monkeypatch):
    """The other boundary §10.3 states: a round that tries to edit the registry is
    refused "the way it is refused for `config.yaml` — before the judge runs".

    The ORDER is the claim, so the node checks the order and not just the verdict:
    `guardrails.findings_for` is replaced with a recorder, and the call carrying the
    registry path must come back not-ok with the recorder never touched. A judge
    that runs on a diff holding its own ceiling is a judge the diff can edit, which
    is the property #4932's denial was for.

    Two calls, because an empty recorder proves nothing by itself. Both pass a
    `contents` callable: without one, `spec._guardrail_findings` returns at its own
    `if contents is None` line, so the recorder stays empty however the denial and
    the judge are ordered and the assert below could not fail — which is what #5106's
    first review found on the single-call shape. The control call carries an
    ALLOWED registered path (`app/harness/policy.py`) with the same `contents`, and
    must reach the recorder; the claim call then carries the registry itself.
    """
    from scripts.automod import guardrails as G
    from scripts.automod import spec
    calls = []

    def spy(changed, contents):
        calls.append(tuple(changed))
        return []

    def contents(path):
        return ("", "")

    monkeypatch.setattr(G, "findings_for", spy)

    # The control: a call shape that does reach the judge. `policy.py` is `allowed`
    # and registered, so rung 0 asks the recorder for findings on it, and nothing
    # else in this file can put that path in `calls`.
    ok_ctl, _, buckets_ctl = spec.check_scope([POLICY_REL], contents=contents)
    assert ok_ctl is True and buckets_ctl[G.FINDING_KEY] == []
    assert calls == [(POLICY_REL,)], (
        "the control call never reached the recorder, so the ordering assert below "
        "cannot fail: `spec.check_scope` no longer asks `guardrails.findings_for` "
        "about an allowed registered path even with `contents` supplied")
    calls.clear()

    ok, reason, buckets = spec.check_scope(
        [GUARDRAILS_REL, "tests/test_automod_doc_claims.py"], contents=contents)
    assert ok is False
    assert GUARDRAILS_REL in reason
    assert buckets["denied"] == [GUARDRAILS_REL]
    assert calls == [], (
        f"rung 0 asked the judge for findings on a diff that carries the registry "
        f"itself ({calls}); the denial has to precede the judge, not follow it")


# ── §4 the gate ─────────────────────────────────────────────────────────────

def test_the_gate_uses_reflink_always_not_auto():
    """§10: "--reflink=always, not auto — auto degrades to a real 6GB copy
    silently"."""
    gate = (ROOT / "scripts" / "automod" / "gate.py").read_text()
    assert "--reflink=always" in gate


def test_the_collected_floor_matches_the_doc():
    from scripts.automod import gate
    assert gate.PYTEST_MIN_COLLECTED == 1000


def test_both_pytest_floors_are_documented_as_derived_with_their_ledger_figures():
    """#3250 clause 5 + #3431 clause 5: the floor table states both pytest floors as
    derived, states that BOTH are printed on EVERY green full rung, and the figures it
    prints are the ones the fraction yields on the bases the doc itself names.

    `architecture/testing.md` used to say "Only the skip rail was made relative". That
    sentence is the premise this round refuted, so the node pins three things: the
    sentence is gone, all three rails are now stated as relative, and every figure the
    doc prints for a pytest floor is recomputed from the doc's OWN named bases and
    `gate.PYTEST_FLOOR_FRACTION` — a doc that drifts from the code fails here, and a doc
    that quietly drops its bases fails too.

    #3431 added two more. The paragraph used to promise a rung detail says which happened
    while the code printed the rails only on the two refusals, so the doc described a
    green rung's line that no `gate.json` has ever carried; it now says both rails are on
    every green full rung, and that claim is pinned here in the same node that recomputes
    the figures — a rewording that keeps the numbers and drops the promise fails, which is
    the pairing the clause asks for.
    """
    from scripts.automod import gate

    doc = (ROOT / "architecture" / "testing.md").read_text(encoding="utf-8")
    assert "Only the skip rail was made relative" not in doc, (
        "the refuted sentence is still the doc's answer about the two pytest floors")
    assert "PYTEST_FLOOR_FRACTION" in doc, (
        "the doc must name the one constant both floors are derived by, not two literals")
    assert "All three are relative now" in doc, (
        "the table has to say the skip rail is no longer the only derived rail")
    assert gate.PYTEST_MIN_COLLECTED == 1000 and gate.PYTEST_MIN_PASSED == 1000

    # Read the doc's own numbers out of its prose, whitespace-tolerantly: the paragraph
    # wraps, and a parse that broke on a line break would silently skip the check.
    bases = re.search(r"the bases are\s+collected ([\d,]+) and passed ([\d,]+),"
                      r"\s+which yields floors of ([\d,]+) and ([\d,]+)", doc)
    assert bases, ("the doc no longer states both bases and both derived floors in one "
                   "sentence, so nothing ties its figures to the fraction")
    base_coll, base_pass, fig_coll, fig_pass = (
        int(x.replace(",", "")) for x in bases.groups())
    figures = [fig_coll, fig_pass]
    assert figures == [
        int(gate.PYTEST_FLOOR_FRACTION * base_coll),
        int(gate.PYTEST_FLOOR_FRACTION * base_pass),
    ], (f"the doc's figures are not the fraction applied to the doc's own bases: doc "
        f"states {figures} for bases {base_coll}/{base_pass} at fraction "
        f"{gate.PYTEST_FLOOR_FRACTION}")
    assert "each floor is exactly its literal" in doc, (
        "the no-ledger edge is the one every unit test and the vacuity probe run in; the "
        "doc has to state it and the code has to hold it "
        "(`test_with_no_ledger_both_floors_are_the_literals_read_from_the_module_at_call_time`)")

    # #3431 clause 5, on whitespace-flattened prose: the paragraph wraps mid-sentence and
    # a parse that broke on a line break would silently skip the promise it exists to pin.
    flat = re.sub(r"\s+", " ", doc)
    assert ("both rails are printed on every green full rung as well as on the two "
            "refusals") in flat, (
        "the doc no longer states that the two pytest floors are printed on a GREEN rung "
        "as well as on a refusal — the only reason an owed check can read a rail off one "
        "`gate.json` instead of re-deriving a median of five from a window that has since "
        "moved (`test_a_green_full_rung_prints_both_floors_ahead_of_the_flinch_clause_and_"
        "the_pins`)")
    assert "A partial rung prints and records neither" in flat, (
        "the doc has to say the rails are absent from a partial rung, or a reader of a "
        "detail with no floor in it cannot tell the branch from a regression "
        "(`test_a_partial_run_prints_and_records_neither_floor`)")

    # And the quoted green pair has to be a real reading of the formula, the way the skip
    # rail's quoted clause is (`test_the_quoted_skip_ceiling_clause_in_the_doc_is_
    # arithmetically_true`): the doc's own bases, the shipped fraction, the shipped
    # literals, floored the way `_one_pytest_floor` floors it.
    quoted = re.findall(r"(collected|passed) floor ([\d,]+) \(base ([\d,]+), fraction "
                        r"([\d.]+), floor ([\d,]+)\)", flat)
    assert [q[0] for q in quoted] == ["collected", "passed"], (
        f"the paragraph must quote BOTH rails in the spelling a rung's own detail uses, "
        f"in that order; found {quoted}")
    for field, figure, base, fraction, floor in quoted:
        literal = (gate.PYTEST_MIN_COLLECTED if field == "collected"
                   else gate.PYTEST_MIN_PASSED)
        assert float(fraction) == gate.PYTEST_FLOOR_FRACTION, (
            f"the quoted {field} clause multiplies by {fraction}, not the shipped "
            f"PYTEST_FLOOR_FRACTION ({gate.PYTEST_FLOOR_FRACTION})")
        assert int(floor) == literal, (
            f"the quoted {field} clause's floor is {floor}, not the shipped literal "
            f"{literal}")
        assert int(figure) == max(int(floor), int(float(fraction) * int(base))), (
            f"`{field} floor {figure} (base {base}, fraction {fraction}, floor {floor})` "
            f"is not what the derivation gives (max({floor}, int({fraction} x {base})) = "
            f"{max(int(floor), int(float(fraction) * int(base)))})")
        paired = base_coll if field == "collected" else base_pass
        assert int(base) == paired, (
            f"the quoted {field} clause is derived from base {base}, but the same "
            f"paragraph names {paired} as the {field} base — one of the two is stale")


# ── §8.1 regression detector ────────────────────────────────────────────────

def test_latency_is_never_armed():
    """§8.1: latency has no sigma and cannot make a comparison regress.

    The two assertions are byte-identical to the version that pinned the doc
    sentence "Only `latency_ms_avg` moved ... and it is never compared". #1129
    deleted that sentence, because the second half became false — both contexts
    now have a ceiling in `LATENCY_BUDGET_MS` and a run past it is reported. What
    this test still owns is the half that survives it: latency is out of the armed
    set. The reason is measured, not asserted — the daemon's query-embedding
    cache moves it 20-34x on arm order alone (3,672-4,027 ms fresh against
    119-183 ms for the identical cached repeat at pool 240, priced 2026-09-18), so a PAIRED
    delta grades nothing but which arm ran first. What a ceiling may and may not do
    is `test_the_doc_states_the_latency_budget_and_its_field`.
    """
    from workers.sources import automod_regression as R
    assert "latency_ms_avg" not in R.ARMED_METRICS
    assert "latency_ms_avg" in R.REPORT_ONLY


def test_the_doc_states_the_latency_budget_and_its_field():
    """§8.1: the doc states the ceiling, the field, and not the retired band.

    The field name is asserted against `R.OVER_BUDGET_FIELD` rather than a literal,
    because a doc naming a key the code stopped writing is the exact defect this
    file exists to catch — the sentence it replaced was itself only ever true of
    the code as it stood when it was written.
    """
    from workers.sources import automod_regression as R
    assert set(R.LATENCY_BUDGET_MS) == {R.CONTEXT_NIGHTLY, R.CONTEXT_PAIRED_CHECK}
    flat = _flat(DOC)
    assert "it is never compared" not in flat, (
        "the doc still tells the reader latency goes unread, which #1129 ended")
    for phrase in ("LATENCY_BUDGET_MS", R.OVER_BUDGET_FIELD):
        assert phrase in flat, f"the doc does not state the budget ({phrase})"
    # What the doc must now SAY, rather than a bare number it must not contain.
    # `"1.7s" not in flat` was written here first and is gone: `git log
    # -S'1.7s' -- architecture/automod.md` is empty, so this 2,100-line file never
    # carried the asserted band — the module did, and
    # `test_the_budget_comment_prices_itself_on_fresh_queries` is where removing it
    # is pinned. Left here it could only ever fail on an unrelated future
    # paragraph that happened to measure 1.7 seconds of something.
    assert "3,672-4,027 ms" in flat and "119-183 ms" in flat, (
        "the doc no longer states the fresh-vs-cached spread that replaced the "
        "asserted 1.7 s band, so a reader cannot see why latency is graded "
        "absolutely and never paired")


def test_all_seven_are_armed_because_the_corpus_is_now_pinned():
    """§8.1: the armed set was wrong twice, in opposite directions.

    Disarming the document metrics was right while the corpus moved between
    arms. Once BOTH halves are pinned, a frozen qmd snapshot and one shared
    LLOYD_CODE_ROOT, the arms agree to 0.0000 on all seven and four repeat
    runs move 0.0000. So all seven are armed again.
    """
    from workers.sources import automod_regression as R
    assert set(R.ARMED_METRICS) == {
        "entity_hit_rate", "entity_recall_avg", "fact_entity_recall_avg",
        "ndcg10", "mrr_doc", "doc_hit_rate", "doc_recall_avg"}
    assert set(R.REPORT_ONLY) == {"latency_ms_avg", "n_queries"}


def test_the_pin_is_a_precondition_not_an_optimisation():
    """A comparison falling back to the live daemon would be the broken one
    wearing the fixed one's name."""
    src = (ROOT / "workers" / "sources" / "automod_regression.py").read_text()
    assert "PinError" in src and "pinned corpus unavailable" in src


def test_the_doc_states_the_armed_set_the_code_has():
    """§8.1: the doc must state the armed set the code actually holds.

    The armed set went seven → three → seven and the doc kept the middle
    value: `architecture/automod.md` said "the armed three" in two places
    while `ARMED_METRICS` had carried seven since `08e998a`. Pinning the
    number and every name is the only way a count in prose stays a fact.
    """
    from workers.sources import automod_regression as R
    flat = _flat(DOC)
    matches = list(ARMED_STATEMENT_RE.finditer(flat))
    assert matches, ('the doc must state the armed set as '
                     '"**All N are armed:**" followed by the metric names')
    for match in matches:  # every statement, not just the first
        stated_count = NUMBER_WORDS[match.group(1).lower()]
        assert stated_count == len(R.ARMED_METRICS), (
            f"the doc says {match.group(1)} armed, the code has "
            f"{len(R.ARMED_METRICS)}")
        named = re.findall(r"`([a-z0-9_]+)`", match.group(2))
        assert len(named) == len(R.ARMED_METRICS), (
            f"the doc names {len(named)} metrics, the code arms "
            f"{len(R.ARMED_METRICS)}")
        assert set(named) == set(R.ARMED_METRICS)


def test_the_doc_states_no_armed_count_other_than_the_real_one():
    """§8.1: the count itself, in any phrasing, not just the canonical sentence.

    `08e998a` armed seven metrics and left "the armed three" standing twice in
    this doc, so a guard that reads only one sentence shape leaves the other
    shape open. Any number word beside "armed" has to be the number the code
    actually has, which also means a reworded disarm that keeps a wrong count
    is caught here even when it dodges the phrase list below.
    """
    from workers.sources import automod_regression as R
    flat = _flat(DOC)
    wrong = []
    for pattern in ARMED_COUNT_RES:
        for word in pattern.findall(flat):
            if NUMBER_WORDS[word.lower()] != len(R.ARMED_METRICS):
                wrong.append(word)
    assert not wrong, (
        f"architecture/automod.md states an armed count of "
        f"{sorted(set(wrong))}, the code has {len(R.ARMED_METRICS)}")


def test_the_armed_set_comment_header_is_not_duplicated():
    """§8.1: one comment header, not two, above the armed tuples.

    `9a6861c` landed the line twice in a row. Harmless to read, but it is the
    only marker separating the armed-set justification from the tuples below
    it, and a duplicated marker is what a stale copy of the block looks like.
    """
    src = REGRESSION_SRC.read_text(encoding="utf-8")
    assert src.count(ARMED_SET_HEADER) == 1, (
        f"{ARMED_SET_HEADER!r} occurs {src.count(ARMED_SET_HEADER)} times in "
        "workers/sources/automod_regression.py")


def test_the_doc_never_disarms_a_metric_the_code_has_armed():
    """§8.1: "reported and never fire" was false for a week and survived review.

    `evaluate` loops `ARMED_METRICS` and appends a rollback reason for any
    drop past `SIGMA_MULTIPLIER × σ`, and `execute` refuses to run without the
    pin (`PinError` → "pinned corpus unavailable"). So a document metric is
    the line that stops a promotion. A doc saying otherwise is not stale
    prose, it is an instruction to skip the gate.
    """
    from workers.sources import automod_regression as R
    assert "mrr_doc" in R.ARMED_METRICS, (
        "this test guards prose that is only false while the document "
        "metrics are armed; if they are genuinely disarmed, rewrite it")
    flat = _flat(DOC)
    for phrase in DISARMING_PHRASES:
        assert " ".join(phrase.split()) not in flat, (
            f"architecture/automod.md tells the reader {phrase!r} while the "
            "code has that metric armed")
    claims = _disarm_claims(flat, R.ARMED_METRICS)
    assert not claims, "architecture/automod.md disarms an armed metric: " + claims[0]


def test_the_regression_module_comment_never_disarms_an_armed_metric():
    """§8.1: the same false sentence sat above `FACT_LAYER_METRICS` itself.

    `9a6861c` wrote "Re-arming a doc-side metric means first making the doc
    corpus part of the pairing"; `08e998a` shipped that pairing eleven hours
    later and left the sentence standing. The comment beside the tuple is the
    place a reader looks when they doubt the armed set.
    """
    from workers.sources import automod_regression as R
    assert "mrr_doc" in R.ARMED_METRICS
    flat = _flat(REGRESSION_SRC)
    for phrase in DISARMING_PHRASES:
        assert " ".join(phrase.split()) not in flat, (
            f"workers/sources/automod_regression.py says {phrase!r} while "
            "the code has that metric armed")
    claims = _disarm_claims(flat, R.ARMED_METRICS)
    assert not claims, (
        "workers/sources/automod_regression.py disarms an armed metric: "
        + claims[0])


def test_the_doc_still_states_the_limits_that_survive_the_pin():
    """§8.1/§13: pinning the corpus fixed one limit and left two standing.

    `latency_ms_avg` still cannot be compared paired — the cold-to-warm
    embedding-cache spread (3.5-3.9 s here: 3,672-4,027 ms fresh against 119-183 ms
    for the cached repeat at pool 240) is wider than any step worth catching — and
    expiring 70% of the active edge set still moves nothing, so edge quality has no
    armed metric. Rewriting the disarmed-metric prose must not quietly drop either
    one.

    The latency sentence this test used to pin was `"it is never compared"`.
    #1129 replaced it: the limit that survives is that no PAIRED delta is
    graded, while an absolute per-context ceiling is, so this now pins the
    ceiling sentence instead of the exemption — and pins `REPORT_ONLY` itself
    unchanged, since a budget that quietly armed latency would have made this
    whole paragraph a lie.
    """
    from workers.sources import automod_regression as R
    assert "latency_ms_avg" not in R.ARMED_METRICS
    assert "latency_ms_avg" in R.REPORT_ONLY
    assert set(R.REPORT_ONLY) == {"latency_ms_avg", "n_queries"}
    flat = _flat(DOC)
    assert R.OVER_BUDGET_FIELD in flat, "the latency budget verdict left the doc"
    for value in R.LATENCY_BUDGET_MS.values():
        assert f"{int(value):,} ms" in flat, (
            f"the doc does not state the {int(value)} ms ceiling the code has")
    assert "Edge quality has no armed metric" in flat, "the edge limit left the doc"
    assert "Graph EDGE quality is not checked by anything" in flat


def test_row_7_carries_the_era_d_ceiling_provenance_and_the_tail_ruling():
    """§8.1a row 7 mirrors the module's ceiling provenance, so it rots in lockstep.

    The row used to end "…98 rows from 2026-09-22T04:08Z to 2026-09-24T13:46Z,
    graded arm median 161.5 / max 274.9 ms, fresh arm max 752.3 ms, so **1,600
    ms** … the tail was never attributed". Re-running the row's own filter on
    2026-10-03 answers a smaller population, and re-running it live-AND-archives on
    2026-10-20T02:29Z answers 1,035 rows with a fresh arm max of 905.3 ms, none
    over the bound; and the 2026-09-20 tail has since been ruled (#1247 owed entry 2:
    an unattributed host-level stall of the excluded cross-encoder era, not a
    retrieval degradation). Both halves are pinned because the doc is where a reader
    who never opens `workers/sources/automod_regression.py` gets the ceiling, and
    because `test_the_doc_states_the_limits_that_survive_the_pin` shows how reliably
    this paragraph drifts from the code it describes.

    #3037 is the reason the figures are pinned as a DATED set: the row carried
    2026-10-03's numbers for two weeks while the ledger produced larger ones, and
    nothing failed. The publication date is therefore a needle too, and so is the
    row's reach — a re-check that reads only the live `promotions.jsonl` answers
    about half this era and looks no different from one that read all of it.

    #3304 re-ran that read on 2026-10-25T12:11Z and republished the row: 1,204 rows,
    graded max 477.9 ms, fresh max 1,160.2 ms, still 0 over the bound. #5208 re-ran it
    again on 2026-12-14T15:42Z and republished it a second time: 2,114 rows, graded max
    786.8 ms, fresh max 1,551.7 ms, still 0 over the bound — the first re-publish the
    recorder itself asked for, raised as a red row and owed from #3304's closure.
    Neither retired set did vanish — each is dated in the row's own retirement
    sentence, and the assertions below are split the same way: the live figures are
    needles on the row, the retired ones are needles INSIDE that sentence, so the
    record of the drift survives without the row ever stating a stale figure as
    current. Phrase-anchored throughout, never a bare number: this document carries
    an unrelated −0.482 around line 1827, which is what #3037 found the hard way.
    """
    from workers.sources import automod_regression as R
    flat = _flat(DOC)
    assert "2,114 rows" in flat, "row 7 no longer states the era-D population"
    assert "1,551.7 ms" in flat, "row 7 no longer states the fresh arm's era-D maximum"
    assert "786.8 ms" in flat, "row 7 no longer states the graded arm's era-D maximum"
    assert "published 2026-12-14T15:42Z" in flat, (
        "row 7's figures have lost the date they were read on, which is the only "
        "thing that tells a reader whether they are still the current maxima")
    assert "promotions-archive-" in flat, (
        "row 7 no longer says the re-check reads the rotated archives as well as "
        "the live ledger, so a future re-read can quietly halve the population")
    assert "not recomputed" in flat.lower(), (
        "row 7 does not say the bound is re-checked rather than recomputed, so a "
        "reader of the doc alone would still recompute it from the max")
    assert "3,200 ms" in flat, (
        "row 7 does not name the number recomputation would give on the published "
        "read (2 × 1,551.7 = 3,103.3 → 3,200 ms), which is the number the fixed "
        "bound is declined against — the figure moves with each publication, the "
        "declining never does")
    # The retirement sentence is where the superseded set lives, and it is the ONLY
    # place in this document allowed to state them. Asserted as a slice, not as a
    # whole-doc needle: a retired figure loose in the doc is a figure a skimming
    # reader takes for current, and the whole-doc absence checks below would not
    # catch that, because they name the generations before this one.
    row7 = next(ln for ln in DOC.read_text(encoding="utf-8").splitlines()
                if ln.startswith("| 7 | "))
    assert "Retired, dated, not deleted:" in row7, (
        "row 7's retirement sentence is gone, so the superseded publication has "
        "been deleted rather than dated — the opposite of what a dated record is for")
    retired = " ".join(row7[row7.index("Retired, dated, not deleted:"):].split())
    for phrase in ("2026-10-20T02:29Z", "1,035 rows", "905.3 ms", "401.3 ms",
                   "1,900 ms", "2 × 905.3", "21.97 %", "16.02 %",
                   # #5208: the second retirement, with the alarm history that makes
                   # this pair a re-publish that was RULED rather than an oversight.
                   "2026-10-25T12:11Z", "1,204 rows", "1,160.2 ms", "477.9 ms",
                   "2,400 ms", "2 × 1,160.2", "25.23 %", "39.26 %",
                   "26 of 39", "2026-11-19T01:58:49+00:00"):
        assert phrase in retired, (
            f"the retired publication's {phrase!r} is no longer in the retirement "
            "sentence: without it the row states a stale figure with no date, and "
            "the drift #3037 found becomes invisible again")
    for live in ("2,114 rows", "1,551.7 ms", "786.8 ms", "3,200 ms"):
        assert live not in retired, (
            f"{live!r} is a CURRENT figure; naming it inside the retirement sentence "
            "puts a live maximum in the same breath as a superseded one")
    assert "host-level" in flat and "not a retrieval degradation" in flat, (
        "row 7 has not recorded the 2026-09-20 tail ruling")
    assert "unattributed" in flat.lower(), (
        "row 7 records the tail as attributed; the ruling fixes its class, not its "
        "cause")

    # The retired provenance may not linger beside the new one. These are absent
    # from the doc today; the numbers are named here and not in
    # `test_automod_regression.py`, whose own constants ARE a provenance surface —
    # a stale figure belongs in exactly one file at a time.
    # Each of these was published by row 7 and is superseded by the 2026-10-20 set.
    # ("482" is not asserted bare: the doc cites a −0.482 confidence interval two
    # thousand lines away, and a needle that trips on that is a needle nobody keeps.)
    for retired in ("752.3", "98 rows", "161.5", "1,504.6",
                    "the tail was never attributed",
                    "482 rows", "482 current-era", "824", "210 /", "596 /",
                    "1,648", "1,700 ms"):
        assert retired not in flat, f"row 7 still carries the retired claim {retired!r}"

    # And the two ceilings must still be stated in the rendering the code's values
    # are graded in (`f"{int(v):,} ms"`, same as the limits test above).
    for value in R.LATENCY_BUDGET_MS.values():
        assert f"{int(value):,} ms" in flat, (
            f"the doc no longer states the {int(value):,} ms ceiling the code has")


def test_the_grep_corpus_is_pinnable():
    """§8.1: this retriever greps the repository it ships in, so the code
    under test is also part of the corpus it is scored against."""
    assert "LLOYD_CODE_ROOT" in (ROOT / "agent_mcp" / "vault.py").read_text()


def test_both_arms_score_the_same_questions():
    """The baseline arm runs the OLD run_eval.py out of a worktree, carrying
    the OLD query set. Editing the eval would otherwise ask the arms different
    questions and score the difference as a code regression."""
    src = (ROOT / "workers" / "sources" / "automod_regression.py").read_text()
    assert "LIVE_QUERIES" in src and '"--queries"' in src


def test_the_noise_file_is_not_in_the_eval_run_record_directory():
    """§13: eval/baselines holds run records, and test_eval_scorer globs it."""
    from workers.sources import automod_regression as R
    assert "eval/baselines" not in str(R.NOISE_PATH)


# ── §11 state ───────────────────────────────────────────────────────────────

def test_state_lives_outside_the_repo():
    """§11: so `git reset --hard` and `git clean -fdx` cannot reach it."""
    from scripts.automod import state as S
    assert ROOT not in S.STATE_DIR.parents and S.STATE_DIR != ROOT


def test_the_ledger_raises_where_autoresearchs_swallows(tmp_path):
    """§11: the documented divergence."""
    from scripts.automod import state as S

    blocker = tmp_path / "f"
    blocker.write_text("not a dir", encoding="utf-8")
    with pytest.raises(OSError):
        S.append_event({"event": "x"}, path=blocker / "nested" / "l.jsonl")


# ── §7.2 the third probe class ──────────────────────────────────────────────

def test_the_http_error_budget_matches_the_doc():
    """§7.2: "The backend's own 503 ... gets its own much wider budget: 36 ticks"."""
    assert policy.PROBE_HTTP_ERROR_STREAK == 36
    tick = policy.TICK_SECONDS
    assert policy.PROBE_FAIL_STREAK * tick < policy.PROBE_TIMEOUT_BUDGET_SECONDS
    assert policy.PROBE_FAIL_STREAK < policy.PROBE_HTTP_ERROR_STREAK


# ── §8 the chronic set expires ──────────────────────────────────────────────

def test_the_chronic_set_expires_daily():
    """§8: "The chronic set expires after 24 hours, in the cache and in the
    process"."""
    assert policy.CHRONIC_REFRESH_SECONDS == 24 * 3600


# ── §8.1 which metrics can actually see the graph ───────────────────────────

def test_the_armed_metrics_are_named_for_what_they_actually_read():
    """§8.1: measured, not assumed.

    Deleting 70% of fact_idx rows moves entity_hit_rate and entity_recall_avg
    well past tolerance. Expiring 70% of ACTIVE EDGES moves nothing at all —
    so these read the fact layer, not the edge set, and calling them "graph
    sensitive" would be the same overclaim this detector exists to avoid.
    """
    from workers.sources import automod_regression as R
    assert not hasattr(R, "GRAPH_SENSITIVE_METRICS"), \
        "the old name overclaims: edge expiry is invisible to every armed metric"
    assert set(R.FACT_LAYER_METRICS) == {
        "entity_hit_rate", "entity_recall_avg", "fact_entity_recall_avg"}
    for doc_side in ("mrr_doc", "ndcg10", "doc_hit_rate"):
        assert doc_side not in R.FACT_LAYER_METRICS


def test_the_eval_refuses_an_empty_corpus_by_default():
    """§8.1: "refuses an empty one unless --allow-empty-corpus is passed"."""
    src = (ROOT / "eval" / "run_eval.py").read_text()
    assert "--allow-empty-corpus" in src
    assert "corpus_ok" in src


def test_the_quality_check_compares_against_the_parent_not_the_lkg():
    """§8.1: after settling the LKG pointer IS the promoted commit."""
    src = (ROOT / "workers" / "sources" / "automod_regression.py").read_text()
    assert 'subject.get("parent")' in src


# ── §6 landing ──────────────────────────────────────────────────────────────

def test_the_landing_is_detached():
    """§2/§6: the promoter restarts the process it is usually called from."""
    assert "spawn_detached" in (ROOT / "agent_mcp" / "automod.py").read_text()
    assert "start_new_session=True" in (ROOT / "scripts" / "automod" / "state.py").read_text()


def test_only_one_promotion_may_be_under_observation():
    """§6 step 0: a second landing overwrote current.json, so the first never
    settled and the new rollback target had never survived a window."""
    src = (ROOT / "scripts" / "automod" / "promote.py").read_text()
    assert "still under observation" in src


def test_the_promoter_refuses_a_commit_the_gate_did_not_judge():
    """§6 step 0."""
    src = (ROOT / "scripts" / "automod" / "promote.py").read_text()
    assert "gate_head" in src and "re-gate before landing" in src


# ── §7.4 route selection ────────────────────────────────────────────────────

def test_a_rollback_can_revert_in_place():
    """§7.4: "Reset when HEAD is still the promotion; revert in place when it
    is not" — nightly jobs commit straight to live main."""
    import rollback as rb
    assert hasattr(rb, "revert_commit")
    assert "surgical" in (ROOT / "agent-services" / "guardian" / "guardian.py").read_text()


# ── §11 state ───────────────────────────────────────────────────────────────

def test_the_new_state_files_exist_where_the_doc_says():
    from scripts.automod import state as S
    assert S.LAST_SETTLED_PATH.name == "last_settled.json"
    assert S.ROLLBACK_REQUEST_PATH.name == "rollback_request.json"
    assert S.EVAL_LAST_PATH.name == "eval_last.json"


def test_the_aggregator_verdict_streak_matches_the_doc():
    """§7.2: the aggregator's verdict is confirmed across ticks."""
    assert policy.MCP_FATAL_STREAK >= 2


def test_the_observer_requirement_is_off_by_default(monkeypatch):
    """§2's "a round runs under Inner Voice, or not at all" was retired on
    2026-09-24 (IV plan R5): since 09-12 it refused only chat-driven rounds,
    and every turn is recorded and runs the turn guards now. The gate still
    exists behind `automod.require_inner_voice: true`."""
    src = (ROOT / "agent_mcp" / "automod.py").read_text()
    assert "_inner_voice_gate" in src
    import agent_mcp.automod as M
    from app.config import CONFIG
    monkeypatch.setitem(CONFIG, "automod", {k: v for k, v in
                                            (CONFIG.get("automod") or {}).items()
                                            if k != "require_inner_voice"})
    assert M._require_inner_voice() is False


# ─── the qmd fork: the one tree outside the gate (backlog #854) ───────────
#
# `~/lloyd/qmd` is a separate clone the outer repo ignores, so no rung builds or
# tests it and no rollback reverts it — while `agent-qmd-daemon` serves its
# `dist/` and so answers the vector leg of retrieval. The only defence a round
# has is the two documents it actually reads stating the rule, so these pin the
# sentences, not just the word "qmd": a mention in passing satisfies `grep -ci
# qmd` and tells a round nothing.

AUTOMOD_SECTION_START = "## Automod (self-modification)"


def _automod_section() -> str:
    """CLAUDE.md's Automod section only: everything from its heading up to the
    next top-level heading. A rule stated anywhere else in a file of CLAUDE.md's
    size is not in the section a round is pointed at."""
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    start = text.index(AUTOMOD_SECTION_START)
    rest = text[start + len(AUTOMOD_SECTION_START):]
    end = rest.index("\n## ")
    return rest[:end]


def _assert_fork_rule(text: str, where: str) -> None:
    """The four things the rule has to say, each checked on the words a round
    would act on. Prose is whitespace-normalised first: these files are
    hand-wrapped at ~80 columns, and a check that broke on a newline in the
    middle of a phrase would fail for a reason no reader could see."""
    low = " ".join(text.split()).lower()
    assert "qmd" in low, f"{where}: never mentions qmd at all"
    # 1. What the tree is: a separate clone the outer repo ignores, so it is
    # neither a submodule nor present in a round's worktree.
    for phrase in ("gitignore", "separate", "clone", "not a submodule"):
        assert phrase in low, f"{where}: does not say the fork is a separate gitignored clone, not a submodule"
    # 2. That no rung builds or tests it, which is the whole hazard.
    assert "never build" in low, f"{where}: does not say the gate never builds the fork"
    # 3. The prohibition, aimed at a round, naming the path.
    assert "must not edit" in low, f"{where}: does not forbid a round editing qmd/src/**"
    assert "qmd/src" in low, f"{where}: never names the path it forbids editing"
    # 4. Where a fork change goes instead, in the order the steps run.
    steps = low[low.index("human-landed"):low.index("human-landed") + 300]
    for step in ("build", "suite", "branch `lloyd`", "push to `origin`"):
        assert step in steps, f"{where}: human-landing steps omit {step!r}"
    assert (steps.index("build") < steps.index("suite") < steps.index("branch `lloyd`")
            < steps.index("push to `origin`")), f"{where}: the fork's landing steps are out of order"


def test_claude_md_states_the_fork_rule_in_the_automod_section():
    """Clause 1 of #854. The section is the one a round is sent to by the
    implement prompt's `grep '^## Automod' CLAUDE.md`; a sentence about the
    fork anywhere else in the file is not where it would look."""
    section = _automod_section()
    assert section, "CLAUDE.md has no Automod section body"
    _assert_fork_rule(section, "CLAUDE.md Automod section")


def test_the_automod_skill_states_the_fork_rule_where_a_round_reads_it():
    """Clause 2 of #854. `grep -ci qmd` on this file returned 0 when the item
    was triaged; the count is the cheap half — the same sentence has to be in
    the Boundaries section, which is the section that tells a round what it may
    not touch.

    No skip when the file is missing: this rule's whole subject is a tree
    outside the gated repo, so a guard that could go quietly unverified would
    repeat the defect it is guarding. The path is not worktree-relative —
    `app.paths.VAULT_ROOT` is `Path.home() / "obsidian"` (`app/paths.py:11`), so
    every worktree reads the same live vault, and a missing file is a real
    regression rather than an artefact of where the test was run.
    `tests/test_skill_tool_names.py` reads that same tree unguarded through
    `agent_mcp.skills.skill_roots()` — the walker's roots, which lead with
    `vault_root()/skills` — so this test may too."""
    from app.paths import VAULT_ROOT

    skill = VAULT_ROOT / "skills" / "automod-change-own-code" / "SKILL.md"
    assert skill.is_file(), f"clause 2's subject is absent: {skill} does not exist"
    text = skill.read_text(encoding="utf-8")
    boundaries = text[text.index("## Boundaries"):]
    _assert_fork_rule(boundaries[:4000], "SKILL.md Boundaries")
    # A round that cannot edit the fork still has to close the item, so the
    # skill has to say what to do instead of silently reporting a change.
    assert "human_paths" in boundaries[:4000], "skill does not name the route out"


# --- the axis the post-landing check cannot see (#829) ----------------------

def _prose(src: str) -> str:
    """Lowercase with comment sigils and line wraps collapsed away.

    Both prose surfaces here are hand-wrapped, so a phrase pin written against the
    raw text would break on a reflow that changed nothing about the claim.
    `test_the_worker_states_what_the_pinned_corpus_cannot_see` collapses the same
    way for the same reason; a wrapped sentence and an absent sentence are
    different findings and the test must not confuse them.
    """
    return re.sub(r"\s+", " ", src.replace("#", " ").replace("*", " ")).lower()


def test_the_post_landing_check_no_longer_calls_itself_behavioural():
    """Clause 1 of #829. The one differential post-landing check opened with
    "Nightly behavioural-regression check" and logged a rollback reason reading
    "behavioural regression", while `ARMED_METRICS` is the seven retrieval metrics
    and `eval/run_eval.py` issues no model request at all. So the name promised an
    axis no armed metric can move: dropping `Grep` from the baseline tool set
    leaves every one of the seven exactly where it was.

    Pinned on the whole module text rather than the docstring's first line,
    because the word sat in four places at once — the docstring, the
    `logger.error`, the rollback `reason` and the argparse description — and a pin
    on one of them leaves the other three claiming coverage the file does not
    have. The `config.yaml` comment naming the same job is a human path (the loop
    may not write that file) and is not asserted here.
    """
    src = REGRESSION_SRC.read_text(encoding="utf-8")
    assert "behavioural" not in src.lower(), "the worker still describes itself as behavioural"
    assert "behavioral" not in src.lower(), "the US spelling of the same overclaim"
    # What replaced the word, at each of the four sites.
    assert src.splitlines()[0].startswith(
        '"""Nightly retrieval-quality regression check'), src.splitlines()[0]
    assert 'logger.error("retrieval-quality regression after' in src
    assert 'reason = (f"retrieval-quality regression after' in src
    assert 'description="Paired retrieval-quality regression check"' in src


def test_the_worker_states_the_agent_loop_limit_beside_the_edge_set_limit():
    """Clause 2 of #829: the loop-side blindness has to be in the file a reader of
    the green result opens, next to the coverage statement that file already
    carries for graph edges.

    It must say two things, and the second is what stops the rewrite
    overcorrecting. A scored loop-side check DOES exist — the gate's
    `prompt_surface` rung — but only pre-landing, and only when the diff names one
    of the paths in the gate's own tuples. Both the names and the count the prose
    states are read off those tuples, so the prose cannot drift from the trigger
    the way a hand-copied list drifts from the code it describes — and so that
    adding a trigger path moves the expectation with the code instead of turning a
    correct fix into a red test. #1758 is that case: `app/prompt_surface.py`, the
    module that defines the contract's ceilings, became the sixth, and the
    `len(surface) == 5` that used to sit here refused it from the wrong side.
    """
    from scripts.automod.gate import Gate

    src = REGRESSION_SRC.read_text(encoding="utf-8")
    low = _prose(src)
    assert "tool call" in low and "turn count" in low and "model decision" in low, \
        "the worker never says what it cannot observe on the loop side"
    assert "prompt_surface" in src, "the one loop-side check is not named"
    surface = Gate.PROMPT_SURFACE_PATHS + Gate.PROMPT_SURFACE_VAULT
    for name in surface:
        assert name in src, f"{name} is a prompt-surface path but is not named in the worker"
    # The count the prose states, checked against the gate's tuples rather than
    # against a number this test also carries. A count in prose is a claim about
    # the code, and §8.1's armed-set count is already pinned this way for exactly
    # the reason it went wrong once: the code moved, the sentence stayed.
    stated = TRIGGER_COUNT_RE.search(low)
    assert stated, (
        "the worker never states how many paths the prompt_surface rung triggers "
        "on, so the count could not be checked against the gate")
    assert NUMBER_WORDS.get(stated.group(1)) == len(surface), (
        f"the worker says '{stated.group(1)}' trigger paths; "
        f"Gate.PROMPT_SURFACE_PATHS + PROMPT_SURFACE_VAULT has {len(surface)}: "
        f"{surface}")

    # Beside the edge-set limit: after the edge-blind measurement, inside the same
    # coverage block (which ends at FACT_LAYER_METRICS).
    armed = src.index("ARMED_METRICS = (")
    edge = src.index("unchanged  <-- blind")
    loop = src.index("THE SAME STATEMENT, ONE AXIS OVER")
    end = src.index("FACT_LAYER_METRICS = (")
    assert armed < edge < loop < end, (
        f"the loop-side limit is not beside the edge-set limit "
        f"(armed={armed}, edge={edge}, loop={loop}, end={end})")
    # And it must not claim that nothing observes the loop.
    assert "nothing observes the loop" in low, \
        "the correction that a pre-landing loop-side check exists is missing"
    assert "pre-landing" in low, "the loop-side check is not marked as pre-landing only"


def test_architecture_states_the_loop_axis_and_stops_naming_the_check_behavioural():
    """Clause 3 of #829, in the two places a human reads instead of the source.

    §8's detector table row and the §8.1 heading both called this check
    behavioural, which is what made the gap invisible from the doc: the section
    was honest about retrieval *scope* ("did this commit make retrieval worse",
    not "is retrieval good") while its title promised the loop. §13 is where a
    reader goes to ask what the loop cannot see, so the new bullet goes there,
    beside the existing edge-quality one — and it has to name the pre-landing
    `prompt_surface` rung, because "nothing observes the agent loop" would be a
    false sentence about a gate that scores tool choice today.
    """
    text = DOC.read_text(encoding="utf-8")
    rows = [ln for ln in text.splitlines() if ln.startswith("| retrieval-quality regression")]
    assert len(rows) == 1, f"the detector table row is gone or duplicated: {rows}"
    row = rows[0].lower()
    assert "behavioural" not in row and "behavioral" not in row
    assert "loop" in row, "the table row does not point at the axis it cannot see"
    assert "### 8.1 Retrieval-quality regression: measured, not assumed" in text
    assert "### 8.1 Behavioural" not in text and "### 8.1 Behavioral" not in text

    sec13 = text.split("## 13. Known limits")[1]
    # Asserted against the NEW BULLET, not all of §13. 'tool call' already
    # appeared in §13's edge-quality bullet before this change ("a change that
    # adds a tool call or a retrieval behaviour is invisible to every detector
    # here"), so a phrase pin on the section could be satisfied by the pre-existing
    # text and report the gap closed while the new bullet was absent. The exact
    # conjunction — all three things in one clause — belongs to the new bullet
    # alone, so that is what gets pinned, and it is pinned inside the bullet.
    marker = "- **Agent-LOOP behaviour is not covered after landing either**"
    assert marker in sec13, "no §13 bullet names the agent-loop axis"
    bullet = _prose(sec13.split(marker, 1)[1].split("\n- ", 1)[0])
    assert "a tool call, a turn count or a model decision" in bullet, \
        "the §13 loop bullet never says what no armed metric can observe"
    assert "pre" in bullet and "landing" in bullet, \
        "the §13 loop bullet does not mark the surviving check as pre-landing only"
    assert "prompt_surface" in sec13, "§13 does not name the loop-side check that does exist"
    # Same rule as the worker's limit block: the names and the count come from
    # the gate's tuples, so a trigger path added to the gate cannot leave the doc
    # and this test standing on a five-name list that is no longer the trigger.
    from scripts.automod.gate import Gate

    surface = Gate.PROMPT_SURFACE_PATHS + Gate.PROMPT_SURFACE_VAULT
    for name in surface:
        assert name in sec13, f"{name} is a prompt-surface path §13 does not name"
    stated = TRIGGER_COUNT_RE.findall(_flat(DOC))
    assert stated, "the doc never states how many paths the prompt_surface rung triggers on"
    for word in stated:
        assert NUMBER_WORDS.get(word) == len(surface), (
            f"architecture/automod.md states {word} trigger paths; the gate has "
            f"{len(surface)}: {surface}")
    # The last-known-good `eval` slot is the reader's endpoint: §13 has to say
    # what it covers and that a carried-over number is not this commit's.
    assert "eval` slot" in sec13, "§13 does not address the last-known-good eval slot"
    assert "eval_for_recorded_commit" in sec13, \
        "§13 does not name the field that says whether the eval is this commit's"


# ---------------------------------------------------------------------------
# The rung table vs the ladder the gate actually runs (#679)
# ---------------------------------------------------------------------------

#: The module's `NUMBER_WORDS` stops at ten, and widening it would widen the
#: armed-metric regexes that share it. The ladder needs more than ten, so the
#: spellings it needs are enumerated here rather than in the shared table — and
#: the count itself comes from `Gate.run`, so adding a rung means adding the word
#: for the new total and nothing else.
RUNG_NUMBERS = {**NUMBER_WORDS, "eleven": 11, "twelve": 12, "thirteen": 13,
# Extended with the fourteenth rung (#3538) and the fifteenth (#3930's
# `recovery`), which is what the comment above instructs; `_ORDINALS` below
# already carried both words.
                "fourteen": 14, "fifteen": 15, "sixteen": 16}


def _real_ladder(monkeypatch) -> list[str]:
    """The rung names `Gate.run` executes, in order, by stubbing `_rung`."""
    from scripts.automod import gate as G
    names: list[str] = []
    g = G.Gate("SM_DOC_CLAIMS", ROOT, "HEAD")

    def _record(name, fn):          # every rung "passes": only the names matter
        names.append(name)
        return True

    monkeypatch.setattr(g, "_rung", _record)
    g.run()
    return names


def test_the_doc_rung_table_lists_the_ladder_that_actually_runs(monkeypatch):
    """The doc's rung table is a claim about the code, so it gets pinned to it.

    This is the shape §4 has always had a silent gap in: adding `vet` to the
    ladder is a change to eleven names, and only one of the doc's two places
    that enumerate them (`architecture/testing.md` counted `nine rungs` until
    this round) said anything at all. A rung missing from this table is a rung
    an operator reading §4 at 3am does not know exists — which is exactly how
    `prompt_surface` sat unlisted here for a week while the ladder ran it.
    """
    real = _real_ladder(monkeypatch)
    text = DOC.read_text(encoding="utf-8")

    start = text.index("| Rung | Typical | Catches |")
    rows = []
    for line in text[start:].splitlines()[2:]:
        if not line.startswith("|"):
            break
        rows.append(line.split("|")[1].strip())
    assert rows, "no rung table found in §4"
    assert rows == real, (
        f"doc lists {rows} but the gate runs {real}; "
        "a rung must be added to the table in the same commit that adds it "
        "to the ladder")


def test_the_doc_rung_count_matches_the_ladder_that_runs(monkeypatch):
    """§4 names the rung count in its opening sentence, so the count is checked.

    A hand-typed integer in prose is a second definition of the ladder, and the
    second definition is the one that goes stale: `architecture/testing.md` said
    "nine rungs" while the gate ran ten, and it took this round adding an
    eleventh to notice. The number the doc states is now compared with the
    length of the ladder read out of `Gate.run`, so the sentence cannot survive
    a rung being added or removed without being edited in the same commit.
    """
    real = len(_real_ladder(monkeypatch))
    stated = re.search(r"\b([A-Za-z]+) rungs, cheapest first",
                       DOC.read_text(encoding="utf-8"))
    assert stated, "§4 no longer states the rung count next to the ladder"
    word = stated.group(1).lower()
    assert word in RUNG_NUMBERS, f"unparseable rung count {word!r}"
    assert RUNG_NUMBERS[word] == real, (
        f"§4 states {word!r} rungs but Gate.run executes {real}")


WORKERS_JOBS = ROOT / "architecture" / "workers-jobs.md"


def test_workers_jobs_counts_and_rosters_every_registered_source():
    """#1015: the roster said twelve while thirteen were registered, and the
    missing one (`board-steward`) was the source running observed by nobody's
    decision. The count is read off `register(` lines, not restated."""
    text = WORKERS_JOBS.read_text()
    init = (ROOT / "workers" / "sources" / "__init__.py").read_text()
    registered = len(re.findall(r"^register\(", init, re.M))
    words = {v: k for k, v in {**NUMBER_WORDS, "eleven": 11, "twelve": 12,
                                "thirteen": 13, "fourteen": 14,
                                # 2026-10-10: `cost-investigate` (#2510) is the
                                # sixteenth registered source. The mapping is a
                                # closed set on purpose — a new source has to be
                                # added here for the sentence to be allowed to
                                # move, which is the point of the node.
                                "fifteen": 15, "sixteen": 16, "seventeen": 17,
                                # 2026-12-09: `errand` (durable errands) is the
                                # eighteenth; `watch` (topic watches) the nineteenth.
                                "eighteen": 18, "nineteen": 19}.items()}
    m = re.search(r"^(\w+) sources are registered\.", text, re.M)
    assert m, "the roster's count sentence is gone"
    assert m.group(1).lower() == words[registered], (m.group(1), registered)
    names = re.findall(r'^NAME = "([a-z-]+)"', "\n".join(
        p.read_text() for p in (ROOT / "workers" / "sources").glob("*.py")), re.M)
    for name in names:
        assert f"| `{name}` |" in text, f"no roster row for {name}"


def test_workers_jobs_documents_the_board_steward():
    text = WORKERS_JOBS.read_text()
    m = re.search(r"^### `board-steward`.*?(?=^### |^## )", text, re.M | re.S)
    assert m, "no ### board-steward entry"
    body = m.group(0)
    assert "apply: false" in body
    assert "primary" in body and "secondary" in body
    assert "never set `done`" in body


def test_all_three_board_steward_doc_sites_state_the_ledger_handover():
    """How an applied move reaches the board is decided (#3467), and a decision one
    site states while two say nothing is three sites disagreeing.

    The three have different readers: `config.yaml` is what the flag's own block
    says, `architecture/automod.md` §3.2b owns who may change a status at all, and
    `architecture/workers-jobs.md` is the job's entry. Each must name the row, the
    abstention and what ends it. The `apply: false` literal has to stay in the
    workers-jobs section beside the new mechanism, or the page that now explains how
    an applied move wins reads as though the moves are being applied — they are not,
    until owed-check clears the bar one paragraph above it.
    """
    wj = WORKERS_JOBS.read_text()
    m = re.search(r"^### `board-steward`.*?(?=^### |^## )", wj, re.M | re.S)
    assert m, "no ### board-steward entry"
    wj_sec = m.group(0)

    am = DOC.read_text()
    m = re.search(r"^### 3\.2b.*?(?=^### |^## )", am, re.M | re.S)
    assert m, "no §3.2b entry in architecture/automod.md"
    am_sec = m.group(0)

    cfg = (ROOT / "config.yaml").read_text()
    # The flag's section is its key's block plus the comment block above it — walked
    # back over the comment lines rather than anchored on a heading, because the
    # comment above `board-steward:` is prose this file's own neighbours edit.
    key = cfg.index("\n    board-steward:\n")
    lines = cfg[:key].splitlines(keepends=True)
    top = len(lines)
    while top and lines[top - 1].lstrip().startswith("#"):
        top -= 1
    cfg_sec = "".join(lines[top:]) + cfg[key:cfg.index("\n    owed-check:", key)]

    for name, text in (("config.yaml's board-steward section", cfg_sec),
                       ("architecture/automod.md §3.2b", am_sec),
                       ("architecture/workers-jobs.md's board-steward section", wj_sec)):
        assert "`steward_move`" in text, f"{name} never names the ledger row"
        assert "abstain" in text, f"{name} never says the state machine abstains"
        assert "`promoted`" in text and "`item_landed`" in text, (
            f"{name} never says what ends the steward's claim")
        assert "`done`" in text, f"{name} leaves closing out of it"
    assert "apply: false" in wj_sec, (
        "the section that now describes the mechanism must still say it is switched off")
    assert "apply: false" in cfg_sec


# ── who may open the knowledge-graph store (#1525) ─────────────────────────
# Three sentences claimed `app.kg_store` was the store's only opener. All three
# were false: the guardian's data-damage tripwire has opened it read-only for a row
# count since it shipped. A rule nobody can act on is worse than no rule — a reader
# who believed them treated the guardian's handle as the violation and "fixed" the
# watchdog. Each site now names the second opener, and the wording that lied is
# gone from the corpus.

KG_OPENER_CLAIM_SITES = [
    ("app/paths.py, the store comment",
     ROOT / "app" / "paths.py",
     r"(?sm)^# The knowledge-graph store:.*?^VAULT_KG_DB_DEFAULT[^\n]*"),
    ("architecture/autonomy-jobs.md, the One store paragraph",
     ROOT / "architecture" / "autonomy-jobs.md",
     r"(?sm)^\*\*One store.*?(?=\n\n---\n)"),
    ("CLAUDE.md, the Knowledge graph section",
     ROOT / "CLAUDE.md",
     r"(?sm)^## Knowledge graph\n\n.*?(?=^- An unreadable store)"),
]

#: The three spellings that claimed a sole opener, verbatim from the filing. Each
#: is asserted absent rather than matched-and-counted, so a rewording that keeps
#: the meaning ("only that module ever opens it") still has to be caught by hand —
#: which is why the per-site assertions above require the guardian's name in the
#: same sentence rather than merely the absence of a phrase.
SOLE_OPENER_PHRASES = ("Nothing opens it except", "nothing else opens",
                       "Nothing opens the store except")


@pytest.mark.parametrize("label, path, pattern", KG_OPENER_CLAIM_SITES)
def test_each_sole_opener_sentence_now_names_the_read_only_guardian(label, path,
                                                                    pattern):
    """Both halves, inside one extracted region: the site still says `app.kg_store`
    owns the writing, and it names the guardian's read-only read as the second
    opener. Extracting the region is the point: `CLAUDE.md` mentions the guardian
    21 times and `app/paths.py` not at all outside its own comment, so a
    file-wide search would pass on the wrong sentence."""
    text = path.read_text()
    m = re.search(pattern, text)
    assert m, f"{label}: the region moved or lost its heading marker"
    body = m.group(0)
    assert "writer" in body.lower(), f"{label} no longer says who owns the writing"
    assert "guardian" in body.lower(), f"{label} names no second opener"
    assert "count_kg_rows" in body, (
        f"{label} does not name the read that is the second opener")
    assert "read-only" in body, f"{label} does not say the second read is read-only"
    for phrase in SOLE_OPENER_PHRASES:
        assert phrase not in body, f"{label} still says {phrase!r}"


def test_no_doc_in_the_corpus_still_claims_a_sole_opener():
    """The item's own check, over prose AND docstrings.

    Wider than the three filed files because the claim lived in both media:
    correcting those sentences left two more copies inside
    `eval/counterfactual.py:532` and `eval/run_fact_write_gate_eval.py:56`, each
    quoting the CLAUDE.md line as though it were still the rule. No assertion
    covered those quotations, so nothing noticed the file they cite changing
    underneath them. A fourth copy elsewhere would be believed by the next reader
    exactly as these five were.
    """
    here = Path(__file__).resolve()          # this file states the phrases to ban
    targets = (list((ROOT / "architecture").rglob("*.md"))
               + list((ROOT / "app").rglob("*.py"))
               + list((ROOT / "eval").rglob("*.py"))
               + [ROOT / "CLAUDE.md"])
    hits = []
    for path in targets:
        if path.resolve() == here:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        hits += [(str(path.relative_to(ROOT)), phrase)
                 for phrase in SOLE_OPENER_PHRASES if phrase in text]
    assert hits == [], f"sole-opener claims still standing: {hits}"


# ── #1790: what the prompt_surface rung's two prose carriers and the doc say ──
#
# The clause exists because the comment outlived the layout it described. As
# written by `d5edc6cb` (2026-09-12) the eval really did keep its baseline inside
# the checkout, and `SM_20260908_165950` lost one that way, so the launch was
# pinned to the live tree and the comment said why. `6426668b` moved runtime data
# out of the tree ten days later and the comment stayed, and the sentence then
# did what a stale comment always does: it justified a kwarg that had become the
# defect, and `architecture/measurement.md` went and cited it as the reason. So
# this is a prose pin with teeth — it names the phrase the comment used and the
# fact the comment must now carry, and it reads the doc section rather than the
# file, because a correct sentence in the wrong section is what #1790 was.

#: The claim both carriers had, in their own words. Asserted absent from both.
STALE_BASELINE_CLAIM = "next to the script"

#: The post-`6426668b` fact each carrier has to state instead. The data-root half
#: and the import half, because the comment conflated them: one is why the
#: baseline survives a teardown, the other is why the cwd decides what is scored.
REQUIRED_FACTS = ("6426668b", "EVAL_BASELINES_DIR")


def _rung_source() -> str:
    import inspect

    from scripts.automod import gate as G
    return inspect.getsource(G.Gate.rung_prompt_surface)


def _measurement_gate_section() -> str:
    """§Which measurement stands between a round and landing, and nothing else.
    Extracted, because the doc mentions `prompt_surface` in its out-of-scope list
    too, and a node that searched the file would pass on that line."""
    text = (ROOT / "architecture/measurement.md").read_text(encoding="utf-8")
    m = re.search(r"^## Which measurement stands between a round and landing$"
                  r".*?(?=^## )", text, re.M | re.S)
    assert m, ("architecture/measurement.md lost the section #1790 has to state "
               "the rung's job in")
    return m.group(0)


def test_the_prompt_surface_carriers_say_why_the_worktree_is_safe_now():
    """Clause 4: the comment, the test and the doc each carry the current reason,
    and none of them still says the baseline lives beside the script.

    Three surfaces, one fact. `inspect.getsource` is what makes the comment check
    real — a comment inside the method is part of the method's source, so this
    grades the words a future reader finds beside the kwarg and not a copy of them
    kept somewhere greener. The test file is read rather than imported so the
    assertion covers its docstring whether or not the node that owns it is
    collected.
    """
    rung = _rung_source()
    assert STALE_BASELINE_CLAIM not in rung, (
        "rung_prompt_surface's comment is back to claiming the eval keeps its "
        "baseline beside the script, the justification `6426668b` falsified")
    assert "sys.path" in rung and "6426668b" in rung, (
        "the comment no longer says what the cwd actually decides (which tree's "
        f"`app/` the child imports) or when that stopped mattering: {rung[:200]!r}")
    assert "live_data" in rung, (
        "the comment no longer names the flag that keeps the baseline outside "
        "both trees, which is the reason the worktree launch is safe")

    test_src = (ROOT / "tests/test_gate_prompt_surface_rung.py").read_text(
        encoding="utf-8")
    assert STALE_BASELINE_CLAIM not in test_src, (
        "the inversion's own file still recites the dead justification")
    assert "6426668b" in test_src and "EVAL_BASELINES_DIR" in test_src, (
        "the test's docstring states neither the date the layout ended nor where "
        "the baseline really goes")

    section = _measurement_gate_section()
    assert "worktree" in section and "candidate" in section, (
        "the gate section no longer says the rung scores the candidate's tree")
    assert STALE_BASELINE_CLAIM not in section, (
        "the doc is reciting the comment again, which is the whole failure mode "
        "this clause exists to stop")
    assert "live tree, not the worktree" not in section
    for fact in REQUIRED_FACTS:
        assert fact in section, f"the section no longer states {fact!r}"


def test_the_measurement_doc_still_names_the_live_data_root_as_named():
    """The doc's second half: it must say the data root is NAMED, because "the
    child resolves production's root anyway" was the sentence that let an unset
    variable read as a location.

    `unset` is the word that made the old prose wrong — not false, but wrong in
    the way that costs a round its record — so it is asserted absent from the
    section, and the positive form is asserted present.
    """
    section = _measurement_gate_section()
    assert "leaves `LLOYD_DATA` unset" not in section, (
        "the doc is back to describing live_data as leaving the variable unset, "
        "which is true of the code #1790 replaced and false of the code it left")
    assert "names the production data root" in section, (
        "the doc no longer says the live data root is exported by name, the one "
        "thing that keeps a worktree launch's baseline findable")
    assert ".lloyd-data" in section, (
        "the doc no longer names where an inherited root would put the record — "
        "inside the worktree, which is the whole reason it must not be inherited")


# ─── the Venv rule: the interpreter a round's worktree can actually execute ──
#
# CLAUDE.md's Project Overview is the first thing a session reads, and until
# #1928 its Venv entry prescribed `.venvs/lloyd/bin/python` as the interpreter
# for "every lloyd script". That path is cwd-relative and `.venvs/` is
# gitignored (`.gitignore:3`), so it exists only in the live checkout: inside a
# round worktree a command written that way dies with `No such file or
# directory` (exit 127), which #692 measured against 3 passes for the same
# pytest invocation run through the absolute interpreter `automod_start`
# returns. The mechanism shipped with #1611 — `scripts/automod/round.py`
# `live_venv_python()`, carried in the start response and written into the
# round's `run_spec.yaml` — and the skill has told a round to use it since vault
# `54663efc`. What stayed wrong was the doc a session reads *before* the skill,
# which stated the opposite as a blanket rule. These nodes pin the doc to the
# mechanism, in the one region a session reads first.

#: The absolute form has to be this tree's, not merely a path beginning with
#: `/`: the file states machine paths in this form elsewhere, and a round's
#: worktree sits under `/home/alansrobotlab/lloyd-work/`, which a looser prefix
#: would also accept.
LIVE_ROOT_PREFIX = "/home/alansrobotlab/lloyd/"

#: The relative interpreter only — the leading `/` of the absolute path is held
#: back by the lookbehind. A plain substring count is 4 both before and after
#: the fix, because the absolute path ends in exactly this text, which is why
#: #1928's original check (2) could never go to 3 and is not the pin here.
RELATIVE_VENV_RE = re.compile(r"(?<!/)\.venvs/lloyd/bin/python")

PROJECT_OVERVIEW_RE = re.compile(r"(?sm)^## Project Overview\n\n.*?(?=^## )")

#: A region is cut into statements at sentence ends and at markdown bullet
#: markers, because the Venv rule is a bullet list. Splitting on a bullet is
#: what makes "named in the same breath" checkable: the statement that names
#: `venv_python` has to carry the rest of the rule itself, not lean on an
#: adjacent bullet. And the region's lines are joined before splitting, so a
#: future rewrap of the prose at 80 columns cannot move a fact out of reach.
STATEMENT_BREAK_RE = re.compile(r"(?<=[.!?])\s+|\s+-\s+")


def _venv_rule_region() -> str:
    """CLAUDE.md's `**Venv**:` bullet and any line indented under it, whitespace
    normalised.

    The section is fixed to Project Overview because that is what the clause
    pins: a `venv_python` stated three headings away, in the Automod section,
    would satisfy a whole-file grep and still leave the first rule a session
    reads prescribing an interpreter its worktree cannot execute.
    """
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    m = PROJECT_OVERVIEW_RE.search(text)
    assert m, ("CLAUDE.md has no `## Project Overview` section — that is where "
               "the Venv rule a session reads first lives")
    lines = m.group(0).splitlines()
    starts = [i for i, ln in enumerate(lines) if "**Venv**:" in ln]
    assert len(starts) == 1, (
        f"Project Overview has {len(starts)} '**Venv**:' entries, so which one "
        "a session reads first is not decidable")
    region = [lines[starts[0]]]
    for ln in lines[starts[0] + 1:]:
        if not ln.strip() or not ln[:1].isspace():
            break
        region.append(ln)
    return " ".join(" ".join(region).split())


def test_claude_md_venv_rule_names_an_absolute_interpreter():
    """Clause 1: the interpreter named in the first rule a session reads has to
    resolve from a round worktree too, where there is no `.venvs/` to resolve a
    relative path against."""
    region = _venv_rule_region()
    m = re.search(r"\*\*Venv\*\*:\s*`([^`]+)`", region)
    assert m, f"the '**Venv**:' entry names no backticked path: {region!r}"
    path = m.group(1)
    assert path.startswith(LIVE_ROOT_PREFIX), (
        f"'**Venv**:' names {path!r}, which only resolves with the live "
        f"checkout as cwd — a round worktree needs {LIVE_ROOT_PREFIX}…")
    assert path.endswith("/.venvs/lloyd/bin/python"), (
        f"{path!r} is absolute but is not the lloyd venv's interpreter")
    assert "every lloyd script" in region.lower(), (
        "the entry dropped the standing instruction that makes the absolute "
        "form matter, reducing the rule to a path with no use stated")


def test_claude_md_routes_a_round_worktree_command_through_the_run_spec_venv():
    """Clause 2: `venv_python` and `run_spec.yaml` named in one statement about
    the commands a round runs from its worktree, with the reason attached, so
    this file and `skills/automod-change-own-code/SKILL.md` ("Run every verify
    or acceptance command with the absolute `venv_python` the round returned")
    stop disagreeing.
    """
    region = _venv_rule_region()
    assert "venv_python" in region.lower(), (
        "the Venv rule still gives one interpreter for every cwd; a round "
        "worktree has no `.venvs/`, so the relative form dies there with exit "
        f"127: {region!r}")
    statement = next((s for s in STATEMENT_BREAK_RE.split(region)
                      if "venv_python" in s.lower()), "")
    assert statement, "`venv_python` is named in a fragment with no sentence end"
    low = statement.lower()
    assert "run_spec.yaml" in low, (
        "the statement names `venv_python` but not the round's `run_spec.yaml`, "
        "which is where a session that never saw the `automod_start` response "
        "reads the path from")
    assert "verify" in low or "acceptance" in low, (
        "the statement does not say which commands it routes — the "
        "verify/acceptance run is the one whose 127 reads as a failed check "
        "rather than a missing interpreter")
    assert "worktree" in low, (
        "the statement does not say the hazard is a round worktree, so it "
        "reads as a general style preference")
    assert "no `.venvs/`" in low or "gitignore" in low, (
        "the statement gives no reason, which is the half that survives a "
        "rewording: a worktree has no `.venvs/` because .gitignore ignores it, "
        "while the live checkout does")


def test_only_the_restart_commands_keep_the_relative_venv_path():
    """Clause 3: the three live-checkout restart commands at the Restart section
    are the only surviving relative uses, measured with the lookbehind form —
    `grep -c '\\.venvs/lloyd/bin/python'` is 4 before and after this change,
    because the absolute path ends in that substring, so the plain count is not
    a measurement of the relative rule at all.
    """
    lines = (ROOT / "CLAUDE.md").read_text(encoding="utf-8").splitlines()
    relative = [(i + 1, ln) for i, ln in enumerate(lines)
                if RELATIVE_VENV_RE.search(ln)]
    assert len(relative) == 3, (
        f"expected 3 lines carrying the relative interpreter, found "
        f"{[n for n, _ in relative]}: a fourth means a rule still points every "
        "script at a path that cannot resolve from a round worktree")
    restarts = [(i + 1, ln) for i, ln in enumerate(lines)
                if "scripts.automod.round restart" in ln]
    assert len(restarts) == 3, (
        f"CLAUDE.md states {len(restarts)} `scripts.automod.round restart` "
        "commands, not the three the clause counts")
    assert [n for n, _ in relative] == [n for n, _ in restarts], (
        "the surviving relative paths are not the restart commands — those run "
        "from the live checkout, where the relative form works; anywhere else "
        "it must be absolute")


# ── #1982: SETUP.md's procedure for the untracked Qwen3-TTS clone ──
#
# `scripts/automod/spec.py` says applying `qwen3-tts-local.patch` to the live
# clone "stays a human action (SETUP.md)". These pin that SETUP.md really
# carries that action, for the clone as it is found (dirty), and that the
# re-sync rule is spelled one way with a reason that measures true.

_TTS_RESYNC = "git -C qwen3-tts diff -- api config.yaml > qwen3-tts-local.patch"
_TTS_PATCHED_FILES = ("api/backends/optimized_backend.py",
                      "api/routers/openai_compatible.py", "config.yaml")


def _setup_text() -> str:
    return (ROOT / "SETUP.md").read_text(encoding="utf-8")


def _tts_upgrade_section() -> str:
    text = _setup_text()
    m = re.search(r"^### Upgrade the vendored clone in place\n(.*?)(?=^#{2,3} |\Z)",
                  text, re.M | re.S)
    assert m, "SETUP.md lost its 'Upgrade the vendored clone in place' section"
    return m.group(1)


def test_setup_gives_the_in_place_upgrade_sequence_for_a_dirty_clone():
    section = _tts_upgrade_section()
    steps = [
        "git -C qwen3-tts diff -- api config.yaml > /tmp/qwen3-tts-local-before.diff",
        "comm -23 <(changed /tmp/qwen3-tts-local-before.diff) <(changed qwen3-tts-local.patch)",
        "git -C qwen3-tts checkout -- " + " ".join(_TTS_PATCHED_FILES),
        "git -C qwen3-tts apply -p1 ../qwen3-tts-local.patch",
        "supervisorctl -c ~/lloyd/agent-services/supervisor/supervisord.conf restart agent-tts",
    ]
    at = [section.find(step) for step in steps]
    assert all(i >= 0 for i in at), [s for s, i in zip(steps, at) if i < 0]
    assert at == sorted(at), "the steps are out of order: save, compare, checkout, apply, restart"
    flat = " ".join(section.split())
    assert "works only on a freshly cloned pristine tree" in flat
    assert "dirty live clone" in flat
    assert "`index` / `diff --git` lines" in flat


def test_the_files_the_upgrade_checks_out_are_the_files_the_patch_touches():
    """The checkout list is a copy of a fact in the patch; a fourth patched file left off
    it would make step 3's `git apply` fail on a clone that still carries the old hunk."""
    patch = (ROOT / "agent-services" / "services" / "tts"
             / "qwen3-tts-local.patch").read_text(encoding="utf-8")
    touched = sorted(set(re.findall(r"^\+\+\+ \w/(\S+)", patch, re.M)))
    assert touched == sorted(_TTS_PATCHED_FILES)
    assert all(f.startswith("api/") or f == "config.yaml" for f in touched), (
        "the re-sync pathspec `-- api config.yaml` no longer covers the patch")


def test_every_patch_regeneration_in_setup_is_path_scoped():
    text = _setup_text()
    assert "git -C qwen3-tts diff >" not in text
    flat = " ".join(text.split())
    assert flat.count(_TTS_RESYNC) == 2, (
        "the re-sync command appears in Part 8 and again in Troubleshooting; both must "
        "be the path-scoped spelling")
    every = re.findall(r"git -C qwen3-tts diff[^\n|]*> *qwen3-tts-local\.patch", text)
    assert every and all(cmd == _TTS_RESYNC for cmd in every), every


def test_the_resync_prose_names_the_real_hazard_and_not_the_one_that_measures_false():
    text = _setup_text()
    flat = " ".join(text.split())
    assert ("regenerating from a clone that has not yet had the current patch applied "
            "overwrites the only gate-visible copy") in flat
    assert "tests/test_qwen3_tts_frame_cap.py" in flat
    # Measured 2026-10-01: `__pycache__/` is gitignored inside the clone and no `.pyc` is
    # tracked, so an unscoped diff is byte-identical to the scoped one. A sentence saying
    # it emits binary diffs or fails `--check` would be a reason that is not true.
    assert "Binary files" not in text
    assert ".pyc" not in text[text.index("## Part 8"):text.index("## Part 9")]


def test_the_upgrade_section_names_the_patch_that_must_not_be_applied():
    flat = " ".join(_tts_upgrade_section().split())
    assert "Do not apply `~/obsidian/backlog/data/qwen3-tts-local-1878-framecap.patch`" in flat
    for part in ("`streaming_opts` as a required argument", "`NameError`",
                 "`except` swallows it", "comes up uncompiled"):
        assert part in flat, part


# ── #2009: the two places that cite the Venv rule cite it by anchor ──────────

#: The docstrings that justify `live_venv_python` by pointing at the Venv rule.
VENV_RULE_CITERS = ("scripts/automod/round.py", "tests/test_automod_worktree_verify.py")
CLAUDE_LINE_CITATION_RE = re.compile(r"CLAUDE\.md:(\d+)")
VAULT_FILE_COUNT_RE = re.compile(r"\d+\s+files\s+under\s+`?~/obsidian")


def _venv_citer_docstring(rel: str) -> str:
    import ast
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    if rel.startswith("tests/"):
        return ast.get_docstring(tree) or ""
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "live_venv_python")
    return ast.get_docstring(fn) or ""


@pytest.mark.parametrize("rel", VENV_RULE_CITERS)
def test_the_venv_rule_is_cited_by_anchor_with_no_line_and_no_corpus_count(rel):
    """Both docstrings read "`CLAUDE.md:12`, 247 files under `~/obsidian`": line 12
    held an unrelated sentence, and the count measured 732 on 2026-10-01. The
    mechanism rests on `.venvs/` being gitignored, on neither figure."""
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert "CLAUDE.md:" + "12" not in text and "247 " + "files" not in text
    assert not CLAUDE_LINE_CITATION_RE.search(text), "a line number in CLAUDE.md rots"
    assert not VAULT_FILE_COUNT_RE.search(text), "a vault corpus count moves daily"
    doc = " ".join(_venv_citer_docstring(rel).split())
    assert "**Venv**:" in doc and "Project Overview" in doc
    # The anchor the docstring names resolves, through the same helper the Venv
    # section above uses: one `**Venv**:` bullet inside `## Project Overview`.
    assert "**Venv**:" in _venv_rule_region()


def _stale_claude_line_citations(text: str, claude_lines: list[str]) -> list[int]:
    """Every `CLAUDE.md:<n>` in `text` whose line <n> does not hold the Venv rule."""
    return [int(n) for n in CLAUDE_LINE_CITATION_RE.findall(text)
            if not (0 < int(n) <= len(claude_lines) and "**Venv**:" in claude_lines[int(n) - 1])]


def test_a_line_citation_of_claude_md_must_land_on_the_venv_rule():
    """The forward guard: should either file cite a CLAUDE.md line again, that
    line has to be the Venv rule. Shown to bite on the text this replaced."""
    claude = (ROOT / "CLAUDE.md").read_text(encoding="utf-8").splitlines()
    for rel in VENV_RULE_CITERS:
        assert _stale_claude_line_citations((ROOT / rel).read_text(encoding="utf-8"), claude) == [], rel
    was = "(`.venvs/lloyd/bin/python`, `CLAUDE.md:" + "12`, 247 files under `~/obsidian`)"
    assert _stale_claude_line_citations(was, claude) == [12], "line 12 is not the Venv rule"
    venv_line = next(i for i, ln in enumerate(claude, 1) if "**Venv**:" in ln)
    assert _stale_claude_line_citations(f"CLAUDE.md:{venv_line}", claude) == []
    assert VAULT_FILE_COUNT_RE.search(was)


# ── #2140: SETUP.md's ### bun section describes the prefix that is really there ──
#
# "Installs to `~/.bun`. Only `@tobilu/qmd` lives here." stood in Part 2 for a
# fortnight after the 2026-09-19 uninstall removed that package, and it
# contradicted Part 6 of the same file, which forbids the published install and
# gives the removal command. Measured 2026-10-03: `~/.bun/bin` holds `bun` and
# the `bunx` symlink to it and nothing else; `~/.bun/install/global/node_modules/@tobilu/`
# is an EMPTY directory — the husk of the uninstall, which a glob over `@tobilu/`
# reads as an install — and the global `package.json` names no dependency at all.
# The bytes behind that last claim are committed at
# `~/obsidian/backlog/data/package.json` (vault `3488566`, `cmp`-clean), because
# a claim about a file outside this repo has no history and no reviewer otherwise.

BUN_INSTALL_CMD = "curl -fsSL https://bun.sh/install | bash"
NPM_PREFIX_HEADING = "### npm global prefix"
BUN_PATH_EXPORT = 'export PATH="$HOME/.local/bin:$HOME/.npm-global/bin:$HOME/.bun/bin:$PATH"'
#: The acceptance reads the three keep-anchors out of ONE window — `sed -n
#: '168,190p'`, 23 lines, as filed. Stated as a span from the `### bun` heading
#: it is the same measurement with no absolute line number left to rot: 19 on
#: 2026-10-03 before the rewrite, 21 after it.
BUN_KEEP_ANCHOR_SPAN = 23

#: A predicate that puts a qmd build inside the bun prefix. `~/.bun` need not be
#: spelled for the sentence to mislead — "lives here", inside the bun section, is
#: the same claim, and it is the spelling this rot actually used.
QMD_IN_BUN_CLAIM_RE = re.compile(
    r"\bqmd\b.{0,60}?\b(lives?|installed|install|present|ships|lived)\b", re.I | re.S)
#: A sentence carrying one of these is reporting the prefix's real state, not
#: asserting an install: "No qmd build lives here" is the truth this section now
#: tells, and a detector that flags it would pin prose nobody can write.
QMD_CLAIM_NEGATION_RE = re.compile(r"\b(no|not|never|without|uninstalled|no longer)\b", re.I)


def _setup_bun_region() -> tuple[str, str, str]:
    """(the `### bun` heading, its body, the heading that follows the section)."""
    text = _setup_text()
    m = re.search(r"(?ms)^(### bun[^\n]*)\n(.*?)(?=^#{2,3} )", text)
    assert m, "SETUP.md has no `### bun` section in Part 2's package roots"
    nxt = re.match(r"#{2,3} [^\n]*", text[m.end():])
    assert nxt, "nothing follows the `### bun` section"
    return m.group(1), m.group(2), nxt.group(0).rstrip()


def _sentences(text: str) -> list[str]:
    """Sentences, with the doc's ~80-column wraps collapsed away first: a
    wrapped sentence and an absent sentence are different findings."""
    return [s for s in re.split(r"(?<=[.!?])\s+", " ".join(text.split())) if s]


def _qmd_in_bun_prefix_claims(text: str) -> list[str]:
    """Sentences asserting a qmd build is installed in, or lives in, the bun prefix."""
    return [s for s in _sentences(text)
            if "qmd" in s.lower()
            and QMD_IN_BUN_CLAIM_RE.search(s)
            and not QMD_CLAIM_NEGATION_RE.search(s)]


def test_setup_bun_section_claims_no_qmd_build_lives_in_the_bun_prefix():
    """#2140 clause 1: neither the heading nor any sentence puts a qmd build in
    `~/.bun`. The heading counts — `### bun (qmd only)` made the false claim in
    the one position a skimmer is guaranteed to read."""
    heading, body, _ = _setup_bun_region()
    assert "qmd" not in heading.lower(), f"the heading locates qmd again: {heading!r}"
    assert _qmd_in_bun_prefix_claims(body) == [], (
        "the bun section is claiming a qmd build is installed there again")
    # The detector bites: the sentence this clause exists to keep out, verbatim
    # out of SETUP.md at eb6645ed, is caught rather than merely absent. A pin
    # that only greps for that one string would survive a reworded reinstatement.
    assert _qmd_in_bun_prefix_claims(
        "Installs to `~/.bun`. Only `@tobilu/qmd` lives here.") == [
        "Only `@tobilu/qmd` lives here."]


def test_setup_bun_section_states_the_measured_state_of_the_bun_prefix():
    """#2140 clause 2: the four measured facts are IN the section — where the
    prefix is, what its bin holds, that nothing qmd is in it, and which qmd the
    PATH actually resolves to."""
    _, body, _ = _setup_bun_region()
    flat = " ".join(body.split())
    assert "Installs to `~/.bun`" in flat
    assert re.search(r"`~/\.bun/bin` holds only `bun` and[^.]*`bunx`", flat), flat
    assert re.search(r"[Nn]o qmd build (?:lives|is installed)", flat), (
        "the section no longer says outright that nothing qmd is in the prefix")
    assert "`~/.local/bin/qmd` → `~/lloyd/qmd/bin/qmd`" in flat, (
        "the fork is the qmd on PATH, so the section has to say how it is reached")


def test_setup_bun_section_agrees_with_part_6_rather_than_contradicting_it():
    """#2140 clause 3, pinned at both ends. Part 6 forbids the published install
    and carries the removal command; a bun section that quietly re-asserted the
    install would leave the file arguing with itself, and a section pointing at
    a Part 6 that had since dropped the prohibition would point at nothing."""
    text = _setup_text()
    _, body, _ = _setup_bun_region()
    flat = " ".join(body.split())
    assert "must not be installed" in flat, (
        "the bun section no longer states that the published build stays uninstalled")
    assert "Part 6" in flat, "and it no longer points at the prose that says why"
    anchor = "## Part 6 — qmd (vault search)"
    assert anchor in text, "the section this one points at is gone: the pointer dangles"
    part6 = text[text.index(anchor):]
    assert "must not be installed" in " ".join(part6.split()), (
        "Part 6 no longer forbids the published install")
    assert "bun remove -g @tobilu/qmd" in part6, "Part 6 lost the removal command"


def test_setup_bun_section_keeps_the_install_block_and_the_npm_prefix_section():
    """#2140 clause 4: the rewrite took one claim out and nothing else. The curl
    command is still the section's own, `### npm global prefix` is still the
    heading that follows, and the `~/.bun/bin` entry is still in the PATH export
    — all three within the single window the acceptance reads them from."""
    text = _setup_text()
    heading, body, following = _setup_bun_region()
    assert BUN_INSTALL_CMD in body, "the bun install command left the section"
    assert following == NPM_PREFIX_HEADING, f"{following!r} is in its place instead"
    lines = text.splitlines()
    head_n = next((i + 1 for i, ln in enumerate(lines) if ln == heading), 0)
    path_n = next((i + 1 for i, ln in enumerate(lines) if ln.strip() == BUN_PATH_EXPORT), 0)
    assert head_n and path_n, f"`### bun` at {head_n}, the PATH export at {path_n}"
    assert BUN_INSTALL_CMD in "\n".join(lines[head_n - 1:path_n]), (
        "an anchor fell outside the span between the section and the PATH export")
    assert path_n - head_n <= BUN_KEEP_ANCHOR_SPAN, (
        f"the keep-anchors now span {path_n - head_n} lines from `### bun`; the "
        f"acceptance reads all three out of one {BUN_KEEP_ANCHOR_SPAN}-line window")


def test_the_committed_witness_backs_the_bun_prefix_claim():
    """#2140 clause 5: the claim is about a file outside this repo, so its bytes
    are committed and re-read here. `wc -l < backlog/data/package.json` → 4 is
    the re-derivation, and the file names no dependency at all — which is what
    lets the section say no qmd build is installed under the bun prefix. Read
    through `board_presence`, unmarked like the other board-reading claims in
    this tree: a `live_vault`-marked node is deselected by the gate's own
    `-m "not live_vault"` and would certify nothing."""
    import board_presence
    import json

    witness = board_presence.BOARD_DIR / "data" / "package.json"
    assert witness.is_file(), (
        f"{witness} is the only history behind SETUP.md's claim that the published "
        "build is not installed under ~/.bun; a claim about an unrepo file with no "
        "committed bytes is a sentence nobody can re-check")
    doc = json.loads(witness.read_text(encoding="utf-8"))
    assert "dependencies" not in doc, f"something is globally installed again: {doc}"
    assert doc["trustedDependencies"] == ["node-llama-cpp"], doc
    _, body, _ = _setup_bun_region()
    assert re.search(r"[Nn]o qmd build (?:lives|is installed)", " ".join(body.split())), (
        "the witness is on disk but the section stopped claiming what it proves")


# ── #2147: SETUP.md's TTS first-boot window, bind order and where the knob lives ──
#
# SETUP.md Part 8 published "First boot compiles with `max-autotune` and takes
# ~75 s before the port opens" and "`startsecs=10` … tolerates this because
# uvicorn binds before compilation finishes". Both are false. Across the 13 eager
# boots in `~/lloyd-data/logs/services/agent-tts.err` the window from
# `Backend=optimized lazy_load=False` to the next `Backend ready` is bimodal on the
# Triton / torch-inductor cache: autotune ran in 7 of them and they took 93-216 s
# (2026-10-02: 16:31:48 → 16:35:12 = 204 s), and it ran in none of the other 6 and
# they took 16-48 s. "~75 s" is neither regime. And the port is shut for the whole
# of both: `uvicorn.server.Server.startup()` awaits `lifespan.startup()` before its
# first `loop.create_server(...)`, which the last node below re-reads out of
# uvicorn's own source rather than taking the doc's word for it. An operator
# hand-restarting `agent-tts` who believes the old sentence reads a 3-minute
# silence as a hang and restarts it again, which is how a cold boot becomes two.
#
# The assertions are scoped to Part 8 on purpose. `grep -c "75 s" SETUP.md` is 2,
# and the other one is Part 4's agent-llm-primary figure, which measures true and
# which clause 1 names as must-survive; a whole-file ban would fail on a true
# measurement and invite deleting it to get green.

_TTS_PART8_HEADING = "## Part 8 — Qwen3-TTS"

#: Where Part 8 stops: the next top-level `## Part` heading, wherever the doc's
#: parts have moved to.
_PART8_END_RE = re.compile(r"^## ", re.M)

#: Part 4's agent-llm-primary boot figure, byte for byte, line breaks included.
#: The positive control for the scoping above: it fails if anyone "fixes" the
#: substring collision by touching the number that was never wrong.
_PART4_LLM_BOOT_FACT = (
    "minutes filling the compile/JIT cache (775 s to health; 265 s on the next\n"
    "boot), which is why that conf's `startsecs` is 900;")


def _setup_part8() -> str:
    """SETUP.md's Part 8 (Qwen3-TTS) alone, up to the next `## Part` heading.

    Scoped by heading rather than by line numbers so the region cannot silently
    slide: the clause that says "Part 8" means the TTS part, wherever it sits.
    """
    text = _setup_text()
    start = text.find(_TTS_PART8_HEADING)
    assert start >= 0, f"SETUP.md lost its {_TTS_PART8_HEADING!r} heading"
    nxt = _PART8_END_RE.search(text, start + len(_TTS_PART8_HEADING))
    return text[start:nxt.start()] if nxt else text[start:]


def _setup_part8_flat() -> str:
    return " ".join(_setup_part8().split())


def _uvicorn_server_startup() -> str:
    """The body of uvicorn's `Server.startup()`, from the installed package.

    Read through `inspect.getsourcefile`, so it is the code this interpreter would
    actually run — the same one the service boots under, since uvicorn is a
    requirement and the suite and `agent-tts` share this venv.
    """
    import inspect

    import uvicorn.server

    src = Path(inspect.getsourcefile(uvicorn.server.Server)).read_text(encoding="utf-8")
    anchor = "    async def startup("
    assert anchor in src, "uvicorn's Server.startup() moved; the bind order needs re-checking"
    start = src.index(anchor)
    rest = src[start + len(anchor):]
    nxt = rest.find("\n    async def ")
    assert nxt >= 0, "could not find the method after Server.startup()"
    return src[start:start + len(anchor) + nxt]


def test_part8_publishes_no_75_second_boot_claim_and_part_4_keeps_its_775():
    """Clause 1, both halves: the false figure is gone from the TTS part, and the
    true one three hundred lines earlier is untouched."""
    part8 = _setup_part8()
    assert "~75 s" not in part8, (
        "SETUP.md is again quoting a ~75 s first boot: the cold-cache window "
        "measures 204 s and the warm-cache one 16-48 s, so 75 s is not a "
        "conservative rounding of anything, it is a number from neither regime")
    assert "75 s" not in part8
    text = _setup_text()
    assert "75 s" in text, (
        "the substring this node deliberately does NOT ban has gone missing: the "
        "only other 75 s in SETUP.md is Part 4's real 775 s measurement, whose "
        "bytes are pinned below")
    assert _PART4_LLM_BOOT_FACT in text, (
        "Part 4's agent-llm-primary boot figure changed bytes. It is a different "
        "service and it measures true; if it legitimately changed, update this "
        "constant to the new measurement, do not restore it blind")
    assert _PART4_LLM_BOOT_FACT not in _setup_part8()


def test_part8_names_both_measured_boot_regimes_and_the_cache_that_splits_them():
    """Clause 2: two regimes, each with its date and its number, and the
    discriminator named as the thing that separates them."""
    flat = _setup_part8_flat()
    assert "3 min 24 s" in flat and "204 s" in flat
    assert "2026-10-02" in flat, "the cold measurement must carry its date"
    assert "16:31:48" in flat and "16:35:12" in flat, (
        "the window has to be re-derivable: the doc publishes the log's own "
        "timestamps, not just a duration")
    assert "93-216 s" in flat, "the cold range over the 7 autotune boots"
    assert "16-48 s" in flat, "the warm range over the 6 cache-hit boots"
    for cache in ("~/.triton/cache", "/tmp/torchinductor_alansrobotlab"):
        assert cache in flat, f"{cache} is the discriminator and the doc stopped naming it"
    assert "Cold cache" in flat and "Warm cache" in flat
    assert "max-autotune" in flat, "autotune is why the cold regime is slow at all"
    assert "agent-tts.err" in flat, "the doc must say where the 13 boots were measured"


def test_the_boot_windows_the_doc_publishes_reconcile_with_each_other():
    """The published numbers have to be one arithmetic, not four independent
    assertions that happen to be true today.

    The quoted timestamps must differ by the quoted duration (this is the check
    that goes red if someone edits 204 s to something remembered rather than
    re-measured), the cold range must bracket it, and the warm range must sit
    entirely below the cold range — which is the whole bimodality claim, and what
    makes a single averaged figure a lie in both directions.
    """
    flat = _setup_part8_flat()
    m = re.search(r"(\d{2}):(\d{2}):(\d{2})\s*(?:→|->)\s*(?:.*?\W)?(\d{2}):(\d{2}):(\d{2})"
                  r"\s*=\s*(\d+) min (\d+) s", flat)
    assert m, "the cold window must be published as both timestamps AND a duration"
    t0 = int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3])
    t1 = int(m[4]) * 3600 + int(m[5]) * 60 + int(m[6])
    stated = int(m[7]) * 60 + int(m[8])
    assert t1 - t0 == stated, f"{m[4]}:{m[5]}:{m[6]} minus {m[1]}:{m[2]}:{m[3]} is not {stated} s"
    # Each range is read out of the bullet that claims it, so the two cannot be
    # swapped or guessed at by position: "Cold cache" carries the autotune range and
    # "Warm cache" the cache-hit range.
    def range_after(label: str) -> tuple[int, int]:
        at = flat.find(label)
        assert at >= 0, f"the doc no longer has a {label!r} regime to attach a range to"
        m2 = re.search(r"(\d+)-(\d+) s", flat[at:])
        assert m2, f"no `N-M s` range follows the {label!r} label"
        return int(m2[1]), int(m2[2])

    cold_lo, cold_hi = range_after("Cold cache")
    warm_lo, warm_hi = range_after("Warm cache")
    assert cold_lo < cold_hi and warm_lo < warm_hi
    assert cold_lo <= stated <= cold_hi, (
        f"the window the doc quotes ({stated} s) is outside the cold range it claims "
        f"({cold_lo}-{cold_hi} s)")
    assert warm_hi < cold_lo, (
        f"the ranges now overlap (warm up to {warm_hi} s, cold from {cold_lo} s): the "
        "two-regime story is what tells an operator a quiet 30 s is normal, and a "
        "single figure in the gap would be false for both cases")


def test_part8_states_the_real_bind_order_and_uvicorn_still_binds_after_startup():
    """Clause 3, both halves: the doc's claim, and uvicorn's source agreeing.

    The old sentence said uvicorn "binds before compilation finishes", which is
    backwards, and it is the half that mattered: it is why the port looking closed
    read as a hang instead of as boot. The seam here is the process boundary
    between the service and the framework that binds its socket, so the check is
    uvicorn's own `startup()` body, not the log's line order — a doc about bind
    order pinned to a doc about bind order would prove nothing.
    """
    flat = _setup_part8_flat()
    assert "binds before compilation" not in flat, "the pre-compile bind claim is back"
    assert "lifespan.startup()" in flat and "create_server" in flat
    assert "startsecs=10" in flat
    assert re.search(r"startsecs=10[^.]*?\*?\*?process", flat), (
        "startsecs=10 must be explained by the process surviving 10 s, not by the "
        "port being up — that conflation is the bug being fixed")

    startup = _uvicorn_server_startup()
    life = startup.find("lifespan.startup()")
    bind = startup.find("create_server")
    assert life >= 0 and bind >= 0, "uvicorn's startup() no longer names both calls"
    assert life < bind, (
        "uvicorn now binds before lifespan startup, so SETUP.md's 'nothing is "
        "listening until the compile finishes' is the stale claim — update the doc")


def test_part8_says_where_the_lazy_load_knob_is_defined_and_where_it_is_overridden():
    """Clause 4: the two files, and the spelling the launcher really carries.

    The quote is the point, not the filename: the doc tells an operator what to
    look for at that path, so the literal has to be the one in the script. The
    default living in the launcher rather than only in the conf is #1446's fix, and
    the conf winning over it is why the doc may not call the launcher's line the
    override.
    """
    launcher = (ROOT / "agent-services" / "bin" / "start-qwen3-tts.sh").read_text(encoding="utf-8")
    conf = (ROOT / "agent-services" / "supervisor" / "retired" / "agent-tts.conf").read_text(
        encoding="utf-8")
    definition = 'export TTS_LAZY_LOAD="${TTS_LAZY_LOAD:-false}"'
    assert definition in launcher, (
        "the launcher's default changed spelling; SETUP.md quotes this exact line "
        "as the definition, so both have to move together")
    assert re.search(r'environment=.*TTS_LAZY_LOAD="false"', conf), (
        "the conf no longer carries the eager override the doc points at")

    flat = _setup_part8_flat()
    assert "start-qwen3-tts.sh" in flat and "agent-tts.conf" in flat
    assert definition in flat, "the doc stopped quoting the line it tells people to find"
    assert "environment=" in flat, "the override channel must be named, not just the file"
    assert re.search(r"environment=[^.]*\b(?:line of|line in)\b", flat) or \
        re.search(r"`environment=`[^.]*override", flat), (
        "the conf's `environment=` must be presented as the override over the "
        "launcher's default, not as a second copy of it")


# ── agent-tts.conf's own comments (#3044) ───────────────────────────────────
#
# The conf used to close its incident block with "That config's own comment still
# claims \"~75 s\"." — an open ask pointing a reader at the vendored tree. The
# owed-check job refused that ask twice: #2147's pass on 2026-10-07 ("Not doing it,
# and this is the last pass that should file it") and #1446's on 2026-10-19 ("Retire
# the ask; do not hand-edit the gitignored vendored tree for a comment"). A
# retraction-less alarm is why one measurement filed the same ask three times, and
# both refusals justify themselves partly by citing this conf's line as the thing
# that already flags the comment — so the fix converts the ask into the closed
# decision and does NOT delete the flag.
#
# The numbers come from `~/lloyd-data/logs/services/agent-tts.err`: pair each
# `lazy_load=` line with the next "Backend ready" and count the "AUTOTUNE
# benchmarking" blocks between. Boot COUNTS are parse-definition-dependent (three
# boots log autotune blocks and still reach ready in 29-33 s), which is why the conf
# publishes the two ranges and the nodes below assert the ranges, never a count.
#
# The one figure the conf must keep for the 2026-09-19 incident is "4 min 6 s", and
# it is first-voice-turn-to-audio LATENCY under lazy loading — #2147's triage ruled
# it is not a boot window — while "~75 s" stays unrefuted, because compile time is
# not measurable from the logs.

TTS_CONF = ROOT / "agent-services" / "supervisor" / "retired" / "agent-tts.conf"

#: Phrases that read as an open to-do. Each is a way of writing "somebody still owes
#: this edit", which is the ask #1446 and #2147 both refused.
TTS_OPEN_ASK_PHRASES = ("still claims", "needs fixing", "needs to be fixed",
                        "should be fixed", "should be updated", "to be updated",
                        "TODO", "FIXME", "unfixed", "still owes")

#: Phrases that would call the vendored figure a refuted number. It is not: compile
#: time is unmeasurable from the logs, so nothing here may claim it was measured wrong.
TTS_REFUTED_NUMBER_PHRASES = ("is stale", "stale", "wrong number", "incorrect",
                              "measured wrong", "is false")


def _tts_conf_flat() -> str:
    """`agent-tts.conf` with every run of whitespace collapsed to one space.

    The comments wrap at ~80 columns, so every sentence here is split across lines;
    matching raw bytes would let the open ask #3044 retires come back with a newline
    in the middle of it.
    """
    return _flat(TTS_CONF)


def test_the_tts_conf_flags_the_vendored_comment_without_an_open_ask():
    """Clause 1: the flag survives, the to-do does not.

    Two refusals lean on this conf's line as the thing that already flags the vendored
    comment, so deleting the mention would contradict the retire rationale they
    recorded. What has to go is the reading that somebody still owes the edit.
    """
    flat = _tts_conf_flat()
    for phrase in TTS_OPEN_ASK_PHRASES:
        assert phrase not in flat, f"the conf is an open ask again ({phrase!r})"
    # ...and the flag itself is still there: the file, the string it carries, and the
    # word that says whose sentence it is.
    assert "config.yaml" in flat, (
        "the conf no longer points at the vendored config whose comment this is "
        "about — the refusals cite this line as the flag, so it may not be deleted")
    assert "~75 s" in flat, "the flagged figure itself has gone missing from the conf"
    assert "upstream" in flat, (
        "the mention survives only as a flag if it still says the sentence is "
        "upstream's rather than ours")


def test_the_tts_conf_records_the_vendored_comment_as_a_closed_decision():
    """Clause 2: closed tense, with the decision, its owners and its reopen rule.

    The block has to carry four things or the next owed-check pass files the ask
    again: that the text is upstream's in the gitignored clone, that the loop decided
    not to hand-edit it, the two refusals that did, and #3040's rule for when it may
    be touched. It must not call the figure refuted, because 75 s is unrefuted —
    compile time is unmeasurable from the logs.
    """
    flat = _tts_conf_flat()
    for phrase in TTS_REFUTED_NUMBER_PHRASES:
        assert phrase not in flat, (
            f"the conf calls the vendored figure refuted ({phrase!r}); nothing "
            "measures compile time, so 75 s is unrefuted, not stale")
    assert "CLOSED DECISION" in flat, (
        "the block has lost the marker that tells a reader this is a ruling and not "
        "an ask")
    assert "upstream" in flat and "gitignor" in flat, (
        "the two facts that make the path not this loop's to edit")
    assert re.search(r"owed-check[^.]*\bretired\b", flat), (
        "the retirement must be attributed to the job that actually did it")
    assert "#2147" in flat and "2026-10-07" in flat, "the first refusal, with its date"
    assert "#1446" in flat and "2026-10-19" in flat, "the second refusal, with its date"
    assert "#3040" in flat and "behavioural" in flat, (
        "#3040's standing rule is the reopen condition: correct the comment only "
        "alongside a behavioural change to the vendored tree")
    assert "unrefuted" in flat, (
        "the conf must say the figure was never measured against, not that it holds")


def test_the_tts_conf_publishes_both_measured_boot_regimes_with_the_autotune_as_discriminator():
    """Clause 3: two eager-boot ranges, the discriminator, and what "4 min 6 s" is.

    Ranges and not counts on purpose: three boots log "AUTOTUNE benchmarking" blocks
    and still reach "Backend ready" in 29-33 s, so a count of cold boots is a reading
    of where the parse draws its line, while both bands themselves reproduce.
    """
    flat = _tts_conf_flat()
    assert re.search(r"discriminator is the inductor autotune", flat), (
        "the two regimes have to be named by what separates them, or a reader "
        "averages them into one number")
    assert "93-278 s" in flat, "the autotune boot range"
    assert "2026-10-16 10:37:32" in flat and "10:42:10" in flat, (
        "the worst autotune boot has to carry its own stamps")
    assert "4 min 38 s" in flat, "278 s, in the form a reader compares against"
    assert "10-50 s" in flat, "the warm-inductor-cache boot range"
    assert "29-33 s" in flat, (
        "the straddling boots are what make boot counts unpublishable, so the "
        "reason has to stay next to the ranges")

    lat = [s for s in re.split(r"(?<=[.!?])\s+", flat) if "4 min 6 s" in s]
    assert len(lat) == 1, f"'4 min 6 s' should appear once, as one measurement: {lat}"
    assert "first voice turn" in lat[0] and "audio" in lat[0] and "2026-09-19" in lat[0], (
        "'4 min 6 s' is the 2026-09-19 first-voice-turn-to-audio latency; #2147's "
        f"triage ruled it is not a boot window: {lat[0]}")
    assert "boot window" not in lat[0], (
        f"the latency must not be re-labelled a boot window: {lat[0]}")
    assert "~4 min" in flat, (
        "the /health cost of eager loading stays published — 278 s is the worst cold "
        "boot, which is what makes ~4 min a fair number")


def test_the_tts_conf_keeps_the_incident_record_and_the_eager_override():
    """Clause 4: the rewrite touched comments, so the record and the fix both stand.

    The timestamps and the read=120.0 consequence are the evidence that eager loading
    was worth its cost, and the `environment=` line is the fix itself — the node above
    requires that same regex for SETUP.md's sake, so a comment rewrite that ate either
    half fails in two places.
    """
    conf = TTS_CONF.read_text(encoding="utf-8")
    flat = _tts_conf_flat()
    for stamp in ("19:54", "20:04:42", "20:08:48"):
        assert stamp in flat, f"the incident timeline lost {stamp}"
    assert "read=120.0" in flat and "DISCARDS" in flat, (
        "the consequence that made this more than a delay: the worker drops "
        "utterances, it does not only speak them late")
    assert "20:06:42" in flat and "20:08:42" in flat and "20:08:56" in flat, (
        "the two 120 s timeouts and the mid-sentence answer are what date-stamp the "
        "discard claim")
    assert re.search(r'environment=.*TTS_LAZY_LOAD="false"', conf), (
        "the eager override the doc points at is gone from the conf it lives in")
    # And the block those three citations name has to stay where they say it is:
    # `agent-tts.conf:24-26` is cited by line number by `agent-services/guardian/
    # guardian.py`, `agent-services/guardian/policy.py` and this suite's
    # `test_guardian_predicates.py::test_a_synthesiser_that_is_compiling_is_not_yet_
    # down`, which is why #3044's new blocks were added BELOW this one — an inserted
    # line above it would move three citations and leave all three pointing at prose
    # that no longer says what they quote it as saying.
    cited = " ".join(conf.splitlines()[23:26])
    assert "/health" in cited and "~4 min" in cited, (
        f"agent-tts.conf:24-26 no longer holds the /health cost block its three "
        f"line-number citations quote: {cited!r}")


# --- §4.5f The confirmation pass (#1903, #2017, #2400) -----------------------
#
# `65ec576a` flipped `automod.review.confirm` to `off` and pinned the comment
# that records why — `tests/test_automod_review.py` asserts `"then decide" not in
# block` over it — but the commit touched only `config.yaml` and two test files,
# so the identical class of standing instruction stayed alive in the doc section
# describing the same switch, which no test read. Two carriers of one measurement
# need one pin, and that pin has to read BOTH of them: a node holding its own
# third copy of the figures would simply rot beside them.

#: The closed #2017 readout, one pattern per figure. The patterns forgive the two
#: carriers' different word order (`config.yaml` writes "`not_asked 234`", the
#: doc writes "`not_asked` 234") and forgive whitespace, because both files wrap
#: at ~80 columns, but never the number: the number is the fact.
CONFIRM_CENSUS_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("307 shadow rows", re.compile(r"\b307\s+shadow rows\b")),
    ("23 overturned of 73 askable", re.compile(r"\b23\b\D{0,14}\b73\s+askable")),
    ("31.5 % overturned", re.compile(r"\b31\.5\s*%")),
    ("50 upheld", re.compile(r"\b50\s+upheld|upheld\s+\b50\b")),
    ("234 not_asked", re.compile(r"not_asked\D{0,5}\b234\b|\b234\s+`?not_asked")),
    ("the window opens", re.compile(r"2026-10-01T17:04Z")),
    ("the window closes", re.compile(r"2026-10-06T18:44Z")),
)

#: The shapes that turn a closed census into an order. Every one of these stood
#: in §4.5f before #2400; every one sends the next reader to re-derive a ruling
#: owed-check already made. `>= 30` and `30 rows` are the same order in the
#: spelling the config comment used before #2305 rewrote it, and are pinned
#: absent there by `test_the_shipped_confirm_comment_carries_the_readout…`.
CLOSED_CENSUS_FORBIDDEN = ("then decide", "zero overturns", "closes #1903 as tried",
                           "thirty or more askable", ">= 30", "30 rows")


def _confirm_pass_section() -> str:
    """§4.5f and nothing else: its heading through the next heading, whitespace
    collapsed.

    Heading-anchored because `automod.review.confirm` is named in other sections
    of a 4,000-line doc, and #1790 settled that a claim found somewhere in
    the file is not a claim in the section that owns it. The collapse is the same
    one `_flat` does for a whole file: without it, "Zero\\noverturns" would dodge
    a pin that exists to forbid that exact sentence. The heading line ends in
    `[^\n]*`, not `.*$`: under `re.S` a greedy `.` runs past every line, so
    `.*$` eats the rest of the doc and the slice silently stops at whichever
    `## ` heading happens to be nearest the end of the file.
    """
    text = DOC.read_text(encoding="utf-8")
    m = re.search(r"^### 4\.5f[^\n]*\n.*?(?=^#{2,3} )", text, re.M | re.S)
    assert m, ("architecture/automod.md lost the `### 4.5f` heading the "
               "confirmation pass is documented under")
    return " ".join(m.group(0).split())


def _shipped_confirm_block() -> str:
    """`config.yaml`'s `confirm:` line with the comment block directly above it.

    Parsed from the tracked file rather than read out of `CONFIG`: the suite's
    conftest answers the confirm switch for every node, so an overlay must not
    get to decide what the shipped state is. The same scan
    `tests/test_automod_review.py` uses, so both pins grade one block.
    """
    lines = (ROOT / "config.yaml").read_text(encoding="utf-8").splitlines()
    idxs = [i for i, ln in enumerate(lines) if ln.strip().startswith("confirm:")]
    assert len(idxs) == 1, f"`confirm:` appears {len(idxs)} times in config.yaml"
    j = idxs[0] - 1
    while j >= 0 and lines[j].strip().startswith("#"):
        j -= 1
    return " ".join("\n".join(lines[j + 1:idxs[0] + 1]).split())


def test_the_confirmation_pass_section_carries_the_shipped_value_and_the_census():
    """Clauses 1 and 2: §4.5f states the key as shipped at `confirm: off`, and
    states the closed census — same figures, same window as the config comment.

    The figures are matched against the live comment, never against numbers
    copied into this file: what #2400 was filed for is two carriers of one
    readout disagreeing, and a pin with its own copy would let all three drift
    together. The "why `on` was declined" half is asserted too — a census without
    its conclusion is a table the next reader has to re-adjudicate.
    """
    section = _confirm_pass_section()
    block = _shipped_confirm_block()

    assert "confirm: off" in section, (
        "§4.5f no longer names the value the key ships at — the sentence that "
        "replaced 'the key is absent from `config.yaml`, which is `off`'")
    assert "confirm: off" in block, "config.yaml's confirm line moved out of the block"
    assert "absent from" not in section, (
        "§4.5f is calling the key absent again while config.yaml:1436 ships it "
        "at `off`, which is the falsification #2400 was filed for")
    assert "config.yaml" in section, (
        "the section no longer points a reader at the other carrier of the census")

    for label, res in CONFIRM_CENSUS_RES:
        assert res.search(section), f"§4.5f no longer states {label}"
        assert res.search(block), (
            f"config.yaml's confirm comment no longer states {label}, which §4.5f "
            "copies from it — the two carriers move together or this pin fails")

    assert "same weights" in section, (
        "§4.5f no longer says what made a 31.5 % overturn rate decide nothing: "
        "the second reader grades the same weights as the first pass")
    assert re.search(r"\b21\b\D{0,14}\b23\b", section) and "vault-witness" in section, (
        "§4.5f lost the reason the arm is self-defeating — 21 of the 23 overturn "
        "reasons retire a vault-witness obligation no code diff can produce")
    assert "done" in section, "the section no longer records #1903 and #2017 as closed"


def test_the_confirmation_pass_section_orders_no_live_measurement():
    """Clause 3: the census is reported, never re-opened.

    Case-insensitive over the collapsed slice, so the retired sentence cannot
    come back with its line break in a different place, and the two extra
    spellings (`>= 30`, `30 rows`) are the same order as #2305 found it in the
    config comment — a reworded threshold is the rot this clause exists to stop,
    so none is left standing anywhere in the section.
    """
    section = _confirm_pass_section().lower()
    for dead in CLOSED_CENSUS_FORBIDDEN:
        assert dead not in section, (
            f"§4.5f is ordering the measurement again ({dead!r}): the #2017 census "
            "closed at 65ec576a, and a standing instruction in the doc is how a "
            "settled ruling gets re-litigated by whoever reads it next")


def test_confirm_policy_docstring_describes_the_fence_that_actually_covers_it():
    """Clause 4: the docstring's claim about what a round may land is graded
    against the fence it names, not against its own wording.

    `inspect.getsource` reads the shipped function, so the assertion covers the
    words a reader finds in `scripts/automod/review.py` rather than a paraphrase
    kept here. The second block is the load-bearing one: "a round may land this
    key" is true only while `automod.review` sits outside `CONFIG_DENIED_KEYS`,
    so the test re-reads that tuple and re-runs the route — if the fence ever
    grows an `automod.review` prefix, the sentence becomes false again and this
    fails instead of agreeing with whatever the docstring currently says.
    """
    import inspect

    from scripts.automod import review as RV
    from scripts.automod import spec as S

    src = " ".join(inspect.getsource(RV.confirm_policy).split())
    assert "may not land" not in src, (
        "confirm_policy() is back to telling readers the loop may not land this "
        "key — 65ec576a is a landed diff of exactly that key, `shadow` → `off`")
    assert "CONFIG_DENIED_KEYS" in src and "config_value_change" in src, (
        "the docstring has to name the fence and the route that between them "
        "decide this key, which is what 'what the fence actually covers' means")
    assert "automod.enabled" in src and "automod.landing" in src, (
        "the docstring must state what the fence DOES cover, not only retract "
        "the thing it used to claim")
    assert "absent key" in src and "unreadable config" in src \
        and "are all `off`" in src, (
        "the fail-closed sentence is what `confirm_policy_state()` implements "
        "(None, a broken config and a typo all resolve to `off`); it stays")

    denied = S.CONFIG_DENIED_KEYS
    assert "automod.enabled" in denied and "automod.landing" in denied, (
        "the two prefixes the docstring cites as fenced are no longer in the "
        "fence it cites — re-read spec.py and rewrite the sentence")
    assert not any(k == "automod.review" or k.startswith("automod.review.")
                   for k in denied), (
        "`automod.review` is under a denied prefix now, so a round may NOT land "
        "this key and the docstring that says it may is false again")
    ok, reason, changed = S.config_value_change(
        "automod:\n  review:\n    confirm: shadow\n",
        "automod:\n  review:\n    confirm: off\n")
    assert ok, f"the fence refuses the very flip 65ec576a landed: {reason}"
    assert changed == ["automod.review.confirm"], changed


# ── #2566: no source cites the shipped YouTube digest by line number ────────
#
# Six pointers in the intel pipeline's body contract and its test file named lines of
# `knowledge/ai-llms/youtube-digest.md` that vault commit `f7d4bfaf` (the #2453 backfill,
# 2026-10-08) deleted. Nobody corrected them at the time, so the corpus carried three
# sentences sending a reader to a blank line for three days — the same rot
# `test_a_line_citation_of_claude_md_must_land_on_the_venv_rule` exists for, on a file
# whose history lives in a DIFFERENT repository, so no check in this one can ever see the
# delete. That asymmetry is the whole argument for the rule: a digest is append-only and
# its bytes are versioned elsewhere, so every line number written against it is a claim
# with an expiry date nobody in CI can observe. The replacement is a day section plus an
# entry heading, and `tests/test_intel_pipeline_body.py` has a node that checks those
# anchors still resolve.

#: Either spelling the six used: the full `youtube-digest.md:1663`, or the short
#: backtick form `:1450` that follows a full one in the same paragraph.
DIGEST_LINE_CITATION_RE = re.compile(r"youtube-digest\.md:(\d+)|`:(\d{3,4})")

#: The two files that narrate the digest-strip rules. Scoped on purpose: the `:NNNN` half
#: of this pattern is a PORT across most of the docs corpus (`:8096`, `:5173`), and the
#: committed witness under `tests/fixtures/` quotes an old robotics-digest line inside a
#: historical landing message, which is a record of what was said, not a pointer to follow.
DIGEST_CITING_SRC = ("scripts/intel-pipeline/intel_pipeline/body.py",
                     "tests/test_intel_pipeline_body.py")


def test_no_source_cites_the_youtube_digest_by_line_number():
    """#2566 clause 1: both files cite the digest by day section and entry heading,
    and the shape that rotted is gone — with the pattern shown to bite on the exact
    spans it replaced, so this node is a guard and not an epitaph.
    """
    for rel in DIGEST_CITING_SRC:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert not DIGEST_LINE_CITATION_RE.search(text), (
            f"{rel} cites the shipped digest by line number again")
    for was in ("the row at `youtube-digest.md:" + "1450` went out",
                "the sponsor slot at `:" + "1450` is a different failure",
                "`knowledge/ai-llms/youtube-digest.md:" + "1663` did with a label"):
        assert DIGEST_LINE_CITATION_RE.search(was), f"{was!r} no longer trips the grep"


# ---------------------------------------------------------------------------
# gate.py's OWN module docstring: the one numbering (#2608)
# ---------------------------------------------------------------------------
#
# `architecture/automod.md` §4 got pinned to the executed ladder in #679, but the
# module docstring in `scripts/automod/gate.py` was never pinned at all, and it
# carried a SECOND numbering of the same ladder: it listed ten rungs 0-9 and put
# `frontend` and `prompt_surface` outside the numbering entirely. Under that
# docstring "rung 6" is `venv`; under the ladder `Gate.run` builds it is `drill`.
# The tree noticed: `scripts/automod/rehearse.py` called itself "gate rung 6"
# while `scripts/mitigation_drill.py` called the SAME rung "gate rung 7", and
# neither number is right (0-based, `drill` is 11).
#
# So the docstring now carries the ladder's own ordinals, conditional rungs
# included, and these nodes hold it there. The docstring is what an operator
# reads at 3am and what a prose citation quotes; a number in it that disagrees
# with the code is a citation no one can resolve.

#: Lines of the module docstring that name a rung: `  N name`. Two spaces of
#: indent plus a 1-2 digit ordinal plus a bare lowercase rung name — the shape
#: the rung table uses and nothing else in that docstring has.
GATE_RUNG_ROW = re.compile(r"^ {1,2}(\d{1,2}) ([a-z_]+)\s")

#: Every gate-rung citation that names its rung rather than numbering it, as
#: `(file, an anchor line of its prose, the rung it means)`. The point of the
#: anchor is that it locates the citation: a bare number can be re-typed by
#: someone who never read the item, but the rung name is what makes the
#: sentence true.
NAMED_RUNG_CITATIONS = [
    ("scripts/automod/spec.py", "survive a live rollback drill", "drill"),
    ("scripts/automod/spec.py", "builds a throwaway venv", "venv"),
    ("scripts/automod/spec.py", "rollback drill (the", "drill"),
    ("scripts/automod/rehearse.py", "and it fires whenever a diff touches", "drill"),
    ("scripts/mitigation_drill.py", "its canary drill", "drill"),
    ("agent_mcp/automod.py", "Skip the live-LLM turn", "canary_smoke"),
    ("tests/test_automod_spec.py", "but only with a live drill", "drill"),
    ("tests/test_automod_spec.py", "bucket turns the", "drill"),
    ("tests/test_automod_spec.py", "writable today, gated by", "drill"),
    ("tests/test_automod_vault_round.py", "live rollback drill", "drill"),
]

#: The files whose gate-rung citations are held to the naming convention. The
#: context-relief ladder in `app/harness/` is a DIFFERENT, genuinely 0-based
#: ladder (rungs 0-4) and is not in this list; neither is
#: `scripts/groundskeeper/retention-sweep.py`, whose "rung 2" is its own store
#: list. Markdown is out because `architecture/automod.md` carries a dated
#: change-log entry with a 1-based ordinal ("`drill`, the twelfth") that is
#: history, and rewriting history is not what a numbering fix means.
CITATION_SCAN_GLOBS = ["scripts/automod/*.py", "tests/test_automod_*.py"]
CITATION_SCAN_FILES = ["agent_mcp/automod.py", "scripts/mitigation_drill.py"]

#: A bare number after the word "rung" is a citation only while it is inside the
#: ladder. `scripts/automod/state.py` says "tests rung 408 s of it", which is a
#: duration wearing the same clothes, and a scan that flagged it would be
#: ignored within a week.
RUNG_CITATION = re.compile(r"(?:gate )?rung (\d+)")


def _gate_docstring() -> str:
    """`scripts/automod/gate.py`'s module docstring, as the interpreter sees it."""
    from scripts.automod import gate as G
    doc = G.__doc__
    assert doc, "scripts/automod/gate.py has no module docstring to number"
    return doc


def _docstring_ordinals() -> dict[int, str]:
    """The docstring's rung rows as `{ordinal: name}`, refusing a doubled ordinal.

    The two spaces of indent matter: they are what separates a rung row from
    prose that happens to start with a number, and they are how the table is
    laid out in the first place.
    """
    found: dict[int, str] = {}
    for line in _gate_docstring().splitlines():
        m = GATE_RUNG_ROW.match(line)
        if m:
            n, name = int(m.group(1)), m.group(2)
            assert n not in found, (
                f"gate.py's docstring numbers {found.get(n)!r} and {name!r} both "
                f"{n}: a rung added to the ladder has to be inserted at its own "
                "position, not appended to the table")
            found[n] = name
    return found


def _docstring_row_of(name: str) -> str:
    """The whole rung-table line the docstring uses for `name`."""
    for line in _gate_docstring().splitlines():
        m = GATE_RUNG_ROW.match(line)
        if m and m.group(2) == name:
            return line
    raise AssertionError(f"gate.py's docstring has no rung row for {name!r}")


def test_the_gate_docstring_numbers_every_rung_including_the_conditional_ones(monkeypatch):
    """clause 1: one ladder, one numbering, the conditional rungs inside it and marked.

    Each of the twelve rungs must appear as `N name` with `N` its position in the
    order `Gate.run` builds (`preflight` 0 through `drill` 11), and the two
    conditional ones — `frontend` 4, `prompt_surface` 6 — must say CONDITIONAL on
    their own row rather than be explained in a paragraph beside the table. The
    sentence that explained why two rungs were "not numbered above" has to stay
    gone: while it stands, the docstring's numbering is optional, and a citation
    can pick either convention and claim to be right.
    """
    real = _real_ladder(monkeypatch)
    doc = _gate_docstring()
    by_name = {name: i for i, name in enumerate(real)}
    ordinals = _docstring_ordinals()
    assert sorted(ordinals) == list(range(len(real))), (
        f"the docstring numbers its rungs {sorted(ordinals)} for a ladder of "
        f"{len(real)}: every rung takes the index it has in Gate.run")
    assert set(ordinals.values()) == set(real), (
        f"docstring rungs {sorted(ordinals.values())} are not the executed "
        f"names {sorted(real)}")
    for name in real:
        assert ordinals[by_name[name]] == name, (
            f"{name} belongs at {by_name[name]} but the docstring puts "
            f"{ordinals[by_name[name]]!r} there")
    for name in ("frontend", "prompt_surface"):
        row = _docstring_row_of(name)
        assert "CONDITIONAL" in row, (
            f"the {name} row must be marked CONDITIONAL at its own position; a "
            f"conditional rung described only in prose reads as a rung that "
            f"always runs: {row!r}")
    assert "not numbered above" not in doc, (
        "the docstring is back to explaining rungs outside its numbering")


def test_the_gate_docstring_ordinals_are_the_executed_ladder_positions(monkeypatch):
    """clause 2: parse the docstring's ordinals against the order that RUNS.

    A rung inserted in the middle shifts every position after it, and before this
    node existed that shift silently invalidated each prose citation that quoted a
    number — which is how ten sites came to name `drill`, `venv` and
    `canary_smoke` by numbers that were neither the docstring's nor the ladder's.
    Inserting a rung at the END is still free: it becomes `len(ladder)`, and the
    docstring gains one row, and both are the change the commit says it is.
    """
    real = _real_ladder(monkeypatch)
    found: dict[int, str] = {}
    for line in _gate_docstring().splitlines():
        m = GATE_RUNG_ROW.match(line)
        if m:
            n, name = int(m.group(1)), m.group(2)
            assert n not in found, (
                f"gate.py's docstring numbers {found.get(n)!r} and {name!r} both "
                f"{n}: one rung must be added to the ladder and its row renumbered")
            found[n] = name
    assert found == dict(enumerate(real)), (
        f"docstring says {found} but Gate.run executes {dict(enumerate(real))}; "
        "the docstring's ordinals are what prose citations quote, so a rung "
        "inserted anywhere but the end has to be renumbered in the same commit")


def test_the_gate_docstring_states_the_count_of_rungs_that_run(monkeypatch):
    """clause 3: the count word in gate.py's first line is checked against the ladder.

    "twelve rungs" in prose is a second definition of the ladder, and the second
    definition is the one that goes stale — §4's own count word already gets this
    check (`test_the_doc_rung_count_matches_the_ladder_that_runs`) and the module
    docstring did not, so a thirteenth rung could be added with the code, the doc
    table and the docstring each claiming a different total.
    """
    real = len(_real_ladder(monkeypatch))
    stated = re.search(r"\b([A-Za-z]+) rungs, cheapest first", _gate_docstring())
    assert stated, "gate.py's docstring no longer states the rung count in line 1"
    word = stated.group(1).lower()
    assert word in RUNG_NUMBERS, f"unparseable rung count {word!r}"
    assert RUNG_NUMBERS[word] == real, (
        f"gate.py's docstring states {word!r} rungs but Gate.run executes {real}")


def test_no_gate_rung_is_cited_by_a_bare_number(monkeypatch):
    """clause 4: a rung is cited BY NAME, because two numberings existed and both were wrong.

    The scan's own list, and it excludes this file: the pattern is what it looks
    for, so the file that holds the pattern cannot also be the thing it refuses.
    Ten sites came through here naming `drill` (8), `venv` (1) and
    `canary_smoke` (1) with numbers — `spec.py` three, `rehearse.py` one,
    `mitigation_drill.py` one, `agent_mcp/automod.py` one, and four in the
    `test_automod_*` files. One of those four (`test_automod_spec.py:652`) hid
    behind a "rung 0" filter in the item's own scan, which is why this one scans
    every match on a line rather than the first.
    """
    real = len(_real_ladder(monkeypatch))
    paths = [ROOT / g for g in CITATION_SCAN_FILES]
    for glob in CITATION_SCAN_GLOBS:
        paths.extend(sorted(ROOT.glob(glob)))
    seen, offenders = 0, []
    for path in paths:
        if path.name == Path(__file__).name:
            continue
        assert path.is_file(), f"the citation scan names {path}, which is not a file"
        seen += 1
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for m in RUNG_CITATION.finditer(line):
                if 1 <= int(m.group(1)) <= real:
                    offenders.append(f"{path.relative_to(ROOT)}:{n}: {line.strip()[:88]}")
    assert seen >= 12, f"the scan covered only {seen} files; its glob list rotted"
    assert not offenders, (
        "gate rungs are named, not numbered: this ladder has been re-ordered "
        "twice, and a bare ordinal is a citation no reader can resolve. "
        "Sites still citing by number:\n  " + "\n  ".join(offenders))


def test_the_sites_that_named_a_number_now_name_their_rung():
    """clause 4's other half: the rewritten citations actually say which rung.

    Refusing the bare number is half of it; the sentence has to survive with the
    name in it, or the fix is a deletion that leaves the reader with less than
    they had. Each anchor locates one of the ten rewritten sites.
    """
    assert len(NAMED_RUNG_CITATIONS) == 10, "one anchor per rewritten site"
    for rel, anchor, rung in NAMED_RUNG_CITATIONS:
        text = (ROOT / rel).read_text(encoding="utf-8")
        hit = [ln for ln in text.splitlines() if anchor in ln]
        assert hit, f"{rel}: no line contains {anchor!r} — the citation moved"
        assert any(rung in ln for ln in hit), (
            f"{rel}: the citation at {anchor!r} no longer names {rung!r}: {hit[0][:88]}")


def test_the_automod_tool_schemas_the_model_reads_cite_no_rung_by_number():
    """The one place a rung number was READ BY A MODEL, checked across that seam.

    `agent_mcp/automod.py`'s `skip_smoke` description said "Skip the live-LLM turn
    (rung 5)". That string does not stay in the repo: `list_tools()` ships it over
    MCP `tools/list`, and the model reads it before deciding whether to ask for a
    skip — under the docstring's numbering 5 was `review`, under the executed
    ladder it was `tests`, and the rung it actually skips is `canary_smoke`
    (`gate.py` records it as SKIPPED for an unreachable engine). A file-level grep
    proves the bytes; this calls `list_tools()` and reads the schema a client
    receives, which is the same claim one boundary further out.
    """
    import asyncio
    import json

    from agent_mcp import automod as A

    tools = asyncio.run(A.list_tools())
    assert tools, "agent_mcp/automod.py exposes no tools to check"
    for tool in tools:
        shipped = json.dumps(tool.input_schema) + (tool.description or "")
        for m in RUNG_CITATION.finditer(shipped):
            assert not 1 <= int(m.group(1)) <= 12, (
                f"{tool.name}'s schema cites rung {m.group(1)} by number; a "
                "number is ambiguous here in a way it is not in a comment — the "
                "model has no other convention to disambiguate it")
    gate_tool = next(t for t in tools if t.name == "automod_gate")
    skip = gate_tool.input_schema["properties"]["skip_smoke"]["description"]
    assert "canary_smoke" in skip, (
        f"the skip_smoke description no longer names the rung it skips: {skip!r}")


# ── the canary_smoke row and the trace it reports (#3055) ──────────────────

def test_the_canary_smoke_row_says_the_trace_diff_is_informational():
    """#3055 clause 4: §4's rung table is where an operator asks what a rung can
    refuse, and the `canary_smoke` row said only "a build that starts but
    cannot dispatch a tool" while the rung also ships a per-feature trace diff
    beside its verdict — `grep -n trace architecture/automod.md` returned zero
    hits against five for `canary_smoke`.

    This is the class of prose the file header calls load-bearing: a sentence
    that disarms a metric. Read optimistically, an undocumented trace diff is
    the thing that refuses a promotion because the model's event stream moved —
    which #828 measured as impossible to arm (strict event equality is 0 of 9
    consecutive pairs on one healthy build, so any floor on it fires every
    round). Read pessimistically, a reader discounts the rung entirely. The row
    now says which. `grep -c informational` over a 301 KB file is not the check:
    the sentence has to be on the row a reader is actually looking at, so the
    row is read here by its leading cell.
    """
    import inspect

    from scripts.automod import canary_smoke as CS

    text = DOC.read_text(encoding="utf-8")
    rows = [ln for ln in text.splitlines() if ln.startswith("| canary_smoke |")]
    assert len(rows) == 1, f"the rung table row is gone or duplicated: {rows}"
    row = " ".join(rows[0].lower().split())
    assert "informational" in row, rows[0]
    assert re.search(r"must never fail (?:this|the) rung", row), (
        f"the row does not forbid a trace difference failing the rung: {rows[0]}")
    assert "no agreement floor is armed" in row, (
        f"the row leaves the floor question open: {rows[0]}")
    assert "human call" not in row, "the doc re-opens the question #828 closed"

    # The row points at the assertions instead of the metric, so the pointer is
    # followed: the function it names must still be the one holding them.
    body = inspect.getsource(CS.run)
    for feature in ("tool_called", "tool_result_ok", "done", "response_chars"):
        assert feature in body, (
            f"the row cites `canary_smoke.run` as the failure surface, but it "
            f"no longer checks {feature}")


# --- §4.5g The precheck/block-list reopen trigger is counted per review ROW -------
#
# `#1958` declined to widen the #1750 past-EOF block-list to deterministic prechecks
# and recorded the measurement that keeps the decline standing. Its comment stated the
# figures but not their JOIN KEY, and #3102 restated the standing trigger as a join on
# `round_id` — a round, not a row. The two joins disagree on the same ledger: per row
# the co-occurrence is 0, per round it is 1. A re-measurement written from the round
# wording therefore "reopens" a ruling the ledger does not support, which is the one
# thing the comment exists to prevent. #3104 puts the join key, the re-measured dated
# figure set and the single round-level false positive into the comment, and this
# section is why they cannot silently rot again: the #3037 row-7 precedent, applied to
# a code comment instead of a doc table.
#
# The pin reads the shipped file, never a copy of the figures kept here — two carriers
# of one measurement that each hold their own numbers are what rotted in the first
# place (§4.5f).

REVIEW_PY = ROOT / "scripts" / "automod" / "review.py"

#: The ruling sentence that opens the trigger comment inside `parse_review`. The block
#: is found from this anchor outward over contiguous comment lines, so the pin follows
#: the paragraph when it moves and does not depend on a line number.
PRECHECK_TRIGGER_ANCHOR = "Deterministic prechecks stay out of this block-list"

#: The join key, the precheck condition and the two things that are NOT the trigger's
#: join. Every one of these was either absent or the opposite of the truth before #3104.
ROW_JOIN_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("the count is stated per review row", re.compile(r"\bper review row\b", re.I)),
    ("one row carrying BOTH conditions",
     re.compile(r"one `review` event.{0,300}?both", re.I | re.S)),
    ("the precheck condition is severity blocking",
     re.compile(r'severity:\s*"blocking"')),
    ("the unreliable condition is non-empty", re.compile(r"non-empty `unreliable`")),
    ("round_id is named as NOT the join",
     re.compile(r"`round_id` is not the trigger's join", re.I)),
    ("why a round is the wrong unit", re.compile(r"many review rows", re.I)),
    ("what the round join manufactures",
     re.compile(r"(?:never happened|manufactur)", re.I)),
)

#: The dated figure set #3104 re-measured, plus the reach of the reading. Each figure
#: is matched in place, and the date is a needle too: an undated set is a set nobody can
#: tell is stale, which is exactly how the 2026-10-01 numbers outlived their own ledger.
DATED_FIGURES_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("the reading's publication date", re.compile(r"2026-10-21")),
    ("the review-row denominator", re.compile(r"2,?167")),
    ("zero rows carry both", re.compile(r"\b0\b.{0,30}?\bboth\b", re.I | re.S)),
    ("rows with a blocking precheck",
     re.compile(r"\b42\b.{0,60}?blocking", re.I | re.S)),
    ("rows with a non-empty unreliable",
     re.compile(r"\b95\b.{0,60}?unreliable", re.I | re.S)),
    ("the live ledger", re.compile(r"`promotions\.jsonl`")),
    ("the rotated archives are in scope", re.compile(r"promotions-archive-")),
    ("how much a live-only re-check misses",
     re.compile(r"(?:only 675|under a third)", re.I)),
)

#: The 2026-10-01 figures #3104 retires. Word boundaries matter: the round id
#: `SM_20260928_133329` the block now names ends in digits that contain a bare `32`, and
#: a needle that trips inside a round id is a needle that gets deleted rather than kept.
RETIRED_FIGURE_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("the retired denominator 1,118", re.compile(r"\b1,118\b")),
    ("the retired blocking-precheck count 32", re.compile(r"\b32\b")),
    ("the retired unreliable count 24", re.compile(r"\b24\b")),
)

#: The verbatim retired sentence, kept here as a positive control. Every needle above
#: must bite it: an absence assertion whose pattern matches nothing is not a guard.
RETIRED_SENTENCE = ("measured 2026-10-01 over the ledger's review rows it has happened "
                    "0 times in 1,118 (32 rows carry a blocking precheck, 24 a non-empty "
                    "`unreliable`, none both)")

#: The one round the round-level join hits, and the row-level facts that dissolve it.
FALSE_POSITIVE_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("the round is named", re.compile(r"SM_20260928_133329")),
    ("it is the only round-level hit",
     re.compile(r"only round-level hit", re.I)),
    ("the blocking precheck is cited by file and line",
     re.compile(r"test_eval_corpus_guard\.py:1869")),
    ("it rides the attempt-charged row",
     re.compile(r"14:22:23Z.{0,140}?review_attempt: 2", re.S)),
    ("that row charged rather than spared",
     re.compile(r"no `external_blocker`", re.I)),
    ("the past-EOF rows carry the advisory precheck only",
     re.compile(r":1876.{0,80}?precheck|ADVISORY `:1876`", re.I | re.S)),
    ("the two attempt-spared rows are dated",
     re.compile(r"13:52:34Z.{0,60}?13:59:26Z", re.S)),
    ("the resolution: different rows of one round",
     re.compile(r"different rows of one round", re.I)),
)

#: The 23-row figure and the store it is counted over. This is the trap one level down:
#: a `review` event carries no gate key, so a "23 past-EOF rows carry no blocking
#: precheck" claim is only checkable by joining a `gate` row to a `review` row unless the
#: block says which population the 23 belongs to.
GATE_POPULATION_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("23 is stated as a count of gate rows",
     re.compile(r"\b23 rows\b.{0,200}?\bgate rows\b", re.I | re.S)),
    ("the gate rung is named", re.compile(r'`rung: "review"`')),
    ("its denominator", re.compile(r"2,?570")),
    ("the attempt-spared test", re.compile(r"no `review_attempt` key", re.I)),
    ("why it cannot be a review-row count",
     re.compile(r"`review` event carries no gate key", re.I)),
    ("0 of the 23 pair with a blocking precheck",
     re.compile(r"\b0 of (?:those )?23\b.{0,120}?blocking", re.I | re.S)),
)


def _precheck_trigger_block() -> str:
    """The `#1750` trigger comment in `parse_review`, '#' stripped and whitespace
    collapsed, found from the ruling sentence outward over contiguous comment lines.

    The walk covers the whole comment the ruling lives in, not just its first
    paragraph, because the false positive and the gate-row population are the second and
    third paragraphs of that same block. The collapse is `_flat`'s: without it, a retired
    figure re-wrapped across a line break would dodge a needle that exists to forbid it.
    """
    lines = REVIEW_PY.read_text(encoding="utf-8").splitlines()
    idxs = [i for i, ln in enumerate(lines) if PRECHECK_TRIGGER_ANCHOR in ln]
    assert len(idxs) == 1, (
        f"`{PRECHECK_TRIGGER_ANCHOR!r}` appears {len(idxs)} times in review.py; the "
        "trigger comment is found by that sentence and one pin cannot grade two")
    i = idxs[0]
    j = i
    while j > 0 and lines[j - 1].lstrip().startswith("#"):
        j -= 1
    k = i + 1
    while k < len(lines) and lines[k].lstrip().startswith("#"):
        k += 1
    body = "\n".join(ln.strip().lstrip("#") for ln in lines[j:k])
    block = " ".join(body.split())
    assert len(block) > 400, (
        f"the comment block around the anchor collapsed to {len(block)} chars — the "
        "anchor's paragraph is no longer the block #3104 re-wrote")
    return block


def test_the_precheck_reopen_trigger_states_its_join_is_per_review_row():
    """#3104 clause 1: the block names its own join, and names `round_id` as NOT it.

    The hazard is one review event that carries both a `blocking` precheck and a
    non-empty `unreliable`, because that one row is the unit `rung_review` short-circuits
    on (gate.py returns with `external_blocker` and no `review_attempt` before
    `decide_with_entries` is reached). The block has to say the unit, because the
    measurement without it has two honest answers that differ.
    """
    block = _precheck_trigger_block()
    for label, res in ROW_JOIN_RES:
        assert res.search(block), (
            f"the trigger block no longer states {label}, which is what tells a "
            "re-measurer which join reproduces the ruling's own figure")


def test_the_precheck_reopen_trigger_carries_the_dated_figure_set_and_not_the_retired_one():
    """#3104 clause 2: 2026-10-21's reading is in the block, 2026-10-01's is gone.

    The re-measured set is 0 co-occurrences in 2,167 review rows, 42 rows with a blocking
    precheck and 95 with a non-empty `unreliable`, over the live `promotions.jsonl` AND
    its `promotions-archive-*` rotations — the rotations are 1,492 of those 2,167 rows,
    so a re-check that reads only the live file answers for under a third of the
    population and looks identical to one that read all of it. The retired figures
    (denominator 1,118, blocking 32, unreliable 24) are asserted absent with needles
    first shown to bite the verbatim retired sentence: the unreliable count had already
    quadrupled while the co-occurrence stayed 0, so a stale figure is not a harmless one.
    """
    block = _precheck_trigger_block()
    for label, res in DATED_FIGURES_RES:
        assert res.search(block), f"the trigger block no longer states {label}"
    for label, res in RETIRED_FIGURE_RES:
        assert res.search(RETIRED_SENTENCE), (
            f"the {label} needle no longer bites the sentence it exists to forbid, so "
            "the absence check below proves nothing")
        assert not res.search(block), (
            f"the trigger block carries the retired 2026-10-01 figure again ({label}); "
            "one dated figure set belongs in the block at a time")


def test_the_precheck_reopen_trigger_names_the_round_level_false_positive():
    """#3104 clause 3: `SM_20260928_133329` is named, and why its hit is manufactured.

    The round has four `review` rows. Its blocking precheck
    (`tests/test_eval_corpus_guard.py:1869`) rides the 14:22:23Z row, whose gate row
    charged the attempt (`review_attempt: 2`, no `external_blocker`); the two past-EOF
    attempt-spared rows (13:52:34Z, 13:59:26Z) each carry only the ADVISORY `:1876`
    precheck. No single row pairs the two conditions, so the round join's lone hit is an
    artefact of the join — which is precisely the sentence that stops the next reader
    reading `1` as evidence to reopen the ruling.
    """
    block = _precheck_trigger_block()
    for label, res in FALSE_POSITIVE_RES:
        assert res.search(block), (
            f"the trigger block no longer states {label}: without the row-level "
            "resolution the named round reads as real evidence against the ruling")


def test_the_precheck_reopen_trigger_states_the_23_rows_as_a_gate_population():
    """#3104 clause 4: the 23 is the `gate` `rung: "review"` population, not review rows.

    23 of 2,570 gate rows carry `external_blocker` with `past EOF` in `detail` and no
    `review_attempt` key, and joining each back to the `review` row of the same timestamp
    yields 0 with a blocking precheck. The distinction is not pedantry: a `review` event
    has no gate key at all, so a block that said "0 of the 23 review rows" would be
    uncheckable except by the very round-to-round join this section exists to rule out.
    """
    block = _precheck_trigger_block()
    for label, res in GATE_POPULATION_RES:
        assert res.search(block), (
            f"the trigger block no longer states {label}, which is what keeps the 23 "
            "from being re-read as a review-row count")


# ─── the end-of-turn detector a rebuild has to receive (#3252) ─────────────
#
# `architecture/voice.md`'s voice-asset table used to tell a re-imager that the
# detector `config.yaml` names was untracked, unfetched and to be copied from a
# backup; `SETUP.md` never named it at all, and its voice-model paragraph said the
# fetch script brings down the worker's models. Both sentences were true when the
# row was written and both are false now, and a doc node is the only thing that
# keeps a well-meaning arch review from writing the gap back — #3252's own triage
# cites the row as the artifact that reported the hole. Checked flat (this repo
# wraps at ~80 columns, so a phrase split across two lines is the same sentence)
# and scoped to the one paragraph or table row, because a whole-file grep for
# "turn-1-mini" passes the moment the word appears in an unrelated section.

#: The doc this node reads. `DOC` above is `architecture/automod.md`; the voice-asset
#: table lives in `architecture/voice.md`, and reusing `DOC` would have the node grade
#: the wrong page and report a pass.
VOICE_ASSET_TABLE = ROOT / "architecture" / "voice.md"

#: The detector, as `config.yaml` names it, and the size the blob is committed at.
DETECTOR_PATH = "agent-services/models/turn-1-mini/onnx/turn-1-mini.step.onnx"
DETECTOR_BYTES = "21,825,125"

#: The restore paragraph's marker, and the fetch paragraph it must be distinguished
#: from: the one that says what `fetch-voice-models.sh` brings down.
DETECTOR_MARKER = "**The end-of-turn detector the config ships"
FETCH_MARKER = "The voice worker's larger models"

#: The row #3252 replaced, verbatim, for the control that says the check below can
#: fail. Kept as a constant rather than a manual paste so a reader can see the exact
#: wording the node refuses.
RETIRED_VOICE_MD_ROW = (
    "| `agent-services/models/turn-1-mini/onnx/turn-1-mini.step.onnx` (22 MB, plus a "
    "6 MB int8 sibling) | **no — and nothing fetches it.** "
    "`turn_detection.backend` has been `turn-1-mini` since `fed5ad3f` (2026-10-09), the "
    "file is untracked, and `fetch-voice-models.sh` does not list it, so `--check` passes "
    "on a tree where the worker cannot boot (a missing model raises in "
    "`build_turn_detector`). Copy it from a backup, or set `backend: smart-turn`, until "
    "the fetch list catches up |")

#: The same paragraph, in the shape it had before the row existed at all: the detector
#: named nowhere, so the fetch paragraph read as the complete list of what a rebuild
#: brings down.
RETIRED_SETUP_PROSE = (
    "The voice worker's larger models — Smart Turn, Parakeet ASR and the streaming ASR, "
    "~1.1 GB — are untracked and re-downloadable: "
    "`bash agent-services/setup/fetch-voice-models.sh` (size-checked; `--check` reports "
    "only). `setup-all.sh` runs it.")


def _paragraph(text: str, marker: str) -> str:
    """The one markdown paragraph of `text` opening at `marker`, flattened, or fail.

    Cut on the blank line first and flattened second: flattening the whole file before
    searching destroys the very boundary that scopes the claim, so a node built that way
    reads the rest of SETUP.md as one paragraph and passes on a sentence two screens
    away. Paragraph-scoped rather than file-scoped for the standing reason in this file —
    a claim moved into an unrelated section still satisfies a whole-file `in`, and the
    claim here is about where a reader asking "what must I fetch" finds the answer.
    """
    start = text.find(marker)
    assert start >= 0, (
        f"SETUP.md lost the paragraph opening {marker!r} — the voice-model restore prose "
        f"is where a rebuild reader learns what to fetch and what not to (#3252)")
    end = text.find("\n\n", start)
    raw = text[start:] if end < 0 else text[start:end]
    return " ".join(raw.split())


def _voice_md_rebuild_row(text: str) -> str:
    """The detector's row in `architecture/voice.md`'s voice-asset table, or fail.

    Matched on the leading cell so the row travels with the doc's re-wrapping and
    re-sorting; a heading-scoped reader would sweep in every other asset's row and let a
    stale instruction survive in a row this node never looked at.
    """
    rows = [ln for ln in text.splitlines()
            if ln.lstrip().startswith("|") and DETECTOR_PATH in ln]
    assert len(rows) == 1, (
        f"architecture/voice.md's voice-asset table holds {len(rows)} rows naming "
        f"{DETECTOR_PATH}; exactly one is what a re-imager reads, and 0 means the table "
        f"stopped telling them the detector arrives with the clone (#3252)")
    return rows[0]


def _assert_setup_names_the_detector(paragraph: str) -> None:
    """What the restore prose has to say about the detector, on the words."""
    low = paragraph.lower()
    assert DETECTOR_PATH in paragraph, (
        f"the restore prose no longer names the path config.yaml boots, so a reader "
        f"cannot tell it from the models they must fetch: {paragraph!r}")
    assert DETECTOR_BYTES in paragraph, (
        f"the byte count is the thing that makes a tracked-blob decision reviewable — a "
        f"row saying '22 MB' cannot be argued with; {paragraph!r}")
    assert "tracked" in low and "git" in low, (
        f"the prose has to say the file is tracked in git, which is the whole claim a "
        f"re-imager acts on: {paragraph!r}")
    assert "fetch-voice-models.sh" in paragraph and "unverified" in low, (
        f"the prose has to say it is deliberately NOT a fetch-script row and why — the "
        f"upstream URL is unverified, which is the reason route (a) was not taken: "
        f"{paragraph!r}")


def _assert_row_says_the_detector_is_tracked(row: str) -> None:
    """The rebuilt table row: tracked, sized, and no instruction to go elsewhere."""
    low = row.lower()
    assert DETECTOR_BYTES in row, f"the row lost its byte count: {row!r}"
    assert "**yes**" in row and "force-added" in low, (
        f"the row no longer says the detector is force-added and tracked, which is what "
        f"a re-imager needs to stop looking for a fetch command: {row!r}")
    for stale in ("copy it from a backup", "nothing fetches it", "smart-turn",
                  "from a backup"):
        assert stale not in low, (
            f"the row tells a reader to {stale!r} again; the file is tracked since #3252, "
            f"so that instruction sends a rebuild to a backup that need not exist: {row!r}")


def test_setup_md_and_the_voice_asset_table_say_the_detector_arrives_with_the_clone():
    """Clause 5 of #3252: the two documents stop describing a restore hole that closed.

    Lives in this file because it is a doc-claim guard over two documents, and the seam
    it crosses is a human reader's next action: `bash fetch-voice-models.sh` after a
    rebuild is what SETUP.md tells a person to do, and the table row is what an arch
    review quotes. `tests/test_voice_model_restore.py` proves the file is in the index;
    nothing there reads these sentences, and a green suite with these sentences stale
    sends the next re-imager to a backup.

    The controls below run both checks over the retired text held in this file, so the
    checks are proved able to fail rather than merely green on the current doc.
    """
    setup = (ROOT / "SETUP.md").read_text(encoding="utf-8")
    _assert_setup_names_the_detector(_paragraph(setup, DETECTOR_MARKER))
    # The fetch paragraph must stay honest about its own scope: turn-1-mini may not
    # appear in it, since the script does not and must not carry the file.
    fetch = _paragraph(setup, FETCH_MARKER)
    assert "turn-1-mini" not in fetch, (
        f"the fetch paragraph names turn-1-mini as something the script brings down: "
        f"{fetch!r}")
    assert "~1.1 gb" in fetch.lower(), (
        f"the fetch paragraph lost the models it does cover: {fetch!r}")

    row = _voice_md_rebuild_row(VOICE_ASSET_TABLE.read_text(encoding="utf-8"))
    _assert_row_says_the_detector_is_tracked(row)

    with pytest.raises(AssertionError) as stale_row:
        _assert_row_says_the_detector_is_tracked(RETIRED_VOICE_MD_ROW)
    assert "backup" in str(stale_row.value), str(stale_row.value)
    # The retired prose names the detector nowhere, so the paragraph scoper refuses it
    # before any of the word checks run — which is the failure mode: silence, not a lie.
    with pytest.raises(AssertionError) as missing:
        _assert_setup_names_the_detector(RETIRED_SETUP_PROSE)
    assert DETECTOR_PATH in str(missing.value), str(missing.value)


# ── #4060: §11's `rounds/<id>/` row must carry the ruling that exempts it ─────
#
# §11 has named the `rounds/<id>/` directory since `412a8012` (2026-09-11), and it named
# nothing else about it: `1037` occurred in this document only in the Review log, and
# `retention`, `exempt`, `sweep` and `groundskeeper` returned nothing across §10-§13. So a
# reader of the state table learned that the loop keeps per-round state, learned nothing
# about whether anything may ever clear it, and had no way to discover that a ruling keeps
# it or that the weekly sweep now re-measures it against two figures. The row is where the
# ruling becomes findable; this node is what stops the row going back to a bare file list.

def _sweep_constants():
    """The sweep's two reopen bounds, read from the module rather than carried here.

    A doc node that compared the prose against numbers written into this test file would
    be two copies of a bound going stale together — which is the #4060 defect, one file
    away. Loading the script is how `tests/test_retention_sweep.py` reads it too.
    """
    import importlib.util

    script = ROOT / "scripts" / "groundskeeper" / "retention-sweep.py"
    spec = importlib.util.spec_from_file_location("rs_4060_doc", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.STATE_ROUNDS_REOPEN_DIRS, mod.STATE_ROUNDS_REOPEN_MB


def test_section_11_names_the_ruling_and_both_reopen_bounds_beside_the_rounds_row():
    """Clause 5: the exemption is readable from the state table, not only from the log."""
    import re as _re

    text = DOC.read_text(encoding="utf-8")
    assert "## 11. State" in text and "\n## 12" in text, "§11 lost its heading or its end"
    section = text.split("## 11. State", 1)[1].split("\n## 12", 1)[0]

    rows = [ln for ln in section.splitlines() if ln.startswith("| `rounds/<id>/`")]
    assert len(rows) == 1, f"§11 must carry exactly one rounds row, found {len(rows)}"
    flat = " ".join(rows[0].split())

    dirs_bound, mb_bound = _sweep_constants()
    for needle in ("#1037", "groundskeeper retention sweep", "store 28",
                   "STATE_ROUNDS_REOPEN_DIRS", "STATE_ROUNDS_REOPEN_MB",
                   f"({dirs_bound:,} dirs)", f"({mb_bound} MB)",
                   "never a licence to delete"):
        assert needle in flat, (
            f"the §11 rounds row no longer states {needle!r}, so the ruling that exempts "
            f"this store is not findable from the state table: {flat[:200]}...")

    assert _re.search(r"20\d\d-\d\d-\d\d", flat), (
        "the row states a measurement with no date beside it, which is the form #4060 "
        "was filed against")
    assert "825" not in flat and "24 MB" not in flat, (
        f"the retired figure is back in the row, and a retired number loose in a live "
        f"table is a number a skimming reader takes for current: {flat[:200]}...")


def test_the_parked_tag_is_described_as_the_triage_fallback_never_a_hold_on_a_person():
    """`parked` has meant one thing since 2026-09-27: a `worth: low` draft that is
    `triage_pool`'s fallback, offered when nothing unparked waits. Three published
    places still called it a hold until a person removed the tag — the §3.2e bullet,
    the `PARKED_TAG` comment in `scripts/automod/backlog.py`, and the activity line
    `scripts/automod/sweep.py` writes on every park — and a nightly skill used that
    sentence to excuse a live item as unowned. All three are pinned here together,
    since a reader meets any one of them as the definition.
    """
    text = DOC.read_text(encoding="utf-8")
    at = text.index("- *Parked replaces expiry as the exit.*")
    bullet = " ".join(text[at:text.index("\n- ", at + 1)].split())
    assert "A person promotes it by removing the tag" not in bullet, bullet
    assert "last in `triage_pool`" in bullet and "nothing unparked waits" in bullet, bullet
    assert "out of `select_cluster`" in bullet, bullet
    assert "holds nothing for a person" in bullet, bullet

    src = (ROOT / "scripts" / "automod" / "backlog.py").read_text(encoding="utf-8")
    block = src[src.index("# ── The sweep's rank"):src.index('PARKED_TAG = "parked"')]
    flat = " ".join(ln.lstrip("# ").strip() for ln in block.splitlines())
    assert "a person promotes it" not in flat and "out of every pool" not in flat, flat
    assert "`triage_pool`'s fallback" in flat, flat
    assert "Never a hold on a person" in flat, flat
    assert "no dispatch effect on an `up_next` item" in flat, flat

    sweep = (ROOT / "scripts" / "automod" / "sweep.py").read_text(encoding="utf-8")
    assert "until a person removes the tag" not in sweep
    assert "parked: the triage pool's fallback" in sweep


# ── #5195: the one published count of clauses stored at the clause cap ────────
#
# §3 of this page told the story of the 600-character cut and published no count of
# what the cut left, so two scans of the same board were quotable against each other
# (109 derived by the named predicate, 33 by a scan keyed on the clause's punctuation
# instead, a rival 75 that no scan run here reproduces) and the page could not settle
# which was right. The row now published beside that story is findable by this
# marker, and the five nodes below grade it — one per acceptance clause of #5195.
#
# No node here reads the live vault, and none carries the figures as literals.
# `pytest.ini` marks `live_vault` and the gate runs `-m "not live_vault"`, so a
# node that re-ran the scan would certify nothing at the gate; and a node holding
# `112`/`109` as its expectation would redden the next time someone honestly
# refreshes a row that invites refreshing. What is pinned is the DERIVATION the
# row names, the cohort it describes, the date that bounds the figure, the ruling
# that keeps it, and that it has one published home.
CLAUSE_ROW_MARKER = "**The at-cap clause cohort, MEASURED"

# The definition #5195 exists to end: a count of clause pointers given by its
# punctuation ("the em-dash scan") instead of by the predicate that produces it.
# Any of these in the row means the page is back to naming a scan nobody can
# re-run, which is the ambiguity the ruling picked one predicate to close.
DASH_SCAN_PHRASES = ("em-dash", "em dash", "dash-based", "dash scan",
                     "dash-delimited", "trailing dash", "ending in a dash")

# Ends a sentence only where a period is followed by whitespace and a sentence
# opener, so `~/obsidian/backlog/*.md.` and `2026-12-14` inside a run of prose do
# not cut one mid-claim.
DOC_SENTENCE_RX = re.compile(r"(?<=[.!?])\s+(?=[A-Z(*`_$])")

# Prose about the at-cap clause COHORT. Hyphen-bound on purpose: "the round ended
# at the cap" is about iterations, and a guard that fired on prose like that is a
# guard a future writer learns to route around rather than satisfy.
CAP_COHORT_RX = re.compile(r"CLAUSE_MAX_CHARS|at-cap|clause cap\b|clauses? at exactly")
ANY_FIGURE_RX = re.compile(r"(?<![\w.,])\d[\d,]*(?![\w])")
PREDICATE_RX = re.compile(r"clause_pointer|CLAUSE_POINTER_RX")

# The rival count the 2026-12-14 ruling retired (#5120's owed entry). Bounded by a
# non-digit, non-dot lookbehind and a word edge, so `0.75`, `1,375` and `[75–81]`
# stay innocent while a bare `75` standing in a sentence about clauses is caught.
RIVAL_CLAUSE_COUNT_RX = re.compile(r"(?<![\w.])75(?![\w])")
CLAUSE_WORD_RX = re.compile(r"\bclauses?\b|CLAUSE")

DATE_RX = re.compile(r"20\d\d-\d\d-\d\d")


def _clause_row() -> str:
    """The page's one published at-cap cohort row, flattened onto a single line."""
    text = DOC.read_text(encoding="utf-8")
    hits = [m.start() for m in re.finditer(re.escape(CLAUSE_ROW_MARKER), text)]
    assert len(hits) == 1, (
        f"`architecture/automod.md` must publish the at-cap clause count exactly once; "
        f"found {len(hits)}. Two rows is two counts again, which is what #5195 closed.")
    end = text.find("\n\n", hits[0])
    assert end != -1, "the cohort row is the last block on the page"
    return " ".join(text[hits[0]:end].split())


def _doc_sentences() -> list[str]:
    """The page cut into sentences, for the claim-scoped guards in clause 5."""
    return [s for s in DOC_SENTENCE_RX.split(DOC.read_text(encoding="utf-8")) if s.strip()]


def _figure_before(row: str, anchor: str, window: int = 48) -> int:
    """The figure standing closest in front of `anchor`, read out of the row.

    The closest, not the first in the window: the row's sentence opens with the
    board-wide totals, and a leftmost match would take a total for the cohort.
    """
    at = row.index(anchor)
    segment = row[max(0, at - window):at]
    figures = ANY_FIGURE_RX.findall(segment)
    assert figures, (
        f"nothing within {window} characters in front of {anchor!r} states a number, so "
        f"the figure has come unstuck from the thing it counts: {row[:220]}...")
    return int(figures[-1].replace(",", ""))


def test_the_at_cap_cohort_row_names_the_predicate_by_symbol():
    """#5195 clause 1: the count is published with the predicate that derives it.

    The row has to name `backlog.clause_pointer` and `CLAUSE_POINTER_RX` in
    `scripts/automod/backlog.py`, and must not describe the scan by its
    punctuation. The seam across which this prose is load-bearing is the module:
    the row promises that re-running what it names re-derives what it states, so
    the node loads the module and exercises the predicate rather than trusting
    the spelling of a name in prose.
    """
    from scripts.automod import backlog

    row = _clause_row()
    for needle in ("backlog.clause_pointer", "CLAUSE_POINTER_RX",
                   "scripts/automod/backlog.py"):
        assert needle in row, (
            f"the at-cap cohort row no longer names {needle!r}, so the count on this "
            f"page cannot be re-derived from the page: {row[:200]}...")

    lowered = row.lower()
    for phrase in DASH_SCAN_PHRASES:
        assert phrase not in lowered, (
            f"the row describes the scan as {phrase!r} — a punctuation-first definition "
            f"is exactly the ambiguity #5195 was filed to end")

    assert callable(backlog.clause_pointer), "`clause_pointer` is no longer callable"
    assert backlog.clause_pointer.__name__ == "clause_pointer"
    assert isinstance(vars(backlog)["CLAUSE_POINTER_RX"], re.Pattern), (
        "`CLAUSE_POINTER_RX` is not the compiled pattern the row's prose describes")
    assert backlog.clause_pointer(
        "guards the tail of the contract — tests/test_automod_doc_claims.py"), (
        "`clause_pointer` finds no pointer at the end of a clause that carries one, so "
        "the cohort the row counts would not be the cohort the predicate selects")
    assert backlog.clause_pointer("a clause that ends in ordinary prose") == "", (
        "`clause_pointer` matched where there is no pointer, which would shrink the "
        "empty-pointer cohort the row publishes")


def test_the_at_cap_cohort_row_states_the_key_scanned_and_both_cohort_figures():
    """#5195 clause 2: what was counted, and both figures, each on its own label.

    The denominator is part of the defect. #5195's own body carried 5,131 where a
    scan of this board returns 5,133, and its findings warn that the same total
    read as FILES HOLDING CLAUSES is a different number again (3,653 of the 5,133
    carry one). So the row has to name the key it counted (`acceptance_clauses`),
    the glob it was read over, and label its file count as scanned: a bare
    "5,133 files" is the ambiguity this row exists to close, in a new place.
    The two cohort figures are located by the words that give them their meaning —
    the figure standing at `CLAUSE_MAX_CHARS` is the cohort, the figure standing at
    an empty `clause_pointer()` is its subset — and the only value compared against
    code is the cap itself, which the module owns.
    """
    from scripts.automod import backlog

    row = _clause_row()
    assert "`acceptance_clauses`" in row, (
        "the row no longer names the front-matter key it counted, so a re-derivation "
        f"could count any other clause list and agree with it: {row[:200]}...")
    assert "~/obsidian/backlog/*.md" in row, (
        "the row does not name the board it scanned, so its figures have no domain")
    assert re.search(r"\b[Ss]canned [\d,]+ files", row), (
        "the file count is not labelled as files scanned — the denominator ambiguity "
        "is why this item carried two file totals for a week")
    assert "files with clauses" not in row, (
        "the row calls its denominator files WITH clauses — that set is the smaller "
        "one, and a reader who re-runs the scan against the row gets a different "
        "count and concludes the row is wrong")

    at_cap = _figure_before(row, "CLAUSE_MAX_CHARS")
    no_pointer = _figure_before(row, "clause_pointer()", window=60)
    assert at_cap >= 1, f"an at-cap cohort of {at_cap} publishes nothing to rule on"
    assert 0 <= no_pointer <= at_cap, (
        f"the empty-pointer figure ({no_pointer}) is not a subset of the at-cap cohort "
        f"({at_cap}); one of the two labels has slid off its number")

    cap_written = re.search(r"CLAUSE_MAX_CHARS`? \((\d+)\)", row)
    assert cap_written, (
        "the row names the cap without its value, so the row cannot be re-run from "
        "the row")
    assert int(cap_written.group(1)) == backlog.CLAUSE_MAX_CHARS, (
        f"the row says CLAUSE_MAX_CHARS is {cap_written.group(1)} while "
        f"`scripts/automod/backlog.py` holds {backlog.CLAUSE_MAX_CHARS} — the figure in "
        "prose and the bound in code have come apart")


def test_the_at_cap_cohort_row_is_a_dated_snapshot_that_invites_its_own_refresh():
    """#5195 clause 3: the figure is dated, so it is a snapshot and not a live claim.

    The house form is the §11 rounds row: a date bound to the measurement, in
    `20xx-xx-xx`, on the same row. A date with no measurement is decoration and a
    measurement with no date is the #1228 failure — `test_background_runs_doc_claims.py`
    still carries that one — where a figure outlived the tree it counted. The date
    has to come BEFORE the figures, because that is the order a skimming reader
    meets them in.
    """
    row = _clause_row()

    dated = DATE_RX.search(row)
    assert dated, (
        f"the at-cap cohort row states figures with no date in `20xx-xx-xx` form, which "
        f"is the form #4060 was filed against: {row[:220]}...")
    assert dated.start() < row.index("CLAUSE_MAX_CHARS"), (
        "the date stands after the figures it measures: a reader takes the number as "
        "current and never reaches the date that bounds it")

    assert "dated snapshot" in row, (
        "the row does not say in words that its figures are a snapshot of a moving "
        "board, which is the sentence that stops the next reader trusting them as a "
        "property of the code")
    assert "re-run that predicate" in row and "this row's date" in row, (
        "the row publishes a dated figure with no instruction to refresh it, so the "
        "date silently becomes a stale claim")


def test_the_at_cap_cohort_row_records_the_ruling_to_leave_the_cohort_as_stored():
    """#5195 clause 4: the ruling is on the page, dated, with its reason.

    owed-check ruled on 2026-12-14 that the at-cap cohort stays as stored — no bulk
    re-word pass, no new scan item. That ruling was recorded only inside a `done`
    item's body, where nothing looks; a later reader who found the count and not the
    ruling would file the re-word scan all over again. So the row states the
    ruling, names the item that carries it, dates it, and says why: a clause is
    what a finished round was graded against, and re-wording one rewrites that
    record.
    """
    row = _clause_row()
    for needle in ("stay exactly as stored", "no bulk re-word pass",
                   "no new scan item", "#5120", "graded against"):
        assert needle in row, (
            f"the cohort row no longer states {needle!r}; the ruling that keeps this "
            f"cohort is not findable from the page that publishes its count")

    ruling = [s for s in _doc_sentences() if "as stored" in s]
    assert len(ruling) == 1, (
        f"{len(ruling)} sentences state the leave-as-stored ruling; a ruling written "
        "twice is a ruling two readers can quote differently")
    assert DATE_RX.search(ruling[0]), (
        "the ruling that leaves the cohort as stored carries no date, so a reader "
        "cannot tell whether the decision or the board moved first")


def test_no_at_cap_clause_count_stands_without_the_predicate_and_the_retired_rival_stays_retired():
    """#5195 clause 5: no un-predicated count on the page, and `75` stays retired.

    Two failure modes, one node. (a) A second count appears somewhere else on the
    page without the predicate beside it — the state this item opened in, where the
    page's number could not be traced to a scan. Every sentence that talks about the
    at-cap cohort and states a figure must therefore name the predicate in the same
    sentence. (b) The rival figure comes back as a clause count: the ruling
    retired `75` because no scan on this box reproduces it (the named predicate
    gives 109, a scan keyed on the clause's punctuation instead gives 33), and a
    retired number loose in a live page
    is a number a skimming reader takes for current — the §11 row's reason for
    forbidding `825`. The architecture pages as a set are checked too, because
    #5195's own premise was that the count lived on no page at all, and the fix is
    one published home, not two.
    """
    sentences = _doc_sentences()

    offenders = [s for s in sentences
                 if CAP_COHORT_RX.search(s) and ANY_FIGURE_RX.search(s)
                 and not PREDICATE_RX.search(s)]
    assert not offenders, (
        f"{len(offenders)} sentence(s) state a figure about the at-cap clause cohort "
        "with no predicate named beside it, so the page is back to publishing a count "
        f"no reader can re-derive: {' | '.join(' '.join(o.split())[:110] for o in offenders)}")

    cap_sentences = [s for s in sentences if "CLAUSE_MAX_CHARS" in s]
    assert len(cap_sentences) == 1, (
        f"{len(cap_sentences)} sentences name CLAUSE_MAX_CHARS; the cohort count is "
        "publishable once")

    rival = [s for s in sentences
             if RIVAL_CLAUSE_COUNT_RX.search(s) and CLAUSE_WORD_RX.search(s)]
    assert not rival, (
        f"the retired figure 75 is stated as a clause count in {len(rival)} sentence(s) "
        "— it is retired precisely because no scan here reproduces it, and the named "
        "predicate is the only derivation this page quotes")

    named_in = [p.name for p in sorted((ROOT / "architecture").glob("*.md"))
                if "CLAUSE_MAX_CHARS" in p.read_text(encoding="utf-8")]
    assert named_in == ["automod.md"], (
        f"`CLAUSE_MAX_CHARS` is named on {named_in}; #5195 was confirmed against a "
        "page set that named it nowhere, and the count has one home — this page's "
        "clause-cap story, not the background-runs page that first misfiled it")

    # One home means one PLACE as well as one page. The row belongs beside the
    # story that explains what the cohort is — the §3 paragraph about the
    # acceptance check being cut in the ledger — because a figure that lands in
    # an unrelated section is a figure no reader of that story ever meets. That
    # is also why the item's own body first asked for `background-runs.md`: the
    # number had no section, so it got filed wherever a scan happened to run.
    # The section is found FROM the story, not by a heading number, so a
    # renumbering moves this assertion with the prose instead of reddening it.
    text = DOC.read_text(encoding="utf-8")
    story = text.find("600 chars in the ledger")
    assert story != -1, (
        "the §3 narrative about the clause cap being cut in the ledger is gone from "
        "the page; the cohort row's anchor is that story, so this node and the row "
        "have to be re-anchored together, not one without the other")
    headings = [m.start() for m in re.finditer(r"(?m)^#{2,4} .*", text)]
    section_start = max(h for h in headings if h < story)
    section_end = min((h for h in headings if h > story), default=len(text))
    row_at = text.index(CLAUSE_ROW_MARKER)
    assert section_start <= row_at, (
        "the cohort row now sits ABOVE the story that defines the cohort it counts, "
        "so a reader meets the figures before learning what was cut")
    assert row_at < section_end, (
        "the cohort row has left the section holding the clause-cap story; it is a "
        "stray figure again, which is the state #5195 was filed from")
