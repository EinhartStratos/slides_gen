# 模型排队适配改造方案

> 日期：2026-11-26（v3，评审意见已闭环，**已实施**）
> 目标：把 LLM 调用从 opencode 直连切换到 csas 模型排队代理（`/api/v3/chat/completions`）。
> 依据文档：[ref/ModelQueueFrontend.md](../ref/ModelQueueFrontend.md)、[ref/LlmRequestFlow.md](../ref/LlmRequestFlow.md)
> 实施状态：全部改造点已落地，241 个测试全过（含 32 个新增排队适配测试，见 `tests/test_llm_stream.py`）。

---

## 0. 结论先行

- 核心改造在 `app/infrastructure/llm/openai_like_client.py`，外加鉴权入口、配置和测试。
- 业务流程（规划、整页 SVG、单图 SVG、结构化生成）的编排逻辑**不需要改动**。
- 外网环境继续用 opencode 直连，内网用 csas 代理，**两种模式并存**，用配置开关切换。
- 明确不做的 3 件事：**取消排队接口**、**免排队直通（bypass_queue）**、**排队进度对外展示**。

v3 已确认的评审结论（不再变更）：

| 项 | 结论 |
|---|---|
| 上游鉴权 | `token` 和 `Authorization: Bearer` **两个头都传** |
| inbound 鉴权 | 前端传 `token` 头，本次一并改掉（兼容旧头） |
| 排队错误重试 | QUEUE_FULL / QUEUE_TIMEOUT 均 **1 / 3 / 5 分钟**退避，最多 3 次（后续观察是否统一拉长到 10 分钟） |
| 超时语义 | 「无响应帧计时」：收到任何帧都重置计时 |
| 非流式 | 需求预处理改流式，全链路流式 |
| `telemetry.userInput` | **置空**，不传 prompt |
| `telemetry.functionName` | **固定【技术方案生成】**，不按调用类型区分 |
| `pluginVersion` / `ideName` / `ideVersion` | **固定写死** |
| `telemetry.chatId` | **task_id**（同一任务归组，合适） |
| 思考开关字段名 | 内网 csas 用 `think`（传 `enable_thinking` 无效）；外网 opencode 用 `enable_thinking` |
| `x-opencode-session` 头 | **保留**，用 task_id 填写（opencode 只要求必须存在） |

---

## 1. 背景：现在的调用方式

### 1.1 当前调用链

```text
Agent 客户端                本服务                        上游模型
     │                        │                              │
     │  X-LLM-API-Key 头      │   Authorization: Bearer 头   │
     │ ─────────────────────► │ ───────────────────────────► │
     │                        │  {base}/v1/chat/completions  │
     │                        │  另带 x-opencode-session 头  │
```

- LLM 调用全部在服务端 `openai_like_client.py` 一个文件里。
- 共用 4 个业务入口：`plan_single_page`、`generate_page_svg`、`generate_diagram_svg`、`generate_page_content`（都走流式）。
- 另有 1 个**非流式**调用点：`requirement_preprocessor.py` 的需求预处理（`stream=False`）。
- 本地有全局并发信号量（默认 8），429 时指数退避重试。

### 1.2 目标调用链（内网 csas 模式）

```text
Agent 客户端/前端           本服务                        csas 排队代理
     │                        │                              │
     │     token 头           │   token 头 + Authorization 头 │
     │ ─────────────────────► │ ───────────────────────────► │
     │                        │  {base}/api/v3/chat/completions
     │                        │  请求体带 telemetry 来源标识  │
     │                        │              │
     │                        │              ▼
     │                        │        按模型全局 FIFO 排队
```

排队代理的行为要点：

- 模型并发打满时，请求进入 FIFO 队列等待，**不报错**。
- 排队期间流式接口推送 `queue_status` 进度事件（约每 20 秒一次心跳）。
- 队列满或排队超时才拒绝，流式通过 `queue_rejected` 事件告知。
- 排队是**服务端做的**，我们只需要正确解读它发回的信号。

---

## 2. 改造点总览

| # | 改造点 | 位置 | 必要性 |
|---|---|---|---|
| 1 | 双模式支持：`openai` / `csas` 配置开关 | `config.py` + `openai_like_client.py` | 必改 |
| 2 | csas 模式接口路径 `/api/v3/chat/completions` | `openai_like_client.py` `_api_url` | 必改 |
| 3 | 上游鉴权：`token` + `Authorization` 双头都传 | `_call_llm` | 必改 |
| 4 | inbound 鉴权：接受 `token` 头（兼容 `X-LLM-API-Key`） | `app/api/deps.py` | 必改 |
| 5 | `x-opencode-session` 头改填 task_id | `_call_llm` + 调用链透传 task_id | 必改 |
| 6 | 流式 SSE 按规范分帧解析，识别具名事件 | `_call_stream` | 必改（核心） |
| 7 | 排队异常类型 + 1/3/5 分钟分档重试 | `openai_like_client.py` + 各业务方法 | 必改 |
| 8 | 全部改走流式（需求预处理 `stream=True`） | `requirement_preprocessor.py` | 必改 |
| 9 | 超时语义核实为「无帧计时」并调值 | `config.py` / `.env` | 必改 |
| 10 | 请求体加 `telemetry` 来源标识 | `_call_llm` + 调用链透传 task_id | 必改 |
| 11 | 错误日志带 `traceId` + `requestId` | `_call_stream` / `_call_non_stream` | 建议 |
| 12 | 单元测试覆盖新解析与重试逻辑 | `tests/` | 必改 |
| 13 | `scripts/test_llm.py` 连通性验证 | `scripts/test_llm.py` | 必改 |

---

## 3. 逐条改造说明

### 3.1 双模式支持（必改）

外网连不上 csas 地址（`81.89.182.150` / `82.186.176.202:9098` 等），外网开发测试继续用 opencode 直连。因此代码要**同时支持两种上游**，用配置开关切换：

```ini
# .env 新增
LLM_API_STYLE=openai    # 外网默认：opencode 直连（现状行为）
#LLM_API_STYLE=csas     # 内网：csas 排队代理
```

开关控制的差异点：

| 行为 | `openai` 模式 | `csas` 模式 |
|---|---|---|
| URL 拼接 | `{base}/v1/chat/completions`（现状） | `{base}/api/v3/chat/completions` |
| `telemetry` 字段 | 不带 | 带（见 §3.10） |
| 思考开关字段名 | `enable_thinking` | `think`（**内网传 `enable_thinking` 无效，已确认**） |
| SSE 排队事件解析 | 开启但天然不出现（无影响） | 开启并生效 |
| 排队错误重试 | 天然不触发 | 生效 |

以下行为**两种模式一致**，无需分支：

- `token` + `Authorization: Bearer` 双头都传（opencode 忽略多余的头，无副作用）。
- `x-opencode-session` 头两种模式都传，值填 task_id（见 §3.4）。
- SSE 分帧解析逻辑统一（opencode 没有具名事件，解析结果与现状等价）。

### 3.2 上游鉴权双头（必改）

| 方向 | 现状 | 改后 |
|---|---|---|
| 本服务 → 上游 | `Authorization: Bearer {api_key}` | **同时**传 `token: {api_key}` 和 `Authorization: Bearer {api_key}` |
| 客户端 → 本服务 | `X-LLM-API-Key` 头 | 改为 `token` 头（见 §3.3） |

`api_key` 值本身不变，还是同一把 key，只是放进头里透传。

### 3.3 inbound 鉴权改 token（必改）

前端实际传的是 `token` 头，之前靠在内网手动改代码适配，本次一并改掉：

- `app/api/deps.py`：`get_api_key` / `get_optional_api_key` 改为读 `token` 头。
- **兼容处理**：同时保留读 `X-LLM-API-Key` 作为兜底（两个头任一个有效即可，`token` 优先）。这样现有 skill 脚本、测试、文档示例不会立刻全部失效，可以后续逐步迁移。
- 同步更新点：
  - `tests/conftest.py` 的 `auth_headers` fixture 改用 `token`。
  - `scripts/run_real_case.py` 的 `HEADERS` 改用 `token`。
  - `.agents/skills/slides-gen/scripts/slides_client.js` 改用 `token` 头。
  - `docs/api_reference.md` 的请求头说明批量替换。

`api_key` 兼任租户标识（私有模板、任务归属隔离）的逻辑不受影响——值没变，只是头的名字变了。

### 3.4 x-opencode-session 头填 task_id（必改）

已确认：opencode 只要求这个头**必须存在**，不关心内容。因此不删除，改为填 **task_id**：

- 值取当前任务的 task_id（沿调用链透传，与 §3.10 共用同一套透传）。
- 没有 task_id 上下文的调用（如需求预处理）填本次请求的 requestId 兜底——反正是必生成值，且比固定字符串更有排障价值。
- 两种模式都传：opencode 需要它存在；csas 多一个无害的头，且同样有排障价值。

### 3.5 流式解析重写（核心改造）

**这是最重要的一处**。现状 `_call_stream` 按行扫描 `data: ` 前缀，存在一个隐患：

```text
queue_rejected 事件长这样：
    event:queue_rejected
    data:{"error":{"code":"QUEUE_TIMEOUT","message":"排队等待超时"}}

现状解析逻辑只看到 data 行 → 按 OpenAI 格式找 choices → 找不到 → 静默跳过
→ 最终返回空字符串 → 上层以为「模型没生成出内容」→ 重试 3 次
→ 每次重试都重新排队 → 越忙越挤，放大拥塞
```

需要按 SSE 规范重写解析：

| 帧类型 | 识别方式 | 处理方式 |
|---|---|---|
| `event:queue_status` | 具名事件 | 记日志（排队位置、队列长度），不当内容处理 |
| `event:queue_rejected` | 具名事件 | 抛出专门的排队异常，按错误码分档 |
| 无名事件 `data:` | 原有逻辑 | 照旧提取 `choices[0].delta.content` |
| `data: [DONE]` | 结束标记 | 照旧结束 |

解析规则的变化：

- 以**空行**为帧分隔符，不再按单行扫描。
- 帧内解析 `event:` 行和 `data:` 行，多行 `data:` 拼接。
- 排队位置变化时打 INFO 日志，方便排查「为什么生成慢」。

另外要识别**流内上游错误**：流式模式下上游出错也是 HTTP 200，错误以 `data:{"error":{"code":"UPSTREAM_STREAM_ERROR"...}}` 形式混在数据帧里，需要识别并按失败处理，不能当成正常内容拼进结果。

### 3.6 排队异常与重试分档（必改）

新增专门的异常类型（如 `LlmQueueError`），携带错误码。重试策略：

| 错误码 | 出现方式 | 含义 | 重试策略 |
|---|---|---|---|
| `QUEUE_FULL` | 流式流内 / 非流式 429 | 队列已满 | **1 / 3 / 5 分钟**退避重试，最多 3 次 |
| `QUEUE_TIMEOUT` | 流式流内 / 非流式 408 | 排队等太久被踢出 | **1 / 3 / 5 分钟后重新排队**，最多 3 次 |
| `QUEUE_CANCELLED` | 流式流内 / 非流式 409 | 被主动取消 | 我们不会触发（不用 cancel），防御性按不重试处理 |
| `UPSTREAM_STREAM_ERROR` | 流式数据帧内 | 上游流式失败 | 退避重试（同现有网络错误逻辑，秒级） |
| `UPSTREAM_TIMEOUT` | 非流式 504 / 流式流内 | 上游超时 | 退避重试（秒级） |

实施要点：

- 分钟级退避放在**业务方法的重试循环**里（`plan_single_page` 等现有的 3 次循环），**不**放在 `_call_llm` 内部。原因：`_call_llm` 内部持有全局信号量，若在内部睡几分钟会白白占住本地并发槽；业务层 sleep 时信号量已释放，其他页可以继续干活。
- 业务方法 catch 到 `LlmQueueError` 时按分钟级等待，其他异常维持现有 `2*attempt` 秒级等待。
- 分钟级退避加随机抖动（±20%），避免多页同时被拒后又在同一时刻一起重新排队（惊群）。
- 代价提示：一页最坏情况下排队重试等待约 9 分钟（1+3+5），多页并行时任务整体时长会显著拉长。**已确认可接受**，先按此观察，后续如需统一拉长到 10 分钟再调配置。

### 3.7 全部改走流式（必改）

排查结果：

| 调用点 | 现状 | 处理 |
|---|---|---|
| `plan_single_page` | 流式 | 不变 |
| `generate_page_svg` | 流式 | 不变 |
| `generate_diagram_svg` | 流式 | 不变 |
| `generate_page_content` | 流式 | 不变 |
| `requirement_preprocessor.py` 需求预处理 | **非流式** | **改流式** |
| `scripts/test_llm.py` 第 5 项裸调用 | 非流式 | 测试脚本保留非流式做对比验证即可 |

为什么必须改：非流式请求在排队期间**完全没有心跳帧**，连接纯挂起，挂起时长 = 排队等待 + 上游生成，可能远超任何合理的读超时。流式有 20 秒心跳续命，配合「无帧计时」语义（§3.8）可以无限排队。

预处理改流式对调用方**透明**：`_call_llm` 本来就是拼接全部内容后一次性返回字符串，预处理的解析逻辑不用动。

### 3.8 超时语义：无响应帧计时（必改）

按已确认的语义：

```text
LLM_TIMEOUT_SECONDS 只约束「完全没收到任何帧」的时长。
收到任何一帧（queue_status 心跳、模型内容 delta）都重新计时。
总耗时不设上限——排队 20 分钟也行，只要心跳在来。
```

这个语义已在 httpcore2 源码层面**证实**（`httpcore2/_backends/sync.py`）：每次 `recv()` 前重新 `settimeout(timeout)`，超时只约束「等待下一个数据块」的时长，全链路无总时长概念。

```python
# httpcore2/_backends/sync.py 实证片段
def read(self, max_bytes, timeout=None):
    self._sock.settimeout(timeout)   # 每次 recv 前重新设置
    return self._sock.recv(max_bytes)
```

实施时要做的事：

1. ~~写个小测试实证~~ → 已由源码确认，无需测试。
2. 确认 `_call_non_stream` 在全部改流式后只剩兜底用途，其超时风险自然消解。
3. 取值：需要覆盖的最长静默空窗 = 排队放行后到首个 token 的上游处理时间（TTFT）。心跳间隔才 20 秒不构成压力，TTFT 才是变数。已从 120 秒调到 **300 秒**（`.env` 的 `LLM_TIMEOUT_SECONDS`）。

### 3.9 本地并发信号量：保持现状（设计决策，不改代码）

排队期间请求挂起并持有本地信号量槽位，会不会浪费？结论：**保持现状，反而是对的**。

- 本地信号量压着，最多只有 8 个请求进上游队列，天然防止打爆上游队列上限（`maxQueueSize`），减少 `QUEUE_FULL`。
- 即使放开本地并发，上游也只会让更多请求排队，总吞吐不变。
- 分钟级退避放在业务层后（§3.6），被拒的请求会释放槽位，只有「正在排队或正在生成」的请求占槽，是合理状态。

`MAX_LLM_CONCURRENCY` 数值后续按实测调整，本次不改。

### 3.10 telemetry 来源标识（必改）

请求体加 `telemetry` 字段（仅 csas 模式），取值按已确认方案：

```json
{
  "model": "...",
  "messages": [...],
  "telemetry": {
    "requestId": "每次 LLM 调用生成一个 uuid",
    "chatId": "task_id（任务级标识，同一任务的多次调用共享）",
    "name": "",
    "pluginVersion": "2.6.0",
    "userInput": "",
    "chatType": "2",
    "extraInfo": {"type": "chat", "skipForm": true, "answeredSlots": null, "formCount": 0},
    "functionName": "技术方案生成",
    "ideName": "web",
    "ideVersion": "1.0"
  }
}
```

字段取值（已全部确认）：

| 字段 | 取值 |
|---|---|
| `requestId` | 每次调用新生成的 uuid，报障定位用 |
| `chatId` | **task_id**，同一任务的所有 LLM 调用归为一组；无 task_id 上下文时（需求预处理）用 generation_id 或单独 uuid 兜底 |
| `functionName` | **固定【技术方案生成】**，不按调用类型区分，不填其他内容 |
| `userInput` | **固定空字符串**，不传 prompt |
| `pluginVersion` / `ideName` / `ideVersion` | **固定写死**：`2.6.0` / `web` / `1.0`（照抄内网版本形状） |
| `chatType` / `extraInfo` / `name` | 照抄内网版本形状，保持后端解析兼容 |

实施难点：**task_id 透传**。现状调用链 `orchestration_service → slide_generation_service → llm client` 不带 task_id。需要在 `BasePageGenerationClient` 的 4 个方法上加可选参数（如 `task_id: str | None = None`），沿链透传。Mock 客户端和测试因参数可选而不受影响。这套透传同时供 `telemetry.chatId` 和 `x-opencode-session` 头使用。

### 3.11 错误日志带 traceId / requestId（建议）

代理返回的错误体带 `traceId`（服务端链路追踪 ID）。排队失败、上游失败时把 `traceId` 和我们自产的 `requestId` 一起打进日志，报障时两个 ID 都提供，双向对齐。

### 3.12 `.env` 配置更新

```ini
# 外网：保持现状不变，继续 opencode 直连
HOST=https://opencode.ai/...
BASIC_MODEL=deepseek-v4-flash
LLM_API_STYLE=openai
LLM_TIMEOUT_SECONDS=300

# 内网部署时改这几项（部署文档说明）：
#HOST=http://82.187.34.98/aicoding        # 生产网关，或测试网关/直连地址
#LLM_API_STYLE=csas
#BASIC_MODEL=<csas 上的模型 key>          # 你到内网手动确认
```

`BASIC_MODEL` 在外网保持 `deepseek-v4-flash` 用于测试，内网模型名由你部署时手动调整。

---

## 4. 明确不做的部分

| 事项 | 不做的原因 |
|---|---|
| 取消排队接口（`/api/v3/chat/completions/cancel`） | 已确认：任务取消功能本身不完善，前端也不支持取消。排队中的请求就让它自然超时或放行 |
| 免排队直通（`bypass_queue`） | 那是给 IDE 代码补全等低延迟交互场景的。PPT 生成是离线批处理，排队正是我们需要的行为 |
| 排队进度对外展示 | `queue_status` 只进服务端日志。本服务对上游是后台批处理，没有需要实时展示排队进度的用户界面；任务进度仍按页粒度汇报 |
| 业务流程改动 | 4 个业务方法的编排逻辑、prompt、并发结构都不动 |

---

## 5. 风险与联调验证项

以下事项需要联调验证：

| 项 | 我们的用途 | 风险 |
|---|---|---|
| `response_format: {"type": "json_object"}` | 规划和结构化生成强制 JSON 输出 | 若不透传，模型可能输出带 markdown 包装的 JSON，现有解析有兜底但成功率下降 |
| `telemetry` 字段 | 来源标识 | 后端对字段形状是否有强校验（按内网已跑通的版本照抄，风险低） |
| `temperature` | 固定 0.2 | 大概率透传，低风险 |
| httpx2 流式读超时 | 无帧计时语义 | 需实证确认为「两次收帧间隔」而非总时长 |

验证方式：改造完成后先跑 `scripts/test_llm.py`（覆盖规划、整页 SVG、单图 SVG、结构化、裸调用 5 个场景），再跑一个真实小任务。

---

## 6. 测试改造点

| 测试 | 内容 |
|---|---|
| SSE 分帧解析单测 | 用构造的 SSE 文本验证：`queue_status` 正确跳过、`queue_rejected` 抛出正确异常码、多行 data 拼接、`[DONE]` 收尾、流内 error 帧识别 |
| 重试分档单测 | mock 出 `QUEUE_FULL` / `QUEUE_TIMEOUT`，验证走分钟级退避；普通错误维持秒级 |
| httpx2 超时语义验证 | 实证流式 read timeout 为无帧计时 |
| inbound token 头测试 | `token` 与 `X-LLM-API-Key` 两头分别/同时传时的鉴权行为 |
| telemetry 形状单测 | 验证 csas 模式请求体含固定值 telemetry，openai 模式不含 |
| 全量回归 | `.venv\Scripts\python.exe -m pytest tests/ --tb=short` |
| 真实连通性 | `scripts/test_llm.py`（外网 openai 模式回归 + 内网 csas 模式验证） |

`tests/conftest.py` 的 `MockPageGenerationClient` 不走真实 HTTP，大部分现有测试不受影响；但 `auth_headers` fixture 要改，涉及鉴权的测试需同步更新。

---

## 7. 改造影响面汇总

| 文件 | 改动类型 |
|---|---|
| `app/infrastructure/llm/openai_like_client.py` | 主要改动：URL 双模式、双头鉴权、SSE 解析、异常、telemetry、session 头填 task_id |
| `app/infrastructure/llm/exceptions.py`（新增） | 新增排队异常类型 |
| `app/infrastructure/llm/base.py` | 4 个接口方法加可选 `task_id` 参数 |
| `app/core/config.py` | 新增 `llm_api_style` 配置项 |
| `app/api/deps.py` | inbound 鉴权读 `token` 头（兼容旧头） |
| `app/services/slide_generation_service.py` / `pptx_builder_service.py` / `orchestration_service.py` | task_id 沿链透传（仅加参传递，无逻辑变化） |
| `app/services/requirement_preprocessor.py` | `stream=False` → `True` |
| `.env` | 新增 `LLM_API_STYLE`；`LLM_TIMEOUT_SECONDS` 调 300 |
| `tests/conftest.py` + 新增 `tests/test_llm_stream.py` | fixture 改 token 头；SSE/重试单测 |
| `scripts/test_llm.py` | 输出补充打印 requestId |
| `scripts/run_real_case.py` | 请求头改 token |
| `.agents/skills/slides-gen/scripts/slides_client.js` | 请求头改 token |
| `docs/api_reference.md` | inbound 请求头说明更新 |
| `AGENTS.md` | 第 4.1 节补「LLM 走 csas 排队代理（双模式）」说明 |

---

## 8. 建议实施顺序

```mermaid
flowchart TD
    A(["开始"]) --> B("加 LLM_API_STYLE 配置与双模式 URL")
    B --> C("双头鉴权 + inbound token 改造")
    C --> D("task_id 沿链透传")
    D --> E("重写 SSE 分帧解析")
    E --> F("排队异常与分钟级重试分档")
    F --> G("telemetry 字段 + session 头填 task_id")
    G --> H("预处理改流式")
    H --> I("补单元测试并跑全量回归")
    I --> J("外网 openai 模式回归验证")
    J --> K{"test_llm.py 连通？"}
    K -- "否" --> L("排查修偏") --> I
    K -- "是" --> M(["完成，内网部署时切 csas 模式联调"])
```

---

## 9. 遗留观察项（不阻塞实施）

1. **退避时长**：1/3/5 分钟先上线观察，若 QUEUE_FULL 仍频繁，再考虑统一拉长到 10 分钟（到时只需调常量）。
2. **`MAX_LLM_CONCURRENCY`**：内网切 csas 后按实测吞吐决定是否调大本地并发。
3. **`response_format` 透传**：内网联调时确认 csas 是否支持 JSON 强制输出，不支持则需加强解析兜底。
