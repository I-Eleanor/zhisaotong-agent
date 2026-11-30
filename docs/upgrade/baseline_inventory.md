# 升级前基线清单

> 记录时间：2026-11-21（Asia/Shanghai）
> 项目根目录：`D:\Pycham\study\RAG\Agent_project`
> 用途：为多轮诊断升级提供「升级前」对照物。所有数字都来自本机实际执行，
> 未运行的项目在文末单独列出，不用估算值或历史结果冒充本次运行。

---

## 1. 代码与数据快照

| 项目 | 值 |
|------|-----|
| Git 分支 | `codex/final-architecture` |
| Git HEAD | `b701eb75ddb51080e899fb6142875944557ae9bc` |
| Python | `.venv\Scripts\python.exe`（项目虚拟环境） |
| langchain | 1.3.10 |
| langgraph | 1.2.6 |
| chromadb | 1.5.7 |
| fastapi | 0.128.0 |
| 向量模型 | `D:\ai_models\...paraphrase-multilingual-MiniLM-L12-v2\snapshots\e8f8c211...`（`LOCAL_EMBEDDING_PATH`） |
| 重排模型 | `D:\ai_models\cross-encoder-ms-marco-MiniLM-L-6-v2`（`LOCAL_RERANKER_PATH`） |
| 生成模型 | 通过 `.env` 配置的外部 OpenAI 兼容接口；本次运行返回 `402 Insufficient Balance`（见 4.2） |

### 1.1 关键文件 SHA256

| 文件 | SHA256 |
|------|--------|
| `eval/eval_retrieval.py` | `F6D8D2CD7BE02650D5C914F94AAF18B3378D8E968F04C93D4D22F1C6C2F5FE90` |
| `eval/eval_diagnostic.py` | `4C41A92AF33E85F0BA9D443B646C354F29688E780E440BFC469371F793CB0504` |
| `eval/dataset.json` | `2FD3BDE77A6109F3039A4E3525B1004441AECCABA605565DEF05359E603D9CCB` |
| `eval/diagnostic_dataset.json` | `73AC299AEEE7AE288C31C58A5E508A60D817D1C1C2CD4FDDB7FD39E6B3375737` |
| `config/rag.yml` | `09275EE7C005E4F9B26ECC2F4F768C18C3C518E46670712FB4058575B6A1C8AC` |
| `config/chroma.yml` | `23A80001B2CDCDB5F5A802771596077DDF5102B29B342B91E1BD5C979C542871` |
| `agent/diagnostic/service.py` | `71C8E13FD63CFDAFB81DD0828FDA2570C9928C8C423C1EEBE45D65C35E7248F4` |
| `agent/diagnostic/tool_router.py` | `D9F90C77C6AC30B28AF225A30BD62235F49ACB13B8F8C99694F4815F9155A515` |
| `prompts/diagnostic_report.txt` | `208D699AC40107755D28DC8C79C48FCB6952E7264B0183EEA00F70CADC3F769E` |

### 1.2 任务开始时的未提交状态（未回滚、未覆盖）

| 状态 | 文件 |
|------|------|
| 已修改 | `eval/eval_retrieval.py`（`+4 / -1`：优先读取 `LOCAL_RERANKER_PATH`，未命中再回退 `chroma.yml` 的 `reranker_model`） |
| 未跟踪 | `eval/eval_diagnostic.py`、`eval/diagnostic_dataset.json`、`eval/results/`、`interview_training_plan.md` |
| 本次新增 | `eval/diagnostic_multiturn_cases.json`、`eval/validate_multiturn_cases.py`、`docs/upgrade/` |

说明：本任务**没有**执行 `git add/commit/reset/checkout/stash`，原有未提交改动保持原样。
因此两个评测脚本的「基线」以当前工作区文件 + 上表哈希为准，而不是 HEAD 中的版本。

---

## 2. 基线一：直接 RAG 检索

入口：`eval/eval_retrieval.py`（未改动其检索逻辑）

### 2.1 仅向量召回（关闭 Reranker）

```bash
.venv\Scripts\python.exe eval\eval_retrieval.py --split dev --no-reranker
```

| 指标 | 实际值 |
|------|--------|
| 查询数 | 28（dev split） |
| Hit@3 | 60.71%（17/28） |
| Recall@3 | 60.71% |
| MRR | 0.4464 |
| 平均耗时 | 34.9 ms |
| P95 耗时 | 28.1 ms |

报告文件：`eval/results/retrieval_20261121_203510.json`

### 2.2 向量召回 + Reranker

```bash
.venv\Scripts\python.exe eval\eval_retrieval.py --split dev
```

| 指标 | 实际值 |
|------|--------|
| 查询数 | 28（dev split） |
| Hit@3 | 60.71% |
| Recall@3 | 57.14% |
| MRR | 0.4762 |
| 平均耗时 | 507.8 ms |

报告文件：`eval/results/retrieval_20261121_203846.json`

观察：加 Reranker 后 MRR 略升（0.4464 → 0.4762），Recall@3 反而下降（60.71% → 57.14%），
说明当前重排对 dev 集并非单调增益；升级时不应默认「开重排一定更好」。
另外，无重排报告的 P95（28.1 ms）低于平均值（34.9 ms），统计口径可能有问题，
本任务只记录现象，不修改评测脚本。

### 2.3 基线局限

- 只跑 `dev`，**未跑** `test`/holdout 划分，因此不能据此声明泛化指标；
- `tests/test_rag.py:67` 因 `CrossEncoder 模型不可用` 跳过 `test_cross_encoder_reranker_reranks`：
  该测试直接用 `chroma_conf["reranker_model"]`（HF 名称）构建模型，没有读取 `LOCAL_RERANKER_PATH`；
  而 `eval_retrieval.py` 已在上表的未提交改动中优先使用本地路径，因此能成功构建重排器。
  这一不一致未在任务 01 内修复，升级前不作为结论使用。

---

## 3. 基线二：当前诊断 Agent（单轮端到端）

入口：`eval/eval_diagnostic.py`（Plan-Execute-Replan + 报告生成）

### 3.1 执行

```bash
.venv\Scripts\python.exe eval\eval_diagnostic.py --limit 1 --no-llm-judge
```

- 只跑 1 条冒烟样本（`diagnostic_dataset.json` 首条：开机无反应/指示灯不亮）；
- 不走 LLM-as-Judge，避免额外计费；
- 未改评测脚本与提示词。

### 3.2 实际结果

| 指标 | 实际值 |
|------|--------|
| 查询数 | 1 |
| 成功率 | 100.00%（仅表示流程返回了报告） |
| 排查点命中率 | 75.00% |
| 处置命中率 | 75.00% |
| 报告结构完整性 | 80.00% |
| 来源引用率 | 100.00% |
| 推测标注出现率 | 100.00% |
| 平均排查步数 | 4.0 |
| 平均重规划次数 | 4.0 |
| 平均耗时 | 19.6 s |

报告文件：`eval/results/diagnostic_20261121_204254.json`

### 3.3 必须说明的降级事实

运行日志显示生成模型返回：

```
Error code: 402 - {'error': {'message': 'Insufficient Balance ...'}}
```

触发点包括 `structured_output_failed`、`replanner_parse_failed_end`、`reporter_error`。
最终 `report_length=4120` 的报告来自**模板兜底**，不是模型正常生成的诊断报告。

因此：

- 上表指标只说明「流程可运行、规则检查能跑通」，**不代表**诊断质量基线；
- 任何后续升级对比都必须注明「基线处于 402 降级态」，否则属于误导性对比；
- 本任务不充值、不更换密钥、不切换到其他付费模型来「跑出好看的结果」。

---

## 4. 基线三：测试套件

```bash
.venv\Scripts\python.exe -m pytest tests -q --no-header -p no:cacheprovider
```

实际结果（两次独立运行一致：`439 passed, 1 skipped`，耗时 47.52 s / 42.09 s）：

```
439 passed, 1 skipped, 1 warning in 42.09s
```

日志文件：`eval/results/baseline_pytest_20261121.log`（第二次运行）。

- 唯一跳过：`tests/test_rag.py::test_cross_encoder_reranker_reranks`
  （`CrossEncoder 模型不可用，跳过重排测试`，见该文件第 59-67 行）；
- 警告：`model/factory.py:5` 的 `langchain-community` 弃用警告，与本次升级无关；
- 该结果说明：在 402 降级态下，现有 API/会话/诊断/工单逻辑仍全部通过测试。

---

## 5. 可复现入口汇总

| 基线 | 命令 | 输出 |
|------|------|------|
| 检索（无重排） | `python eval/eval_retrieval.py --split dev --no-reranker` | `eval/results/retrieval_<ts>.json` |
| 检索（含重排） | `python eval/eval_retrieval.py --split dev` | `eval/results/retrieval_<ts>.json` |
| 诊断（单轮冒烟） | `python eval/eval_diagnostic.py --limit 1 --no-llm-judge` | `eval/results/diagnostic_<ts>.json` |
| 单测 | `python -m pytest tests -q` | 终端输出 |
| 多轮案例校验（本次新增） | `python eval/validate_multiturn_cases.py` | 终端输出，失败非零退出 |

复现注意：

- 检索基线依赖 `chroma_db/` 与 `D:\ai_models` 下的本地模型，换机器需同步路径；
- 诊断基线依赖外部 LLM；余额不足时会自动走模板兜底，结果需标注降级；
- 检索指标对 chunk_size、top_k、重排开关敏感，复现时必须保留命令行参数。

---

## 6. 本次未运行 / 未覆盖（明确区分）

| 项目 | 状态 | 原因 |
|------|------|------|
| `eval_retrieval.py` 全量（dev + test） | 未运行 | 任务只要求小规模基线；避免长耗时 |
| `eval_diagnostic.py` 全量 30 条 | 未运行 | 外部 LLM 余额不足（402），全量只会放大降级样本 |
| LLM-as-Judge 四维评分 | 未运行 | 同上，402 下评分无意义 |
| 多轮案例自动执行/判分 | 未实现 | 属于后续任务；本任务只交付案例与校验器 |
| 前端/浏览器端到端 | 未运行 | 不在任务 01 范围 |
| `tests/test_rag.py` 跳过的重排测试 | 未修复 | 任务 01 只做基线记录，不改测试与模型配置 |

---

## 7. 升级后的对比口径（供后续任务使用）

1. 检索对比：固定 `--split dev --top-k 3` 与同一 `chroma_db`，分别报告有/无重排；
2. 诊断对比：必须在 LLM 可用状态下重跑同一批样本，否则只能对比「降级流程」；
3. 多轮对比：以 `eval/diagnostic_multiturn_cases.json` 的 24 条为固定输入，
   报告必须区分 dev / holdout，且不得用 dev 调参后直接宣称 holdout 提升；
4. 任何对比都需附本次相同的 SHA256 清单，避免代码漂移导致的假提升。
