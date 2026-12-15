#!/usr/bin/env python3
"""agent_call_probe.py — Standalone Paired Probe Calibrator & 4-Bucket Latency Ledger for Reasoning Agents.

Zero third-party dependencies (Python 3.9+ standard library only). Copy this single file into any
agent repository to evaluate "Baseline Strategy A vs. Candidate Strategy B" (e.g., serial ReAct vs.
parallel batching, raw vs. compact tool outputs, high vs. low thinking budget, Model A vs. Model B).

Minimal Input Schema (JSONL or CSV — only 4 required fields per run):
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
  python3 agent_call_probe.py validate examples/all16_step_vs_batch.jsonl
  python3 agent_call_probe.py ledger   examples/all16_step_vs_batch.jsonl --baseline step_by_step --candidate batched
  python3 agent_call_probe.py decide   examples/minimal_5probes.csv --baseline step_by_step --candidate batched
  python3 agent_call_probe.py simulate examples/all16_step_vs_batch.jsonl --baseline step_by_step --candidate batched --k 1,3,5,8,10
"""
from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import pathlib
import random
import statistics
import sys
from typing import Any, Callable, Iterable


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

    variant = None
    for k in ("variant", "mode", "strategy"):
        if k in row and row[k] not in (None, ""):
            variant = str(row[k]).strip()
            break
    if variant is None:
        raise ValueError(f"Missing required field `variant` (or `mode`) for task_id={tid}")

    passed = _opt_bool(row, "passed", "pass", "verified_pass", "final_pass", "solved")
    if passed is None:
        raise ValueError(f"Missing required field `passed` for task_id={tid}")

    t_e2e = _opt_float(row, "t_agent_e2e_s", "t_e2e_s", "latency_s")
    if t_e2e is None:
        raise ValueError(f"Missing required field `t_e2e_s` for task_id={tid}")

    grp = str(row.get("group") or default_group).strip() or default_group

    # Extract optional all-step thinking if step_logs exist, otherwise top-level t_think_s
    steps = row.get("step_logs")
    if isinstance(steps, list) and steps:
        t_think_all = sum(float(x.get("t_think_s", 0.0) or 0.0) for x in steps)
        # Keep record-level 4-bucket fields for exact closure check, while storing all-step thinking if top-level missing
        t_think = _opt_float(row, "t_think_s")
        if t_think is None:
            t_think = t_think_all
    else:
        t_think = _opt_float(row, "t_think_s")

    t_non_think = _opt_float(row, "t_non_think_s", "t_action_s")
    if t_non_think is None and t_think is not None:
        t_llm = _opt_float(row, "t_llm_s")
        if t_llm is not None:
            t_non_think = max(0.0, t_llm - t_think)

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


def load_records(paths: Iterable[str | pathlib.Path], input_format: str = "auto") -> list[RunRecord]:
    """Load RunRecords from one or more JSONL or CSV files (latest non-failed entry wins on duplicate keys)."""
    dedup: dict[tuple[str, str, str], RunRecord] = {}
    path_list = [pathlib.Path(p) for p in paths]
    multi = len(path_list) > 1
    for fp in path_list:
        fmt = input_format
        if fmt == "auto":
            fmt = "csv" if fp.suffix.lower() == ".csv" else "jsonl"
        default_grp = fp.stem if multi else "default"
        if fmt == "csv":
            with fp.open("r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    rec = normalize_row(row, default_group=default_grp)
                    if rec is not None:
                        dedup[(rec.group, rec.task_id, rec.variant)] = rec
        else:
            with fp.open("r", encoding="utf-8") as f:
                for line_no, line in enumerate(f, 1):
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        raw = json.loads(s)
                    except json.JSONDecodeError as e:
                        raise ValueError(f"{fp}:{line_no}: invalid JSON ({e})") from e
                    rec = normalize_row(raw, default_group=default_grp)
                    if rec is not None:
                        dedup[(rec.group, rec.task_id, rec.variant)] = rec
    return list(dedup.values())


def pair_records(
    records: Iterable[RunRecord],
    baseline: str | None = None,
    candidate: str | None = None,
) -> tuple[str, str, dict[str, list[PairedTask]]]:
    """Match records by (group, task_id) across baseline and candidate variants."""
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
    for grp in sorted(by_grp):
        plist: list[PairedTask] = []
        for tid in sorted(by_grp[grp]):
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
) -> list[dict[str, Any]]:
    """Run Monte-Carlo offline k-probe calibration across one or more task groups."""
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

        for grp, pairs in sorted(eligible.items()):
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


# --- CLI Formatting Helpers ---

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
    base, cand, paired = pair_records(recs, args.baseline, args.candidate)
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
        description="Standalone Paired Probe Calibrator & 4-Bucket Latency Ledger for Reasoning Agents.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("inputs", nargs="+", help="One or more JSONL or CSV trace files")
        sp.add_argument("--baseline", default=None, help="Baseline variant name (auto-detected if 2 variants)")
        sp.add_argument("--candidate", default=None, help="Candidate variant name (auto-detected if 2 variants)")
        sp.add_argument("--input-format", choices=["auto", "jsonl", "csv"], default="auto")
        sp.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")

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
    p_sim.add_argument("--show-groups", action="store_true", help="Show per-group breakdown for the first k")
    p_sim.set_defaults(func=_cmd_simulate)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
