"""多轮诊断图单元测试：追问 / 恢复 / 安全终止 / 工具缺参 / 证据缺口 / 路由优先级。"""
import pytest

from agent.diagnostic.schemas import DiagnosticPlan, DiagnosticStep, ReplanDecision, StepResult
from agent.diagnostic.service import DiagnosticAgent
from agent.orchestrator import MODE_CONVERSATION, MODE_DIAGNOSTIC, Orchestrator
from utils import error_codes


class ScriptedParser:
    def parse_plan(self, system, user):
        if "不工作" in user:
            return DiagnosticPlan(steps=[
                DiagnosticStep(description="按错误码查询故障", tool="query_error_code", arguments={}),
            ])
        return DiagnosticPlan(steps=[
            DiagnosticStep(description="查询设备运行状态", tool="query_device_status", arguments={}),
            DiagnosticStep(description="查询最近运行日志", tool="query_device_logs", arguments={"days": "7"}),
        ])

    def parse_replan(self, system, user):
        return ReplanDecision(action="continue", reason="继续")


class CountingRouter:
    def __init__(self, fail_tools: set[str] | None = None):
        self.calls: list[str] = []
        self.fail_tools = fail_tools or set()

    def execute(self, step, user_query=""):
        self.calls.append(step.tool)
        if step.tool in self.fail_tools:
            if step.tool == "query_error_code":
                return StepResult(
                    success=False,
                    error_code=error_codes.TOOL_ARGUMENT_INVALID,
                    safe_error_message="缺少参数：error_code",
                )
            return StepResult(
                success=False,
                error_code=error_codes.TOOL_UNAVAILABLE,
                safe_error_message="设备日志服务暂不可用",
            )
        return StepResult(success=True, content=f"{step.tool} 返回：运行正常")


class StubModel:
    def invoke(self, messages, **kwargs):
        class _Resp:
            content = "## 诊断报告\n### 故障原因\n滤网堵塞可能性较大。\n### 处置建议\n清洗滤网。"
        return _Resp()


def _agent(router):
    return DiagnosticAgent(parser=ScriptedParser(), tool_router=router, model=StubModel())


def _types(events):
    return [e["type"] for e in events]


def _question(events):
    return next((e for e in events if e["type"] == "question"), None)


def test_suction_query_asks_model_and_pauses():
    router = CountingRouter()
    events = list(_agent(router).run("为什么我的扫地机不吸尘"))
    assert "question" in _types(events)
    assert "report" not in _types(events)
    q = _question(events)
    assert q["data"]["slots"] == ["model"]
    assert "型号" in q["content"]
    assert router.calls == [], "追问阶段不应执行任何工具"


def test_provided_model_skips_question_and_reports():
    router = CountingRouter()
    events = list(_agent(router).run("我的 X1 Omni 扫地机不吸尘"))
    assert "question" not in _types(events)
    assert "report" in _types(events)
    assert router.calls == ["query_device_status", "query_device_logs"]
    report = next(e["content"] for e in events if e["type"] == "report")
    assert "证据与缺口（系统核对）" in report
    assert "用户已确认事实" in report
    evidence = [e for e in events if e["type"] == "evidence"]
    assert evidence and all(e["data"]["available"] is True for e in evidence)


def test_resume_with_answer_completes_and_does_not_reask():
    router = CountingRouter()
    agent = _agent(router)
    first = list(agent.run("为什么我的扫地机不吸尘"))
    q = _question(first)
    prior = {
        "query": "为什么我的扫地机不吸尘",
        "slots": {},
        "asked_questions": [q["data"]],
        "completed_steps": [],
        "pending_steps": [],
    }
    second = list(agent.run(
        "为什么我的扫地机不吸尘",
        prior_state=prior,
        answers=[{"slot": "model", "value": "X1 Omni"}],
    ))
    assert "question" not in _types(second)
    assert "report" in _types(second)
    report = next(e["content"] for e in second if e["type"] == "report")
    assert "X1 Omni" in report


def test_safety_scenario_stops_regular_diagnosis():
    router = CountingRouter()
    events = list(_agent(router).run("扫地机充电时有焦味，怎么办"))
    assert router.calls == [], "安全场景不应继续运行设备工具"
    assert "question" not in _types(events)
    report = next(e["content"] for e in events if e["type"] == "report")
    assert "停止使用" in report
    ev = next(e for e in events if e["type"] == "evidence")
    assert ev["data"]["kind"] == "synthetic"


def test_missing_error_code_pauses_then_resumes():
    router = CountingRouter(fail_tools={"query_error_code"})
    agent = _agent(router)
    first = list(agent.run("扫地机不工作"))
    q = _question(first)
    assert q["data"]["slots"] == ["error_code"]
    assert "report" not in _types(first)

    prior = {
        "query": "扫地机不工作",
        "slots": {},
        "asked_questions": [q["data"]],
        "completed_steps": [
            {
                "step": {"description": "按错误码查询故障", "tool": "query_error_code", "arguments": {}},
                "result": {
                    "success": False,
                    "content": "",
                    "error_code": error_codes.TOOL_ARGUMENT_INVALID,
                    "safe_error_message": "缺少参数：error_code",
                },
            },
        ],
        "pending_steps": [],
        "evidence": [],
    }
    second = list(agent.run("扫地机不工作", prior_state=prior, answers=[{"slot": "error_code", "value": "E12"}]))
    assert "question" not in _types(second)
    assert "report" in _types(second)


def test_failed_tool_marks_evidence_unavailable():
    router = CountingRouter(fail_tools={"query_device_logs"})
    events = list(_agent(router).run("我的 X1 Omni 吸力下降"))
    evidence = [e for e in events if e["type"] == "evidence"]
    assert any(e["data"]["available"] is False for e in evidence)
    report = next(e["content"] for e in events if e["type"] == "report")
    assert "缺口说明" in report
    assert "不得" in report


@pytest.mark.parametrize("query,expected", [
    ("为什么我的扫地机不吸尘", MODE_DIAGNOSTIC),
    ("常见故障有哪些", MODE_CONVERSATION),
    ("如何清理滤网", MODE_CONVERSATION),
    ("异响如何解决", MODE_DIAGNOSTIC),
    ("为什么需要清理滤网", MODE_CONVERSATION),
])
def test_route_priority(query, expected):
    orchestrator = Orchestrator(conversation_agent=object(), diagnostic_agent=object())
    assert orchestrator.route(query) == expected
