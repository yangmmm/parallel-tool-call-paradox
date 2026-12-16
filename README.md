# Parallel Tool Calls ≠ Faster Agents

**When do parallel tool calls actually reduce end-to-end latency?**

[English](README.md) | [中文说明](README_CN.md)

Calling several tools in one turn can save round trips to the model. But a reasoning agent may spend that time thinking longer, calling unnecessary tools, or retrying failed steps. Even a successful run can hide a drop in first-attempt accuracy.

`parallel-tool-call-paradox` is a **single-file, zero-dependency** CLI and Python library (Python 3.9+). Start with one column of request times, compare two production windows, or evaluate two strategies on the same tasks to check whether a speedup preserves the pass rate.

## When to use it

Whether you only have one production latency log or a full paired benchmark, you can match your workflow and available columns to the right command:

| Use case | Required data (minimum fields per row) | Command | What it answers |
| :--- | :--- | :--- | :--- |
| **Production monitoring & slow-request triage** | Any single request log with `t_e2e_s` (add stage timings to find bottlenecks) | `profile` | What are the mean, P50/P90/P99, and tail rate? Is time spent thinking, waiting on tools, or retrying? |
| **Rollout windows & unpaired online A/B logs** | Two logs with different requests or sample sizes (`t_e2e_s`; add `variant` if in one file) | `compare before.csv after.csv` or `compare runs.csv` | Did median latency, tail latency, or pass rate shift? Flags regressions without making a switch decision |
| **Model selection & version upgrades** | Two models or checkpoints run on the same tasks (`task_id`, `variant`, `passed`, `t_e2e_s`) | `ledger`, `decide` | Where did the speedup come from? Did pass rate, first-shot accuracy, or tool count regress? |
| **Local dev regressions** (prompts, tool formats, thinking caps) | Before/after runs on a fixed regression suite (same 4 paired fields) | `validate`, `ledger`, `decide` | Are stage timings consistent? Should this change be kept or reverted? |
| **CI / release gates** | Main-branch baseline log + candidate PR log on the same suite (same 4 paired fields) | `decide --json` | Emit `ADOPT` to pass or `KEEP_BASELINE` to block with explicit gate failures |
| **Production shadow replay** | Sampled production requests replayed against read-only or sandboxed tools, mapping output agreement or clean completion to `passed` (same 4 paired fields) | `ledger`, `decide`, `simulate` | Validate a new policy without affecting live traffic, and size the probe sample |

All commands accept CSV and JSONL and support `--json` output. Only requests with an outcome (`passed`) contribute to pass rates.

> **When it does not apply (or is limited)**
> - **No same-task pairing**: Unpaired online A/B or rollout logs work with `profile` and `compare` for observation only; `decide` requires paired tasks.
> - **No pass/consistency signal**: For purely subjective tasks without a reliable `passed` flag, use latency profiling and stage breakdowns only—the quality gate will not protect accuracy.
> - **Not an online router**: Built for offline evaluation, CI gates, and pre-release checks, not dynamic per-request routing in production.

## What you can compare

- **Tool calls** — sequential ReAct steps (`step_by_step`) vs. parallel tool calls in a single turn (`batched`)
- **Tool outputs** — raw tables (`raw`), compact CSV (`compact`), or detailed JSON (`verbose`)
- **Reasoning budgets and models** — different reasoning limits or different underlying models

---

## Features

- **Zero external dependencies**: copy `agent_call_probe.py` directly into any repository.
- **Profile one log** with `profile`. Get the count, mean, P50, P90, P99 and the number and percentage of requests above a threshold. Optional timings show each stage's mean and share of total time. With `tool_calls`, the report also shows the correlation between tool count and latency.
- **Compare independent samples** with `compare`. The report flags increases in mean latency, percentiles or the share of slow requests, and drops in pass rate. Workload mix and serving load can also change between windows. The report describes observed differences and makes no causal claim or rollout recommendation.
- **Evaluate paired runs** with four fields per row and one result per strategy for each task. Additional diagnostic fields enable the checks below.
- **Exact 4-Bucket Latency Ledger (`ledger` & `validate`)**: verifies additive timing closure ($T_{\text{E2E}} = T_{\text{think}} + T_{\text{non-think-LLM}} + T_{\text{tool}} + T_{\text{retry}}$) and classifies each workload into intuitive physical regimes (`WORK_ELIMINATION`, `PARTIAL_TRANSFER`, `OVER_TRANSFER`, `QUALITY_DROP`, `CAPABILITY_FLOOR`).
- **Intuitive 3-Gate Pre-Release Decision (`decide`)**: zero hyperparameter tuning—adopts a candidate policy iff on paired probe tasks:
  1. **Gate 1 (Latency)**: paired median latency drops (`median(t_e2e_cand - t_e2e_base) < -min_speedup_s`, default `0.0s`);
  2. **Gate 2 (Quality)**: deterministic passes do not regress (`cand_pass >= base_pass`);
  3. **Gate 3 (Tool Inflation Guard)**: average tool calls do not explode (`cand_tools / base_tools <= max_tool_ratio`, default `1.30x`; automatically skipped if `tool_calls` is absent or `--max-tool-ratio 0`).
  - Also emits non-blocking `[WARN]` alerts for hidden **first-shot pass drops** and **API gateway `tok/s` drift (>25%)**.
- **Offline Monte-Carlo `k`-Probe Simulator (`simulate`)**: quantifies how probe size `k` trades off latency, pass rate, and oracle match rate on held-out tasks.

---

## Quick Start

```bash
git clone https://github.com/yangmmm/parallel-tool-call-paradox.git
cd parallel-tool-call-paradox

# See how many requests took more than 60 seconds
python3 agent_call_probe.py profile examples/after.csv --tail-s 60

# Compare different requests in two logs, baseline first
python3 agent_call_probe.py compare examples/before.csv examples/after.csv

# Select two variants and a workload from a single file
python3 agent_call_probe.py compare examples/all22_step_vs_batch.jsonl \
  --baseline step_by_step --candidate batched --group 'TP-Search|GLM-5.3-Flash'
```

### Read an unpaired comparison

The illustrative logs [before.csv](examples/before.csv) and [after.csv](examples/after.csv) have just one column, `t_e2e_s`. They contain five and seven requests respectively.

| Metric | Before | After | Change |
| --- | ---: | ---: | ---: |
| Mean | 20 s | 21 s | +5% |
| P50 | 20 s | 10 s | −50% |
| P90 | 26.4 s | 42 s | +59.1% |
| Requests over 60 s | 0/5 | 1/7 | +14.29 percentage points |

**The median halved while P90 rose.** One request in the second log took 87 seconds. With so few observations, inspect that request and collect more data before drawing conclusions about the tail.

- **Counting requests.** Both commands count each valid row, including repeated task IDs. Percentiles use linear interpolation between sorted observations. The tail counts latencies strictly above `--tail-s` (default 60 seconds).
- **Reading changes.** Deltas are candidate minus baseline. End-to-end means and percentiles also show relative changes when the baseline is nonzero. Rates change in percentage points (`pp`). The P50 delta in `compare` is the difference between two medians. `decide` takes the median of per-task differences.
- **Selecting variants.** `profile` pools all rows by default. Use `--variant batched` to filter. For one-file `compare`, set both `--baseline` and `--candidate` to choose strategies. With exactly two variants the default order is `step_by_step → batched`, `before → after`, or first appearance for other names. Selection is required for more than two.
- **Checking workload mix.** Set `group` to a label such as task difficulty. Both commands report overall and per-group results when multiple groups exist. Use `--group` to filter. A group present on just one side retains its statistics without a within-group delta.
- **Missing data.** Each optional metric carries its observation count. Stage shares divide total stage time by total end-to-end time over the same reporting rows. Missing measurements are excluded. Pearson correlation between `tool_calls` and latency is undefined for fewer than two observations or a constant variable, shown as `—` (`null` in JSON).

The JSON report has `overall` and `groups` sections. Each comparison contains `baseline`, `candidate`, `delta` and `warnings`.

### Run the tests and paired evaluation

```bash
# 1. Run bundled unit & CLI tests
python3 -m unittest discover -s tests -v

# 2. Validate trace pairing and 4-bucket timing closure (958 runs across 8 model versions)
python3 agent_call_probe.py validate examples/all22_step_vs_batch.jsonl

# 3. Make a 3-Gate ADOPT / KEEP_BASELINE decision on a 5-task CSV probe
python3 agent_call_probe.py decide examples/minimal_5probes.csv

# 4. Inspect the 4-bucket net-latency ledger across all 22 benchmark–version groups
python3 agent_call_probe.py ledger examples/all22_step_vs_batch.jsonl

# 5. Simulate offline k-probe calibration across k = 1, 3, 5, 8, 10
python3 agent_call_probe.py simulate examples/all22_step_vs_batch.jsonl --k 1,3,5,8,10
```

All subcommands accept `--json` for CI/CD integration.

---

## Input Schema (CSV or JSONL)

All commands skip rows with `infra_failed=true`. The two request-level commands require finite, non-negative latency. Only paired evaluation requires all four fields below. It keeps the latest valid row per `(group, task_id, variant)` and matches strategies by `(group, task_id)`.

| Field | Type | Description | Accepted Aliases |
| :--- | :--- | :--- | :--- |
| `task_id` | `str \| int` | Unique task ID within a group for pairing | `task_idx`, `instance_id`, `id` |
| `variant` | `str` | Strategy name (e.g. `step_by_step`, `batched`, `raw`, `compact`) | `mode`, `strategy` |
| `passed` | `bool \| 0/1` | Deterministic pass/fail outcome | `pass`, `verified_pass`, `final_pass`, `solved` |
| `t_e2e_s` | `float` | Agent end-to-end latency in seconds | `t_agent_e2e_s`, `latency_s` |

An excerpt from the paired example [minimal_5probes.csv](examples/minimal_5probes.csv) follows.

```csv
task_id,variant,passed,t_e2e_s
1,step_by_step,1,98.79
1,batched,1,52.87
121,step_by_step,1,134.22
121,batched,1,72.15
```

**Optional diagnostic fields**: `group`, `t_think_s`, `t_non_think_s` (alias `t_action_s`), `t_tool_s`, `t_retry_s`, `llm_calls`, `tool_calls`, `reasoning_tokens`, `completion_tokens`, `first_shot_pass`.

---

## Real Bundled Examples & Outputs

### 1. Validating 4-Bucket Closure (`examples/all22_step_vs_batch.jsonl`)

The [paired data](examples/all22_step_vs_batch.jsonl) cover **6 model families, 8 model versions and 22 benchmark–version groups**. Both `DS-V4.1-Flash-1017` and `DS-V4.1-Flash-1214` appear in all three settings. Each pair compares `step_by_step` and `batched` on the same task with the same model. A task can recur across models.

| Setting | Versions | Matched pairs |
| --- | ---: | ---: |
| BFCL | 7 | 210 |
| TravelPlanner-CE | 7 | 126 |
| TravelPlanner-Search | 8 | 143 |
| **Total** | | **479** |

The file contains 958 runs with timing and outcome fields. It excludes the unmatched Kimi-K2.6 run on TP-Search task `102`, leaving 17 pairs for that group. For BFCL, `passed` reflects final verification. The auxiliary `first_shot_pass` checks only the initial batch in batched mode and allows consecutive error-free calls in sequential mode.

```text
Validated 958 records across 22 group(s): 479 matched pairs (step_by_step vs batched).
4-bucket timing closure verified on 958 records (max |residual| = 0.0017s).
```

### 2. Catching a Counterintuitive Format Regression (`raw` vs `compact` CSV)

Cutting returned tool characters by ~70% (`compact` CSV stripped of row-level city/date columns) under batched tool calls hurts both latency and accuracy—Gate 1 & Gate 2 immediately block it:

```bash
python3 agent_call_probe.py decide examples/format_ablation_batched.jsonl \
  --baseline raw --candidate compact
```

```text
=== Group: TP-Search-Format|GLM-5.3-Flash (k=9 paired probes | raw -> compact) ===
  VERDICT : KEEP_BASELINE
  [FAIL] gate1_latency         : median_dE2E=+7.68s (threshold < -0.00s)
  [FAIL] gate2_quality         : passes 9/9 -> 5/9
  [PASS] gate3_tool_inflation  : tool_ratio=1.09x <= 1.30x
```

### 3. Reproduce the paired probe experiment (Section 4.5)

For each group, sample `k` pairs and use the other pairs for evaluation. Choose batching if the median paired latency difference is negative and the number of passes is at least as high as the baseline. `--max-tool-ratio 0` disables the extra tool-count check. `--preserve-order` uses the file’s group and task order so that the seed reproduces the original draws.

```bash
python3 agent_call_probe.py simulate examples/all22_step_vs_batch.jsonl \
  --k 3,5,8 --draws 1000 --seed 2026 --max-tool-ratio 0 --preserve-order
```

```text
=== Offline k-Probe Calibration Simulation (step_by_step -> batched | draws=1000, min_speedup=0.0s, max_tool_ratio=0.0) ===
  k | Grps | Held |    Base E2E/Pass |    Cand E2E/Pass |   Calib E2E/Pass | Match% | Regret(E2E/Pass)
------------------------------------------------------------------------------------------------------
  3 |   22 |  413 |   127.4s / 67.0% |    99.6s / 69.0% |   109.4s / 69.1% |  59.4% | +7.23s / +3.55pp
  5 |   22 |  369 |   124.5s / 67.2% |    97.5s / 69.0% |   107.0s / 69.5% |  61.7% | +6.33s / +3.35pp
  8 |   22 |  303 |   118.3s / 67.4% |    93.0s / 69.0% |   101.3s / 69.7% |  62.4% | +5.19s / +3.41pp
```

At `k=8`, the selected policy averaged **101.3 s with a 69.7% pass rate** across the 303 held-out pairs per draw. It saved 17.0 s per task relative to always using sequential calls. Always batching was 8.3 s faster and passed 0.7 percentage points fewer tasks. These estimates exclude the cost of the probes.

#### Default three-gate policy

By default, `simulate` also requires mean tool calls to stay within 1.30× the baseline and sorts groups and task IDs before sampling. Run this command to evaluate the default policy across five probe sizes.

```bash
python3 agent_call_probe.py simulate examples/all22_step_vs_batch.jsonl --k 1,3,5,8,10
```

```text
=== Offline k-Probe Calibration Simulation (step_by_step -> batched | draws=1000, min_speedup=0.0s, max_tool_ratio=1.3) ===
  k | Grps | Held |    Base E2E/Pass |    Cand E2E/Pass |   Calib E2E/Pass | Match% | Regret(E2E/Pass)
------------------------------------------------------------------------------------------------------
  1 |   22 |  457 |   129.9s / 66.8% |   101.5s / 68.9% |   114.9s / 68.5% |  51.5% | +11.65s / +3.95pp
  3 |   22 |  413 |   127.5s / 67.0% |    99.7s / 69.0% |   113.9s / 68.9% |  53.1% | +11.56s / +3.72pp
  5 |   22 |  369 |   124.4s / 67.1% |    97.4s / 69.0% |   111.8s / 69.3% |  55.9% | +11.31s / +3.46pp
  8 |   22 |  303 |   118.1s / 67.4% |    92.8s / 69.1% |   106.6s / 69.8% |  57.6% | +10.86s / +3.33pp
 10 |   22 |  259 |   112.8s / 67.6% |    88.8s / 69.1% |   102.3s / 70.0% |  58.3% | +10.98s / +3.38pp
```

Each row averages 1,000 draws per group, weighted by the number of held-out pairs. As `k` grows, those weights change. Compare policies within a row. `Match%` is agreement with a decision made after seeing the held-out outcomes. That reference selects batching only when it reduces mean latency and preserves the pass rate. `Regret` reports extra seconds and lost percentage points relative to that reference. The decision applies to a group of tasks. For production logs, use replay or shadow runs to obtain paired outcomes.

---

## Use as an Agent Skill

If your traces come from Langfuse, OpenTelemetry, or custom logs, load [skills/parallel-tool-call-paradox/SKILL.md](skills/parallel-tool-call-paradox/SKILL.md) in any Agent Skills–compatible coding assistant (Antigravity, Claude Code, Codex, Cursor). It handles schema mapping, avoids timing double-counting (such as `TTFT`), runs `agent_call_probe.py`, and surfaces warnings and scope limits automatically.

---

## Python API Usage

```python
import agent_call_probe as acp

stats = acp.profile("examples/after.csv", tail_s=60)
print(stats["overall"]["p90_s"])
comparison = acp.compare("examples/before.csv", "examples/after.csv")
print(comparison["overall"]["delta"], comparison["overall"]["warnings"])

records = acp.load_records(["examples/minimal_5probes.csv"])
base, cand, paired_by_group = acp.pair_records(
    records, baseline="step_by_step", candidate="batched"
)

verdict = acp.decide_probe(
    paired_by_group["default"],
    min_speedup_s=0.0,
    max_tool_ratio=1.30,
)
print(verdict["decision"], verdict["gates"])

sim = acp.simulate_probes(paired_by_group, k_values=[1, 3], draws=500)
```

---

## License

[MIT License](LICENSE)
