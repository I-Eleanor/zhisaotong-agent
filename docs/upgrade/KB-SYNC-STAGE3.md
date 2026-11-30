# 知识库阶段 3 · 上传、手动对账与可控持续同步

- 项目根目录：`D:\Pycham\study\RAG\Agent_project`
- 承接：阶段 1（`rag/kb_manifest.py` 文档身份/哈希清单）、阶段 2（`rag/kb_generation.py` +
  `rag/kb_builder.py` 影子索引与 CAS 发布）
- 本阶段目标：把**上传、替换/删除、手动重建、低频轮询**收敛到同一个构建入口，
  给出可解释的排队/阶段/失败状态，并保持现有上传请求与检索链路兼容。

---

## 1. 交付范围

| 能力 | 实现 |
|------|------|
| 稳定的文档身份 | `rag/kb_documents.py`：`document_id` = 规范化相对路径，`source_file` = basename |
| 上传原子落盘 | 同目录临时文件 + `fsync` + `os.replace`；失败清理临时文件、不动原文件 |
| 上传/删除后排队 | `rag/kb_sync.py::KbSyncService`：进程内单写者队列（一个待执行位） |
| 手动重建 | `POST /api/knowledge/rebuild`（线程池执行，不阻塞事件循环） |
| 列表/状态/作业 | `GET /api/knowledge/documents`、`/status`、`/sync/jobs/{job_id}` |
| 显式替换/删除 | `PUT/DELETE /api/knowledge/documents/{document_id}` |
| 无变化不重建 | `build_generation` 扫描后短路为 `no_changes`（不新建代号、不重复 Embedding） |
| 低频轮询 | `kb_sync.poll.enabled`（默认 false），FastAPI lifespan 持有一个线程 |
| CLI | `python -m rag.kb_sync --sync|--status|--poll-check`（同一入口、同一把构建锁） |

明确不做：Redis/Celery/Kafka、外部定时任务/常驻外部进程、文件系统监听（inotify）、
多 worker / 多副本分布式一致性、重命名识别、紧急撤回语义。

---

## 2. 文档身份与上传语义

`document_id`（清单主键）与 `source_file`（basename，检索元数据/定向检索用）分离：

| 场景 | 结果 |
|------|------|
| 首次上传 `滤网.txt` | `document_id=滤网.txt`，`action=created` |
| 重传同一内容 | `action=unchanged`，不重写、不触发同步 |
| 重传同名不同内容（未显式覆盖） | `document_id=滤网__2.txt`，`action=duplicate_name`，绝不静默覆盖 |
| `replace=true`（或 PUT 具体身份） | 覆盖同一 `document_id`，`action=replaced` |
| 显式 `document_id` 已存在但未 `replace` | 该文件报错，整体 `success=false` / `status=failed` |
| 清单未初始化/被重置 | 仍先看根目录同名文件，避免同内容重传被判新增 |

- 路径校验：拒绝 `..`、绝对路径/盘符、空段、控制字符、Windows 保留名、尾点/尾空格、
  不允许的扩展名；符号链接解析后必须仍在知识库根目录内（`DocumentPathError` → 400）。
- 上传响应保留 `success` / `file_count` 兼容字段，新增 `status`（saved/partial/failed）、
  `items[]`、`errors[]`、`sync{status,job_id,message}`。
- `sync.status` 的语义严格限定为 `queued` / `coalesced` / `unavailable`：
  **不表示索引已生效**。索引只在影子构建 + 校验 + CAS 发布后才切换。

## 3. 单一构建入口与队列

```
上传/替换/删除 ─┐
POST /sync     ─┼→ KbSyncService.request_sync ─→ 工作线程 ─→ build_generation ─→ CAS 指针
轮询(可选)     ─┘                                      ↑
POST /rebuild ───────── 线程池直接调用 build_generation ┘（同一把构建锁）
```

- 队列容量固定 1 个待执行位：排队期间的新请求合并进同一作业（`coalesced` 计数），
  不会无界堆积；执行期间的新请求留下一个后续作业，保证**最终状态对齐最新一次成功扫描**。
- 作业记录：`job_id / trigger / status / phase / build_id / generation / scan_generation /
  active_before / active_after / counts / document_count / chunk_count / error`。
- 失败语义：`BuildBusyError` 按 `retry_budget` 退避重试，超预算记 `error=busy`；
  `RetentionLimitError → limit_reached`；构建内部失败 → `build_error` / 结果里的错误类型。
  失败细节只进服务端日志，响应只给错误代码，不带路径或异常原文。
- 作业历史只保存在进程内存（默认 50 条）；最后成功时间以活动代号的 `activated_at` 为准，
  重启后仍可读。

### 无变化短路

`scan_knowledge_base` 返回 `added+modified+deleted == 0`，且活动代 `reusable=1`、
处理指纹一致、集合存在、活动代文档集合与清单活动文档一致 → `status=no_changes`：
不创建新代号、不写新向量、不重复 Embedding。手动重建、上传、删除、轮询共用该判断。

## 4. 删除的生效边界

- 删除只处理受控单文件（不做递归、不删目录）。
- 源文件删除后：清单在**下一次成功完整扫描**时标记 `deleted`，新代不再写入该文档；
- 新代成功发布后，新查询不再命中；发布前旧代继续服务（无空窗）；
- 响应中明确写「旧内容仍可能被检索到」，不宣称紧急撤回。

## 5. 低频轮询（opt-in）

```yaml
kb_sync:
  poll:
    enabled: false
    interval_seconds: 60      # 开启时最小 5 秒
    settle_seconds: 3         # 目录签名变化后的稳定窗口
    max_interval_seconds: 600 # 连续失败退避上限
    max_consecutive_failures: 5
    max_files: 2000           # 单次签名扫描上限，超过本轮跳过
```

- 目录签名 = 相对路径 + `size` + `mtime_ns` 的 SHA-256（不读内容），写入
  `<向量库目录>/kb_sync_state.json`，重启后可继续比对；
- 启动时只创建轻量服务对象，**不加载模型/向量库**；只有真正需要构建时才懒加载 Embedding；
- 首次启用（无状态文件）以当前目录为基线，不立即构建；文档说明「首次启用建议先手动同步一次」；
- 连续失败达到阈值 → `kb_poll_paused`，手动/上传同步成功后自动恢复；
- 关闭：`stop()` 停轮询并请求协作取消，待执行作业进入取消终态。取消与发布共用发布门；超过等待上限时容器保持 `CLOSING`，依赖保留到队列/手动重建收尾后再释放并转 `CLOSED`。已提交发布保持成功，未发布构建取消后不生效。

## 6. 配置（`config/chroma.yml`）

```yaml
kb_sync:
  debounce_seconds: 0.2        # 上传/删除合并窗口
  job_history_size: 50
  manual_timeout_seconds: 300
  shutdown_timeout_seconds: 15
  retry_budget: 2
  retry_backoff_seconds: 0.2
  poll: {...}                  # 见上
```

`utils/config_validator.py::validate_kb_sync_config()` 在启动阶段校验：轮询开启时周期 ≥5s、
稳定窗口非负且不大于周期、`max_files` 正整数、超时为正数、`debounce` 非负。

## 7. API 摘要

| 方法 | 路径 | 语义 |
|------|------|------|
| POST | `/api/knowledge/upload` | 原子落盘 + 排队；返回身份/动作/排队状态 |
| PUT | `/api/knowledge/documents/{document_id}` | 显式替换（必须已存在） |
| DELETE | `/api/knowledge/documents/{document_id}` | 受控删除 + 排队 |
| GET | `/api/knowledge/documents` | 清单文档身份 + 活动代号 |
| GET | `/api/knowledge/status` | 队列/轮询/活动索引/清单摘要 |
| GET | `/api/knowledge/sync/jobs/{job_id}` | 单个作业状态 |
| POST | `/api/knowledge/sync` | 202 接受一次异步同步 |
| POST | `/api/knowledge/rebuild` | 手动同步（阻塞至完成，线程池执行） |

鉴权：`API_TOKEN` 设置后，`/api/knowledge/upload|rebuild|sync|documents|status` 前缀均需
`Bearer`；`/api/knowledge/query` 保持只读查询不受影响。

## 8. 验证记录（本次）

环境：项目 `.venv`（Python 3.13），`TEMP/TMP/HF_HOME` 指向 `D:\temp\dsh`；无网络下载、
无付费模型、无远程 Embedding。

```
# 全量离线测试（FakeEmbeddings + 临时 Chroma/SQLite）
python -m pytest -q
→ 550 passed, 2 skipped in 144.67s

# 新增/相关用例
python -m pytest tests/test_kb_sync.py tests/test_config_validator.py -q
→ 17 passed, 1 skipped

python -m pytest tests/test_kb_generation.py tests/test_kb_manifest.py -q
→ 30 passed

python -m pytest tests/test_api.py -q -k "knowledge or upload or replace_and_delete or new_admin"
→ 12 passed（含新增 5 项身份/替换/删除/状态/鉴权）

# 静态检查
ruff check <本次改动文件> → All checks passed
mypy <本次改动的库文件> → 无新增错误（仓库既有 baseline 错误不属本项）
```

覆盖的工程语义：身份稳定与越界拒绝、原子写失败保留原文件、无变化不新建代号/不重复
Embedding、排队合并与最终一致、构建失败保持旧版、轮询触发与线程停止、状态接口不加载
向量库、上传/替换/删除接口与鉴权。

## 9. 已知限制（如实）

1. **单应用进程**：队列、作业历史、读者计数都在进程内；多 worker/多副本会得到 BUSY 或
   各自排队，不声称分布式一致性。
2. 作业历史重启即清空；只有活动代号的 `activated_at` 持久可查。
3. 首次启用轮询只建立基线，不追溯「服务停机期间」的改动；这类场景需一次手动同步
   （或修改任一文件）来触发。
4. 目录签名只看路径/大小/mtime：原地改写且大小与 mtime 均未变化的极端情况不会被轮询发现。
5. 未做重命名识别（仍按删 + 增）；不支持同内容跨路径合并。
6. PDF 解析依赖运行环境里的 `pypdf`（阶段 1 已记录）；本机未安装时 PDF 为 `read_failed`。
7. 未用真实 Embedding 模型 / 真实生产知识库规模压测；未验证多进程并发、未做性能指标承诺。
8. 旧代清理仍需显式维护命令（`--cleanup --force`，建议停服）；本阶段未自动化清理调度。
9. 删除不是紧急撤回：旧代在新代发布前仍服务，旧集合保留期内磁盘上仍有旧向量。

## 10. 下一项接口建议

- 维护面：把 `cleanup_generations` 接入受控管理接口/定时维护窗口（仍需人工确认），
  暴露保留代号与磁盘占用。
- 质量面：对 `no_changes` 与复用块做抽样一致性检查（哈希→块数→检索命中），
  输出可复现的对账报告。
- 观测面：把 `phase`、`counts`、轮询失败次数接入现有日志/健康检查指标，
  增加「上次成功同步距今时长」告警阈值。
- 若未来需要多进程：应把单写者队列迁到外部协调组件（当前明确不引入）。
