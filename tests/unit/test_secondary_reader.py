"""The different-model second reader (`scripts/automod/secondary_reader.py`)."""

from __future__ import annotations

import json

import pytest

from scripts.automod import secondary_reader as SR

SLOT = {"base_url": "http://127.0.0.1:1", "expect_model": "Qwen4-35B-A3B"}
SCHEMA = {"type": "object", "title": "automod_review_confirm",
          "properties": {"retire": {"type": "boolean"}, "reason": {"type": "string"}},
          "required": ["retire", "reason"]}


@pytest.fixture(autouse=True)
def _log(tmp_path, monkeypatch):
    monkeypatch.setattr(SR, "log_path", lambda: tmp_path / "sr.jsonl")
    return tmp_path / "sr.jsonl"


def _answer(content):
    return lambda url, body, timeout: {"choices": [{"message": {"content": content}}]}


def test_a_vote_is_parsed_and_logged(_log):
    seen = {}

    def post(url, body, timeout):
        seen.update(url=url, body=body)
        return _answer('{"retire": true, "reason": "the cited path exists"}')(url, body, timeout)
    res = SR.secondary_grader_fn(prompt="p", final_schema=SCHEMA, final_schema_prompt="json",
                                 post=post, slot=SLOT,
                                 check_serving=lambda s: (True, "Qwen4-35B-A3B-W4A16"))
    assert res["ok"] and res["structured"] == {"retire": True, "reason": "the cited path exists"}
    assert seen["url"].endswith("/v1/chat/completions")
    assert seen["body"]["model"] == "secondary"
    assert seen["body"]["response_format"]["json_schema"]["schema"] is SCHEMA
    row = json.loads(_log.read_text().splitlines()[-1])
    assert row["ok"] and row["model"] == "Qwen4-35B-A3B-W4A16"


def test_not_serving_the_expected_model_is_not_ok_and_never_posts():
    def post(*a, **k):
        raise AssertionError("must not post")
    res = SR.secondary_grader_fn(prompt="p", final_schema=SCHEMA, post=post, slot=SLOT,
                                 check_serving=lambda s: (False, "secondary serves ['x']"))
    assert res["ok"] is False and "serves" in res["error"]


def test_garbage_is_not_a_vote():
    res = SR.secondary_grader_fn(prompt="p", final_schema=SCHEMA, post=_answer("nope"),
                                 slot=SLOT, check_serving=lambda s: (True, "Qwen4"))
    assert res["ok"] is False and res["structured"] is None


def test_it_plugs_into_the_confirm_reader():
    from scripts.automod import review as RV
    read = RV.confirm_reader(round_id="r", item_id=1,
                             clauses=["1. `review_tools replay-confirm --engine secondary` prints the agreement table."],
                             diff="d",
                             run_grader_fn=lambda **kw: SR.secondary_grader_fn(
                                 **kw, post=_answer('{"retire": false, "reason": "stands"}'),
                                 slot=SLOT, check_serving=lambda s: (True, "Qwen4")))
    assert read("entry") == {"retire": False, "reason": "stands", "session_id": ""}


def test_serving_checks_expect_model(monkeypatch):
    ok, why = SR.serving({"base_url": "", "expect_model": "x"})
    assert not ok and "unset" in why


@pytest.mark.parametrize("raw,expected", [(None, "grader"), ("secondary", "secondary"),
                                          ("SECONDARY", "secondary"), ("djev", "grader")])
def test_confirm_engine(monkeypatch, raw, expected):
    from app import config
    monkeypatch.setitem(config.CONFIG, "automod",
                        {**(config.CONFIG.get("automod") or {}), "review": {"confirm_engine": raw}})
    assert SR.confirm_engine() == expected
    assert (SR.confirm_engine_fn() is SR.secondary_grader_fn) == (expected == "secondary")


def test_the_engine_key_sits_outside_the_fence_like_confirm_itself():
    # `automod.review` is deliberately unfenced (test_automod_doc_claims pins it):
    # the loop may land its own confirm settings, and the engine is one of them.
    from scripts.automod import spec
    assert not any(k.startswith("automod.review") for k in spec.CONFIG_DENIED_KEYS)


def test_agreement_table():
    import importlib.util
    from pathlib import Path
    p = Path(__file__).resolve().parents[2] / "eval" / "second_reader_agreement.py"
    spec_ = importlib.util.spec_from_file_location("sra", p)
    m = importlib.util.module_from_spec(spec_)
    spec_.loader.exec_module(m)
    rec = {("a", 1): "overturned", ("b", 1): "upheld", ("c", 2): "upheld"}
    rows = [{"round_id": "a", "attempt": 1, "outcome": "overturned"},
            {"round_id": "b", "attempt": 1, "outcome": "overturned"},
            {"round_id": "c", "attempt": 2, "outcome": "upheld"},
            {"round_id": "d", "attempt": 1, "outcome": "upheld"}]
    r = m.agreement(rows, rec)
    assert r["n"] == 3 and r["agree"] == 2 and r["both_overturned"] == 1
    assert r["secondary_overturned"] == 2 and r["same_model_overturned"] == 1
