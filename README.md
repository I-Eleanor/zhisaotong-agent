# 智扫通 - 扫地机器人智能客服系统

> RAG + 多 Agent 协作的扫地机器人专业智能客服。FastAPI + SSE 流式输出，诊断链路采用 Plan-Execute-Replan 编排，通过 MCP Client/Server 工具层访问**模拟设备状态与运行日志数据**（底层为 CSV/Mock 数据源，模拟真实设备平台）。

**多轮诊断与知识库增量同步 · 后端离线回归649项通过、前端49项通过 · 语句覆盖率87.09%（发布检查记录）· GitHub Actions**

发布范围、后续定向回归及未验证项见 [发布检查记录](docs/upgrade/RELEASE-CHECK.md)；测试数量与覆盖率为单次记录，不代表真实模型效果或持续保证。

---

## 解决的问题

| 痛点 | 智扫通方案 |
|------|-----------|
| 产品功能复杂，用户难以快速上手 | RAG 检索增强（ChromaDB + CrossEncoder 重排），精准回答使用/选购/保养问题 |
| 故障排查缺乏专业指导，依赖人工客服 | 诊断 Agent 自动生成排查计划 → 调用工具 → 复盘 → 输出 Markdown 诊断报告 |
| 使用数据分散，难以生成个性化报告 | Agent 自动查询使用数据，生成专业报告与保养建议 |
| 长对话上下文丢失 | ConversationBuffer 分层记忆，超阈值自动摘要压缩 |

---

## 核心功能

- **智能问答** — 向量检索 + CrossEncoder 重排，回答产品使用、故障排查、选购指南
- **设备诊断** — Plan-Execute-Replan 编排，自动生成排查计划、调用工具、产出诊断报告
- **多轮诊断** — 信息不足时追问并暂停，补充后从暂停点续接；诊断状态持久化、版本并发控制、幂等重试与刷新恢复
- **持久化与重启语义** — 诊断状态落 SQLite（`data/diagnosis_state.db`）：刷新页面按真实状态恢复；服务重启后 `waiting_user` 可带 `diagnosis_id` 续接，残留 `running` 统一收尾为 `failed/SERVICE_RESTARTED`；会话历史本身仍是进程内存
- **中断可收尾** — 客户端在 `done` 前断开、执行线程失联（超出租约无心跳）都会落成明确终态（`failed/DIAGNOSIS_STREAM_ABORTED`），不会永久停在 `running` / 409 BUSY
- **证据可追溯** — 工具/知识证据逐条记录；工具失败显式标为「不可用」，不计入已确认事实
- **个性化报告** — 根据用户使用数据，生成使用情况报告与保养建议
- **多轮记忆** — 分层 ConversationBuffer，超出阈值自动摘要压缩
- **MCP 工具层** — 诊断工具经 MCP Client（stdio 子进程）调用 device_server / log_server，服务端再查 CSV / Mock 模拟数据
- **轻量会话** — 演示用户（user_id）+ 会话（conversation_id），服务端内存存储，支持多轮上下文与归属校验
- **流式输出** — FastAPI + SSE 流式推送 AgentEvent，前端实时渲染

---

## 系统架构

```
┌────────────────────────────────────────────────────────────────────┐
│                          用户界面层                                  │
│       React + Vite + Tailwind 前端（客服问答 / 设备诊断 双视图）        │
└───────────────────────────────────┬────────────────────────────────┘
                                     │  HTTP + SSE
                                     ▼
┌────────────────────────────────────────────────────────────────────┐
│                         API 层（FastAPI + SSE）                       │
│   /api/health  ·  /api/chat  ·  /api/diagnose  ·  /api/knowledge/*   │
│   限流 · Token 鉴权 · 请求大小限制 · request_id 追踪 · CORS            │
└───────────────────────────────────┬────────────────────────────────┘
                                     │  get_orchestrator()
                                     ▼
┌────────────────────────────────────────────────────────────────────┐
│                       Orchestrator（意图路由）                        │
│   强知识问询（无具体症状）→ conversation ｜ 具体症状 → diagnostic         │
│   一般知识 → conversation ｜ 宽泛诊断关键词 → diagnostic ｜ LLM 兜底       │
└───────┬───────────────────────────────────────────┬─────────────────┘
        │                                           │
        ▼                                           ▼
┌───────────────────────────┐         ┌──────────────────────────────────────┐
│   ConversationAgent        │         │   DiagnosticAgent（Plan-Execute-Replan）│
│   （ReAct，多轮记忆）       │         │   planner → executor → replanner → reporter │
│   └─ KnowledgeAgent        │         └───────────────┬──────────────────────┘
│      （RAG 总结）          │                          │ 工具调用（ToolRouter）
└───────────┬───────────────┘                          │
            │                                          ▼
            │                          ┌──────────────────────────────────────┐
            │                          │  MCP Client（stdio 子进程适配层）      │
            │                          │  DeviceMcpClient / LogMcpClient      │
            │                          └───────────────┬──────────────────────┘
            │                                          │ stdio
            │                                          ▼
            │                          ┌──────────────────────────────────────┐
            │                          │  MCP Server（stdio）                  │
            │                          │  • device_server：设备状态/耗材/效率   │
            │                          │  • log_server：运行日志               │
            │                          └───────────────┬──────────────────────┘
            │                                          ▼
            │                          ┌──────────────────────────────────────┐
            │                          │  模拟设备数据（CSV / Mock Repository） │
            │                          └──────────────────────────────────────┘
            ▼
┌────────────────────────────────────────────────────────────────────┐
│                           模型 / 存储层                                │
│  LLM：DeepSeek（OpenAI 兼容） ｜ Embedding：本地 Sentence-Transformers │
│  ChromaDB（向量知识库 + CrossEncoder 重排） ｜ 会话存储（内存）          │
└────────────────────────────────────────────────────────────────────┘
```

> 完整设计决策与数据流见 [docs/architecture.md](docs/architecture.md)；接口字段见 [docs/api.md](docs/api.md)（或运行后访问 `/docs`）。
> 多轮诊断升级的交付说明、运行手册与历史验收记录见 [docs/upgrade/FINAL-REPORT.md](docs/upgrade/FINAL-REPORT.md)；
> 演示脚本（含刷新/重启、可控工具失败、带上下文转人工）见 [docs/upgrade/DEMO-SCRIPT.md](docs/upgrade/DEMO-SCRIPT.md)；
> 工单归属与旧库迁移见 [docs/upgrade/FIX-03-REPORT.md](docs/upgrade/FIX-03-REPORT.md)；
> 知识库增量同步的故障回归、演示与边界见 [docs/upgrade/KB-SYNC-REPORT.md](docs/upgrade/KB-SYNC-REPORT.md)。

---

## 关键技术决策

| 决策 | 选择 | 原因 |
|------|------|------|
| Agent 编排 | LangGraph StateGraph | Plan-Execute-Replan 循环需要状态机，LangGraph 原生支持 |
| SSE 桥接 | ThreadPoolExecutor + asyncio.Queue | LangChain Agent 为同步生成器，桥接为异步 SSE 无需改造核心代码 |
| 设备数据来源 | MCP Client/Server（stdio） | 诊断数据与 Agent 逻辑解耦，主链路经 MCP 子进程访问 CSV/Mock 模拟数据 |
| MCP 生命周期 | 每次调用独立子进程 | 演示级刻意取舍：无状态、无长连接、无重连状态机，用完即关闭；代价是每次调用有进程启动开销 |
| 意图路由 | 关键词优先 + LLM 兜底 | 关键词命中零延迟，LLM 兜底保证召回，兼顾速度与准确率 |
| Embedding | 本地 Sentence-Transformers | 避免网络依赖和 API 费用，离线可用 |
| 重排 | CrossEncoder Reranker | 向量召回后精排，提升 Top-K 相关性 |
| 增量入库 | 文档身份清单 + 影子代号 | 稳定 document_id、按文档替换/删除；无变化不重建；CAS 切换活动索引 |
| 知识库同步 | 单写者队列（可选低频轮询） | 上传/删除/手动/轮询同一构建入口与构建锁；轮询默认关闭，仅单应用进程 |
| 模型加载 | 懒加载工厂 | 导入 `api.main` 无需 API Key，容器启动与测试打桩解耦 |
| 测试策略 | Mock LLM + FakeEmbeddings | 零 API 费用、零网络、确定性结果 |

---

## 知识库增量同步（2026-11 升级）

旧实现 `VectorStoreService.load_document()` 只维护一份全局 `md5.text` 清单：它**只增不删**，
无法回答「哪个文档改了、哪个没了」，同名覆盖与内容相同的不同来源也分不清。

现在按「文档身份清单 + 影子代号 + 查询读活动代」改造（单机、单应用进程、小知识库规模）：

| 机制 | 实现 |
|------|------|
| 文档身份 | `rag/kb_manifest.py`：`document_id` = 源目录内规范化相对路径；`source_file` 仍是 basename（兼容定向检索） |
| 变化判定 | SHA-256 内容哈希 + 处理指纹（切分参数 / 解析方式 / Embedding 标识与维度）；同内容不同路径是两条独立文档 |
| 发布方式 | `rag/kb_builder.py`：写入 `agent_gen_<n>` 影子集合 → 校验块数/维度/覆盖/源文件未再变 → SQLite 短事务 CAS 切指针 |
| 无空窗 | 构建期查询仍读旧代；失败、过期构建、CAS 冲突都不发布，旧版继续服务 |
| 复用与失败保持 | 未变文档复用上一代向量；读取失败（半写/解析失败）沿用上一版；扫描到文档却 0 块、源目录整体不可用 → 拒绝发布空索引 |
| 删除语义 | 只在完整枚举时推断删除；新代发布后不再命中，旧代在新代发布前仍可查（不是紧急撤回） |
| 触发入口 | 上传/替换/删除 → 进程内单写者队列；`POST /api/knowledge/rebuild`；`python -m rag.kb_sync --sync`；可选低频轮询（默认关闭） |
| 磁盘代价 | 每代保留「变更文档的新向量 + 未变文档复用的向量 + 元数据」；旧代默认保留 1 代供回退，可用维护命令清理 |
| 一致性窗口 | 轮询模式下从源目录变化到新代发布 = 轮询周期 + 稳定窗口 + 构建耗时；窗口内返回上一代，是有界延迟而非实时同步 |
| 边界 | 单应用进程；多 worker/多副本会得到 BUSY，不声称分布式一致性 |
| 维护 | `python -m rag.kb_builder --status` / `--cleanup --keep-previous 1 --force`（建议停服；有在途读者时跳过该集合） |

离线演示（只写 D 盘临时库，不碰项目 `data/` 与 `chroma_db`）：

```powershell
.\.venv\Scripts\python.exe scripts\kb_sync_demo.py
```

演示覆盖：V1 查询 → 慢更新中 V1 仍可查 → 发布 V2 → 失败保 V2 → 删除后不命中 → 重启读活动代号。
设计、阶段 3 与本次回归报告见 `docs/upgrade/KB-SYNC-DESIGN.md`、`KB-SYNC-STAGE3.md`、`KB-SYNC-REPORT.md`。

---

## 快速启动

### 环境要求

- Python 3.12+ · Node 24.13+（与 CI / 前端构建镜像一致）· Windows / macOS / Linux

### 本地开发

```bash
# 1. 创建虚拟环境
python -m venv venv
# Windows:  venv\Scripts\activate
# macOS/Linux:  source venv/bin/activate

# 2. 安装依赖
pip install -r requirements.txt          # 运行时依赖
pip install -r requirements-dev.txt      # 开发依赖（测试/代码质量）

# 3. 配置环境变量
copy .env.example .env                   # Windows
# cp .env.example .env                   # macOS/Linux
# 编辑 .env，填入 DEEPSEEK_API_KEY

# 4. 启动后端
uvicorn api.main:app --host 0.0.0.0 --port 8000

# 5. 启动前端（新终端）
cd frontend && npm install && npm run dev
```

- 前端：http://localhost:5173
- API 文档：http://localhost:8000/docs
- 健康检查：`GET /api/health`
- 端口来源：前端开发端口固定为 `5173`（`frontend/vite.config.ts` 的 `server.port = 5173`，`/api` 反代到 `:8000`），不是 `3000`；Docker 部署由 nginx 暴露 `8511`

### Docker 部署

```bash
docker compose up -d --build
```

- 前端：http://localhost:8511 · API：http://localhost:8000/docs
- `./data` 挂载到容器 `/app/data`，保存知识源文件、诊断/工单与同步清单；启动前准备 `.env.docker`，数据库路径使用 `/app/data/...`。Chroma 与日志各使用独立 named volume，镜像不携带本地数据库、密钥或工具配置。先备份现有数据再更换存储配置，不在更新镜像时删除卷。

---

## 配置说明

### 环境变量（.env）

| 变量 | 必填 | 说明 |
|------|------|------|
| `DEEPSEEK_API_KEY` | ✅ | DeepSeek 对话模型密钥（OpenAI 兼容接口） |
| `DASHSCOPE_API_KEY` | ❌ | 在线 Embedding 备选（当前走本地，可留空） |
| `CORS_ORIGINS` | ❌ | 允许的跨域来源，默认 `*` |
| `API_TOKEN` | ❌ | API 鉴权 Token，留空不强制鉴权 |
| `HANDOFF_DB_PATH` | ❌ | 人工工单 SQLite 路径，未配置时工单接口返回 503 |
| `DIAGNOSIS_DB_PATH` | ❌ | 诊断状态 SQLite 路径，默认 `data/diagnosis_state.db` |
| `ADMIN_TOKEN` | ❌ | 管理端登录令牌（`POST /api/admin/login` 校验），未配置时管理接口与登录整体禁用 403 |
| `ADMIN_SESSION_TTL_SECONDS` | ❌ | 管理会话有效期（秒），默认 8 小时 |
| `LLM_TIMEOUT_SECONDS` | ❌ | LLM 调用超时，默认 60 |

### 核心配置文件

| 文件 | 内容 |
|------|------|
| `config/rag.yml` | 对话模型、Embedding 路径、Reranker 开关 |
| `config/chroma.yml` | 向量库路径、chunk_size/overlap、Top-K、重排参数 |
| `config/agent.yml` | 外部数据路径、多轮记忆轮数与摘要压缩 |
| `config/prompts.yml` | 提示词文件路径映射 |

---

## 测试与 CI

### 测试

```bash
pip install -r requirements-dev.txt
pytest tests/ -q                        # 563 passed / 2 skipped（2026-11-30 实测）

# 覆盖率：最近一次实测「语句覆盖 87%」（2026-11-23：4863 语句 / 619 未覆盖；本次未重测）
# scope = agent、rag、api、utils、model（不含 mcp_server / tests / scripts）
pytest tests -q --cov=agent --cov=rag --cov=api --cov=utils --cov=model --cov-report=term

cd frontend && npm test                 # 48 passed（vitest + Testing Library）
cd frontend && npm run build            # tsc --noEmit + vite build
```

覆盖率口径说明：上面的 87% 是 2026-11-23 在本机跑全量用例得到的实测值，会随代码与用例变化，
**不承诺任何固定百分比**；仓库里 `.coverage` 是旧数据（曾显示 37%），不要拿它当当前值。
CI 的门槛写在 `.github/workflows/ci.yml`（`--cov-fail-under=65`），`pyproject.toml`
另有 `fail_under = 70`（本地 `coverage report` 生效）——两者都是阈值配置，不是实测结果。

测试策略：Mock LLM（`ScriptedChatModel`）+ FakeEmbeddings（`sha256` 确定性向量）+ 临时 ChromaDB / SQLite，零 API 费用、零网络。
知识库增量同步另有独立回归（`tests/test_kb_manifest.py` / `test_kb_generation.py` / `test_kb_sync.py` /
`test_kb_regression.py`），覆盖新增/未变/修改/删除、指纹变更、半写与读取失败、并发 BUSY、
过期构建恢复、慢 Embedding 下旧版继续服务与代号绑定；这些用假 Embedding 证明的是**索引一致性**，
不是真实召回质量。
多轮诊断状态测试使用临时 `DIAGNOSIS_DB_PATH`，不会污染本地 `data/`。
若本机装了 `langsmith` pytest 插件且在启动阶段阻塞，加 `-p no:langsmith` 即可（与用例本身无关）。

### CI（GitHub Actions）

```
push / PR → backend（ruff → mypy（`|| true`，不阻断）→ pytest → coverage，门槛 65%）
          → frontend（eslint → tsc → vitest → vite build）
```

---

## RAG 评测

评测框架位于 `eval/`，包含 40 条多类别评测样本（事实查询/操作步骤/故障诊断/多文档综合/模糊表达/无答案/干扰文档/多轮追问）。

### 检索能力评测

```bash
python eval/eval_retrieval.py --split test
```

指标：Hit Rate@K · Recall@K · MRR · 平均/P95 延迟。自动运行「向量召回 + Reranker」与「仅向量召回」对照实验。

### 答案质量评测

```bash
python eval/eval_answer.py --split test
```

维度：关键词命中率 · 来源命中率 · 拒答准确率 · LLM-as-Judge（正确性/忠实度/完整性/引用准确率，1-5 分）。

> 运行评测后结果输出到 `eval/results/`。对照实验数据可直接用于简历量化描述。

### 多轮诊断三方案对比

```bash
python eval/validate_multiturn_cases.py                 # 先校验 24 条多轮案例（零模型/零网络）
python eval/eval_multiturn.py --limit 3                 # direct_rag / legacy / multiturn，真实模型有界调用
python eval/eval_multiturn.py --split holdout --limit 2 --max-turns 2
```

判定口径：动作匹配（stop_use / handoff / ask_info / tool_query / retrieve_knowledge / answer）、
追问词命中、安全必说词命中、禁止断言出现率；模型不可用时报告标记 `status=blocked`，
不把降级输出当成质量指标。

> **历史评测说明**：2026-11-21 运行受余额 402 阻塞；2026-11-23 的 `multiturn_20261123_090034.json` 记录过 2 个 dev 案例、每例 2 轮的成功模型运行。该历史评分器存在流式文本拼接、工具计数与续接路径问题，本次已增加离线回归并修正；旧结果保留作历史轨迹，不能用来宣称质量或成本提升。当前未重跑付费评测，holdout 效果仍未验证。
> 检索/答案评测的历史结果保留在 `eval/results/`（文件名带日期）。

---

## 可靠性设计

| 机制 | 实现 |
|------|------|
| 统一异常体系 | `utils/exceptions.py` — ConfigurationError / ModelInvocationError / RetrievalError / StreamExecutionError 等，区分可重试与不可重试 |
| 超时与重试 | `utils/resilience.py` — 指数退避重试，仅对网络超时/429/部分 5xx 重试 |
| 请求级追踪 | `utils/request_context.py` — request_id 贯穿 FastAPI → Orchestrator → Agent → RAG → 日志 |
| 结构化日志 | JSON 格式，含 request_id / event / duration_ms / 模块标签 |
| 健康检查分级 | `/api/health/live`（存活探针）· `/api/health/ready`（就绪探针，检查向量库+模型） |
| API 安全 | 限流（slowapi）· Token 鉴权 · 请求体大小限制 · 文件上传白名单/大小/数量限制 |
| 配置安全 | CORS 来源从环境变量读取 · .env.example 仅占位符 · 日志脱敏 API Key |
| 诊断状态持久化 | `data/diagnosis_state.db`（SQLite）：状态机 + 版本 CAS + 幂等动作；启动时 `recover_interrupted()` 把残留 `running` 置为 `failed/SERVICE_RESTARTED`，`waiting_user` 可跨重启续接 |
| 流中断收尾 | SSE 在 `done` 前断开时立即按已产出内容落终态（`interrupted → failed/DIAGNOSIS_STREAM_ABORTED`），迟到线程被版本 CAS 拒绝，不会覆盖他人终态 |
| 执行租约 | 执行中最多每 20s 心跳续租（`DIAGNOSIS_RUN_LEASE_SECONDS`，默认 600s）；超租约无心跳的 `running` 由下一次恢复请求按中断收尾并接管，不再永久 409 BUSY |

---

## 人工兜底机制

当 RAG 无法回答用户问题且用户主动要求人工时，系统将对话转接为「人工工单」，供管理员统一查看、跟进与回复。当前为**轻量 MVP**：单管理员、文本回复与状态流转，不包含实时人工聊天与 WebSocket。

### 触发与自动建单

1. **用户主动输入转人工关键词**（如「转人工 / 人工客服 / 联系人工」）被 Orchestrator 拦截；
2. 系统**自动创建人工工单**并持久化到 SQLite（`HANDOFF_DB_PATH`）；
3. 事件流依次下发 `handoff_suggested`、`handoff_created`（后随 `done`）；
4. `handoff_created` 事件携带 `ticket_id`、`status`（`pending`）以及一次性 `access_key`。

### access_key 凭证保护

- `access_key` **仅通过创建流程下发一次**（`POST /api/handoff` 的 201 响应，或 SSE `handoff_created` 事件）；
- 前端拿到后在**内存**保存，仅用于后续凭它查询工单，**不渲染、不落盘**；
- SQLite 中**只保存 `access_key` 的 SHA-256 哈希**（`access_key_hash`），明文不落库、不写日志、不进入任何工单响应。

### 诊断转人工的一致性

- 携带 `diagnosis_id` 建单时，先校验诊断归属（`user_id` + `conversation_id`）与 `diagnosis_version`，不通过直接 404 / 409，不建单；
- 工单里的排查摘要（已确认事实 / 已查项 / 缺口 / 引用）由**服务端诊断快照**生成，客户端提交的 `evidence_summary` 不作为事实来源；
- 建单后原子关联诊断；关联失败会回滚工单并返回错误，不会出现「提示已转人工、诊断却没关联」；
- 幂等作用域为 `(user_id, conversation_id, client_message_id)`：重试不重复建单、不重复下发 `access_key`；
- `user_id` 是**演示身份**（客户端可自报，不是认证），工单真正的访问凭证只有 `access_key`。

### 管理员会话与回复

1. 管理员调用 **`POST /api/admin/login`**（提交 `admin_token` = 环境变量 `ADMIN_TOKEN`）登录；
2. 登录成功后端下发 **HttpOnly 管理会话 Cookie**（`admin_session`，含 `Secure` / `SameSite` / `Max-Age`），前端 JS 无法读取；
3. 经管理接口**查看工单列表、查看上下文、输入人工回复**，回复后状态可置为 `resolved` / `processing` 等；
4. 用户通过 **`GET /api/handoff/{ticket_id}?access_key=...`** 查询工单状态，可在管理员回复后看到 `human_reply` 与最新状态。

接口细节见 [docs/api.md](docs/api.md#6-人工转接handoff)，完整流程见 [docs/architecture.md](docs/architecture.md#44-人工转接handoff)。

### 注意事项（MVP 局限）

- 管理会话为**单进程内存**存储，服务重启后失效，需重新登录；
- 跨源（不同端口/域名）部署时后端需开启 CORS `allow_credentials`；
- 开启带凭据跨源时 `CORS_ORIGINS` **不能配置为 `*`**，必须为显式来源列表；
- SQLite **多 worker 写并发能力有限**，高并发工单写入需更换数据库或加锁策略；
- 当前为人工工单的**非实时**模型，不支持实时人工聊天与 WebSocket 推送。

---

## 项目结构

```
Agent_project/
├── api/                    # FastAPI 后端（main / schemas / streaming / routes / security）
├── agent/                  # Agent 模块
│   ├── orchestrator.py     # 意图路由（关键词 + LLM 兜底）
│   ├── conversation_agent.py  # 对话 Agent（ReAct + 多轮记忆）
│   ├── diagnostic_agent.py # 诊断 Agent（Plan-Execute-Replan，LangGraph）
│   ├── knowledge_agent.py  # 知识库 Agent（RAG 总结包装）
│   ├── events.py           # 统一 AgentEvent 协议
│   ├── memory/             # ConversationBuffer + Summarizer
│   └── tools/              # agent_tools / diagnostic_tools / middleware
├── mcp_server/             # MCP Server（stdio）：device_server / log_server
├── rag/                    # RAG 模块（rag_service / vector_store / reranker / kb_manifest / kb_generation / kb_builder / kb_sync / kb_documents）
├── model/                  # 模型工厂（懒加载）
├── config/                 # 配置文件（rag / agent / chroma / prompts）
├── prompts/                # 提示词文件
├── data/                   # 知识库文档 + CSV 用户数据
├── eval/                   # RAG 评测（dataset / eval_retrieval / eval_answer）
├── tests/                  # 测试套件（pytest，565 用例：563 passed / 2 skipped）
├── utils/                  # 工具模块（config / exceptions / resilience / request_context / logger / file_handler）
├── frontend/               # React 前端（Vite + TypeScript + Tailwind + shadcn/ui 风格）
├── scripts/                # 脚本（dev / deploy_smoke / rebuild_vectorstore / kb_sync_demo 等）
├── docs/                   # 文档（architecture.md / api.md）
├── Dockerfile              # 多阶段构建（builder + runtime，非 root 用户）
├── docker-compose.yml      # 一键部署（volume 持久化 + 资源限制 + 健康检查）
├── requirements.txt        # 生产依赖
└── requirements-dev.txt    # 开发依赖（测试/代码质量）
```

---

## 技术栈

| 类别 | 技术 |
|------|------|
| 前端 | React 18 + TypeScript + Vite + Tailwind CSS + shadcn/ui 风格 |
| 后端 | FastAPI + SSE（sse-starlette） |
| Agent | LangChain（ReAct）+ LangGraph（Plan-Execute-Replan） |
| 编排 | Orchestrator（关键词 + LLM 兜底意图分类） |
| 协议 | MCP（Model Context Protocol，stdio） |
| LLM | DeepSeek（OpenAI 兼容接口，可切换） |
| Embedding | Sentence-Transformers（本地） |
| 重排 | CrossEncoder（CrossEncoderReranker） |
| 向量库 | ChromaDB |
| 测试 | pytest + pytest-asyncio + pytest-cov（565 用例：563 passed / 2 skipped；语句覆盖率 87%，2026-11-23 口径） |
| 代码质量 | ruff + mypy |
| CI | GitHub Actions（backend + frontend + docker） |

---

## 已知限制

- Embedding 和 Reranker 模型路径硬编码在 `config/rag.yml` / `config/chroma.yml`，跨机器部署需手动修改
- MCP Server 仅支持 stdio 传输，不支持远程 MCP
- 会话存储为**单进程内存**实现，服务重启后会话历史丢失（轻量演示级，非持久化）；**诊断状态是例外**：落 SQLite，重启后 `waiting_user` 仍可用同一 `diagnosis_id` 续接（会话历史本身不会恢复）
- **当前项目不包含真实设备联网、IoT 网关和云平台接入**；设备状态与运行日志为可复现的模拟数据（CSV / Mock 数据源）
- **真实模型质量未完成验收**：历史中既有 402 阻塞记录，也有 2 个 dev 案例的成功冒烟；旧评分器问题已修正但未重新付费评测。小样本、旧评分及未跑 holdout 都不能支持质量提升结论。
- 覆盖率数字为单次实测（2026-11-23：87%，scope 见上），不是持续保证；`.coverage` 里可能残留更旧的统计
- **知识库同步为单应用进程设计**：队列、作业历史、读者引用计数都在进程内；多 worker / 多副本不受支持（会得到 BUSY），不声称分布式一致性
- 轮询默认关闭；开启后从文件变化到索引生效存在「轮询周期 + 稳定窗口 + 构建耗时」的一致窗口，窗口内仍返回上一代
- 旧代清理需显式维护命令（`python -m rag.kb_builder --cleanup --force`，建议停服），未做自动定时清理；删除不是紧急撤回，保留期内旧向量仍在磁盘上
- 知识库检索质量未用真实 Embedding 做基线评测：回归测试使用 FakeEmbeddings，只能证明索引一致性/工程行为，不能推出召回率或 LLM 准确率
- PDF 解析依赖已在 `requirements.txt` 固定版本的 `pypdf`；解析失败会报告 `read_failed`，不把失败当成文件删除。
- 前端开发端口固定 5173、Docker 前端端口 8511；换端口需改 `frontend/vite.config.ts` 或 `docker-compose.yml`

---

## 后续规划

- [ ] 接入更多 LLM 后端（OpenAI、通义等）
- [ ] 用户反馈 / 评价机制
- [ ] 前端鉴权与会话持久化（当前为内存会话 + 演示用户）
- [ ] Embedding 模型路径配置化（支持环境变量或自动下载）
- [ ] 运行 RAG 评测并记录基线数据
- [ ] Prometheus 指标导出（`/metrics`）

---

## 许可证

MIT License
