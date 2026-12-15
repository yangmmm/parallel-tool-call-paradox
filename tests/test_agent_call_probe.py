#!/usr/bin/env python3
"""Unit and CLI integration tests for standalone `agent_call_probe.py`."""
from __future__ import annotations

import io
import json
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent_call_probe as acp  # noqa: E402


class TestAgentCallProbe(unittest.TestCase):
    def test_minimal_4field_csv_and_3gates(self) -> None:
        csv_text = "\n".join([
            "task_id,variant,passed,t_e2e_s",
            "t1,base,1,100.0",
            "t1,cand,1,70.0",
            "t2,base,1,120.0",
            "t2,cand,1,85.0",
            "t3,base,0,90.0",
            "t3,cand,1,80.0",
        ])
        with tempfile.TemporaryDirectory() as td:
            fp = pathlib.Path(td) / "mini.csv"
            fp.write_text(csv_text, encoding="utf-8")
            recs = acp.load_records([fp])
            self.assertEqual(len(recs), 6)
            b, c, paired = acp.pair_records(recs, "base", "cand")
            self.assertEqual((b, c), ("base", "cand"))
            dec = acp.decide_probe(paired["default"])
            self.assertEqual(dec["decision"], "ADOPT")
            self.assertTrue(dec["gates"]["gate1_latency"]["passed"])
            self.assertTrue(dec["gates"]["gate2_quality"]["passed"])
            self.assertTrue(dec["gates"]["gate3_tool_inflation"]["passed"])

    def test_gate2_quality_drop_and_gate3_tool_inflation(self) -> None:
        rows = [
            {"task_id": "1", "variant": "step", "passed": True, "t_e2e_s": 50.0, "tool_calls": 10},
            {"task_id": "1", "variant": "batch", "passed": True, "t_e2e_s": 30.0, "tool_calls": 16},
            {"task_id": "2", "variant": "step", "passed": True, "t_e2e_s": 60.0, "tool_calls": 10},
            {"task_id": "2", "variant": "batch", "passed": True, "t_e2e_s": 40.0, "tool_calls": 15},
            {"task_id": "3", "variant": "step", "passed": True, "t_e2e_s": 55.0, "tool_calls": 10},
            {"task_id": "3", "variant": "batch", "passed": True, "t_e2e_s": 35.0, "tool_calls": 14},
        ]
        with tempfile.TemporaryDirectory() as td:
            fp = pathlib.Path(td) / "tools.jsonl"
            fp.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
            _, _, paired = acp.pair_records(acp.load_records([fp]), "step", "batch")
            # Tool ratio = 45/30 = 1.50x > 1.30x -> Gate 3 rejects despite speedup
            dec_guarded = acp.decide_probe(paired["default"], max_tool_ratio=1.30)
            self.assertEqual(dec_guarded["decision"], "KEEP_BASELINE")
            self.assertFalse(dec_guarded["gates"]["gate3_tool_inflation"]["passed"])

            # Disabling Gate 3 adopts
            dec_unguarded = acp.decide_probe(paired["default"], max_tool_ratio=0.0)
            self.assertEqual(dec_unguarded["decision"], "ADOPT")

            # Quality drop -> Gate 2 rejects
            paired["default"][0].cand.passed = False
            dec_qdrop = acp.decide_probe(paired["default"], max_tool_ratio=0.0)
            self.assertEqual(dec_qdrop["decision"], "KEEP_BASELINE")
            self.assertFalse(dec_qdrop["gates"]["gate2_quality"]["passed"])

    def test_cli_json_on_bundled_examples(self) -> None:
        all16 = ROOT / "examples" / "all16_step_vs_batch.jsonl"
        fmt_ab = ROOT / "examples" / "format_ablation_batched.jsonl"
        self.assertTrue(all16.exists())
        self.assertTrue(fmt_ab.exists())

        # 1. Validate 4-bucket closure on all 695 records (347 matched pairs)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = acp.main(["validate", str(all16), "--json"])
        self.assertEqual(rc, 0)
        v = json.loads(buf.getvalue())
        self.assertEqual(v["total_valid_records"], 695)
        self.assertEqual(v["groups"], 16)
        self.assertEqual(v["matched_pairs"], 347)
        self.assertLess(v["max_4bucket_closure_err_s"], 0.01)

        # 2. Simulate k=3,5 on all 16 groups
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = acp.main(["simulate", str(all16), "--k", "3,5", "--draws", "200", "--json"])
        self.assertEqual(rc2, 0)
        sim = json.loads(buf2.getvalue())["simulation"]
        self.assertEqual(len(sim), 2)
        self.assertEqual(sim[0]["eligible_groups"], 16)
        self.assertGreater(sim[0]["calibrated_pass_pct"], sim[0]["always_base_pass_pct"])

        # 3. Format ablation: raw vs compact -> KEEP_BASELINE (quality drop 9->5)
        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            acp.main(["decide", str(fmt_ab), "--baseline", "raw", "--candidate", "compact", "--json"])
        dec_compact = next(iter(json.loads(buf3.getvalue())["decisions"].values()))
        self.assertEqual(dec_compact["decision"], "KEEP_BASELINE")
        self.assertFalse(dec_compact["gates"]["gate2_quality"]["passed"])


if __name__ == "__main__":
    unittest.main()
