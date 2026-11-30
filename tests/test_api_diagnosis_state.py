"""诊断 API 集成测试（真实路由 + 真实图 + 桩模型；SSE 解析）。

覆盖：新建 → 追问 → GET 恢复 → 带版本续接 → 幂等重放 → 取消；
归属隔离（403/404）、版本冲突 / 执行中（409）、转人工携带摘要并置 handed_off。
"""
import json

import pytest
from fastapi.testclient import TestClient

from agent.diagnostic.schemas import DiagnosticPlan, DiagnosticStep, ReplanDecision, StepResult
from agent.diagnostic.service import DiagnosticAgent
from agent.orchestrator import Orchestrator


class _Parser:
    def parse_plan(self, system, user):
        return DiagnosticPlan(steps=[
            DiagnosticStep(description="查询设备运行状态", tool="query_device_status", arguments={}),
        ])

    def parse_replan(self, system, user):
        return ReplanDecision(action="end", reason="信息足够")


class _Router:
    def execute(self, step, user_query=""):
        return StepResult(success=True, content="电量 78%，滚刷转速正常")


class _Model:
    def invoke(self, messages, **kwargs):
        class _Resp:
            content = "## 诊断报告\n### 故障原因\n滤网堵塞可能性较大。\n### 处置建议\n清洗滤网。"
        return _Resp()


def _sse_events(text: str) -> list[dict]:
    events = []
    for line in text.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[len("data: "):]))
    return events


@pytest.fixture
def client(monkeypatch, tmp_path):
    from api.container import AppContainer
    from api.main import app

    monkeypatch.setenv("HANDOFF_DB_PATH", str(tmp_path / "handoff.db"))
    container = AppContainer()
    container._orchestrator = Orchestrator(
        conversation_agent=object(),
        diagnostic_agent=DiagnosticAgent(parser=_Parser(), tool_router=_Router(), model=_Model()),
    )
    monkeypatch.setattr(app.state, "container", container, raising=False)
    return TestClient(app)


def _start(client, query="为什么我的扫地机不吸尘", user_id="1001", **extra):
    resp = client.post("/api/diagnose", json={"query": query, "user_id": user_id, **extra})
    assert resp.status_code == 200, resp.text
    return _sse_events(resp.text)


def _session(events):
    return next(e["data"] for e in events if e["type"] == "session")


def _question(events):
    return next((e for e in events if e["type"] == "question"), None)


def test_new_diagnosis_asks_then_resumes_to_completion(client):
    events = _start(client)
    session = _session(events)
    q = _question(events)
    assert q is not None
    assert session["diagnosis_id"].startswith("diag-")
    assert q["data"]["diagnosis_id"] == session["diagnosis_id"]

    cid = session["conversation_id"]
    did = session["diagnosis_id"]

    # GET 恢复：真实状态 waiting_user + 待答问题
    got = client.get(f"/api/diagnose/{did}", params={"user_id": "1001"})
    assert got.status_code == 200
    body = got.json()
    assert body["status"] == "waiting_user"
    assert body["pending_question"]["slots"] == ["model"]
    version = body["version"]

    # 带正确版本 + 回答续接
    resumed = client.post("/api/diagnose", json={
        "query": "",
        "user_id": "1001",
        "conversation_id": cid,
        "diagnosis_id": did,
        "expected_version": version,
        "answers": [{"slot": "model", "value": "X1 Omni"}],
        "client_message_id": "msg-resume-1",
    })
    assert resumed.status_code == 200, resumed.text
    rev = _sse_events(resumed.text)
    assert any(e["type"] == "report" for e in rev)
    done = next(e for e in rev if e["type"] == "done")
    assert done["data"]["status"] == "completed"

    final = client.get(f"/api/diagnose/{did}", params={"user_id": "1001"}).json()
    assert final["status"] == "completed"
    assert "证据与缺口（系统核对）" in final["report"]
    assert "X1 Omni" in final["report"]

    # 同一幂等键重试：重放首次结果，不再执行（无 plan/step）
    replay = client.post("/api/diagnose", json={
        "query": "", "user_id": "1001", "conversation_id": cid,
        "diagnosis_id": did, "client_message_id": "msg-resume-1",
    })
    assert replay.status_code == 200
    replay_events = _sse_events(replay.text)
    assert not any(e["type"] == "plan" for e in replay_events)
    assert any(e["type"] == "report" for e in replay_events)
    assert _session(replay_events)["status"] == "completed"


def test_duplicate_creation_does_not_create_two_diagnoses(client):
    first = _start(client, client_message_id="msg-dup-1")
    cid = _session(first)["conversation_id"]
    second = _start(client, client_message_id="msg-dup-1", conversation_id=cid)
    assert _session(first)["diagnosis_id"] == _session(second)["diagnosis_id"]


def test_wrong_user_and_wrong_conversation_are_rejected(client):
    events = _start(client)
    session = _session(events)

    # 其他用户访问该诊断 → 404（不泄露存在性）
    other = client.get(f"/api/diagnose/{session['diagnosis_id']}", params={"user_id": "1002"})
    assert other.status_code == 404

    # 用户 1002 使用用户 1001 的会话 → 403
    denied = client.post("/api/diagnose", json={
        "query": "不吸尘", "user_id": "1002", "conversation_id": session["conversation_id"],
    })
    assert denied.status_code == 403


def test_version_conflict_and_busy(client):
    from api.main import app

    events = _start(client)
    session = _session(events)
    did = session["diagnosis_id"]
    store = app.state.container.diagnosis_store
    current = store.get(did, user_id="1001")
    version = current["version"]

    conflict = client.post("/api/diagnose", json={
        "query": "", "user_id": "1001", "conversation_id": session["conversation_id"],
        "diagnosis_id": did, "expected_version": version - 1,
        "answers": [{"slot": "model", "value": "X1"}],
    })
    assert conflict.status_code == 409
    assert conflict.json()["error_code"] == "DIAGNOSIS_VERSION_CONFLICT"
    assert conflict.json()["current_version"] == version

    # 模拟另一个执行中：直接把状态置 running
    store.begin_run(did, "1001")
    busy = client.post("/api/diagnose", json={
        "query": "", "user_id": "1001", "conversation_id": session["conversation_id"],
        "diagnosis_id": did, "answers": [{"slot": "model", "value": "X1"}],
    })
    assert busy.status_code == 409
    assert busy.json()["error_code"] == "DIAGNOSIS_BUSY"


def test_cancel_is_idempotent_and_blocks_resume(client):
    events = _start(client)
    session = _session(events)
    did = session["diagnosis_id"]

    resp = client.post(f"/api/diagnose/{did}/cancel", json={}, params={"user_id": "1001"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"

    again = client.post(f"/api/diagnose/{did}/cancel", json={}, params={"user_id": "1001"})
    assert again.status_code == 200
    assert again.json()["status"] == "cancelled"

    blocked = client.post("/api/diagnose", json={
        "query": "", "user_id": "1001", "conversation_id": session["conversation_id"],
        "diagnosis_id": did, "answers": [{"slot": "model", "value": "X1"}],
    })
    assert blocked.status_code == 409
    assert blocked.json()["error_code"] == "DIAGNOSIS_TERMINAL"


def test_handoff_carries_diagnosis_context_and_marks_handed_off(client):
    events = _start(client)
    session = _session(events)
    did = session["diagnosis_id"]
    record = client.get(f"/api/diagnose/{did}", params={"user_id": "1001"}).json()

    payload = {
        "user_question": "为什么我的扫地机不吸尘",
        "conversation_id": session["conversation_id"],
        "diagnosis_id": did,
        "diagnosis_version": record["version"],
        "evidence_summary": {"confirmed_facts": ["设备型号：X1 Omni"], "gaps": []},
        "pending_question": record["pending_question"],
        "client_message_id": "handoff-1",
    }
    created = client.post("/api/handoff", json=payload)
    assert created.status_code == 201, created.text
    ticket = created.json()
    assert ticket["access_key"]
    assert ticket["diagnosis_id"] == did
    # 摘要只采信服务端诊断快照：请求体 evidence_summary 仅作展示提示，
    # 不得作为工单事实来源（03 收紧，避免客户端伪造排查结论）。
    summary = ticket["diagnosis_context"]["evidence_summary"]
    assert summary["summary_source"] == "server_diagnosis_snapshot"
    assert "设备型号：X1 Omni" not in summary["confirmed_facts"]
    assert summary["confirmed_facts"], "服务端快照应能生成已确认事实"
    assert ticket["diagnosis_linked"] is True

    # 诊断状态同步置 handed_off
    after = client.get(f"/api/diagnose/{did}", params={"user_id": "1001"}).json()
    assert after["status"] == "handed_off"
    assert after["ticket_id"] == ticket["ticket_id"]

    # 幂等重试：不重复建单、不再下发凭证
    replay = client.post("/api/handoff", json=payload)
    assert replay.status_code == 200
    assert replay.json()["ticket_id"] == ticket["ticket_id"]
    assert "access_key" not in replay.json()
    assert replay.json()["idempotent_replay"] is True
