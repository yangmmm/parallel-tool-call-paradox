# Parallel Tool Calls ≠ Faster Agents

**并行调用工具，Agent 未必更快。**

[English](README.md) | [中文说明](README_CN.md)

在一轮中并行调用多个工具，可以减少与模型往返的次数。但如果模型单轮思考更久、多调了不必要的工具，或在出错后反复重试，省下的时间就可能被抵消，端到端时延甚至会上升。即使任务最终通过，重试也可能掩盖首轮通过率的下降。

`parallel-tool-call-paradox` 是一个**单文件、零第三方依赖**的命令行工具与 Python 库（仅需 Python 3.9+ 标准库）。它对同一组任务的两种策略做配对比较，拆解各环节耗时，帮你在上线前判断新策略能否在保持通过率的同时降低端到端时延。

## 可以对比哪些策略

- **工具调用方式** — 逐步串行调用（`step_by_step`）与单轮并行调用多个工具（`batched`）
- **工具返回格式** — 原始表格（`raw`）、精简 CSV（`compact`）或详细 JSON（`verbose`）
- **思考预算与模型选择** — 不同的思考上限或不同的底层模型

---

## 核心特性

- **单文件零依赖**：将 [agent_call_probe.py](agent_call_probe.py) 拷贝到任意项目目录即可运行，不依赖第三方库。

- **最少 4 列数据即可运行**：支持 `.csv` 和 `.jsonl` 格式。只要提供以下 4 个字段，就能完成策略配对对比与切换判断：
  - `task_id`：题目编号（用于把同一道题的两种策略配对，例如 `1`）
  - `variant`：策略名称（区分原策略与候选策略，例如 `step_by_step` 表示分步、`batched` 表示合批）
  - `passed`：任务是否通过（`1` 或 `true` 表示通过，`0` 或 `false` 表示失败）
  - `t_e2e_s`：端到端总耗时，即从发起请求到输出最终结果的总秒数（例如 `132.65`）

  例如，对题 `1` 分别记录分步与合批的结果，最少只需两行：

  ```csv
  task_id,variant,passed,t_e2e_s
  1,step_by_step,1,164.08
  1,batched,1,132.65
  ```

  若日志还包含分阶段耗时、工具调用次数或 token 数，工具会自动启用下方的拆解与提醒功能。

- **拆解端到端耗时，核对各部分是否完整（`validate` 与 `ledger`）**：只看总耗时变化，无法判断时间花在哪个环节。提供细分耗时字段后，工具会将一次运行的总耗时拆为互不重叠的 4 个部分：
  1. **思考耗时（`t_think_s`）**：模型内部思考（`<think>` 阶段）花费的时间；
  2. **模型其他耗时（`t_non_think_s`）**：首包等待（TTFT）加上生成可见正文与工具参数的时间；
  3. **工具执行耗时（`t_tool_s`）**：调用搜索、查库、运行脚本等外部工具的等待时间；
  4. **出错重试耗时（`t_retry_s`）**：因格式错误、参数报错或输出截断触发重试所花的时间。

  `validate` 会逐条核对这 4 项相加是否等于总耗时 `t_e2e_s`（本仓库 695 条示例记录中最大误差为 `0.0016` 秒），确保没有漏记耗时，也没有重复计算首包等待。拆解完成后，`ledger` 会按每组对比的净结果给出 5 种归类：
  - `WORK_ELIMINATION`：减少调用的同时思考耗时也下降
  - `PARTIAL_TRANSFER`：思考耗时略有增加，但省下的调用开销更多，总耗时仍下降
  - `OVER_TRANSFER`：思考耗时增幅超过省下的开销，总耗时反而上升
  - `QUALITY_DROP`：候选策略的通过率明显下降
  - `CAPABILITY_FLOOR`：两种策略几乎都无法通过，应先改进模型或任务本身

- **按三条规则决定是否切换策略（`decide`）**：无需调参，在抽样配对题上**同时满足以下 3 个条件**时输出 `ADOPT`（采用候选策略），否则输出 `KEEP_BASELINE`（保留原策略）：
  1. **端到端耗时下降**：同一批题配对相减，耗时差的中位数低于阈值（默认 `< 0` 秒；采用中位数可避免个别极端慢题拉偏结果）；
  2. **通过数未下降**：候选策略通过的题数不少于原策略；
  3. **工具调用次数未大幅膨胀**：候选策略的平均工具调用次数不超过原策略的 `1.3` 倍（避免模型在缺少中间反馈时发出大量冗余查询；未记录工具次数时自动跳过）。

  若日志提供了对应字段，还会额外输出两项 `[WARN]` 提示（仅作提醒，不改变结论）：
  - **首轮一次通过数下降**：最终通过数未变，但无需重试、一次通过的题数减少；
  - **模型生成速度波动**：两次测试期间的中位输出速度（`tok/s`）偏差超过 25%，提示排查服务端负载波动对耗时对比的影响。

- **评估试跑样本量（`simulate`）**：基于已有的历史成对评测日志，反复随机抽取 `k` 道题（如 3、5、8 题）按上述规则决策，再用其余未见题目检验实际的耗时变化、通过率与选对比例，帮助确定上线前需要试跑多少道题。

---

## 快速开始

```bash
git clone https://github.com/yangmmm/parallel-tool-call-paradox.git
cd parallel-tool-call-paradox

# 1. 运行自带单元测试与 CLI 集成测试
python3 -m unittest discover -s tests -v

# 2. 校验 6 个推理模型 × 3 套公开基准的 695 条示例日志配对与耗时完整性
python3 agent_call_probe.py validate examples/all16_step_vs_batch.jsonl

# 3. 用最小 4 字段 CSV（5 道题）按三条规则判断是否切换策略
python3 agent_call_probe.py decide examples/minimal_5probes.csv

# 4. 查看全部 16 组（基准 × 模型）的分阶段耗时拆解
python3 agent_call_probe.py ledger examples/all16_step_vs_batch.jsonl

# 5. 模拟抽样题数 k=1,3,5,8,10 在留出题上的表现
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

### 1. 核对数据配对与 4 项耗时完整性（`examples/all16_step_vs_batch.jsonl`）

仓库附带了 6 个开源/国产推理模型在 3 套确定性公开基准上的 695 条脱敏配对日志（`BFCL` 30 题、`TravelPlanner-CE` 18 题、`TravelPlanner-Search` 18 题〔Kimi `n=17`〕，共 347 对）：

```text
Validated 695 records across 16 group(s): 347 matched pairs (step_by_step vs batched).
4-bucket timing closure verified on 695 records (max |residual| = 0.0016s).
```

### 2. 拦截“缩短返回反而变慢且降质”的格式改动（`raw` vs `compact`）

在合批场景下把工具返回压成精简 CSV（删掉每行城市/日期归属列，字符减少约 70%），实测中位耗时反慢 `+7.68s` 且通过数从 `9/9` 跌至 `5/9`，规则校验直接拦截：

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
