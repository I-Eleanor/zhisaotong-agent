"""修复02 回归用例：SSE 中断落库、补参重调用、报告证据约束。

覆盖：
1. SSE 首帧后客户端离开：
   - 诊断不得停在 running，按中断落 failed / DIAGNOSIS_STREAM_ABORTED；
   - 迟到的执行线程继续跑完后也不能覆盖已落库的中断终态。
2. 缺错误码暂停：
   - 待执行动作保留在 pending_steps / pending_action 里；
   - 用户补参后真正按槽位参数重新调用原工具（不是直接出报告）；
   - 用户表示"记不清/没有"时不追问，改知识库替代取证并标注 substituted_for。
3. 报告结构：
   - 事实只来自用户槽位与 available=true 的证据，并带证据 ID；
   - 模型的确定性结论只能出现在「分析与假设（未经实时数据验证）」；
   - 无可用证据时明确声明故障原因未确认，并列出数据缺口。
"""
import json
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from agent.diagnostic import nodes
from agent.diagnostic.outcomes import OUTCOME_COMPLETED, OUTCOME_INTERRUPTED, RunFinalizer
from agent.diagnostic.schemas import DiagnosticPlan, DiagnosticStep, ReplanDecision, StepResult
from agent.diagnostic.service import DiagnosticAgent
from agent.diagnostic.state_store import (
    DiagnosisStore,
    DiagnosisVersionConflictError,
)
from agent.events import make_event
from utils import error_codes

# ---------------------------------------------------------------- SSE 中断

class _SlowOrchestrator:
    """先发一个 plan，然后卡在模型调用上（模拟客户端断开后的迟到线程）。"""

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def execute(self, user_query, history=None, **kwargs):
        def gen():
            self.started.set()
            yield make_event("plan", agent="diagnostic", content="", steps=["查询设备运行状态"])
            self.release.wait(5)
            yield make_event("done", agent="diagnostic")

        return gen()


def _wait_stored(store, diagnosis_id, predicate, timeout=8.0, interval=0.05):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = store.get(diagnosis_id, user_id="1001")
        if last is not None and predicate(last):
            return last
        time.sleep(interval)
    return last


@pytest.fixture
def route_container(monkeypatch, tmp_path):
    from api.container import AppContainer

    monkeypatch.setenv("HANDOFF_DB_PATH", str(tmp_path / "handoff.db"))
    container = AppContainer()
    orchestrator = _SlowOrchestrator()
    container._orchestrator = orchestrator
    return container, orchestrator


def test_abort_after_first_frame_is_persisted_and_not_overwritten(route_container):
    """直接驱动路由的 SSE 生成器：读到首帧就 aclose，等价于客户端首帧后离开。"""
    import asyncio

    from api.routes.diagnostic import diagnose
    from api.schemas import DiagnoseRequest

    container, orchestrator = route_container

    async def scenario():
        response = await diagnose(
            DiagnoseRequest(
                query="为什么我的扫地机不吸尘", user_id="1001",
                client_message_id="abort-1",
            ),
            container,
        )
        agen = response.body_iterator
        first = await agen.__anext__()
        session = json.loads(first["data"])
        assert session["type"] == "session"
        # 只拿到首帧就关闭：客户端断开
        await agen.aclose()
        return session["data"]["diagnosis_id"]

    did = asyncio.run(scenario())
    assert orchestrator.started.wait(3), "执行线程应已启动"

    record = _wait_stored(container.diagnosis_store, did, lambda r: r["status"] != "running")
    assert record is not None
    assert record["status"] == "failed"
    assert record["error_code"] == error_codes.DIAGNOSIS_STREAM_ABORTED
    assert record["state"]["execution"] == OUTCOME_INTERRUPTED

    # 迟到的执行线程继续跑完（发 done），不得把已落库的中断终态改成 completed
    orchestrator.release.set()
    time.sleep(0.8)
    after = container.diagnosis_store.get(did, user_id="1001")
    assert after["status"] == "failed"
    assert after["error_code"] == error_codes.DIAGNOSIS_STREAM_ABORTED


def test_stale_running_is_reclaimed_but_in_flight_is_busy(tmp_path):
    store = DiagnosisStore(tmp_path / "state.db", recover=False)
    created, _ = store.create("1001", "conv-1", "扫地机不工作")
    did = created["diagnosis_id"]
    running = store.begin_run(did, "1001")
    running_version = int(running["version"])

    # 心跳新鲜：再进必须 409 BUSY
    from agent.diagnostic.state_store import DiagnosisBusyError
    with pytest.raises(DiagnosisBusyError):
        store.begin_run(did, "1001")

    # 人为把心跳拨到很早以前：判定失联，按中断收尾后允许接管
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "UPDATE diagnoses SET updated_at = '2020-01-01T00:00:00+00:00' WHERE diagnosis_id = ?",
            (did,),
        )
    reclaimed = store.begin_run(did, "1001", lease_seconds=1)
    assert reclaimed["status"] == "running"
    assert reclaimed["state"]["last_interrupt"]["outcome"] == OUTCOME_INTERRUPTED

    # 旧线程迟到写库：版本 CAS 拒绝，不能覆盖接管后的新状态
    with pytest.raises(DiagnosisVersionConflictError):
        store.save(did, expected_version=running_version, status="completed", state={}, report="旧结果")


def test_run_finalizer_writes_once_and_ignores_late_callers(tmp_path):
    store = DiagnosisStore(tmp_path / "state.db", recover=False)
    created, _ = store.create("1001", "conv-1", "扫地机不工作")
    running = store.begin_run(created["diagnosis_id"], "1001")
    fin = RunFinalizer(store, created["diagnosis_id"], int(running["version"]))

    assert fin.finalize(OUTCOME_INTERRUPTED, state={"execution": OUTCOME_INTERRUPTED})[1] is True
    # 迟到线程再收尾：不落库、不覆盖
    record, fresh = fin.finalize(OUTCOME_COMPLETED, state={"execution": OUTCOME_COMPLETED}, report="完成报告")
    assert fresh is False
    assert record["status"] == "failed"
    assert record["error_code"] == error_codes.DIAGNOSIS_STREAM_ABORTED
    assert store.get(created["diagnosis_id"])["state"]["execution"] == OUTCOME_INTERRUPTED


def test_cancel_wins_over_late_finalize(tmp_path):
    """用户取消是终态：迟到的收尾不能把它改回 completed。"""
    store = DiagnosisStore(tmp_path / "state.db", recover=False)
    created, _ = store.create("1001", "conv-1", "扫地机不工作")
    did = created["diagnosis_id"]
    running = store.begin_run(did, "1001")

    cancelled = store.cancel(did, "1001")
    assert cancelled["status"] == "cancelled"

    fin = RunFinalizer(store, did, int(running["version"]))
    record, _ = fin.finalize(OUTCOME_COMPLETED, state={"execution": OUTCOME_COMPLETED}, report="迟到的报告")
    assert record["status"] == "cancelled"
    assert store.get(did, user_id="1001")["status"] == "cancelled"


# ---------------------------------------------------------------- 补参重调用

class _ErrorCodeParser:
    def parse_plan(self, system, user):
        return DiagnosticPlan(steps=[
            DiagnosticStep(description="按错误码查询故障", tool="query_error_code", arguments={}),
        ])

    def parse_replan(self, system, user):
        return ReplanDecision(action="end", reason="信息足够")


class _CapturingRouter:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def execute(self, step, user_query=""):
        self.calls.append((step.tool, dict(step.arguments or {})))
        if step.tool == "query_error_code":
            code = (step.arguments or {}).get("error_code")
            if not code:
                return StepResult(
                    success=False,
                    error_code=error_codes.TOOL_ARGUMENT_INVALID,
                    safe_error_message="缺少需要参数（error_code），本步骤已跳过。",
                )
            return StepResult(success=True, content=f"{code}：吸尘电机堵转，请检查滚刷")
        return StepResult(success=True, content="知识库：吸力下降常见原因包含滤网堵塞、滚刷卡住")


class _DefiniteModel:
    def invoke(self, messages, **kwargs):
        class _Resp:
            content = "## 诊断报告\n### 故障原因\n确定是电机损坏，必须立即更换。\n### 处置建议\n拆机更换电机。"

        return _Resp()


def _prior_from_sink(sink: dict, question: dict) -> dict:
    return {
        "query": "扫地机不工作",
        "slots": {},
        "asked_questions": [question["data"]],
        "pending_steps": [s.model_dump() for s in sink.get("pending_steps") or []],
        "pending_action": sink.get("pending_action"),
        "completed_steps": [c.model_dump() for c in sink.get("completed_steps") or []],
        "evidence": sink.get("evidence") or [],
    }


def _first_pause():
    router = _CapturingRouter()
    agent = DiagnosticAgent(parser=_ErrorCodeParser(), tool_router=router, model=_DefiniteModel())
    sink: dict = {}
    events = list(agent.run("扫地机不工作", sink=sink))
    question = next(e for e in events if e["type"] == "question")
    assert question["data"]["slots"] == ["error_code"]
    assert not any(e["type"] == "report" for e in events), "缺参暂停时不应生成报告"
    return agent, router, sink, question


def test_pending_action_is_kept_and_resume_really_reinvokes_tool():
    agent, router, sink, question = _first_pause()

    # 待执行动作被保留（没有被当作"已完成"消费掉）
    assert sink["pending_steps"], "暂停时待执行步骤必须保留"
    assert sink["pending_steps"][0].tool == "query_error_code"
    assert sink["pending_action"]["missing"] == ["error_code"]
    assert not sink["completed_steps"]

    prior = _prior_from_sink(sink, question)
    sink2: dict = {}
    events = list(agent.run(
        "扫地机不工作", prior_state=prior,
        answers=[{"slot": "error_code", "value": "E12"}], sink=sink2,
    ))

    # 补参后真正用槽位参数重新调用原工具
    assert ("query_error_code", {"error_code": "E12"}) in router.calls
    assert not any(e["type"] == "question" for e in events)
    report = next(e for e in events if e["type"] == "report")["content"]
    assert "E12：吸尘电机堵转" in report
    assert sink2["report_outline"]["evidence_ids"], "报告应带证据 ID 关联"
    assert any(f["source"] == "tool" for f in sink2["report_outline"]["facts"])


def test_unavailable_answer_switches_to_substitute_evidence():
    agent, router, sink, question = _first_pause()
    prior = _prior_from_sink(sink, question)
    sink2: dict = {}
    events = list(agent.run(
        "扫地机不工作", prior_state=prior,
        answers=[{"slot": "error_code", "value": "记不清"}], sink=sink2,
    ))

    assert not any(e["type"] == "question" for e in events), "用户已表示记不清，不应反复追问"
    assert any(tool == "retrieve_knowledge" for tool, _ in router.calls), "应改走知识库替代取证"
    evidence = [e for e in events if e["type"] == "evidence"]
    assert any(e["data"].get("substituted_for") == "query_error_code" for e in evidence)
    report = next(e for e in events if e["type"] == "report")["content"]
    assert "替代" in report


# ---------------------------------------------------------------- 报告证据约束

def _state_with_no_available_evidence():
    return {
        "user_query": "扫地机不吸尘",
        "history": [],
        "slots": {"model": "X1 Omni"},
        "answers": [],
        "asked_questions": [],
        "pending_question": None,
        "pending_action": None,
        "pending_steps": [],
        "completed_steps": [],
        "iteration_count": 1,
        "final_report": "",
        "report_outline": {},
        "should_end": True,
        "should_pause": False,
        "safety_mode": False,
        "resume_mode": True,
        "evidence": [{
            "evidence_id": "ev-tool-deadbeef",
            "kind": "tool",
            "source": "query_device_status",
            "locator": "step-1",
            "snippet": "实时设备数据暂时不可用",
            "available": False,
            "error_code": error_codes.TOOL_UNAVAILABLE,
        }],
        "events": [],
    }


def test_model_certainty_is_not_presented_as_confirmed_fact():
    state = _state_with_no_available_evidence()
    model_text = "## 诊断报告\n### 故障原因\n确定是电机损坏，必须立即更换。"

    report, outline = nodes._build_structured_report("扫地机不吸尘", state, model_text)

    assert "### 已确认事实（有证据支撑）" in report
    assert "### 分析与假设（未经实时数据验证）" in report
    assert "### 数据缺口" in report
    # 事实区只有用户提供的信息，没有任何来自模型的确定性结论
    assert outline["facts"] and all(f["source"] == "user" for f in outline["facts"])
    # 模型结论只能出现在假设区之后
    assert report.index("### 分析与假设") < report.index("确定是电机损坏")
    assert report.index("故障原因尚未确认") < report.index("确定是电机损坏")
    # 缺口被显式列出，并保留系统核对小节
    assert outline["gaps"]
    assert "证据与缺口（系统核对）" in report
    assert "不得" in report


def test_facts_carry_evidence_ids_when_evidence_available():
    state = _state_with_no_available_evidence()
    state["evidence"] = [{
        "evidence_id": "ev-tool-goodfeed",
        "kind": "tool",
        "source": "query_device_status",
        "locator": "step-1",
        "snippet": "电量 78%，滚刷转速 1200rpm",
        "available": True,
        "error_code": "",
    }]
    report, outline = nodes._build_structured_report("扫地机不吸尘", state, "## 分析\n可能是滤网堵塞。")

    tool_facts = [f for f in outline["facts"] if f["source"] == "tool"]
    assert tool_facts and tool_facts[0]["evidence_ids"] == ["ev-tool-goodfeed"]
    assert "[ev-tool-goodfeed]" in report


# ---------------------------------------------------------------- API 快照

@pytest.fixture
def api_client(monkeypatch, tmp_path):
    from agent.orchestrator import Orchestrator
    from api.container import AppContainer
    from api.main import app

    monkeypatch.setenv("HANDOFF_DB_PATH", str(tmp_path / "handoff.db"))
    container = AppContainer()

    class _Parser:
        def parse_plan(self, system, user):
            return DiagnosticPlan(steps=[
                DiagnosticStep(description="查询设备运行状态", tool="query_device_status", arguments={}),
            ])

        def parse_replan(self, system, user):
            return ReplanDecision(action="end", reason="信息足够")

    class _FailingRouter:
        def execute(self, step, user_query=""):
            return StepResult(
                success=False, error_code=error_codes.TOOL_UNAVAILABLE,
                safe_error_message="实时设备数据暂时不可用，本步骤已跳过。",
            )

    container._orchestrator = Orchestrator(
        conversation_agent=object(),
        diagnostic_agent=DiagnosticAgent(
            parser=_Parser(), tool_router=_FailingRouter(), model=_DefiniteModel(),
        ),
    )
    monkeypatch.setattr(app.state, "container", container, raising=False)
    return TestClient(app)


def test_get_snapshot_exposes_execution_and_structured_outline(api_client):
    resp = api_client.post(
        "/api/diagnose",
        json={"query": "我的 X1 Omni 吸力下降", "user_id": "1001"},
    )
    assert resp.status_code == 200
    events = []
    for line in resp.text.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[len("data: "):]))
    session = next(e["data"] for e in events if e["type"] == "session")
    did = session["diagnosis_id"]

    record = api_client.get(f"/api/diagnose/{did}", params={"user_id": "1001"}).json()
    assert record["status"] == "completed"
    assert record["execution"] == "completed"
    outline = record["report_outline"]
    assert outline["evidence_available"] is False
    assert outline["gaps"]
    assert all(f["source"] == "user" for f in outline["facts"])
    assert "确定是电机损坏" in record["report"]
    assert record["report"].index("### 分析与假设") < record["report"].index("确定是电机损坏")
