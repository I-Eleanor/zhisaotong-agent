"""诊断流程图（LangGraph StateGraph 连接）。

clarify →（安全：safety → END；缺信息：END；恢复：executor；正常：planner）
        → planner → executor → replanner →（should_end ? reporter : executor）→ END
executor 缺参数追问时直接 END（等待用户补充），恢复时从 clarify 回到 executor。
依赖（parser / tool_router / model）通过 partial 注入节点，便于测试替换。
"""
from functools import partial

from langgraph.graph import END, StateGraph

from agent.diagnostic.nodes import (
    DiagnosticState,
    clarify_node,
    executor_node,
    planner_node,
    replanner_node,
    reporter_node,
    safety_node,
)
from agent.diagnostic.parser import LlmParser
from agent.diagnostic.tool_router import ToolRouter


def _route_after_clarify(state: dict) -> str:
    """入口分流：安全场景 / 暂停追问 / 恢复续接 / 正常规划。"""
    if state.get("safety_mode"):
        return "safety"
    if state.get("should_pause"):
        return END
    if state.get("resume_mode"):
        return "executor"
    return "planner"


def _route_after_executor(state: dict) -> str:
    """执行后分流：缺参数追问则结束本次执行，否则进入重规划。"""
    return END if state.get("should_pause") else "replanner"


def build_diagnostic_graph(
    parser: LlmParser | None = None,
    tool_router: ToolRouter | None = None,
    model=None,
):
    """编译诊断流程图；三个依赖均可注入，None 时节点内懒创建默认实现。"""
    workflow = StateGraph(DiagnosticState)
    workflow.add_node("clarify", clarify_node)
    workflow.add_node("safety", safety_node)
    workflow.add_node("planner", partial(planner_node, parser=parser))
    workflow.add_node("executor", partial(executor_node, tool_router=tool_router))
    workflow.add_node("replanner", partial(replanner_node, parser=parser))
    workflow.add_node("reporter", partial(reporter_node, model=model))

    workflow.set_entry_point("clarify")
    workflow.add_conditional_edges(
        "clarify",
        _route_after_clarify,
        {"safety": "safety", "executor": "executor", "planner": "planner", END: END},
    )
    workflow.add_edge("safety", END)
    workflow.add_edge("planner", "executor")
    workflow.add_conditional_edges(
        "executor",
        _route_after_executor,
        {"replanner": "replanner", END: END},
    )
    workflow.add_conditional_edges(
        "replanner",
        lambda s: "reporter" if s.get("should_end") else "executor",
        {"reporter": "reporter", "executor": "executor"},
    )
    workflow.add_edge("reporter", END)
    return workflow.compile()
