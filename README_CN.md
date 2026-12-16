# Parallel Tool Calls ≠ Faster Agents

**并行调用工具，Agent 未必更快。**

[English](README.md) | [中文说明](README_CN.md)

在一轮中并行调用多个工具，可以减少与模型往返的次数。但如果模型单轮思考更久、多调了不必要的工具，或在出错后反复重试，省下的时间就可能被抵消，端到端时延甚至会上升。即使任务最终通过，重试也可能掩盖首轮通过率的下降。

`parallel-tool-call-paradox` 是一个**单文件、零第三方依赖**的命令行工具与 Python 库（仅需 Python 3.9+ 标准库）。只用一列耗时数据，就能查看线上请求的时延分布。拿到两批日志后，可以比较上线前后的变化。如果同一批任务都跑过两种策略，还能逐题比较耗时，检查整体通过率是否下降。

## 适用场景与使用条件

无论手里只有一份线上耗时日志，还是有一套完整的成对评测集，只要能导出 CSV 或 JSONL，就可以按现有数据条件使用对应命令：

| 使用场景 | 使用条件（每条记录最少需要） | 对应命令 | 能解决什么问题 |
| :--- | :--- | :--- | :--- |
| **线上监控与慢请求排查** | 任意单批请求日志，含总耗时 `t_e2e_s`（补充细分耗时可拆解瓶颈） | `profile` | 查看均值、P50/P90/P99 与超时占比，定位慢在思考、首包、工具还是重试 |
| **上线前后观察 / 线上随机 A/B 对比** | 两批请求日志（题目和样本量可不同），含 `t_e2e_s`（同文件需加 `variant`） | `compare before.csv after.csv` 或 `compare runs.csv` | 对比中位数、长尾与通过率变化；因请求难度或负载可能不同，仅提示异常，**不给切换结论** |
| **模型选型与版本升级评估** | 同一批题跑了两个模型或新旧版本，含 4 列：`task_id`、`variant`、`passed`、`t_e2e_s` | `ledger`、`decide` | 逐题比较耗时与通过率，检查是否以掉分、首轮出错或工具调用膨胀换取提速 |
| **本地研发回归**（改 Prompt / 返回格式 / 思考预算） | 固定回归题集跑了改动前后两版，含上述 4 列 | `validate`、`ledger`、`decide` | 核对耗时记录完整性，按三条规则判断改动是否值得保留 |
| **CI / 发版自动化门禁** | 主分支基线日志 + 本次改动日志（同题集，含上述 4 列） | `decide --json` | 输出 `ADOPT` 放行或 `KEEP_BASELINE` 阻断，并指出具体未通过项 |
| **线上请求离线回放 / 影子测试** | 抽样线上请求在只读或沙箱环境重放，用结果一致性或无报错完成映射 `passed`（含上述 4 列） | `ledger`、`decide`、`simulate` | 在不影响线上用户的前提下验证新策略，并评估抽样题数是否足够 |

所有命令均支持 CSV、JSONL 与 `--json` 输出；只有包含 `passed` 的记录才参与通过率计算。

> **什么情况下不能用（或功能受限）**
> - **没有同题配对数据时**：只能用 `profile` 或 `compare` 观察耗时分布与前后差异，不能用 `decide` 自动判定是否切换策略；
> - **无法定义对错或一致性时**（如纯主观开放创作）：缺少可靠的 `passed` 字段时，只能做耗时拆解与分布分析，质量保护规则不生效；
> - **不做线上实时路由**：本工具面向离线评测、CI 门禁与上线前验证，不用于在生产请求链路中实时动态切换策略。

## 可以对比哪些策略

- **工具调用方式** — 逐步串行调用（`step_by_step`）与单轮并行调用多个工具（`batched`）
- **工具返回格式** — 原始表格（`raw`）、精简 CSV（`compact`）或详细 JSON（`verbose`）
- **思考预算与模型选择** — 不同的思考上限或不同的底层模型

---

## 核心特性

- **单文件零依赖**：将 [agent_call_probe.py](agent_call_probe.py) 拷贝到任意项目目录即可运行，不依赖第三方库。

- **单批日志分析（`profile`）** 统计请求数、平均耗时、P50、P90、P99 和超过时延阈值的请求数及占比。提供分阶段耗时后可查看各阶段均值和占比。提供 `tool_calls` 后可查看工具调用次数与端到端耗时的相关性。

- **非配对对比（`compare`）** 分别统计两批请求，再计算差值。平均耗时或分位数上升、慢请求占比增加、通过率下降时会给出提醒。任务难度、流量构成或服务负载变化也会影响结果，单凭这些差异无法确定原因，因此该命令不输出策略切换建议。

- **配对评测需要 4 个字段**。同一任务在两种策略下各有一条记录时，才能逐题比较。
  - `task_id`：题目编号（用于把同一道题的两种策略配对，例如 `1`）
  - `variant`：策略名称（区分原策略与候选策略，例如 `step_by_step` 表示分步、`batched` 表示合批）
  - `passed`：任务是否通过（`1` 或 `true` 表示通过，`0` 或 `false` 表示失败）
  - `t_e2e_s`：端到端总耗时，即从发起请求到输出最终结果的总秒数（例如 `132.65`）

  例如，对题 `1` 分别记录分步与合批的结果，最少只需两行：

  ```csv
  task_id,variant,passed,t_e2e_s
  1,step_by_step,1,98.79
  1,batched,1,52.87
  ```

  若日志还包含分阶段耗时、工具调用次数或 token 数，工具会自动启用相应的拆解与提醒功能。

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

# 查看一批请求中耗时超过 60 秒的比例
python3 agent_call_probe.py profile examples/after.csv --tail-s 60

# 对比两批不同的请求。第一个文件是基线，第二个是候选
python3 agent_call_probe.py compare examples/before.csv examples/after.csv

# 也可以在同一个文件中指定两种策略，按组查看结果
python3 agent_call_probe.py compare examples/all16_step_vs_batch.jsonl \
  --baseline step_by_step --candidate batched --group 'TP-Search|GLM-5.3-Flash'
```

### 如何读非配对结果

[before.csv](examples/before.csv) 和 [after.csv](examples/after.csv) 是两份演示用的单列数据，只包含 `t_e2e_s`。前一批有 5 条请求，后一批有 7 条。

| 指标 | 前一批 | 后一批 | 变化 |
| --- | ---: | ---: | ---: |
| 平均耗时 | 20 秒 | 21 秒 | +5% |
| P50 | 20 秒 | 10 秒 | −50% |
| P90 | 26.4 秒 | 42 秒 | +59.1% |
| 超过 60 秒的请求 | 0/5 | 1/7 | +14.29 个百分点 |

**中位数减半，P90 却上升了。** 后一批里有一条请求耗时 87 秒。样本很少，建议先检查这条慢请求，再用更多数据确认趋势。

- **统计口径**  每条有效记录都计入统计，包括重复的任务 ID。分位数在排序后的相邻观测值间线性插值。`--tail-s` 默认 60 秒，只有严格超过阈值的请求才计入长尾。
- **比较方向**  差值为候选减基线。端到端耗时的均值和分位数同时给出相对变化，基线为零时省略相对变化。占比变化用百分点（`pp`）表示。`compare` 的 P50 差值是两组中位数之差，`decide` 则先逐题相减再取中位数。
- **单文件选择**  `profile` 默认汇总所有记录，可用 `--variant batched` 筛选。单文件 `compare` 可以用 `--baseline` 和 `--candidate` 指定两种策略。恰好两种时，默认按 `step_by_step → batched`、`before → after` 或其他名称首次出现的顺序比较。超过两种时必须指定。
- **按任务难度分组**  将简单、复杂等标签写入 `group` 列。存在多个组时，两个命令都会给出总体和各组结果，也可用 `--group` 筛选。只在一侧出现的组保留该侧统计，不计算组内差值。
- **可选字段**  每项统计都显示有效样本数。某阶段的耗时占比等于记录了该阶段的请求中，阶段总耗时除以端到端总耗时。没有记录的字段不会按零计算。`tool_calls` 与耗时的 Pearson 相关系数在样本不足或任一变量恒定时显示为 `—`（JSON 中为 `null`）。

`--json` 输出中的 `overall` 表示总体，`groups` 表示分组结果。`compare` 在每个结果中分别列出 `baseline`、`candidate`、`delta` 和 `warnings`。

### 运行测试与配对评测

```bash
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

所有命令都会跳过 `infra_failed=true` 的记录。`profile` 和 `compare` 要求端到端耗时为非负有限数。以下四个字段仅在配对评测时全部必填。配对命令按 `(group, task_id, variant)` 保留最后一条有效记录，再按相同的 `group` 和 `task_id` 配对。

| 字段名 | 类型 | 含义 | 自动兼容的别名 |
| :--- | :--- | :--- | :--- |
| `task_id` | 字符串/整数 | 同一分组内的唯一题目 ID（用于策略配对） | `task_idx`, `instance_id`, `id` |
| `variant` | 字符串 | 策略名称（如 `step_by_step` / `batched`、`raw` / `compact`） | `mode`, `strategy` |
| `passed` | 布尔或 `0/1` | 确定性任务通过标记 | `pass`, `verified_pass`, `final_pass`, `solved` |
| `t_e2e_s` | 浮点数 | Agent 端到端耗时（秒） | `t_agent_e2e_s`, `latency_s` |

配对评测 CSV 示例节选自 [examples/minimal_5probes.csv](examples/minimal_5probes.csv)。

```csv
task_id,variant,passed,t_e2e_s
1,step_by_step,1,98.79
1,batched,1,52.87
121,step_by_step,1,134.22
121,batched,1,72.15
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

## 使用 Agent Skill（适配 AI 编程助手）

如果你的原始日志来自 Langfuse、OpenTelemetry 或自定义业务格式，可以直接把本仓库的 [skills/parallel-tool-call-paradox/SKILL.md](skills/parallel-tool-call-paradox/SKILL.md) 加载到支持 Agent Skills 的编程助手（如 Antigravity、Claude Code、Codex、Cursor）中，让它自动完成字段映射、调用 `agent_call_probe.py` 并按规范解读结果。

---

## Python 代码直接调用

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

## 开源协议

[MIT License](LICENSE)
