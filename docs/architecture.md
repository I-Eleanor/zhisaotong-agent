# 架构设计文档（Architecture）

> 本文档说明「智扫通」扫地机器人智能客服系统的架构设计决策、核心数据流与扩展性分析。
> 配套接口文档见 [api.md](api.md)；整体结构见根目录 [README.md](../README.md)。

---

## 1. 设计目标

| 目标 | 说明 |
|------|------|
| **多 Agent 协作** | 将「客服问答」「设备诊断」「知识检索」三类能力拆分为独立 Agent，各司其职、便于演进 |
| **流式体验** | 后端以 SSE 方式逐事件推送，前端实时渲染思考/工具调用/报告过程 |
| **模拟设备数据** | 诊断链路通过 MCP Client/Server 工具层访问**模拟设备状态与运行日志**（CSV / Mock 数据源），而非真实设备平台 |
| **可测试性** | 模型工厂懒加载、依赖可打桩，使整套逻辑可在无 API Key / 无 GPU 下用 pytest 验证 |
| **可部署** | 固定依赖版本，Docker Compose 一键启动 API + 前端 |

---

## 2. 总体分层

```
React 前端 ──HTTP+SSE──▶ FastAPI(API 层) ──▶ Orchestrator(路由)
                                            │
              ┌─────────────────────────────┼─────────────────────────────┐
              ▼                             ▼                             ▼
       ConversationAgent            DiagnosticAgent                KnowledgeAgent
       (ReAct + 多轮记忆)          (Plan-Execute-Replan)          (RAG 总结包装)
                                                    │
                                                    ▼  ToolRouter（白名单路由）
                                            MCP Client（stdio 子进程适配层）
                                          DeviceMcpClient / LogMcpClient
                                                    │
                                                    ▼
                                            MCP Server(stdio)
                                          device_server / log_server
                                                    │
                                                    ▼
                                    模拟设备数据（CSV / Mock Repository）
              └─────────────────────────────┬─────────────────────────────┘
                                            ▼
                              模型层(LLM+Embedding) + 存储层(ChromaDB/会话存储)
```

---

## 3. 三 Agent 设计决策

### 3.1 Orchestrator（意图路由）

- **职责**：接收用户 query + history，决定交给哪个 Agent。
- **策略**：
  1. 关键词命中（如「故障」「报错」「不工作」「诊断」）→ 直接路由 `diagnostic`；
  2. 否则交给 LLM 做意图分类（conversation / diagnostic），避免误判。
- **决策理由**：关键词路径零延迟、可解释；LLM 兜底覆盖模糊表述。二者结合兼顾速度与召回。

### 3.2 ConversationAgent（对话 / 客服）

- **模式**：LangChain ReAct（`create_agent` + `bind_tools`）。
- **多轮记忆**：`ConversationBuffer` 分层存储，超过 `max_rounds` 后由 `Summarizer` 将早期轮次压缩为一条 system 摘要，保留最近 N 轮原文。
- **工具**：`rag_summarize`（知识库问答）等。
- **事件协议**：统一 `AgentEvent`（`type` / `content` / `data` / `agent`），通过 `_to_events` 把 LangChain 的 AIMessage / ToolMessage 翻译成前端可消费的流式事件。

### 3.3 DiagnosticAgent（诊断）

- **模式**：LangGraph `StateGraph` 编排的 **Plan-Execute-Replan** 循环。
- **六个节点**：
  | 节点 | 职责 |
  |------|------|
  | `clarify_node` | 缺型号 / 报错码等关键槽位时产出 `question` 事件并暂停（`waiting_user`），不强行给出空报告 |
  | `safety_node` | 焦味、冒烟、过热等场景先停止一般排查：停用、断电、通风、建议转人工，不调用设备工具 |
  | `planner_node` | 依据故障描述与会话历史生成结构化排查计划（JSON 步骤列表） |
  | `executor_node` | 按步骤经 `ToolRouter` 选择诊断工具（设备状态 / 运行日志 / 错误码 / 维护 / 知识检索）并执行，逐步产出 `evidence` |
  | `replanner_node` | 据执行结果决定 `continue` / `replan` / `end`；达上限 5 轮强制结束 |
  | `reporter_node` | 汇总结果生成结构化报告（已确认事实 / 分析与假设 / 数据缺口 / 处置建议）与 `report_outline` |
- **迭代保护**：`MAX_ITERATIONS = 5`，防止模型陷入无限循环。
- **决策理由**：Plan-Execute-Replan 比单次 ReAct 更适合「先有方案、再逐步取证」的运维诊断场景，过程对前端透明（plan / step / replan / report 事件）。

### 3.4 KnowledgeAgent（知识库）

- **职责**：对 RAG 结果做总结包装，供 ConversationAgent 在工具调用中使用。
- **组件**：`RagSummarizeService` = ChromaDB 向量检索 + `CrossEncoderReranker` 重排 + LCEL 生成链。
- **增量入库**：不再用「全局 MD5 追加」判断，改为文档身份清单 + 影子代号：
  - 源文件以 `document_id`（规范化相对路径）+ SHA-256 内容哈希 + 处理指纹（切分参数 /
    解析方式 / Embedding 维度）识别；新增、修改、删除按文档粒度对账；
  - 每次变更新建 `agent_gen_<n>` 影子集合，校验通过后用 SQLite 短事务 CAS 切换活动指针；
  - 未变文档复用上一代向量，读取失败沿用上一版内容；构建期旧代继续对外服务；
  - `VectorStoreService.load_document()` 仅保留为旧入口兼容（MD5 清单只增不删的已知缺陷）。

---

## 4. 核心数据流

### 4.1 客服问答（流式）

```
用户输入(query, history)
  → Orchestrator.route → conversation
  → ConversationAgent.run
       ├─ ConversationBuffer 注入历史
       ├─ ReAct Loop: LLM → tool_call(rag_summarize) → observation → ...
       └─ 每个中间步骤 → AgentEvent
  → sse_bridge: 同步生成器 → asyncio.Queue → EventSourceResponse(SSE)
  → 前端逐事件渲染
```

### 4.2 设备诊断（Plan-Execute-Replan）

```
用户输入(query, user_id, conversation_id, diagnosis_id?, answers?)
  → Orchestrator.route → diagnostic
  → DiagnosticAgent.run(query, history, prior_state, answers, sink)
       clarify（缺型号/报错码）→ [question 事件] → 暂停，状态 waiting_user
       safety（焦味/冒烟/过热）→ [report 事件] → 停止一般排查，不调设备工具
       planner → [plan 事件]（结合会话历史与已确认槽位）
       loop(max 5):
         executor → [step 事件] + [evidence 事件] → ToolRouter → MCP Client → MCP Server → CSV/Mock
         replanner → [replan 事件] → continue / replan / end
       reporter → [report 事件]（结构化：事实 / 假设 / 缺口）
       → [done 事件]（携带 outcome 与最终 status）
  → SSE 推送至前端「设备诊断」Tab
```

设备状态与日志工具默认经 MCP Client 执行（`DEVICE_DATA_PROVIDER=mcp`，
默认值）；单元测试可注入 `direct` 直连 Provider 避免反复启动子进程。

**状态机与终态**

```
created → running → waiting_user → running → … → completed | failed | handed_off | cancelled
```

- `waiting_user` 是唯一可续接的非终态；其余为终态，不再接受恢复请求。
- 每个请求都带 `expected_version`，服务端按版本 CAS 写入；冲突返回 `409` + `current_version`。
- 执行结局 `outcome`（`completed / waiting_user / handed_off / cancelled / failed / interrupted`）
  映射到落库状态与错误码；`GET` 快照的 `execution` 字段返回最近一次结局。
- 未完成收尾的三类兜底：客户端断开（`interrupted → failed/DIAGNOSIS_STREAM_ABORTED`）、
  执行线程超租约无心跳（同样按 interrupted 收尾后由新请求接管）、进程重启
  （`recover_interrupted()` 把残留 `running` 置为 `failed/SERVICE_RESTARTED`）。

**持久化边界**：诊断状态（槽位、问题、证据摘要、报告、`report_outline`、`pending_action`、
`last_interrupt`、工单号）落 SQLite；**不保存**原始工具响应、密钥、绝对路径。
会话历史仍是进程内存，重启后丢失——诊断归属以 SQLite 记录为准，因此重启后仍可用同一
`diagnosis_id` 续接（`conversation_id` 可省略）。

**补参与替代取证**：缺错误码等参数而暂停时，待执行步骤不消费（留在 `pending_steps`，
`pending_action` 记录缺失参数）；补参后按槽位回填并真正重新调用原工具。
用户明确表示“记不清/没有”时不再追问，改为知识库检索做替代取证，证据标 `substituted_for`；
工具本身拒绝执行则记 `available=false` 缺口并补一次替代检索，不生成空报告。

**SSE 桥接与中断**：同步生成器经 `sse_bridge` 转异步流；桥接层记录是否已见到 `done`，
客户端在 `done` 前离开时先同步调用收尾回调（`RunFinalizer` 单次落库），再限时回收生产线程，
迟到线程的写入被版本 CAS 拒绝。

### 4.3 知识库管理

```
上传/替换/删除 → 原子落盘 data/（document_id 规范化相对路径）→ 同步作业入队
                      │
                      ├─ 手动 POST /api/knowledge/rebuild（线程池，阻塞至完成）
                      └─ 可选低频轮询（目录签名 → 稳定窗口 → 入队）
                      ▼
             build_generation（同一把构建锁）
               扫描对账（清单：added / modified / unchanged / deleted / read_failed）
               → 影子集合 agent_gen_<n>（未变文档复用旧向量）
               → 校验块数 / 维度 / 文档覆盖 / 源文件未再变化
               → CAS 切换活动指针（失败或过期构建不发布）
               ▼
        查询：每次解析活动代号 → 只读该代 → 结果元数据/来源带 generation
```

- 没有「删库重建」步骤：旧代在新代发布前一直可查；删除只在完整枚举时推断，
  新代发布后才不再命中。源目录整体不可用或 0 块可构建时拒绝发布空索引。
- 发布后重启：活动指针在 `<向量库目录>/kb_generations.db`，重启读最后成功版本；
  构建中崩溃留下的 `building` 记录可被识别为 `abandoned`，不会当成已发布版本。
- 维护清理：`python -m rag.kb_builder --cleanup --keep-previous 1 --force`（建议停服；
  进程内有在途读者时跳过该集合）。
- 一致性窗口：轮询模式下，源目录变化到新代发布之间存在「轮询周期 + 稳定窗口 + 构建耗时」
  的窗口，窗口内查询返回上一代；这是无空窗发布换来的有界延迟，不是实时同步。
- 边界：单机、单应用进程、单活动集合；多 worker / 多副本不在支持范围。

### 4.4 人工转接（Handoff）

当用户主动要求转人工（关键词命中）时，Orchestrator 拦截并自动创建人工工单，形成「用户 → 工单 → 管理员回复 → 用户回查」的完整闭环：

```
用户输入转人工关键词
  → Orchestrator 拦截 → [handoff_suggested 事件]
  → 自动创建工单（SQLite，status=pending）→ [handoff_created 事件，携带 ticket_id + access_key + status]
  → [done 事件]
  → 用户侧：前端仅内存保存 access_key
  → 管理员 POST /api/admin/login（校验 ADMIN_TOKEN）→ 下发 HttpOnly 会话 Cookie（admin_session）
  → 管理员 GET /api/admin/handoffs* 查看工单列表与上下文（对话摘要 / RAG 来源 / 诊断结果）
  → 管理员 POST /api/admin/handoffs/{ticket_id}/reply 回复 → 状态置为 resolved / processing...
  → 用户 GET /api/handoff/{ticket_id}?access_key=... 查询 → 看到 human_reply 与 resolved
```

**带诊断上下文转人工**

- 请求带 `diagnosis_id` 时，工单摘要一律由服务端诊断快照生成（`summary_source: server_diagnosis_snapshot`）：
  `confirmed_facts` / `checks_done` / `gaps` / `references` / `assumptions` /
  `report_outline` / `pending_action` / `pending_question`；客户端传来的
  `evidence_summary`、`diagnostic_result` 不进入工单。
- 归属（`user_id` + `conversation_id`）与 `diagnosis_version` 校验都在建单之前，校验失败不产生工单；
  `running → 409 DIAGNOSIS_BUSY`，`cancelled → 409 DIAGNOSIS_TERMINAL`；
  已 `handed_off` 且已有绑定工单 → 直接返回该工单（`200` + `idempotent_replay`，不再下发凭证）。
- 建单成功后原子关联诊断（`attach_ticket`，版本 CAS）；`created / waiting_user → handed_off`，
  `completed / failed` 只挂 `ticket_id` 不改终态；关联失败会删除刚建工单并返回错误，
  响应里 `diagnosis_linked` 如实反映是否关联成功。

**安全设计**

- `access_key` 仅创建时下发一次；SQLite 只存 SHA-256 哈希（`access_key_hash`）；前端仅内存保存、不渲染；管理接口与任何 SSE 事件、日志均不回显 `access_key` / `access_key_hash`。
- 管理会话 Cookie（`admin_session`）为 `HttpOnly` / `Secure` / `SameSite=lax` / `Max-Age`，服务端内存校验，旧版请求头鉴权方式已弃用。
- 管理接口统一校验服务端会话；`ADMIN_TOKEN` 未配置时管理端整体禁用（403）。

**MVP 局限**

- 管理会话为**单进程内存**存储，服务重启后失效，需重新登录；
- 跨源部署需后端 CORS `allow_credentials`，且开启凭据跨源时 `CORS_ORIGINS` **不能配置为 `*`**；
- SQLite **多 worker 写并发能力有限**；
- 不支持**实时人工聊天与 WebSocket**，用户侧通过凭 `access_key` 再次查询获取状态更新。

---

## 5. 设备数据服务边界（MCP Client/Server 与 Provider）

### 5.1 真实调用链

诊断 Agent 的设备类工具（`query_device_status` / `query_device_logs`）**默认经 MCP 执行**，
实际调用链为：

```
DiagnosticAgent
  → ToolRouter（工具白名单 + 参数补全 + 失败包装）
  → MCP Client 适配层（agent/mcp_client/：StdioServerParameters + stdio_client + ClientSession）
  → stdio MCP Server 子进程（mcp_server/device_server.py / log_server.py）
  → CsvDeviceStatusService / MockDeviceLogService（模拟数据源）
```

每个工具调用是一个完整的「启动子进程 → initialize 握手 → call_tool → 关闭」生命周期，
无长连接、无子进程泄漏。MCP Client 负责超时控制、连接失败捕获、结果文本提取，
并识别 Server 返回的「数据不可用」哨兵文本，还原为 `ServiceUnavailableError`。

> **有意设计：每次调用启动独立 stdio Server 子进程。** 这是演示级的刻意取舍：
> 每次调用新建子进程、独立事件循环、用完即关闭，换来无状态的简单性——不维护
> 长连接、不做子进程池、不处理 Server 崩溃后的重连状态机。代价是每次调用有
> 进程启动开销（毫秒级到秒级）。生产若要降本可改为长连接 / 进程复用，但这会
> 引入生命周期管理复杂度，故当前不实现。

### 5.2 Direct / MCP 双 Provider

统一接口 `DeviceDataProvider`：

```python
class DeviceDataProvider(Protocol):
    def query_status(self, user_id: str) -> str: ...
    def query_logs(self, user_id: str, days: int = 7) -> str: ...
```

- `DirectDeviceDataProvider`：进程内直连 CSV / Mock 服务（保留直接调用能力）；
- `McpDeviceDataProvider`：经 MCP Client 调用 MCP Server（主链路默认实现）。

由环境变量 `DEVICE_DATA_PROVIDER`（默认 `mcp`）或构造注入选择。二者的输出格式
（`设备ID：device-xxxx` 头 + 服务文本）与归属校验完全一致，可无缝切换。

### 5.3 为什么 MCP 作为可替换的数据服务边界

- **主链路真正走 MCP**：DiagnosticAgent 不直接 import CSV/Mock 服务，设备数据
  统一经 MCP Client 获取，服务端可独立部署、替换数据源；
- **单元测试快**：测试注入 `direct` Provider，避免反复拉起子进程；
- **失败易切换**：MCP 故障时可配置回退 `direct`，架构边界清晰；
- **耦合隔离**：MCP 调用代码集中在 `agent/mcp_client/`，不混入 ToolRouter /
  编排逻辑。

### 5.4 用户、会话、设备的区别

| 概念 | 说明 |
|------|------|
| `user_id` | 演示用户标识（默认 `1001`；注册表映射 1001-1010 到各自设备）。未传时回退默认演示用户，不再随机生成 |
| `conversation_id` | 服务端生成的会话标识，保存 `{user_id, messages, created_at, updated_at}`；**进程内存**实现，重启后会话历史丢失（诊断状态另存 SQLite，可跨重启续接，见 4.2） |
| `device_id` | 经设备注册表（`agent/services/device_registry.py`）由 `user_id` 解析；`user_id → device_id → 设备状态` 链路在服务端与客户端双重校验 |

每次请求校验 `conversation_id` 是否属于当前 `user_id`，不归属则返回 403
`CONVERSATION_ACCESS_DENIED`；未知用户不发起任何子进程调用。

### 5.5 模拟数据来源

- **设备状态**：`CsvDeviceStatusService` 读取 `data/extermal/records.csv`；
- **运行日志**：`MockDeviceLogService` 基于 `user_id` 派生可复现日志。

当前项目**不包含真实设备联网、IoT 网关和云平台接入**；设备状态与运行日志均为
可复现的模拟数据。MCP Server 内部继续复用这两个服务，不另起数据源。

### 5.6 MCP 失败降级策略

MCP Client 的失败（连接失败 / 工具不存在 / 调用超时 / Server 意外退出 / 返回为空）
统一映射为 `MCPConnectionError` 族（`stage="mcp"`、`error_code=TOOL_UNAVAILABLE`），
由 ToolRouter 转换为 `StepResult(success=False)`，用户只看到固定安全文案
「实时设备数据暂时不可用，本步骤已跳过，后续建议将基于已有知识生成」。
不泄漏子进程命令、本地路径、API Key、Python 异常原文或用户内部标识。

---

## 6. SSE 桥接设计

后端 `orchestrator.execute` 是**同步生成器**，而 FastAPI 需要异步响应。为不触碰 LangChain 的异步中间件，采用桥接模式：

```
sse_bridge(gen_factory):
  queue = asyncio.Queue()
  stop  = threading.Event()
  # 线程池跑同步生成器，把每个 AgentEvent put 进 queue
  # 异步端从 queue 取事件，封装成 SSE(data=JSON) 逐条 yield
  # 生成器结束 → put None → 关闭
```

- 线程池：`ThreadPoolExecutor`
- 同步/异步边界：`asyncio.Queue` + `threading.Event`
- 优点：复用现有同步 Agent 代码，无需改造为原生 async。

---

## 7. 扩展性分析

| 扩展点 | 做法 |
|--------|------|
| **新增 Agent** | 在 `Orchestrator.route` 增加分支 + 注册新 Agent 类，前端加 Tab 即可 |
| **新增诊断工具** | 在 `agent/tools/diagnostic_tools.py` 用 `@tool` 注册，`tool_router.py` 增加 `ToolSpec` 并同步 `ALLOWED_TOOLS` 白名单 |
| **接入更多 MCP Server** | 复制 `mcp_server/*_server.py`（FastMCP + `@mcp.tool()`），在 `agent/mcp_client/` 增加对应 Client，由诊断工具以 stdio 拉起 |
| **替换设备数据源** | 实现新的 `DeviceDataProvider` 或新增 MCP Server；`DEVICE_DATA_PROVIDER` 切换，ToolRouter 无感知 |
| **替换 LLM** | 仅改 `model/factory.py` 与 `config/rag.yml`，上层无感知（依赖 `get_chat_model()` 抽象） |
| **替换向量库** | 重写 `rag/vector_store.py` 的 `VectorStoreService`，接口保持稳定 |
| **前端框架替换** | API 为纯 HTTP+SSE，任何能消费 SSE 的客户端均可对接 |

---

## 8. 关键设计取舍

- **同步 Agent + SSE 桥接** 而非全异步：降低对 LangChain 异步中间件的耦合，代码更易测试。
- **MCP Client/Server 工具层**：诊断数据来源与 Agent 逻辑解耦，主链路经 stdio 子进程访问模拟数据，可独立部署/替换数据源；配合 `direct` Provider 让单元测试不依赖子进程。
- **设备数据默认经 MCP**：`DEVICE_DATA_PROVIDER=mcp` 为生产默认，ToolRouter 不直连 CSV/Mock 服务，保证"文档说走 MCP、实际也走 MCP"。
- **懒加载模型工厂**：`get_chat_model()` / `get_embed_model()` 首次调用才实例化，导入 `api.main` 无需 API Key，便于容器启动与测试打桩。
- **Mock 友好的测试**：测试通过 monkeypatch `ChatModelFactory.generator` / `EmbeddingsFactory.generator` 注入确定性假模型，整套 pytest 零 API 费用、零网络。
- **诊断状态用本地 SQLite 而非内存**：换来刷新/重启可续接、终态可审计；代价是单机写并发有限（单 worker 演示级），多实例需换外部数据库。
- **执行租约 + 版本 CAS 而非进程锁**：客户端断开后不必等执行线程退出就能落终态；代价是单次阻塞超过租约（默认 600s，`DIAGNOSIS_RUN_LEASE_SECONDS`）仍可能被判失联。
- **报告以结构化事实为主、模型结论降级为假设**：宁可写“故障原因尚未确认”，也不把模型推断塞进事实区；代价是报告更长，且需要证据 ID 贯穿。
