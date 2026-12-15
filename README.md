# agent-call-probe

**Does one fewer LLM call always pay off in reasoning agents?**

[English](README.md) | [中文说明](README_CN.md)

`agent-call-probe` is a **single-file, zero-dependency** CLI and Python library (Python 3.9+ standard library only) for evaluating **Baseline Strategy A vs. Candidate Strategy B** on multi-step tool-using reasoning agents—such as:

- **LLM Call Compression**: serial ReAct (`step_by_step`) vs. parallel tool batching (`batched`)
- **Tool Return Formatting**: raw tables (`raw`) vs. stripped CSV (`compact`) vs. verbose JSON (`verbose`)
- **Thinking Budgets & Model Swaps**: high vs. low reasoning cap, or Model A vs. Model B

When reasoning models think (`<think>`) inside every turn, cutting LLM call count in half does **not** guarantee lower end-to-end latency or preserved accuracy: saved round-trip overhead can be eaten up by thinking inflation, blind speculative tool over-querying, or broken first-shot accuracy hidden behind retries. `agent-call-probe` helps you account for where wall-clock time actually went and run a clean pre-release paired probe check before shipping a new orchestration policy.

---

## Features

- **Zero external dependencies**: copy `agent_call_probe.py` directly into any repository.
- **Minimal 4-field input**: works out of the box with just `task_id, variant, passed, t_e2e_s` (CSV or JSONL), while automatically unlocking deeper diagnostics when optional fields are present.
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
git clone https://github.com/yangmmm/agent-call-probe.git
cd agent-call-probe

# 1. Run bundled unit & CLI tests
python3 -m unittest discover -s tests -v

# 2. Validate trace pairing and 4-bucket timing closure (695 bundled runs across 6 reasoning models)
python3 agent_call_probe.py validate examples/all16_step_vs_batch.jsonl

# 3. Make a 3-Gate ADOPT / KEEP_BASELINE decision on a 5-task CSV probe
python3 agent_call_probe.py decide examples/minimal_5probes.csv

# 4. Inspect the 4-bucket net-latency ledger across all 16 (benchmark x model) groups
python3 agent_call_probe.py ledger examples/all16_step_vs_batch.jsonl

# 5. Simulate offline k-probe calibration across k = 1, 3, 5, 8, 10
python3 agent_call_probe.py simulate examples/all16_step_vs_batch.jsonl --k 1,3,5,8,10
```

All subcommands accept `--json` for CI/CD integration.

---

## Input Schema (CSV or JSONL)

Only **4 fields** are required per run (duplicate `(group, task_id, variant)` rows keep the latest valid run; rows with `infra_failed: true` are automatically skipped):

| Field | Type | Description | Accepted Aliases |
| :--- | :--- | :--- | :--- |
| `task_id` | `str \| int` | Unique task ID within a group for pairing | `task_idx`, `instance_id`, `id` |
| `variant` | `str` | Strategy name (e.g. `step_by_step`, `batched`, `raw`, `compact`) | `mode`, `strategy` |
| `passed` | `bool \| 0/1` | Deterministic pass/fail outcome | `pass`, `verified_pass`, `final_pass`, `solved` |
| `t_e2e_s` | `float` | Agent end-to-end latency in seconds | `t_agent_e2e_s`, `latency_s` |

Example minimal CSV (`examples/minimal_5probes.csv`):

```csv
task_id,variant,passed,t_e2e_s
1,step_by_step,1,164.08
1,batched,1,132.65
2,step_by_step,1,173.44
2,batched,1,128.45
```

**Optional diagnostic fields**: `group`, `t_think_s`, `t_non_think_s` (alias `t_action_s`), `t_tool_s`, `t_retry_s`, `llm_calls`, `tool_calls`, `reasoning_tokens`, `completion_tokens`, `first_shot_pass`.

---

## Real Bundled Examples & Outputs

### 1. Validating 4-Bucket Closure (`examples/all16_step_vs_batch.jsonl`)

Bundled traces cover **6 reasoning models × 3 deterministic public benchmarks** (`BFCL` 30 tasks, `TravelPlanner-CE` 18 tasks, `TravelPlanner-Search` 18 tasks [Kimi `n=17`]; 695 valid runs / 347 matched pairs):

```text
Validated 695 records across 16 group(s): 347 matched pairs (step_by_step vs batched).
4-bucket timing closure verified on 695 records (max |residual| = 0.0016s).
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

### 3. Offline `k`-Probe Simulation & Practical Boundaries

```text
=== Offline k-Probe Calibration Simulation (step_by_step -> batched | draws=1000, min_speedup=0.0s, max_tool_ratio=1.3) ===
  k | Grps | Held |    Base E2E/Pass |    Cand E2E/Pass |   Calib E2E/Pass | Match% | Regret(E2E/Pass)
------------------------------------------------------------------------------------------------------
  1 |   16 |  331 |   161.2s / 62.6% |   128.5s / 64.3% |   144.9s / 64.2% |  48.6% | +14.11s / +4.88pp
  3 |   16 |  299 |   158.0s / 63.0% |   126.0s / 64.5% |   141.8s / 65.3% |  54.1% | +12.13s / +4.20pp
  5 |   16 |  267 |   154.1s / 63.3% |   123.4s / 64.7% |   138.9s / 65.9% |  57.1% | +11.82s / +3.93pp
  8 |   16 |  219 |   146.1s / 64.0% |   117.3s / 65.0% |   132.0s / 67.1% |  60.5% | +11.25s / +3.48pp
 10 |   16 |  187 |   138.9s / 64.7% |   111.8s / 65.4% |   126.3s / 67.5% |  61.5% | +12.10s / +3.49pp
```

> **Honest Scope Note**: Paired probing is a **pre-release shadow/canary sanity check**, not an online per-task router. On high-variance reasoning workloads (`temperature > 0`), it reliably blocks clear quality drops or severe regressions (achieving higher held-out pass rate than both fixed policies at `k >= 3`), while oracle match rate plateaus around `~60%` due to single-run stochasticity. For production traces, pair tasks via **replay or shadow runs** on read-only/sandboxed tools and map consistency or health signals to `passed`.

---

## Python API Usage

```python
import agent_call_probe as acp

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
