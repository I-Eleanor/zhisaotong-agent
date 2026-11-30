# 知识库增量同步 · 阶段 1 设计（文档身份、内容哈希与增删改清单）

- 项目根目录：`D:\Pycham\study\RAG\Agent_project`
- 任务：知识库01 · 文档身份、哈希与增删改清单
- 交付范围：**只读扫描 + 独立 SQLite 清单 + 离线测试 + 本设计**。
  本阶段**不改**向量库写入流程、**不删**任何向量、**不切换**活动集合指针，旧检索链路照常工作。
- 代码：`rag/kb_manifest.py`；测试：`tests/test_kb_manifest.py`；配置：`config/chroma.yml` 的 `kb_sync` 段。

---

## 1. 现状与缺口

现有入库逻辑（`rag/vector_store.py::load_document`）只有一个全局 MD5 清单：

| 能力 | 现状 |
|------|------|
| 判断「这个内容见过没有」 | ✅ `md5.text` 按行记录 MD5 |
| 判断「哪一份文档变了」 | ❌ 只有内容哈希，没有文档身份 |
| 判断「哪一份文档被删了」 | ❌ 没有删除路径，只追加 |
| 按文档替换向量 | ❌ 只能新增，旧块残留 |
| 区分新增 / 修改 / 未变 | ❌ 只能「跳过」 |
| 感知处理配置变化（切分 / Embedding） | ❌ 完全不记录 |

因此阶段 1 建一份**独立清单**：回答「源目录里有谁、内容是什么、按什么配置处理过、现在还在不在」，
为阶段 2 的按文档替换/删除提供可解释、可复现的输入；本阶段不动线上数据。

## 2. 身份规则（决定一切的三条）

1. **document_id = 源目录内的规范化相对路径**
   - `os.path.realpath` 归一后取 `relpath(root)`，分隔符统一成 `/`，Unicode NFC 归一。
   - 例：`data/滤网保养.txt` → `滤网保养.txt`；`data/sub/a.txt` → `sub/a.txt`。
   - 用途：稳定主键；根目录搬迁或换机器不影响身份。
2. **source_file = basename**
   - 保留与现有 Chroma 元数据、`source_file` 定向检索（诊断 KnowledgeAgent）的兼容口径。
   - 同名不同目录 → 清单里是两条独立记录，同时报告 `source_file_collisions`，
     提示「按 source_file 过滤会命中多份」，阶段 2 需要用 document_id 精确过滤。
3. **content_hash = 文件字节的 SHA-256，不等于身份**
   - 同内容不同路径 → 两条独立记录（不合并、不去重），报告里作为 `duplicates` 提示。
   - 重命名首版视为「删 + 增」（身份以路径为准）；要支持重命名识别需额外内容索引，不在本阶段。

另外记录 **process_fingerprint**：`切分配置 + 解析方式/编码 + Embedding 标识与维度 + 允许类型`
的规范化 JSON 之 SHA-256。任何一项变化都意味着旧向量不可复用，扫描会把该文档判为 `modified`
（`reason=process_changed`），而不是误当成 `unchanged`。

越界拒绝：
- `..` 逃逸、绝对路径落在根外、符号链接指向根外 → `PathOutsideRootError`，扫描侧记 `rejected`；
- 不跟随符号链接目录（避免环与跨目录收集），只对链接文件做根内校验。

## 3. 清单数据模型（SQLite，最小可用）

```sql
kb_documents(
  document_id TEXT PRIMARY KEY,   -- 规范化相对路径
  source_file TEXT NOT NULL,      -- basename，展示/兼容用
  content_hash TEXT NOT NULL,     -- SHA-256
  process_fingerprint TEXT NOT NULL,
  size_bytes INTEGER NOT NULL,
  status TEXT NOT NULL,           -- active | deleted
  first_seen_generation INTEGER,  -- 首次出现的扫描代号
  last_scan_generation INTEGER,   -- 最近一次观测代号
  first_seen_at TEXT, last_seen_at TEXT,
  last_change TEXT,               -- added | modified | unchanged | deleted
  deleted_at TEXT
)

kb_scans(
  scan_id TEXT PRIMARY KEY, root_path, started_at, finished_at,
  generation INTEGER, complete INTEGER,      -- 0/1，是否完整枚举
  added/modified/unchanged/deleted/read_failed/rejected_count, note
)
```

- **代号（generation）**：每次扫描递增，记录在该次扫描与每条观测上，便于回答「这条记录是哪次扫描看到的」。
  重建连接后 `MAX(generation)+1` 继续，不会从 1 重来。
- **不做物理删除**：文档消失只置 `status=deleted` 并保留哈希，便于恢复时判断是否为同一内容。
- 索引：`content_hash`、`source_file`、`status`。

## 4. 扫描与对账语义

`scan_knowledge_base(root, manifest, process_fingerprint, ...)`，逐文件结果：

| 状态 | 触发条件 | 是否写清单 |
|------|----------|-----------|
| `added` | 清单无记录；或记录为 `deleted` 后又出现（`reason=restored_from_deleted`） | 写 |
| `modified` | 哈希变化（`content_changed`）；或哈希不变但指纹变化（`process_changed`） | 写 |
| `unchanged` | 哈希与指纹都相同 | 更新观测代号时间 |
| `deleted` | 完整枚举后，清单里 active 但本次没看到 | 置 `deleted` |
| `read_failed` | 读取不稳定 / 读失败 / 解析失败 | **不写**，保留上次成功记录 |
| `rejected` | 路径越界 | **不写** |

关键约束：

1. **只有完整枚举才推断删除**。根目录不存在、任一子目录 `scandir` 失败（权限/IO）→
   `complete=false`、`deletions_skipped=true`，只报告不删；避免「一次权限抖动把整库判为删除」。
2. **稳定快照**：`read_stable_snapshot` 读取前后比对 `st_size` 与 `st_mtime_ns`，不一致则按
   `read_retries`/`retry_interval_seconds` 重试；重试耗尽 → `read_failed: unstable_content`，
   且**不发布**该文档（服务端不会用半截内容覆盖好记录）。
3. **哈希与解析同源**：先拿到字节快照 → 算 SHA-256 → 从同一份字节解析（txt 直接 decode；PDF 把快照
   写成临时副本再交给现有 loader）。不存在「哈希读一个版本、解析读另一个版本」。
4. **幂等**：连续两次相同扫描 → 全 `unchanged`、0 added/modified/deleted、记录数不变。
5. **失败不等于删除**：文件存在但读不到/解析不了 → `read_failed`，记录仍为 `active`。

## 5. 接口与使用方式（本阶段已交付）

Python：

```python
from rag.kb_manifest import KnowledgeManifest, describe_processing, build_process_fingerprint, scan_knowledge_base

processing = describe_processing(embedding_dim=384)     # 也可传 embedding_id / chroma_settings / rag_settings
fp = build_process_fingerprint(processing)
with KnowledgeManifest(r"D:\temp\dsh\kb_manifest.db") as manifest:
    report = scan_knowledge_base(r"...\Agent_project\data", manifest, fp)
report.counts()          # {"added":..,"modified":..,"unchanged":..,"deleted":..,"read_failed":..,"rejected":..}
report.to_dict()         # 可直接 json.dumps（含 entries / errors / duplicates / 同名冲突）
```

CLI（只读，退出码 0=完整，2=枚举不完整）：

```powershell
cd D:\Pycham\study\RAG\Agent_project
$env:TEMP='D:\temp\dsh'; $env:TMP='D:\temp\dsh'
.\.venv\Scripts\python.exe -m rag.kb_manifest --json
```

- 配置项（`config/chroma.yml`）：`kb_sync.manifest_db`、`kb_sync.scratch_dir`（PDF 临时副本目录，
  空则系统 TEMP，本机建议指 D 盘）、`kb_sync.read_retries`、`kb_sync.retry_interval_seconds`。
- **未新增 HTTP 路由**：上传/重建接口的鉴权、限流与错误码需要单独设计（见 §7），
  本阶段先给可脚本化的 CLI/Python 入口，避免在未评审的鉴权口径下暴露管理面。

## 6. 影响面核查（本阶段必须保持不回归）

| 调用方 | 现状 | 本阶段影响 |
|--------|------|-----------|
| `api/routes/knowledge.py::upload` | 保存为随机文件名到 `data/` | 无（仍按 basename 展示，document_id 为随机名的相对路径） |
| `api/routes/knowledge.py::rebuild` | `vs.load_document()` 走 `md5.text` 追加 | 无（未改该路径） |
| `KnowledgeAgent` 定向 `source_file` | Chroma 元数据 `source_file=basename` | 无（清单另存，不改元数据） |
| `rag_service` / `MCP` / CLI / 前端 | 只读检索 | 无（清单不被检索读取） |
| `md5.text` | 全局哈希列表 | 保留、只读参照，不清空不删除 |

清单是旁路数据：**不进检索、不进提示词、不参与线上判断**。

## 7. 阶段 2 影子版本切换约定（下一步实现，本阶段只定契约）

目标：在不破坏在线检索的前提下，按文档替换/删除向量。

1. **影子集合**：为每个「清单代号」建新集合（如 `agent__gen_<generation>`），全量写入后校验
   （块数、document_id 覆盖、抽样检索），**通过后才切换**活动指针。
2. **活动指针**：单独一行记录（单进程 SQLite 配置表），记录 `active_collection` + `generation`；
   切换是单事务更新，失败保持旧指针。**严禁删库重建**来通过测试。
3. **删除语义**：`status=deleted` 的文档在影子集合中不写入；切换后旧集合保留 N 代以便回退，
   由显式清理命令删除（带 `--force` 才真删），不在切换事务里做破坏性删除。
4. **失败语义**：影子写入/校验任一环节失败 → 不切换、旧集继续服务、报告 `switch_aborted`
   与失败文档清单；`read_failed` 文档沿用上一代向量，不因一次读取失败丢内容。
5. **幂等与并发**：以 `(generation)` 做乐观校验；同一代号重复 apply 直接返回已有结果；
   **单进程、单 SQLite、单活动集合**——不声称分布式 / 多副本 / 高可用。
6. **接口草案**（下一项任务）：
   - `plan = plan_sync(report)` → 新增/替换/删除的块级计划（可 dry-run 打印）；
   - `apply_sync(plan, expected_generation)` → 写影子集合，返回校验摘要；
   - `switch_active(expected_generation)` → 单事务切指针，版本不符返回 409 语义；
   - 路由层需要：管理员鉴权（`ADMIN_PATHS`）、限流、`dry_run` 默认开启。

## 8. 已知限制（如实）

- **PDF 解析依赖未安装**：本机 venv 里 `pypdf` 不可用（`PyPDFLoader` 依赖它），
  PDF 会被判为 `read_failed: parse_error`；这不是本模块的 bug，而是运行环境缺依赖，
  阶段 2 接线前需确认部署镜像内 `pypdf` 可用（本阶段未联网安装、未改依赖）。
- 重命名按「删 + 增」处理，不支持识别同一内容换路径。
- 同名文件按 `source_file` 过滤仍有歧义（清单已报告），精确过滤要等阶段 2 用 document_id。
- 未实现 HTTP 管理接口、未做真实模型/真实向量库切换验证，未跑并发/多进程压测。
- 扫描是全量遍历：当前规模（几十份文档、数千块）可接受；文档量上万时需要增量目录监听，不在本阶段。
- SQLite 单文件、单写者；多进程同时扫描会互相阻塞（`timeout=10s` 后报错），
  属既有单进程边界的延伸。

## 9. 本阶段验证记录

- `tests/test_kb_manifest.py`：17 项离线用例，覆盖新增/未变幂等、修改与指纹变化、删除与恢复、
  根目录缺失/枚举不完整不推断删除、不稳定快照不发布、解析失败保留旧记录、越界拒绝、
  持久化重建一致、指纹敏感性、报告 JSON、CLI 退出码。
- 真实数据目录 smoke（只读，清单落 `D:\temp\dsh`）：见任务回传中的命令与计数。
- 未调用任何付费模型或远程 Embedding API；测试只用临时目录 + 临时 SQLite。


---

## 10. 阶段 2：影子索引构建与无空窗发布（已实现）

- 代码：`rag/kb_generation.py`（代号状态 + 活动指针 + CAS）、`rag/kb_builder.py`（构建 / 校验 / 清理 / CLI）
- 接入点：`rag/vector_store.py`（检索、计数、`rebuild()`、旧库接入）、`POST /api/knowledge/rebuild`、
  `scripts/rebuild_vectorstore.py`

### 10.1 数据与指针

| 数据 | 位置 | 说明 |
|------|------|------|
| 源文档身份清单 | `data/kb_manifest.db` | 阶段 1 已有：document_id / 哈希 / 处理指纹 / 增删改 |
| 代号状态与活动指针 | `<chroma_db>/kb_generations.db` | 与向量同目录，重启 / 搬目录后仍指向最后成功版本 |
| 新代向量 | `<chroma_db>/agent_gen_<generation>` | 每代一个独立 collection（cosine 空间） |

`kb_generations` 记录 build_id / 状态（building / ready / active / superseded / failed /
abandoned / deleted）/ 文档数 / 块数 / 复用块数 / 重算块数 / 指纹 / 维度；
`kb_generation_documents` 是新代自己的文档清单（document_id → 块数、复用标记），
用于重建后校验与下一代复用；`kb_state` 保存 `active_generation` 与 `build_lock`。

### 10.2 构建与发布顺序

1. 拿构建锁（`build_lock` 一行 + 过期时间）：已有构建 → `BuildBusyError`（API 409）；
2. 测 Embedding 维度，使用实际模型身份（含有效本地路径覆盖）生成处理指纹；
3. 扫描源目录并与活动代的每文档哈希、处理指纹对账；完整且确实未变时返回 `no_changes`，已满保留上限也不影响此路径；
4. 确认需要新代后才检查 `max_retained_generations`，超限返回 `RetentionLimitError`（API 409），活动索引不动；
5. 新建 `<prefix><generation>` collection：
   - 未变且上一代 `reusable=1`、哈希与指纹一致、块数/维度校验通过 → 复用向量；
   - 文件读取失败 → 仅在模型身份、维度及文档处理指纹兼容且旧向量完整时沿用上一代；不兼容则整代失败保旧，目录枚举不完整也整代不发布；
   - 新增 / 修改 → 稳定快照（哈希一致）→ 解析 → 切分 → 现有 Embedding 计算 → 写入；
   - 任何不满足复用条件都退回重算（正确性优先，成本可解释）；
6. 校验总块数、每文档块数、维度和覆盖；在发布门内只读复核完整源文件集合及内容/读取状态，新增、删除、恢复或哈希改变均放弃本次发布；
7. `finish_generation`（ready + 文档清单）；
8. `activate_generation`：`BEGIN IMMEDIATE` 事务内 CAS（指针仍等于构建开始时那一代）→
   切指针、旧代标 superseded；CAS 失败 → 本次标记 abandoned、不覆盖新版本。

### 10.3 查询一致性（RAG / KnowledgeAgent / 定向检索 / 健康检查）

- 每次检索先读活动指针（SQLite 单行，约为一次本地读），再用该代 collection 查询；
  query 向量、`source_file` 过滤、元数据与引用都属于同一代号；
- `get_retriever()` 返回的 retriever 每次 `invoke` 重新解析活动代号，容器 / Agent
  长期持有 retriever 也不会锁死旧集合；
- 指针指向的集合不存在时明确报错（`RetrievalError`），绝不静默创建空集合造成空窗；
- 切换后新查询立即用新代；已持有旧代的在途查询可正常结束（旧集合不随切换删除）；
- 新旧集合不混搜：不存在跨代合并召回。

### 10.4 旧库接入与回退

- 首次使用且没有活动指针时，若旧集合 `agent` 已有块 → 登记为第 1 代（`legacy=1`、`reusable=0`），
  检索、健康检查、定向过滤与旧行为一致；
- 旧集合没有 document_id 级清单，无法证明向量可按当前配置复用 → 首次影子构建全量 Embedding；
- 旧集合不搬移、不删除：新代发布后旧代保留（superseded），需要显式维护清理才删除。

### 10.5 保留、清理与限额

- `max_total_chunks`：构建过程中累计块数超限 → 失败不发布、活动索引保留；
- `max_retained_generations`：代号（占用磁盘的集合）数量达到上限 → 拒绝构建；
- `cleanup_generations(keep_previous=1, force=False)`：默认只报告 `maintenance_required`，
  因为单机多进程无法证明没有在途读者；停服维护时 `force=True`，并用进程内读者计数
  `is_collection_in_use` 兜底跳过正在查询的集合；
- 清理与构建互斥，目标选择/读者注册与删除共用资源锁，不删除 `building`/`ready`；只有实际删除成功才记 `deleted`，删除失败保留原状态及占额。
- 更换 Embedding 模型需要维护重建；查询模型身份与非旧库活动代不一致时明确报错，不用新模型查询旧空间，也不承诺跨模型无空窗。

### 10.6 已知限制（如实）

- 单机、单应用进程：多 worker / 多副本并发构建会得到 BUSY，不声称分布式高可用；
- SQLite 指针 + Chroma 写入不是分布式原子事务：先写完并校验，再切单行指针；
- 旧库首次构建为全量计算（成本明确），不支持识别「同内容换路径」的重命名；
- 未实现定时轮询触发器与 HTTP 管理和鉴权细化；CLI 入口为
  `python -m rag.kb_builder --build|--status|--cleanup`；
- 未跑真实 Embedding 模型 / 真实知识库规模压测；测试使用 FakeEmbeddings + 临时 Chroma/SQLite。

### 10.7 测试记录

`tests/test_kb_generation.py`（13 项离线集成）覆盖：首次构建发布与检索、未变文档复用、
修改/删除发布后旧内容不再命中、同内容不同路径不互删、受控慢 Embedding 期间并发查询稳定读到
完整旧代、发布后新查询用新代、Embedding 失败保持旧版且半成品可识别、重启读取同一持久化目录、
构建期间源文件再次变化放弃发布、CAS 拒绝晚完成构建、保留上限拒绝 + 显式清理、
RAG 与 KnowledgeAgent 定向检索走同一活动索引、旧集合接入、构建锁互斥（BUSY）、空知识库显式合法发布、清理时有在途读者不删集合。
`tests/test_api.py` 增加重建 BUSY 409 与失败 500 的安全提示断言。

---

## 11. 阶段 3：上传、手动对账与可控持续同步（已实现）

- 代码：`rag/kb_documents.py`（身份/原子落盘）、`rag/kb_sync.py`（单写者队列 + 可选轮询 +
  CLI）；接入点：`api/routes/knowledge.py`、`api/container.py`、`api/main.py` lifespan、
  `rag/kb_builder.py`（`no_changes` 短路 + 阶段回调）
- 上传/替换/删除只完成「源文件」这一步，随后排队；索引状态由作业与活动代号给出，
  HTTP 不宣称「已生效」；
- 上传、删除、手动重建、轮询共用 `build_generation` 与同一把构建锁；扫描无变化返回
  `no_changes`，不新建代号、不重复 Embedding；
- 删除在新代成功发布后才对新查询生效，旧代保留以便回退，不做紧急撤回；
- 轮询默认关闭，`kb_sync.poll.enabled=true` 显式开启；lifespan 持有单线程，
  关闭时停轮询并等待在途作业（未校验通过的代号不会发布）；
- 详细语义、配置、验证记录与限制见 `docs/upgrade/KB-SYNC-STAGE3.md`。
