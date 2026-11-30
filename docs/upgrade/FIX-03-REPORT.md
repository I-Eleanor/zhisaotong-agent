# 修复 03 · 工单归属、旧库迁移与一致性

- 项目根目录：`D:\Pycham\study\RAG\Agent_project`
- 任务：`03 修复 · 工单归属、旧库迁移与一致性`
- 任务 ID：`1be4457a-9869-434e-b05e-675646af13ce`
- 完成日期：2026-11-22
- 结论：五项问题已修复并有回归用例；后端 496 通过 / 1 跳过。未执行真实模型评测与浏览器 E2E（本任务不涉及）。

---

## 1. 修复项与实现

### 1.1 旧工单库启动报 `no such column: diagnosis_id`

**根因**：`api/handoff_store.py` 的 `_SCHEMA` 里同时写了
`CREATE UNIQUE INDEX ... ON handoff_tickets(diagnosis_id, client_message_id)`。
旧库上 `CREATE TABLE IF NOT EXISTS` 不会改表，`executescript` 会先执行索引语句，
此时 `diagnosis_id` 列还不存在 → 初始化直接抛错，工单接口整体 503。

**修复**：
- `_SCHEMA` 只保留建表语句；索引全部移到 `_migrate()`，在补列之后创建；
- 补列清单 `_MIGRATION_COLUMNS`（`human_replies` / `live_messages` / `diagnosis_*` /
  `client_message_id` / `user_id`）逐列按 `PRAGMA table_info` 判断，已存在即跳过；
- 迁移只加列、加索引，不删列、不改写既有行；每次启动都跑，因此**可重复执行**；
- 唯一索引创建失败（历史数据已有重复键）时降级为普通索引并告警，不删数据。

**实测**：用项目里真实的旧库 `data/handoff.db`（17 行、缺 5 个新列）复制一份做验证：
两次初始化均成功，行数 17 → 17，列与索引齐全（`idx_handoff_tickets_scope_idem`），
旧数据可正常读取（校验后已删除临时副本，原库未被改写）。

### 1.2 `/api/handoff` 校验诊断归属与版本

新增 `_load_diagnosis()`：先取诊断记录并按 `user_id` 校验，再校验请求里的
`conversation_id` 与持久记录一致；不匹配统一 `404 DIAGNOSIS_NOT_FOUND`（不确认存在性）。
`diagnosis_version` 与库中版本不一致 → `409 DIAGNOSIS_VERSION_CONFLICT` + `current_version`。
状态为 `running` → `409 DIAGNOSIS_BUSY`，`cancelled` → `409 DIAGNOSIS_TERMINAL`，
已 `handed_off` 且已有绑定工单 → 直接返回该工单（`200` + `idempotent_replay`，不下发凭证）。
以上校验全部发生在**建单之前**，校验失败不产生任何工单。

### 1.3 摘要只从服务端快照生成

新增 `agent/diagnostic/handoff_summary.py::build_diagnosis_summary()`：
从 SQLite 诊断状态推导 `confirmed_facts` / `checks_done` / `gaps` / `references` /
`assumptions` / `report_outline` / `pending_action` / `pending_question`，
带 `summary_source: "server_diagnosis_snapshot"`，证据只保留
`evidence_id / kind / source / snippet / available / error_code / observed_at`
（不搬运内部 locator 路径）。

- `/api/handoff` 带 `diagnosis_id` 时：`evidence_summary`、`pending_question`、
  `retrieval_sources`、`diagnostic_result` 全部改由快照生成，客户端提交的
  `evidence_summary` 只记一条 `handoff_client_evidence_ignored` 日志（键名/长度级别，不含内容）；
- 诊断 SSE 事件里的 `handoff_context` 复用同一函数，两条路径口径一致；
- 无 `diagnosis_id` 的普通工单维持原行为（透传客户端上下文）。

### 1.4 建单与诊断关联语义一致

新增 `DiagnosisStore.attach_ticket()`（`BEGIN IMMEDIATE` + 版本 CAS）：
`created/waiting_user → handed_off`；`completed/failed` 只挂 `ticket_id` 不改终态；
同 `ticket_id` 重复挂载幂等；`running` → `DiagnosisBusyError`；`cancelled` →
`DiagnosisTerminalError`；已绑其他工单 → 新增 `DiagnosisTicketConflictError`
（`409 DIAGNOSIS_TICKET_CONFLICT`）。

`/api/handoff` 的流程改为「建单 → 原子关联 → 失败补偿」：关联失败时删除刚创建的工单
（`HandoffStore.delete` 仅用于此次补偿）并返回对应 404/409/503，
响应中的 `diagnosis_linked` 如实反映是否关联成功。不再有「静默吞掉关联失败却显示已转人工」。
旧的 `mark_handed_off()` 保留为宽松包装（内部改走 `attach_ticket`）。

### 1.5 幂等键按用户 / 会话隔离

- 工单新增 `user_id` 列；幂等键作用域改为
  `(user_id, conversation_id, client_message_id)`，唯一索引
  `idx_handoff_tickets_scope_idem`（`WHERE client_message_id IS NOT NULL`）；
- 查询顺序：先按新作用域，再回退旧口径 `(diagnosis_id, client_message_id)`，
  升级前的老工单不会被当成新请求重复建单；
- 重试命中返回 `200 + idempotent_replay: true`，**不带 access_key**；
  同键指向另一条诊断/另一类请求 → `409 IDEMPOTENCY_KEY_CONFLICT`；
- SSE 自动建单路径把 `user_id` 注入 `handoff_context`，与 HTTP 建单作用域一致。

### 1.6 演示身份不宣称认证

`docs/api.md`（6.1 字段表、6.7 鉴权说明、6.8 错误码）与 `README.md` 明确：
`user_id` 是**演示身份标识**，客户端可自报、不构成认证；工单真正的访问凭证只有
`access_key`（一次性下发、只存 SHA-256 哈希）。

---

## 2. 改动文件（相对项目根目录）

| 文件 | 变更 |
|------|------|
| `api/handoff_store.py` | 建表/索引拆分、可重复迁移、`user_id`、作用域幂等查询、`delete()` 补偿 |
| `api/routes/handoff.py` | 归属/版本校验、服务端摘要、建单+关联补偿、幂等重放、`diagnosis_linked` |
| `agent/diagnostic/handoff_summary.py` | 新增：诊断快照 → 工单摘要（服务端唯一事实来源） |
| `agent/diagnostic/state_store.py` | 新增 `attach_ticket()`、`DiagnosisTicketConflictError`；`mark_handed_off` 改为包装 |
| `agent/handoff_tickets.py` | `create()` 透传 `user_id` |
| `agent/orchestrator.py` | 建单参数透传 `handoff_context.user_id`（1 行） |
| `api/routes/diagnostic.py` | `_handoff_context` 改用共享摘要构造器，注入 `user_id` |
| `api/schemas.py` | `HandoffCreateRequest` 新增 `user_id`，更新字段语义说明 |
| `utils/error_codes.py` | 新增 `DIAGNOSIS_TICKET_CONFLICT` |
| `docs/api.md` / `README.md` | 工单字段、处理顺序、错误码、演示身份与迁移说明 |
| `tests/test_handoff_diagnosis_link.py` | 新增 10 项回归（迁移 3 + 归属/版本 3 + 摘要 1 + 幂等/补偿 3） |
| `tests/test_api_diagnosis_state.py` | 工单摘要断言改为「服务端快照优先、客户端摘要不采信」 |

---

## 3. 已运行命令与结果

```bash
# 后端全量
.venv/Scripts/python.exe -m pytest tests/ -q
# → 496 passed, 1 skipped

# 本次新增回归
.venv/Scripts/python.exe -m pytest tests/test_handoff_diagnosis_link.py -q
# → 10 passed

# 工单 + 诊断相关
.venv/Scripts/python.exe -m pytest tests/test_handoff_diagnosis_link.py tests/test_handoff.py tests/test_api_diagnosis_state.py -q
# → 65 passed

# 风格 / 类型（改动文件）
.venv/Scripts/python.exe -m ruff check <改动文件>
# → All checks passed

.venv/Scripts/python.exe -m mypy api/handoff_store.py api/routes/handoff.py agent/diagnostic/handoff_summary.py
# → 无新增错误（state_store.py:350 / nodes.py:895 / graph.py:48-49 为既有问题，非本次引入）
```

旧库迁移实测（真实旧库副本，验证后删除副本）：

```text
rows before/after: 17 17
new cols present: ['diagnosis_id', 'diagnosis_version', 'diagnosis_context', 'client_message_id', 'user_id']
indexes: ['idx_handoff_tickets_conversation', 'idx_handoff_tickets_scope_idem', 'idx_handoff_tickets_status']
sample legacy readable: True
```

---

## 4. 未验证 / 限制

- **未执行真实模型评测**：本任务不涉及模型输出质量，未运行 `eval/`（此前 02 批因账户额度 402 阻塞的状态未改变）。
- **未做浏览器 E2E**：前端代码未改动，未重新构建/联调；`diagnosis_linked`、`idempotent_replay`
  仅在后端测试中校验。
- 纯对话（`/api/chat`）SSE 自动建单路径未注入 `user_id`（该路径不带 `client_message_id`，
  不涉及幂等；工单 `user_id` 为空，幂等仍按会话隔离）；诊断路径已注入。
- 旧库若已存在同用户同会话的重复 `client_message_id` 历史数据，唯一索引会降级为普通索引
  （只告警、不删数据），此时并发极端场景仍可能产生重复单，由事务内查询兜底。
- `attach_ticket` 对 `completed/failed` 诊断只挂单号不改终态，属于既有状态机语义的显式扩展；
  若后续要求「完成后再转人工也置 handed_off」，需要另行调整状态机定义。
