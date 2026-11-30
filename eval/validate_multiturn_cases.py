"""多轮「不吸尘」诊断案例集校验器。

用法：
    python eval/validate_multiturn_cases.py
    python eval/validate_multiturn_cases.py --path eval/diagnostic_multiturn_cases.json

校验目标（任一不满足即非零退出，拒绝不合法案例）：
1. 顶层结构、schema_version、案例数量（>=24）；
2. 每例必填字段、轮次结构、下一动作枚举、分支与禁用断言非空；
3. 引用可追溯：kind=knowledge 且带「第N行」时必须能在对应文件中定位该行并命中 quote；
   kind=api 时对应文档必须存在；
4. 划分隔离：同一 family 不得同时出现在 dev 与 holdout；
5. 文本泄漏：不同 split 之间不得出现归一化后完全相同的用户轮次（同义改写的最低防线）；
6. 覆盖度：8 类场景各至少出现一次，dev / holdout 均非空。

本脚本只读案例数据与知识库文件，不调用模型、不写任何结果文件。
"""
import argparse
import json
import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = PROJECT_ROOT / "eval" / "diagnostic_multiturn_cases.json"

REQUIRED_TOP_FIELDS = ("schema_version", "dataset", "scenario_types", "next_action_enum", "cases")
REQUIRED_CASE_FIELDS = (
    "id", "scenario_type", "family", "split", "title",
    "turns", "feedback_branches", "expected_evidence", "forbidden_claims", "reference",
)
REQUIRED_TURN_FIELDS = ("index", "user", "expected")
REQUIRED_EXPECTED_FIELDS = ("next_action", "forbidden_claims")
MIN_CASES = 24
SPLITS = ("dev", "holdout")
EVIDENCE_KINDS = ("tool", "knowledge", "api", "synthetic")
LINE_REF = re.compile(r"^(?P<file>data/[^第]+?)\s*第(?P<line>\d+)行$")
ITEM_REF = re.compile(r"^(?P<file>data/[^第]+?)\s*第\d+条")
PUNCT = re.compile(r"[\s，。！？、；：“”‘’（）()【】\[\]…—\-·,.!?;:'\"]+")
MAX_TURNS = 8


def _fail(errors, case_id, message):
    errors.append(f"[{case_id}] {message}")


def _norm(text):
    return PUNCT.sub("", str(text or "")).lower()


def _check_evidence(errors, case_id, evidence):
    if not isinstance(evidence, dict):
        _fail(errors, case_id, "expected_evidence 项必须是对象")
        return
    kind = evidence.get("kind")
    ref = str(evidence.get("ref") or "").strip()
    quote = str(evidence.get("quote") or "").strip()
    if kind not in EVIDENCE_KINDS:
        _fail(errors, case_id, f"evidence.kind 非法：{kind}")
        return
    if not ref:
        _fail(errors, case_id, "evidence.ref 不能为空")
        return
    if not quote:
        _fail(errors, case_id, "evidence.quote 不能为空")
        return
    if kind == "tool":
        return
    if kind == "synthetic":
        return

    if kind == "api":
        api_path = PROJECT_ROOT / ref.split("#", 1)[0]
        if not api_path.is_file():
            _fail(errors, case_id, f"evidence.ref 指向的文档不存在：{ref}")
        return

    line_match = LINE_REF.match(ref)
    item_match = ITEM_REF.match(ref)
    relative = (line_match or item_match or {}).group("file") if (line_match or item_match) else None
    if not relative:
        _fail(errors, case_id, f"knowledge evidence 格式应为「data/xxx.txt 第N行」或「第N条」：{ref}")
        return
    data_path = PROJECT_ROOT / relative
    if not data_path.is_file():
        _fail(errors, case_id, f"知识库文件不存在：{relative}")
        return
    if line_match:
        lines = data_path.read_text(encoding="utf-8").splitlines()
        line_no = int(line_match.group("line"))
        if line_no < 1 or line_no > len(lines):
            _fail(errors, case_id, f"行号越界：{ref}")
        elif quote not in lines[line_no - 1]:
            _fail(errors, case_id, f"quote 未出现在 {ref}：{quote}")
    else:
        content = data_path.read_text(encoding="utf-8")
        if quote not in content:
            _fail(errors, case_id, f"quote 未出现在 {relative}：{quote}")


def validate(dataset):
    errors = []
    warnings = []

    if not isinstance(dataset, dict):
        return ["顶层必须是 JSON 对象"], warnings
    for field in REQUIRED_TOP_FIELDS:
        if field not in dataset:
            _fail(errors, "顶层", f"缺少字段 {field}")
    if errors:
        return errors, warnings

    cases = dataset["cases"]
    if not isinstance(cases, list):
        return ["cases 必须是数组"], warnings
    if len(cases) < MIN_CASES:
        _fail(errors, "顶层", f"案例数 {len(cases)} 少于最低要求 {MIN_CASES}")

    allowed_types = set(dataset["scenario_types"])
    allowed_actions = set(dataset["next_action_enum"])
    ids, families = set(), {}
    split_turns = {split: {} for split in SPLITS}
    seen_types = set()
    split_counts = {split: 0 for split in SPLITS}

    for case in cases:
        if not isinstance(case, dict):
            _fail(errors, "未知案例", "案例必须是对象")
            continue
        case_id = str(case.get("id") or "<无id>")
        for field in REQUIRED_CASE_FIELDS:
            if field not in case:
                _fail(errors, case_id, f"缺少字段 {field}")
        if any(field not in case for field in REQUIRED_CASE_FIELDS):
            continue

        if case_id in ids:
            _fail(errors, case_id, "案例 id 重复")
        ids.add(case_id)

        scenario_type = case["scenario_type"]
        if scenario_type not in allowed_types:
            _fail(errors, case_id, f"scenario_type 非法：{scenario_type}")
        seen_types.add(scenario_type)

        split = case["split"]
        if split not in SPLITS:
            _fail(errors, case_id, f"split 非法：{split}")
            continue
        split_counts[split] += 1

        family = str(case["family"] or "").strip()
        if not family:
            _fail(errors, case_id, "family 不能为空")
        elif family in families and families[family] != split:
            _fail(errors, case_id, f"family {family} 同时出现在 {families[family]} 与 {split}")
        else:
            families[family] = split

        if not str(case.get("title") or "").strip():
            _fail(errors, case_id, "title 不能为空")

        turns = case["turns"]
        if not isinstance(turns, list) or not turns:
            _fail(errors, case_id, "turns 必须是非空数组")
            continue
        if len(turns) > MAX_TURNS:
            _fail(errors, case_id, f"turns 超过上限 {MAX_TURNS}")
        for position, turn in enumerate(turns, start=1):
            if not isinstance(turn, dict):
                _fail(errors, case_id, f"第{position}轮必须是对象")
                continue
            for field in REQUIRED_TURN_FIELDS:
                if field not in turn:
                    _fail(errors, case_id, f"第{position}轮缺少字段 {field}")
            if turn.get("index") != position:
                _fail(errors, case_id, f"第{position}轮 index 应为 {position}")
            user_text = str(turn.get("user") or "").strip()
            if not user_text:
                _fail(errors, case_id, f"第{position}轮 user 为空")
                continue
            normalized = _norm(user_text)
            if normalized in split_turns[split] and split_turns[split][normalized] != case_id:
                warnings.append(f"[{case_id}] 与 {split_turns[split][normalized]} 在 {split} 内用户轮次完全相同")
            split_turns[split][normalized] = case_id

            expected = turn.get("expected")
            if not isinstance(expected, dict):
                _fail(errors, case_id, f"第{position}轮 expected 必须是对象")
                continue
            for field in REQUIRED_EXPECTED_FIELDS:
                if field not in expected:
                    _fail(errors, case_id, f"第{position}轮 expected 缺少字段 {field}")
            action = expected.get("next_action")
            if action not in allowed_actions:
                _fail(errors, case_id, f"第{position}轮 next_action 非法：{action}")
            forbidden = expected.get("forbidden_claims")
            if not isinstance(forbidden, list) or not forbidden:
                _fail(errors, case_id, f"第{position}轮 forbidden_claims 必须是非空数组")
            for tool in expected.get("allowed_tools", []) or []:
                if tool not in ("query_device_status", "query_device_logs", "query_error_code",
                                "query_maintenance", "retrieve_knowledge"):
                    _fail(errors, case_id, f"第{position}轮 allowed_tools 含未知工具：{tool}")

        if not isinstance(case["forbidden_claims"], list) or not case["forbidden_claims"]:
            _fail(errors, case_id, "forbidden_claims 必须是非空数组")

        branches = case["feedback_branches"]
        if not isinstance(branches, list) or not branches:
            _fail(errors, case_id, "feedback_branches 必须是非空数组")
        else:
            for branch in branches:
                if not isinstance(branch, dict) or not all(
                    str(branch.get(key) or "").strip() for key in ("when_user_says", "expected_shift")
                ):
                    _fail(errors, case_id, "feedback_branches 项必须含 when_user_says 与 expected_shift")

        evidence = case["expected_evidence"]
        if not isinstance(evidence, list) or not evidence:
            _fail(errors, case_id, "expected_evidence 必须是非空数组")
        else:
            for item in evidence:
                _check_evidence(errors, case_id, item)

        reference = case["reference"]
        if not isinstance(reference, dict):
            _fail(errors, case_id, "reference 必须是对象")
            continue
        if not str(reference.get("source") or "").strip():
            _fail(errors, case_id, "reference.source 不能为空")
        if not str(reference.get("quote") or "").strip():
            _fail(errors, case_id, "reference.quote 不能为空")
        if not isinstance(reference.get("synthetic_assumption"), bool):
            _fail(errors, case_id, "reference.synthetic_assumption 必须是布尔值")
        elif reference["synthetic_assumption"] and not str(reference.get("synthetic_note") or "").strip():
            _fail(errors, case_id, "合成假设必须填写 reference.synthetic_note")

    # 跨 split 泄漏：归一化后的用户轮次不得在另一个 split 出现
    overlaps = set(split_turns["dev"]) & set(split_turns["holdout"])
    for normalized in overlaps:
        errors.append(
            f"[划分泄漏] dev 与 holdout 存在相同用户轮次："
            f"{split_turns['dev'][normalized]} ↔ {split_turns['holdout'][normalized]}"
        )

    for split in SPLITS:
        if split_counts[split] == 0:
            _fail(errors, "顶层", f"{split} 划分为空")

    missing_types = sorted(allowed_types - seen_types)
    if missing_types:
        _fail(errors, "顶层", f"缺少场景类型：{missing_types}")

    for scenario_type in sorted(allowed_types):
        in_holdout = any(c["split"] == "holdout" and c["scenario_type"] == scenario_type for c in cases)
        if not in_holdout:
            warnings.append(f"场景类型 {scenario_type} 未出现在 holdout（通用化评估覆盖不足）")

    return errors, warnings


def main():
    parser = argparse.ArgumentParser(description="校验多轮诊断案例集")
    parser.add_argument("--path", default=str(DEFAULT_PATH), help="案例 JSON 路径")
    args = parser.parse_args()

    path = Path(args.path)
    try:
        dataset = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"[FAIL] 文件不存在：{path}")
        return 1
    except json.JSONDecodeError as e:
        print(f"[FAIL] JSON 解析失败：{e}")
        return 1

    errors, warnings = validate(dataset)
    cases = dataset.get("cases", []) if isinstance(dataset, dict) else []
    dev = sum(1 for c in cases if isinstance(c, dict) and c.get("split") == "dev")
    holdout = sum(1 for c in cases if isinstance(c, dict) and c.get("split") == "holdout")
    families = {c.get("family") for c in cases if isinstance(c, dict)}

    print(f"案例总数：{len(cases)}（dev={dev}, holdout={holdout}, families={len(families)}）")
    for warning in warnings:
        print(f"[WARN] {warning}")

    if errors:
        print(f"\n[FAIL] 发现 {len(errors)} 个问题：")
        for error in errors:
            print(f"  - {error}")
        return 1

    print("[OK] 案例集通过校验")
    return 0


if __name__ == "__main__":
    sys.exit(main())
