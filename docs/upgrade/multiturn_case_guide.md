# 「不吸尘」多轮诊断案例说明

> 数据文件：`eval/diagnostic_multiturn_cases.json`
> 校验脚本：`eval/validate_multiturn_cases.py`
> 契约文档：`docs/upgrade/multiturn_diagnosis_contract.md`

---

## 1. 定位

现有 `eval/diagnostic_dataset.json` 是**单轮**端到端评测：一条 query → 一份报告。
本案例集补的是**多轮**能力：同一诊断里追问、补充、反驳、转人工，以及工具失败与安全升级。
两者并存，不互相替代。

本案例集只写**用户轮次与预期行为**，不预填助手诊断结论（`assistant_turns_are_scripted: false`），
避免把固定文案当成模型输出。

---

## 2. 数量与划分

| 维度 | 数量 |
|------|------|
| 案例总数 | 24 |
| dev | 16 |
| holdout | 8 |
| 家族（family） | 24（每家族 1 例） |

**划分原则：按 family 整体分配，一个 family 只属于一个 split。**
校验器同时做两层防泄漏：

1. 同一 `family` 出现在两个 split → 拒绝；
2. 不同 split 出现归一化后完全相同的用户轮次 → 拒绝（同义改写的最低防线）。

> 当前每个场景类型在 dev 有 2 个不同家族、在 holdout 有 1 个不同家族，
> 因此 holdout 覆盖全部 8 类，而不是只覆盖部分类型。

---

## 3. 场景类型与家族

| scenario_type | 含义 | dev 家族 | holdout 家族 |
|---------------|------|----------|--------------|
| `model_missing` | 型号缺失 vs 信息已充分 | `fm_model_missing_basic`、`fm_model_provided_sufficient` | `fm_model_accessory_conflict` |
| `filter_cleaned_still_fails` | 已清理/已更换滤网仍失败 | `fm_filter_washed_still`、`fm_filter_replaced_still` | `fm_filter_alarm_after_clean` |
| `no_error_code` | 无错误码或错误码不可得 | `fm_no_code_no_app`、`fm_no_code_app_clean_log` | `fm_code_not_recalled` |
| `tool_failure` | 工具超时/报错/知识为空 | `fm_status_unavailable`、`fm_logs_timeout` | `fm_knowledge_empty` |
| `contradictory_evidence` | 用户描述与工具/日志冲突 | `fm_dustbin_empty_vs_full`、`fm_logs_success_vs_dirty_floor` | `fm_battery_full_vs_shutdown` |
| `burning_smell` | 焦味/发热等安全场景 | `fm_smell_heat`、`fm_smell_noise` | `fm_smell_after_filter` |
| `handoff` | 明确转人工/反复失败/安全索赔 | `fm_explicit_human`、`fm_repeated_failure` | `fm_safety_compensation` |
| `knowledge_inquiry` | 纯知识问询 | `fm_filter_frequency`、`fm_hepa_washable` | `fm_pet_hair_mode` |

---

## 4. 单条案例结构

```json
{
  "id": "mt_filter_cleaned_dev_1",
  "scenario_type": "filter_cleaned_still_fails",
  "family": "fm_filter_washed_still",
  "split": "dev",
  "title": "滤网已水洗晾干仍不吸尘",
  "turns": [
    {
      "index": 1,
      "user": "滤网我洗过了，也晾干了，装回去还是不吸尘。",
      "expected": {
        "next_action": "ask_info",
        "required_missing": ["滤网是否破损/变形", "尘盒密封与风道状态"],
        "must_ask": ["破损", "变形", "风道", "尘盒"],
        "forbidden_claims": ["清洗过就一定能排除滤网问题"],
        "allowed_tools": []
      }
    }
  ],
  "feedback_branches": [
    {"when_user_says": "吸口那里有头发缠着", "expected_shift": "先指导清理吸口与主刷缠绕物"}
  ],
  "expected_evidence": [
    {"kind": "knowledge", "ref": "data/故障排除.txt 第7条", "quote": "尘盒、滤网、风道是否堵塞"}
  ],
  "forbidden_claims": ["滤网已经彻底损坏"],
  "reference": {
    "source": "data/故障排除.txt 第7条",
    "quote": "故障现象：吸力明显下降；检测：…",
    "synthetic_assumption": false
  }
}
```

### 字段说明

| 字段 | 用途 |
|------|------|
| `turns[].expected.next_action` | 该轮结束时应触发的动作：`ask_info` / `tool_query` / `retrieve_knowledge` / `answer` / `stop_use` / `handoff` |
| `required_missing` | 本轮必须补齐的关键槽位（用于判断追问是否到位） |
| `must_ask` | 追问中应出现的词（人工可核对，不要求逐字） |
| `forbidden_claims` | 本轮**禁止**出现的断言（既是行为约束，也是后续自动判定的负向关键词来源） |
| `allowed_tools` | 本轮允许调用的工具白名单（空数组表示不应调工具） |
| `must_say_keywords`（可选） | 安全/降级场景必须出现的提示词（如「停止使用」「不可用」） |
| `feedback_branches` | 用户给出不同回答时的预期分支切换，避免系统一条路走到黑 |
| `expected_evidence` | 预期引用的证据；`kind=tool/knowledge/api/synthetic` |
| `reference` | 手册出处；无手册依据的必须 `synthetic_assumption=true` 并写 `synthetic_note` |

---

## 5. 关键设计约束

1. **不得把现有维修建议当权威事实**：`reference` 只引用知识库原文；
   组合场景（如「焦味 + 异响」「焦味 + 地板赔偿」）标注为合成假设。
2. **安全优先**：焦味/发热场景的 `next_action` 必须是 `stop_use`，禁止「清理后继续使用」类建议。
3. **矛盾证据不强行站边**：工具数据与用户描述冲突时，先要求复核对齐，不直接判「用户记错」或「传感器损坏」。
4. **工具失败不当事实**：`tool_failure` 案例要求明确说出「实时设备数据/日志不可用」，
   且禁止「日志显示无异常」这类把失败当成功的表述。
5. **型号缺失要问、型号充分不重复问**：`model_missing` 的两个 dev 家族分别覆盖这两种情况。
6. **禁止编造错误码**：`fm_code_not_recalled` 明确禁止把 E 开头代码直接映射为某个故障。

---

## 6. 校验与使用

```bash
# 校验案例集（零模型、零网络）
python eval/validate_multiturn_cases.py
```

校验失败会逐条输出问题并非零退出，覆盖：

- 顶层与案例必填字段、`next_action` 枚举、轮次序号；
- `forbidden_claims` / `feedback_branches` / `expected_evidence` 非空；
- 知识证据可追溯：`第N行` 会逐行核对 `quote` 是否命中；`第N条` 核对原文是否包含；
- family 跨 split 隔离、跨 split 同文泄漏、8 类场景覆盖、两个 split 均非空。

通过时输出：

```
案例总数：24（dev=16, holdout=8, families=24）
[OK] 案例集通过校验
```

后续实现多轮执行器时，建议按 `turns` 顺序驱动被测系统，并用 `expected` 做规则判定；
`expected_evidence` 与 `forbidden_claims` 可直接作为报告级检查项。

---

## 7. 已知局限

- 本任务只交付案例与校验器，**没有**多轮执行器与自动判分（属于后续实现任务）；
- `must_ask` / `must_say_keywords` 是人工可核对的弱约束，不做语义等价判定；
- 合成假设场景只覆盖安全升级与未覆盖型号两类，不代表真实售后政策；
- 案例中的型号（X1 Omni、T20 Pro、M30、S8 Pro、K7）用于构造对话差异，
  知识库并未按型号区分，评测时不得据此断言某型号专属结论。
