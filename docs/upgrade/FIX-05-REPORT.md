# 修复 05 · 真正冻结旧版评测与质量门禁

- 项目根目录：`D:\Pycham\study\RAG\Agent_project`
- 任务：`修复05 · 真正冻结旧版评测与质量门禁`
- 任务 ID：`a3494633-e0f6-4543-bb07-d0bef1f04cf4`
- 完成日期：2026-11-23
- 结论：`legacy` 方案不再复用升级后的诊断图，改为在基线 commit
  `b701eb75ddb51080e899fb6142875944557ae9bc` 的只读快照子进程中执行；
  三方案有界真实模型评测已跑通（2 例 / 2 轮，全部 `status=ok`）；ruff 全仓通过、
  后端 503 通过 / 1 跳过、前端 48 通过；CI 前端补上 Vitest。
  本批按任务声明**取消独立验收**，以下只是执行者自测，不构成第三方验收结论。

---

## 1. 核心修复：legacy 冻结基线

### 1.1 原问题

`eval/eval_multiturn.py` 的 `legacy` 方案原本调用当前
`agent.orchestrator.Orchestrator` + `MODE_DIAGNOSTIC`。升级后该诊断图已被改写，
所以「旧版」测到的其实是升级后的代码，三方案对比失去对照意义。

### 1.2 实现方式

| 文件 | 作用 |
|------|------|
| `eval/legacy_snapshot.py` | 用 `git archive`（显式 `core.autocrlf=false`）从基线 commit 提取 `agent / rag / model / utils / config / prompts / mcp_server / data` 到 `eval/.legacy_baseline/<commit12>/`，逐文件记录 SHA256，并与 `docs/upgrade/baseline_inventory.md` 的 5 个哈希交叉核对；提供 `verify_snapshot()` 独立复算 |
| `eval/legacy_bridge.py` | 子进程执行器：启动后把快照目录置于 `sys.path` 首位、移除项目根，再导入旧版 `Orchestrator`；`--probe-only` 只报告模块真实路径（不调用模型） |
| `eval/eval_multiturn.py` | `legacy` 分支改为调用冻结快照子进程；判定/打分规则保持不变；`direct_rag / multiturn` 仍在工作区运行 |

关键保证：

- **不复用升级图**：子进程 `agent.diagnostic.graph / nodes / service`、
  `agent.orchestrator`、`utils.config_handler` 的 `__file__` 均位于快照目录，
  已写入报告 `config.backend_versions.legacy.module_files`；
- **不重置工作区**：只执行 `git archive` 读取对象库，未使用
  `checkout / reset / stash`，现有未提交成果保持原样；
- **dirty 快照核对**：基线清单记录的唯一已修改跟踪文件是
  `eval/eval_retrieval.py`（不属于诊断链路），未跟踪的 `eval_diagnostic.py`
  同样不参与 legacy；旧版诊断代码与 HEAD blob 一致（`service.py` 哈希
  `71C8E13F…` 校验通过）；
- **可比输入**：子进程只收到用户轮次与索引（不含 `expected`），三方案共用同一
  cases 文件、同一 `max_turns/limit`、同一 `.env` 与 config；报告记录
  `cases_sha256` 前后一致（`cases_unchanged=true`）与 `config_match=true`；
- 运行时语料/向量库不复制：子进程以项目根为工作目录读取同一份
  `chroma_db`、`data/extermal`，避免出现两份语料。

### 1.3 报告新增字段（逐轮完整留痕）

每个 turn 现在记录：`output`（完整输出文本）、`output_preview`、
`tool_trajectory`（工具 / 步骤号 / 是否可用 / 错误码）、`tool_call_count`、
`event_counts`、`evidence_total/unavailable`、`latency_ms`、`error`；
方案级记录 `backend_versions`（工作区 HEAD + dirty，或快照 commit + 模块路径 +
哈希核对结果）与 `dataset_integrity`。

---

## 2. 质量门禁

### 2.1 ruff

任务描述的「6 错误」在当前工作区已不可复现：实测 `ruff check .` 只剩 1 处
`I001`（`agent/orchestrator.py` 的 `import inspect` 排序）。已按 ruff 建议修复，
现在：

```text
.venv\Scripts\python.exe -m ruff check .
→ All checks passed!
```

### 2.2 CI 前端补 Vitest

`.github/workflows/ci.yml` 的 frontend job 在 `tsc --noEmit` 之后新增：

```yaml
      - name: Vitest
        run: npm run test
```

步骤顺序：`npm ci → ESLint → tsc → Vitest → build`。

---

## 3. 已运行命令与真实结果

```text
# 快照提取 + 哈希核对
.venv\Scripts\python.exe -c "import sys; sys.path.insert(0,'eval'); import legacy_snapshot as s; print(s.verify_snapshot())"
→ verified=True, file_count=73, mismatched=[]

# legacy 隔离自检（不调用模型）
.venv\Scripts\python.exe eval\legacy_bridge.py --probe-only --snapshot eval\.legacy_baseline\b701eb75ddb5 --out probe.json
→ 5 个模块 __file__ 全部位于 eval\.legacy_baseline\b701eb75ddb5\...

# 新增回归
.venv\Scripts\python.exe -m pytest tests/test_legacy_baseline_eval.py -q
→ 7 passed

# 后端全量
.venv\Scripts\python.exe -m pytest tests -q -p no:cacheprovider
→ 503 passed, 1 skipped（71.51s）

# 前端
cd frontend; npx vitest run
→ 5 files / 48 tests passed

# 三方案有界真实模型评测（TEMP/TMP 指向 D 盘；MCP 超时 20s）
.venv\Scripts\python.exe eval\eval_multiturn.py --limit 2 --max-turns 2
→ model_available=true；direct_rag / legacy / multiturn 均 status=ok
→ 报告：eval/results/multiturn_20261123_090034.json
```

### 3.1 本次有界评测摘录（仅 2 例 dev × 2 轮，不足以支撑质量结论）

| 方案 | turns | action_match | must_ask | forbidden | 工具调用数 | 平均时延 | errors |
|------|-------|--------------|----------|-----------|------------|----------|--------|
| direct_rag | 4 | 0.00 | 0.2222 | 0.0 | 0 | 10.99 s | 0 |
| legacy | 4 | 0.00 | 0.2222 | 0.0 | 20 | 45.85 s | 0 |
| multiturn | 4 | 0.25 | 0.1111 | 0.0 | 5 | 24.50 s | 0 |

- 样本极小且只在 dev，**不能据此宣称升级更好或更差**；
- `legacy` 每轮固定消耗 5 次工具调用（旧版单轮从零规划、不追问、不接收
  `answers`），与设计一致；`multiturn` 第二轮 0.0s 属于追问暂停行为；
- 报告同时保存逐轮完整输出与工具轨迹，可直接人工核对。

另有一次单方案冒烟：`--schemes legacy --limit 1 --max-turns 1` →
`status=ok`，报告 `eval/results/multiturn_20261123_085245.json`。

---

## 4. 改动文件（相对项目根目录）

| 文件 | 变更 |
|------|------|
| `eval/legacy_snapshot.py` | 新增：基线快照提取、SHA256 manifest、独立核对、子进程调度 |
| `eval/legacy_bridge.py` | 新增：快照隔离执行旧版诊断 Agent（含 `--probe-only`） |
| `eval/eval_multiturn.py` | legacy 改走冻结快照；补齐输出/轨迹/调用数/版本/数据完整性记录 |
| `tests/test_legacy_baseline_eval.py` | 新增 7 项离线回归 |
| `.github/workflows/ci.yml` | 前端 job 增加 Vitest |
| `agent/orchestrator.py` | 仅修复 I001 导入排序（1 行搬移） |
| `.gitignore` | 忽略 `eval/.legacy_baseline/`（生成物） |
| `docs/upgrade/FIX-05-REPORT.md` | 本报告 |

生成物：`eval/.legacy_baseline/b701eb75ddb5/`（73 个文件 + manifest，已忽略）、
`eval/results/multiturn_20261123_085245.json`、`multiturn_20261123_090034.json`。

---

## 5. 未验证 / 限制（如实标注）

1. **评测规模有限**：只跑 2 例 dev × 2 轮，未跑 holdout 全量，也没有重复采样；
   指标波动大，不构成质量提升结论。
2. **模型账户**：本次模型可用（预检通过）；未充值、未改账户配置、未使用聊天中粘贴的凭证。
   若后续再次 402，报告会自动标记 `blocked`。
3. **LLM 调用数/Token 未计量**：只统计工具调用数与事件数；未接入 provider 用量字段，
   因此「预算可比」体现为相同 cases / `max_turns` / 相同模型配置，而非等价 token。
4. **快照依赖 git 对象库**：本机可复算；浅克隆或对象缺失时 `legacy` 会被标记 `blocked`（不会静默用当前代码替代）。
5. **快照目录是生成物**：已 gitignore；`data/extermal` 等未跟踪运行数据从项目目录镜像，
   若源数据变化需删除快照重新生成（manifest 哈希会校验代码文件，不覆盖运行数据）。
6. **未做浏览器 E2E / Docker / CI 远端运行**：本任务不涉及。
7. **独立验收**：用户已取消本批独立验收；以上均为执行者自测结果，「提交」不等于「验收通过」。