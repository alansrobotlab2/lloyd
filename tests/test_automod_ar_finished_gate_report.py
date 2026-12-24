"""A finished gate's report says first that nothing is running.

Finding 12 of the 2026-12-23 review: session `20261218_135952_autocode_420d`
got "FAILED at static" 23 s after gating, treated the gate as still running and
spent 27 minutes in Bash `sleep` loops; a repeated `automod_gate_wait` returned
the same report with `gate_finished` as its last key.
"""

from __future__ import annotations

import json
import os
import time

import agent_mcp.automod as T
from scripts.automod import state as S


def test_a_repeated_wait_on_a_finished_gate_leads_with_running_false(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path / "rounds")
    d = S.ROUNDS_DIR / "SM_20261218_140000"
    d.mkdir(parents=True)
    path = d / "gate.json"
    path.write_text(json.dumps({"round_id": "SM_20261218_140000", "ok": False, "head": "h",
                                "rungs": [{"name": "static", "ok": False,
                                           "detail": "new pyflakes: unused import"}]}),
                    encoding="utf-8")
    at = time.time() - 1620
    os.utime(path, (at, at))
    for _ in range(2):
        out = T._gate_wait("SM_20261218_140000", wait_seconds=0)
        assert list(out)[:2] == ["running", "finished_s_ago"], list(out)[:4]
        assert out["running"] is False and 1600 <= out["finished_s_ago"] <= 1700
        assert out["verdict"] == "FAILED at static"
