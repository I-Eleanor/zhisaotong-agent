"""诊断 Agent 节点（Plan-Execute-Replan + 多轮追问/恢复）。

状态机（不再用 plan + current_step_index 推导进度）：
    pending_steps    待执行步骤队列，executor 每次只消费第一项
    completed_steps  已完成步骤（步骤 + 结构化执行结果）
    iteration_count  已执行轮次，达到 MAX_ITERATIONS 强制结束

多轮能力（升级新增，保持现有事件类型不变，只扩展 data）：
    clarify    入口节点：抽取槽位；信息不足产出 question 并暂停；
               焦味/冒烟等安全场景跳过常规排查，直接安全报告；
               恢复场景（已有已完成/待执行步骤）直接回到 executor 续接。
    executor   缺必需参数（如错误码）时产出 question 暂停，不把跳过当正常。
    reporter   报告后追加「证据与缺口（系统核对）」，区分已确认事实与推测。

replanner 返回的步骤整体替换 pending_steps（新待执行步骤，从第一项开始），
并过滤与已完成步骤完全重复（tool/description/arguments 均相同）的项。
"""
import re
import uuid
from datetime import UTC, datetime
from typing import Any, Protocol, TypedDict

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from agent.diagnostic.parser import LlmParser
from agent.diagnostic.schemas import (
    MAX_ITERATIONS,
    MAX_STEPS,
    CompletedStep,
    DiagnosticPlan,
    DiagnosticStep,
    StepResult,
)
from agent.diagnostic.slots import (
    build_question,
    describe_confirmed_facts,
    extract_slots,
    is_safety_scenario,
    missing_slots,
)
from agent.diagnostic.tool_router import ToolRouter
from agent.events import AgentEvent, make_event
from model.factory import get_chat_model
from utils import error_codes
from utils.logger_handler import log_safe_text, log_safe_value, logger, safe_exception_fields
from utils.prompt_loader import (
    load_diagnostic_plan_prompt,
    load_diagnostic_replan_prompt,
    load_diagnostic_report_prompt,
)

AGENT_NAME = "diagnostic"

# 安全场景固定报告：不调用模型、不执行设备工具，避免在风险场景继续运行设备
SAFETY_REPORT = """## 安全提示（优先于常规排查）

检测到「焦味 / 糊味 / 冒烟 / 过热」等可能涉及安全的描述。请**立即停止使用并断电**，
不要继续充电、拆机或尝试清理后继续运行。

### 建议动作

1. 停止使用设备，断开电源与充电座；
2. 将设备移至通风处，远离可燃物，不要覆盖；
3. 联系官方售后检修，说明现象、购买时间与使用环境；
4. 若已出现明火或持续冒烟，请先撤离并联系消防/物业，不要自行处置。

### 说明

以上为安全优先建议，本次**未执行远程排查**，避免在风险场景下继续运行设备。
该结论来自安全规则（非设备实时数据），不构成故障原因的最终判定。
"""


class ChatModelLike(Protocol):
    """reporter 依赖的最小模型接口（真实模型与测试替身都满足）。"""

    def invoke(self, messages: list[BaseMessage], **kwargs: Any) -> Any: ...


class DiagnosticState(TypedDict):
    """诊断流程状态（LangGraph 状态模式：TypedDict，替换语义 channel）。

    history：同一会话此前的对话消息（[{role, content}]，仅上下文用途，
    设备数据仍由工具实时查询）。
    slots / answers / asked_questions / pending_question：多轮追问与恢复所需的
    可持久化字段（均为 JSON 可序列化结构）。
    evidence：工具/知识证据摘要（available=false 表示失败，禁止当作事实）。
    """

    user_query: str
    history: list[dict]
    slots: dict
    answers: list[dict]
    asked_questions: list[dict]
    pending_question: dict | None
    pending_action: dict | None
    pending_steps: list[DiagnosticStep]
    completed_steps: list[CompletedStep]
    iteration_count: int
    final_report: str
    report_outline: dict
    should_end: bool
    should_pause: bool
    safety_mode: bool
    resume_mode: bool
    evidence: list[dict]
    events: list[AgentEvent]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _load_completed(raw: list | None) -> list[CompletedStep]:
    """从持久化结构恢复已完成步骤；非法项直接丢弃，不阻塞恢复。"""
    restored: list[CompletedStep] = []
    for item in raw or []:
        try:
            restored.append(CompletedStep.model_validate(item))
        except Exception:
            logger.warning({"event": "diagnosis_resume_step_dropped"})
    return restored


def _load_steps(raw: list | None) -> list[DiagnosticStep]:
    restored: list[DiagnosticStep] = []
    for item in raw or []:
        try:
            restored.append(DiagnosticStep.model_validate(item))
        except Exception:
            logger.warning({"event": "diagnosis_resume_pending_step_dropped"})
    return restored


def initial_state(
    user_query: str,
    history: list[dict] | None = None,
    prior: dict | None = None,
    answers: list[dict] | None = None,
) -> dict:
    """构造初始状态。

    prior：该诊断此前持久化的状态（恢复场景）；只复用已完成步骤与槽位，
    不重新读取原始工具响应，也不把历史事件重新回放。
    """
    prior = prior or {}
    prior_slots = prior.get("slots") if isinstance(prior.get("slots"), dict) else {}
    slots = extract_slots(user_query, answers, prior_slots)
    completed = _load_completed(prior.get("completed_steps"))
    pending = _load_steps(prior.get("pending_steps"))
    pending_action = prior.get("pending_action") if isinstance(prior.get("pending_action"), dict) else None
    # 兼容旧状态：暂停记录里带步骤、但 pending_steps 为空时，把待执行动作恢复到队首，
    # 保证「补参后真正重新调用原工具」，而不是直接跳到报告。
    if pending_action and not pending and isinstance(pending_action.get("step"), dict):
        restored = _load_steps([pending_action["step"]])
        pending = restored + pending
    evidence = [e for e in (prior.get("evidence") or []) if isinstance(e, dict)]
    return {
        "user_query": user_query,
        "history": [
            m for m in (history or prior.get("history") or [])
            if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content")
        ],
        "slots": slots,
        "answers": list(answers or []),
        "asked_questions": list(prior.get("asked_questions") or []),
        "pending_question": None,
        "pending_action": pending_action,
        "pending_steps": pending,
        "completed_steps": completed,
        "iteration_count": int(prior.get("iteration_count") or 0),
        "final_report": "",
        "report_outline": prior.get("report_outline") if isinstance(prior.get("report_outline"), dict) else {},
        "should_end": False,
        "should_pause": False,
        "safety_mode": False,
        "resume_mode": bool(completed or pending),
        "evidence": evidence,
        "events": [],
    }


def _format_history(history: list[dict]) -> str:
    """把会话历史压缩为 planner / reporter 可读的上下文文本。"""
    lines = []
    for message in history or []:
        role = message.get("role", "")
        content = str(message.get("content", "")).strip()
        if content and role in ("user", "assistant"):
            label = "用户" if role == "user" else "助手"
            lines.append(f"{label}：{content}")
    return "\n".join(lines)


def _fallback_plan(user_query: str) -> DiagnosticPlan:
    """LLM 计划不可用时的固定兜底计划，保证流程不中断。"""
    return DiagnosticPlan(steps=[
        DiagnosticStep(description="查询设备运行状态", tool="query_device_status", arguments={}),
        DiagnosticStep(description="查询最近运行日志", tool="query_device_logs", arguments={"days": "7"}),
        DiagnosticStep(description="检索故障排除相关资料", tool="retrieve_knowledge", arguments={}),
        DiagnosticStep(description="检索维护保养建议", tool="query_maintenance", arguments={}),
    ])


def _is_duplicate(step: DiagnosticStep, completed: list[CompletedStep]) -> bool:
    """与已完成步骤完全一致（tool/description/arguments）视为重复，不再执行。"""
    return any(
        c.step.tool == step.tool
        and c.step.description == step.description
        and c.step.arguments == step.arguments
        for c in completed
    )


def _dedupe_steps(steps: list[DiagnosticStep], completed: list[CompletedStep]) -> list[DiagnosticStep]:
    """稳定去重：按 (tool, description, arguments) 首见保留，过滤与已完成重复的项。"""
    seen: set[tuple[str, str, tuple[tuple[str, str], ...]]] = set()
    out: list[DiagnosticStep] = []
    for s in steps:
        key = (s.tool, s.description, tuple(sorted(s.arguments.items())))
        if key in seen or _is_duplicate(s, completed):
            continue
        seen.add(key)
        out.append(s)
    return out


# ----------------------------------------------------------- clarify / safety

def clarify_node(state: dict) -> dict:
    """入口：抽取槽位，判定安全场景与缺失信息，决定暂停 / 安全报告 / 续接。

    - 安全场景：不执行常规排查，交给 safety 节点产出固定安全报告；
    - 恢复场景（已有步骤）：直接回到 executor，不重新规划；
    - 缺失启动信息：产出 question 事件并暂停，版本由 API 层持久化。
    """
    query = state.get("user_query", "")
    slots = extract_slots(query, state.get("answers"), state.get("slots"))
    events = list(state.get("events", []))
    answer_text = " ".join(
        str(a.get("value", "")) for a in (state.get("answers") or []) if isinstance(a, dict)
    )
    text = f"{query} {answer_text}"

    if is_safety_scenario(text):
        logger.info({"event": "diagnosis_safety_scenario"})
        return {
            "slots": slots,
            "safety_mode": True,
            "should_end": False,
            "should_pause": False,
            "events": events,
        }

    if state.get("resume_mode"):
        logger.info({"event": "diagnosis_resume"})
        return {"slots": slots, "events": events, "resume_mode": True}

    missing = missing_slots(text, slots)
    if missing:
        asked = list(state.get("asked_questions") or [])
        question = build_question(missing[0], asked)
        asked.append(question)
        events.append(make_event(
            "question",
            agent=AGENT_NAME,
            content=question["question"],
            **question,
        ))
        logger.info({
            "event": "diagnosis_question_asked",
            "slots": log_safe_value(question["slots"]),
        })
        return {
            "slots": slots,
            "asked_questions": asked,
            "pending_question": question,
            "should_pause": True,
            "events": events,
        }

    return {"slots": slots, "events": events}


def safety_node(state: dict) -> dict:
    """安全场景：跳过工具与模型，产出固定安全报告（证据类型 synthetic）。"""
    events = list(state.get("events", []))
    events.append(make_event(
        "plan",
        agent=AGENT_NAME,
        content="检测到安全风险，停止常规排查，转为安全提示。",
        steps=["停止使用并断电", "远离可燃物并通风", "联系官方售后检修"],
    ))
    evidence = list(state.get("evidence", []))
    evidence.append({
        "evidence_id": f"ev-synthetic-{uuid.uuid4().hex[:8]}",
        "kind": "synthetic",
        "source": "安全规则：焦味/冒烟/过热",
        "locator": "agent/diagnostic/slots.py:SAFETY_PATTERNS",
        "snippet": "安全类描述触发停用与售后建议，未执行远程排查。",
        "observed_at": _now_iso(),
        "available": True,
        "error_code": "",
    })
    events.append(make_event(
        "evidence",
        agent=AGENT_NAME,
        content="",
        **evidence[-1],
    ))
    events.append(make_event("report", agent=AGENT_NAME, content=SAFETY_REPORT))
    logger.info({"event": "diagnosis_safety_report"})
    evidence_id = evidence[-1]["evidence_id"]
    outline = {
        "facts": [{
            "text": "安全规则命中：描述中包含焦味/冒烟/过热等风险特征（未执行远程排查）",
            "evidence_ids": [evidence_id],
            "source": "synthetic",
        }],
        "assumptions": [{
            "text": "具体故障原因未判定；当前建议以停用、断电、售后检修为主",
            "evidence_ids": [],
            "verified": False,
        }],
        "gaps": [{"text": "安全场景下未调用设备工具，因此没有设备实时数据", "evidence_ids": []}],
        "evidence_ids": [evidence_id],
        "evidence_available": True,
        "generated_at": _now_iso(),
    }
    return {
        "final_report": SAFETY_REPORT,
        "report_outline": outline,
        "evidence": evidence,
        "should_end": True,
        "events": events,
    }


# ----------------------------------------------------------- planner

def planner_node(state: dict, parser: LlmParser | None = None) -> dict:
    """根据故障描述生成结构化排查计划；LLM 不可用/输出非法时使用固定兜底计划。"""
    query = state["user_query"]
    history_text = _format_history(state.get("history", []))
    confirmed = describe_confirmed_facts(state.get("slots") or {}, query)
    p = parser if parser is not None else LlmParser()
    context_block = f"此前对话历史：\n{history_text}\n\n" if history_text else ""
    confirmed_block = ("用户已确认的事实：\n" + "\n".join(f"- {c}" for c in confirmed) + "\n\n") if confirmed else ""
    plan = p.parse_plan(
        load_diagnostic_plan_prompt(),
        f"{context_block}{confirmed_block}用户故障描述：\n{query}\n\n"
        f"请生成本次排查计划（JSON，最多 {MAX_STEPS} 个步骤）。",
    )
    if plan is None or not plan.steps:
        logger.warning({"event": "planner_fallback", "query": log_safe_text(query)})
        plan = _fallback_plan(query)

    steps = _dedupe_steps(plan.steps, [])[:MAX_STEPS]
    events = list(state.get("events", []))
    events.append(make_event("plan", agent=AGENT_NAME, content="", steps=[s.description for s in steps]))

    logger.info({"event": "planner_done", "steps": log_safe_value([s.description for s in steps])})
    return {
        "pending_steps": steps,
        "iteration_count": state.get("iteration_count", 0),
        "should_end": False,
        "events": events,
    }


# ----------------------------------------------------------- evidence

def _make_evidence(
    step: DiagnosticStep,
    result,
    index: int,
    kind: str | None = None,
    extra: dict | None = None,
) -> dict:
    """把步骤结果转为证据摘要；失败步骤 available=false，不得进入已确认事实。"""
    kind = kind or ("knowledge" if step.tool in ("retrieve_knowledge", "query_maintenance") else "tool")
    snippet = (result.content or "").strip().replace("\n", " ")[:200]
    if not result.success:
        snippet = result.safe_error_message or "工具不可用"
    item = {
        "evidence_id": f"ev-{kind}-{uuid.uuid4().hex[:8]}",
        "kind": kind,
        "source": step.tool,
        "locator": f"step-{index}",
        "snippet": snippet,
        "observed_at": _now_iso(),
        "available": bool(result.success),
        "error_code": "" if result.success else result.error_code,
    }
    if extra:
        item.update({k: v for k, v in extra.items() if v is not None})
    return item


def _step_event(step: DiagnosticStep, result, index: int, ev_item: dict) -> AgentEvent:
    """步骤最终展示事件（复用同一结构，暂停/替代路径保持一致）。"""
    return make_event(
        "step",
        agent=AGENT_NAME,
        content=result.content if result.success else result.safe_error_message,
        index=index,
        description=step.description,
        tool=step.tool,
        error_code=result.error_code if not result.success else "",
        evidence_id=ev_item["evidence_id"],
        available=ev_item["available"],
    )


# ----------------------------------------------------------- executor

_SLOT_ARGUMENTS: dict[str, tuple[str, ...]] = {
    "query_error_code": ("error_code",),
}


def _arguments_with_slots(step: DiagnosticStep, slots: dict) -> DiagnosticStep:
    """把用户补充的槽位值注入步骤参数（如 error_code）。

    追问暂停后用户补参，原步骤 arguments 仍为空；执行前用槽位回填，
    才能「真正重新调用原工具」，而不是把缺参当作已跳过。
    """
    names = _SLOT_ARGUMENTS.get(step.tool, ())
    if not names:
        return step
    args = dict(step.arguments or {})
    changed = False
    for name in names:
        value = str(slots.get(name) or "").strip()
        if value and not args.get(name):
            args[name] = value
            changed = True
    return step.model_copy(update={"arguments": args}) if changed else step


def _knowledge_substitute_step(state: dict, step: DiagnosticStep) -> DiagnosticStep:
    """缺少错误码时的替代取证：按故障现象检索知识库。"""
    return DiagnosticStep(
        description=f"按故障现象检索资料（替代 {step.tool}）",
        tool="retrieve_knowledge",
        arguments={"query": state.get("user_query") or ""},
    )


def executor_node(state: dict, tool_router: ToolRouter | None = None) -> dict:
    """执行 pending_steps 的第一项；队列为空则直接进入报告。

    缺必需参数（TOOL_ARGUMENT_INVALID，如未提供错误码）时：
    - 待执行动作**保留在队列里**（不消费、不记完成），产出 question 暂停；
    - 用户补参后执行前用槽位回填参数，真正重新调用原工具；
    - 用户明确表示无法提供（error_code_unavailable）时不反复追问，
      改为知识库检索做替代取证，并在证据里标注 substituted_for；
    - 已有错误码但工具仍拒绝执行：如实记为缺口（available=false），
      不再追问，也不生成「一切正常」的空报告。
    """
    pending = list(state.get("pending_steps", []))
    completed = list(state.get("completed_steps", []))
    evidence = list(state.get("evidence", []))
    events = list(state.get("events", []))
    slots = state.get("slots") or {}
    query = state.get("user_query", "")

    if not pending:
        return {"should_end": True, "events": events}

    step = pending[0]
    router = tool_router if tool_router is not None else ToolRouter()

    # 用户已明确表示无法提供错误码：不再追问，直接替代取证
    if (step.tool == "query_error_code" and not slots.get("error_code")
            and slots.get("error_code_unavailable")):
        skip_result = StepResult(
            success=False,
            error_code=error_codes.TOOL_ARGUMENT_INVALID,
            safe_error_message="用户无法提供错误码：本步骤改由知识库按故障现象检索替代取证。",
        )
        completed.append(CompletedStep(step=step, result=skip_result))
        ev_gap = _make_evidence(step, skip_result, len(completed), kind="gap",
                                extra={"substituted_for": step.tool})
        evidence.append(ev_gap)
        events.append(make_event("evidence", agent=AGENT_NAME, content="", **ev_gap))
        events.append(_step_event(step, skip_result, len(completed), ev_gap))

        substitute = _knowledge_substitute_step(state, step)
        sub_result = router.execute(substitute, user_query=query)
        completed.append(CompletedStep(step=substitute, result=sub_result))
        ev_sub = _make_evidence(substitute, sub_result, len(completed),
                                extra={"substitute_for": step.tool})
        evidence.append(ev_sub)
        events.append(make_event("evidence", agent=AGENT_NAME, content="", **ev_sub))
        events.append(_step_event(substitute, sub_result, len(completed), ev_sub))
        logger.info({
            "event": "executor_substitute_evidence",
            "tool": step.tool,
            "substitute": substitute.tool,
            "success": sub_result.success,
        })
        return {
            "pending_steps": pending[1:],
            "completed_steps": completed,
            "evidence": evidence,
            "pending_action": None,
            "events": events,
        }

    exec_step = _arguments_with_slots(step, slots)
    result = router.execute(exec_step, user_query=query)

    # 缺参数追问：待执行动作留在队列里，等用户补充后原样重跑
    if (not result.success and result.error_code == error_codes.TOOL_ARGUMENT_INVALID
            and step.tool == "query_error_code" and not slots.get("error_code")):
        asked = list(state.get("asked_questions") or [])
        question = build_question("error_code", asked)
        asked.append(question)
        ev_pending = _make_evidence(
            exec_step, result, len(completed) + 1, kind="pending_action",
            extra={"pending_reason": "缺少 error_code，待用户补充后重新调用该工具"},
        )
        evidence.append(ev_pending)
        events.append(make_event("evidence", agent=AGENT_NAME, content="", **ev_pending))
        events.append(make_event(
            "question",
            agent=AGENT_NAME,
            content=question["question"],
            **question,
        ))
        logger.info({"event": "diagnosis_question_asked", "slots": ["error_code"]})
        return {
            # 关键：不消费该步骤，用户补参后由同一队列重新执行
            "pending_steps": pending,
            "completed_steps": completed,
            "evidence": evidence,
            "asked_questions": asked,
            "pending_question": question,
            "pending_action": {
                "tool": step.tool,
                "description": step.description,
                "step": step.model_dump(),
                "missing": ["error_code"],
                "status": "waiting_user",
            },
            "should_pause": True,
            "events": events,
        }

    completed.append(CompletedStep(step=exec_step, result=result))
    ev_item = _make_evidence(exec_step, result, len(completed))
    evidence.append(ev_item)
    # 先记录证据，再产出 step 事件（step 是该步骤最终展示事件，末位兼容既有 UI/测试）
    events.append(make_event("evidence", agent=AGENT_NAME, content="", **ev_item))
    events.append(_step_event(exec_step, result, len(completed), ev_item))

    logger.info({
        "event": "executor_step",
        "step": log_safe_text(step.description),
        "tool": log_safe_text(step.tool),
        "success": result.success,
        "error_code": result.error_code,
    })

    next_pending = pending[1:]
    # 已有错误码但工具仍拒绝：记为缺口，补一次知识库替代取证（不追问、不空报告）
    if (not result.success and result.error_code == error_codes.TOOL_ARGUMENT_INVALID
            and step.tool == "query_error_code"
            and not any(e.get("substitute_for") == "query_error_code" for e in evidence)):
        substitute = _knowledge_substitute_step(state, step)
        next_pending = [substitute] + next_pending
        logger.info({"event": "executor_schedule_substitute", "tool": substitute.tool})

    return {
        "pending_steps": next_pending,
        "completed_steps": completed,
        "evidence": evidence,
        "pending_action": None,
        "events": events,
    }


# ----------------------------------------------------------- replanner

def _format_completed(completed: list[CompletedStep]) -> str:
    """把已完成步骤格式化为 replanner / reporter 可读的过程文本。"""
    lines = []
    for i, c in enumerate(completed, start=1):
        if c.result.success:
            lines.append(f"【步骤{i}：{c.step.description}（工具 {c.step.tool}）】\n{c.result.content}")
        else:
            lines.append(
                f"【步骤{i}：{c.step.description}（工具 {c.step.tool}）】\n"
                f"（工具不可用/调用失败：{c.result.safe_error_message}）"
            )
    return "\n".join(lines)


def replanner_node(state: dict, parser: LlmParser | None = None) -> dict:
    """根据执行结果决策 continue / replan / end；达到最大轮次强制结束。"""
    query = state["user_query"]
    pending = list(state.get("pending_steps", []))
    completed = list(state.get("completed_steps", []))
    iteration = state.get("iteration_count", 0) + 1
    events = list(state.get("events", []))

    # 迭代上限：强制结束，保证最终一定产出 report + done（带缺口说明）
    if iteration >= MAX_ITERATIONS:
        logger.info({"event": "replanner_force_end", "iteration": iteration})
        events.append(make_event(
            "replan", agent=AGENT_NAME,
            content=f"已达到最大排查轮次（{MAX_ITERATIONS}），进入报告生成。",
        ))
        return {"should_end": True, "iteration_count": iteration, "events": events}

    p = parser if parser is not None else LlmParser()
    user_prompt = (
        f"用户故障描述：\n{query}\n\n"
        f"已完成步骤与结果：\n{_format_completed(completed) or '（暂无）'}\n\n"
        f"剩余待执行步骤：\n{chr(10).join(s.description for s in pending) or '（无）'}\n"
        f"已完成 {iteration} 轮排查。\n"
        f"请判断：continue（继续下一步）/ replan（给出新的待执行步骤）/ end（信息足够，生成报告）。"
    )
    decision = p.parse_replan(load_diagnostic_replan_prompt(), user_prompt)

    if decision is None:
        # 决策不可解析：有剩余步骤则按原计划继续，无剩余则结束，绝不死循环
        if pending:
            logger.warning({"event": "replanner_parse_failed_continue"})
            events.append(make_event("replan", agent=AGENT_NAME, content="重规划输出无法解析，按原计划继续。"))
            return {"iteration_count": iteration, "should_end": False, "events": events}
        logger.warning({"event": "replanner_parse_failed_end"})
        events.append(make_event("replan", agent=AGENT_NAME, content="重规划输出无法解析且无剩余步骤，进入报告生成。"))
        return {"should_end": True, "iteration_count": iteration, "events": events}

    if decision.action == "end":
        logger.info({"event": "replanner_end", "reason": log_safe_text(decision.reason)})
        events.append(make_event(
            "replan", agent=AGENT_NAME,
            content=decision.reason or "排查信息已足够，进入报告生成。",
        ))
        return {"should_end": True, "iteration_count": iteration, "events": events}

    if decision.action == "replan":
        new_steps = _dedupe_steps(decision.steps or [], completed)[:MAX_STEPS]
        if not new_steps:
            # 新计划为空（或全部与已完成重复）→ 结束
            logger.info({"event": "replanner_empty_new_plan", "reason": log_safe_text(decision.reason)})
            events.append(make_event("replan", agent=AGENT_NAME, content="新计划为空，进入报告生成。"))
            return {"should_end": True, "iteration_count": iteration, "events": events}
        logger.info({
            "event": "replanner_new_plan",
            "new_plan": log_safe_value([s.description for s in new_steps]),
            "reason": log_safe_text(decision.reason),
        })
        events.append(make_event(
            "replan",
            agent=AGENT_NAME,
            content=f"调整计划：{decision.reason}\n新计划：{'；'.join(s.description for s in new_steps)}",
        ))
        # 新计划整体替换待执行队列，executor 从第一项开始执行
        return {
            "pending_steps": new_steps,
            "iteration_count": iteration,
            "should_end": False,
            "events": events,
        }

    # continue
    if not pending:
        events.append(make_event("replan", agent=AGENT_NAME, content="计划已全部执行完，进入报告生成。"))
        return {"should_end": True, "iteration_count": iteration, "events": events}
    logger.info({"event": "replanner_continue", "reason": log_safe_text(decision.reason)})
    events.append(make_event("replan", agent=AGENT_NAME, content=decision.reason or "继续下一步排查。"))
    return {"iteration_count": iteration, "should_end": False, "events": events}


# ----------------------------------------------------------- reporter

_EVIDENCE_ID_PATTERN = re.compile(r"ev-[a-z]+-[0-9a-f]{8}")


def _demote_headings(text: str) -> str:
    """把模型报告里的标题整体降一级，嵌入「分析与假设」小节时保持层级正确。"""
    out: list[str] = []
    for line in text.splitlines():
        if line.startswith("#"):
            hashes = len(line) - len(line.lstrip("#"))
            if 1 <= hashes <= 5:
                line = "#" + line
        out.append(line)
    return "\n".join(out)


def _outline_facts(slots: dict, query: str, evidence: list[dict]) -> list[dict]:
    """已确认事实：只收「用户提供的槽位」与「可用证据」，每条带证据 ID。"""
    facts: list[dict] = []
    for fact in describe_confirmed_facts(slots or {}, query):
        facts.append({"text": fact, "evidence_ids": [], "source": "user"})
    for ev in evidence:
        if not ev.get("available"):
            continue
        snippet = str(ev.get("snippet") or "").strip()
        text = f"{ev.get('source') or '未知来源'}：{snippet}" if snippet else str(ev.get("source") or "")
        facts.append({
            "text": text or "（证据无摘要）",
            "evidence_ids": [str(ev.get("evidence_id") or "")],
            "source": str(ev.get("kind") or "tool"),
        })
    return facts


def _outline_gaps(state: dict, evidence: list[dict]) -> list[dict]:
    """数据缺口：不可用证据、待执行动作、未执行步骤、仍待补充的问题。"""
    gaps: list[dict] = []
    for ev in evidence:
        if ev.get("available"):
            continue
        reason = ev.get("error_code") or "未知原因"
        snippet = str(ev.get("snippet") or "").strip()
        gaps.append({
            "text": f"{ev.get('source') or '未知来源'} 未取到有效数据（{reason}）"
                    + (f"：{snippet}" if snippet else ""),
            "evidence_ids": [str(ev.get("evidence_id") or "")],
            "error_code": reason,
        })
    action = state.get("pending_action")
    if isinstance(action, dict):
        gaps.append({
            "text": f"待执行动作未完成：{action.get('description') or action.get('tool')}"
                    f"（缺少 {','.join(action.get('missing') or []) or '必要参数'}），"
                    "需用户补参后重新调用该工具",
            "evidence_ids": [],
        })
    for step in state.get("pending_steps") or []:
        description = getattr(step, "description", None) or (step.get("description") if isinstance(step, dict) else "")
        tool = getattr(step, "tool", None) or (step.get("tool") if isinstance(step, dict) else "")
        if description:
            gaps.append({"text": f"未执行步骤：{description}（工具 {tool}）", "evidence_ids": []})
    question = state.get("pending_question")
    if isinstance(question, dict) and question.get("question"):
        gaps.append({"text": f"仍待用户补充：{question['question']}", "evidence_ids": []})
    return gaps


def _outline_assumptions(model_text: str) -> list[dict]:
    """模型分析一律记为「假设」：带文中引用的证据 ID，标记 verified=False。"""
    text = (model_text or "").strip()
    if not text:
        return [{
            "text": "（模型分析不可用：本次未取得有效的分析输出）",
            "evidence_ids": [],
            "verified": False,
        }]
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()] or [text]
    return [
        {
            "text": paragraph,
            "evidence_ids": sorted(set(_EVIDENCE_ID_PATTERN.findall(paragraph))),
            "verified": False,
        }
        for paragraph in paragraphs
    ]


def _build_structured_report(query: str, state: dict, model_text: str) -> tuple[str, dict]:
    """构造结构化报告：事实（带证据）/ 假设（未验证）/ 缺口，模型内容不进事实区。

    要求来自契约：无证据的确定性诊断不得作为已确认事实展示，也不能只在模型
    给出确定性结论之后追加一段免责声明。因此事实区只由「用户提供的槽位 +
    available=true 的证据」组成，模型输出整体降级为「分析与假设」。
    """
    evidence = [e for e in (state.get("evidence") or []) if isinstance(e, dict)]
    facts = _outline_facts(state.get("slots") or {}, query, evidence)
    gaps = _outline_gaps(state, evidence)
    assumptions = _outline_assumptions(model_text)
    has_available_evidence = any(ev.get("available") for ev in evidence)
    completed = list(state.get("completed_steps") or [])
    failed_steps = [c for c in completed if not c.result.success]
    ok_steps = [c for c in completed if c.result.success]

    lines: list[str] = [
        "## 诊断报告",
        "### 故障描述",
        query or "（未提供）",
        "### 排查过程",
    ]
    if completed:
        for i, c in enumerate(completed, start=1):
            if c.result.success:
                lines.append(f"{i}. {c.step.description}（工具 {c.step.tool}）：{c.result.content}")
            else:
                lines.append(
                    f"{i}. {c.step.description}（工具 {c.step.tool}）："
                    f"（工具不可用/调用失败：{c.result.safe_error_message}）"
                )
    else:
        lines.append("（无具体执行结果）")
    lines.append("")
    lines.append("### 已确认事实（有证据支撑）")
    if facts:
        for fact in facts:
            refs = "".join(f" [{eid}]" for eid in fact["evidence_ids"] if eid)
            lines.append(f"- {fact['text']}{refs}")
    else:
        lines.append("（本次没有取到可用的设备数据或知识检索结果：故障原因尚未确认。）")
    if not has_available_evidence:
        lines.append("")
        lines.append(
            "> 以上事实仅来自用户描述/槽位；本次没有可用设备或知识证据，"
            "故障原因尚未确认，下列分析均为假设。"
        )
    lines.append("")

    lines.append("### 分析与假设（未经实时数据验证）")
    if not has_available_evidence:
        lines.append(
            "> 本次没有任何 available=true 的证据，以下内容全部是模型推测，"
            "不得作为已确认事实或对外诊断结论。"
        )
        lines.append("")
    lines.append(_demote_headings(model_text.strip()) if model_text.strip() else
                 "（模型分析不可用：本次未取得有效数据，暂不提供原因推测。）")
    lines.append("")

    lines.append("### 数据缺口")
    if gaps:
        for gap in gaps:
            refs = "".join(f" [{eid}]" for eid in gap["evidence_ids"] if eid)
            lines.append(f"- {gap['text']}{refs}")
    else:
        lines.append("（无）")
    lines.append("")

    lines.append("### 处置建议")
    if has_available_evidence:
        lines.append("- 先按「已确认事实」核对设备状态；对「分析与假设」中的原因逐项验证后再动手。")
    else:
        lines.append("- 本次未取得设备证据，请先补齐数据缺口（重试工具或人工读取错误码）再判断原因。")
    if failed_steps:
        lines.append(
            f"- 以下步骤的工具不可用，建议稍后重试：{'、'.join(c.step.description for c in failed_steps)}"
        )
    if ok_steps:
        lines.append("- 基于以上已确认的排查数据，需要人工进一步分析确认具体原因。")
    lines.append("- 以上结论为推测性建议，建议联系人工客服进一步确认。")
    lines.append("- 涉及拆机、用电安全或反复失败时，请转人工售后处理。")

    report = _append_evidence_section("\n".join(lines).rstrip(), state)
    outline = {
        "facts": facts,
        "assumptions": assumptions,
        "gaps": gaps,
        "evidence_ids": [str(ev.get("evidence_id") or "") for ev in evidence],
        "evidence_available": has_available_evidence,
        "generated_at": _now_iso(),
    }
    return report, outline


def _append_evidence_section(report: str, state: dict) -> str:
    """在报告末尾追加系统核对的证据与缺口，避免把模型推测当成事实。"""
    evidence = [e for e in (state.get("evidence") or []) if isinstance(e, dict)]
    facts = describe_confirmed_facts(state.get("slots") or {}, state.get("user_query", ""))
    lines = [report.rstrip(), "", "## 证据与缺口（系统核对）"]
    if facts:
        lines.append("### 用户已确认事实")
        lines.extend(f"- {fact}" for fact in facts)
    if evidence:
        lines.append("### 证据清单")
        for ev in evidence:
            status = "可用" if ev.get("available") else f"不可用（{ev.get('error_code') or '未知原因'}）"
            lines.append(
                f"- [{ev.get('evidence_id')}] {ev.get('kind')} · {ev.get('source')}：{status}"
                + (f"；摘要：{ev.get('snippet')}" if ev.get("snippet") else "")
            )
    unavailable = [e for e in evidence if not e.get("available")]
    if unavailable:
        lines.append("### 缺口说明")
        lines.append(
            "本次有实时数据/知识检索不可用；相关判断**不得**当作已确认事实，"
            "需要人工复核或稍后重试。"
        )
    lines.append("### 说明")
    lines.append(
        "未出现在证据清单中的具体结论均属推测性建议，需人工确认；"
        "模拟设备数据不等同于真实设备检测结果。"
    )
    return "\n".join(lines)


def _fallback_report(query: str, completed: list[CompletedStep]) -> str:
    """兼容旧调用：无模型输出时按同一套事实/缺口规则生成结构化兜底报告。"""
    state = {
        "user_query": query,
        "slots": {},
        "evidence": [],
        "completed_steps": completed,
        "pending_steps": [],
        "pending_action": None,
        "pending_question": None,
        "events": [],
    }
    return _build_structured_report(query, state, "")[0]


def reporter_node(state: dict, model: ChatModelLike | None = None) -> dict:
    """生成结构化诊断报告：事实（证据关联）/ 假设（未验证）/ 缺口。

    模型只提供分析文本，一律放进「分析与假设」；事实区只来自用户槽位与
    可用证据。模型获取或调用失败时报告仍完整（事实与缺口由系统生成）。
    """
    query = state["user_query"]
    history_text = _format_history(state.get("history", []))
    completed = list(state.get("completed_steps", []))
    confirmed = describe_confirmed_facts(state.get("slots") or {}, query)
    evidence_hint = [
        f"[{e.get('evidence_id')}] {e.get('source')}：{'可用' if e.get('available') else '不可用'}"
        for e in (state.get("evidence") or []) if isinstance(e, dict)
    ]
    history_block = f"此前对话历史：\n{history_text}\n\n" if history_text else ""
    confirmed_block = ("用户已确认的事实：\n" + "\n".join(f"- {c}" for c in confirmed) + "\n\n") if confirmed else ""
    evidence_block = ("可用证据（引用时请带方括号 ID）：\n" + "\n".join(evidence_hint) + "\n\n") if evidence_hint else ""
    user_prompt = (
        f"{history_block}{confirmed_block}{evidence_block}用户故障描述：\n{query}\n\n"
        f"排查过程与结果：\n{_format_completed(completed) or '（无具体执行结果）'}\n\n"
        "请按模板生成 Markdown 分析。注意：没有可用证据时，只能给出待验证的假设，"
        "不得断言故障原因。"
    )

    model_text = ""
    try:
        m = model if model is not None else get_chat_model()
        resp = m.invoke([
            SystemMessage(content=load_diagnostic_report_prompt()),
            HumanMessage(content=user_prompt),
        ])
        model_text = resp.content if isinstance(resp.content, str) else str(resp.content)
    except Exception as e:
        logger.error({
            "event": "reporter_error",
            **safe_exception_fields(e),
        })
        model_text = ""

    report, outline = _build_structured_report(query, state, model_text)
    events = list(state.get("events", []))
    events.append(make_event("report", agent=AGENT_NAME, content=report))

    logger.info({
        "event": "reporter_done",
        "report_length": len(report),
        "facts": len(outline["facts"]),
        "gaps": len(outline["gaps"]),
        "evidence_available": outline["evidence_available"],
    })
    return {"final_report": report, "report_outline": outline, "events": events}

__all__ = [
    "AGENT_NAME",
    "DiagnosticState",
    "initial_state",
    "clarify_node",
    "safety_node",
    "planner_node",
    "executor_node",
    "replanner_node",
    "reporter_node",
]
