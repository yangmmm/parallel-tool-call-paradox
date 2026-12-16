"""Regression tests for profiling and independent log comparisons."""
import io
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent_call_probe as acp


class TestRequestLogs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)

    def log(self, name, contents):
        path = self.root / name
        path.write_text(contents, encoding="utf-8")
        return path

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = acp.main(list(map(str, args)))
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("ADOPT", out.getvalue())
        self.assertNotIn("KEEP_BASELINE", out.getvalue())
        return out.getvalue()

    def test_minimal_profile_percentiles_and_strict_tail(self):
        path = self.log("one.csv", "\ufefft_e2e_s\n0\n10\n20\n30\n")
        report = json.loads(self.cli("profile", path, "--tail-s", 20, "--json"))
        stats = report["overall"]
        self.assertEqual(stats["n"], 4)
        self.assertEqual(stats["mean_s"], 15)
        self.assertEqual(stats["p50_s"], 15)
        self.assertEqual(stats["p90_s"], 27)
        self.assertAlmostEqual(stats["p99_s"], 29.7)
        self.assertEqual((stats["tail_n"], stats["tail_pct"]), (1, 25))
        self.assertIsNone(stats["pass_pct"])
        self.assertNotIn("t_think_s_mean", stats)
        self.assertIn("P99", self.cli("profile", path))

    def test_partial_coverage_and_repeated_task_ids(self):
        path = self.log("runs.csv", (
            "id,strategy,latency_s,pass,t_think_s,t_action_s,t_tool_s,t_retry_s,tool_calls,llm_calls,infra_failed\n"
            "x,a,10,1,3,4,2,1,1,3,0\nx,a,20,0,9,5,6,0,2,4,0\nx,a,30,,,,,,3,,0\n"
            "x,a,40,,,,,,,,1\n"
        ))
        stats = acp.profile(path, variant="a")["overall"]
        self.assertEqual(stats["n"], 3)
        self.assertEqual(stats["labeled_n"], 2)
        self.assertEqual(stats["pass_pct"], 50)
        self.assertEqual(stats["t_think_s_n"], 2)
        self.assertEqual(stats["t_think_s_mean"], 6)
        self.assertEqual(stats["t_think_s_share_pct"], 40)
        self.assertEqual(stats["t_non_think_s_mean"], 4.5)
        self.assertEqual(stats["t_tool_s_mean"], 4)
        self.assertEqual(stats["t_retry_s_mean"], 0.5)
        self.assertEqual(stats["llm_calls_mean"], 3.5)
        self.assertEqual(stats["tool_calls_mean"], 2)
        self.assertAlmostEqual(stats["tool_latency_r"], 1)

    def test_singleton_zeros_constant_correlation_and_missing_steps(self):
        path = self.log("runs.jsonl", (
            '{"t_agent_e2e_s":0,"group":"A","t_tool_s":0,"tool_calls":1,"step_logs":[{}]}\n'
            '{"t_agent_e2e_s":3,"group":"B","tool_calls":1,"step_logs":[{"t_think_s":2}],"t_llm_s":3}\n'
        ))
        report = acp.profile(path)
        self.assertIsNone(report["overall"]["tool_latency_r"])
        self.assertEqual(report["overall"]["t_think_s_n"], 1)
        a = report["groups"]["A"]
        self.assertEqual((a["p50_s"], a["p90_s"], a["p99_s"]), (0, 0, 0))
        self.assertIsNone(a["t_tool_s_share_pct"])
        self.assertEqual(acp.profile(path, group="B")["overall"]["t_non_think_s_mean"], 1)

    def test_two_files_mix_formats_no_ids_unequal_sizes(self):
        a = self.log("a.csv", "t_e2e_s,t_tool_s,passed\n0,0,1\n")
        b = self.log("b.jsonl", (
            '{"t_e2e_s":10,"t_tool_s":2,"passed":false}\n'
            '{"t_e2e_s":20,"t_tool_s":4,"passed":true}\n{"infra_failed":true}\n'
        ))
        report = json.loads(self.cli("compare", a, b, "--tail-s", 10, "--json"))
        self.assertIn("causation", report["note"])
        stats = report["overall"]
        self.assertEqual((stats["baseline"]["n"], stats["candidate"]["n"]), (1, 2))
        delta = stats["delta"]
        self.assertEqual(delta["mean_s"], 15)
        self.assertIsNone(delta["mean_s_change_pct"])
        self.assertEqual(delta["tail_pp"], 50)
        self.assertEqual(delta["pass_pp"], -50)
        self.assertEqual(delta["t_tool_s_mean"], 3)
        self.assertNotIn("t_tool_s_share_pp", delta)
        self.assertEqual(len(stats["warnings"]), 3)
        self.assertIn("[WARN]", self.cli("compare", a, b))

    def test_single_file_unpaired_groups_and_direction(self):
        path = self.log("mixed.csv", (
            "task_id,mode,group,latency_s,t_tool_s\n"
            "1,after,common,20,8\n2,before,common,10,2\n"
            "3,before,old,8,4\n4,after,new,11,5\n"
        ))
        report = acp.compare(path)
        self.assertEqual((report["baseline"], report["candidate"]), ("before", "after"))
        groups = report["groups"]
        self.assertEqual(groups["common"]["delta"]["t_tool_s_share_pp"], 20)
        self.assertIsNone(groups["old"]["candidate"])
        self.assertEqual(groups["new"]["delta"], {})
        self.assertTrue(groups["new"]["warnings"])
        self.assertEqual(report["overall"]["baseline"]["n"], 2)
        rev = json.loads(self.cli("compare", path, "--group", "common", "--baseline", "after",
                                  "--candidate", "before", "--json"))
        self.assertEqual(rev["overall"]["delta"]["p50_s_change_pct"], -50)

    def test_identical_latency_different_counts_no_roundoff_warning(self):
        a = self.log("a.csv", "t_e2e_s\n0.1\n0.1\n")
        b = self.log("b.csv", "t_e2e_s\n0.1\n0.1\n0.1\n")
        stats = acp.compare(a, b)["overall"]
        self.assertEqual(stats["delta"]["mean_s"], 0)
        self.assertEqual(stats["warnings"], [])

    def test_variant_selection_and_paired_compatibility(self):
        path = self.log("log.csv", (
            "task_id,variant,passed,t_e2e_s\n1,batched,1,3\n1,step_by_step,0,5\n"
            "1,step_by_step,1,7\n2,step_by_step,1,9\n"
        ))
        report = acp.compare(path)
        self.assertEqual(report["baseline"], "step_by_step")
        self.assertEqual(report["overall"]["baseline"]["n"], 3)
        paired = acp.load_records([path])
        self.assertEqual(len(paired), 3)
        _, _, groups = acp.pair_records(paired)
        self.assertEqual(len(groups["default"]), 1)
        self.assertEqual(groups["default"][0].base.t_e2e_s, 7)
        with self.assertRaisesRegex(ValueError, "task_id"):
            acp.normalize_row({"t_e2e_s": 5})
        with self.assertRaisesRegex(ValueError, "passed"):
            acp.normalize_row({"task_id": 1, "variant": "a", "t_e2e_s": 5})

    def test_missing_ambiguous_and_invalid_input(self):
        mixed = self.log("mixed.csv", "variant,t_e2e_s\na,1\nb,2\nc,3\n")
        self.assertEqual(acp.compare(mixed, baseline="a", candidate="c")["overall"]["delta"]["mean_s"], 2)
        for opts in ({}, {"baseline": "a", "candidate": "a"}, {"baseline": "a", "candidate": "x"}):
            with self.assertRaisesRegex(ValueError, "distinct variants"):
                acp.compare(mixed, **opts)
        with self.assertRaisesRegex(ValueError, "requires variant"):
            acp.compare(self.log("one.csv", "t_e2e_s\n1\n"))
        with self.assertRaisesRegex(ValueError, "no usable"):
            acp.profile(mixed, group="absent")
        with self.assertRaisesRegex(ValueError, "tail_s"):
            acp.profile(mixed, tail_s=-1)
        for content in ("", "{}", "[]", "{", '{"t_e2e_s":-1}', '{"t_e2e_s":"NaN"}',
                        '{"t_e2e_s":1,"tool_calls":1.5}', '{"t_e2e_s":1,"t_tool_s":"Inf"}',
                        '{"infra_failed":true}'):
            with self.subTest(content=content), self.assertRaises(ValueError):
                acp.profile(self.log("bad.jsonl", content))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = acp.main(["profile", str(self.log("bad.csv", "t_e2e_s\n-5\n")), "--json"])
        self.assertNotEqual(code, 0)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("bad.csv:2", err.getvalue())

    def test_standalone_cli_with_only_standard_library(self):
        script = shutil.copy(ROOT / "agent_call_probe.py", self.root)
        before, after = [str(ROOT / "examples" / name) for name in ("before.csv", "after.csv")]
        for args in (["profile", after], ["compare", before, after]):
            result = subprocess.run([sys.executable, "-I", "-S", script, *args, "--json"],
                                    cwd=self.root, check=True, capture_output=True, text=True)
            stats = json.loads(result.stdout)["overall"]
            if args[0] == "profile":
                self.assertEqual(stats["tail_n"], 1)
            else:
                self.assertEqual(stats["delta"]["p50_s"], -10)
                self.assertAlmostEqual(stats["delta"]["p90_s"], 15.6)


if __name__ == "__main__":
    unittest.main()
