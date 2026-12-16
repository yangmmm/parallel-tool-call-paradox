#!/usr/bin/env python3
"""agent_call_probe.py — Latency profiling, unpaired comparison and paired evaluation for reasoning agents.

Zero third-party dependencies (Python 3.9+ standard library only). Copy this single file into any
agent repository to evaluate "Baseline Strategy A vs. Candidate Strategy B" (e.g., serial ReAct vs.
parallel batching, raw vs. compact tool outputs, high vs. low thinking budget, Model A vs. Model B).

Profile a log with just t_e2e_s. Compare two logs in file order or use variant in a single log.
The paired commands (validate, ledger, decide, simulate) require all four fields per run:
  - task_id   : Unique task identifier within a group (str or int)
  - variant   : Strategy name, e.g. "step_by_step" vs "batched" (str)
  - passed    : Deterministic task success flag (bool or 0/1)
  - t_e2e_s   : End-to-end latency in seconds (float)

Optional Diagnostic Fields (automatically unlock 4-bucket accounting & root-cause guards):
  - group              : Workload / model group name (default: "default")
  - t_think_s          : Cumulative thinking duration in seconds
  - t_non_think_s      : Non-thinking LLM time (TTFT + output/tool emission; aliases: t_action_s)
  - t_tool_s           : Tool execution wall-clock time in seconds
  - t_retry_s          : Repair / truncation retry duration in seconds
  - llm_calls          : Number of LLM invocations
  - tool_calls         : Number of tool invocations (enables Gate 3 blind-querying guard)
  - reasoning_tokens   : Billed/logged reasoning token count
  - completion_tokens  : Total completion token count (enables tok/s gateway-jitter check)
  - first_shot_pass    : Zero-repair first-attempt pass flag (bool or 0/1)

Three-Gate Probe Decision Rule (intuitive, zero tuning):
  ADOPT candidate strategy iff on the paired probe tasks:
    Gate 1 (Latency) : median(t_e2e_candidate - t_e2e_baseline) < -min_speedup_s  (default: 0.0s)
    Gate 2 (Quality) : candidate_passes >= baseline_passes
    Gate 3 (Tools)   : mean_candidate_tools / mean_baseline_tools <= max_tool_ratio (default: 1.30;
                       skipped if tool_calls is absent or --max-tool-ratio <= 0)
  Otherwise -> KEEP_BASELINE.

CLI Subcommands:
  python3 agent_call_probe.py profile production.csv --tail-s 60
  python3 agent_call_probe.py compare before.csv after.csv
  python3 agent_call_probe.py validate examples/all22_step_vs_batch.jsonl
  python3 agent_call_probe.py ledger   examples/all22_step_vs_batch.jsonl --baseline step_by_step --candidate batched
  python3 agent_call_probe.py decide   examples/minimal_5probes.csv --baseline step_by_step --candidate batched
  python3 agent_call_probe.py simulate examples/all22_step_vs_batch.jsonl --k 3,5,8 --max-tool-ratio 0 --preserve-order
"""
from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import math
import pathlib
import random
import statistics
import sys
from typing import Any, Iterable


@dataclasses.dataclass
class RunRecord:
    group: str
    task_id: str
    variant: str
    passed: bool
    t_e2e_s: float
    t_think_s: float | None = None
    t_non_think_s: float | None = None
    t_tool_s: float | None = None
    t_retry_s: float | None = None
    llm_calls: int | None = None
    tool_calls: int | None = None
    reasoning_tokens: int | None = None
    completion_tokens: int | None = None
    first_shot_pass: bool | None = None

    @property
    def has_four_buckets(self) -> bool:
        return all(
            v is not None
            for v in (self.t_think_s, self.t_non_think_s, self.t_tool_s, self.t_retry_s)
        )

    @property
    def closure_error_s(self) -> float | None:
        if not self.has_four_buckets:
            return None
        b4 = (
            float(self.t_think_s or 0.0)
            + float(self.t_non_think_s or 0.0)
            + float(self.t_tool_s or 0.0)
            + float(self.t_retry_s or 0.0)
        )
        return self.t_e2e_s - b4

    @property
    def tok_per_s(self) -> float | None:
        if self.completion_tokens is None or self.completion_tokens <= 50:
            return None
        if self.t_think_s is not None and self.t_non_think_s is not None:
            gen_s = self.t_think_s + self.t_non_think_s
        else:
            gen_s = self.t_e2e_s - float(self.t_tool_s or 0.0)
        if gen_s <= 0.5:
            return None
        return self.completion_tokens / gen_s


@dataclasses.dataclass
class PairedTask:
    group: str
    task_id: str
    base: RunRecord
    cand: RunRecord

    @property
    def d_e2e_s(self) -> float:
        return self.cand.t_e2e_s - self.base.t_e2e_s

    @property
    def d_think_s(self) -> float | None:
        if self.base.t_think_s is None or self.cand.t_think_s is None:
            return None
        return self.cand.t_think_s - self.base.t_think_s

    @property
    def d_non_think_total_s(self) -> float | None:
        if self.base.t_think_s is None or self.cand.t_think_s is None:
            return None
        return (self.cand.t_e2e_s - self.cand.t_think_s) - (self.base.t_e2e_s - self.base.t_think_s)

    @property
    def degraded(self) -> bool:
        return (self.d_e2e_s > 0.0) or (self.base.passed and not self.cand.passed)


def _parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(int(val))
    s = str(val).strip().lower()
    if s in ("true", "1", "yes", "y", "pass", "passed"):
        return True
    if s in ("false", "0", "no", "n", "fail", "failed", ""):
        return False
    raise ValueError(f"Cannot parse boolean value: {val!r}")


def _opt_float(row: dict[str, Any], *keys: str) -> float | None:
    for k in keys:
        if k in row and row[k] not in (None, ""):
            return float(row[k])
    return None


def _opt_int(row: dict[str, Any], *keys: str) -> int | None:
    for k in keys:
        if k in row and row[k] not in (None, ""):
            return int(float(row[k]))
    return None


def _opt_bool(row: dict[str, Any], *keys: str) -> bool | None:
    for k in keys:
        if k in row and row[k] not in (None, ""):
            return _parse_bool(row[k])
    return None


def _variant(row: dict[str, Any]) -> str | None:
    for key in ("variant", "mode", "strategy"):
        if row.get(key) not in (None, ""):
            return str(row[key]).strip()
    return None


def _outcome_and_latency(row: dict[str, Any]) -> tuple[bool | None, float | None]:
    passed = _opt_bool(row, "passed", "pass", "verified_pass", "final_pass", "solved")
    return passed, _opt_float(row, "t_agent_e2e_s", "t_e2e_s", "latency_s")


def _llm_times(row: dict[str, Any], *, require_complete_steps: bool = False) -> tuple[float | None, float | None]:
    think = _opt_float(row, "t_think_s")
    steps = row.get("step_logs")
    if think is None and isinstance(steps, list) and steps:
        if not all(isinstance(x, dict) for x in steps):
            raise ValueError("step_logs must contain JSON objects")
        # Paired mode historically counts unrecorded steps as zero.
        if not require_complete_steps or all(x.get("t_think_s") not in (None, "") for x in steps):
            think = sum(float(x.get("t_think_s", 0.0) or 0.0) for x in steps)
    other = _opt_float(row, "t_non_think_s", "t_action_s")
    if other is None and think is not None:
        total = _opt_float(row, "t_llm_s")
        if total is not None:
            other = max(0.0, total - think)
    return think, other


def normalize_row(row: dict[str, Any], default_group: str = "default") -> RunRecord | None:
    """Convert a raw JSON/CSV dict into a RunRecord, skipping infra_failed rows."""
    if _opt_bool(row, "infra_failed"):
        return None

    tid = None
    for k in ("task_id", "task_idx", "instance_id", "id"):
        if k in row and row[k] not in (None, ""):
            tid = str(row[k])
            break
    if tid is None:
        raise ValueError(f"Missing required field `task_id` in row keys: {sorted(row.keys())}")

    variant = _variant(row)
    if variant is None:
        raise ValueError(f"Missing required field `variant` (or `mode`) for task_id={tid}")

    passed, t_e2e = _outcome_and_latency(row)
    if passed is None:
        raise ValueError(f"Missing required field `passed` for task_id={tid}")

    if t_e2e is None:
        raise ValueError(f"Missing required field `t_e2e_s` for task_id={tid}")

    grp = str(row.get("group") or default_group).strip() or default_group

    t_think, t_non_think = _llm_times(row)
    steps = row.get("step_logs")
    t_tool = _opt_float(row, "t_tool_s")
    t_retry = _opt_float(row, "t_retry_s")

    rtok = _opt_int(row, "reasoning_tokens")
    if (rtok is None or rtok == 0) and isinstance(steps, list) and steps:
        s_rtok = sum(int(x.get("reasoning_tokens", 0) or x.get("rtok", 0) or 0) for x in steps)
        if s_rtok > 0:
            rtok = s_rtok

    ctok = _opt_int(row, "completion_tokens")
    if (ctok is None or ctok == 0) and isinstance(steps, list) and steps:
        s_ctok = sum(int(x.get("completion_tokens", 0) or 0) for x in steps)
        if s_ctok > 0:
            ctok = s_ctok

    return RunRecord(
        group=grp,
        task_id=tid,
        variant=variant,
        passed=passed,
        t_e2e_s=t_e2e,
        t_think_s=t_think,
        t_non_think_s=t_non_think,
        t_tool_s=t_tool,
        t_retry_s=t_retry,
        llm_calls=_opt_int(row, "llm_calls"),
        tool_calls=_opt_int(row, "tool_calls"),
        reasoning_tokens=rtok,
        completion_tokens=ctok if (ctok is not None and ctok > 0) else None,
        first_shot_pass=_opt_bool(row, "first_shot_pass"),
    )


def _iter_rows(fp: pathlib.Path, input_format: str) -> Iterable[tuple[int, dict[str, Any]]]:
    fmt = input_format if input_format != "auto" else ("csv" if fp.suffix.lower() == ".csv" else "jsonl")
    with fp.open("r", encoding="utf-8-sig", newline="") as f:
        if fmt == "csv":
            reader = csv.DictReader(f)
            for row in reader:
                yield reader.line_num, row
        else:
            for line_no, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError as e:
                    raise ValueError(f"{fp}:{line_no}: invalid JSON ({e})") from e
                if not isinstance(raw, dict):
                    raise ValueError(f"{fp}:{line_no}: expected a JSON object")
                yield line_no, raw


def load_records(paths: Iterable[str | pathlib.Path], input_format: str = "auto") -> list[RunRecord]:
    """Load RunRecords from one or more JSONL or CSV files (latest non-failed entry wins on duplicate keys)."""
    dedup: dict[tuple[str, str, str], RunRecord] = {}
    path_list = [pathlib.Path(p) for p in paths]
    multi = len(path_list) > 1
    for fp in path_list:
        default_grp = fp.stem if multi else "default"
        for _, row in _iter_rows(fp, input_format):
            rec = normalize_row(row, default_group=default_grp)
            if rec is not None:
                dedup[(rec.group, rec.task_id, rec.variant)] = rec
    return list(dedup.values())


def pair_records(
    records: Iterable[RunRecord],
    baseline: str | None = None,
    candidate: str | None = None,
    *,
    preserve_order: bool = False,
) -> tuple[str, str, dict[str, list[PairedTask]]]:
    """Match by (group, task_id), optionally keeping the first-seen order of each key."""
    recs = list(records)
    variants = sorted({r.variant for r in recs})
    if baseline is None or candidate is None:
        if len(variants) != 2:
            raise ValueError(
                f"Found variants {variants}; please specify --baseline and --candidate explicitly."
            )
        if "step_by_step" in variants and "batched" in variants:
            baseline = baseline or "step_by_step"
            candidate = candidate or "batched"
        else:
            baseline = baseline or variants[0]
            candidate = candidate or variants[1]

    by_grp: dict[str, dict[str, dict[str, RunRecord]]] = {}
    for r in recs:
        if r.variant in (baseline, candidate):
            by_grp.setdefault(r.group, {}).setdefault(r.task_id, {})[r.variant] = r

    paired: dict[str, list[PairedTask]] = {}
    for grp in (by_grp if preserve_order else sorted(by_grp)):
        plist: list[PairedTask] = []
        for tid in (by_grp[grp] if preserve_order else sorted(by_grp[grp])):
            slot = by_grp[grp][tid]
            if baseline in slot and candidate in slot:
                plist.append(PairedTask(group=grp, task_id=tid, base=slot[baseline], cand=slot[candidate]))
        if plist:
            paired[grp] = plist

    if not paired:
        raise ValueError(f"No matched pairs found for baseline={baseline!r} vs candidate={candidate!r}.")
    return baseline, candidate, paired


def classify_regime(
    d_e2e_med: float,
    d_think_mean: float | None,
    d_rtok_mean: float | None,
    base_pass: int,
    cand_pass: int,
    n: int,
) -> str:
    """Assign intuitive physical regime label from net accounting."""
    if cand_pass == 0 and base_pass <= 1 and n >= 4:
        return "CAPABILITY_FLOOR"
    if cand_pass < base_pass and (base_pass - cand_pass) >= max(2, int(0.15 * n)):
        return "QUALITY_DROP"
    thk_up = (d_think_mean is not None and d_think_mean > 0.5) or (
        d_rtok_mean is not None and d_rtok_mean > 50
    )
    if d_e2e_med > 0.0:
        return "OVER_TRANSFER"
    if thk_up:
        return "PARTIAL_TRANSFER"
    return "WORK_ELIMINATION"


def compute_ledger(pairs: list[PairedTask]) -> dict[str, Any]:
    """Compute complete 4-bucket & quality summary for a list of PairedTasks."""
    n = len(pairs)
    b_pass = sum(1 for p in pairs if p.base.passed)
    c_pass = sum(1 for p in pairs if p.cand.passed)
    d_e2e = [p.d_e2e_s for p in pairs]
    deg = sum(1 for p in pairs if p.degraded)
    slow = sum(1 for d in d_e2e if d > 0.0)

    b_e2e_m = statistics.mean(p.base.t_e2e_s for p in pairs)
    c_e2e_m = statistics.mean(p.cand.t_e2e_s for p in pairs)
    d_e2e_m = c_e2e_m - b_e2e_m
    d_e2e_p50 = statistics.median(d_e2e)

    d_thks = [p.d_think_s for p in pairs if p.d_think_s is not None]
    d_nons = [p.d_non_think_total_s for p in pairs if p.d_non_think_total_s is not None]
    d_think_m = statistics.mean(d_thks) if len(d_thks) == n else None
    d_non_m = statistics.mean(d_nons) if len(d_nons) == n else None

    b_calls = [p.base.llm_calls for p in pairs if p.base.llm_calls is not None]
    c_calls = [p.cand.llm_calls for p in pairs if p.cand.llm_calls is not None]
    b_tools = [p.base.tool_calls for p in pairs if p.base.tool_calls is not None]
    c_tools = [p.cand.tool_calls for p in pairs if p.cand.tool_calls is not None]
    tool_ratio = None
    if len(b_tools) == n and len(c_tools) == n and sum(b_tools) > 0:
        tool_ratio = sum(c_tools) / sum(b_tools)

    b_rtok = [p.base.reasoning_tokens for p in pairs if p.base.reasoning_tokens is not None]
    c_rtok = [p.cand.reasoning_tokens for p in pairs if p.cand.reasoning_tokens is not None]
    has_rtok = len(b_rtok) == n and len(c_rtok) == n and (sum(b_rtok) > 0 or sum(c_rtok) > 0)
    d_rtok_m = (statistics.mean(c_rtok) - statistics.mean(b_rtok)) if has_rtok else None

    b_tps = [p.base.tok_per_s for p in pairs if p.base.tok_per_s is not None]
    c_tps = [p.cand.tok_per_s for p in pairs if p.cand.tok_per_s is not None]

    b_fs = [p.base.first_shot_pass for p in pairs if p.base.first_shot_pass is not None]
    c_fs = [p.cand.first_shot_pass for p in pairs if p.cand.first_shot_pass is not None]

    yy = [
        p
        for p in pairs
        if p.base.passed
        and p.cand.passed
        and (
            p.base.llm_calls is None
            or p.cand.llm_calls is None
            or p.cand.llm_calls < p.base.llm_calls
        )
    ]

    regime = classify_regime(d_e2e_p50, d_think_m, d_rtok_m, b_pass, c_pass, n)
    return {
        "n": n,
        "base_pass": b_pass,
        "cand_pass": c_pass,
        "base_first_shot": sum(1 for x in b_fs if x) if len(b_fs) == n else None,
        "cand_first_shot": sum(1 for x in c_fs if x) if len(c_fs) == n else None,
        "base_calls_mean": round(statistics.mean(b_calls), 2) if len(b_calls) == n else None,
        "cand_calls_mean": round(statistics.mean(c_calls), 2) if len(c_calls) == n else None,
        "base_tools_mean": round(statistics.mean(b_tools), 2) if len(b_tools) == n else None,
        "cand_tools_mean": round(statistics.mean(c_tools), 2) if len(c_tools) == n else None,
        "tool_ratio": round(tool_ratio, 3) if tool_ratio is not None else None,
        "base_e2e_mean_s": round(b_e2e_m, 2),
        "cand_e2e_mean_s": round(c_e2e_m, 2),
        "d_e2e_mean_s": round(d_e2e_m, 2),
        "d_e2e_median_s": round(d_e2e_p50, 2),
        "d_think_mean_s": round(d_think_m, 2) if d_think_m is not None else None,
        "d_non_think_mean_s": round(d_non_m, 2) if d_non_m is not None else None,
        "base_rtok_mean": round(statistics.mean(b_rtok), 1) if has_rtok else None,
        "cand_rtok_mean": round(statistics.mean(c_rtok), 1) if has_rtok else None,
        "base_tok_per_s_p50": round(statistics.median(b_tps), 1) if b_tps else None,
        "cand_tok_per_s_p50": round(statistics.median(c_tps), 1) if c_tps else None,
        "slow_count": slow,
        "degraded_count": deg,
        "degraded_rate": round(deg / n, 4),
        "yy_n": len(yy),
        "yy_slow_count": sum(1 for p in yy if p.d_e2e_s > 0.0),
        "yy_d_e2e_median_s": round(statistics.median(p.d_e2e_s for p in yy), 2) if yy else None,
        "regime": regime,
    }


def decide_probe(
    pairs: list[PairedTask],
    *,
    min_speedup_s: float = 0.0,
    max_tool_ratio: float = 1.30,
) -> dict[str, Any]:
    """Apply the intuitive 3-Gate Probe Decision Rule to a set of paired probe tasks."""
    led = compute_ledger(pairs)
    g1_latency = led["d_e2e_median_s"] < -float(min_speedup_s)
    g2_quality = led["cand_pass"] >= led["base_pass"]

    tr = led["tool_ratio"]
    if max_tool_ratio <= 0 or tr is None:
        g3_tools = True
        g3_note = "skipped (tool_calls not tracked or guard disabled)"
    else:
        g3_tools = tr <= float(max_tool_ratio)
        g3_note = f"tool_ratio={tr:.2f}x <= {max_tool_ratio:.2f}x" if g3_tools else f"tool_ratio={tr:.2f}x > {max_tool_ratio:.2f}x (blind tool inflation)"

    adopt = bool(g1_latency and g2_quality and g3_tools)
    warnings: list[str] = []
    if led["base_first_shot"] is not None and led["cand_first_shot"] is not None:
        if led["cand_first_shot"] < led["base_first_shot"]:
            warnings.append(
                f"first_shot_pass dropped {led['base_first_shot']}/{led['n']} -> {led['cand_first_shot']}/{led['n']}"
            )
    if led["base_tok_per_s_p50"] and led["cand_tok_per_s_p50"]:
        ratio_tps = led["cand_tok_per_s_p50"] / led["base_tok_per_s_p50"]
        if ratio_tps < 0.75 or ratio_tps > 1.33:
            warnings.append(
                f"gateway tok/s shifted {led['base_tok_per_s_p50']} -> {led['cand_tok_per_s_p50']} tok/s; verify serving load"
            )

    return {
        "decision": "ADOPT" if adopt else "KEEP_BASELINE",
        "adopt": adopt,
        "n_probes": led["n"],
        "gates": {
            "gate1_latency": {
                "passed": g1_latency,
                "detail": f"median_dE2E={led['d_e2e_median_s']:+.2f}s (threshold < {-float(min_speedup_s):+.2f}s)",
            },
            "gate2_quality": {
                "passed": g2_quality,
                "detail": f"passes {led['base_pass']}/{led['n']} -> {led['cand_pass']}/{led['n']}",
            },
            "gate3_tool_inflation": {
                "passed": g3_tools,
                "detail": g3_note,
            },
        },
        "warnings": warnings,
        "ledger": led,
    }


def simulate_probes(
    paired_by_group: dict[str, list[PairedTask]],
    *,
    k_values: list[int],
    draws: int = 1000,
    min_speedup_s: float = 0.0,
    max_tool_ratio: float = 1.30,
    seed: int = 2026,
    preserve_order: bool = False,
) -> list[dict[str, Any]]:
    """Draw probes from each task list, visiting groups in sorted or caller-supplied order."""
    results: list[dict[str, Any]] = []
    for k in k_values:
        eligible = {g: ps for g, ps in paired_by_group.items() if len(ps) > k}
        if not eligible:
            continue

        rng = random.Random(seed + k * 97)
        tot_held = 0
        w_base_e2e = w_cand_e2e = w_cal_e2e = w_ora_e2e = 0.0
        w_base_pass = w_cand_pass = w_cal_pass = w_ora_pass = 0.0
        w_adopt = w_match_oracle = 0.0
        per_group: list[dict[str, Any]] = []

        # The seeded draw sequence depends on the order of both groups and tasks.
        for grp, pairs in (eligible.items() if preserve_order else sorted(eligible.items())):
            n = len(pairs)
            held_n = n - k
            idxs = list(range(n))

            g_base_e = g_cand_e = g_cal_e = g_ora_e = 0.0
            g_base_p = g_cand_p = g_cal_p = g_ora_p = 0.0
            adopt_cnt = match_cnt = 0

            for _ in range(draws):
                p_idx = set(rng.sample(idxs, k))
                probe = [pairs[i] for i in p_idx]
                held = [pairs[i] for i in idxs if i not in p_idx]

                dec = decide_probe(probe, min_speedup_s=min_speedup_s, max_tool_ratio=max_tool_ratio)
                use_cand = dec["adopt"]
                if use_cand:
                    adopt_cnt += 1

                be = statistics.mean(p.base.t_e2e_s for p in held)
                ce = statistics.mean(p.cand.t_e2e_s for p in held)
                bp = sum(1 for p in held if p.base.passed) / held_n
                cp = sum(1 for p in held if p.cand.passed) / held_n

                # Held-out oracle: adopt candidate iff it does not lose pass rate AND improves mean E2E
                oracle_cand = (cp >= bp) and (ce < be)
                if use_cand == oracle_cand:
                    match_cnt += 1

                g_base_e += be
                g_cand_e += ce
                g_cal_e += ce if use_cand else be
                g_ora_e += ce if oracle_cand else be

                g_base_p += bp
                g_cand_p += cp
                g_cal_p += cp if use_cand else bp
                g_ora_p += cp if oracle_cand else bp

            be_m = g_base_e / draws
            ce_m = g_cand_e / draws
            cale_m = g_cal_e / draws
            orae_m = g_ora_e / draws
            bp_m = 100.0 * g_base_p / draws
            cp_m = 100.0 * g_cand_p / draws
            calp_m = 100.0 * g_cal_p / draws
            orap_m = 100.0 * g_ora_p / draws
            p_adopt = adopt_cnt / draws
            p_match = match_cnt / draws

            w_base_e2e += be_m * held_n
            w_cand_e2e += ce_m * held_n
            w_cal_e2e += cale_m * held_n
            w_ora_e2e += orae_m * held_n

            w_base_pass += bp_m * held_n
            w_cand_pass += cp_m * held_n
            w_cal_pass += calp_m * held_n
            w_ora_pass += orap_m * held_n

            w_adopt += p_adopt * held_n
            w_match_oracle += p_match * held_n
            tot_held += held_n

            per_group.append({
                "group": grp,
                "n_total": n,
                "n_held_out": held_n,
                "adopt_prob": round(p_adopt, 4),
                "oracle_match_rate": round(p_match, 4),
                "base_e2e_s": round(be_m, 2),
                "cand_e2e_s": round(ce_m, 2),
                "calibrated_e2e_s": round(cale_m, 2),
                "oracle_e2e_s": round(orae_m, 2),
                "base_pass_pct": round(bp_m, 2),
                "cand_pass_pct": round(cp_m, 2),
                "calibrated_pass_pct": round(calp_m, 2),
                "oracle_pass_pct": round(orap_m, 2),
            })

        results.append({
            "k": k,
            "eligible_groups": len(eligible),
            "held_out_tasks": tot_held,
            "adopt_prob": round(w_adopt / tot_held, 4),
            "oracle_match_rate": round(w_match_oracle / tot_held, 4),
            "always_base_e2e_s": round(w_base_e2e / tot_held, 2),
            "always_cand_e2e_s": round(w_cand_e2e / tot_held, 2),
            "calibrated_e2e_s": round(w_cal_e2e / tot_held, 2),
            "oracle_e2e_s": round(w_ora_e2e / tot_held, 2),
            "e2e_regret_vs_oracle_s": round((w_cal_e2e - w_ora_e2e) / tot_held, 2),
            "always_base_pass_pct": round(w_base_pass / tot_held, 2),
            "always_cand_pass_pct": round(w_cand_pass / tot_held, 2),
            "calibrated_pass_pct": round(w_cal_pass / tot_held, 2),
            "oracle_pass_pct": round(w_ora_pass / tot_held, 2),
            "pass_regret_vs_oracle_pp": round((w_ora_pass - w_cal_pass) / tot_held, 2),
            "groups": per_group,
        })
    return results


# --- Request-level statistics. Each row is an observation, even for a repeated task. ---

_STAGES = {"t_think_s": "Thinking", "t_non_think_s": "Other LLM", "t_tool_s": "Tool", "t_retry_s": "Retry"}
_LATENCIES = ("mean_s", "p50_s", "p90_s", "p99_s")
_UNPAIRED_NOTE = (
    "Descriptive comparison only. Differences in workload mix or serving load can affect "
    "the results. These observations do not establish causation."
)


@dataclasses.dataclass
class _Sample:
    group: str
    variant: str | None
    latency: float
    passed: bool | None
    metrics: dict[str, float]


def _samples(
    path: str | pathlib.Path, input_format: str, group: str | None,
    variant: str | None = None, *, require_variant: bool = False,
) -> list[_Sample]:
    rows = []
    for line, raw in _iter_rows(pathlib.Path(path), input_format):
        try:
            if _opt_bool(raw, "infra_failed"):
                continue
            name = str(raw.get("group") or "default").strip() or "default"
            label = _variant(raw)
            if (group is not None and name != group) or (variant is not None and label != variant):
                continue
            if require_variant and not label:
                raise ValueError("single-file compare requires variant on every row")
            passed, latency = _outcome_and_latency(raw)
            if latency is None or not math.isfinite(latency) or latency < 0:
                raise ValueError("t_e2e_s must be a finite, non-negative number")

            think, other = _llm_times(raw, require_complete_steps=True)
            values = {
                "t_think_s": think, "t_non_think_s": other,
                "t_tool_s": _opt_float(raw, "t_tool_s"), "t_retry_s": _opt_float(raw, "t_retry_s"),
                "tool_calls": _opt_float(raw, "tool_calls"), "llm_calls": _opt_float(raw, "llm_calls"),
            }
            metrics = {key: x for key, x in values.items() if x is not None}
            for key, x in metrics.items():
                if not math.isfinite(x) or x < 0 or (key.endswith("_calls") and not x.is_integer()):
                    raise ValueError(f"invalid {key}: {x}")
            rows.append(_Sample(name, label, latency, passed, metrics))
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError(f"{path}:{line}: {exc}") from exc
    if not rows:
        raise ValueError(f"{path}: no usable observations after filtering (group={group!r}, variant={variant!r})")
    return rows


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    """Pearson correlation, including on Python 3.9 which lacks statistics.correlation."""
    if min(xs) == max(xs) or min(ys) == max(ys):
        return None
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    dx = [x - mx for x in xs]
    dy = [y - my for y in ys]
    scale = math.hypot(*dx) * math.hypot(*dy)
    if not scale:
        return None
    return max(-1.0, min(1.0, math.fsum(x * y for x, y in zip(dx, dy)) / scale))


def _summary(rows: list[_Sample], tail_s: float) -> dict[str, Any]:
    if not math.isfinite(tail_s) or tail_s < 0:
        raise ValueError("tail_s must be finite and non-negative")
    times = [r.latency for r in rows]
    n = len(times)
    cuts = statistics.quantiles(times, n=100, method="inclusive") if n > 1 else times * 99
    tail = sum(t > tail_s for t in times)
    labels = [r.passed for r in rows if r.passed is not None]
    out: dict[str, Any] = {
        "n": n, "mean_s": statistics.fmean(times),
        "p50_s": cuts[49], "p90_s": cuts[89], "p99_s": cuts[98],
        "tail_n": tail, "tail_pct": 100 * tail / n,
        "labeled_n": len(labels), "passed_n": sum(labels) if labels else None,
        "pass_pct": 100 * sum(labels) / len(labels) if labels else None,
    }
    for key in (*_STAGES, "tool_calls", "llm_calls"):
        observed = [r for r in rows if key in r.metrics]
        if not observed:
            continue
        values = [r.metrics[key] for r in observed]
        total_times = [r.latency for r in observed]
        out[key + "_n"] = len(observed)
        out[key + "_mean"] = statistics.fmean(values)
        if key in _STAGES:
            # Use exactly the rows where the stage was measured for both sums.
            total = math.fsum(total_times)
            out[key + "_share_pct"] = 100 * math.fsum(values) / total if total else None
        elif key == "tool_calls":
            out["tool_latency_r"] = _pearson(values, total_times)
    return out


def _by_group(rows: list[_Sample]) -> dict[str, list[_Sample]]:
    groups: dict[str, list[_Sample]] = {}
    for row in rows:
        groups.setdefault(row.group, []).append(row)
    return groups


def profile(
    path: str | pathlib.Path, *, tail_s: float = 60.0, group: str | None = None,
    variant: str | None = None, input_format: str = "auto",
) -> dict[str, Any]:
    """Profile one CSV/JSONL log without requiring task IDs, outcomes or variants."""
    rows = _samples(path, input_format, group, variant)
    groups = _by_group(rows)
    return {
        "mode": "profile", "tail_threshold_s": tail_s, "overall": _summary(rows, tail_s),
        "groups": {g: _summary(rs, tail_s) for g, rs in groups.items()} if len(groups) > 1 else {},
    }


def _delta_key(key: str) -> str:
    return key.removesuffix("_pct") + "_pp" if key.endswith("_pct") else key


def _comparison(before: list[_Sample], after: list[_Sample], tail_s: float) -> dict[str, Any]:
    base = _summary(before, tail_s) if before else None
    cand = _summary(after, tail_s) if after else None
    delta: dict[str, float | None] = {}
    warnings = []
    if base is None or cand is None:
        warnings.append("Group appears on only one side. No within-group comparison is available.")
    else:
        for key, value in base.items():
            if key == "n" or key.endswith("_n") or value is None or cand.get(key) is None:
                continue
            # Rounding a floating-point sum over unequal sample sizes can create a spurious regression.
            change = 0.0 if math.isclose(cand[key], value, rel_tol=1e-12) else cand[key] - value
            delta[_delta_key(key)] = change
            if key in _LATENCIES:
                delta[key + "_change_pct"] = 100 * change / value if value else None
        slower = [key.removesuffix("_s").upper() for key in _LATENCIES if delta[key] > 0]
        if slower:
            warnings.append("Higher latency: " + ", ".join(slower))
        if delta["tail_pp"] > 0:
            warnings.append("A larger share of requests exceeded the tail threshold.")
        if delta.get("pass_pp", 0) < 0:
            warnings.append("Lower pass rate among labeled requests.")
    return {"baseline": base, "candidate": cand, "delta": delta, "warnings": warnings}


def compare(
    before: str | pathlib.Path, after: str | pathlib.Path | None = None, *,
    baseline: str | None = None, candidate: str | None = None,
    tail_s: float = 60.0, group: str | None = None, input_format: str = "auto",
) -> dict[str, Any]:
    """Compare independent logs in file order, or select two variants from one file."""
    if after is not None:
        if baseline is not None or candidate is not None:
            raise ValueError("--baseline and --candidate select variants in a single file only")
        baseline, candidate = str(before), str(after)
        left = _samples(before, input_format, group)
        right = _samples(after, input_format, group)
    else:
        rows = _samples(before, input_format, group, require_variant=True)
        labels = list(dict.fromkeys(r.variant for r in rows))
        if baseline is None and candidate is None and len(labels) == 2:
            if set(labels) == {"step_by_step", "batched"}:
                baseline, candidate = "step_by_step", "batched"
            elif set(labels) == {"before", "after"}:
                baseline, candidate = "before", "after"
            else:
                baseline, candidate = labels
        if baseline == candidate or baseline not in labels or candidate not in labels:
            raise ValueError(f"Select two distinct variants with --baseline and --candidate. Found {labels}")
        left = [r for r in rows if r.variant == baseline]
        right = [r for r in rows if r.variant == candidate]

    a, b = _by_group(left), _by_group(right)
    groups = sorted(a.keys() | b.keys())
    return {
        "mode": "compare", "baseline": baseline, "candidate": candidate,
        "tail_threshold_s": tail_s, "note": _UNPAIRED_NOTE,
        "overall": _comparison(left, right, tail_s),
        "groups": {g: _comparison(a.get(g, []), b.get(g, []), tail_s) for g in groups}
        if len(groups) > 1 else {},
    }


# --- CLI Formatting Helpers ---

def _print_stats(report: dict[str, Any]) -> None:
    comparing = report["mode"] == "compare"
    if comparing:
        print(f"Unpaired comparison: {report['baseline']} -> {report['candidate']}")
        print(report["note"])
    print(f"Tail = latency > {report['tail_threshold_s']:g}s")
    metrics = {
        "n": "Requests", "mean_s": "Mean (s)", "p50_s": "P50 (s)",
        "p90_s": "P90 (s)", "p99_s": "P99 (s)", "tail_n": "Tail requests",
        "tail_pct": "Tail (%)", "labeled_n": "Labeled requests", "pass_pct": "Pass (%)",
    }
    for key, name in _STAGES.items():
        metrics[key + "_n"] = name + " observations"
        metrics[key + "_mean"] = name + " mean (s)"
        metrics[key + "_share_pct"] = name + " share (%)"
    for key, name in (("tool_calls", "Tool calls"), ("llm_calls", "LLM calls")):
        metrics[key + "_n"] = name + " observations"
        metrics[key + "_mean"] = name + " mean"
    metrics["tool_latency_r"] = "Tool calls vs latency (r)"

    for name, block in [("Overall", report["overall"]), *report["groups"].items()]:
        sides = [block.get("baseline") or {}, block.get("candidate") or {}] if comparing else [block]
        heading = f"{'Baseline':>13} {'Candidate':>13} {'Change':>23}" if comparing else f"{'Value':>13}"
        print(f"\n{name:<30} {heading}")
        for key, label in metrics.items():
            if not any(key in side for side in sides):
                continue
            cells = []
            for side in sides:
                value = side.get(key)
                cells.append("—" if value is None else str(value) if isinstance(value, int) else f"{value:.4f}")
            line = f"{label:<30} " + " ".join(f"{x:>13}" for x in cells)
            if comparing:
                is_rate = key.endswith("_pct")
                delta = block["delta"].get(_delta_key(key))
                if delta is not None:
                    change = f"{delta:+.4f}" + (" pp" if is_rate else "")
                    pct = block["delta"].get(key + "_change_pct")
                    if pct is not None:
                        change += f" ({pct:+.1f}%)"
                    line += f" {change:>23}"
            print(line)
        for warning in block.get("warnings", []):
            print(f"[WARN] {warning}")


def _cmd_stats(args: argparse.Namespace) -> int:
    options = dict(tail_s=args.tail_s, group=args.group, input_format=args.input_format)
    try:
        if args.cmd == "profile":
            report = profile(args.input, variant=args.variant, **options)
        else:
            report = compare(args.before, args.after, baseline=args.baseline, candidate=args.candidate, **options)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
        else:
            _print_stats(report)
    except (OSError, ValueError, OverflowError, csv.Error) as exc:
        print(f"{args.cmd}: {exc}", file=sys.stderr)
        return 2
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    recs = load_records(args.inputs, input_format=args.input_format)
    base, cand, paired = pair_records(recs, args.baseline, args.candidate)
    closures = [abs(r.closure_error_s) for r in recs if r.closure_error_s is not None]
    n_pairs = sum(len(v) for v in paired.values())
    summary = {
        "total_valid_records": len(recs),
        "baseline": base,
        "candidate": cand,
        "groups": len(paired),
        "matched_pairs": n_pairs,
        "records_with_4bucket": len(closures),
        "max_4bucket_closure_err_s": round(max(closures), 4) if closures else None,
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"Validated {len(recs)} records across {len(paired)} group(s): {n_pairs} matched pairs ({base} vs {cand}).")
        if closures:
            print(f"4-bucket timing closure verified on {len(closures)} records (max |residual| = {max(closures):.4f}s).")
        else:
            print("4-bucket optional fields not present (minimal 4-field schema mode).")
    return 0


def _cmd_ledger(args: argparse.Namespace) -> int:
    recs = load_records(args.inputs, input_format=args.input_format)
    base, cand, paired = pair_records(recs, args.baseline, args.candidate)
    rows = {g: compute_ledger(ps) for g, ps in paired.items()}
    if args.json:
        print(json.dumps({"baseline": base, "candidate": cand, "groups": rows}, ensure_ascii=False, indent=2))
        return 0

    print(f"=== Paired 4-Bucket Ledger ({base} -> {cand}) ===")
    hdr = f"{'Group':32s} | {'N':>3s} | {'Pass':>7s} | {'Tools':>11s} | {'dE2E_P50':>9s} | {'dThk_M':>8s} | {'dNon_M':>8s} | {'Deg%':>6s} | {'Regime'}"
    print(hdr)
    print("-" * len(hdr))
    for g, r in rows.items():
        p_str = f"{r['base_pass']}->{r['cand_pass']}"
        t_str = f"{r['base_tools_mean']:.1f}->{r['cand_tools_mean']:.1f}" if r["base_tools_mean"] is not None else "—"
        dt_str = f"{r['d_think_mean_s']:+.1f}s" if r["d_think_mean_s"] is not None else "—"
        dn_str = f"{r['d_non_think_mean_s']:+.1f}s" if r["d_non_think_mean_s"] is not None else "—"
        print(
            f"{g[:32]:32s} | {r['n']:3d} | {p_str:>7s} | {t_str:>11s} | "
            f"{r['d_e2e_median_s']:+8.1f}s | {dt_str:>8s} | {dn_str:>8s} | "
            f"{100*r['degraded_rate']:5.1f}% | {r['regime']}"
        )
    return 0


def _cmd_decide(args: argparse.Namespace) -> int:
    recs = load_records(args.inputs, input_format=args.input_format)
    base, cand, paired = pair_records(recs, args.baseline, args.candidate)
    if args.group:
        if args.group not in paired:
            raise ValueError(f"Group {args.group!r} not found in {sorted(paired.keys())}")
        paired = {args.group: paired[args.group]}

    decisions = {
        g: decide_probe(ps, min_speedup_s=args.min_speedup_s, max_tool_ratio=args.max_tool_ratio)
        for g, ps in paired.items()
    }
    if args.json:
        print(json.dumps({"baseline": base, "candidate": cand, "decisions": decisions}, ensure_ascii=False, indent=2))
        return 0

    for g, d in decisions.items():
        print(f"=== Group: {g} (k={d['n_probes']} paired probes | {base} -> {cand}) ===")
        print(f"  VERDICT : {d['decision']}")
        for gk, gv in d["gates"].items():
            mark = "PASS" if gv["passed"] else "FAIL"
            print(f"  [{mark}] {gk:22s}: {gv['detail']}")
        for w in d["warnings"]:
            print(f"  [WARN] {w}")
    return 0


def _cmd_simulate(args: argparse.Namespace) -> int:
    recs = load_records(args.inputs, input_format=args.input_format)
    base, cand, paired = pair_records(recs, args.baseline, args.candidate, preserve_order=args.preserve_order)
    if args.group:
        if args.group not in paired:
            raise ValueError(f"Group {args.group!r} not found in {sorted(paired.keys())}")
        paired = {args.group: paired[args.group]}

    k_vals = [int(x.strip()) for x in args.k.split(",") if x.strip()]
    sim = simulate_probes(
        paired,
        k_values=k_vals,
        draws=args.draws,
        min_speedup_s=args.min_speedup_s,
        max_tool_ratio=args.max_tool_ratio,
        seed=args.seed,
        preserve_order=args.preserve_order,
    )
    if args.json:
        print(json.dumps({"baseline": base, "candidate": cand, "simulation": sim}, ensure_ascii=False, indent=2))
        return 0

    print(
        f"=== Offline k-Probe Calibration Simulation ({base} -> {cand} | draws={args.draws}, "
        f"min_speedup={args.min_speedup_s}s, max_tool_ratio={args.max_tool_ratio}) ==="
    )
    hdr = (
        f"{'k':>3s} | {'Grps':>4s} | {'Held':>4s} | {'Base E2E/Pass':>16s} | "
        f"{'Cand E2E/Pass':>16s} | {'Calib E2E/Pass':>16s} | {'Match%':>6s} | {'Regret(E2E/Pass)'}"
    )
    print(hdr)
    print("-" * len(hdr))
    for r in sim:
        b_col = f"{r['always_base_e2e_s']:5.1f}s / {r['always_base_pass_pct']:4.1f}%"
        c_col = f"{r['always_cand_e2e_s']:5.1f}s / {r['always_cand_pass_pct']:4.1f}%"
        k_col = f"{r['calibrated_e2e_s']:5.1f}s / {r['calibrated_pass_pct']:4.1f}%"
        reg_col = f"{r['e2e_regret_vs_oracle_s']:+5.2f}s / {r['pass_regret_vs_oracle_pp']:+4.2f}pp"
        print(
            f"{r['k']:3d} | {r['eligible_groups']:4d} | {r['held_out_tasks']:4d} | "
            f"{b_col:>16s} | {c_col:>16s} | {k_col:>16s} | "
            f"{100*r['oracle_match_rate']:5.1f}% | {reg_col}"
        )
    if args.show_groups and sim:
        print(f"\n--- Per-Group Breakdown at k={sim[0]['k']} ---")
        for g in sim[0]["groups"]:
            print(
                f"  {g['group']:32s} (n={g['n_total']:2d}, held={g['n_held_out']:2d}) | "
                f"P(adopt)={100*g['adopt_prob']:5.1f}% | Match={100*g['oracle_match_rate']:5.1f}% | "
                f"E2E Base={g['base_e2e_s']:5.1f} Cand={g['cand_e2e_s']:5.1f} Calib={g['calibrated_e2e_s']:5.1f}s | "
                f"Pass Base={g['base_pass_pct']:4.1f}% Cand={g['cand_pass_pct']:4.1f}% Calib={g['calibrated_pass_pct']:4.1f}%"
            )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agent_call_probe.py",
        description="Profile agent latency, compare independent logs or evaluate paired strategies.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_io(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--input-format", choices=["auto", "jsonl", "csv"], default="auto")
        sp.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")

    p_prof = sub.add_parser("profile", help="Summarize one log with only t_e2e_s required")
    p_prof.add_argument("input", help="CSV or JSONL request log")
    p_prof.add_argument("--variant", help="Only include this variant")

    p_cmp = sub.add_parser("compare", help="Compare two logs or two variants without pairing tasks")
    p_cmp.add_argument("before", help="Baseline log, or one log containing both variants")
    p_cmp.add_argument("after", nargs="?", help="Candidate log (omit for single-file comparison)")
    p_cmp.add_argument("--baseline", help="Baseline variant for a single file")
    p_cmp.add_argument("--candidate", help="Candidate variant for a single file")
    for sp in (p_prof, p_cmp):
        add_io(sp)
        sp.add_argument("--tail-s", type=float, default=60.0, help="Count requests above this many seconds (default: 60)")
        sp.add_argument("--group", help="Only include this workload group")
        sp.set_defaults(func=_cmd_stats)

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("inputs", nargs="+", help="One or more JSONL or CSV trace files")
        sp.add_argument("--baseline", default=None, help="Baseline variant name (auto-detected if 2 variants)")
        sp.add_argument("--candidate", default=None, help="Candidate variant name (auto-detected if 2 variants)")
        add_io(sp)

    p_val = sub.add_parser("validate", help="Validate trace schema, pairing, and 4-bucket closure")
    add_common(p_val)
    p_val.set_defaults(func=_cmd_validate)

    p_led = sub.add_parser("ledger", help="Print paired 4-bucket net-latency ledger & physical regime")
    add_common(p_led)
    p_led.set_defaults(func=_cmd_ledger)

    p_dec = sub.add_parser("decide", help="Apply the 3-Gate Decision Rule to a paired probe sample")
    add_common(p_dec)
    p_dec.add_argument("--group", default=None, help="Filter to a single group name")
    p_dec.add_argument("--min-speedup-s", type=float, default=0.0, help="Gate 1 minimum median speedup in seconds (default: 0.0)")
    p_dec.add_argument("--max-tool-ratio", type=float, default=1.30, help="Gate 3 max candidate/baseline tool-call ratio (<=0 disables; default: 1.30)")
    p_dec.set_defaults(func=_cmd_decide)

    p_sim = sub.add_parser("simulate", help="Offline Monte-Carlo k-probe simulation across k values")
    add_common(p_sim)
    p_sim.add_argument("--group", default=None, help="Filter to a single group name")
    p_sim.add_argument("--k", default="1,3,5,8,10", help="Comma-separated probe sample sizes k (default: 1,3,5,8,10)")
    p_sim.add_argument("--draws", type=int, default=1000, help="Monte-Carlo random draws per group (default: 1000)")
    p_sim.add_argument("--min-speedup-s", type=float, default=0.0, help="Gate 1 minimum median speedup in seconds (default: 0.0)")
    p_sim.add_argument("--max-tool-ratio", type=float, default=1.30, help="Gate 3 max candidate/baseline tool-call ratio (<=0 disables; default: 1.30)")
    p_sim.add_argument("--seed", type=int, default=2026, help="Random seed for reproducibility")
    p_sim.add_argument("--preserve-order", action="store_true",
                       help="Sample groups and task IDs in first-seen input order (default: sorted by name)")
    p_sim.add_argument("--show-groups", action="store_true", help="Show per-group breakdown for the first k")
    p_sim.set_defaults(func=_cmd_simulate)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
