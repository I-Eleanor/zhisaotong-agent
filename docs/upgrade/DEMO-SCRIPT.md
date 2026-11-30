# 演示脚本 · 多轮诊断 / 刷新重启 / 可控失败 / 带上下文转人工

- 项目根目录：`D:\Pycham\study\RAG\Agent_project`
- 适用版本：修复 01–06 之后的工作区状态（2026-11-23 复测：后端 503 passed / 前端 48 passed）
- **录制状态：尚未录制真实模型视频。** 发布检查不调用付费模型；历史既有 402 记录也有小规模成功冒烟，账户即时可用性未重查。以下步骤是操作脚本，不能代替浏览器端到端或真实模型效果证据；录制时需要重新确认环境并注明版本。
- 端口口径：后端 `8000`；前端开发 `5173`（`frontend/vite.config.ts`）；Docker 前端 `8511`。

---

## 0. 准备

```powershell
# 后端（项目根目录）
.\.venv\Scripts\activate            # 或直接用 .\.venv\Scripts\python.exe
$env:DIAGNOSIS_DB_PATH = "D:\temp\dsh\demo_diagnosis.db"   # 演示库与本地库隔离，避免污染 data/
$env:HANDOFF_DB_PATH   = "D:\temp\dsh\demo_handoff.db"
uvicorn api.main:app --host 0.0.0.0 --port 8000

# 前端（新终端）
cd frontend
npm run dev                          # 打开 http://localhost:5173
```

- 演示用户固定 `1001`（映射到模拟设备）；`user_id` 是演示身份，不是认证。
- 诊断状态落在 `DIAGNOSIS_DB_PATH`，演示结束后可直接删掉这两个临时库（不要删 `data/` 下的真实库）。

---

## 1. 场景 A：用户说「滤网已经清过了」——计划要调整，不重复已做动作

**目的**：展示「已确认事实 + 此前对话历史」会进入计划上下文，续接时不重复执行已完成步骤；
而不是把「清洗滤网」再推荐一遍。

1. 诊断 Tab 输入：`清洁效率明显变低，边刷好像总被卡住`。
2. 若出现追问（型号 / 报错码），按提示回答；随后在下一轮补充：
   `滤网我已经拆洗过了，边刷上的头发也清过了，还是有这个问题`。
3. 观察：
   - `plan` / `replan` 事件中的步骤不再包含「清洗滤网」「清理边刷」这两步；
   - `step` 事件只对应新方向（如运行日志、错误码、维护建议、知识检索）；
   - 已完成的步骤不会因为续接而重跑（同一 `diagnosis_id`、同一 `version+1`）。

**可验证证据（机制层）**

- `planner_node` 把 `history` 与「用户已确认的事实」拼进计划 prompt（`agent/diagnostic/nodes.py`、`prompts/diagnostic_plan.txt`）；
- `prompts/diagnostic_replan.txt` 明确要求 `steps` **只包含接下来要执行**的步骤、不含已完成步骤；
- 续接只消费 `pending_steps`，已完成步骤不会重跑（`tests/test_diagnosis_multiturn.py` 覆盖）。

**未验证部分（如实标注）**：模型是否一定会从计划里删掉「清洗滤网」这一步，取决于模型输出；
本批没有真实模型额度，未做端到端核对。恢复额度后按上面第 3 步核对即可。

---

## 2. 场景 B：刷新恢复（页面不中断服务端执行）

1. 发起诊断后立刻按 **F5**（或在 `running` 时刷新）。
2. 预期：会话与诊断状态从 `sessionStorage` 的 `diagnosisId` 恢复；`GET /api/diagnose/{id}`
   覆盖本地状态；执行中显示「排查进行中」并每 2.5s 轮询；已完成则直接显示报告。
3. 来源：`frontend/src/components/chat/DiagnosticPanel.tsx`（恢复与轮询）、
   `tests/test_api_diagnosis_state.py`（GET 快照字段）。

```powershell
# 等价 CLI：查快照
curl.exe "http://localhost:8000/api/diagnose/<diag_id>?user_id=1001"
```

---

## 3. 场景 C：服务重启（残留 running 不伪造完成，waiting_user 可续接）

1. 发起一条会**追问**的诊断（例如缺型号），让状态停在 `waiting_user`。
2. 直接 `Ctrl+C` 停掉 uvicorn，再重新 `uvicorn api.main:app --port 8000` 启动。
3. 预期：
   - 启动时 `recover_interrupted()` 把**残留 `running`** 置为 `failed/SERVICE_RESTARTED`（有日志）；
   - `waiting_user` 仍是 `waiting_user`，**带同一 `diagnosis_id`**（可省略 `conversation_id`）即可续接，
     返回的 `conversation_id` 仍是原会话标识；
   - 不会出现「重启后诊断永远 running / 一直 409 BUSY」。

```powershell
# 重启后续接（answers 里补上追问的槽位）
curl.exe -N -X POST http://localhost:8000/api/diagnose `
  -H "Content-Type: application/json" `
  -d "{\"query\":\"\",\"user_id\":\"1001\",\"diagnosis_id\":\"<diag_id>\",\"expected_version\":<v>,\"answers\":[{\"slot\":\"model\",\"value\":\"X1 Omni\"}],\"client_message_id\":\"demo-resume-1\"}"
```

**证据**：`agent/diagnostic/state_store.py::recover_interrupted()`、
`tests/test_diagnosis_recovery_idempotency.py`、`tests/test_diagnosis_state.py`。

---

## 4. 场景 D：可控工具失败（工具不可用 → 证据 available=false → 报告写缺口）

**目的**：演示工具失败时**不编造数据**：证据标 `available=false`，报告进入「数据缺口」，
处置建议基于已有知识，而不是把失败当已确认事实。

1. 关闭 API，用「工具必失败」的配置重启（注入 MCP 超时，设备类工具启动即超时）：

   ```powershell
   $env:MCP_CALL_TIMEOUT_SECONDS = "0.1"
   uvicorn api.main:app --host 0.0.0.0 --port 8000
   ```

2. 发起诊断 `清洁效率低，帮我看看设备状态和最近日志`。
3. 预期：
   - `step` 事件的工具步骤 `available=false`，`content` 为固定安全文案（不泄漏子进程/路径/异常）；
   - 报告出现「数据缺口：实时设备数据不可用」，事实区不含设备读数；
   - 若模型不可用（402），报告整体降级为固定兜底文案，也不会伪造读数。

**工具层已验证（2026-11-22 本机实测）**：设置 `MCP_CALL_TIMEOUT_SECONDS=0.1` 后直接调用
`query_device_status`，MCP 连接在启动阶段超时，工具返回固定文案 `工具调用失败，请稍后重试`，
日志标记 `McpServerStartupError`。
**未验证**：整条诊断链路在真实模型下对 `available=false` 的报告措辞（模型额度阻塞）。

---

## 5. 场景 E：带上下文转人工

1. 在诊断面板点「转人工客服」并确认。
2. 预期：工单卡片显示 `ticket_id`，诊断状态变为 `handed_off`；`handoff_created` 事件带一次性 `access_key`。
3. 管理端 `POST /api/admin/login`（`ADMIN_TOKEN`）→ `GET /api/admin/handoffs/{ticket_id}` 查看上下文：
   - `confirmed_facts` / `checks_done` / `gaps` / `references` / `assumptions` /
     `report_outline` / `pending_action` 全部来自服务端诊断快照（`summary_source: server_diagnosis_snapshot`）；
   - 客户端提交的 `evidence_summary`、`diagnostic_result` 不进入工单；
   - 工单里没有 `access_key` / `access_key_hash`，也没有原始工具响应。
4. 重复提交同一 `(user_id, conversation_id, client_message_id)` → `200 + idempotent_replay: true`，
   不重复建单，也不再下发 `access_key`。

**证据**：`api/routes/handoff.py`、`agent/diagnostic/handoff_summary.py`、
`tests/test_handoff_diagnosis_link.py`（10 例）。

---

## 6. 场景 F：客户端中途离开（SSE 中断）

1. 发起诊断，在首帧 `session` 到达后**立刻关闭页面 / 断开网络**（不要等到 `done`）。
2. 预期：服务端立即收尾，`GET` 显示 `failed / DIAGNOSIS_STREAM_ABORTED`、`execution=interrupted`；
   若中断前已追问 → `waiting_user`，已出报告 → `completed`，已建工单 → `handed_off`；
   迟到的执行线程再写库会被版本 CAS 拒绝，不会把终态改回 `running`。
3. 若执行线程卡住不返回：租约（`DIAGNOSIS_RUN_LEASE_SECONDS`，默认 600s）到期后的下一次恢复请求
   按中断收尾并接管，不再永久 409 BUSY。

**证据**：`tests/test_diagnosis_abort_and_evidence.py`（9 例，含 `body_iterator.aclose()` 模拟真实断开）。

---

## 7. 录制清单（恢复模型额度后）

| 镜头 | 时长 | 场景 | 关键画面 |
|------|------|------|----------|
| 1 | 0–10s | 首页 | `http://localhost:5173`，对话 / 诊断 / 报告 / 工单 |
| 2 | 10–30s | A 已清滤网后的调整 | 追问 → 补充「滤网已洗」→ 新计划不含清洗步骤 |
| 3 | 30–45s | D 可控工具失败 | 证据「不可用」徽标 + 报告数据缺口 |
| 4 | 45–60s | B 刷新恢复 | F5 后报告还在，running 时轮询 |
| 5 | 60–70s | C 重启 | 停服重启 → GET 显示 `SERVICE_RESTARTED` / 可续接 |
| 6 | 70–85s | E 转人工 | 工单卡片 + 管理端摘要（事实/缺口） |
| 7 | 85–90s | F 中断 | 关页后 GET 为 `DIAGNOSIS_STREAM_ABORTED` |

> 录制时请把模型输出中的确定性结论指出为「分析与假设」，不要把它当已确认事实展示。
