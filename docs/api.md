# API 接口文档（API Reference）

> 后端：FastAPI（`api.main:app`），默认端口 `8000`。
> 运行后访问 **http://localhost:8000/docs** 可查看自动生成的 OpenAPI / Swagger 文档。
> 前端开发端口为 **`5173`**（`frontend/vite.config.ts` 的 `server.port`，`/api` 反代到 `:8000`），
> Docker 部署时前端由 nginx 暴露 **`8511`**——文档与脚本里出现的都不是 `3000`。
> 所有流式接口使用 **Server-Sent Events (SSE)**，事件体为 JSON 格式的 `AgentEvent`。

---

## 通用约定

### AgentEvent（SSE data 载荷）

```json
{
  "type": "session | route | thinking | message | tool_start | tool_end | plan | step | replan | report | question | evidence | error | done | handoff_suggested | handoff_created | handoff_human_service",
  "agent": "conversation | diagnostic | knowledge | orchestrator",
  "content": "文本/Markdown 内容",
  "data": { "tool": "...", "args": {}, "conversation_id": "...", "user_id": "...", "...": "..." }
}
```

> 事件类型共 17 种（`agent/events.py::VALID_EVENT_TYPES`）。
> `handoff_suggested / handoff_created / handoff_human_service / question / report / error / done`
> 属于不可丢弃事件（`NON_DROPPABLE_EVENT_TYPES`）；`session` 走业务队列，保证首帧送达。

> 流式响应的**首个事件固定为 `session`**，`data` 携带 `conversation_id` 与
> `user_id`，前端保存后可在后续请求中回传以延续多轮上下文。

### SSE 格式

```
event: message
data: {"type": "message", "agent": "conversation", "content": "..."}

event: message
data: {"type": "done", "agent": "conversation", "content": ""}
```

- 每个事件以 `event: message` 下发，`data` 为上述 JSON 字符串。
- 流以 `type: "done"` 的事件结束。

---

## 1. 健康检查

`GET /api/health`

返回服务状态与当前配置。

**响应示例**

```json
{
  "status": "ok",
  "model": "deepseek-v4-flash",
  "embedding": "D:\\ai_models\\...",
  "reranker_enabled": true
}
```

---

## 2. 对话（客服问答，SSE）

`POST /api/chat`

**请求体（ChatRequest）**

```json
{
  "query": "怎么清理滤网？",
  "history": [
    {"role": "user", "content": "上次的滤网"},
    {"role": "assistant", "content": "用软布擦拭即可"}
  ],
  "mode": "conversation",   // 可选，强制路由："conversation" | "diagnostic"
  "user_id": "1001",        // 可选，演示用户；未传时使用默认演示用户 1001
  "conversation_id": "conv-xxx"  // 可选，会话标识；未传时服务端新建会话
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `query` | string | 本轮用户提问（必填） |
| `history` | list[dict] \| null | 多轮记忆，每条含 `role` 与 `content`（未携带 `conversation_id` 时使用） |
| `mode` | string \| null | 强制路由；不填则由 Orchestrator 自动判断 |
| `user_id` | string \| null | 演示用户标识；未传时使用默认演示用户 `1001`（不再随机生成） |
| `conversation_id` | string \| null | 会话标识；未传时服务端新建并在响应中返回；归属其他用户时返回 403 |

**响应**：`text/event-stream`，首个事件为 `session`（`conversation_id` / `user_id`），
随后逐事件推送 `AgentEvent`（`tool_start` / `message` / `done` 等）。

> 携带 `conversation_id` 时，历史以**服务端会话**为准（`history` 被忽略）；
> 未携带时沿用客户端 `history`（旧客户端格式完全兼容），并自动新建会话。

---

## 3. 诊断（设备诊断，SSE）

`POST /api/diagnose`

**请求体（DiagnoseRequest）**

```json
{
  "query": "最近清洁效率很低，而且经常报告边刷被卡住",
  "user_id": "1001",
  "conversation_id": "conv-xxx",
  "diagnosis_id": "diag-xxx",
  "expected_version": 3,
  "answers": [{"slot": "model", "value": "X1 Omni"}],
  "client_message_id": "6f1c2a9e-7b3d-4c1a-9f2e-1a2b3c4d5e6f"
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `query` | string | 故障描述（新建诊断时必填；恢复诊断时可传空串） |
| `user_id` | string \| null | 演示用户标识；未传时使用默认演示用户 `1001` |
| `conversation_id` | string \| null | 会话标识；未传时新建；归属其他用户时返回 403。恢复诊断时可省略：以 SQLite 诊断记录的归属会话为准（重启后内存会话丢失也能续接） |
| `diagnosis_id` | string \| null | 恢复指定诊断；不存在或归属不符统一 404 |
| `expected_version` | int \| null | 乐观并发控制；与当前版本不一致返回 409 + `current_version` |
| `answers` | list \| null | 回答上一次 `question` 事件中的槽位：`[{"slot": "...", "value": "..."}]` |
| `client_message_id` | string \| null | 客户端幂等键：新建按 `(user_id, client_message_id)` 去重（首轮无 `conversation_id` 重试不会重复建诊断）；恢复按 `(diagnosis_id, client_message_id)` 去重。同键不同内容返回 `409 IDEMPOTENCY_KEY_CONFLICT` |

**响应**：`text/event-stream`，首个事件为 `session`（`conversation_id` / `user_id` /
`diagnosis_id` / `status` / `version`），随后按需推送：

- `question`：信息不足，本轮暂停并等待用户补充（`data` 含 `question_id` / `slots` / `question`）
- `plan`：排查计划（步骤列表）
- `evidence`：证据引用（`evidence_id` / `kind` / `source` / `available`；`available=false` 表示工具或知识不可用，不得当作已确认事实）
- `step`：每一步执行结果与所调用的工具
- `replan`：continue / replan / end 决策
- `report`：最终 Markdown 诊断报告（末尾附「证据与缺口（系统核对）」）
- `error`：安全错误文案 + `error_code` + `request_id`
- `done`：结束事件（执行流的 `data` 含最终 `status` / `version` / `outcome`；不带 `answers` 的恢复重放
  只重放 `status` / `version`，不伪造 `outcome`）

状态机：`created → running → waiting_user → running → … → completed | failed | handed_off | cancelled`。

**执行结局（outcome）语义**（与 `status` 并存，`GET` 的 `execution` 字段返回）：

| outcome | 触发 | 落库状态 / 错误码 | 能否续接 |
|---------|------|------------------|----------|
| `completed` | 正常产出报告并结束 | `completed` | 否 |
| `waiting_user` | 信息不足暂停，需用户补参 | `waiting_user` | 是（带 `answers`） |
| `handed_off` | 已转人工（工单创建成功） | `handed_off` | 否 |
| `cancelled` | 用户调用取消接口 | `cancelled` | 否 |
| `failed` | 执行异常 | `failed / INTERNAL_ERROR` | 否 |
| `interrupted` | 客户端断开 / 执行线程失联 | `failed / DIAGNOSIS_STREAM_ABORTED` | 否（重新发起） |

- **客户端断开不会停在 `running`**：SSE 在 `done` 之前断开时，服务端立即按已产出内容收尾
  （已追问 → `waiting_user`；已报告 → `completed`；已建工单 → `handed_off`；否则 `interrupted`），
  迟到的执行线程再收尾会被忽略，不会覆盖已落库的终态。
- **失联接管**：执行期间最多每 20s 心跳续租（租约 `DIAGNOSIS_RUN_LEASE_SECONDS`，默认 600s）；
  超过租约没有心跳的 `running` 会在下一次恢复请求时按 `interrupted` 收尾并由该请求接管，
  不再永久返回 `409 DIAGNOSIS_BUSY`。
- 服务重启时残留的 `running` 会置为 `failed/SERVICE_RESTARTED`，不会伪造完成。

**补参重新取证**：缺错误码等参数而暂停时，待执行步骤保留在 `pending_steps`（`GET` 中可见
`pending_action`），用户补参后按槽位回填参数、真正重新调用原工具；用户明确表示“记不清/没有”
时不反复追问，改为知识库检索做替代取证（证据里标 `substituted_for`），不会直接生成空报告。

`waiting_user` 时携带 `diagnosis_id` + `expected_version` + `answers` 可继续同一条诊断，
不重复执行已完成步骤。不带 `answers` 的恢复请求会重放当前状态（`question` / `report` / `done`）。
诊断状态持久化在 SQLite（`DIAGNOSIS_DB_PATH`，默认 `data/diagnosis_state.db`）；
服务重启时残留的 `running` 会置为 `failed/SERVICE_RESTARTED`，不会伪造完成。
**重启后续接**：`waiting_user` 诊断的归属以 SQLite 记录为准，不依赖进程内存会话——
重启后携带同一条 `diagnosis_id`（可省略 `conversation_id`）即可续接，返回的
`conversation_id` 仍是原会话标识；内存里若还存在同名会话但归属他人，一律拒绝，
不会把诊断改挂到他人会话下。

**状态查询（只读）**

`GET /api/diagnose/{diagnosis_id}?user_id=1001`

返回 `diagnosis_id` / `conversation_id` / `user_id` / `status` / `version` /
`pending_question` / `pending_action` / `evidence` / `report` / `report_outline` /
`execution` / `last_interrupt` / `ticket_id` / `error_code` 等快照字段，
不返回会话历史原文、原始工具响应或任何凭证。归属不符与不存在统一 `404 DIAGNOSIS_NOT_FOUND`。

**报告结构（`report` 与 `report_outline`）**

`report` 固定分段：`已确认事实（有证据支撑）` → `分析与假设（未经实时数据验证）` →
`数据缺口` → `处置建议` → 系统小节 `证据与缺口（系统核对）`。
- 事实区只包含「用户提供的槽位」与 `available=true` 的证据，每条带 `[evidence_id]`；
- 模型输出整体降级为假设，不得进入事实区；无可用证据时明确写明“故障原因尚未确认”；
- `report_outline` 是同内容的结构化形态：`facts`（`text` / `source` / `evidence_ids`）、
  `assumptions`（`text` / `evidence_ids` / `verified=false`）、`gaps`、`evidence_ids`、
  `evidence_available`，可直接供工单摘要与模型再读。

**取消**

`POST /api/diagnose/{diagnosis_id}/cancel?user_id=1001`，请求体 `{"expected_version": 3}`（可选）。
取消后状态 `cancelled`，幂等；终态诊断不再接受恢复。

诊断错误码：`404 DIAGNOSIS_NOT_FOUND`（不存在 / 归属不符）、`409 DIAGNOSIS_BUSY`（执行中）、
`409 DIAGNOSIS_TERMINAL`（已结束）、`409 DIAGNOSIS_VERSION_CONFLICT`（版本不符，带 `current_version`）、
`409 IDEMPOTENCY_KEY_CONFLICT`（同一幂等键对应了不同请求内容）；
`GET` 快照中的 `error_code` 还可能是 `DIAGNOSIS_STREAM_ABORTED`（客户端断开导致执行中断）、
`SERVICE_RESTARTED`（执行中进程重启）、`INTERNAL_ERROR`（执行异常）。

诊断链路经 MCP Client/Server 工具层查询**模拟设备状态与运行日志**（底层为
CSV / Mock 数据源）。设备类工具失败时，报告中标记为「实时设备数据不可用」，
建议基于已有知识生成；不会向客户端泄漏内部异常、路径或密钥。

---

## 3.1 会话与身份（轻量演示级）

- **演示用户**：`user_id` 取值 `1001`-`1010`，映射到各自的模拟设备
  （见 `agent/services/device_registry.py`）；未传时使用默认演示用户 `1001`，
  不再随机生成（保证同一用户多次请求落到同一设备）。
- **会话**：`conversation_id` 由服务端生成，保存 `{user_id, messages, created_at, updated_at}`，
  仅保存对话上下文，不保存真实设备状态（设备状态仍由 MCP 工具实时查询）。
- **归属校验**：每次请求校验 `conversation_id` 是否属于当前 `user_id`；
  不归属返回 `403` + `CONVERSATION_ACCESS_DENIED`（不确认会话是否存在）。
- **存储**：会话为**单进程内存**实现，服务重启后会话历史失效（演示级，不引入会话数据库）。
  与之相对，**诊断状态落 SQLite**（`DIAGNOSIS_DB_PATH`，默认 `data/diagnosis_state.db`）：
  重启后残留 `running` 收尾为 `failed/SERVICE_RESTARTED`，`waiting_user` 可带
  `diagnosis_id` 续接；诊断归属以持久记录为准，不依赖内存会话。

---

## 4. 知识库上传 / 替换 / 删除

### 4.1 上传

`POST /api/knowledge/upload`

**请求**：`multipart/form-data`

| 字段 | 类型 | 说明 |
|------|------|------|
| `files` | `UploadFile`（可多个） | 仅允许 `allow_knowledge_file_type` 配置的扩展名（默认 `txt` / `pdf`） |
| `document_id` | 可选 | 显式文档身份（源目录内相对路径）。给了它只能传一个文件 |
| `replace` | 可选，布尔 | 显式覆盖已有身份；默认不覆盖 |

**行为**：

- 文件先写入数据目录内的临时文件，`fsync` 后再 `os.replace` 原子换名；
- `document_id` = 源目录内规范化相对路径（稳定主键），`source_file` = basename
  （与检索元数据、诊断定向检索兼容），响应里两者都返回；
- 同名文件重复上传：内容相同 → `unchanged`（不重写、不触发同步）；
  内容不同 → 新建独立身份（`__2.txt` 后缀）并标记 `duplicate_name`，**不会静默覆盖**；
- 覆盖必须显式：`replace=true`（或调用 4.2 的 PUT 接口）。

**响应（KnowledgeUploadResponse）**

```json
{
  "success": true,
  "file_count": 1,
  "status": "saved",
  "items": [{"document_id": "滤网保养.txt", "source_file": "滤网保养.txt",
             "size": 1024, "action": "created"}],
  "errors": [],
  "sync": {"status": "queued", "job_id": "8f2c1a0b9d3e",
           "message": "源文件已保存，索引同步已排队"}
}
```

> `sync.status` 只表示**排队/合并/不可用**，不代表索引已生效。索引在新代构建并
> 校验发布后才切换；查询侧始终读活动代号，不会读到半成品。

### 4.2 替换指定文档

`PUT /api/knowledge/documents/{document_id}`

一次一个文件，身份必须已存在（否则 404），等价于「显式覆盖 + 排队同步」。
响应结构同上，`action` 为 `replaced`。

### 4.3 删除文档

`DELETE /api/knowledge/documents/{document_id}`

只做受控删除：单文件、必须在知识库目录内（`..`、绝对路径、符号链接逃逸 → 400），
不删目录、不做递归。

**响应（KnowledgeDeleteResponse）**

```json
{
  "success": true,
  "document_id": "滤网保养.txt",
  "removed": true,
  "note": "源文件已删除；新索引发布前，旧内容仍可能被检索到",
  "sync": {"status": "queued", "job_id": "8f2c1a0b9d3e", "message": "源文件已删除，索引同步已排队"}
}
```

> 删除的生效边界：**新代成功发布后**，新查询不再命中该文档。旧代在清理前仍保留，
> 这不是「紧急撤回」语义。

### 4.4 列出文档与同步状态

- `GET /api/knowledge/documents` → 清单中的文档身份（不含绝对路径）、活动代号；
- `GET /api/knowledge/status` → 同步队列（running / pending / recent）、轮询状态、
  活动索引（generation / 文档数 / 块数）、清单摘要、`last_success_at`；
- `GET /api/knowledge/sync/jobs/{job_id}` → 单个作业（`queued/running/succeeded/no_changes/failed`，
  含 `phase`、`build_id`、`scan_generation`、`active_before/after`、`counts`）；
- `POST /api/knowledge/sync` → **202** 接受一次异步同步，返回 `job_id`。

> 作业历史保存在进程内存中（单应用进程），重启后清空；最后成功时间以活动代号的
> `activated_at` 为准。

---

## 5. 知识库重建（手动同步）

`POST /api/knowledge/rebuild`

**行为**：扫描 `data/` 构建新一代影子索引（独立 collection），校验通过后用
SQLite 短事务 CAS 切换活动指针，返回活动索引的分块总数。构建期间旧代继续对外检索，
不存在删库重建的空窗；未变文档优先复用上一代向量。

与上传/删除/轮询**共用同一个构建入口与构建锁**；构建在线程池执行，不阻塞事件循环。
扫描确认无增删改时直接返回 `no_changes`，**不新建代号、不重复 Embedding**。

**响应（KnowledgeRebuildResponse）**

```json
{
  "success": true,
  "chunk_count": 128,
  "generation": 3,
  "build_id": "0cc7844fd39e",
  "status": "published",
  "changed": true,
  "source_generation": 7,
  "active_generation": 3,
  "document_count": 12,
  "reused_chunk_count": 96,
  "embedded_chunk_count": 32,
  "counts": {"added": 1, "modified": 0, "unchanged": 11, "deleted": 0,
             "read_failed": 0, "rejected": 0},
  "phase": "done",
  "last_success_at": "2026-11-30T07:10:00+00:00"
}
```

无变化时：

```json
{"success": true, "chunk_count": 128, "status": "no_changes", "changed": false,
 "generation": 3, "active_generation": 3, "build_id": "a1b2c3d4e5f6"}
```

> - 已有构建进行中 → **409**（显式 BUSY，不排队、不合并）；
> - 解析 / Embedding / 写入 / 校验失败，或构建前后源文件变化 → **500**，
>   本次结果不发布，活动旧版继续服务（安全提示固定，细节只进服务端日志）；
> - 源目录不存在、整体无法枚举，或扫描到文档却一块也没构建出来 → **500**，
>   拒绝发布「空索引」（不会把读取失败当成知识库被清空）；
> - 保留代号数量或分块总量达到上限 → **409**，需先执行维护清理。

### 5.1 低频轮询（可选）

默认关闭。`config/chroma.yml`：

```yaml
kb_sync:
  poll:
    enabled: true          # 显式 opt-in
    interval_seconds: 60   # 最小 5 秒
    settle_seconds: 3      # 目录签名变化后的稳定窗口
    max_files: 2000        # 超过则本轮跳过，不触发构建
```

开启后由 FastAPI lifespan 启动**一个**轮询线程：按「目录签名 → 稳定窗口 → 入队」触发，
与上传/删除走同一队列和同一构建入口；不会每个请求新建线程，也不安装系统定时任务。
仅支持单应用进程（多 worker 会得到 BUSY）。

### 5.2 查询结果与代号绑定

`POST /api/knowledge/query` 与所有内部检索（`RagSummarizeService.rag_with_sources` /
`KnowledgeAgent` 定向检索）都只读**当前活动代号**。一次查询内召回、过滤、元数据属于同一代，
返回的每条来源带 `generation`：

```json
{
  "answer": "...",
  "confidence": 0.42,
  "sources": [
    {"document": "保养.txt", "chunk_id": 0, "generation": 3,
     "score": 0.42, "rerank_score": null}
  ]
}
```

- `generation` 为该次查询命中的索引代号（旧集合兜底时为 `null`）；
- 发布切换后，新查询立即使用新代号；构建中的影子代对查询不可见；
- 同一次查询中不会混入两个代号的块，可在回答/引用侧核对「这批依据属于哪一代」。

### 5.3 CLI

```powershell
# 队列同步（与 API 同一构建入口 + 同一把构建锁）
.\.venv\Scripts\python.exe -m rag.kb_sync --sync --json
# 队列 / 轮询 / 活动索引状态
.\.venv\Scripts\python.exe -m rag.kb_sync --status --json
# 目录签名检查（不构建）
.\.venv\Scripts\python.exe -m rag.kb_sync --poll-check --json
```

---

## 6. 人工转接（Handoff）

当用户主动要求转人工（如「转人工 / 人工客服 / 联系人工」）且 RAG 回答无法满足时，Orchestrator 拦截并自动创建人工工单。用户凭一次性 `access_key` 查询，管理员经会话 Cookie 鉴权后统一处理。

### 6.1 用户创建工单

`POST /api/handoff`

**请求体（HandoffCreateRequest）**

```json
{
  "user_question": "机器一直报错 E03，帮我转人工",
  "user_id": "1001",
  "conversation_id": "conv-a",
  "recent_conversations": [{"role": "user", "content": "机器报错"}],
  "conversation_summary": "用户反馈故障码",
  "retrieval_sources": [{"document": "故障排除.txt", "score": 0.31}],
  "diagnostic_result": "疑似门锁传感器故障",
  "handoff_reason": "rag_low_confidence"
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `user_question` | string | 用户问题（必填，非空） |
| `user_id` | string \| null | **演示身份标识**（客户端可自报，不是认证）；用于诊断归属校验与幂等作用域，未传时用默认演示用户 `1001` |
| `conversation_id` | string \| null | 会话关联标识，**不是访问凭证**；携带 `diagnosis_id` 时以服务端诊断记录的会话为准 |
| `recent_conversations` | list \| str \| null | 最近对话内容 |
| `conversation_summary` | string | 对话摘要 |
| `retrieval_sources` | list \| str \| null | RAG 来源（有诊断关联时改用服务端证据引用） |
| `diagnostic_result` | string | 诊断结果（有诊断关联时改用服务端报告） |
| `handoff_reason` | string | 转人工原因，默认 `user_request` |
| `diagnosis_id` | string \| null | 关联诊断；必须先通过归属（user / conversation）与版本校验，成功后诊断置 `handed_off`（已完成/失败的诊断只挂工单号，不改终态） |
| `diagnosis_version` | int \| null | 转人工时的诊断版本；与服务端不一致返回 `409 DIAGNOSIS_VERSION_CONFLICT` |
| `evidence_summary` | object \| null | **仅作展示提示**：带 `diagnosis_id` 时服务端一律用诊断快照重建摘要，不采信此字段 |
| `pending_question` | object \| null | 同上，带诊断时以快照中的待答问题为准 |
| `client_message_id` | string \| null | 幂等键，作用域为 `(user_id, conversation_id, client_message_id)`；同一作用域重复提交不重复建单 |

**响应 `201`**：完整工单 + 一次性明文 `access_key`（仅此一次下发），
`diagnosis_linked` 表示诊断是否已真正关联成功。
同一作用域 + 同一 `client_message_id` 重试返回 `200` 且 `idempotent_replay: true`，
不重复建单，也不再回传 `access_key`。

```json
{
  "ticket_id": "c9f2...",
  "user_id": "1001",
  "conversation_id": "conv-a",
  "user_question": "机器一直报错 E03，帮我转人工",
  "status": "pending",
  "human_reply": null,
  "handoff_reason": "rag_low_confidence",
  "diagnosis_id": "diag-...",
  "diagnosis_version": 2,
  "diagnosis_linked": true,
  "created_at": "2026-08-27T10:00:00+00:00",
  "updated_at": "2026-08-27T10:00:00+00:00",
  "access_key": "k1P...43 字符"
}
```

**带 `diagnosis_id` 时的处理顺序**

1. 归属校验：`diagnosis_id` + `user_id` 必须匹配；传入的 `conversation_id` 若与持久记录不一致，同样按不属于该用户处理 → `404 DIAGNOSIS_NOT_FOUND`（不确认诊断是否存在）。
2. 版本校验：`diagnosis_version` 与服务端不一致 → `409 DIAGNOSIS_VERSION_CONFLICT`（带 `current_version`）。
3. 状态校验：`running` → `409 DIAGNOSIS_BUSY`；`cancelled` → `409 DIAGNOSIS_TERMINAL`；已 `handed_off` 且存在绑定工单 → 直接返回该工单（`200` + `idempotent_replay: true`，不下发凭证）。
4. 摘要生成：`confirmed_facts` / `checks_done` / `gaps` / `references` 全部由服务端诊断快照（SQLite）生成，并带 `summary_source: "server_diagnosis_snapshot"`；请求体里的 `evidence_summary`、`diagnostic_result` 不进入工单。
5. 建单 + 关联：工单创建成功后原子关联诊断（`attach_ticket`，版本 CAS）；关联失败则删除刚创建的工单并返回错误，**不会出现「响应显示已转人工、诊断却没关联」**。

### 6.2 用户查询工单

`GET /api/handoff/{ticket_id}?access_key=<access_key>`

- **Query**：`access_key`（用户创建时拿到的一次性凭证）。
- **响应 `200`**：工单对象（含 `human_reply`、最新 `status`），**不含 `access_key` / `access_key_hash`**。
- **响应 `404`**：凭证缺失 / 错误 / 工单不存在 → 统一 `HANDOFF_TICKET_NOT_FOUND`，不泄露工单存在性。

### 6.3 管理员登录

`POST /api/admin/login`

**请求体（AdminLoginRequest）**

```json
{ "admin_token": "<ADMIN_TOKEN>" }
```

**响应 `200`** + `Set-Cookie`：

```json
{ "success": true, "message": "登录成功", "request_id": "..." }
```

```
Set-Cookie: admin_session=<sid>; HttpOnly; Secure; SameSite=lax; Max-Age=<ttl>; Path=/
```

- Cookie 名为 **`admin_session`**，为 **HttpOnly** 管理会话 Cookie（`Secure` / `SameSite=lax` / `Max-Age` = `ADMIN_SESSION_TTL_SECONDS`，默认 8 小时）。
- 会话保存在**服务端内存**（单进程），服务重启后失效，需重新登录。
- **`401`**：令牌错误 → `HANDOFF_ADMIN_REQUIRED`。
- **`403`**：`ADMIN_TOKEN` 未配置，管理端整体禁用 → `HANDOFF_ADMIN_DISABLED`。

### 6.4 管理端工单列表

`GET /api/admin/handoffs?status=&limit=&offset=`

需要有效管理会话 Cookie（`admin_session`）。

| Query | 类型 | 说明 |
|-------|------|------|
| `status` | string \| 空 | 过滤状态：`pending` / `processing` / `resolved` / `closed` |
| `limit` | int | 页大小，默认 `20`，上限 `100` |
| `offset` | int | 偏移，默认 `0` |

**响应 `200`**（按 `created_at` 倒序）：

```json
{ "total": 3, "limit": 20, "offset": 0, "items": [ { "ticket_id": "...", "status": "pending", "...": "..." } ] }
```

### 6.5 管理端工单详情

`GET /api/admin/handoffs/{ticket_id}`

**响应 `200`**：工单详情（含 `user_question`、`conversation_summary`、`retrieval_sources`、`diagnostic_result`、`human_reply` 等完整上下文），**不回显 `access_key` / `access_key_hash`**。

**响应 `404`**：工单不存在 → `HANDOFF_TICKET_NOT_FOUND`。

### 6.6 管理端回复工单

`POST /api/admin/handoffs/{ticket_id}/reply`

**请求体（HandoffReplyRequest）**

```json
{
  "human_reply": "已为您转接售后，问题已解决。",
  "status": "resolved"
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `human_reply` | string | 人工回复（必填） |
| `status` | string \| null | 更新后的状态，缺省默认 `resolved` |

**响应 `200`**：更新后的工单（`status` / `human_reply` / `updated_at` 已更新）。

### 6.7 鉴权与会话说明

- **管理会话 Cookie（`admin_session`）**：HttpOnly / Secure / SameSite=lax，前端 JS 无法读取；管理接口统一校验该 Cookie 对应的服务端会话，旧版请求头鉴权方式已弃用。
- **`access_key` 查询凭证**：仅创建时下发一次；前端仅内存保存；SQLite 只存 SHA-256 哈希（`access_key_hash`）；用户凭它查询工单状态，可在管理员回复后看到 `human_reply` 与 `resolved`。
- **`user_id` 不是认证**：它是演示身份标识，客户端可自报，服务端只据它做归属校验与幂等作用域划分（`1001`-`1010` 映射到模拟设备）。本项目**没有**真实登录 / 令牌 / 权限体系，不能把 `user_id` 当作用户身份凭证；工单真正的访问凭证只有 `access_key`。
- **旧库迁移**：工单库初始化时先按 `PRAGMA table_info` 补齐缺失列（`diagnosis_*` / `client_message_id` / `user_id` 等），再创建索引；只加列、加索引，不改写既有行。迁移可重复执行（每次启动都跑一遍），旧工单数据完整保留。

### 6.8 错误码与状态

工单状态取值：`pending`、`processing`、`resolved`、`closed`。

| HTTP | 错误码 | 触发场景 |
|------|--------|----------|
| `401` | `HANDOFF_ADMIN_REQUIRED` | 管理会话缺失 / 无效 / 过期；`/login` 令牌错误 |
| `403` | `HANDOFF_ADMIN_DISABLED` | `ADMIN_TOKEN` 未配置，管理端整体禁用 |
| `404` | `HANDOFF_TICKET_NOT_FOUND` | 工单不存在；用户侧凭证缺失/错误统一 404 |
| `404` | `DIAGNOSIS_NOT_FOUND` | 携带的 `diagnosis_id` 不属于该 `user_id` / 会话，或不存在 |
| `409` | `DIAGNOSIS_VERSION_CONFLICT` | `diagnosis_version` 过期（响应带 `current_version`） |
| `409` | `DIAGNOSIS_BUSY` | 诊断仍在执行中，暂不可转人工 |
| `409` | `DIAGNOSIS_TERMINAL` | 诊断已取消；或已转人工但绑定工单不存在 |
| `409` | `DIAGNOSIS_TICKET_CONFLICT` | 诊断已关联其他工单（响应带 `ticket_id`） |
| `409` | `IDEMPOTENCY_KEY_CONFLICT` | 同一幂等键被用于其他诊断 |
| `422` | — | `status` 非法、`human_reply`/`user_question` 为空等字段校验失败（FastAPI 标准 422） |
| `500` | `INTERNAL_ERROR` / `HANDOFF_TICKET_CREATE_FAILED` | 存储异常（自动建单失败在 SSE 中表现为 `error` 事件） |
| `503` | `HANDOFF_DB_NOT_CONFIGURED` | `HANDOFF_DB_PATH` 未配置，工单服务不可用 |
| `503` | `SERVICE_UNAVAILABLE` | 诊断存储不可用，或建单后诊断关联失败（工单已回滚） |

统一错误响应体（非 422 场景）：

```json
{ "error_code": "...", "safe_message": "...", "request_id": "..." }
```

### 6.9 安全约定

- `access_key` **不返回给管理接口**，`access_key_hash` **不对外暴露**（任何接口、SSE 事件、日志均不回显）。

---

## 7. 错误与排查

| 现象 | 可能原因 | 排查 |
|------|----------|------|
| `/api/health` 返回异常 | 配置缺失或模型工厂初始化失败 | 检查 `config/*.yml` 与 `.env` 中的 API Key |
| SSE 流中断 | 后端异步桥接异常 | 查看后端日志（`logs/`）中的 `diagnostic_agent_error` / `sse_bridge` 条目 |
| 上传返回 `file_count: 0` | 文件扩展名不在白名单 | 检查 `chroma.yml` 的 `allow_knowledge_file_type` |
| 前端连不上后端 | `API_BASE` 指向错误 | 本地默认 `http://localhost:8000`；Docker 下应为 `http://api:8000` |

---

## 8. 调用示例（curl）

```bash
# 健康检查
curl http://localhost:8000/api/health

# 对话（SSE，携带演示用户与会话标识延续多轮上下文）
curl -N -X POST http://localhost:8000/api/chat \
  -H "Content-Type: application/json" \
  -d '{"query":"怎么清理滤网？","user_id":"1001","conversation_id":"conv-xxx"}'

# 诊断（SSE，首个事件为 session，返回 conversation_id）
curl -N -X POST http://localhost:8000/api/diagnose \
  -H "Content-Type: application/json" \
  -d '{"query":"清洁效率很低","user_id":"1001"}'

# 上传知识文档（Windows 请用绝对路径，避免 /tmp 风格路径导致读取失败）
curl -X POST http://localhost:8000/api/knowledge/upload \
  -F "files=@D:/path/to/doc.txt"

# 创建人工工单（响应含一次性 access_key）
curl -X POST http://localhost:8000/api/handoff \
  -H "Content-Type: application/json" \
  -d '{"user_question":"帮我转人工"}'

# 用户凭 access_key 查询工单
curl "http://localhost:8000/api/handoff/<ticket_id>?access_key=<access_key>"

# 管理员登录（保存 admin_session Cookie 到 cookie jar）
curl -c cookie.txt -X POST http://localhost:8000/api/admin/login \
  -H "Content-Type: application/json" \
  -d '{"admin_token":"<ADMIN_TOKEN>"}'

# 管理端列表 / 详情 / 回复（携带会话 Cookie）
curl -b cookie.txt "http://localhost:8000/api/admin/handoffs?status=pending"
curl -b cookie.txt "http://localhost:8000/api/admin/handoffs/<ticket_id>"
curl -b cookie.txt -X POST "http://localhost:8000/api/admin/handoffs/<ticket_id>/reply" \
  -H "Content-Type: application/json" \
  -d '{"human_reply":"已解决。","status":"resolved"}'
```
