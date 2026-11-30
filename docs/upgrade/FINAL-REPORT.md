# 多轮诊断升级 · 交付与验收记录

- 项目根目录：`D:\Pycham\study\RAG\Agent_project`
- 覆盖任务：`02 全量实现与交付`（2026-11-21，历史验收）→ `03 工单归属/迁移`（2026-11-22）
  → `06 文档收敛与真实交付说明`（2026-11-23，含复测）
- 完整演示脚本见 [DEMO-SCRIPT.md](DEMO-SCRIPT.md)；工单专项见 [FIX-03-REPORT.md](FIX-03-REPORT.md)

## 0. 结论（分历史与本批，不混写）

- **历史验收（2026-11-21，02 批）**：多轮诊断、恢复、幂等/并发、证据与工单摘要、安全终止、
  路由修复、前端接入已实现；当时实测 **465 passed / 1 skipped**、前端 **42 passed**、生产构建通过。
  真实模型评测因账户余额 402 阻塞，报告标记 `status=blocked`，未伪造指标。
- **本批增量（2026-11-22，01–06 修复）**：在 02 批之上补持久会话恢复与首轮幂等、SSE 中断收尾、
  补参重新取证、结构化事实/假设/缺口、工单归属与旧库迁移、文档与端口/测试数/覆盖率口径收敛。
- **本轮实测（2026-11-23 复测）**：`503 passed, 1 skipped`（含覆盖率插桩，73.11s）；
  语句覆盖率 **87%**（scope = agent / rag / api / utils / model，4863 语句 / 619 未覆盖）；
  前端 `48 passed`（5 个文件）；`ruff check .` 全通过。
  计数较上一版（496 / 42）上升，来自 04 / 05 批新增的用例与 `agent/orchestrator.py` 的 I001 修复，
  属工作区其他批次成果，本报告只按当前代码实测记录，不追溯其实现细节。
- **验收口径**：本批按任务声明**取消独立验收**——`submit_result` 回传后直接流转下一项，
  没有 DSH 或第三方复核。**「提交即完成」不等于「独立验收通过」**，本报告只陈述已实现与已实测内容。

---

## 1. 批次完成项

| 批次 | 内容 | 文档/证据 |
|------|------|-----------|
| 01 | 持久会话恢复与首轮幂等：`(user_id, client_message_id)` 新建去重、恢复续接、409 冲突与归属校验 | 代码 + `tests/test_diagnosis_recovery_idempotency.py` |
| 02 | SSE 首帧后断开收尾（`interrupted → failed/DIAGNOSIS_STREAM_ABORTED`）、执行租约与失联接管、补参不消费步骤并真正重调原工具、报告结构化（事实/假设/缺口） | `tests/test_diagnosis_abort_and_evidence.py`（9 例） |
| 03 | 工单归属/版本校验、旧库可重复迁移、摘要只取服务端诊断快照、建单+关联补偿、幂等作用域 | [FIX-03-REPORT.md](FIX-03-REPORT.md)、`tests/test_handoff_diagnosis_link.py`（10 例） |
| 06（本轮） | README / `docs/api.md` / `docs/architecture.md` / 本报告与代码对齐：持久化与重启语义、前端端口 5173、测试数与覆盖率改为实测口径；新增演示脚本；运行态 SQLite 加入忽略 | 本文 §4、§5；`docs/upgrade/DEMO-SCRIPT.md` |

> 05 批留下了 [FIX-05-REPORT.md](FIX-05-REPORT.md)（前端用例增至 48、修掉 `agent/orchestrator.py` 的 I001）；
> 04 批没有在 `docs/upgrade/` 留下独立报告，其改动仍以工作区未提交状态存在。
> 本文对能在代码、测试或文档中核对到的 01 / 02 / 03 / 06 内容负责，04 的具体实现不做背书。

---

## 2. 交付文件清单（02 批，2026-11-21）

### 2.1 新增

| 文件 | 作用 |
|------|------|
| `agent/diagnostic/state_store.py` | SQLite 诊断状态存储：状态机、版本 CAS、幂等动作、归属校验、重启悬挂恢复 |
| `agent/diagnostic/slots.py` | 槽位识别、缺失信息追问、安全场景识别、路由判定特征 |
| `tests/test_diagnosis_state.py` | 状态存储 10 项：创建幂等、版本冲突、终态、取消、恢复、归属 |
| `tests/test_diagnosis_multiturn.py` | 多轮图 11 项：追问/续接/安全终止/证据缺口/工具缺参 |
| `tests/test_api_diagnosis_state.py` | API 7 项：新建/恢复/409/终态/取消/GET/归属 |
| `eval/eval_multiturn.py` | 三方案评测：direct_rag / legacy / multiturn |
| `eval/results/multiturn_20261121_215939.json` | 有界评测的真实结果（`status=blocked`） |
| `frontend/src/components/chat/DiagnosticPanel.test.tsx` | 前端多轮诊断 5 项：追问、回答请求、防重、刷新恢复、失败后校准、新会话 |

### 2.2 修改

| 文件 | 变更 |
|------|------|
| `agent/diagnostic/nodes.py` | `clarify / safety / executor / reporter` 节点；`question/evidence` 事件；证据与缺口章节 |
| `agent/diagnostic/graph.py` | 条件边：`clarify → safety/executor/planner/END`、`executor → replanner/END` |
| `agent/diagnostic/service.py` | `run(query, history, prior_state, answers, sink)`；快照 sink；异常安全 + 必发 done |
| `agent/orchestrator.py` | 路由优先级修复；诊断透传 prior/answers/sink；工单上下文透传 |
| `agent/events.py` | `question` / `evidence` 事件（共 17 种类型），不可丢弃集合更新 |
| `agent/handoff_tickets.py` | 工单创建透传诊断上下文与幂等键 |
| `api/routes/diagnostic.py` | 新建/恢复/取消/GET；版本冲突与 BUSY/TERMINAL；SSE 注入诊断元数据；断线标记 |
| `api/routes/handoff.py` | 工单携带诊断摘要；建单后置 `handed_off`；幂等重放 200 |
| `api/schemas.py` | `DiagnoseRequest` 扩展、`DiagnosisAnswer`、取消请求、工单扩展字段 |
| `api/handoff_store.py` | 新列 + 存量迁移 + `(diagnosis_id, client_message_id)` 唯一索引 |
| `api/container.py` | `diagnosis_store` 懒加载与关闭 |
| `utils/error_codes.py` | 诊断/流中断/服务重启错误码 |
| `tests/conftest.py` | autouse 临时 `DIAGNOSIS_DB_PATH` |
| `tests/test_events.py` | 事件类型断言更新为 17 |
| `frontend/src/lib/types.ts` | `session/question/evidence` 事件、诊断状态与快照类型 |
| `frontend/src/lib/api.ts` | `getDiagnosis` / `cancelDiagnosis`；工单字段；非 2xx 安全文案 |
| `frontend/src/hooks/useHandoff.ts` | 工单上下文扩展与幂等重放提示 |
| `frontend/src/components/chat/EventRenderer.tsx` | `question/evidence/session` 渲染；工具不可用徽标 |
| `frontend/src/components/chat/DiagnosticPanel.tsx` | 真实状态、恢复轮询、防重、新会话、工单摘要 |

---

## 3. 实现要点（随 01–06 更新）

### 3.1 状态机与持久化

```
created → running → waiting_user → running → … → completed | failed | handed_off | cancelled
```

- 状态落 SQLite（默认 `data/diagnosis_state.db`，`DIAGNOSIS_DB_PATH` 可覆盖）；
  短连接 + `BEGIN IMMEDIATE`，每次写带 `expected_version`。
- 执行结局 `outcome`：`completed / waiting_user / handed_off / cancelled / failed / interrupted`，
  映射到状态与错误码（`interrupted → failed + DIAGNOSIS_STREAM_ABORTED`）。
- 启动执行 `recover_interrupted()`：残留 `running` 置 `failed/SERVICE_RESTARTED`。
- 会话历史仍是进程内存；诊断归属以 SQLite 为准，重启后 `waiting_user` 可续接。

### 3.2 幂等与并发

- 新建：`(user_id, client_message_id)` 唯一（首轮无会话也能防重）；恢复/取消：
  `(diagnosis_id, client_message_id)` 记在 `diagnosis_actions`。
- 工单：`(user_id, conversation_id, client_message_id)` 作用域，兼容旧口径回退。
- `running` 时再次请求返回 409 `DIAGNOSIS_BUSY`；终态 + 不同幂等键返回 `409 DIAGNOSIS_TERMINAL`。

### 3.3 中断与租约

- SSE 在 `done` 前断开：桥接层先同步调用收尾（`RunFinalizer` 单次落库），再限时回收生产线程；
  迟到线程写入被版本 CAS 拒绝。
- 执行期间最多每 20s `heartbeat()` 续租（`DIAGNOSIS_RUN_LEASE_SECONDS` 默认 600s）；
  超租约无心跳的 `running` 由下一次恢复请求按中断收尾并接管。
- 取消优先：已 `cancelled` 的记录不会被迟到的完成请求覆盖。

### 3.4 多轮追问、补参与替代取证

- 缺型号/报错码 → `question` 事件 + `waiting_user`；续接携带 `diagnosis_id + expected_version + answers`。
- 缺错误码暂停时**不消费**该步骤（`pending_steps` 保留，`pending_action` 记录缺失参数）；
  补参后按槽位回填并真正重新调用原工具。
- 用户说“记不清/没有” → 知识库检索替代取证，证据标 `substituted_for`；
  工具拒绝执行则记 `available=false` 缺口并补一次替代检索，不生成空报告。

### 3.5 证据 / 推测 / 缺口

- 每个计划步骤产出 `evidence`：`evidence_id / kind / source / available / error_code`；
  `available=false` 不得作为已确认事实。
- 报告固定分段：故障描述 → 排查过程 → 已确认事实（带 `[evidence_id]`）→
  分析与假设（模型输出整体降级）→ 数据缺口 → 处置建议 → 系统核对小节。
- 无可用证据时明确写“故障原因尚未确认”；`report_outline` 是同内容的结构化形态并持久化。

### 3.6 安全场景与路由

- 焦味、冒烟、过热：停止使用、断电、通风、建议人工，不调用设备工具，不给拆机建议。
- 路由优先级：强知识问询（无具体症状）→ 对话；具体症状 → 诊断；一般知识 → 对话；
  宽泛诊断关键词 → 诊断；LLM 兜底。

### 3.7 转人工（带诊断上下文）

- 带 `diagnosis_id` 时摘要全部来自服务端快照（`server_diagnosis_snapshot`）：
  `confirmed_facts / checks_done / gaps / references / assumptions / report_outline / pending_action / pending_question`；
  客户端 `evidence_summary`、`diagnostic_result` 不进入工单。
- 归属与版本校验在建单之前；`running → 409 BUSY`、`cancelled → 409 TERMINAL`、
  已 `handed_off` 且已有工单 → `200 + idempotent_replay`（不下发凭证）。
- 建单成功后原子关联（版本 CAS）；失败删单并返回错误，`diagnosis_linked` 如实反映。

---

## 4. 验收证据（历史与本轮分开列）

### 4.1 历史结果（2026-11-21，02 批）

| 检查项 | 命令 | 结果 |
|--------|------|------|
| 后端全量测试 | `.venv\Scripts\python.exe -m pytest tests -q` | `465 passed, 1 skipped`，44.78s |
| 前端单测 | `npx vitest run` | `42 passed`（含 `DiagnosticPanel.test.tsx` 5 项） |
| 前端生产构建 | `npm run build` | `tsc --noEmit` + `vite build` 成功 |
| 多轮案例校验 | `python eval\validate_multiturn_cases.py` | 24 例（dev=16, holdout=8）通过 |
| 三方案评测（有界） | `python eval\eval_multiturn.py --limit 2 --max-turns 2` | `model_available=false`，三方案 `status=blocked` |
| 模型阻塞证据 | `eval/results/multiturn_20261121_215939.json` | `APIStatusError: 402 ... Insufficient Balance` |

> 这些数字是**历史结果标签**，保留用于追溯，不代表当前代码的用例数。

### 4.2 本轮结果（2026-11-23 复测，修复 01–06 工作区）

| 检查项 | 命令 | 结果 |
|--------|------|------|
| 后端全量 + 覆盖率 | `.venv\Scripts\python.exe -m pytest tests -q -p no:cacheprovider -p no:langsmith --cov=agent --cov=rag --cov=api --cov=utils --cov=model --cov-report=term --cov-fail-under=0` | `503 passed, 1 skipped`，73.11s；`TOTAL 4863 语句 / 619 未覆盖 = 87%` |
| 前端单测 | `cd frontend && .\node_modules\.bin\vitest.cmd run` | `5 files / 48 tests passed`（AdminHandoffs 13、ChatPanel 9、DiagnosticPanel 10 等） |
| 静态检查 | `.venv\Scripts\python.exe -m ruff check .` | `All checks passed!`（I001 已由 05 批修复） |
| 忽略规则 | `git check-ignore -v data/diagnosis_state.db ...` | 命中 `.gitignore:87/88/93/94`，`git status` 中运行态库不再出现 |
| 文档编码 | 严格 UTF-8 回读 6 份文档 + `.gitignore` | U+FFFD 替换字符计数均为 0 |
| 覆盖率旧数据 | `coverage report --data-file=.coverage` | 旧统计 **37%**（含 `fail_under=70` 直接失败）；已不引用为保证值 |

**覆盖率口径（重要）**

- 87% 是**单次实测**：scope = `agent`、`rag`、`api`、`utils`、`model`；不含 `mcp_server`、`tests`、`scripts`。
- CI 门槛在 `.github/workflows/ci.yml` 为 `--cov-fail-under=65`；`pyproject.toml` 的
  `[tool.coverage.report] fail_under = 70` 只影响本地 `coverage report`。**阈值不是实测结果**。
- 仓库里的 `.coverage` 是 2026-09 前后的旧文件（37%），本文与 README 都不再拿它当当前覆盖率；
  需要当前值请重跑上面的命令。

---

## 5. 真实失败 / 修复案例与取舍

### 5.1 「客户端提前退出」在测试里不成立，落库变成 INTERNAL_ERROR

- **现象**：用 `TestClient` 的 `client.stream` 读一帧后直接退出，服务端生成器 `finally` 没有及时执行，
  首帧后断开的场景被记成 `failed / INTERNAL_ERROR`，看起来像「中断收尾没生效」。
- **修复**：改为直接 `await diagnose(...)` 拿到 `EventSourceResponse`，再 `await body_iterator.aclose()`，
  驱动真实路由生成器走关闭路径；断言落库为 `failed / DIAGNOSIS_STREAM_ABORTED`，且迟到 done 不覆盖。
- **取舍**：测试从「像用户一样调用」变成「显式控制 ASGI 响应体」，可读性略降，但换来了对真实关闭路径的覆盖；
  没有为了测试方便而在生产代码里加睡眠或钩子。

### 5.2 结构化报告打断 5 个旧断言

- **现象**：报告改成分段结构后，旧测试依赖「以下步骤的工具不可用」「基于以上已确认的排查数据」
  「推测性建议」等旧文案，5 个用例变红。
- **修复**：保留「排查过程」「处置建议」小节，并恢复 `_fallback_report` 作为兼容入口，
  让旧文案断言仍成立；新增的结构化断言覆盖事实区、假设区、缺口与证据 ID。
- **取舍**：没有去改旧测试的断言（那会把「兼容性」问题藏起来），而是接受多一个兼容函数；
  代价是 `nodes.py` 多一段兼容代码，收益是既有调用方与测试零破坏。

### 5.3 文档写「覆盖率 ≥70%」，仓库实测只有 37%

- **现象**：README 四处写「≥70%」，但 `coverage report` 读旧 `.coverage` 得到 `TOTAL 37%`，
  且因 `fail_under=70` 直接报 `Coverage failure`；CI 门槛实际是 65%——三个数字互相打架。
- **修复**：重跑一次带覆盖率的全量测试（得到 87%），把文档改为「单次实测 + 测量范围 + 日期」，
  阈值（CI 65 / pyproject 70）单独写成配置事实；历史 465 / 42 结果打上日期标签。
- **取舍**：没有保留「保证 ≥X%」的营销式表述——它无法随代码变化自我证明；
  代价是文档里多了一段口径说明，收益是任何读者都能复现同一数字。

---

## 6. 演示脚本

完整脚本（含「已清滤网后的调整」「刷新/重启」「可控工具失败」「带上下文转人工」「SSE 中断」）
见 [DEMO-SCRIPT.md](DEMO-SCRIPT.md)。

- **未录制真实模型演示**：发布检查不调用付费模型；早期有余额 402 记录，随后有小规模成功冒烟，不能把历史错误当作当前账户状态。
- 脚本已标注每步的「可验证证据」与「未验证部分」；恢复额度后可按镜头清单直接录制。
- 工具失败注入已验证到工具层：`MCP_CALL_TIMEOUT_SECONDS=0.1` 时 `query_device_status` 返回
  固定安全文案 `工具调用失败，请稍后重试`；整链在真实模型下的报告措辞未验证。

---

## 7. 未运行 / 未验证清单（如实标注）

1. **真实模型质量对比**：2026-11-23 有 2 个 dev 案例的成功模型记录（见 FIX-05-REPORT.md）；旧评分器存在分片拼接、工具计数及续接路径问题，发布前已修正并做离线回归。旧结果只保留为历史轨迹，未重跑付费评测，不能作为质量提升证据。
2. **浏览器 E2E / 录屏**：未执行；前端只跑 vitest 单测与（历史批次）生产构建。
3. **Docker 构建 / compose 起服务**：本轮未跑 `docker compose config/build`。
4. **CI 远端运行**：未触发 GitHub Actions，`ci.yml` 的覆盖率门槛未在远端验证过。
5. **多进程 / 多实例并发压测**：未做；租约接管是单机 SQLite 语义。
6. **mypy 全仓**：本轮未跑；历史上 mypy 在 CI 里是 `|| true`（非阻断），且已知 `state_store.py`、
   `nodes.py`、`graph.py` 有既有类型问题。
7. **真实库 `data/diagnosis_state.db` / `data/handoff.db` 的再次核对**：本轮只做忽略规则，未改数据。
8. **04 / 05 批次**：05 的执行者记录见 FIX-05-REPORT.md；04 有代码和前端回归，未有单独实施报告，不据此宣称独立验收。

---

## 8. 剩余限制

1. **模型质量证据不足**：历史小样本冒烟与旧评分均不足以证明质量提升，当前未完成修正后的 holdout 评测。
2. **状态存储为本地 SQLite**：单机演示级；多实例需外部数据库，写并发有限。
3. **会话历史仍是进程内存**：重启后历史丢失；只有诊断状态和工单可恢复。
4. **执行租约**：单次阻塞超过 600s 且没有任何心跳事件时，仍可能被判失联（可调 `DIAGNOSIS_RUN_LEASE_SECONDS`）。
5. **`user_id` 是演示身份**：客户端可自报，不构成认证；工单真正凭证只有一次性 `access_key`。
6. **设备数据为模拟源**（CSV / Mock），无真实 IoT 接入。
7. **覆盖率是单次实测**（87%，scope 见 §4.2），不随 CI 自动更新；旧 `.coverage` 可能误导，请重跑。
8. **前端未展示全部新字段**：`execution` / `report_outline` 后端已返回，前端类型与 UI 是否展示以 `frontend/src/lib/types.ts` 现状为准。
9. **文档截图/演示素材**：未录制，只有文字脚本。

---

## 9. 接口契约（与 `docs/api.md` 同步）

### 9.1 HTTP

- `POST /api/diagnose`：`query / user_id / conversation_id / diagnosis_id / expected_version / answers / client_message_id`
- `GET /api/diagnose/{diagnosis_id}?user_id=`：只读快照，含 `status / version / pending_question / pending_action /
  evidence / report / report_outline / execution / last_interrupt / ticket_id / error_code`
- `POST /api/diagnose/{diagnosis_id}/cancel?user_id=`：取消（幂等）
- `POST /api/handoff`：`diagnosis_id / diagnosis_version / evidence_summary / pending_question /
  client_message_id / user_id / conversation_id`

### 9.2 事件（共 17 种）

`session / route / thinking / message / tool_start / tool_end / plan / step / replan / report /
question / evidence / error / done / handoff_suggested / handoff_created / handoff_human_service`；
不可丢弃：`handoff_* / question / report / error / done`。

### 9.3 错误码

`DIAGNOSIS_NOT_FOUND`、`DIAGNOSIS_BUSY`、`DIAGNOSIS_TERMINAL`、`DIAGNOSIS_VERSION_CONFLICT`、
`DIAGNOSIS_CANCELLED`、`DIAGNOSIS_STREAM_ABORTED`、`SERVICE_RESTARTED`、`DIAGNOSIS_TICKET_CONFLICT`、
`TOOL_ARGUMENT_INVALID`、`INTERNAL_ERROR`。

### 9.4 数据库

- `diagnoses(diagnosis_id PK, conversation_id, user_id, status, version, client_message_id,
  state_json, report, ticket_id, error_code, created_at, updated_at)`
- `diagnosis_actions(diagnosis_id, client_message_id, action, created_at)`
- 唯一索引：`(conversation_id, client_message_id)`（另含 user 作用域索引）；工单：
  `(user_id, conversation_id, client_message_id)` 与旧口径回退。

---

## 10. 复现命令（本轮）

```powershell
# 后端全量 + 覆盖率（Windows PowerShell；TEMP 指向 D 盘避免写 C 盘）
$env:TEMP='D:\temp\dsh'; $env:TMP='D:\temp\dsh'
.\.venv\Scripts\python.exe -m pytest tests -q -p no:cacheprovider -p no:langsmith `
  --cov=agent --cov=rag --cov=api --cov=utils --cov=model --cov-report=term --cov-fail-under=0
# → 503 passed, 1 skipped；TOTAL 87%

cd frontend; .\node_modules\.bin\vitest.cmd run   # → 5 files / 48 tests passed
cd ..; .\.venv\Scripts\python.exe -m ruff check .  # → All checks passed!
```
