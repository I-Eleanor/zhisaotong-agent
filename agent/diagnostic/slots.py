"""诊断槽位抽取、缺失信息判定与安全场景识别（纯规则，零模型、零网络）。

为什么用规则而不是让模型决定是否追问：
- 追问是「程序约束」，不能因为模型这次没输出 question 就跳过缺失信息；
- 规则只负责**最低限度**的启动信息（型号 / 错误码），其余判断仍交给图内模型；
- 规则判定失败时最多多问一句，不会把猜测写成已确认事实。
"""
from __future__ import annotations

import re

# 已知型号（用于从自然语言中抽取；未知型号允许字母+数字模式命中）
KNOWN_MODELS: tuple[str, ...] = (
    "X1 Omni", "X1", "T20 Pro", "T20", "M30", "S8 Pro", "S8", "K7",
)

_MODEL_PATTERN = re.compile(
    r"\b([A-Z]{1,2}\d{1,2}(?:\s?(?:Pro|Max|Omni|Plus|Ultra))?)\b",
    re.IGNORECASE,
)
_ERROR_CODE_PATTERN = re.compile(r"\bE\d{1,3}\b", re.IGNORECASE)

# 具体故障症状（用于路由优先级：命中即诊断，不被「为什么/怎么」等知识词抢走）。
# 刻意不收「故障 / 报错」等宽泛词——它们留给诊断关键词做二级判断，
# 避免「常见故障有哪些」「常见报错有哪些」被误判为执行排查。
FAULT_PATTERNS: tuple[str, ...] = (
    "不吸尘", "不吸", "吸不干净", "吸力下降", "吸力变弱", "吸尘效果差",
    "不工作", "不启动", "不开机", "不转", "不亮", "漏水",
    "异响", "噪音大", "卡住", "停机", "死机", "离线", "掉线",
    "充不进", "不回充", "回充失败",
)

# 强知识问询标记：无具体故障症状时，优先走知识问答
STRONG_KNOWLEDGE_PATTERNS: tuple[str, ...] = (
    "常见", "有哪些", "是什么", "如何", "介绍", "了解", "讲解", "说明", "解释",
    "区别", "对比", "优缺点", "推荐", "选购", "保养", "维护", "重置",
)

# 安全类场景：终止一般操作建议，直接建议停用/售后
SAFETY_PATTERNS: tuple[str, ...] = (
    "焦味", "糊味", "烧焦", "冒烟", "起火", "着火", "发烫", "过热", "漏电", "异味",
)

_SUCTION_PATTERNS: tuple[str, ...] = ("不吸尘", "不吸", "吸力", "吸不干净", "吸尘效果")

_NEGATED_ERROR_CODE: tuple[str, ...] = (
    "没有错误码", "无错误码", "不显示错误码", "没有报错", "无报错",
    "看不到错误码", "记不清", "没注意", "不知道错误码",
)

# 用户对「错误码」这类槽位的无法提供型回答：不能当成一个值塞进槽位，
# 否则会被当作真实参数去调用工具，得到的是假的「查不到」结果。
_UNAVAILABLE_ANSWER: tuple[str, ...] = (
    "记不清", "不清楚", "不知道", "不确定", "没有", "无", "看不到", "没注意",
    "不会看", "没显示", "未显示",
)

_CLEANED_PATTERNS: tuple[str, ...] = ("洗过", "清洗过", "更换过", "换过", "清理过", "倒过")


def _contains_any(text: str, patterns: tuple[str, ...]) -> bool:
    return any(p in text for p in patterns)


def is_safety_scenario(text: str) -> bool:
    """焦味 / 冒烟 / 过热等安全场景：不再执行一般排查。"""
    return _contains_any(text or "", SAFETY_PATTERNS)


def has_fault_symptom(text: str) -> bool:
    """是否包含具体故障症状（路由层据此优先走诊断）。"""
    t = (text or "").lower()
    return any(p.lower() in t for p in FAULT_PATTERNS)


def has_strong_knowledge_marker(text: str) -> bool:
    """是否包含强知识问询标记（常见/有哪些/如何…），用于压过宽泛诊断词。"""
    t = (text or "").lower()
    return any(p.lower() in t for p in STRONG_KNOWLEDGE_PATTERNS)


def extract_slots(
    query: str,
    answers: list[dict] | None = None,
    existing: dict | None = None,
) -> dict:
    """抽取型号 / 错误码 / 已做检查等槽位。

    用户回答（answers）优先于原始文本；已有槽位不被空值覆盖。
    """
    slots: dict = dict(existing or {})
    text = query or ""

    for answer in answers or []:
        if not isinstance(answer, dict):
            continue
        slot = str(answer.get("slot", "")).strip()
        value = str(answer.get("value", "")).strip()
        if not (slot and value):
            continue
        if slot == "error_code" and _contains_any(value, _UNAVAILABLE_ANSWER):
            # 「记不清 / 没有 / 看不到」不是错误码取值：记为无法提供，
            # 后续走替代取证，不把这段文字当参数传给工具。
            slots["error_code_unavailable"] = f"用户回答：{value}"
            slots.pop("error_code", None)
            continue
        slots[slot] = value
        slots.setdefault("user_confirmed", [])
        if isinstance(slots["user_confirmed"], list):
            slots["user_confirmed"].append({"slot": slot, "value": value})

    if not slots.get("model"):
        for known in KNOWN_MODELS:
            if known.lower() in text.lower():
                slots["model"] = known
                break
        if not slots.get("model"):
            match = _MODEL_PATTERN.search(text)
            if match:
                slots["model"] = match.group(1).strip()

    if not slots.get("error_code"):
        match = _ERROR_CODE_PATTERN.search(text)
        if match:
            slots["error_code"] = match.group(0).upper()
        elif _contains_any(text, _NEGATED_ERROR_CODE):
            slots["error_code_unavailable"] = "用户表示无错误码或记不清"

    checks = list(slots.get("checks_done") or [])
    for pattern in _CLEANED_PATTERNS:
        if pattern in text:
            label = {"洗过": "清洗滤网", "清洗过": "清洗滤网", "更换过": "更换滤网",
                     "换过": "更换滤网", "清理过": "清理部件", "倒过": "倾倒尘盒"}.get(pattern)
            if label and label not in checks:
                checks.append(label)
    if checks:
        slots["checks_done"] = checks

    return slots


def _suction_related_slots(query: str) -> list[str]:
    """吸尘类场景的启动信息：型号（决定是否有针对性的手册条目）。"""
    if _contains_any(query or "", _SUCTION_PATTERNS):
        return ["model"]
    return []


def _wants_error_code(query: str, slots: dict) -> bool:
    text = query or ""
    if slots.get("error_code") or slots.get("error_code_unavailable"):
        return False
    return "报错" in text or "错误码" in text or "故障码" in text


def missing_slots(query: str, slots: dict) -> list[str]:
    """返回仍缺失、且值得追问的槽位（按优先级排序）。"""
    missing: list[str] = []
    for slot in _suction_related_slots(query):
        if not slots.get(slot):
            missing.append(slot)
    if _wants_error_code(query, slots):
        missing.append("error_code")
    return missing


_QUESTIONS: dict[str, dict] = {
    "model": {
        "question": "请提供扫地机型号（可看机身标签，或 APP「设备信息」页显示的型号）。",
        "options": ["看机身标签", "看 APP 设备信息页", "记不清型号"],
    },
    "error_code": {
        "question": "设备提示的错误码是多少？如果 APP 没有显示错误码，也可以直接告诉我。",
        "options": ["APP 没有显示错误码", "记不清错误码"],
    },
}


def build_question(slot: str, asked_questions: list[dict] | None = None) -> dict:
    """构造标准问题结构（question_id 递增，slots 为数组）。"""
    spec = _QUESTIONS.get(slot, {
        "question": f"请补充必要信息：{slot}",
        "options": [],
    })
    index = len(asked_questions or []) + 1
    return {
        "question_id": f"q-{index}",
        "slots": [slot],
        "question": spec["question"],
        "options": list(spec.get("options", [])),
    }


def apply_answers(
    slots: dict,
    answers: list[dict] | None,
    pending_question: dict | None,
) -> tuple[dict, list[dict], list[dict]]:
    """校验并合并用户回答。

    只接受 pending_question.slots 内的槽位；未知槽位丢弃（由调用方记录警告）。
    返回 (slots, 被接受的回答, 被丢弃的回答)。
    """
    allowed = set((pending_question or {}).get("slots") or [])
    accepted: list[dict] = []
    dropped: list[dict] = []
    merged = dict(slots or {})
    for answer in answers or []:
        if not isinstance(answer, dict):
            dropped.append({"slot": "", "value": ""})
            continue
        slot = str(answer.get("slot", "")).strip()
        value = str(answer.get("value", "")).strip()
        if slot in allowed and value:
            merged[slot] = value
            accepted.append({"slot": slot, "value": value})
        else:
            dropped.append({"slot": slot, "value": value})
    return merged, accepted, dropped


def describe_confirmed_facts(slots: dict, query: str) -> list[str]:
    """把用户已确认的事实整理为可展示条目（只陈述用户说过/回答过的内容）。"""
    facts: list[str] = []
    if slots.get("model"):
        facts.append(f"设备型号：{slots['model']}（用户提供）")
    if slots.get("error_code"):
        facts.append(f"错误码：{slots['error_code']}（用户提供）")
    if slots.get("error_code_unavailable"):
        facts.append("用户表示无错误码或记不清（不代表设备无故障）")
    for check in slots.get("checks_done") or []:
        facts.append(f"用户已自行处理：{check}")
    if query:
        facts.append(f"用户描述：{query}")
    return facts


__all__ = [
    "FAULT_PATTERNS",
    "STRONG_KNOWLEDGE_PATTERNS",
    "SAFETY_PATTERNS",
    "has_fault_symptom",
    "has_strong_knowledge_marker",
    "is_safety_scenario",
    "extract_slots",
    "missing_slots",
    "build_question",
    "apply_answers",
    "describe_confirmed_facts",
]
