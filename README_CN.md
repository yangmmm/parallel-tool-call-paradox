# agent-call-probe

**在推理型 Agent 中，少调一次大模型一定更快吗？**

[English](README.md) | [中文说明](README_CN.md)

`agent-call-probe` 是一个**单文件、零第三方依赖**（仅用 Python 3.9+ 标准库）的命令行工具与 Python 库，用于在推理型 Agent（Reasoning Agent）上线新策略前，对任意**基线策略 A vs 候选策略 B**做配对实测、四分项耗时拆账与上线拍板，例如：

- **LLM 调用压缩**：串行单步 ReAct（`step_by_step`） vs 鼓励单轮并发调多工具（`batched`）
- **工具返回格式选型**：原始表格（`raw`） vs 精简 CSV（`compact`） vs 详尽 JSON（`verbose`）
- **思考预算与模型替换**：高/低思考上限对比，或底层模型 A vs 模型 B 对比

当底层切换为开启 `<think>` 显式思考的推理模型后，把大模型调用次数砍掉一半**并不保证端到端一定更快或更准**：省下的调用固定开销可能被单轮思考暴涨吃光，也可能诱发盲目多查工具，或导致首轮一次做对率断崖下滑（靠后续报错重试掩盖）。本工具帮助你上线前用少量成对样本算清净账、拦住明显翻车方案。

---

## 核心特性

- **零外部依赖**：直接拷贝 [agent_call_probe.py](agent_call_probe.py) 到任何项目目录即可使用。
- **4 个字段即可跑通**：最少只需 `task_id, variant, passed, t_e2e_s`（支持 `.csv` 和 `.jsonl`）；按需补充细分字段后自动解锁深层诊断。
- **严格闭合的四分项时延账本（`validate` & `ledger`）**：自动校验 $T_{\text{E2E}} = T_{\text{think}} + T_{\text{non-think-LLM}} + T_{\text{tool}} + T_{\text{retry}}$ 闭合残差，并把每个分组自动归类为 5 种直观机制：`WORK_ELIMINATION`（省去重复思考）、`PARTIAL_TRANSFER`（部分转移但净赚）、`OVER_TRANSFER`（思考反噬总时延）、`QUALITY_DROP`（质量明显下滑）、`CAPABILITY_FLOOR`（模型能力触底）。
- **直观的三门槛上线拍板（`decide`）**：无需调参，探针题同时满足以下 3 条才输出 `ADOPT`，否则一律 `KEEP_BASELINE`：
  1. **门槛 1（时延真降了）**：配对端到端耗时差中位数 `median(t_e2e_cand - t_e2e_base) < -min_speedup_s`（默认 `0.0s`）；
  2. **门槛 2（质量没掉）**：候选策略通过数不低于基线（`cand_pass >= base_pass`）；
  3. **门槛 3（工具没乱调）**：平均工具调用次数比不超过上限（默认 `<= 1.30x`；未记录 `tool_calls` 或传 `--max-tool-ratio 0` 时自动跳过）。
  - 同时内置两项非阻断式 `[WARN]` 风险提醒：**首轮零修复通过率（`first_shot_pass`）下滑告警**、**网关生成速度（`tok/s`）偏移超 25% 告警**。
- **离线蒙特卡洛 `k` 探针模拟（`simulate`）**：基于历史成对日志，量化不同探针题数 `k` 在未见留出题上的平均耗时、通过率与命中率，辅助确定抽样规模。

---

## 快速开始

```bash
git clone https://github.com/yangmmm/agent-call-probe.git
cd agent-call-probe

# 1. 运行自带单元测试与 CLI 集成测试
python3 -m unittest discover -s tests -v

# 2. 校验 6 个推理模型 × 3 套公开基准的 695 条示例日志配对与四分项闭合
python3 agent_call_probe.py validate examples/all16_step_vs_batch.jsonl

# 3. 用最小 4 字段 CSV（5 道探针题）执行三门槛拍板
python3 agent_call_probe.py decide examples/minimal_5probes.csv

# 4. 查看全部 16 组（基准 × 模型）的四分项净时延账本
python3 agent_call_probe.py ledger examples/all16_step_vs_batch.jsonl

# 5. 模拟不同探针题数 k=1,3,5,8,10 的留出集表现
python3 agent_call_probe.py simulate examples/all16_step_vs_batch.jsonl --k 1,3,5,8,10
```

所有子命令均支持添加 `--json` 输出结构化 JSON，方便直接接入 CI/CD 门禁。

---

## 数据输入规范（CSV / JSONL）

每条运行记录仅需 **4 个必填字段**（重复键保留最后一条有效记录；`infra_failed=true` 的异常记录会自动跳过）：

| 字段名 | 类型 | 含义 | 自动兼容的别名 |
| :--- | :--- | :--- | :--- |
| `task_id` | 字符串/整数 | 同一分组内的唯一题目 ID（用于策略配对） | `task_idx`, `instance_id`, `id` |
| `variant` | 字符串 | 策略名称（如 `step_by_step` / `batched`、`raw` / `compact`） | `mode`, `strategy` |
| `passed` | 布尔或 `0/1` | 确定性任务通过标记 | `pass`, `verified_pass`, `final_pass`, `solved` |
| `t_e2e_s` | 浮点数 | Agent 端到端耗时（秒） | `t_agent_e2e_s`, `latency_s` |

最小 CSV 模板（[examples/minimal_5probes.csv](examples/minimal_5probes.csv)）：

```csv
task_id,variant,passed,t_e2e_s
1,step_by_step,1,164.08
1,batched,1,132.65
2,step_by_step,1,173.44
2,batched,1,128.45
```

**可选诊断字段**：`group`、`t_think_s`、`t_non_think_s`（兼容 `t_action_s`）、`t_tool_s`、`t_retry_s`、`llm_calls`、`tool_calls`、`reasoning_tokens`、`completion_tokens`、`first_shot_pass`。

---

## 内置真实数据实测示例

### 1. 四分项闭合体检（`examples/all16_step_vs_batch.jsonl`）

仓库附带了 6 个开源/国产推理模型在 3 套确定性公开基准上的 695 条脱敏配对日志（`BFCL` 30 题、`TravelPlanner-CE` 18 题、`TravelPlanner-Search` 18 题〔Kimi `n=17`〕，共 347 对）：

```text
Validated 695 records across 16 group(s): 347 matched pairs (step_by_step vs batched).
4-bucket timing closure verified on 695 records (max |residual| = 0.0016s).
```

### 2. 拦截“看似省 token 实则翻车”的返回格式改动（`raw` vs `compact`）

在合批场景下把工具返回压成精简 CSV（删掉每行城市/日期归属列，字符省掉 70%），实测中位耗时反慢 `+7.68s` 且通过数从 `9/9` 跌至 `5/9`，三门槛规则直接拦截：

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

### 3. 离线 `k` 探针模拟与适用边界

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

> **客观定位说明**：成对探针本质是**上线前的小规模影子回放 / 灰度校验**，而不是在线单题预测路由器。在推理模型高随机方差场景下，它擅长拦截明显掉分或明显变慢的高危方案（`k >= 3` 时留出集综合通过率持续高于固定分步与固定合批），但受单题随机波动限制，`k=8~10` 时命中事后最优的比例约 `60%`。若用于线上 trace，需先对抽样请求做**离线回放或旁路影子运行**以配对 `task_id`，并用业务结果一致性校验或线上健康信号映射为 `passed`。

---

## Python 代码直接调用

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

## 开源协议

[MIT License](LICENSE)
