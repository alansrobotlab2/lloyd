"""#4924: the manifest token ledger must report numbers or refuse the window.

`app/component_manifest.py` has priced a request in BYTES since 2026-09-19 and its
three readers have never converted that into a token figure — `git grep -in
'tool_schema_share|schema_share|tool_definition_token|resend_amplification|crossover_index'
-- '*.py' '*.md'` returned zero on tree `a018562d8`. `scripts/context_cost/token_ledger.py`
is the first thing that derives one, so this file pins the four properties that make
the derived figure worth having:

1. a run over a real window appends ONE row carrying four numeric figures, and a
   window below the 30-turn floor exits non-zero rather than recording that the
   instrument "now exists";
2. every token figure is priced through `/tokenize` with a `tools` key really sent,
   and the estimator (`app/prompt_builder.py:50`, chars/4) is confined to fields
   whose names say they are estimates;
3. each component class reports byte share, token share and a cache-adjusted share
   taken from the session's own persisted `cache_read`/`input_tokens`;
4. amplification counts a digest once per request line WITHIN one session, counting
   a single send as 1, and crossover is the first iteration the message leg passes
   the prefix.

The seams this crosses, and the test across each:

  * **HTTP to the engine's `/tokenize`** — the recorder takes an injected
    `post(url, payload)`; `FakeTokenizer` below is the only thing standing between
    these tests and a live engine, and it records every payload so a missing
    `tools` key in a future edit is a red test, not a silently estimator-derived
    number.
  * **the manifest NDJSON store on disk** — fixtures are real day files under a tmp
    store root; `POLICY.md` and a malformed line are in one fixture because the two
    existing readers (`eval/step_replay_fidelity.py:179`,
    `scripts/maintenance/components_unrecorded_tally.py:71`) skip both, and this
    reader must agree with them about what a line is.
  * **`<session_id>.json` files** — the per-iteration `stats` join, including the
    two shapes that produce a false zero if read wrong: the list is under
    `messages`, not `entries`, and not every `stats` dict has `input_tokens`.
  * **the series file** — every test repoints `--out`/`out=` at tmp, so the live
    `~/lloyd-data/_pipeline/context-cost/token-ledger.jsonl` is never written from a
    test run.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "context_cost" / "token_ledger.py"
SOURCE = SCRIPT.read_text(encoding="utf-8")


def _code_only(text: str) -> str:
    """`text` with every docstring deleted, so a mechanical check reads CODE.

    Half of the names this file forbids are named in the script's own prose — it
    cites `prune_store`, `read_manifest`, the qmd 20-34x comment and
    `automod_regression.py` precisely to say it does not use them. Grepping the raw
    text for those names therefore fails on a correct file; grepping the AST-
    stripped text asks the question that was actually meant.
    """
    import ast as _ast

    tree = _ast.parse(text)
    drops = []
    for node in _ast.walk(tree):
        if isinstance(node, (_ast.Module, _ast.FunctionDef, _ast.AsyncFunctionDef,
                             _ast.ClassDef)):
            body = getattr(node, "body", None)
            if (body and isinstance(body[0], _ast.Expr)
                    and isinstance(body[0].value, _ast.Constant)
                    and isinstance(body[0].value.value, str)):
                drops.append((body[0].lineno, body[0].end_lineno))
    lines = text.splitlines(keepends=True)
    keep = [True] * (len(lines) + 2)
    for start, end in drops:
        for ln in range(start, end + 1):
            keep[ln - 1] = False
    return "".join(ln for ln, keep_it in zip(lines, keep) if keep_it)


CODE = _code_only(SOURCE)
sys.path.insert(0, str(ROOT))

from app.prompt_builder import prompt_token_estimate  # noqa: E402

_spec = __import__("importlib.util").util.spec_from_file_location(
    "token_ledger", SCRIPT)
tl = __import__("importlib.util").util.module_from_spec(_spec)
_spec.loader.exec_module(tl)

BASE = "http://127.0.0.1:9"  # never dialed: every test injects FakeTokenizer
SOUL_BYTES, MEM_BYTES, SKILL_BYTES = 7_130, 19_007, 11_500
TOOLS_BYTES = 38_000
PREFETCH_BYTES = 26_514
SYSTEM_BYTES = 44_383


class FakeTokenizer:
    """Deterministic stand-in for `POST {base}/tokenize`, with the payloads kept.

    The served endpoint answers `{"count": N}`; this answers with a chars/4 reading
    of the posted payload, which is deliberately monotone in payload size so the
    probe's three points differ in the order the calibration expects. The point of
    recording payloads is clause 2: `count_no_tools_calls()` proves the no-tools
    probe happened exactly once and that the two priced probes sent a `tools`
    array.
    """

    def __init__(self) -> None:
        self.payloads: list[dict] = []

    def __call__(self, url: str, payload: dict) -> dict:
        self.payloads.append({"url": url, "payload": payload})
        chars = len(tl.canonical_json(payload.get("messages")))
        if payload.get("tools") is not None:
            chars += len(tl.canonical_json(payload["tools"]))
        return {"count": int(chars // 4)}

    def count_no_tools_calls(self) -> int:
        return sum(1 for p in self.payloads if "tools" not in p["payload"])

    def count_with_tools_calls(self) -> int:
        return sum(1 for p in self.payloads if "tools" in p["payload"])


def _message(index: int, role: str, sha: str, size: int) -> dict:
    """One `messages[]` entry in the shape the store really writes."""
    return {"index": index, "role": role, "bytes": size, "sha256": f"sha256:{sha}"}


def _line(source: str, session_id: str, iteration: int, *,
          tool_shas: "tuple[str, ...]" = ("tA",),
          tool_size: int = 900, assistant_size: int = 1_200,
          tools_bytes: int = TOOLS_BYTES,
          prefetch_bytes: "int | None" = PREFETCH_BYTES,
          components: "tuple[tuple[str, int], ...]" = (
              ("SOUL.md", SOUL_BYTES), ("memories", MEM_BYTES),
              ("skills_index", SKILL_BYTES))) -> dict:
    """One manifest line: named components, a tools block, an indexed message list."""
    messages = [_message(0, "system", f"sys-{session_id}", SYSTEM_BYTES)]
    idx = 1
    for sha in tool_shas:
        messages.append(_message(idx, "tool", sha, tool_size))
        idx += 1
    messages.append(_message(idx, "assistant", f"as-{session_id}-{iteration}",
                             assistant_size))
    tools = {"sha256": f"sha256:tools-{session_id}", "bytes": tools_bytes,
             "count": 32,
             "definitions": [{"name": f"tool{i}", "sha256": f"sha256:d{i}",
                              "bytes": tools_bytes // 32} for i in range(32)]}
    prefetch = ({"bytes": prefetch_bytes, "sha256": f"sha256:pf-{session_id}"}
                if prefetch_bytes is not None else {})
    return {"schema": 1, "request_id": f"r-{session_id}-{iteration}",
            "ts": "2026-12-06T07:00:00Z", "session_id": session_id,
            "source": source, "send_site": "app/harness/client.py::stream_chat",
            "iteration": iteration, "base_url": BASE, "model": "primary",
            "provider": "vllm", "chat_template": "qwen", "build_ms": 40,
            "components": [{"name": n, "bytes": b, "sha256": f"sha256:{n}"}
                           for n, b in components],
            "components_captured": True, "tools": tools, "prefetch": prefetch,
            "messages": messages}


def _write_store(root: Path, lines: "list[dict]", *, date: str = "2026-12-06") -> Path:
    """Write a real store the recorder has to stream, with the noise its other
    readers already tolerate: a `POLICY.md` beside the day file and one line that
    is not JSON at all."""
    manifests = root / "manifests"
    manifests.mkdir(parents=True, exist_ok=True)
    day = manifests / f"{date}.ndjson"
    with day.open("w", encoding="utf-8") as fh:
        for line in lines:
            fh.write(json.dumps(line) + "\n")
        fh.write("{not json at all\n")
    (root / "POLICY.md").write_text("confidentiality note\n", encoding="utf-8")
    (manifests / "NOT-A-DAY-FILE.ndjson").write_text(
        json.dumps(_line("ghost", "ghost-session", 1)) + "\n", encoding="utf-8")
    return day


def _write_sessions(root: Path, lines: "list[dict]", *, cache_read: int = 0,
                    input_tokens: "int | None" = 60_000) -> "dict[str, dict]":
    """Write `<session_id>.json` files whose `messages[].stats` carry the join keys.

    `input_tokens=None` leaves a session with NO parsable stats, which must cost the
    join and not invent a number. `stats` dicts without `input_tokens` are written
    too, because 30-of-78 and 12-of-743 on 2026-12-06 means most stats are not
    joinable and a reader that counted message rows would over-count the window.
    """
    root.mkdir(parents=True, exist_ok=True)
    by_session: dict[str, list[dict]] = {}
    for line in lines:
        by_session.setdefault(line["session_id"], []).append(line)
    for sid, rows in by_session.items():
        messages = []
        for row in rows:
            stats: dict = {"iteration": row["iteration"],
                           "cache_read": cache_read,
                           "cache_create": 22_400,
                           "output_tokens": 120,
                           "duration_ms": 900,
                           "model": "primary"}
            if input_tokens is not None:
                stats["input_tokens"] = input_tokens
            messages.append({"role": "assistant", "stats": stats})
            # A stats dict with no `input_tokens` — the shape that makes a
            # message-count denominator wrong.
            messages.append({"role": "tool",
                             "stats": {"iteration": row["iteration"],
                                       "result_chars": 400}})
        (root / f"{sid}.json").write_text(
            json.dumps({"session_id": sid, "messages": messages}), encoding="utf-8")
    return by_session


def _fixture(tmp_path: Path, *, sessions: int = 3, per_session: int = 14,
             sources: "tuple[str, ...]" = ("chat", "autocode"),
             cache_read: int = 0, input_tokens: "int | None" = 60_000):
    """A store + session root big enough to clear the floor (default 42 requests
    over 3 sessions and 2 sources), returned with the paths the recorder needs."""
    lines = []
    for i in range(sessions):
        sid = f"2026120{i}_sess_{i:04d}"
        source = sources[i % len(sources)]
        for it in range(1, per_session + 1):
            # The message leg grows with the iteration, which is what a real
            # session's history does and is the only way a crossover exists.
            lines.append(_line(source, sid, it, tool_shas=(f"t{sid}-{it}",),
                               tool_size=900 + 8_000 * it,
                               assistant_size=1_200 + 2_000 * it))
    store = tmp_path / "store"
    _write_store(store, lines)
    session_root = tmp_path / "sessions"
    _write_sessions(session_root, lines, cache_read=cache_read,
                    input_tokens=input_tokens)
    return lines, store, session_root


def _row(out: Path) -> dict:
    """The one row the recorder appended, read back off disk."""
    text = out.read_text(encoding="utf-8")
    rows = [json.loads(r) for r in text.splitlines() if r.strip()]
    assert len(rows) == 1, f"expected exactly one appended row, got {len(rows)}"
    return rows[0]


def _walk_numbers(node, prefix=""):
    """Every `(dotted key, value)` in the row that is an int or float."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _walk_numbers(value, f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _walk_numbers(value, f"{prefix}[{i}]")
    elif isinstance(node, (int, float)) and not isinstance(node, bool):
        yield prefix, node


# ── clause 1: the four numbers, or a non-zero refusal ──────────────────────────


def test_the_recorder_appends_one_row_carrying_the_four_figures(tmp_path):
    """Clause 1: a qualifying window produces numeric figures, not a claim."""
    _, store, session_root = _fixture(tmp_path)
    out = tmp_path / "series" / "token-ledger.jsonl"

    code, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                          post=FakeTokenizer())

    assert code == 0, row.get("error")
    assert out.is_file(), "the artifact is the deliverable, not stdout"
    disk = _row(out)
    assert disk["schema"] == tl._SCHEMA
    assert disk["artifact"] == str(out)
    assert disk["turns"] >= 30, "the acceptance floor is 30 turns"
    assert len(disk["sources"]) >= 2, disk["sources"]
    for key in ("tool_schema_share",):
        assert isinstance(disk[key], float) and disk[key] > 0, disk[key]
    assert isinstance(disk["resend_amplification"]["mean"], float)
    assert disk["resend_amplification"]["p95"] is not None
    assert isinstance(disk["crossover_index"]["mean"], float)
    assert isinstance(disk["residual"]["mean"], float)
    # The row also has to survive a JSON round trip through the file, which is how
    # a reader gets at it; a nan or inf would not.
    assert json.loads(json.dumps(disk)) == disk


def test_a_window_below_the_turn_floor_exits_non_zero_and_writes_no_row(tmp_path):
    """Clause 1, the refusal half: 29 qualifying requests is not a measurement.

    One short of the floor on purpose, and the assertion is both halves of the
    promise — a non-zero code AND no appended row. An artifact that recorded "the
    instrument now exists" over an under-sized window is the failure #4924's
    acceptance names, and the file is the artifact, so a refusal that still wrote
    a line would fail here even with the right exit code.
    """
    # 42 qualifying requests exist; the window is cut to one short of the floor, so
    # the refusal is about the floor and not about a thin store.
    _, store, session_root = _fixture(tmp_path)
    out = tmp_path / "series" / "token-ledger.jsonl"

    code, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                          limit=29, post=FakeTokenizer())

    assert code != 0, "a 29-request window must not be accepted as a measurement"
    assert "29" in row["error"] and str(tl.MIN_TURNS) in row["error"], row["error"]
    assert not out.exists(), "a refused window appended a row anyway"


def test_a_window_from_one_source_alone_is_refused_even_at_the_floor(tmp_path):
    """The second half of the floor: 30 requests from one writer proves nothing.

    The item asks for >= 2 writers; today's store has ten `source` values, so the
    only way to test the bar is to build the single-writer window the live store
    will not hand you.
    """
    lines = [_line("chat", f"20261206_only_{i:04d}", it)
             for i in range(15) for it in (1, 2)]
    store = tmp_path / "store"
    _write_store(store, lines)
    session_root = tmp_path / "sessions"
    _write_sessions(session_root, lines)
    out = tmp_path / "series" / "token-ledger.jsonl"

    code, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                          limit=30, post=FakeTokenizer())

    assert code != 0, row
    assert str(tl.MIN_SOURCES) in row["error"], row["error"]
    assert not out.exists()


def test_main_returns_the_refusal_code_and_prints_no_row(tmp_path, capsys):
    """The CLI is what the nightly run uses, so the refusal has to reach a shell."""
    _, store, session_root = _fixture(tmp_path, sessions=1, per_session=5)
    out = tmp_path / "series" / "token-ledger.jsonl"

    code = tl.main(["--store", str(store), "--days", "1",
                    "--session-root", str(session_root), "--out", str(out),
                    "--limit", "5"])

    assert code != 0
    assert "REFUSED" in capsys.readouterr().err
    assert not out.exists()


# ── clause 2: the token route is the served tokenizer, with tools sent ─────────


def test_the_probe_posts_a_tools_key_and_the_row_records_the_measured_delta(tmp_path):
    """Clause 2: `/tokenize` is asked WITH a `tools` array, and the delta is recorded.

    This is the seam the whole artifact rests on. `count_tokens` at
    `eval/run_context_rot_eval.py:771` has never posted a `tools` key, so whether
    the endpoint prices one was measured (fixture: 59 without, 407 with one
    definition, delta 348, measured 2026-12-06 on model `primary`), and the recorder
    must keep doing that at every run. The fake records every payload, so an edit
    that stopped sending `tools` fails HERE rather than quietly turning the schema
    share into an estimate.
    """
    _, store, session_root = _fixture(tmp_path)
    fake = FakeTokenizer()
    out = tmp_path / "series" / "token-ledger.jsonl"

    code, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                          post=fake)

    assert code == 0, row.get("error")
    assert fake.count_no_tools_calls() == 1, "the baseline of the probe was not asked"
    assert fake.count_with_tools_calls() == 2, (
        "both priced probe points must post a tools array; without them the "
        "schema figure has no served measurement behind it")
    assert all("tools" in p["payload"] and isinstance(p["payload"]["tools"], list)
               and p["payload"]["tools"] for p in fake.payloads
               if "tools" in p["payload"])
    assert all("add_generation_prompt" in p["payload"] and p["payload"]["model"]
               for p in fake.payloads), "the tokenize body the eval harness uses"

    probe = row["token_route"]["fixture_probe"]
    for leg in ("minimal", "padded"):
        assert probe[f"{leg}_tools_delta"] == (probe[f"{leg}_tools_tokens"]
                                               - probe["without_tools_tokens"])
    assert probe["schema_tokens_per_byte"] > 0
    assert probe["fixture_with_minus_without_delta"] == probe["padded_tools_delta"]
    assert probe["probe_calls"] == 3
    assert row["token_route"]["name"] == (
        "vllm POST /tokenize with a tools key sent")
    # Every priced figure is labelled with the route it came from, and none of
    # them claims to be a served count of that request.
    assert row["token_route"]["message_leg"] == tl.ROUTE_CALIBRATED
    assert row["token_route"]["tool_schema_leg"] == tl.ROUTE_CALIBRATED
    for comp in row["components"]:
        assert comp["token_share_method"] in (tl.ROUTE_ALLOCATED, tl.ROUTE_CALIBRATED)


def test_the_estimator_appears_only_under_a_name_that_marks_it_an_estimate(tmp_path):
    """Clause 2, second half: chars/4 is a cross-check and must be named as one.

    Every numeric field whose name mentions tokens is checked against the set of
    chars/4 values the estimator would produce for the classes in this row: a
    figure matching one may live ONLY under `est_tokens_chars_over_4`. That is what
    stops a future edit from promoting the estimator into a `token_share`.
    """
    _, store, session_root = _fixture(tmp_path)
    out = tmp_path / "series" / "token-ledger.jsonl"

    _, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                       post=FakeTokenizer())

    est_values = {prompt_token_estimate(c["bytes"]) for c in row["components"]}
    est_keys: set[str] = set()
    for dotted, value in _walk_numbers(row):
        key = dotted.split(".")[-1].split("[")[0]
        if key.startswith("est_"):
            est_keys.add(key)
            continue
        if "token" in key and isinstance(value, int) and value in est_values:
            raise AssertionError(
                f"{dotted}={value} is an app.prompt_builder chars/4 figure sitting "
                f"under a name that does not mark it as an estimate")
    assert est_keys == {"est_tokens_chars_over_4"}, est_keys
    for comp in row["components"]:
        assert comp["est_tokens_chars_over_4"] == prompt_token_estimate(comp["bytes"])
        # A share is a fraction; the estimate is a count. If they ever coincide the
        # row has conflated them.
        assert comp["token_share"] < 1.0
        assert comp["est_tokens_chars_over_4"] > 1


# ── clause 3: three shares per class, from the row's own persisted stats ──────


def test_every_component_class_reports_three_shares_and_names_one_decision(tmp_path):
    """Clause 3: byte share, token share, cache-adjusted share, and which decides."""
    _, store, session_root = _fixture(tmp_path, cache_read=15_000)
    out = tmp_path / "series" / "token-ledger.jsonl"

    _, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                       post=FakeTokenizer())

    names = [c["name"] for c in row["components"]]
    assert "tools" in names, "the schema block is a component class too"
    assert {"SOUL.md", "memories", "skills_index"} <= set(names)
    for comp in row["components"]:
        for field in ("byte_share", "token_share", "cache_adjusted_token_share"):
            assert isinstance(comp[field], float), (comp["name"], field)
        assert comp["cache_adjusted_token_share"] <= comp["token_share"] + 1e-9
    assert row["decision_variable"] == "cache_adjusted_token_share"
    assert row["decision_variable_why"]
    # The schema row is the priced one: its token share comes from the calibration,
    # not from a byte proportion, so its method is named differently from the
    # text classes'.
    schema_row = next(c for c in row["components"] if c["name"] == "tools")
    assert schema_row["token_share_method"] == tl.ROUTE_CALIBRATED
    text_row = next(c for c in row["components"] if c["name"] == "SOUL.md")
    assert text_row["token_share_method"] == tl.ROUTE_ALLOCATED
    assert row["tool_schema_share"] == pytest.approx(schema_row["token_share"])


def test_the_cache_adjusted_share_uses_persisted_stats_and_never_a_gauge(tmp_path):
    """Clause 3, the provenance half: the adjustment moves only when the ROW moves.

    Same store, same tokenizer answers, two different persisted `cache_read` values,
    and ONE `/metrics` body held constant across both runs. The token share must not
    move and the cache-adjusted share must, in the direction the uncached fraction
    implies.

    #4972 amended this node, and its purpose is unchanged: an implementation that
    asked an engine gauge for the discount would give the same answer twice, once
    from the session's persisted `cache_read` and once from the engine. What changed
    is how that is enforced. The old version asserted `"from app.vllm_metrics" not in
    CODE`, which made any engine read at all illegal and so made the rate #4972 asks
    for unimplementable. The invariant it was standing in for — the gauge never
    reaches `cache_adjustment` — is now asserted directly: with one engine body
    injected into BOTH the warm and the cold run, the persisted ratio still moves the
    adjusted share on its own, the engine block arrives only as its own field, and
    the parse helpers are reachable from exactly one function that is not a pricing
    helper (`test_the_engine_gauge_reaches_the_row_only_as_its_own_field` holds the
    structural half, and the no-dial-outside-the-two-injected-callers half below
    replaces the old textual ban on `httpx.get`).
    """
    warm = tmp_path / "warm"
    cold = tmp_path / "cold"
    engine_body = _metrics_body(19_289_600, 22_527_791, 22_527_791)
    for root, cache in ((warm, 54_000), (cold, 0)):
        _, store, session_root = _fixture(root, cache_read=cache)
        code, row = tl.record(store=store, days=1, out=root / "out.jsonl",
                              session_root=session_root, post=FakeTokenizer(),
                              metrics=lambda _base: engine_body)
        assert code == 0, row.get("error")
        (root / "row.json").write_text(json.dumps(row), encoding="utf-8")
    warm_row = json.loads((warm / "row.json").read_text())
    cold_row = json.loads((cold / "row.json").read_text())

    assert warm_row["tool_schema_share"] == pytest.approx(cold_row["tool_schema_share"])
    assert (warm_row["cache_adjustment"]["tool_schema_share_uncached"]
            < cold_row["cache_adjustment"]["tool_schema_share_uncached"])
    assert warm_row["cache_adjustment"]["mean_uncached_fraction"] == pytest.approx(
        1 - 54_000 / 60_000)
    # The one engine body reached both rows identically, so the difference above is
    # the persisted ratio's doing and nothing else.
    assert (warm_row["prefix_cache_hit_rate"]
            == cold_row["prefix_cache_hit_rate"] == 0.8563), \
        "one injected engine body has to produce one rate, or the difference above "\
        "is not attributable to cache_read"
    for row in (warm_row, cold_row):
        assert row["cache_adjustment"]["source"].startswith("session JSON stats."), \
            "the adjustment's stated source must still be the persisted ratio, not "\
            "the engine block that now also sits in the row"
    assert (warm_row["cache_adjustment"]["tool_schema_share_uncached"]
            != cold_row["cache_adjustment"]["tool_schema_share_uncached"]), \
        "with the engine block identical in both rows, the ONLY thing that can move "\
        "the adjusted share is the persisted cache_read — so it must move"
    # An HTTP client is constructed in exactly two functions, each of which returns a
    # callable that is only ever handed IN. #4972 added the second one; the assertion
    # that used to be a textual ban on `httpx.get` is now this count, which survives
    # the second dialer existing and still refuses a third.
    dialers = sorted(name for name, body in _functions(CODE).items()
                     if "httpx.Client" in body)
    assert dialers == ["make_metrics_getter", "make_poster"], dialers
    for fn, body in _functions(CODE).items():
        if fn in dialers:
            continue
        assert not [d for d in ("httpx.Client", "httpx.get", "httpx.post",
                                "requests.get", "urlopen") if d in body], \
            f"{fn} dials: the only HTTP in this script is via the two seams"
    # Neither pricing helper reaches a dial or a dashboard scrape.
    for fn in ("measure", "probe_tools_pricing"):
        body = _functions(CODE)[fn]
        assert not [d for d in ("_snapshot_from_text", "gauges_from_text", "collect")
                    if d in body], fn
    # And the field that was pinned-null with a note until this round: an engine
    # number, measured, with the note key gone (#4972 clause 1).
    assert warm_row["prefix_cache_hit_rate"] is not None
    assert "prefix_cache_hit_rate_note" not in warm_row


# ── #4972: the engine's own prefix-cache rate, read at the run instant ────────
#
# #4924 priced the cache-adjusted share and left `prefix_cache_hit_rate` null beside a
# note promising an owed-check job would re-measure it. That owed-check found the
# figure had never been measured at all, while `architecture/context-window.md` was
# claiming the box serves "nearly all of that prefix" out of the cache. These nodes
# drive `record()`'s injected `metrics` seam with bodies written in this file, so
# every number quoted below is arithmetic on this file rather than a reading someone
# carries forward — which is the failure #4924's own owed entry names (#4923's 0.9272
# was re-membered, and the pass that re-membered it had not measured it).
#
# The fixture values, and what each is for:
#   * `19,289,600 / 22,527,791` is the live primary read of 2026-12-07: rate 0.8563
#     with `prefix_cache_queries_total` exactly equal to `prompt_tokens_total`, i.e.
#     the parity the ratio depends on, measured rather than assumed.
#   * `673,179` queries against `60,005` prompt tokens is the one documented parity
#     FAILURE (`app/vllm_metrics.py:89-99`): a boot carrying a second (eagle draft)
#     KV cache group summed one 60k-token prompt's queries across both groups, an
#     11.2× amplification, and the ratio read ~68% with real cross-request reuse at
#     zero. Parity has to be able to say so, or the rate is a licence for whatever
#     the boot is doing.
#   * the llama.cpp body is the disjoint-partition shape of #1083, whose server HELP
#     text is quoted inside `_llamacpp_body` below.

HITS_LIVE = 19_289_600
QUERIES_LIVE = 22_527_791
#: `process_start_time_seconds` as the live body serves it (2026-12-07): 2026-12-07
#: T19:32:26Z. A float in unix seconds, which is why the row converts it.
BOOT_EPOCH = 1.79667194643e+09
#: 2026-12-07T19:32:26Z, what `prefix_cache_counters.boot` is expected to say for it.
BOOT_ISO = "2026-12-07T19:32:26Z"


def _metrics_body(hits: float, queries: float, prompt_tokens: "float | None",
                  *, boot: "float | None" = BOOT_EPOCH) -> str:
    """A `/metrics` body carrying the vLLM series, labelled as vLLM serves them.

    `prompt_tokens=None` omits that series entirely — the state in which parity has
    nothing to compare against, which the row must report rather than invent.
    `boot=None` omits `process_start_time_seconds`, as a llama.cpp body does.

    Values are rendered with `!r`, not `%g`: these counters are 8-digit integers and
    `%g` turns 22527791 into 225278, so a rate read off the fixture would pin the
    fixture's truncation instead of the arithmetic. A real body carries the full
    figure, which is what `float(x)!r` round-trips.
    """
    def sample(name: str, value: float) -> str:
        return f"{name}{{model_name=\"primary\"}} {float(value)!r}"

    lines = [
        "# HELP vllm:prefix_cache_queries_total Number of prefix cache queries",
        sample("vllm:prefix_cache_queries_total", queries),
        sample("vllm:prefix_cache_hits_total", hits),
    ]
    if prompt_tokens is not None:
        lines.append(sample("vllm:prompt_tokens_total", prompt_tokens))
    if boot is not None:
        lines.append(f"process_start_time_seconds {float(boot)!r}")
    return "\n".join(lines) + "\n"


def _llamacpp_body(processed: int, cached: int) -> str:
    """A llama.cpp body, where the two prompt series are DISJOINT (#1083).

    The HELP line is the server's own wording, reproduced because it is the whole
    reason the denominator cannot be `prompt_tokens_total`: that series counts only
    the tokens it did NOT serve from cache, so cached/processed is not a fraction of
    a total. Dividing that way rendered "961%" on the 2026-09-13 probe and 343% on the
    2026-09-18 re-read.
    """
    return (
        "# HELP llamacpp:prompt_tokens_total Number of prompt tokens processed,"
        " excluding cached tokens\n"
        "# TYPE llamacpp:prompt_tokens_total counter\n"
        f"llamacpp:prompt_tokens_total {processed}\n"
        "# HELP llamacpp:prompt_tokens_cached_total Number of prompt tokens cached\n"
        "# TYPE llamacpp:prompt_tokens_cached_total counter\n"
        f"llamacpp:prompt_tokens_cached_total {cached}\n"
    )


def _functions(code: str) -> "dict[str, str]":
    """The source of each top-level function of `code`, docstrings and comments gone.

    #4972's guard needs to say WHICH function parses an engine body. A whole-file
    textual ban ("no gauge module anywhere") is exactly what made the measurement
    unimplementable, and a whole-file grep in the other direction is satisfied by a
    parse call parked in a pricing helper. Per-function source is the assertion that
    can tell those apart; `_code_only` runs again on each segment so a helper's own
    docstring cannot satisfy or trip what is read from its body.
    """
    import ast

    tree = ast.parse(code)
    out: "dict[str, str]" = {}
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        segment = ast.get_source_segment(code, fn) or ""
        out[fn.name] = _code_only(segment)
    return out


def _record_with(tmp_path, metrics, *, name="run", cache_read=54_000,
                 out: "Path | None" = None):
    """One published row from the standard fixture with `metrics` injected.

    `out` defaults to a file of this call's own; pass a path to append a SECOND run to
    the SAME series, which is how the no-carried-over-rate node gets a previous row to
    be tempted by.
    """
    root = tmp_path / name
    _, store, session_root = _fixture(root, cache_read=cache_read)
    target = out or (root / "out.jsonl")
    code, row = tl.record(store=store, days=1, out=target,
                          session_root=session_root, post=FakeTokenizer(),
                          metrics=metrics)
    assert code == 0, row.get("error")
    return row, target


def test_the_row_records_the_engine_prefix_cache_rate_from_the_injected_body(tmp_path):
    """Clause 1: the row's rate is hits/queries of the body, to 4 dp, note key gone.

    19,289,600 / 22,527,791 = 0.85626…, so the stored figure is 0.8563 — rounded at
    the row, which is why the assertion is on the quotient of the fixture's own two
    numbers and not on a literal someone might retype. `prefix_cache_hit_rate_note`,
    the key that carried "not measured here" since #4924, must be GONE: a measured
    field with an apology note beside it is how an unmeasured field comes back.
    """
    body = _metrics_body(HITS_LIVE, QUERIES_LIVE, QUERIES_LIVE)
    row, _ = _record_with(tmp_path, lambda base: body)

    assert row["prefix_cache_hit_rate"] == pytest.approx(HITS_LIVE / QUERIES_LIVE,
                                                        abs=5e-5)
    assert row["prefix_cache_hit_rate"] == 0.8563
    assert "prefix_cache_hit_rate_note" not in row
    assert row["prefix_cache_hit_rate_error"] is None
    # The rate is the ENGINE's lifetime figure, priced beside — never inside — the
    # cache-adjusted share this artifact exists to publish.
    assert row["prefix_cache_hit_rate"] != row["cache_adjustment"][
        "mean_uncached_fraction"]


def test_the_prefix_cache_counters_carry_their_scope_and_their_boot(tmp_path):
    """Clause 2: the counters, their read instant, and the two words that scope them.

    `since_boot` is not a stylistic choice. One GET gives no earlier sample to
    difference, and the same boot read 0.4857 windowed against 0.9187 since-boot — a
    43-point spread — so an unscoped rate on this row is a regression waiting to be
    misread. `boot` is the other half: "since boot" since WHEN, taken from the body's
    own `process_start_time_seconds` rather than from this script's clock.
    """
    body = _metrics_body(HITS_LIVE, QUERIES_LIVE, QUERIES_LIVE)
    row, _ = _record_with(tmp_path, lambda base: body)
    counters = row["prefix_cache_counters"]

    assert counters["hits"] == HITS_LIVE
    assert counters["queries"] == QUERIES_LIVE
    assert counters["prompt_tokens"] == QUERIES_LIVE
    assert counters["scope"] == "since_boot"
    assert counters["scope"] == tl.PREFIX_CACHE_SCOPE
    assert counters["boot"] == BOOT_ISO, \
        "the boot instant has to come from the engine's own counter, or 'since boot' " \
        "names a boot nobody can locate"
    # The read is AT this run, not inherited from whatever row was last written: it
    # cannot precede the row's own measurement instant, and both are UTC-Z stamped at
    # second precision (one clock — `app/turn_usage.py`'s rule for machine payloads).
    from datetime import datetime, timezone

    def _stamp(text: str):
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)

    assert _stamp(counters["read_at"]) >= _stamp(row["measured_at"])
    assert counters["read_at"].endswith("Z") and row["measured_at"].endswith("Z")


def test_the_prefix_cache_parity_term_names_the_amplification_it_exists_to_catch(
        tmp_path):
    """Clause 3: parity true at 1:1, false at the 11.2× KV-group amplification.

    `hits/queries` is a share of prompt tokens ONLY while queries track
    `prompt_tokens_total`, so the row carries the distance itself
    (`prefix_cache_parity_ratio` = |queries − prompt_tokens| / queries) and the
    verdict against `PREFIX_CACHE_PARITY_TOLERANCE`, which the item sets at 0.01.
    The two fixtures are 0.0 and 0.9109: a hundred times the tolerance apart, so the
    threshold is not balancing two close reads and both ends are measurements, not
    guesses.
    """
    honest, _ = _record_with(tmp_path,
                             lambda base: _metrics_body(HITS_LIVE, QUERIES_LIVE,
                                                        QUERIES_LIVE),
                             name="honest")
    assert honest["prefix_cache_parity_ratio"] == pytest.approx(0.0)
    assert honest["prefix_cache_parity_ok"] is True

    amplified, _ = _record_with(
        tmp_path,
        lambda base: _metrics_body(60_000, 673_179, 60_005, boot=None),
        name="amplified")
    assert amplified["prefix_cache_parity_ratio"] == pytest.approx(
        abs(673_179 - 60_005) / 673_179)
    assert amplified["prefix_cache_parity_ratio"] > tl.PREFIX_CACHE_PARITY_TOLERANCE
    assert amplified["prefix_cache_parity_ok"] is False
    # The rate is still the honest quotient — parity says what the denominator MEANS,
    # it does not quietly adjust the division. With parity false, 0.0891 is a ratio of
    # per-group queries and must be read as such, which is what the flag is for.
    assert amplified["prefix_cache_hit_rate"] == pytest.approx(60_000 / 673_179,
                                                              abs=5e-5)
    assert tl.PREFIX_CACHE_PARITY_TOLERANCE == 0.01
    # A body with NO prompt-token series cannot demonstrate parity at all, and "not
    # demonstrated" is recorded as not-ok with a null ratio rather than as an ok that
    # nobody checked: the row may not infer a denominator it was never given.
    no_prompt, _ = _record_with(
        tmp_path, lambda base: _metrics_body(HITS_LIVE, QUERIES_LIVE, None, boot=None),
        name="no_prompt")
    assert no_prompt["prefix_cache_parity_ratio"] is None
    assert no_prompt["prefix_cache_parity_ok"] is False
    assert no_prompt["prefix_cache_counters"]["prompt_tokens"] is None
    assert no_prompt["prefix_cache_hit_rate"] == 0.8563, \
        "the rate needs only hits and queries; parity's absence says what it means, " \
        "it does not void the quotient"


def test_an_unreachable_engine_yields_null_and_a_named_error_and_no_carried_rate(
        tmp_path):
    """Clause 4: a failing read is null + a named error, and nothing remembered.

    Three states, all of them answerless, and none of them may print a number: a read
    that raises, a body that answers without the two series, and no read injected at
    all (the library default — a caller that forgot the seam must not get a rate, and
    must not get a dial either). The second `record()` run below appends to the SAME
    series file whose previous row carries 0.8563: a field that survives by being
    re-stated from the file would look healthy here, which is the #1004 shape — the
    remembered figure that outlives the thing it measured.
    """
    good = lambda base: _metrics_body(HITS_LIVE, QUERIES_LIVE, QUERIES_LIVE)  # noqa: E731
    row, out = _record_with(tmp_path, good, name="unreachable")
    assert row["prefix_cache_hit_rate"] == 0.8563

    def refuses(base: str) -> str:
        raise ConnectionError("[Errno 111] Connection refused")

    failed, _ = _record_with(tmp_path, refuses, name="refused")
    assert failed["prefix_cache_hit_rate"] is None
    assert "ConnectionError" in failed["prefix_cache_hit_rate_error"]
    assert "Connection refused" in failed["prefix_cache_hit_rate_error"]
    assert failed["prefix_cache_counters"] is None, \
        "counters that were never read are the same invention as a rate that was not"
    assert failed["prefix_cache_parity_ok"] is False
    assert "prefix_cache_hit_rate_note" not in failed

    # Same file, previous row full of the good figure: this row carries none of it.
    shared = tmp_path / "series" / "out.jsonl"
    shared.parent.mkdir(parents=True, exist_ok=True)
    _record_with(tmp_path, good, name="earlier", out=shared)
    _record_with(tmp_path, refuses, name="later", out=shared)
    rows = [json.loads(line) for line in shared.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    assert len(rows) == 2, rows
    assert rows[0]["prefix_cache_hit_rate"] == 0.8563
    assert rows[1]["prefix_cache_hit_rate"] is None
    assert rows[1]["prefix_cache_hit_rate_error"]

    # A body that answers WITHOUT the two series is a different state from a read
    # that never happened: the GET succeeded, so the row records the attempt (its
    # `read_at`, its scope) with null counters, and says which series were missing.
    # Nulling the whole block would erase the fact that the engine was asked.
    empty = lambda base: "vllm:num_requests_running 0\n"  # noqa: E731
    silent, _ = _record_with(tmp_path, empty, name="silent")
    assert silent["prefix_cache_hit_rate"] is None
    assert "vllm:prefix_cache_hits_total" in silent["prefix_cache_hit_rate_error"]
    assert "vllm:prefix_cache_queries_total" in silent["prefix_cache_hit_rate_error"]
    assert silent["prefix_cache_counters"]["hits"] is None
    assert silent["prefix_cache_counters"]["queries"] is None
    assert silent["prefix_cache_counters"]["scope"] == "since_boot"
    assert silent["prefix_cache_counters"]["read_at"]
    assert silent["prefix_cache_parity_ok"] is False

    absent, _ = _record_with(tmp_path, None, name="no_seam")
    assert absent["prefix_cache_hit_rate"] is None
    assert "no /metrics read" in absent["prefix_cache_hit_rate_error"]
    # The seam's default is the absence, not a getter: `BASE` is port 9 and every
    # node in this file would hang or fail if `record()` dialed by itself.
    import inspect
    assert inspect.signature(tl.record).parameters["metrics"].default is None


def test_the_engine_gauge_reaches_the_row_only_as_its_own_field():
    """Clause 5's structural half: who may parse, and where the parse may be used.

    #4924's guard banned the gauge module by NAME, which #4972 had to lift to measure
    anything. What has to survive the lifting is the reason for the ban: an
    implementation that asked the engine for the discount would price the same
    decision twice, and the row would disagree with the sessions that wrote it. So
    instead of banning the import this asserts the shape the ban was standing in for:

      * `parse_prometheus` / `_sum_all` / `_translate_llamacpp` are reachable from
        `prefix_cache_fields` and the one helper it exists for, `_boot_instant`,
        which nothing else in the file calls;
      * neither pricing helper — `measure` and its uncached-fraction loop — can
        reach them, so `cache_adjustment` has no path to an engine series;
      * the stateful dashboard reader `_snapshot_from_text`, whose docstring warns
        that a second caller halves the dashboard's rate window, is never named here.

    The behavioural half is in
    `test_the_cache_adjusted_share_uses_persisted_stats_and_never_a_gauge`, which
    holds one engine body constant across the warm and cold fixtures and still sees
    `mean_uncached_fraction` = 1 − 54,000/60,000 and the warm share below the cold one.
    """
    parsers = ("parse_prometheus", "_sum_all", "_translate_llamacpp")
    users = sorted(fn for fn, body in _functions(CODE).items()
                   if any(name in body for name in parsers))
    assert users == ["_boot_instant", "prefix_cache_fields"], users
    # `fn != "_boot_instant"` because a function's own segment contains its own `def`
    # line, which reads as a call to itself.
    boot_callers = sorted(fn for fn, body in _functions(CODE).items()
                          if "_boot_instant(" in body and fn != "_boot_instant")
    assert boot_callers == ["prefix_cache_fields"], boot_callers
    for fn in ("measure", "probe_tools_pricing", "tokenize_count",
               "resend_amplification", "crossover_indices", "record"):
        assert fn not in users, f"{fn} parses an engine body: the gauge is leaking"
    # The STATEFUL dashboard reader is called by nobody here — its own docstring
    # warns that every call rewrites the per-engine baseline the dashboard's windowed
    # rates are measured against, so a second process using it halves that window
    # (`app/vllm_metrics.py:630-635`). Checked per function because the name appears
    # in this script's prose explaining exactly that, and prose is not a call.
    scrapers = sorted(fn for fn, body in _functions(CODE).items()
                      if "_snapshot_from_text" in body or "gauges_from_text" in body)
    assert scrapers == [], scrapers
    # The names this file takes from the gauge module are exactly the three stateless
    # readers, and they are the SAME objects, not a local reimplementation of the
    # grammar — a private parser here is where a llama.cpp denominator goes wrong.
    import app.vllm_metrics as vm
    assert tl.parse_prometheus is vm.parse_prometheus
    assert tl._sum_all is vm._sum_all
    assert tl._translate_llamacpp is vm._translate_llamacpp


def test_the_llamacpp_rate_divides_by_processed_plus_cached_never_the_exclude_cached(
        tmp_path):
    """The #1083 rail, through the shared mapping and not a local one.

    llama.cpp's `prompt_tokens_total` is documented by the server itself as
    "processed, EXCLUDING cached tokens", so its two prompt series are a disjoint
    partition and the queries denominator is their SUM — which is what
    `_translate_llamacpp` synthesizes. Cached/processed is not a fraction of anything:
    it rendered 961% and 343% on the 2026-09 probes, so the test asserts both the
    right quotient AND that the wrong one is what the naive read would have said.
    llama.cpp also serves no `process_start_time_seconds`, so `boot` is None here —
    unknown, not zero.
    """
    row, _ = _record_with(tmp_path, lambda base: _llamacpp_body(1000, 800),
                          name="llamacpp")

    assert row["prefix_cache_counters"]["queries"] == 1800
    assert row["prefix_cache_counters"]["hits"] == 800
    assert row["prefix_cache_hit_rate"] == pytest.approx(800 / 1800, abs=5e-5)
    assert row["prefix_cache_hit_rate"] != pytest.approx(800 / 1000), \
        "cached divided by the EXCLUDE-cached series is the #1083 bug, and it is " \
        "what a local parser would produce"
    assert row["prefix_cache_parity_ok"] is False, \
        "llama.cpp never satisfied the 1:1 parity: its prompt series excludes " \
        "cached tokens, so parity cannot be true and must not be reported as true"
    assert row["prefix_cache_counters"]["boot"] is None


def test_a_body_naming_only_zero_queries_gets_an_error_not_a_zero_rate(tmp_path):
    """A zero denominator is an absence with a reason, never a 0.0 rate.

    0.0 and "unknown" are opposite claims: 0.0 says the engine reuses nothing, which
    points the reader at the prefix they should have trimmed. A freshly booted engine
    legitimately answers zero queries, so this is the ordinary case rather than a
    malformed scrape.
    """
    row, _ = _record_with(tmp_path,
                          lambda base: _metrics_body(0, 0, 0, boot=None),
                          name="zero_queries")

    assert row["prefix_cache_hit_rate"] is None
    assert row["prefix_cache_hit_rate_error"]
    assert "vllm:prefix_cache_queries_total" in row["prefix_cache_hit_rate_error"]
    assert row["prefix_cache_counters"]["queries"] == 0, \
        "the counters still report what the engine said, even when the ratio is moot"
    assert row["prefix_cache_parity_ok"] is False


def test_main_dials_the_engine_and_record_never_does(tmp_path):
    """The process boundary: the dial is the CLI's, injected down into `record()`.

    `BASE` is `http://127.0.0.1:9`, a port nothing answers, and every node in this
    file runs on it. That is only safe because `record()` asks its injected seam and
    `main()` is the one place that hands it a real getter — the shape
    `make_poster`/`post` already has, which is why the review's seam question has the
    same answer twice. The getter's URL is asserted rather than trusted: a `/metric`
    typo, a doubled slash or a missing `/metrics` suffix all answer 404 and would
    otherwise show up as a permanently null field.
    """
    import inspect

    seen: list[str] = []

    def fake_getter(base: str) -> str:
        seen.append(base)
        return _metrics_body(HITS_LIVE, QUERIES_LIVE, QUERIES_LIVE)

    _, out = _record_with(tmp_path, fake_getter, name="seam")
    assert seen == [BASE], "the read goes to the engine the row is about"
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["prefix_cache_hit_rate"] == 0.8563

    # `main` is the only caller that hands `record` a real dialer. Checked on the
    # docstring-stripped per-function source (`_code_only`), because `record`'s own
    # docstring names the getter precisely to say that IT does not build one.
    main_src = inspect.getsource(tl.main)
    assert "make_metrics_getter()" in main_src
    assert "metrics=" in main_src
    funcs = _functions(CODE)
    assert "make_metrics_getter" not in funcs["record"], \
        "record builds its own dialer: the seam would be decorative and every node " \
        "in this file would be dialing port 9"
    assert "make_poster()" in funcs["record"], \
        "the two seams have to be wired the same way, or this one is aspirational"
    # And the getter it hands in asks for /metrics on the base_url it is given.
    getter_src = _functions(CODE)["make_metrics_getter"]
    assert '"/metrics"' in getter_src
    assert "raise_for_status" in getter_src
    assert "httpx.Client" in getter_src, \
        "the CLI dials; if it stops dialing the field is permanently null and the " \
        "owed-check that reads it will say so"
    # And the URL is built off the base_url it is handed, not a literal: the row's
    # engine is the one being asked.
    assert "base_url" in getter_src.split('"/metrics"')[0]


def test_a_session_with_no_parsable_stats_is_lost_from_the_window_not_guessed(tmp_path):
    """The join is the cache leg's only source, so no stats must mean no turn.

    `input_tokens=None` writes stats dicts that carry everything EXCEPT
    `input_tokens` — the shape measured on 2026-12-06, where 30 of 78 messages in
    one file were joinable and the rest were not. A recorder that counted message
    rows would report a window this one has to refuse.
    """
    _, store, session_root = _fixture(tmp_path, input_tokens=None)
    out = tmp_path / "series" / "token-ledger.jsonl"

    code, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                          post=FakeTokenizer())

    assert code != 0
    assert row["qualifying_requests"] == 0, row
    assert not out.exists()


# ── clause 4: amplification counts a digest per request line, per session ─────


def _amp_line(session_id: str, shas: tuple[str, ...], iteration: int = 1) -> dict:
    return _line("chat", session_id, iteration, tool_shas=shas, tools_bytes=100,
                 prefetch_bytes=None, components=(("SOUL.md", 100),))


def test_amplification_counts_each_digest_once_per_request_line():
    """Clause 4: three lines carrying one digest is an amplification of 3.

    Hand-built rather than sampled, so the expected mean is arithmetic: session S
    sends digest A on three request lines and digest B on one, so
    mean = (3 + 1) / 2 = 2.0 and p95 = 3.0.
    """
    lines = [_amp_line("S", ("A", "B"), 1), _amp_line("S", ("A",), 2),
             _amp_line("S", ("A",), 3)]
    out = tl.resend_amplification(lines)
    assert out["mean"] == pytest.approx(2.0)
    assert out["p95"] == 3.0
    assert out["tool_result_messages"] == 4, "4 tool_result messages were sent"
    assert out["distinct_tool_results"] == 2, "…holding 2 distinct digests"
    assert out["sessions"] == 1


def test_amplification_never_mixes_two_sessions():
    """`within one session_id`, tested by the case that would break it.

    Digest A is sent once in S and once in T. Pooled across sessions it would
    count as 2 — a re-send that never happened — so the expected mean is exactly
    1.0, twice over.
    """
    lines = [_amp_line("S", ("A",), 1), _amp_line("T", ("A",), 1)]
    out = tl.resend_amplification(lines)
    assert out["mean"] == pytest.approx(1.0)
    assert out["sessions"] == 2


def test_a_tool_result_sent_once_counts_as_one_not_zero():
    """A singleton is a real send. An all-singleton window means 1.0, not absence.

    The distinction matters because the honest reading of a low-amplification store
    is "tool output is not re-sent", and a `0` would read as "nothing measured"
    instead.
    """
    lines = [_amp_line("S", ("A",), 1), _amp_line("S", ("B",), 2)]
    out = tl.resend_amplification(lines)
    assert out["mean"] == pytest.approx(1.0)
    assert out["p95"] == 1.0
    assert out["singleton_counts_as"] == 1
    # Non-tool roles are excluded: the system digest is in every line of a session
    # and counting it would report the session length, not an amplification.
    assert out["tool_result_messages"] == 2


def test_amplification_of_an_empty_window_is_none_not_zero():
    """No tool results at all is a `None` mean with a count of 0.

    `0.0` here would be a claim about re-sending; `None` is the absence, and the
    recorder's own row distinguishes them.
    """
    out = tl.resend_amplification([_amp_line("S", (), 1)])
    assert out["mean"] is None and out["p95"] is None
    assert out["tool_result_messages"] == 0


# ── the crossover index ──────────────────────────────────────────────────────


def _cross_line(session_id: str, iteration: int, *, tool_size: int) -> dict:
    """A line whose message leg grows with `tool_size`, prefix held constant."""
    return _line("chat", session_id, iteration, tool_shas=("t1", "t2"),
                 tool_size=tool_size, tools_bytes=TOOLS_BYTES,
                 prefetch_bytes=PREFETCH_BYTES,
                 components=(("SOUL.md", SOUL_BYTES), ("memories", MEM_BYTES)))


def test_crossover_index_is_the_first_iteration_the_message_leg_passes_prefix():
    """The prefix here is 7,130 + 19,007 + 38,000 + 26,514 = 90,651 bytes.

    Message legs 44,383+900+1,200 = 46,483 (iteration 1) then
    44,383+2*30,000+1,200 = 105,583 (iteration 2): the crossover is iteration 2, and
    the recorder must report the ITERATION, not the row count.
    """
    lines = [_cross_line("S", 1, tool_size=900),
             _cross_line("S", 2, tool_size=30_000),
             _cross_line("S", 3, tool_size=31_000)]
    out = tl.crossover_indices(lines)
    assert out["mean"] == pytest.approx(2.0)
    assert out["sessions"] == 1
    assert out["never_crossed_sessions"] == 0


def test_a_session_that_never_crosses_is_excluded_from_the_mean_and_counted():
    """A short session has no crossover. It must not enter the mean as a 0."""
    lines = [_cross_line("S", 1, tool_size=900), _cross_line("S", 2, tool_size=900)]
    out = tl.crossover_indices(lines)
    assert out["mean"] is None
    assert out["sessions"] == 0
    assert out["never_crossed_sessions"] == 1


def test_the_crossover_prefix_legs_tolerate_an_absent_prefetch():
    """`prefetch` is `null` on some lines and `{}` on others — measured 2026-12-06.

    A prefix sum that assumes the key reads a TypeError, and one that assumes a
    dict reads `{}` as no bytes; both are wrong here, and the line that started
    today's store is the `null` shape.
    """
    for prefetch in (None, {}, {"bytes": 0}, {"bytes": 26_514}):
        line = _line("chat", "S", 1, tools_bytes=1_000, components=(("SOUL.md", 10),))
        line["prefetch"] = prefetch
        sizes = tl.prefix_bytes(line)
        expected = 0 if prefetch in (None, {}, {"bytes": 0}) else 26_514
        assert sizes["prefetch_bytes"] == expected, prefetch
    line = _line("chat", "S", 1, tools_bytes=1_000, prefetch_bytes=None,
                 components=(("SOUL.md", 10),))
    assert line["prefetch"] == {}, "the builder's own null-shaped case is covered above"


def test_p95_is_the_nearest_rank_95th_percentile():
    """Recomputable by hand, which is the reason it is not `statistics.quantiles`."""
    assert tl.p95([]) is None
    assert tl.p95([1.0]) == 1.0
    assert tl.p95([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]) == 10.0
    assert tl.p95([5.0, 1.0, 3.0]) == 5.0


# ── the residual ─────────────────────────────────────────────────────────────


def test_the_residual_is_signed_and_never_clamped_toward_zero(tmp_path):
    """Item step 5: a negative residual is a double count, published as a finding.

    Persisted `input_tokens` is forced to 4x the priced total, so the honest
    residual is about -0.75 and every turn is negative. The assertion is that the
    recorder REPORTS that — a mean below zero and `negative_turns` equal to the turn
    count — instead of taking an absolute value or renormalising to make the gap
    disappear.
    """
    _, store, session_root = _fixture(tmp_path, input_tokens=240_000)
    out = tmp_path / "series" / "token-ledger.jsonl"

    _, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                       post=FakeTokenizer())

    res = row["residual"]
    assert res["mean"] < 0, res
    assert res["negative_turns"] == row["turns"], res
    assert res["over_10pct_turns"] == row["turns"]
    assert "double counted" in res["reading"]


def test_a_residual_above_the_publish_fraction_is_counted_not_hidden(tmp_path):
    """The other direction: priced total well above the persisted count."""
    _, store, session_root = _fixture(tmp_path, input_tokens=10_000)
    out = tmp_path / "series" / "token-ledger.jsonl"

    _, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                       post=FakeTokenizer())

    res = row["residual"]
    assert res["mean"] > 0
    assert res["publish_fraction"] == tl.RESIDUAL_PUBLISH_FRACTION
    assert res["over_10pct_turns"] == row["turns"]


# ── the store contract its other readers depend on ───────────────────────────


def test_the_store_is_streamed_and_the_shared_reader_contract_is_untouched():
    """Three readers already open this store; this script may not change their one.

    `read_manifest()` (`app/component_manifest.py:1272`) is what
    `eval/step_replay_fidelity.py:179` and
    `scripts/maintenance/components_unrecorded_tally.py:71` go through, so the first
    assertion is that this file never imports or calls it. The rest is the volume
    bound: 114 MB across the retained day files on 2026-12-06, so the store is
    streamed line by line and `read_text()` on it would be the failure.
    """
    assert "read_manifest" not in CODE
    assert ".read_text(" not in CODE.split("path.read_text(")[0], \
        "the store itself is streamed; only a session JSON is read whole"
    assert "store.read_text" not in CODE and "day.read_text" not in CODE
    assert "subprocess" not in CODE and "sqlite3" not in CODE, \
        "read-only over files: no database and no shell out to a reader"


def test_an_undated_file_and_a_malformed_line_are_skipped_like_the_other_readers(tmp_path):
    """`POLICY.md` survives, an undated `.ndjson` is not this store's file, and a
    line that is not JSON is skipped — the three things `read_manifest()` also does,
    so the readers agree on what a line is."""
    store = tmp_path / "store"
    lines = [_line("chat", "S", 1)]
    _write_store(store, lines)

    read = tl.iter_lines(tl.day_files(store, 1))

    assert len(read) == 1, [l.get("request_id") for l in read]
    assert read[0]["session_id"] == "S"
    assert not (store / "manifests" / "NOT-A-DAY-FILE.ndjson").name in [
        p.name for p in tl.day_files(store, 30)]
    assert tl._day_key("POLICY.md") is None
    assert tl._day_key("2026-12-06.ndjson") == "2026-12-06"


def test_day_files_are_newest_first_and_bounded_by_days(tmp_path):
    """`--days 1` must mean today's file, chosen by the NAME's date."""
    store = tmp_path / "store"
    manifests = store / "manifests"
    manifests.mkdir(parents=True)
    for date in ("2026-12-04", "2026-12-06", "2026-12-05"):
        (manifests / f"{date}.ndjson").write_text("", encoding="utf-8")

    names = [p.name for p in tl.day_files(store, 2)]

    assert names == ["2026-12-06.ndjson", "2026-12-05.ndjson"], names


# ── what this instrument deliberately does not say ───────────────────────────


def test_the_row_refuses_to_price_tokens_in_dollars(tmp_path):
    """`app/cost_outlier.py:10`: `cost_usd` is 0.0 on every usage row.

    A dollar figure here would be a number from a column that is always zero, which
    is worse than no number.
    """
    _, store, session_root = _fixture(tmp_path)
    out = tmp_path / "series" / "token-ledger.jsonl"

    _, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                       post=FakeTokenizer())

    assert row["money"] is None
    assert "cost_usd" in row["money_note"]
    assert not any("usd" in dotted or "dollar" in dotted.lower()
                   for dotted, _ in _walk_numbers(row))
    assert "cost_usd" in row["money_note"]


def test_the_row_does_not_quote_the_qmd_embedding_cache_as_a_prefill_price():
    """`workers/sources/automod_regression.py:242-243` is the qmd daemon's query
    embedding cache, stated so in that file's own comment. It is not a vLLM prefill
    price and a context-cost artifact that quoted it would be comparing an
    embedding lookup to a forward pass."""
    assert "20-34" not in CODE and "34x" not in CODE.lower()
    assert "automod_regression" not in CODE


def test_the_recorder_opens_no_database_and_no_store_writes():
    """Read-only is the item's first sentence, so it is pinned mechanically.

    `app.component_manifest` is imported for `store_root` (where to read) and
    `canonical_json` (the writer's own byte unit, so the calibration's bytes and the
    store's bytes are the same measure). Nothing from it that writes is in scope,
    and the session files are opened read-only.
    """
    for name in ("write_line", "record_request", "prune_store", "maybe_record",
                 "_tools_block"):
        assert name not in CODE, name
    assert "open(path" in SOURCE or "open(p" in SOURCE or ".open(" in SOURCE
    assert 'open(path, encoding="utf-8", errors="replace")' in SOURCE
    assert ".open(\"a\"" in SOURCE, "the only append is the series file itself"


def test_the_probe_arrays_are_measured_in_the_stores_byte_unit(tmp_path):
    """Same claim, run against the real recorder on a tmp store."""
    fake = FakeTokenizer()
    _, store, session_root = _fixture(tmp_path)
    out = tmp_path / "series" / "token-ledger.jsonl"

    _, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                       post=fake)

    probe = row["token_route"]["fixture_probe"]
    for leg in ("minimal", "padded"):
        posted = next(p["payload"]["tools"] for p in fake.payloads
                      if "tools" in p["payload"]
                      and p["payload"]["tools"][0]["function"]["description"]
                      == probe[f"{leg}_tools_array"][0]["function"]["description"])
        assert probe[f"{leg}_tools_array_bytes"] == len(
            tl.canonical_json(posted).encode("utf-8"))
    assert probe["padded_tools_array_bytes"] > probe["minimal_tools_array_bytes"]
    assert probe["schema_tokens_per_byte"] > 0


def test_the_store_is_never_dialed_for_a_token_count(tmp_path):
    """The seam, from the other side: nothing reaches the network in a test.

    `BASE` is a port nothing listens on, so if any code path built its own client
    instead of using the injected poster, these tests would fail with a connection
    error rather than pass on a fake.
    """
    _, store, session_root = _fixture(tmp_path)
    out = tmp_path / "series" / "token-ledger.jsonl"
    code, row = tl.record(store=store, days=1, out=out, session_root=session_root,
                          post=FakeTokenizer())
    assert code == 0
    assert row["base_url"] == BASE

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--store", str(store), "--days", "1",
         "--session-root", str(session_root), "--out", str(tmp_path / "cli.jsonl"),
         "--limit", "3"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=180)
    assert result.returncode != 0, (
        "a 3-request window must be refused, and the CLI must not reach for a "
        f"live engine to price it: {result.stdout[-400:]} {result.stderr[-400:]}")
