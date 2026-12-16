---
name: parallel-tool-call-paradox
description: >-
  Use this skill when the user wants to analyze reasoning-agent latency logs or
  evaluate whether parallel tool calling, prompt edits, tool-output format changes,
  thinking-budget changes, or model swaps actually reduce end-to-end latency without
  hurting quality. Guides schema mapping from raw traces (CSV, JSONL, Langfuse,
  OpenTelemetry, custom logs), runs agent_call_probe.py, and reports findings with
  strict accounting and statistical guardrails.
---

# Parallel Tool Call Paradox — Agent Trace Analysis Skill

Use the zero-dependency script [agent_call_probe.py](../../agent_call_probe.py) (Python 3.9+ standard library only) to turn raw agent traces into an accurate latency breakdown and rollout check.

## 1. Inspect Raw Traces & Select the Valid Mode

Inspect a few rows/keys of the user's input files first, then choose the narrowest valid command based on what the data actually supports:

| Data shape found | Subcommand(s) | Hard guardrail |
| :--- | :--- | :--- |
| Single request log with latency (`t_e2e_s`) | `profile` | Report mean, P50/P90/P99, tail share, and stage breakdown if present. |
| Two logs or two variants on **different** requests (rollout windows, random online A/B) | `compare` | **Never run `decide` or emit an `ADOPT` / switch verdict on unpaired traffic**; workload mix and serving load can confound differences. |
| Same tasks run under two variants with a reliable `passed` outcome | `validate` → `ledger` → `decide` (optional: `simulate`) | Verify pairing and 4-bucket closure before interpreting deltas. |

## 2. Normalize Heterogeneous Logs Without Accounting Bugs

If the user's files already match `agent_call_probe.py`'s columns/aliases, run it directly. Otherwise, write a small temporary Python converter (stdlib only) into `/tmp` to produce normalized JSONL/CSV while enforcing these invariants:

1. **Units & types**: convert millisecond durations to seconds (`t_e2e_s`, `t_think_s`, `t_non_think_s`, `t_tool_s`, `t_retry_s`); normalize booleans (`passed`, `first_shot_pass`) to `true/false` or `1/0`.
2. **Never double-count `TTFT`**: `t_non_think_s` is non-thinking LLM time (`t_llm_s - t_think_s`, covering `TTFT` plus visible output/tool emission). Do not add `TTFT` separately on top of `t_think_s + t_non_think_s`.
3. **Preserve 4-bucket additivity** when stage timings exist: `t_think_s + t_non_think_s + t_tool_s + t_retry_s == t_e2e_s`. Run `validate` and check `max |residual| < 0.01s`; if higher, fix the mapping before reporting stage shares.
4. **Never fill missing optional fields with `0`**: omit unlogged fields (`t_think_s`, `tool_calls`, `passed`, `completion_tokens`) so missing metrics are excluded rather than biasing averages.
5. **Isolate infra failures**: mark or drop network/HTTP 429/5xx failures (`infra_failed: true`).
6. **Honest `passed` mapping**: if the user has production replay logs without ground-truth graders, only map explicit consistency or clean-completion rules to `passed` and state the proxy explicitly; if no quality signal exists, stay in `profile` / `compare` latency-only mode.

## 3. Run the CLI

Resolve `SCRIPT` as `../../agent_call_probe.py` relative to this `SKILL.md` (or `agent_call_probe.py` in the repository root). Add `--json` when you need exact machine-readable numbers:

```bash
# Single log distribution & stage share
python3 <SCRIPT> profile <file> --tail-s 60

# Unpaired before/after or two-variant comparison
python3 <SCRIPT> compare <before_file> <after_file>
python3 <SCRIPT> compare <single_file> --baseline <base> --candidate <cand>

# Paired evaluation workflow
python3 <SCRIPT> validate <file> --baseline <base> --candidate <cand>
python3 <SCRIPT> ledger   <file> --baseline <base> --candidate <cand>
python3 <SCRIPT> decide   <file> --baseline <base> --candidate <cand>
python3 <SCRIPT> simulate <file> --baseline <base> --candidate <cand> --k 3,5,8
```

## 4. Report Results Clearly & Honestly

- Lead with the direct conclusion (`ADOPT` / `KEEP_BASELINE` for paired `decide`; observed latency/tail/pass shifts for `profile`/`compare`), quoting exact CLI numbers (never hand-estimate).
- Always highlight every `[WARN]` emitted by the CLI:
  - **First-shot pass drop** (`first_shot_pass`): retries may be masking degraded single-turn accuracy.
  - **Throughput drift** (`tok/s` shift >25%): serving load changes may confound wall-clock deltas.
  - **Tool inflation** (`tool_ratio > 1.30x`) or **tail divergence** (median drops while P90/tail rises).
- Explicitly note sample-size or variance limits when `n` is small (`n < 15`) or single-run stochasticity is high.
