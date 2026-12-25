"""
Kiem thu kha nang recover cua run_benchmark.py khi JSONL bi cat nua chung (crash/dong PowerShell).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

EXP_DIR = Path(__file__).resolve().parents[3] / "experiments"
if str(EXP_DIR) not in sys.path:
    sys.path.insert(0, str(EXP_DIR))


def test_t9_jsonl_crash_recovery_strips_truncated_line(tmp_path: Path):
    from run_benchmark import _recover_jsonl_and_get_completed

    jsonl = tmp_path / "main_matrix.jsonl"
    valid_1 = json.dumps({"manifest_key": "k1", "result": {"Z": 1.0}})
    valid_2 = json.dumps({"manifest_key": "k2", "result": {"Z": 2.0}})
    truncated = '{"manifest_key": "k3", "result": {"Z": '  # bi cat dot ngot, khong co \n

    jsonl.write_text(f"{valid_1}\n{valid_2}\n{truncated}", encoding="utf-8")

    completed = _recover_jsonl_and_get_completed(jsonl)
    assert completed == {"k1", "k2"}

    cleaned = jsonl.read_text(encoding="utf-8")
    assert cleaned.endswith("\n")
    lines = cleaned.splitlines()
    assert len(lines) == 2
    assert [json.loads(l)["manifest_key"] for l in lines] == ["k1", "k2"]
