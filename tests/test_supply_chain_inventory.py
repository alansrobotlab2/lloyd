"""The observed component inventory (#2593 clauses 2, 3, 4).

`app.harness.supply_chain` answers "does the tree *declare* a vulnerable
package?". These nodes pin the other question, the one the board keeps citing
and nothing could answer: "is the thing that just got a disclosure in it on this
box, and where". Three separate claims, and each has to be shown to be able to
fail, because the failure mode of an inventory is that it reads nothing and
reports a clean set:

  * an inventory that reads `*/dist-info/METADATA` from roots the box actually
    runs, and keeps which interpreter installed what;
  * a scan target synthesised from that inventory, pushed through the same
    offline argv the declared scan uses, with the parse count pinned against the
    inventory so a target the parser choked on cannot arrive as zero;
  * the component kinds no advisory feed can see, which must be queryable and
    must be structurally unable to move a verdict.

The roots are all planted. Nothing here reads `~/.venvs` or the real vault: a
test that passes by measuring the box it runs on is a snapshot, and the machine
moves (the `~/lloyd-data` root incident is the standing reminder). The one place
a real box is consulted — `test_the_inventory_finds_the_component_declared_in_the
provenance_of_the_one_real_install_event_on_this_box` — is a fixture that is
allowed to skip, never a claim about the corpus.

The fake scanner is the seam for clause 3. It is a real subprocess that writes
real osv-scanner-shaped JSON and a real count line, because what clause 3 forbids
is a synthesised target the *parser* silently rejects — a monkeypatched
`subprocess.run` could not express that, only confirm the code path ran.
"""
import contextlib
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.harness import supply_chain as sc          # noqa: E402
from app.harness import supply_chain_inventory as inv  # noqa: E402

NOW = dt.datetime(2026, 10, 11, 12, 0, 0, tzinfo=dt.timezone.utc)

#: There is deliberately no list of environment names here. The first shape of the
#: guard below restored a three-name tuple — `PATH`, the OSV URL override, the OSV
#: DB path — and that covered the file only for as long as no node wrote a fourth,
#: which is the defect #2872's review rung named: an allowlist holds by luck and by
#: maintenance. So the fixture snapshots the whole environment instead, and a name
#: nobody has thought of yet is bounded the same as `PATH`. What the nodes here
#: write today is one `git grep -n 'os.environ\['` away: `PATH` and the OSV URL
#: override at the two scanner sites (`with_path`, and
#: `test_no_scanner_yields_a_coverage_gap_and_no_number`), `sc.OSV_DB_ENV` in the
#: nodes that point the OSV database at their own `tmp_path`, and the probe names
#: the guard's own tests plant.


def snapshot_process_env():
    """The live process environment, name to value, at this instant."""
    return dict(os.environ)


def restore_process_env(snapshot):
    """Put `snapshot` back, deleting a name that was absent when it was taken.

    `None` means "was not there", which is not the same thing as an empty string:
    `supply_chain` reads `LLOYD_OSV_API_URL` with `.get(...).strip()` and then
    `isdigit()`s it, so restoring `LLOYD_OSV_API_URL=""` over an absent name turns
    "no override" into "override with no digits" — a different error, at a
    different line, than the one a node was testing. Pinned by
    `test_the_snapshot_deletes_a_name_that_was_absent_rather_than_blanking_it`.

    This half only puts back names the snapshot HAS. Undoing a name a node
    invented is `prune_process_env_extras`, and the two are separate functions on
    purpose: a caller holding a hand-built partial snapshot must never be able to
    ask this one to delete the rest of the process.
    """
    for name, value in snapshot.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def prune_process_env_extras(snapshot):
    """Delete every live name that `snapshot` does not contain.

    This is the half no allowlist can be. A node that writes a name already in the
    snapshot is undone by `restore_process_env`; a node that invents one is invisible
    to a restore that only iterates the names it knows, which is exactly how
    #2872's review refused the first version of this guard. Deleting whatever the
    snapshot lacks covers both, including a name nobody in this file has written
    yet. Pinned by `test_the_prune_deletes_an_invented_name_and_keeps_the_rest` and
    by the planter/receiver pair run in
    `test_an_unlisted_name_written_by_one_node_does_not_reach_the_next`.

    Only ever call this with a snapshot of the WHOLE environment
    (`snapshot_process_env()`); a partial one would empty the process.
    """
    for name in [n for n in os.environ if n not in snapshot]:
        del os.environ[name]


@contextlib.contextmanager
def isolated_process_env():
    """Run a block whose writes to the process environment cannot outlive the block.

    Both halves run on the way out, and in this order: restore the names the
    snapshot has, then delete the names it does not. One snapshot of the whole
    environment drives both, so a block that invents a variable is as bounded as
    one that overwrites `PATH`.
    """
    snapshot = snapshot_process_env()
    try:
        yield
    finally:
        restore_process_env(snapshot)
        prune_process_env_extras(snapshot)


@pytest.fixture(autouse=True)
def _isolate_process_environment():
    """Every node in this file hands back the process environment it was given.

    Nodes here have to control the real `PATH` rather than stub `subprocess.run` —
    the module docstring's own reason: "a monkeypatched `subprocess.run` could not
    express" a target the parser rejects, "only confirm the code path ran" — so
    eight of them prepend a planted scanner to `PATH` through `with_path`, and
    `test_no_scanner_yields_a_coverage_gap_and_no_number` points it at a directory
    that does not exist. An assignment like that outlives the node that made it,
    because `os.environ` is the pytest process and not the test. That is how #2872
    was filed: that last node put `PATH` at a nonexistent directory and never put
    it back, so the nodes scheduled after it in the same process woke up unable to
    find `git`
    (`test_workers_router.py::test_the_override_file_stays_untracked`,
    `FileNotFoundError: 'git'`) or `jq`
    (`test_workers_router.py::test_the_published_filter_names_a_starving_source_and_says_nothing_otherwise`,
    "this box has none" — it does), and the one node in THIS file that runs a real
    subprocess, `test_the_observed_scan_creates_the_directory_the_job_card_cites`,
    saw its three planted scanner sites come back unscanned and reported a
    coverage gap instead of an advisory count. Seven failures across three files,
    one leaked assignment, none of them caused by the round whose gate found them.

    Restoring rather than forbidding: converting the two writer sites to
    `monkeypatch.setenv` would stop today's leak and leave the next writer free to
    repeat it, and `with_path` cannot take `monkeypatch` without its eight call
    sites taking it as an argument. This guard holds for whoever writes the
    environment here next.

    Scope: the whole environment, not a list of names. The first version of this
    fixture snapshotted a three-name tuple, and the review rung refused it — a node
    inventing a name outside that tuple would still have leaked, which is the same
    class of bug the fixture exists to stop. `dict(os.environ)` plus
    `prune_process_env_extras`, which deletes every name the snapshot lacks, needs
    no list kept in step with the file, so the promise above holds for a name
    nobody has written yet.
    """
    with isolated_process_env():
        yield


def write_dist(root: Path, name: str, version: str) -> Path:
    """A real `.dist-info/METADATA`, as pip lays one down."""
    info = root / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        encoding="utf-8")
    return info


def fake_scanner(path: Path, *, fail_for: str = "", counts: bool = True) -> Path:
    """A scanner that reports what it is told to, in osv-scanner's own shapes.

    Advisory ids are derived from the package name so a test can assert which
    rows were counted without hard-coding digests. `fail_for` plants one package
    whose scan exits non-zero, which is how a site goes to `failed`. `counts`
    toggles the `found N packages` line: off, the scanner returns a valid report
    and declines to say how much it parsed — the exact condition clause 3 exists
    to refuse.
    """
    path.write_text(textwrap.dedent(f"""\
        #!/usr/bin/env python3
        import json, sys
        args = sys.argv[1:]
        lockfiles = [args[i + 1] for i, a in enumerate(args) if a == "--lockfile"]
        lockfiles = [p.split(":", 1)[1] if ":" in p and not p.startswith("/") else p
                     for p in lockfiles]
        rows = []
        for lf in lockfiles:
            for line in open(lf):
                line = line.strip()
                if not line or line.startswith("#") or "==" not in line:
                    continue
                name, version = line.split("==", 1)
                rows.append((name.strip(), version.strip()))
        if any(n == "{fail_for}" for n, v in rows) and "{fail_for}":
            sys.stderr.write("the planted package broke the parser\\n")
            sys.exit(2)
        out = {{"results": [{{"packages": [{{"package": {{"name": n, "version": v}},
                 "vulnerabilities": [{{"id": "GHSA-" + n.upper()[:6],
                                      "summary": n + " planted advisory"}}]}}
                for n, v in rows]}}]}}
        print(json.dumps(out))
        if {counts!r}:
            sys.stderr.write("Scanned a file and found %d packages\\n" % len(rows))
        """), encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def box(tmp_path):
    """A machine with two venvs, one launcher that names them, and a user-site.

    `home` is the account home and `repo` the checkout, both under tmp. The
    launcher text is the only thing connecting a venv to the inventory: the scope
    is "what a service execs", so a venv that exists and is not named is not in
    scope, and a test that wanted it in scope would edit the launcher rather than
    the module.
    """
    home = tmp_path / "home"
    repo = tmp_path / "checkout"
    (repo / "agent-services" / "bin").mkdir(parents=True)
    (repo / "agent-services" / "supervisor" / "conf.d").mkdir(parents=True)
    (repo / "requirements.txt").write_text("requests==2.32.0\n", encoding="utf-8")
    # `requests` is installed at exactly this pin (the covered case) and `vllm` is
    # installed at a version this pin does NOT carry (the drift case): the delta
    # rule asks which NAMES the declared set omits, not which versions differ.
    (repo / "requirements.lock").write_text(
        "# generated\nrequests==2.32.0\nvllm==0.29.0\n", encoding="utf-8")
    (repo / "agent-services" / "bin" / "start-djev.sh").write_text(
        'export VIRTUAL_ENV="$HOME/lloyd/.venvs/vllm-djev"\n', encoding="utf-8")
    (repo / "agent-services" / "supervisor" / "conf.d"
     / "agent-llm-primary.conf").write_text(
        'command="/home/alansrobotlab/lloyd/.venvs/qwen3-tts/bin/python" serve\n',
        encoding="utf-8")
    tts = home / "lloyd/.venvs/qwen3-tts/lib/python3.12/site-packages"
    djev = home / "lloyd/.venvs/vllm-djev/lib/python3.14/site-packages"
    user = home / ".local/lib/python3.14/site-packages"
    for site in (tts, djev, user):
        site.mkdir(parents=True)
    write_dist(tts, "gradio", "6.9.0")
    write_dist(tts, "pillow", "12.1.1")
    write_dist(tts, "requests", "2.32.0")          # declared, so not "missed"
    # declared by NAME in requirements.lock, at a different version: drift, and
    # deliberately not part of the missed count
    write_dist(djev, "vllm", "0.2.1.dev19")
    write_dist(djev, "requests", "2.32.0")         # declared, advised, not missed
    write_dist(djev, "pip", "24.0")                # declared nowhere, not advised
    write_dist(djev, "gradio", "6.9.0")            # same pair as tts: one package,
    write_dist(djev, "pillow", "12.1.1")           # two installed copies
    write_dist(user, "youtube-transcript-api", "1.2.4")
    return {"home": home, "repo": repo, "tts": tts, "djev": djev, "user": user}


def roots(box):
    return inv.site_roots(box["repo"], box["home"])


def run_observed(box, tmp_path, **kw):
    """`scanner` is on PATH by `with_path`; the shipped resolver finds it there.

    No stub of `resolve_scanner`: the seam under test is "the argv the declared
    scan builds, handed to the binary the box has", and stubbing the resolver
    would test a path the scan never takes.
    """
    return inv.observed_scan(box["repo"], out_dir=tmp_path / "observed",
                             scanner_name="osv-scanner", account_home=box["home"],
                             roots=roots(box), now=NOW, **kw)


def with_path(box, tmp_path, extra_env=""):
    """A scanner on PATH, resolved by the shipped `resolve_scanner`, no stubbing."""
    os.environ["PATH"] = f"{tmp_path}:{os.environ['PATH']}" + extra_env
    os.environ.pop(sc.OSV_API_URL_ENV, None)


# ── clause 2 — the inventory reads what the box installed ───────────────────

def test_the_scope_is_the_venvs_a_launcher_names_plus_the_account_user_site(box):
    """The scope decision, written into the artifact and pinned here.

    #688's triage left "the scan target must be decided, not assumed" open. This
    is the decision: five venvs named by a launcher or a supervisor drop-in, plus
    every `~/.local/lib/python3.*/site-packages`. Two venvs are planted here and
    both appear; the third venv directory that exists but is named by nothing does
    not, which is the half that makes this a scope rather than a disk census.
    """
    stray = box["home"] / "lloyd/.venvs/leftover/lib/python3.12/site-packages"
    stray.mkdir(parents=True)
    write_dist(stray, "something-nobody-runs", "0.1")
    found = {r.label for r in roots(box)}
    assert found == {"qwen3-tts", "vllm-djev", "user-site"}, (
        "the roots of the inventory are not the venvs a launcher execs plus the "
        f"user-site: {sorted(found)}")
    assert "leftover" not in found, (
        "a venv no service names entered the inventory, so the scope has become a "
        "disk census — which is the answer the item refused to give")
    user = [r for r in roots(box) if r.label == "user-site"][0]
    assert user.interpreter == "python3.14", (
        "the user-site row lost its interpreter tag, and the interpreter is the "
        "half of that row that matters: it is a different runtime from the venvs")


def test_a_planted_dist_info_reaches_the_inventory_and_the_scan_target(box, tmp_path):
    """Clause 2's planted-fail proof, and the reason the reader is worth trusting.

    A new distribution planted in a temp root has to show up twice: in the
    component rows, and inside the synthesised file the scanner is handed. Either
    alone is weak — a glob that finds the metadata but writes no target is a
    catalog, and a target built from a stale list is a fiction.
    """
    fake_scanner(tmp_path / "osv-scanner")
    with_path(box, tmp_path)
    os.environ[sc.OSV_DB_ENV] = str(tmp_path / "db")
    (tmp_path / "db").mkdir()
    write_dist(box["tts"], "brand-new-dep", "9.9.9")
    report = run_observed(box, tmp_path)
    rows = {r["component"] for r in report["components"]}
    assert "brand-new-dep==9.9.9@qwen3-tts" in rows, sorted(rows)
    target = next(Path(s["lockfile"]) for s in report["sites"] if s["site"] == "qwen3-tts")
    assert "brand-new-dep==9.9.9" in target.read_text(encoding="utf-8")
    # 9 installed rows before the plant, 10 after: three in the TTS venv, five in
    # the vLLM one, one in the account user-site.
    assert report["component_count"] == 10, report["component_count"]
    assert "brand-new-dep==9.9.9@qwen3-tts" in rows


def test_each_row_keeps_its_site_and_interpreter_so_the_answer_is_where(box):
    """The query the item's whole framing is for, answered on one row.

    "69 assets, 3 models, 4 agents ... llama-3-8b: one critical" — the demo's
    value was that a component name resolved to a place. `youtube-transcript-api`
    is pinned here to the 3.14 user-site because that install is #688's exposure
    baseline: the one real `pip install --user --break-system-packages` event this
    box recorded, into an interpreter no declared lockfile describes. Tagged to
    the wrong interpreter, that row would say the box's one real install is
    somewhere it is not.
    """
    rows = inv.inventory(roots(box))
    yt = [r for r in rows if r.name == "youtube-transcript-api"]
    assert len(yt) == 1, yt
    assert yt[0].version == "1.2.4"
    assert yt[0].interpreter == "python3.14"
    assert yt[0].site == "user-site"
    assert str(box["user"]) == yt[0].root
    same_name = sorted(r.site for r in rows if r.name == "requests")
    assert same_name == ["qwen3-tts", "vllm-djev"], (
        "the same name+version installed in two venvs collapsed into one row or "
        "went missing: an inventory keyed on the name alone cannot say which "
        "engine to stop using, which is the query the artifact is for")
    assert {r.interpreter for r in rows} == {"python3.12", "python3.14"}


def test_an_absent_root_is_a_scope_gap_and_never_a_zero_component_set(box):
    """The #688 honesty rule applied to the inventory's own inputs.

    A launcher that execs a venv with no site-packages is a broken launcher, or
    this module is running on the wrong machine. Either way `[]` is a report of
    nothing, so the gap is named where a reader of the artifact will see it.
    """
    (box["repo"] / "agent-services" / "bin" / "start-omni.sh").write_text(
        'VIRTUAL_ENV="$HOME/lloyd/.venvs/vllm-omni"\\n', encoding="utf-8")
    gaps = inv.scope_gaps(box["repo"], box["home"])
    assert any("vllm-omni" in g for g in gaps), gaps
    assert inv.installed_distributions(box["home"] / "lloyd/.venvs/nope") == []


def test_a_launcher_the_scope_claim_does_not_admit_is_reported_not_absorbed(box):
    """The open-set rule: a hand-maintained allowlist cannot close a property
    over a corpus that grows.

    `SCOPE_FILES` is a claim, and `launcher_venv_names` reads every `.sh`/`.conf`
    under `agent-services`. A new engine's launcher naming a new venv therefore
    has to surface as a scope gap, because the alternative is that the inventory
    quietly stops covering the newest engine — which is the shape of every stale
    allowlist this repo has had to widen after the fact.
    """
    (box["repo"] / "agent-services" / "bin" / "start-newengine.sh").write_text(
        'VIRTUAL_ENV="$HOME/lloyd/.venvs/newengine/lib"\n', encoding="utf-8")
    origin = inv.launcher_venv_names(box["repo"])
    assert origin["newengine"] == "agent-services/bin/start-newengine.sh"
    gaps = inv.scope_gaps(box["repo"], box["home"])
    assert any("start-newengine.sh" in g and "SCOPE_FILES" in g for g in gaps), gaps
    assert "newengine" not in inv.service_venv_names(
        box["repo"], scope_files=inv.SCOPE_FILES)


# ── clause 3 — the observed set is scanned, and the delta is a number ───────


def test_the_observed_delta_is_counted_by_name_not_version(box, tmp_path):
    """Both advisory numbers the artifact carries, and the rule that splits them.

    The delta answers "what does this box run that no declared file even NAMES", so
    it is keyed on name: `vllm` is installed at a version `requirements.lock` does
    not carry and is still not counted, because a version drift of a named package
    is a pinning question with a different remedy, and folding drift into the delta
    would bury the real blind spots under a few hundred rows of it. `pip` is
    undeclared and unadvised, so it is a component row and never a delta row.

    Per installed copy, `gradio` and `pillow` in two venvs are two advisories each —
    two environments to patch — while the same pair deduplicated into one target is
    one row apiece for whoever works the package list. That is why the three sites
    sum to 6 missed advisories while the merged target reports 4: the pair twice,
    plus `pip` and `youtube-transcript-api` once each. Both numbers travel because
    the reader who needs one does not want the other, and an artifact that printed
    only one would silently answer a question nobody asked.
    """
    fake_scanner(tmp_path / "osv-scanner")
    with_path(box, tmp_path)
    (tmp_path / "db").mkdir()
    os.environ[sc.OSV_DB_ENV] = str(tmp_path / "db")
    report = run_observed(box, tmp_path)
    assert report["scan_status"] == "completed", report["reason"]

    tts = next(s for s in report["sites"] if s["site"] == "qwen3-tts")
    assert tts["advisories_total"] == 3, tts
    assert tts["missed_advisories"] == 2, tts
    assert tts["missed_packages"] == ["gradio", "pillow"], tts

    djev = next(s for s in report["sites"] if s["site"] == "vllm-djev")
    assert djev["advisories_total"] == 5, djev
    assert djev["missed_advisories"] == 3, djev
    assert djev["missed_packages"] == ["gradio", "pillow", "pip"], djev
    assert "vllm" not in djev["missed_packages"], (
        "a package the declared set names was counted as a blind spot because its "
        "version differs — that is drift, not a missing component")

    user = next(s for s in report["sites"] if s["site"] == "user-site")
    assert user["missed_packages"] == ["youtube-transcript-api"], user

    assert report["advisories_in_observed_set_total"] == 9, report["sites"]
    assert report["advisories_in_observed_set_that_declared_lockfiles_missed"] == 6

    merged = report["merged_scan"]
    assert merged["scan_status"] == "completed", merged
    assert merged["packages_scanned"] == 6, merged
    assert merged["advisories_in_observed_set"] == 6, merged
    assert merged["advisories_in_observed_set_that_declared_lockfiles_missed"] == 4
    assert merged["distinct_missed_package_names"] == [
        "gradio", "pillow", "pip", "youtube-transcript-api"], merged
    assert 4 < 6, (
        "the deduplicated count is no longer below the per-copy sum, which can only "
        "mean the shared pair stopped being installed in both venvs — see `box`")


def test_the_parsed_package_count_is_pinned_to_the_inventory_size(box, tmp_path):
    """Clause 3's last words: a target the parser choked on cannot read as zero.

    `found N packages` is what the scanner says it read. Here it lies low —
    reports a valid empty report and counts one package against a three-package
    target — and the site has to be marked as a mismatch rather than contributing
    its zero to the fleet total. Without this the failure is invisible in exactly
    the way #688's `scanner_absent` would have been, had nothing read it.
    """
    fake_scanner(tmp_path / "osv-scanner", counts=False)
    with_path(box, tmp_path)
    (tmp_path / "db").mkdir()
    os.environ[sc.OSV_DB_ENV] = str(tmp_path / "db")
    report = run_observed(box, tmp_path)
    assert report["target_parse_mismatches"], (
        "a scanner that never reported how much it parsed was accepted as a clean "
        "scan: that is the hole clause 3 exists to close")
    tts = next(s for s in report["sites"] if s["site"] == "qwen3-tts")
    assert tts["packages_scanned"] is None
    assert tts["components_declared_in_target"] == 3
    assert not tts["parse_count_matches_inventory"]


def test_a_site_whose_scan_fails_contributes_no_count_rather_than_a_zero(box, tmp_path):
    """A failed site makes the fleet number null, not smaller.

    The count that ships must not silently lose a site: an inventory of five venvs
    where the TTS scan crashed and the number still says "2" is a false all-clear
    about the engine with the 105 advisories on it.
    """
    fake_scanner(tmp_path / "osv-scanner", fail_for="gradio")
    with_path(box, tmp_path)
    (tmp_path / "db").mkdir()
    os.environ[sc.OSV_DB_ENV] = str(tmp_path / "db")
    report = run_observed(box, tmp_path)
    assert report["scan_status"] == "coverage-gap"
    assert report[
        "advisories_in_observed_set_that_declared_lockfiles_missed"] is None
    assert "qwen3-tts" in report["sites_not_scanned"]
    assert "No observed advisory count is reported" in report["reason"], report


def test_the_scanner_argv_carries_the_lockfile_format_prefix(box, tmp_path):
    """The synthesised targets go through the shipped argv builder, not a parallel
    one. `OsvScannerSpec.argv` prefixes the format only where the file name needs
    it: `requirements.txt:<path>` for a `.lock` (osv-scanner picks its parser by
    name and exits 127 without the hint), bare for a file already named
    `requirements.txt`. Asserting both spellings is what stops a tidy change from
    prefixing everything — a prefix on the bare name names a format its parser does
    not have, and the scan would parse nothing while exiting 0.
    """
    fake_scanner(tmp_path / "osv-scanner")
    with_path(box, tmp_path)
    (tmp_path / "db").mkdir()
    os.environ[sc.OSV_DB_ENV] = str(tmp_path / "db")
    spec, why = sc.resolve_scanner("osv-scanner")
    assert spec is not None and spec.name == "osv-scanner", why
    argv = spec.argv([Path("/x/y/requirements.txt")])
    assert "/x/y/requirements.txt" in argv, argv
    lock = spec.argv([Path("/x/y/requirements.lock")])
    assert "requirements.txt:/x/y/requirements.lock" in lock, lock




# ── clause 4 — the kinds no feed can see ────────────────────────────────────

def test_vendored_weights_are_rows_with_a_digest_and_no_advisory_source(box):
    """The weight tree, which is on no dependency list by design.

    `requirements.txt:37-42` records that the Silero VAD model is deliberately
    *not* a package dependency and is vendored instead. So it exists on no
    inventory the declared scan reads, and the row's `version` is null because an
    ONNX file carries no upstream release string — the `SOURCE` note beside it is
    the honest form of provenance, and inventing a version would be a fabrication
    in a field meant to be exact.
    """
    models = box["repo"] / "agent-services/models/silero-vad"
    models.mkdir(parents=True)
    payload = b"fake-onnx-bytes" * 40
    (models / "silero_vad.onnx").write_bytes(payload)
    (models / "SOURCE").write_text("Silero VAD v6, vendored 2026-08", encoding="utf-8")
    rows = inv.weight_rows(box["repo"])
    assert len(rows) == 1
    row = rows[0]
    assert row["advisory_source"] == "none"
    assert row["component_kind"] == "vendored-weight"
    assert row["version"] is None
    assert row["sha256"] and len(row["sha256"]) == 16
    assert row["bytes_hashed"] == "whole-file"
    assert row["size_bytes"] == len(payload)
    assert row["sha256"] == hashlib.sha256(payload).hexdigest()[:16], (
        "the digest is not sha256 of the file's own bytes, so a disclosure naming "
        "a weight by hash cannot be matched against this row")
    assert "Silero VAD v6" in row["provenance"]
    assert row["path"] == "agent-services/models/silero-vad/silero_vad.onnx"


def test_a_weight_too_big_to_hash_is_hashed_in_part_and_says_so(box):
    """The cap is disclosed, not assumed.

    A 30 GiB GGUF is not read to build an inventory. A truncated digest that does
    not say it is truncated is worse than none, because it reads as a fingerprint
    to whoever resolves a disclosure against it.
    """
    big = box["repo"] / "agent-services/models/big"
    big.mkdir(parents=True)
    (big / "model.gguf").write_bytes(b"a" * (inv.DIGEST_CAP + 1024))
    row = inv.weight_rows(box["repo"])[0]
    assert row["bytes_hashed"] == "first-4MiB"
    assert row["size_bytes"] == inv.DIGEST_CAP + 1024
    small = box["repo"] / "agent-services/models/small"
    small.mkdir(parents=True)
    (small / "w.onnx").write_bytes(b"b" * 10)
    assert {r["bytes_hashed"] for r in inv.weight_rows(box["repo"])} == {
        "first-4MiB", "whole-file"}


def test_mcp_servers_and_skills_are_rows_and_skills_keep_their_version(tmp_path):
    """The two remaining component kinds, read from where they actually live.

    The MCP section reads only real `url:`-bearing entries: `config.yaml` carries
    commented-out third-party servers, and a commented server is not a component
    the box runs. Skills live in the vault, not the checkout, so the root is a
    parameter — and most skills carry no version, which is the gap this section
    exists to make visible rather than fill in.
    """
    cfg = box_cfg(tmp_path)
    servers = inv.mcp_server_rows(cfg)
    assert [s["name"] for s in servers] == ["lloyd-mcp"]
    assert servers[0]["url"] == "http://127.0.0.1:8500/mcp"
    assert servers[0]["advisory_source"] == "none"
    assert servers[0]["version"] is None

    vault = tmp_path / "vault"
    (vault / "skills" / "deep-research").mkdir(parents=True)
    (vault / "skills" / "deep-research" / "SKILL.md").write_text(
        "---\nname: deep-research\nversion: 1.4.2\n---\n# body\n", encoding="utf-8")
    (vault / "skills" / "no-version").mkdir(parents=True)
    (vault / "skills" / "no-version" / "SKILL.md").write_text(
        "---\nname: no-version\n---\n# body\n", encoding="utf-8")
    (vault / "skills" / "no-skill-md").mkdir()
    skills = inv.skill_rows(vault)
    assert [s["name"] for s in skills] == ["deep-research", "no-version"]
    assert skills[0]["version"] == "1.4.2"
    assert skills[1]["version"] is None
    assert all(s["advisory_source"] == "none" for s in skills)
    assert all("/SKILL.md" in s["path"] for s in skills)


def box_cfg(tmp_path) -> Path:
    repo = tmp_path / "cfg-checkout"
    (repo / "agent-services").mkdir(parents=True)
    (repo / "config.yaml").write_text(textwrap.dedent("""\
        tools:
          enabled: true
        mcp_servers:
          lloyd-mcp:
            type: http
            name: lloyd-mcp
            url: http://127.0.0.1:8500/mcp
          # github:
          #   type: stdio
          #   command: npx
        other: 1
        """), encoding="utf-8")
    return repo


def test_a_non_advisory_row_cannot_move_the_verdict_by_construction(box):
    """Clause 4's mechanism, not its intent.

    `advisory_count_from` is the only thing that turns rows into a count, so the
    rule is asserted where the rows are built: double the section, add an
    arbitrarily alarming component, and the count is still zero. The reason is in
    the predicate — a row whose `advisory_source` is `none` contributes nothing,
    so there is no arithmetic path from "inventoried" to "clean".
    """
    weights = box["repo"] / "agent-services/models/wakeword"
    weights.mkdir(parents=True)
    (weights / "Lloyd.onnx").write_bytes(b"wakeword" * 11)
    rows, gaps = inv.non_advisory_rows(box["repo"], box["home"], box["repo"])
    assert rows, (
        "a planted weight tree yielded no rows, so every count below measures "
        "nothing: the weights root is what this row set is made of")
    assert inv.advisory_count_from(rows) == 0
    assert gaps, "a planted box with no HF cache must say so rather than look scanned"
    assert len(rows) == (len(inv.weight_rows(box["repo"]))
                         + len(inv.mcp_server_rows(box["repo"]))
                         + len(inv.skill_rows(box["repo"])))
    assert inv.advisory_count_from(rows + rows) == 0
    assert inv.advisory_count_from(rows + [{
        "component": "model:evil", "component_kind": "model-artifact",
        "advisory_source": "none", "advisory_count": 99,
        "name": "evil", "version": None}]) == 0, (
        "an advisory_source of `none` with an advisory_count beside it was counted: "
        "the exclusion is the clause, not the label")
    assert inv.advisory_count_from([
        {"advisory_source": "osv", "advisory_count": 3}]) == 3, (
        "the counter is zero for every row, which means it is not a rule about "
        "advisory sources at all but a constant wearing one")



def test_the_observed_half_cannot_leak_into_the_declared_verdict(box, tmp_path):
    """`attach_to_baseline` copies the declared keys and adds one of its own.

    The reason the two advisory numbers are never reconciled into one figure is
    that they answer different questions, and a merged total is how a coverage gap
    gets laundered into a clean tree. So the declared half travels unchanged — an
    observed scan reporting 9 advisories across installed copies leaves
    `advisory_count: 0` exactly as the declared scan reported it — and the observed
    half rides on one key under its own schema name.
    """
    fake_scanner(tmp_path / "osv-scanner")
    with_path(box, tmp_path)
    (tmp_path / "db").mkdir()
    os.environ[sc.OSV_DB_ENV] = str(tmp_path / "db")
    report = run_observed(box, tmp_path)
    declared = {"schema": "lloyd-supply-chain-baseline/1",
                "verdict": "no_advisories", "advisory_count": 0,
                "generated_at": "2026-10-11T12:00:00Z"}
    merged = inv.attach_to_baseline(declared, report)
    assert merged["advisory_count"] == 0
    assert merged["verdict"] == "no_advisories"
    assert merged["schema"] == "lloyd-supply-chain-baseline/1"
    assert merged["observed"]["advisories_in_observed_set_that_declared_lockfiles_missed"
                        ] == 6
    assert merged["observed"]["non_advisory_advisory_count"] == 0
    assert set(declared) <= set(merged), "attach dropped a declared key"
    assert "components" in merged["observed"] and merged["observed"]["components"]

# ── the shape of the report ─────────────────────────────────────────────────

def test_the_report_names_its_scope_so_a_reader_can_tell_which_box_it_describes(
        box, tmp_path):
    """The scope is written into the artifact, per the item's decision.

    "Decide deliberately whether the inventory's scope is everything installed or
    everything importable by the processes that run, and write the choice down."
    Both halves: the sentence, and the per-root list with the file that named each
    venv, so a reader can check the scope against the launchers without reading
    this module.
    """
    fake_scanner(tmp_path / "osv-scanner")
    with_path(box, tmp_path)
    (tmp_path / "db").mkdir()
    os.environ[sc.OSV_DB_ENV] = str(tmp_path / "db")
    report = run_observed(box, tmp_path)
    assert report["schema"] == inv.OBSERVED_SCHEMA
    assert "importable set of the processes that run" in report["scope"]["decision"]
    assert "not a disk census" in report["scope"]["decision"]
    assert report["scope"]["derived_from"] == list(inv.SCOPE_FILES)
    origins = {r["label"]: r["origin"] for r in report["scope"]["roots"]}
    assert origins["vllm-djev"] == "agent-services/bin/start-djev.sh"
    assert origins["qwen3-tts"] == (
        "agent-services/supervisor/conf.d/agent-llm-primary.conf")
    assert origins["user-site"] == "user-site"
    assert json.loads(json.dumps(report)) == report, "the report must be JSON-safe"


def test_no_scanner_yields_a_coverage_gap_and_no_number(box):
    """The #688 rule, at the inventory's own seam.

    This node removes the scanner from its own reach, and the removal is its own:
    `tests/conftest.py` assigns no `PATH` anywhere (checked at `d07746d0`, and the
    assertion worth trusting is about the harness, not about a value), so the
    fixture hands this node whatever `PATH` the invoking shell had — on this box
    `/usr/local/bin:/usr/bin`, which is where `git`, `jq` and `python3` live, and
    which is why one un-restored write here broke nodes two files away. Pointing
    that PATH at a directory that does not exist is what makes the instrument
    missing here — not the harness, and not an empty PATH to begin with. (An
    earlier version of this docstring credited conftest with stripping `PATH`. It
    is a false claim about a mechanism, it is the reason the assignment below was
    left unrestored, and that unrestored assignment is #2872: seven failures in
    three files, from a node that could not find `git` two files away. The fixture
    now puts `PATH` back whatever this node does with it.) Null, never zero — the
    bug #688 was filed about was a zero that meant "instrument missing", and this
    is the same instrument with a second place to fail.
    """
    os.environ.pop(sc.OSV_API_URL_ENV, None)
    os.environ["PATH"] = "/nonexistent-dir-for-this-test"
    report = inv.observed_scan(box["repo"], out_dir=box["home"] / "observed-here",
                               scanner_name="osv-scanner", account_home=box["home"],
                               roots=roots(box), now=NOW)
    assert report["scan_status"] == "coverage-gap"
    assert report[
        "advisories_in_observed_set_that_declared_lockfiles_missed"] is None
    assert report["advisories_in_observed_set_total"] is None
    assert "no offline scanner" in report["reason"]
    assert all(s["scan_status"] == "scanner_absent" for s in report["sites"])
    assert report["components"], (
        "the inventory is still enumerated when no scanner can run: the answer to "
        "'what is on this box' does not depend on the advisory feed")
    assert report["non_advisory_components"]


# ── #3544: the report names the database that produced it ───────────────────

#: The key the stamp travels under, named for `eval/supply-chain/baseline.yaml`'s
#: declared `database.freshness` so one vocabulary answers "which mirror?" in both
#: artifacts. A scalar, deliberately: clause 2's test is "that key is present and
#: null", which a nested mapping can only answer by moving the question a level down.
DB_KEY = "database_freshness"

#: Whole seconds, and a date AFTER `NOW` (2026-10-11, this file's `generated_at`), so
#: the assertion cannot be satisfied by the run's own clock. 2026-10-26T05:28:33Z is
#: the live mirror's stamp on 2026-10-29 — the refresh that moved the headline 150 →
#: 358 — planted here rather than read, because a test that reads the box reports a
#: date and pins nothing.
PLANTED_DB_MTIME = dt.datetime(2026, 10, 26, 5, 28, 33, tzinfo=dt.timezone.utc)


def plant_osv_mirror(db_root: Path, *, mtime: dt.datetime = PLANTED_DB_MTIME) -> Path:
    """A mirrored `*/all.zip` with a stated mtime — all `freshness()` reads.

    The bytes are an empty zip's end-of-central-directory record.
    `OsvScannerSpec.freshness` (`app/harness/supply_chain.py`) is a
    `rglob("all.zip")` newest-mtime walk that opens nothing, so a stub pretending to
    be an advisory database would be theatre: the mtime is the fact it carries.
    """
    zipped = db_root / "osv-scalibr" / "PyPI" / "all.zip"
    zipped.parent.mkdir(parents=True, exist_ok=True)
    zipped.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    os.utime(zipped, (mtime.timestamp(), mtime.timestamp()))
    return zipped


def test_a_completed_observed_report_names_the_database_that_produced_it(box, tmp_path):
    """#3544 clause 1: a run says which mirror its numbers came from.

    Before this, nothing inside `inventory-<date>.json` named the database: the
    `scanner` sub-dict is name / resolved_path / resolved / reason, and
    `OsvScannerSpec.freshness()` — which already computes exactly the stamp — was not
    called from here. So on 2026-10-29 the headline went 150 → 358 with the box
    byte-identical (906 components, 0 added, 0 removed) and only the 2026-10-26
    mirror refresh to explain it, and telling that apart from a security regression
    meant going and stat-ing the zip by hand. The stamp in the artifact is what stops
    a database refresh reading as new exposure.

    The zip is planted and `sc.OSV_DB_ENV` points at it, so the shipped
    `freshness()` runs against a date this node set.
    """
    with_path(box, tmp_path)
    fake_scanner(tmp_path / "osv-scanner")
    plant_osv_mirror(tmp_path / "osvdb")
    os.environ[sc.OSV_DB_ENV] = str(tmp_path / "osvdb")
    report = run_observed(box, tmp_path)

    assert DB_KEY in report, (
        f"a completed report without {DB_KEY} is the artifact this item was filed about")
    assert report[DB_KEY] == "2026-10-26T05:28:33Z", (
        f"{DB_KEY} is not the planted mirror's own mtime: {report[DB_KEY]!r}")
    assert report[DB_KEY] != report["generated_at"], (
        "the stamp has become the run's clock, which says only when the scan ran — "
        "the reader cannot tell a refreshed mirror from a frozen one from it")

    # Can-fail, twice over. The first half proves the value is READ rather than a
    # constant that happens to sit beside the key; the second that a frozen mirror is
    # reported too — a frozen stamp is not the same defect as no stamp, and the 150 in
    # the committed artifact was a floor precisely because the mirror was frozen.
    re_planted = plant_osv_mirror(tmp_path / "osvdb",
                                  mtime=dt.datetime(2026, 9, 30, 14, 27, 46,
                                                    tzinfo=dt.timezone.utc))
    again = run_observed(box, tmp_path)
    assert again[DB_KEY] == "2026-09-30T14:27:46Z", (
        f"{DB_KEY} did not follow the mirror's mtime: {again[DB_KEY]!r} — a reader of "
        "the first report could not tell a refreshed database from a frozen one")
    assert re_planted.stat().st_mtime < PLANTED_DB_MTIME.timestamp(), (
        "the re-planted zip is not older, so the assertion above compared two equal "
        "numbers and proved nothing")

    assert report["scanner"]["resolved"] is True
    assert report["advisories_in_observed_set_that_declared_lockfiles_missed"] == 6, (
        "the paired counts must still be there: the item adds provenance, it does not "
        "trade the headline number away")


def test_no_mirror_and_no_scanner_leave_the_database_key_present_and_null(box, tmp_path):
    """#3544 clause 2: no database is claimed where none was read.

    Two ways to have read no mirror, and the key has to be honest in both.

    (a) No scanner. Nothing scanned, so no advisory count and no stamp — the same
    null-for-unknown rule #688 pins one node above, extended to provenance: a report
    that printed a stamp here would name a database that produced nothing.
    (b) Scanner present, mirror absent. The scan ran, so its counts are real and stay
    (suppressing them would launder a reading into a coverage gap — the inverse of
    this module's own "a coverage gap is not a zero"). What must NOT survive is the
    attribution, and that is what separates (b) from a run against a frozen mirror:
    (b) says "no database", a frozen one says which date it was frozen at.
    """
    os.environ[sc.OSV_DB_ENV] = str(tmp_path / "empty-db")
    (tmp_path / "empty-db").mkdir()

    os.environ.pop(sc.OSV_API_URL_ENV, None)
    # Held before arm (a) overwrites it: the planted scanner's shebang is
    # `#!/usr/bin/env python3`, so arm (b) needs the invoking shell's PATH back for
    # `env` to find python3 at all. Reusing the clobbered one makes the fake binary
    # un-runnable, and arm (b) would arrive as a coverage gap rather than an
    # unattributed scan — which is #2872's lesson wearing this node's own clothes.
    live_path = os.environ.get("PATH", "")
    os.environ["PATH"] = "/nonexistent-dir-for-this-test"
    blind = inv.observed_scan(box["repo"], out_dir=tmp_path / "observed-a",
                             scanner_name="osv-scanner", account_home=box["home"],
                             roots=roots(box), now=NOW)
    assert DB_KEY in blind and blind[DB_KEY] is None, (
        f"{DB_KEY} missing or non-null ({blind.get(DB_KEY)!r}) for a run with no "
        "scanner and no mirrored database")
    assert blind["scanner"]["resolved"] is False
    assert blind["advisories_in_observed_set_that_declared_lockfiles_missed"] is None
    assert blind["advisories_in_observed_set_total"] is None
    assert all(s["missed_advisories"] is None for s in blind["sites"]), (
        "counts arrived on a run that scanned nothing, so the null stamp is now "
        "attached to numbers nothing read")

    fake_scanner(tmp_path / "osv-scanner")
    os.environ["PATH"] = f"{tmp_path}:{os.environ['PATH']}"
    os.environ["PATH"] = f"{tmp_path}:{live_path}"
    unattributed = run_observed(box, tmp_path)
    assert DB_KEY in unattributed and unattributed[DB_KEY] is None, (
        f"a scan with no mirrored database claimed a stamp anyway: "
        f"{unattributed.get(DB_KEY)!r}")
    assert unattributed["scanner"]["resolved"] is True, (
        "this arm is the scanner present and the mirror absent; without a resolved "
        "scanner it is a second copy of the arm above")
    assert (unattributed["advisories_in_observed_set_that_declared_lockfiles_missed"]
            == 6), (
        "the counts a real scan produced were suppressed to hide the missing stamp: "
        "null the stamp, not the reading")


def test_the_observed_scan_creates_the_directory_the_job_card_cites(box, tmp_path,
                                                                   monkeypatch):
    """#2831: the directory `architecture/autonomy-jobs.md`'s #99 row cites is the one the
    scan writes, and a run is what takes it.

    The row says #99's outputs are "the synthesised per-site requirements and the merged
    scan input under `~/lloyd-data/supply-chain/observed/`". This node was written on
    2026-10-16 (`cffd22e6`) because #99 had run 0 times on that date: the corpus path
    check in `tests/test_architecture_coverage_doc_claims.py` can only grade a citation
    that is on disk, so the row sat behind a `generated:` exemption entry in that check.
    #4335 deleted that entry (`e9ddb8c0e`, 2026-11-24) because the span now resolves, and
    the check re-measures that on every run — the span sits in its
    `DELETED_GENERATED_SPANS`, whose node fails on a box where the path is absent. So what
    is pinned below is not the state of this box, which moved once under an undated
    sentence, but the two claims about the code that hold whatever the directory holds:

      * the location, read against a runtime root planted in `tmp_path`. A module that
        moved the outputs into the checkout, or dropped a segment of the path the doc
        spells, fails this — which is the rot the doc-citation check exists to catch;
      * that the directory is created by the run itself, asked of an `out_dir` proven
        absent before the call, so a `synthesize_lockfiles` that stopped taking the
        `mkdir` fails rather than writing into a fixture's hand-built tree.
    """
    import app.paths as paths

    runtime = tmp_path / "runtime-root"
    monkeypatch.setattr(paths, "DATA_ROOT", str(runtime))
    assert inv.observed_dir() == runtime / "supply-chain" / "observed", (
        "the location the #99 row cites is no longer the one `observed_dir()` computes — "
        "the sentence and the module have come apart, one of them is wrong")

    fake_scanner(tmp_path / "osv-scanner")
    with_path(box, tmp_path)
    (tmp_path / "db").mkdir()
    os.environ[sc.OSV_DB_ENV] = str(tmp_path / "db")
    out = box["home"] / "lloyd-data" / "supply-chain" / "observed"
    assert not out.exists(), (
        "the fixture pre-created the cited directory, so the run below proves nothing")
    report = inv.observed_scan(box["repo"], out_dir=out, scanner_name="osv-scanner",
                               account_home=box["home"], roots=roots(box), now=NOW)
    assert report["scan_status"] == "completed", report["reason"]
    assert out.is_dir(), "a scan run does not create the directory the job card cites"
    targets = [Path(s["lockfile"]) for s in report["sites"] if s.get("lockfile")]
    assert targets, "the scan wrote no target at all, so nothing lands under that path"
    assert all(out in t.parents for t in targets), (
        f"a synthesised target sits outside the cited directory: {targets}")
    assert (out / inv.MERGED_SITE / "requirements.txt").is_file(), (
        "the merged scan input the row promises is not under the cited directory")


def test_the_docstring_dates_its_zero_run_claim_and_names_the_deleted_exemption():
    """#4798: the framing above stays history, and is never again a reading of this box.

    The paragraph the node above opens with used to report, in the present tense and with
    no date on it, that the cited directory did not exist on this box at all, and leaned on
    an exemption entry #4335 had already deleted. Both halves went false on their own — the
    weekly job writes under that path now, and the entry is gone from
    `PATH_CITATION_EXEMPTIONS` — and nothing graded either, because a docstring asserts
    nothing: the node stayed green while its prose misinformed whoever came next. That is
    the rot #4335's own ceiling comment legislates against ("the fix is the sentence, not
    an exemption entry"), and a file whose roots are all planted is the last place a box
    state belongs.

    Three pins, each able to fail with the code untouched. The zero-run claim must still
    sit within one sentence's reach of its date — 260 characters of collapsed prose each
    way — and of the words `was written`, so it reads as a reason the node exists and not
    as what the box holds today; the two phrasings that carried the false reading stay
    banned; and the doc-citation check's own exemption table, read off its AST, must hold
    no string naming the span while `DELETED_GENERATED_SPANS` still names it. Nothing here
    opens the data root: the box is the thing that rots, and a node measuring it would
    rot beside the sentence it was written to correct.
    """
    import ast

    doc = test_the_observed_scan_creates_the_directory_the_job_card_cites.__doc__
    assert doc, "the node has no docstring, so the history this one pins is gone"
    collapsed = " ".join(doc.split())

    # The two readings that went false: a present-tense claim that the path is missing,
    # and a pointer to an exemption entry that is no longer there. Banned over every
    # docstring in this file, not just the one corrected, so the next author cannot put
    # the same claim back somewhere else — and checked against docstrings rather than
    # against the file's bytes, because the ban's own fragments are bytes in this file
    # and a check that quotes its example can never go red.
    this_file = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    docs = [ast.get_docstring(this_file)] + [
        ast.get_docstring(n) for n in ast.walk(this_file)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    for stale in ("no such directory", "exemption entry filed"):
        hit = [" ".join(d.split()) for d in docs if d and stale in d]
        assert not hit, (
            f"{stale!r} is back in a docstring here — that phrase describes this box, "
            f"and the state it describes changed once underneath it: {hit[:1]}")

    anchor = collapsed.find("0 times")
    assert anchor >= 0, (
        "the docstring no longer says why the node was written, so there is no claim "
        "left for the date below to date")
    window = collapsed[max(0, anchor - 260): anchor + 260]
    assert "2026-10-16" in window and "cffd22e6" in window, (
        f"the zero-run claim lost its date and reads as a box state again: {window!r}")
    assert "was written" in window, (
        f"the zero-run claim is no longer framed as why the node exists: {window!r}")

    dropped = collapsed.find("#4335")
    assert dropped >= 0, (
        "the docstring no longer names the round that deleted the exemption entry, so a "
        "reader looks for an entry that is not there")
    span_window = collapsed[max(0, dropped - 200): dropped + 320]
    assert "deleted" in span_window and "resolves" in span_window, (
        f"the exemption's fate is unexplained again: {span_window!r}")

    claims = (Path(__file__).parent
              / "test_architecture_coverage_doc_claims.py").read_text(encoding="utf-8")
    table_strings: dict[str, list[str]] = {"PATH_CITATION_EXEMPTIONS": [],
                                           "DELETED_GENERATED_SPANS": []}
    for node in ast.parse(claims).body:
        # The exemption table is annotated (`PATH_CITATION_EXEMPTIONS: dict[...] = {`),
        # the deleted-spans list is not; a reader that handles only one of the two reads
        # an empty table and calls that a clean bill of health.
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if len(targets) != 1 or not isinstance(targets[0], ast.Name):
            continue
        name = targets[0].id
        value = node.value
        if name in table_strings and value is not None:
            # An annotated assignment can carry no value at all (`X: dict[...]`), and
            # walking None is not the same as walking an empty table.
            table_strings[name] += [n.value for n in ast.walk(value)
                                    if isinstance(n, ast.Constant)
                                    and isinstance(n.value, str)]

    cited_span = "~/lloyd-data/supply-chain/observed/"
    assert table_strings["PATH_CITATION_EXEMPTIONS"], (
        "no exemption table was read, which would make the pin below vacuous — the "
        "constant moved or was renamed, and this node has not followed")
    named = [s for s in table_strings["PATH_CITATION_EXEMPTIONS"]
             if cited_span.rstrip("/") in s]
    assert named == [], (
        f"the doc-citation check names {cited_span} in its exemption table again ({named}); "
        "an entry filed there means the docstring's claim that #4335 deleted it is false, "
        "and the node above is green over a sentence nobody corrected")
    assert cited_span in table_strings["DELETED_GENERATED_SPANS"], (
        f"{cited_span} left DELETED_GENERATED_SPANS, so nothing re-measures that the span "
        "resolves — `now resolves` in the docstring above has no enforcement behind it")


def test_the_snapshot_deletes_a_name_that_was_absent_rather_than_blanking_it():
    """The restore half of `_isolate_process_environment`, on its own terms.

    A snapshot that saved `None` for an absent name must put back *absence*. A
    blank string is not absence here: `supply_chain` reads
    `LLOYD_OSV_API_URL` with `.get(...).strip()` and then `isdigit()`s it, so an
    empty value turns the "no override" path into "override with no digits" —
    a different error, at a different line, than the one a node was testing.
    """
    absent = "LLOYD_TEST_NAME_ABSENT_ON_PURPOSE"
    assert absent not in os.environ, "a node earlier in this file leaked the name"
    sentinel_before = os.environ.get(sc.OSV_API_URL_ENV)
    snapshot = {absent: None, sc.OSV_API_URL_ENV: sentinel_before}
    os.environ[absent] = "written by a node that must not keep it"
    os.environ[sc.OSV_API_URL_ENV] = "http://127.0.0.1:1/an-offline-override"
    try:
        restore_process_env(snapshot)
        assert absent not in os.environ, \
            "an absent name came back as an empty string instead of staying absent"
        assert os.environ.get(sc.OSV_API_URL_ENV) == sentinel_before, \
            "a name that had a value was deleted instead of restored"
    finally:
        os.environ.pop(absent, None)


def run_nodes_in_one_process(nodes, expected_summary):
    """Run these node ids, in this order, in one fresh pytest process; pin the summary.

    Both #2872 pins need the same shape, and every part of the shape is load-bearing.
    One subprocess, because `os.environ` is one process and the leak is a hand-off
    from one node to the next — nothing inside a single test can see it. Explicit node
    ids in a chosen order, because the order is the cause and a pin must be able to
    force it. The gate's own marker selection, so the pin measures what the gate
    measures. And a summary line, not just an exit code: exit 0 is also what a run
    that never RAN a node gives you — a node given a `live_vault` or
    `fault_injection` marker is deselected, the count comes back short, and the pin
    goes on passing while covering nothing. Clause 4 of #2872 is precisely a ban on
    reaching green that way, so the expected count is asserted and no `skipped`,
    `xfailed` or `deselected` may appear in the child's output.
    """
    root = Path(__file__).resolve().parents[1]
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "--no-header", "-rs",
                        "-p", "no:cacheprovider", "-m",
                        "not live_vault and not fault_injection", *nodes],
                       cwd=root, capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, (
        "a node in tests/test_supply_chain_inventory.py leaked the process "
        f"environment again — {expected_summary} expected, got:\n{r.stdout[-3000:]}")
    assert expected_summary in r.stdout, (
        f"the selection did not run all {len(nodes)} nodes — expected "
        f"'{expected_summary}', got:\n{r.stdout[-3000:]}")
    for word in ("deselected", "skipped", "xfailed"):
        assert word not in r.stdout, (
            f"the {len(nodes)}-node selection reported {word!r}, so it is no longer "
            f"covering the leak it was written for:\n{r.stdout[-3000:]}")


def test_the_clobbering_nodes_leave_the_process_environment_to_the_next_file():
    """#2872, end to end: the four nodes in the order that gate ran them.

    The leak only shows as a failure in another file, so the pin has to cross that
    boundary too — inside one process, because `os.environ` is one process. Node ids
    are passed explicitly and in definition order, with no `-n`, so xdist stays out of
    it and every node here shares one interpreter, and the selection is the gate's
    own. Before the guard the run exited non-zero on all four: the scanner-less node
    took `PATH` with it, so the node beside it in this file found its three planted
    scanner sites unscanned and reported a coverage gap, and two files away
    `test_workers_router.py` could not find `git` or `jq`.
    """
    run_nodes_in_one_process([
        "tests/test_supply_chain_inventory.py::test_no_scanner_yields_a_coverage_gap_and_no_number",
        "tests/test_supply_chain_inventory.py::test_the_observed_scan_creates_the_directory_the_job_card_cites",
        "tests/test_workers_router.py::test_the_override_file_stays_untracked",
        "tests/test_workers_router.py::test_the_published_filter_names_a_starving_source_and_says_nothing_otherwise",
    ], "4 passed")


#: A name that no list, comment or fixture in this file could have been written to
#: expect. That absence is the whole point: the guard either deletes it because it
#: snapshots everything, or leaves it behind because it does not.
UNLISTED_ENV_PROBE = "LLOYD_2872_ENV_PROBE_NOT_NAMED_IN_ANY_LIST"
PROBE_VALUE = "written and not restored, on purpose"


def test_the_prune_deletes_an_invented_name_and_keeps_the_rest():
    """`prune_process_env_extras` on its own terms: the extra goes, the rest stays.

    The direct pin of the half #2872's review said was missing. A snapshot taken
    before the plant, pruned after it, must end with the environment byte for byte as
    it was — which is also the assertion that stops the prune from being "clear
    anything that looks temporary" and making the node below it run without `PATH`.
    """
    snapshot = snapshot_process_env()
    os.environ[UNLISTED_ENV_PROBE] = PROBE_VALUE
    assert os.environ[UNLISTED_ENV_PROBE] == PROBE_VALUE, "the plant did not take"
    prune_process_env_extras(snapshot)
    assert UNLISTED_ENV_PROBE not in os.environ, (
        "an invented environment name survived the prune, so the fixture's "
        "snapshot is not the whole environment and a fourth name still leaks")
    assert dict(os.environ) == snapshot, (
        "the prune deleted names the snapshot had, not just the ones it lacked")


def test_an_unlisted_environment_name_is_written_here_and_not_cleaned_up():
    """Half one of the hand-off: write a name, walk away, as the #2872 node did.

    Deliberately no pop, no `finally`, no `monkeypatch`: the node has to behave the
    way `test_no_scanner_yields_a_coverage_gap_and_no_number` behaved before this
    fixture existed, because that behaviour — not a write to a name someone thought
    to list — is what the guard has to survive. Its own assertion only proves the
    write took effect; the coverage is the next node's.
    """
    os.environ[UNLISTED_ENV_PROBE] = PROBE_VALUE
    assert os.environ[UNLISTED_ENV_PROBE] == PROBE_VALUE, "the plant did not take"


def test_the_unlisted_name_the_node_above_wrote_is_not_in_the_environment():
    """Half two: the name did not reach this node.

    Alone, this passes vacuously, because nothing planted it — it only bites after
    its planter. Definition order gives a file-level run that pairing, and the gate's
    own distribution preserves it (`rung_tests` adds `--dist loadfile`, one file's
    nodes on one worker in order), and
    `test_an_unlisted_name_written_by_one_node_does_not_reach_the_next` forces the
    pair in a process of its own so neither of those has to be trusted.
    """
    assert UNLISTED_ENV_PROBE not in os.environ, (
        "a node in this file handed the rest of the suite an environment name it "
        "invented — the autouse fixture's snapshot did not delete it")


def test_an_unlisted_name_written_by_one_node_does_not_reach_the_next():
    """The allowlist's own failure mode, end to end: planter then receiver, one process.

    The three-name tuple let this through: the planter's name was not one of the
    three, so the restore never touched it and the node after it found it set. That
    is not hypothetical here. With `prune_process_env_extras` taken out of the
    fixture's teardown — the behaviour the tuple had for a name it did not list —
    this node's own child run reports `1 failed, 1 passed`, and the four guard nodes
    in this file report `2 failed, 2 passed`: the receiver and this pin, with the
    planter and the direct prune test passing beside them. Restoring the whole
    environment is what makes it pass, and running the pair in a child process is
    what stops the pairing from depending on file order or on a distribution
    strategy staying as it is today.
    """
    run_nodes_in_one_process([
        "tests/test_supply_chain_inventory.py::test_an_unlisted_environment_name_is_written_here_and_not_cleaned_up",
        "tests/test_supply_chain_inventory.py::test_the_unlisted_name_the_node_above_wrote_is_not_in_the_environment",
    ], "2 passed")
