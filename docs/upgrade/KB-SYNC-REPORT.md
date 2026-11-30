# 知识库 04 · 故障场景回归、演示与工程交付

- 项目：`D:\Pycham\study\RAG\Agent_project`（本批只在 `workspaceDirectory` 内工作）
- 承接：阶段 1 文档身份清单（`rag/kb_manifest.py`）、阶段 2 影子代号与 CAS 发布
  （`rag/kb_generation.py` / `rag/kb_builder.py`）、阶段 3 同步队列与轮询（`rag/kb_sync.py`、
  `api/routes/knowledge.py`）
- 本批定位：**执行者自测 + 必要范围修正 + 可重复演示 + 文档校准**。
  按任务声明 `autoReview=false`、不启独立验收，**提交不代表验收通过**。

---

## 1. 解决的原问题

旧入库路径 `VectorStoreService.load_document()` 依赖全局 `md5.text`（只追加）：

- 只能回答「这个内容见过没有」，回答不了「哪个文档变了、哪个文档被删了」；
- 删除文件后旧向量永久留存，重建不会清理；
- 同名不同来源、同内容不同路径无法区分，容易重复或误删。

现在的口径（阶段 1–3 已实现，本批用回归固定住）：

| 能力 | 实现 | 本批验证 |
|------|------|----------|
| 文档身份 | `document_id` = 源目录内规范化相对路径；`source_file` = basename | 既有用例 + 回归 |
| 变化判定 | SHA-256 内容哈希 + 处理指纹（切分/解析/Embedding 维度） | 新增指纹变更用例 |
| 变更不空窗 | 影子集合 `agent_gen_<n>` + 校验 + SQLite CAS 指针 | 慢 Embedding 并发用例 |
| 复用与失败保持 | 未变文档复用旧向量；读取失败沿用上一版 | 半写文件用例 |
| 删除语义 | 完整枚举才推断删除；新代发布后不再命中 | 删除/全删用例 |
| 查询一致性 | 每次查询解析活动代号，结果绑定 `generation` | 本批补齐并测试 |
| 拒绝伪空索引 | 源目录不可用或 0 块可构建 → 不发布 | 本批新增并测试 |

---

## 2. 本批实际改动

### 2.1 代码

| 文件 | 改动 |
|------|------|
| `rag/vector_store.py` | `search_with_scores` 在活动代号视图内给每条结果写 `metadata["generation"]`（旧集合兜底无代号时不写） |
| `rag/rag_service.py` | `_extract_sources` 透出 `generation`，结构化来源可核对「这批引用属于哪一代」 |
| `rag/kb_builder.py` | 新增 `SourceUnavailableError`；两类「伪空索引」拒绝发布：① 扫描不完整且零条目（根目录不存在/整体不可枚举）；② 扫描到应存在的文档但构建出 0 块 |
| `agent/mcp_client/client.py` | 超时路径改「任务 + 定时等待 + 取消后吞掉拆卸噪声」：stdio 子进程拆卸期 `ExceptionGroup` 不再被误判为 `McpServerStartupError`，保持 `McpTimeoutError` 语义（见第 4 节失败记录） |
| `tests/test_kb_regression.py` | 新增 13 项故障场景回归（见 2.2） |
| `scripts/kb_sync_demo.py` | 新增可重复离线演示（只写 D 盘临时库） |
| `docs/upgrade/KB-SYNC-REPORT.md` | 本文件 |
| `README.md` / `docs/api.md` / `docs/architecture.md` | 校准实测数字、同步机制、代号绑定字段、限制与维护步骤 |

未改：`rag/kb_manifest.py`、`rag/kb_generation.py`、`rag/kb_sync.py`、`api/routes/knowledge.py` 的业务逻辑；
未改前端；未改 `data/`、`chroma_db/`、`md5.text`；未 git add/commit/push。

### 2.2 新增回归（`tests/test_kb_regression.py`，13 项）

| 用例 | 固定住的语义 |
|------|--------------|
| `test_query_results_and_sources_are_bound_to_active_generation` | 同一次查询所有结果同代号；`rag_with_sources` 来源带 `generation`；发布后定向检索立即切新代 |
| `test_embedding_fingerprint_change_forces_reembedding` | 换 Embedding（维度变化）→ 指纹变，未改文档也重算，不复用旧向量 |
| `test_source_root_disappears_keeps_active_without_publishing_empty` | 根目录消失 → 构建失败（`SourceUnavailableError`），活动旧代继续服务，恢复目录后不误删 |
| `test_zero_chunk_documents_never_publish_empty_index` | 扫描到文件但 0 块 → 拒绝发布，不把「读不出来」当「清空」 |
| `test_unstable_file_carries_previous_version_and_publishes` | 半写/读不稳 → 该文档 `read_failed` 并沿用上一代向量，其余变化照常发布 |
| `test_embedding_failure_keeps_previous_and_reports_failed` | Embedding 失败 → 不发布，旧代继续服务 |
| `test_slow_embedding_update_keeps_old_until_publish` | 慢计算期间旧版完整可查、无半成品；发布后切新版；结果代号同步切换 |
| `test_concurrent_build_is_busy_then_recovers` | 并发触发 → 第二个得到 BUSY（不双写）；结束后可正常 `no_changes` |
| `test_owner_keeps_serving_while_reader_in_flight_during_cleanup` | 有在途读者时清理跳过旧集合；读者结束后才删 |
| `test_restart_after_publish_and_during_build` | 发布后重启读最后成功代；构建中崩溃留下的 `building` 记录被识别为 `abandoned` 并可继续构建 |
| `test_repeat_changes_converge_to_latest` | 连续变更每次以最新源为准，最终只命中最新版本 |
| `test_all_deleted_publishes_explicit_empty_generation` | 全部删除是合法空索引（与源不可用区分），旧代保留可回退 |
| `test_generation_binding_survives_reopen` | 代号非内存态：另一实例（等价重启）读到同一活动代并绑定结果 |

### 2.3 演示脚本

`scripts/kb_sync_demo.py`：

- 目录默认 `D:\temp\kb-sync-demo`，拒绝 C 盘；每次运行建独立 `run-<时间>` 子目录；
- 使用 FakeEmbeddings + 真实临时 Chroma/SQLite，按事件 gate 模拟「新 Embedding 计算耗时」；
- 步骤：V1 查询 → 慢更新中 V1 仍可查且无半成品 → 发布 V2 → 失败更新仍 V2 →
  删除文件后发布且被删内容不再命中 → 重启读活动代号并核对 `generation`；
- 任一步不符即断言失败、退出码 1；成功打印 `DEMO PASS` 与「假 Embedding 只证明工程行为」的限制说明。

---

## 3. 设计取舍

1. **为什么用影子集合发布而不是原地更新**：原地删除/重写会在构建期出现「半套内容」；
   影子代写完后只切一行指针，旧代在新代校验通过前保持完整，代价是多一份集合目录。
2. **为什么未变文档复用旧向量**：切分与 Embedding 是主要成本；复用前校验文档 id、块数、
   维度、内容哈希与处理指纹，任一不符就重算（正确性优先）。
3. **磁盘代价**：每代保留「变更文档的新向量 + 未变文档的向量拷贝 + 元数据」；默认保留
   1 个旧代用于回退，`max_retained_generations=4` 时达到上限即拒绝构建，需显式清理。
   这是用小库可接受的磁盘换「无空窗 + 可回退」，不做分布式增量。
4. **为什么查询要带 `generation`**：回答/引用需要能核对来源属于哪一代；没有它，
   发布瞬间的在途查询与返回来源无法自证一致。
5. **为什么拒绝「0 块」发布**：扫描到了文件却一块都没构建出来（全解析失败/切分为空），
   发布空索引等于静默清空检索；显式失败并保留旧代更安全。
6. **为什么不把清理自动化**：单机也无法证明「没有别的进程在读旧集合」；进程内读者计数
   只能兜底本进程，故保留 `--force` 显式维护窗口。
7. **单机单应用进程**：队列、读者计数、构建锁均在进程内/单文件 SQLite；不引入
   Redis/Celery/Kafka，不声称多副本高可用。

---

## 4. 实际执行的命令与结果

环境：项目 `.venv`，`TEMP/TMP=D:\temp\dsh`；无联网、无付费模型、无远程 Embedding。

### 4.1 新增回归单跑

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_kb_regression.py -q -p no:cacheprovider -p no:langsmith
# 首次：1 failed, 12 passed —— 失败原因是用例把文件写成 a.txt，
#       而 KnowledgeAgent 定向检索只查「故障排除.txt」；修正文件名后通过
```

### 4.2 知识库四组 + 配置校验

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_kb_regression.py tests/test_kb_manifest.py `
  tests/test_kb_generation.py tests/test_kb_sync.py tests/test_config_validator.py -q `
  -p no:cacheprovider -p no:langsmith
# → 60 passed, 1 skipped（45.55s），exit=0
```

### 4.3 API / 容器 / 架构验收

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_api.py -k "knowledge" -q `
  -p no:cacheprovider -p no:langsmith
# → 8 passed, 28 deselected（27.59s），exit=0

.\.venv\Scripts\python.exe -m pytest tests/test_container.py tests/test_architecture_acceptance.py -q `
  -p no:cacheprovider -p no:langsmith
# → 40 passed（31.54s），exit=0
```

> 说明：`-k` 会作用于命令里的所有路径，所以「知识库相关 API」与「容器/架构验收」分开跑；
> 合并成一条命令会把容器/架构用例一起按关键字过滤掉，结果不可信。

### 4.4 全量后端

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q -p no:cacheprovider -p no:langsmith
# 第 1 次：561 passed, 2 failed
#   - tests/test_kb_generation.py::test_source_change_during_build_abandons_without_publish
#     chromadb InternalError: Error creating hnsw segment reader: Nothing found on disk
#     单跑该用例通过（1 passed），同日第二次全量也通过 → 观测到的多 PersistentClient 偶发问题，
#     未在本批改动中定位到确定性根因，如实记录，不宣称已修复
#   - tests/test_mcp_client.py::test_slow_server_tool_raises_timeout_error
#     超时拆卸异常被误判为 McpServerStartupError；修正后该文件 23 passed
# 第 2 次（修正后）：563 passed, 2 skipped（170.68s），exit=0
#   该次全量包含既有诊断 / 多轮 / SSE / 工单 / API 回归，均通过；本批未改这些业务逻辑
```

### 4.5 静态检查

```powershell
.\.venv\Scripts\python.exe -m ruff check .
# → All checks passed!（exit=0）
```

### 4.6 演示

```powershell
.\.venv\Scripts\python.exe scripts\kb_sync_demo.py
# → exit=0；日志关键行：
#   [build V1] status=published generation=1 documents=2 chunks=2 counts={'added': 2,...}
#   [3] 慢更新进行中：query='滤网' hits=2 generations={1}（内容仍为 V1）
#   [build V2] status=published generation=2 reused=1 embedded=1 counts={'modified': 1, 'unchanged': 1}
#   [build failed] status=failed published=False generation=3 error=RuntimeError（活动仍为 2）
#   [build after delete] generation=4 documents=1 counts={'deleted': 1}
#   [5] query='电池 亏电' 不再命中电池内容
#   [6] 重启后 active=4 collection=agent_gen_4 documents=1
#   DEMO PASS
```

> 演示中「失败的构建」也占一个代号（第 3 代，状态 failed），下一条成功构建是第 4 代；
> 这是设计使然（失败记录可识别、可清理），不是编号跳号 bug。

### 4.7 重启与清理的覆盖边界

- 发布是一个 `BEGIN IMMEDIATE` 短事务（校验指针 + 切指针 + 标记旧代），不存在
  「重启恰好卡在发布中间」的可测中间态：进程要么停在 `building`（已测：标记 `abandoned`），
  要么指针已切换（已测：重启读新代）。
- 有界清理：既有用例 `test_retention_limit_refuses_and_cleanup_is_explicit`
  （保留上限拒绝构建 + `force` 清理）与本批 `test_owner_keeps_serving_while_reader_in_flight_during_cleanup`
  （在途读者跳过）在同一全量运行中通过；自动定时清理未实现（见第 5 节）。

### 4.8 边界核对

- `data/` 下未生成 `kb_manifest.db` / `kb_generations.db`（演示与测试全部指向 `D:\temp\...`）；
- 未改动 `chroma_db/`、`data/*.db`、`md5.text`；未 git add/commit/push；
- 前端无改动，按任务口径未跑前端用例（既有的 48 passed 是 2026-11-23 结果，不是本批重跑）。

---

## 5. 未验证 / 已知限制

1. **真实模型质量未验证**：全部回归使用 FakeEmbeddings，只证明索引一致性/发布/绑定；
   不能推出召回率、LLM 回答准确率或生产延迟。
2. **历史 PDF 依赖缺失已补齐**：发布检查在 `requirements.txt` 固定 `pypdf`，仓库自带 PDF 的字节快照解析回归通过；该证据只验证解析，不代表语义召回质量。
3. **多进程/多副本未验证**：构建锁与读者计数是单进程语义，多 worker 只会得到 BUSY，
   不声称分布式一致性。
4. **轮询一致窗口是有界的，不是实时**：文件变化后要等「轮询周期 + 稳定窗口 + 构建耗时」；
   窗口内返回上一代（这是无空窗发布的设计代价）。
5. **重命名仍按删 + 增**；同名文档在检索侧按 `source_file` 过滤仍有歧义（清单已报
   `source_file_collisions`，精确过滤应使用 `document_id`）。
6. **旧代清理需人工**：`--cleanup --force`，建议停服；未接入定时维护，未暴露磁盘占用接口。
7. **前端未跑测试/构建**（本批无前端改动）；容器镜像未重建，只跑容器相关单元/集成用例。
8. **观察到一次 Chroma 多客户端偶发错误**（见 4.4），单跑与后续全量通过；未定位根因，
   不把「第二次通过」当成修复证明。
9. 未做万级文档规模压测，未声称任何吞吐/延迟指标。

---

## 6. 下一项接口建议

- 维护面：把 `cleanup_generations` 接入受管理员鉴权的维护接口（默认 `dry_run=true`），
  返回保留代号、集合名与磁盘占用；仍要求显式确认。
- 观测面：在 `/api/knowledge/status` 增加「上次成功同步距今时长」「构建耗时」「复用块占比」，
  供告警阈值使用（当前只有计数与时间戳）。
- 质量面：引入真实 Embedding（本地已下载模型）对同一语料做「复用块 vs 重算块」的
  检索一致性抽样，输出可复现报告；在此之前不发布质量结论。
- 一致性面：若需多进程，应把单写者队列与读者计数迁到外部协调组件（当前明确不引入）。
- 检索面：把定向过滤从 `source_file` 迁移到 `document_id`，解决同名歧义。

---

## 7. 可用于简历的真实表述（2–3 条）

1. 将知识库入库从「全局 MD5 追加」改造为「文档身份清单 + 影子集合 + CAS 发布」：
   按文档识别新增/修改/删除，未变文档复用旧向量，构建期旧索引持续服务，失败与过期构建不发布。
2. 用真实临时 Chroma/SQLite + 可控慢 Embedding 复现更新期并发：证明构建未完成时查询返回旧版、
   发布后切新版、失败保旧；回归覆盖空库、半写文件、源目录不可用、并发 BUSY 与崩溃后恢复。
3. 为检索结果绑定索引代号（`generation`）并补齐「0 块/源不可用不发布」防护，
   让回答引用可核对来源版本，避免把读取失败误判成知识库被清空。

> 以上只陈述本仓库实际实现与已执行测试；不引用未测得的召回率、QPS 或线上时延。
