"""The secondary reader reads its answer defensively (2026-12-24, finding 11).

`secondary_grader_fn` `json.loads`-ed the whole answer, and the slot's occupant does
not enforce `response_format` on a plain answer, so a fenced or prefixed answer came
back `ok: False`, which every confirm path reads as "upheld". The transport and the
serving probe are injected here; nothing reaches an endpoint.
"""
from __future__ import annotations

import json

import pytest

from scripts.automod import secondary_reader as SR

SCHEMA = {"type": "object", "required": ["vote", "reason"],
          "properties": {"vote": {"type": "string"}, "reason": {"type": "string"}}}
VOTE = {"vote": "retire", "reason": "the clause is met by the second node"}


@pytest.fixture(autouse=True)
def _no_audit_file(tmp_path, monkeypatch):
    monkeypatch.setattr(SR, "log_path", lambda: tmp_path / "secondary-reader.jsonl")


@pytest.mark.parametrize("content", [
    json.dumps(VOTE),
    "```json\n" + json.dumps(VOTE) + "\n```",
    "Here is my vote:\n" + json.dumps(VOTE) + "\nThat is all.",
    "<think>weighing {it}</think>" + json.dumps(VOTE),
    json.dumps({"note": "draft"}) + " then " + json.dumps(VOTE),
])
def test_an_answer_with_a_json_object_in_it_is_read(content):
    got = SR.secondary_grader_fn(
        prompt="p", final_schema=SCHEMA, slot={"base_url": "http://test.invalid"},
        check_serving=lambda slot: (True, "secondary-x"),
        post=lambda url, body, timeout: {"choices": [{"message": {"content": content}}]})
    assert got["ok"] is True and got["structured"] == VOTE


def test_an_answer_with_no_object_still_fails_closed():
    got = SR.secondary_grader_fn(
        prompt="p", final_schema=SCHEMA, slot={"base_url": "http://test.invalid"},
        check_serving=lambda slot: (True, "secondary-x"),
        post=lambda url, body, timeout: {"choices": [{"message": {"content": "I uphold it."}}]})
    assert got["ok"] is False and got["structured"] is None


def test_parse_answer_prefers_the_object_the_schema_describes():
    assert SR.parse_answer('{"a": 1} {"vote": "x", "reason": "y"}', SCHEMA) == {
        "vote": "x", "reason": "y"}
    assert SR.parse_answer('{"a": 1}', SCHEMA) == {"a": 1}
    assert SR.parse_answer("", SCHEMA) is None and SR.parse_answer("{broken", None) is None
