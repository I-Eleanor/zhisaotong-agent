"""回归测试：服务重启后诊断续接 + 首轮用户级幂等 + 同键不同内容冲突。

对应修复：
1. 服务重启后 SQLite 诊断仍在，但 POST 续接返回 404 —— 恢复必须以持久归属
   记录为准，不能依赖已丢失的进程内存会话；且不得抢占他人会话；
2. 首轮没有 conversation_id 时，同 user + client_message_id 重试会重复建诊断 ——
   事务 / 唯一索引 / API 路由统一按 (user_id, client_message_id) 判定；
3. api/routes/diagnostic.py 中 `except ... as e` 的变量被延迟 lambda 引用 ——
   异常变量在 except 结束时即被删除，必须在块内绑定到普通局部变量。
"""
import json
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

from agent.diagnostic.schemas import DiagnosticPlan, DiagnosticStep, ReplanDecision, StepResult
from agent.diagnostic.service import DiagnosticAgent
from agent.diagnostic.state_store import (
    STATUS_WAITING_USER,
    DiagnosisIdempotencyConflictError,
    DiagnosisIdempotentReplay,
    DiagnosisStore,
)
from agent.orchestrator import Orchestrator
from agent.services.session_store import ConversationAccessDeniedError, ConversationSessionStore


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


class _AskingOrchestrator:
    """每轮都追问：用于触发「同一诊断同键重复恢复」的幂等重放分支。"""

    def execute(self, query, history=None, mode=None, conversation_id=None):
        yield {"type": "plan", "agent": "diagnostic", "content": "", "data": {}}
        yield {
            "type": "question",
            "agent": "diagnostic",
            "content": "请提供机器型号",
            "data": {"question_id": "q-1", "slots": ["model"], "question": "请提供机器型号"},
        }
        yield {"type": "done", "agent": "diagnostic", "content": ""}


def _sse_events(text: str) -> list[dict]:
    return [json.loads(line[len("data: "):]) for line in text.splitlines() if line.startswith("data: ")]


def _session(events: list[dict]) -> dict:
    return next(e["data"] for e in events if e["type"] == "session")


def _question(events: list[dict]) -> dict | None:
    return next((e for e in events if e["type"] == "question"), None)


@pytest.fixture
def client_factory(monkeypatch, tmp_path):
    """可重复构建客户端：每次构建 = 新的容器（新的内存会话存储），共用同一 SQLite。"""
    monkeypatch.setenv("HANDOFF_DB_PATH", str(tmp_path / "handoff.db"))

    def build(orchestrator=None):
        from api.container import AppContainer
        from api.main import app

        container = AppContainer()
        container._orchestrator = orchestrator or Orchestrator(
            conversation_agent=object(),
            diagnostic_agent=DiagnosticAgent(parser=_Parser(), tool_router=_Router(), model=_Model()),
        )
        monkeypatch.setattr(app.state, "container", container, raising=False)
        return TestClient(app), container

    return build


def _start(client: TestClient, query: str = "为什么我的扫地机不吸尘", user_id: str = "1001", **extra):
    resp = client.post("/api/diagnose", json={"query": query, "user_id": user_id, **extra})
    assert resp.status_code == 200, resp.text
    return _sse_events(resp.text)


def _diagnosis_rows(client_message_id: str) -> int:
    db_path = os.environ["DIAGNOSIS_DB_PATH"]
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM diagnoses WHERE client_message_id = ?", (client_message_id,)
        ).fetchone()
    return int(row[0])


# ---------------------------------------------------------------- 1. 重启后续接

def test_resume_after_restart_uses_persistent_ownership(client_factory):
    client1, _ = client_factory()
    events = _start(client1)
    session = _session(events)
    did, cid = session["diagnosis_id"], session["conversation_id"]
    version = client1.get(f"/api/diagnose/{did}", params={"user_id": "1001"}).json()["version"]

    # 模拟服务重启：新容器 → 内存会话为空，但 SQLite 诊断仍在
    client2, container2 = client_factory()
    assert container2.session_store.get(cid) is None

    resumed = client2.post("/api/diagnose", json={
        "query": "",
        "user_id": "1001",
        "conversation_id": cid,
        "diagnosis_id": did,
        "expected_version": version,
        "answers": [{"slot": "model", "value": "X1 Omni"}],
        "client_message_id": "restart-resume-1",
    })
    assert resumed.status_code == 200, resumed.text
    ev = _sse_events(resumed.text)
    # 不换新会话：沿用诊断持久归属的 conversation_id
    assert _session(ev)["conversation_id"] == cid
    assert next(e for e in ev if e["type"] == "done")["data"]["status"] == "completed"
    assert client2.get(f"/api/diagnose/{did}", params={"user_id": "1001"}).json()["status"] == "completed"


def test_resume_after_restart_without_conversation_id(client_factory):
    client1, _ = client_factory()
    session = _session(_start(client1))
    did, cid = session["diagnosis_id"], session["conversation_id"]
    version = client1.get(f"/api/diagnose/{did}", params={"user_id": "1001"}).json()["version"]

    client2, _ = client_factory()
    resumed = client2.post("/api/diagnose", json={
        "query": "",
        "user_id": "1001",
        "diagnosis_id": did,
        "expected_version": version,
        "answers": [{"slot": "model", "value": "X1 Omni"}],
    })
    assert resumed.status_code == 200, resumed.text
    ev = _sse_events(resumed.text)
    assert _session(ev)["conversation_id"] == cid
    assert any(e["type"] == "report" for e in ev)


def test_resume_after_restart_does_not_hijack_other_users(client_factory):
    client1, _ = client_factory()
    session = _session(_start(client1))
    did = session["diagnosis_id"]

    client2, _ = client_factory()
    # 其他用户：404（不泄露存在性），且不会把诊断绑定到对方的会话
    denied = client2.post("/api/diagnose", json={
        "query": "",
        "user_id": "1002",
        "conversation_id": "conv-attacker-0001",
        "diagnosis_id": did,
        "answers": [{"slot": "model", "value": "X1 Omni"}],
    })
    assert denied.status_code == 404
    assert denied.json()["error_code"] == "DIAGNOSIS_NOT_FOUND"


def test_resume_with_another_live_conversation_is_not_found(client_factory):
    client1, _ = client_factory()
    session = _session(_start(client1))
    did = session["diagnosis_id"]

    # 同一用户另开一个活跃会话（内存中真实存在），但不能用它续接别的会话的诊断
    other_conversation = _session(_start(client1, query="扫地机漏水了"))["conversation_id"]
    mismatch = client1.post("/api/diagnose", json={
        "query": "",
        "user_id": "1001",
        "conversation_id": other_conversation,
        "diagnosis_id": did,
        "answers": [{"slot": "model", "value": "X1 Omni"}],
    })
    assert mismatch.status_code == 404
    assert mismatch.json()["error_code"] == "DIAGNOSIS_NOT_FOUND"


# ------------------------------------------------------- 2. 首轮无会话的幂等

def test_first_turn_retry_without_conversation_id_is_idempotent(client_factory):
    client, _ = client_factory()
    first = _start(client, client_message_id="first-turn-1")
    first_session = _session(first)

    second = _start(client, client_message_id="first-turn-1")
    # 重试不重复建诊断、不换会话，且不重新执行（没有 plan 事件）
    assert _session(second)["diagnosis_id"] == first_session["diagnosis_id"]
    assert _session(second)["conversation_id"] == first_session["conversation_id"]
    assert not any(e["type"] == "plan" for e in second)
    assert _diagnosis_rows("first-turn-1") == 1


def test_first_turn_same_key_different_query_conflicts(client_factory):
    client, _ = client_factory()
    _start(client, client_message_id="first-turn-2")

    conflict = client.post("/api/diagnose", json={
        "query": "扫地机漏水了", "user_id": "1001", "client_message_id": "first-turn-2",
    })
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error_code"] == "IDEMPOTENCY_KEY_CONFLICT"
    assert _diagnosis_rows("first-turn-2") == 1


def test_resume_without_client_message_id_still_replays_state(client_factory):
    client, _ = client_factory()
    session = _session(_start(client))
    did = session["diagnosis_id"]
    # 未带 answers：只回放当前状态，不执行、不报错
    replay = client.post("/api/diagnose", json={
        "query": "", "user_id": "1001",
        "conversation_id": session["conversation_id"], "diagnosis_id": did,
    })
    assert replay.status_code == 200
    ev = _sse_events(replay.text)
    assert _question(ev) is not None
    assert not any(e["type"] == "plan" for e in ev)


# ----------------------------------------------- 3. except 变量被延迟引用（回归）

def test_duplicate_resume_replays_instead_of_failing(client_factory):
    """同一诊断同幂等键重复恢复：走 DiagnosisIdempotentReplay 分支。

    修复前 except 块里的 `e` 在块结束时被删除，延迟执行的 lambda 会抛
    NameError（SSE 里表现为一个 STREAM_FAILED 的 error 事件）。
    """
    client, _ = client_factory(_AskingOrchestrator())
    session = _session(_start(client))
    did, cid = session["diagnosis_id"], session["conversation_id"]

    payload = {
        "query": "",
        "user_id": "1001",
        "conversation_id": cid,
        "diagnosis_id": did,
        "answers": [{"slot": "model", "value": "X1 Omni"}],
        "client_message_id": "dup-resume-1",
    }
    first_resume = client.post("/api/diagnose", json=payload)
    assert first_resume.status_code == 200
    assert any(e["type"] == "question" for e in _sse_events(first_resume.text))

    retry = client.post("/api/diagnose", json=payload)
    assert retry.status_code == 200, retry.text
    ev = _sse_events(retry.text)
    assert any(e["type"] == "question" for e in ev), "重放应还原当前追问"
    assert not any(e["type"] == "error" for e in ev), "不应因延迟引用异常变量而报错"


@pytest.mark.parametrize("stale", [False, True])
def test_api_running_diagnosis_respects_execution_lease(client_factory, stale):
    client, container = client_factory()
    session = _session(_start(client, query="X1 Omni 不吸尘"))
    diagnosis_id = session["diagnosis_id"]
    # 构造真实持久 running 状态，不通过 API 的前置状态判断。
    record, _ = container.diagnosis_store.create(
        "1001", session["conversation_id"], "X1 Omni 不吸尘"
    )
    running = container.diagnosis_store.begin_run(record["diagnosis_id"], "1001")
    if stale:
        with sqlite3.connect(os.environ["DIAGNOSIS_DB_PATH"]) as conn:
            conn.execute(
                "UPDATE diagnoses SET updated_at=? WHERE diagnosis_id=?",
                ("2000-01-01T00:00:00+00:00", record["diagnosis_id"]),
            )
    response = client.post("/api/diagnose", json={
        "query": "", "user_id": "1001", "diagnosis_id": record["diagnosis_id"],
        "conversation_id": session["conversation_id"],
        "expected_version": running["version"], "client_message_id": f"lease-{stale}",
    })
    if not stale:
        assert response.status_code == 409
        assert response.json()["error_code"] == "DIAGNOSIS_BUSY"
    else:
        assert response.status_code == 200, response.text
        current = client.get(f"/api/diagnose/{record['diagnosis_id']}?user_id=1001").json()
        assert current["status"] == "completed"
        assert current["last_interrupt"]["error_code"] == "DIAGNOSIS_STREAM_ABORTED"
    assert diagnosis_id != record["diagnosis_id"]


# ------------------------------------------------------------- 4. 存储层单测

def test_store_user_scoped_create_idempotency(tmp_path):
    store = DiagnosisStore(db_path=tmp_path / "scoped.db")
    first, created_first = store.create("1001", "conv-a", "不吸尘", client_message_id="k1")
    same_key_new_conversation, created_second = store.create("1001", "conv-b", "不吸尘", client_message_id="k1")
    assert created_first is True and created_second is False
    assert same_key_new_conversation["diagnosis_id"] == first["diagnosis_id"]
    assert store.get_by_user_create_idempotency("1001", "k1")["diagnosis_id"] == first["diagnosis_id"]

    with pytest.raises(DiagnosisIdempotencyConflictError):
        store.create("1001", "conv-c", "漏水", client_message_id="k1")


def test_store_resume_fingerprint_conflict_and_replay(tmp_path):
    store = DiagnosisStore(db_path=tmp_path / "fingerprint.db")
    record, _ = store.create("1001", "conv-a", "不吸尘")
    store.begin_run(
        record["diagnosis_id"], "1001", client_message_id="r1", request_fingerprint="fp-answers-a",
    )
    store.save(record["diagnosis_id"], 2, STATUS_WAITING_USER)

    with pytest.raises(DiagnosisIdempotencyConflictError):
        store.begin_run(
            record["diagnosis_id"], "1001", client_message_id="r1", request_fingerprint="fp-answers-b",
        )
    with pytest.raises(DiagnosisIdempotentReplay):
        store.begin_run(
            record["diagnosis_id"], "1001", client_message_id="r1", request_fingerprint="fp-answers-a",
        )


def test_session_store_restore_keeps_id_and_rejects_other_owner():
    store = ConversationSessionStore()
    restored = store.restore(
        "1001", "conv-keep-0001",
        messages=[{"role": "user", "content": "旧问题"}, {"role": "assistant", "content": "旧回答"}],
    )
    assert restored["conversation_id"] == "conv-keep-0001"
    assert restored["user_id"] == "1001"
    assert restored["messages"][0]["content"] == "旧问题"

    other = ConversationSessionStore()
    other.restore("1001", "conv-keep-0002")
    with pytest.raises(ConversationAccessDeniedError):
        other.restore("1002", "conv-keep-0002")
