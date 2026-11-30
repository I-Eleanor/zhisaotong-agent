"""诊断快照 → 转人工摘要（服务端唯一事实来源）。

为什么放在服务端：
- 工单里的「已确认事实 / 已查项 / 缺口 / 引用」必须来自 SQLite 里的诊断快照，
  客户端提交的 evidence_summary 只能当作展示提示，不能作为事实来源；
- 同一份摘要同时服务两条路径：诊断 SSE 事件里的 handoff_context，以及
  `POST /api/handoff` 建单时重新从快照生成的内容，避免两处口径不一致。

只做「读快照并整理」：不调用模型、不查工具、不写库，纯函数便于测试。
"""
from __future__ import annotations

from typing import Any

from agent.diagnostic.slots import describe_confirmed_facts

# 摘要来源标记：写入工单后，人工一眼能看出这些内容由服务端快照生成，
# 而不是客户端自报。
SUMMARY_SOURCE = "server_diagnosis_snapshot"
DATA_SOURCE_NOTE = "模拟设备数据（CSV/Mock），非真实设备检测"

# 单条证据/引用文本上限：工单是给人看的摘要，不搬运整段工具响应
MAX_SNIPPET_CHARS = 300
MAX_ITEMS = 20


def _text(value: Any, limit: int = MAX_SNIPPET_CHARS) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return text[:limit]


def _trim_evidence(item: dict) -> dict:
    """只保留人工判断所需字段，不搬运 locator 等内部实现细节。"""
    return {
        "evidence_id": _text(item.get("evidence_id"), 64),
        "kind": _text(item.get("kind"), 32),
        "source": _text(item.get("source")),
        "snippet": _text(item.get("snippet")),
        "available": bool(item.get("available", True)),
        "error_code": _text(item.get("error_code"), 64),
        "observed_at": _text(item.get("observed_at"), 64),
    }


def _checks_done(slots: dict, state: dict) -> list[str]:
    """已查项：用户自述处理过的事项 + 已完成的排查步骤（去重保序）。"""
    items: list[str] = []
    for raw in slots.get("checks_done") or []:
        text = _text(raw, 120)
        if text:
            items.append(text)
    for done in state.get("completed_steps") or []:
        if not isinstance(done, dict):
            continue
        raw_step = done.get("step")
        step: dict = raw_step if isinstance(raw_step, dict) else {}
        text = _text(step.get("description") or done.get("description"), 120)
        if text:
            items.append(f"已执行：{text}")
    seen: set[str] = set()
    unique: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique[:MAX_ITEMS]


def _gaps(evidence: list[dict], slots: dict, state: dict) -> list[dict]:
    """缺口：拿不到的证据 + 仍缺的槽位（人工需要补齐的信息）。"""
    gaps: list[dict] = []
    for item in evidence:
        if item.get("available"):
            continue
        gaps.append({
            "text": _text(item.get("snippet")) or "该步骤未取得可用证据",
            "source": _text(item.get("source")),
            "error_code": _text(item.get("error_code"), 64),
        })
    pending = state.get("pending_question")
    pending_slots = pending.get("slots") if isinstance(pending, dict) else None
    for slot in pending_slots or []:
        text = _text(slot, 64)
        if text:
            gaps.append({"text": f"用户尚未提供：{text}", "source": "pending_question", "error_code": ""})
    return gaps[:MAX_ITEMS]


def build_diagnosis_summary(record: dict | None) -> dict:
    """把诊断记录整理为工单可读摘要（全部字段由服务端快照推导）。

    返回结构：
    - confirmed_facts：用户确认过的事实（不推断）
    - checks_done：已执行/已自查项
    - gaps：缺口（不可用证据 + 待补槽位）
    - references：可用证据的引用（source / snippet / evidence_id）
    - assumptions：明确标注为推测的内容
    - report / report_outline / pending_action / pending_question：原始结论与待办
    """
    record = record or {}
    state = record.get("state") or {}
    if not isinstance(state, dict):
        state = {}
    slots = state.get("slots") or {}
    if not isinstance(slots, dict):
        slots = {}
    evidence = [_trim_evidence(e) for e in (state.get("evidence") or []) if isinstance(e, dict)]
    references = [
        {
            "source": item["source"],
            "snippet": item["snippet"],
            "evidence_id": item["evidence_id"],
            "kind": item["kind"],
        }
        for item in evidence
        if item["available"]
    ]
    confirmed = slots.get("user_confirmed") or describe_confirmed_facts(
        slots, _text(state.get("query"), 500)
    )
    return {
        "summary_source": SUMMARY_SOURCE,
        "diagnosis_id": _text(record.get("diagnosis_id"), 64),
        "diagnosis_status": _text(record.get("status"), 32),
        "diagnosis_version": record.get("version"),
        "confirmed_facts": [_text(x, 200) for x in (confirmed or []) if _text(x)],
        "checks_done": _checks_done(slots, state),
        "evidence": evidence[:MAX_ITEMS],
        "gaps": _gaps(evidence, slots, state),
        "references": references[:MAX_ITEMS],
        "assumptions": [
            "证据清单之外的具体结论均为推测性建议，需人工确认",
        ],
        "report_outline": state.get("report_outline") or {},
        "pending_action": state.get("pending_action"),
        "pending_question": state.get("pending_question"),
        "data_source": DATA_SOURCE_NOTE,
    }


__all__ = ["build_diagnosis_summary", "SUMMARY_SOURCE", "DATA_SOURCE_NOTE"]
