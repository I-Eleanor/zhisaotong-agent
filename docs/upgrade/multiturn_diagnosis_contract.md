# 多轮诊断最小契约（HTTP / SSE / 状态持久化）

> 适用范围：任务 01 冻结的升级前接口约定，供后续任务实现。本文只定义**最小可落地**字段与行为，
> 不引入新服务、新数据库和新依赖；所有能力优先复用现有实现（见第 7 节）。
>
> 现有基线：`POST /api/diagnose`（SSE）+ `ConversationSessionStore`（进程内内存）+ handoff 工单（SQLite）。
> 本契约在其上做**可选字段增量扩展**，旧客户端不传新字段时行为完全不变。

---

## 1. 目标与边界

必须解决的四件事：

1. **多轮可恢复**：诊断在「需要用户补充信息」时暂停，用户回答后可继续同一条诊断，而不是重新开始。
2. **归属与幂等**：诊断归属 `user_id` / `conversation_id`；同一客户端重试不产生重复诊断、重复工具调用或重复工单。
3. **并发可控**：同一诊断不允许两个并发写入互相覆盖（最小并发控制，不引入分布式锁）。
4. **证据可追溯**：报告中每个结论都能关联到工具结果或知识库片段；工具失败必须显式为「不可用」，不得当作事实。

不做：用户注册/登录、跨进程分布式会话、实时 WebSocket、真实设备接入。

---

## 2. 标识与归属

| 字段 | 生成方 | 说明 |
|------|--------|------|
| `user_id` | 客户端可选，默认 `1001` | 演示用户（`1001`-`1010` 映射模拟设备），沿用 `normalize_user_id` |
| `conversation_id` | 服务端 | 会话标识，`conv-<12hex>`；携带他人会话一律 `403` |
| `diagnosis_id` | 服务端 | 单次诊断实例标识，`diag-<12hex>`；同一会话可有多条诊断 |
| `request_id` | 服务端（已有） | 单次 HTTP 请求追踪 ID，`utils/request_context.py` |
| `message_id` | 服务端 | 单条用户/助手消息标识，`msg-<12hex>` |
| `client_message_id` | 客户端可选 | 客户端幂等键（如 UUID），同一键重复提交返回首次结果，不重复执行 |

归属规则（与现有一致，直接复用）：

- `conversation_id` 不存在或服务重启丢失 → 新建会话（新 ID），响应首个 `session` 事件回传；
- `conversation_id` 属于其他 `user_id` → `403 CONVERSATION_ACCESS_DENIED`，不确认会话是否存在；
- `diagnosis_id` 不属于当前 `conversation_id` / `user_id` → 统一 `404 DIAGNOSIS_NOT_FOUND`，不泄露存在性。

---

## 3. HTTP 接口（最小集合）

### 3.1 启动或继续诊断（扩展现有接口）

`POST /api/diagnose`（`text/event-stream`）

请求体在现有 `{query, user_id, conversation_id}` 基础上新增**全部可选**字段：

```json
{
  "query": "滤网洗过了还是不吸尘",
  "user_id": "1001",
  "conversation_id": "conv-8f3a1c2b9d0e",
  "diagnosis_id": "diag-4b7c9e1a2f30",
  "client_message_id": "6f1c2a9e-7b3d-4c1a-9f2e-1a2b3c4d5e6f",
  "expected_version": 3,
  "answers": [
    {"question_id": "q-1", "slot": "model", "value": "X1 Omni"}
  ]
}
```

- 不传 `diagnosis_id`：新建诊断，返回新 ID；
- 传 `diagnosis_id` 且状态为 `waiting_user`：携带 `answers` 恢复执行；未带 `answers` 返回当前状态（等价于 3.2）；
- 传 `diagnosis_id` 且状态为 `running`：返回 `409 DIAGNOSIS_BUSY`（不重复执行）；
- 传 `diagnosis_id` 且状态为 `completed` / `failed` / `handed_off`：返回 `409 DIAGNOSIS_TERMINAL`；
- `expected_version` 与当前版本不一致 → `409 DIAGNOSIS_VERSION_CONFLICT`，响应体带 `current_version`；
- `client_message_id` 已处理过 → 直接重放首次结果，不重复执行（幂等窗口：同一 `diagnosis_id` 内）。

### 3.2 状态与恢复查询（新增，只读）

`GET /api/diagnose/{diagnosis_id}?user_id=1001`

```json
{
  "diagnosis_id": "diag-4b7c9e1a2f30",
  "conversation_id": "conv-8f3a1c2b9d0e",
  "user_id": "1001",
  "status": "waiting_user",
  "version": 3,
  "pending_question": {
    "question_id": "q-1",
    "slots": ["model"],
    "question": "请提供机器型号，或告知 APP 设备信息页显示的型号"
  },
  "evidence": [
    {"evidence_id": "ev-kb-7a1c", "kind": "knowledge", "source": "故障排除.txt 第7条", "available": true}
  ],
  "report": null,
  "ticket_id": null,
  "created_at": "2026-11-21T10:00:00+00:00",
  "updated_at": "2026-11-21T10:00:08+00:00"
}
```

### 3.3 取消（可选，最小实现可后置）

`POST /api/diagnose/{diagnosis_id}/cancel`，携带 `expected_version`，幂等；取消后状态 `cancelled`，不再接受恢复。

---

## 4. 状态机与持久化

```
created → running → waiting_user → running → … → completed
                         │
                         ├→ handed_off（用户要求人工 / 安全类问题转工单）
                         └→ failed（不可恢复错误）
running → cancelled（用户取消）
```

- `status ∈ {created, running, waiting_user, completed, failed, handed_off, cancelled}`
- `version`：从 `1` 开始，每次**被接受的写操作**（开始执行、产出问题、收到回答、生成报告、转工单）+1；只读查询不改变版本。
- **阶段 1 原始约定（历史）**：进程内内存、与会话同生命周期；重启后旧 `diagnosis_id` 查询得到 404。
- **实现现状（2026-11-22 起，以代码为准）**：诊断状态已落 **SQLite**（默认 `data/diagnosis_state.db`，
  `DIAGNOSIS_DB_PATH` 可覆盖），`version` 同时用作写库的 CAS 版本；重启语义变为：
  残留 `running` → `failed/SERVICE_RESTARTED`（不伪造完成）；`waiting_user` 带同一 `diagnosis_id`
  可跨重启续接（`conversation_id` 可省略）；已结束的终态记录继续可读，不再返回 404。
  执行中客户端断开或线程超租约，按 `interrupted → failed/DIAGNOSIS_STREAM_ABORTED` 收尾。
- 保存内容仅含：诊断状态、槽位、问题、证据引用摘要、消息 ID、报告文本、`ticket_id`、
  `report_outline`、`pending_action`、`last_interrupt`；**不保存**原始工具异常、密钥、绝对路径（沿用现有安全日志规范）。

---

## 5. 等待用户与恢复

### 5.1 何时等待

满足任一条件时进入 `waiting_user`，SSE 下发 `question` 事件后以 `done` 结束本次流：

- 启动诊断所需的最小信息缺失（型号、故障范围、是否已自行清理等）；
- 证据冲突且必须由用户确认（如工具显示尘盒满、用户称已倒空）；
- 执行安全动作前需要用户确认（停止使用、断电、是否转人工）。

### 5.2 问题结构

```json
{
  "type": "question",
  "agent": "diagnostic",
  "data": {
    "diagnosis_id": "diag-4b7c9e1a2f30",
    "version": 3,
    "question_id": "q-1",
    "slots": ["model"],
    "question": "请提供机器型号",
    "options": ["看机身标签", "看 APP 设备信息页", "记不清"]
  }
}
```

### 5.3 恢复规则

- 恢复请求必须同时带 `diagnosis_id` + `expected_version` + `answers`；
- `answers[].slot` 必须属于 `pending_question.slots`，未知槽位丢弃并记结构化警告；
- 回答接受后 `version+1`，`pending_question=null`，从暂停点继续（不重新规划已完成步骤）；
- 恢复时重复使用已完成步骤的工具结果，除非用户明确要求重新查询（避免重复 MCP 子进程调用）。

---

## 6. SSE 事件契约（增量）

现有事件类型不变：`session | plan | step | replan | report | error | done`，首个事件固定为 `session`。
最小新增：

| 事件 | 何时 | 必填 data |
|------|------|-----------|
| `session` | 首个事件（扩展字段） | `conversation_id`、`user_id`、`diagnosis_id`、`status`、`version` |
| `question` | 进入 `waiting_user` | `diagnosis_id`、`version`、`question_id`、`slots`、`question` |
| `evidence` | 证据产生/更新（可选，可与 `step` 合并） | `evidence_id`、`kind`、`source`、`available`、`locator` |
| `handoff` | 转人工成功（可复用现有 `handoff_created`） | `ticket_id`、`status`、`diagnosis_id` |

约束：

- `error` 仍为固定安全文案 + `error_code` + `request_id`，不得携带异常原文/路径/密钥；
- 任何流末尾必须有 `done`；`waiting_user` 场景同样以 `done` 结束（不走 `report`）；
- 旧客户端只识别 `message/report/done` 时，新增 `question` 事件可安全忽略，`report` 语义不变。

---

## 7. 证据引用

```json
{
  "evidence_id": "ev-<kind>-<8hex>",
  "kind": "tool | knowledge | api | synthetic",
  "source": "query_device_status | 故障排除.txt 第7条 | docs/api.md#6",
  "locator": "工具名/文件名+条目/文档锚点",
  "snippet": "不超过 200 字的原文或工具字段摘要",
  "observed_at": "2026-11-21T10:00:05+00:00",
  "available": true,
  "error_code": ""
}
```

规则：

- `available=false` 表示工具/知识检索失败或为空，**禁止**在报告「已确认事实」中引用；
- 报告结论必须能映射到至少一个 `evidence_id`，无法映射的内容必须标注为「推测性建议」；
- 合成假设（如知识库未覆盖型号的通用建议）必须 `kind="synthetic"`，报告中显式标注；
- 证据只保存摘要，不保存完整工具原始响应（控制内存与泄漏面）。

---

## 8. 工单上下文（转人工）

复用现有 `POST /api/handoff` 与 SQLite 工单，不新建通道。新增可选字段：

| 字段 | 说明 |
|------|------|
| `diagnosis_id` | 关联诊断 |
| `diagnosis_version` | 转人工时的诊断版本 |
| `diagnosis_status` | `handed_off` |
| `evidence_summary` | 证据引用摘要（`evidence_id` + `source` + `available`） |
| `pending_question` | 若在等待用户时转人工，保留未回答的问题 |

约束：

- `access_key` 仍只在创建时下发一次，诊断状态查询与 SSE 事件均**不回传** `access_key` / `access_key_hash`；
- 工单创建成功后诊断状态置为 `handed_off`，`version+1`，后续恢复请求返回 `409 DIAGNOSIS_TERMINAL`；
- 同一 `diagnosis_id` + 相同 `client_message_id` 的重试不得重复建单（幂等键落工单表或内存幂等表）。

---

## 9. 错误码（增量）

| HTTP | 错误码 | 场景 |
|------|--------|------|
| 403 | `CONVERSATION_ACCESS_DENIED` | 会话/诊断归属不符（沿用现有） |
| 404 | `DIAGNOSIS_NOT_FOUND` | 诊断不存在、已随重启丢失、或归属不符（统一措辞） |
| 409 | `DIAGNOSIS_BUSY` | 诊断正在执行 |
| 409 | `DIAGNOSIS_TERMINAL` | 诊断已结束，不能恢复 |
| 409 | `DIAGNOSIS_VERSION_CONFLICT` | `expected_version` 不匹配（响应带 `current_version`） |
| 422 | — | 字段校验失败（FastAPI 标准） |
| 503 | `TOOL_UNAVAILABLE` 等 | 容器未就绪/工具不可用（沿用现有安全文案） |

---

## 10. 与现有实现的映射（避免重复实现）

| 能力 | 现有实现 | 本契约的处理 |
|------|----------|--------------|
| 会话归属与 403 | `agent/services/session_store.py`、`api/session_support.py` | 直接复用，不新增会话体系 |
| 会话历史注入诊断 | `DiagnosticAgent.run(query, history)`、`initial_state` | 直接复用；`diagnosis` 仅在其上增加暂停/恢复 |
| SSE 桥接 | `api/streaming.py`（线程池 + asyncio 队列） | 复用，增加 `question/evidence` 事件 |
| 诊断事件协议 | `agent/events.py`、`docs/api.md` | 保持类型不变，仅扩展 `data` |
| 工具白名单与失败语义 | `agent/diagnostic/tool_router.py`、`ALLOWED_TOOLS` | 复用；失败一律 `available=false` |
| 工单与 `access_key` | `api/handoff_store.py`、`api/routes/handoff.py` | 复用，新增诊断上下文字段 |
| 请求追踪 | `utils/request_context.py` | `request_id` 与 `diagnosis_id` 并存，不互相替代 |
| 测试 | `tests/test_api_sessions.py`、`test_diagnostic_agent.py`、`test_handoff*.py` | 后续实现需补充暂停/恢复、版本冲突、幂等用例 |

**不引入**：新消息队列、Redis、WebSocket、独立状态服务、真实设备网关。

---

## 11. 客户端迁移

1. 旧客户端（只传 `query`，或 `query + history`）：行为不变，服务端仍返回 `session` 首事件，新增字段被忽略。
2. 过渡客户端：保存 `session.data.diagnosis_id` 与 `version`，在收到 `question` 时提示用户补充信息后带 `answers` 重新 `POST /api/diagnose`。
3. 新客户端：统一以 `diagnosis_id` 作为诊断主键，以 `GET /api/diagnose/{id}` 做断线恢复；
   工单页展示 `ticket_id` 与证据摘要，不展示 `access_key`。

---

## 12. 验收要点

- 暂停/恢复：`waiting_user` 后携带 `answers` 能继续且不重复执行已完成步骤；
- 幂等：相同 `client_message_id` 重复提交不产生第二次工具调用或第二张工单；
- 并发：两个带相同 `expected_version` 的恢复请求只有一个成功，另一个 `409`；
- 归属：他人 `diagnosis_id` 返回 `404`，他人 `conversation_id` 返回 `403`；
- 证据：工具失败时不进入「已确认事实」，报告中有「实时设备数据不可用」标记；
- 安全：SSE 与错误响应不含密钥、绝对路径、异常原文。
