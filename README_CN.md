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

- **单文件零依赖**：把 [agent_call_probe.py](agent_call_probe.py) 直接拷到项目目录即可运行，不依赖任何第三方库。

- **最少 4 列数据就能跑通**：支持 `.csv` 和 `.jsonl` 两种格式。只要提供下面 4 个字段，就能完成配对对比和上线判断：
  - `task_id`：题目编号（用来把同一道题的两种跑法配成一对，比如 `1`）
  - `variant`：策略名称（用来区分旧策略和新策略，比如 `step_by_step` 表示分步、`batched` 表示合批）
  - `passed`：这道题最终做没做对（`1` 或 `true` 表示通过，`0` 或 `false` 表示失败）
  - `t_e2e_s`：端到端总耗时，即从发问到输出最终答案一共等了多少秒（比如 `132.65`）

  例如，同一道题 `1` 分别跑了分步和合批，最少只需要记这两行：

  ```csv
  task_id,variant,passed,t_e2e_s
  1,step_by_step,1,164.08
  1,batched,1,132.65
  ```

  如果日志里还记录了分环节耗时、工具调用次数或 token 数，工具会自动解锁下面的拆账和告警功能。

- **把总耗时拆成 4 笔对得上的账（`validate` 与 `ledger`）**：只看总耗时变快或变慢，看不出时间到底花在了哪。只要日志里补充了细分耗时，工具就会把一次运行的总时间拆成互不重叠的 4 项：
  1. **思考耗时（`t_think_s`）**：模型内部思考（`<think>` 阶段）一共花了多久；
  2. **模型其他耗时（`t_non_think_s`）**：等模型吐出第一个字（首包等待 TTFT）加上输出可见正文和工具参数花了多久；
  3. **工具执行耗时（`t_tool_s`）**：调搜索、查库、跑脚本等外部工具真正等了多久；
  4. **出错重试耗时（`t_retry_s`）**：因格式不对、参数报错或超长截断触发补救重试花了多久。

  所谓“**对得上（闭合校验）**”，就是 `validate` 会逐条检查这 4 笔时间加起来是否等于总耗时 `t_e2e_s`（本仓库自带的 695 条示例记录中，最大误差仅 `0.0016` 秒），确保既没漏算某段等待，也没把首包等待重复算两遍。拆完账后，`ledger` 会按净结果给每组对比贴上 5 种结论之一：
  - `WORK_ELIMINATION`（省去重复思考，耗时和思考一起降）
  - `PARTIAL_TRANSFER`（思考略涨，但省下的调用开销更多，总耗时仍下降）
  - `OVER_TRANSFER`（思考暴涨超过省下的时间，总耗时反而变慢）
  - `QUALITY_DROP`（新策略通过率明显下滑）
  - `CAPABILITY_FLOOR`（两种策略几乎都做不对，应先换模型或改任务，不必纠结耗时）

- **三条硬门槛直接拍板（`decide`）**：不需要调参，在抽样配对题上**同时满足以下 3 条**才建议切换新策略（`ADOPT`），只要有一条不达标就保留旧策略（`KEEP_BASELINE`）：
  1. **确实变快了**：同一批题配对相减，耗时差的中位数小于预设门槛（默认 `< 0` 秒；用中位数而不是平均值，避免一两道极端慢题带偏判断）；
  2. **通过数没掉**：新策略做对的题数不少于旧策略；
  3. **没靠瞎调工具硬凑**：新策略的平均工具调用次数没暴涨（默认不超过旧策略的 `1.3` 倍，防止模型少了中间反馈就把一堆无关查询一次性全发出去；日志没记工具次数时自动跳过）。

  另外，只要日志提供了对应字段，工具还会主动提醒两类容易被忽略的隐患（以 `[WARN]` 标出，不直接拦截）：
  - **一次做对率下滑**：最终通过数看似没掉，但首次出手零报错直接通过的题数变少了（说明是靠报错后重试兜底撑住的）；
  - **接口速度波动**：两次测试期间模型的吐字速度（`tok/s`）相差超过 25%，提醒排查是不是服务端变卡干扰了耗时对比。

- **帮团队定“上线前该抽几道题试跑”（`simulate`）**：如果你手里已经有历史成对评测日志，工具会反复随机抽出 `k` 道题（比如 3 题、5 题、8 题）按上面三条门槛做决定，再拿剩下的未见题目检验实际省了多少时间、通过率有没有掉、选对的概率有多高，帮你权衡试跑成本和准确度。

---

## 快速开始

```bash
git clone https://github.com/yangmmm/parallel-tool-call-paradox.git
cd parallel-tool-call-paradox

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
