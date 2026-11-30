"""工单归属、旧库迁移与一致性回归测试（03）。

覆盖：
- 旧库（v1 表结构，无 diagnosis_id 等列）启动迁移不再报 no such column，
  旧数据保留，迁移可重复执行；
- 幂等键按 (user_id, conversation_id, client_message_id) 隔离，重试不重复建单，
  重放不下发 access_key；
- /api/handoff 先校验诊断归属（user / conversation / version）；
- 工单摘要由服务端诊断快照生成，客户端 evidence_summary 不被采信；
- 建单与诊断关联语义一致：关联失败回滚工单并返回错误，不谎报已转人工。
"""
import json
import sqlite3

import pytest

from agent.diagnostic.state_store import (
    STATUS_HANDED_OFF,
    STATUS_WAITING_USER,
    DiagnosisStoreError,
)

# 旧版（v1）工单表：没有 diagnosis_* / client_message_id / user_id / live_messages
_LEGACY_SCHEMA = """
CREATE TABLE handoff_tickets (
    ticket_id            TEXT PRIMARY KEY,
    access_key_hash      TEXT NOT NULL,
    conversation_id      TEXT NOT NULL,
    user_question        TEXT NOT NULL,
    recent_conversations TEXT NOT NULL DEFAULT '',
    conversation_summary TEXT NOT NULL DEFAULT '',
    retrieval_sources    TEXT NOT NULL DEFAULT '',
    diagnostic_result    TEXT NOT NULL DEFAULT '',
    handoff_reason       TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL DEFAULT 'pending',
    human_reply          TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
"""


def _columns(db_path) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {row[1] for row in conn.execute("PRAGMA table_info(handoff_tickets)")}
    finally:
        conn.close()


def _count_tickets(db_path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM handoff_tickets").fetchone()[0])
    finally:
        conn.close()


def _ticket_row(db_path, ticket_id) -> dict:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM handoff_tickets WHERE ticket_id = ?", (ticket_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


# ===================================================================== 旧库迁移


def test_legacy_db_migration_creates_columns_after_alter(tmp_path):
    """旧库无 diagnosis_id 时，索引必须在补列之后创建（历史故障回归）。"""
    from api.handoff_store import HandoffStore

    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(_LEGACY_SCHEMA)
    conn.execute(
        """
        INSERT INTO handoff_tickets (
            ticket_id, access_key_hash, conversation_id, user_question,
            status, created_at, updated_at
        ) VALUES ('legacy-1', 'hash', 'conv-old', '旧工单问题', 'resolved',
                  '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')
        """
    )
    conn.commit()
    conn.close()

    store = HandoffStore(str(db_path))  # 不得抛 no such column

    cols = _columns(db_path)
    assert {"diagnosis_id", "diagnosis_version", "diagnosis_context",
            "client_message_id", "user_id", "live_messages", "human_replies"} <= cols

    legacy = store.get("legacy-1")
    assert legacy is not None
    assert legacy["user_question"] == "旧工单问题"
    assert legacy["status"] == "resolved"
    assert legacy["diagnosis_context"] == {}

    # 迁移后新工单可正常创建（含新列）
    ticket, key = store.create(
        user_question="新问题", user_id="1001", conversation_id="conv-new",
        diagnosis_id="diag-x", diagnosis_version=2, client_message_id="m1",
    )
    assert ticket["diagnosis_id"] == "diag-x"
    assert len(key) == 43


def test_migration_is_repeatable_and_keeps_data(tmp_path):
    from api.handoff_store import HandoffStore

    db_path = tmp_path / "repeat.db"
    first = HandoffStore(str(db_path))
    ticket, _ = first.create(user_question="q1", user_id="1001", conversation_id="c1")

    # 连续初始化多次：不报错、不重复建表、不改写既有行
    for _ in range(3):
        HandoffStore(str(db_path))

    again = HandoffStore(str(db_path))
    got = again.get(ticket["ticket_id"])
    assert got is not None and got["user_question"] == "q1"
    assert _count_tickets(db_path) == 1

    indexes = {
        row[0] for row in sqlite3.connect(db_path).execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        )
    }
    assert "idx_handoff_tickets_scope_idem" in indexes


def test_idempotency_scope_isolated_by_user_and_conversation(tmp_path):
    """同一 client_message_id 在不同用户 / 不同会话下互不影响。"""
    from api.handoff_store import HandoffStore

    store = HandoffStore(str(tmp_path / "scope.db"))
    first, key1 = store.create(
        user_question="q", user_id="1001", conversation_id="c1", client_message_id="m1",
    )
    replay, key2 = store.create(
        user_question="q", user_id="1001", conversation_id="c1", client_message_id="m1",
    )
    assert replay["ticket_id"] == first["ticket_id"]
    assert key2 == "" and key1  # 重试不下发新凭证

    other_conversation, _ = store.create(
        user_question="q", user_id="1001", conversation_id="c2", client_message_id="m1",
    )
    other_user, _ = store.create(
        user_question="q", user_id="1002", conversation_id="c1", client_message_id="m1",
    )
    assert other_conversation["ticket_id"] != first["ticket_id"]
    assert other_user["ticket_id"] != first["ticket_id"]
    assert _count_tickets(tmp_path / "scope.db") == 3


# ===================================================================== API 夹具


@pytest.fixture
def handoff_db(tmp_path, monkeypatch):
    db_path = tmp_path / "tickets.db"
    monkeypatch.setenv("HANDOFF_DB_PATH", str(db_path))
    monkeypatch.setenv("ADMIN_TOKEN", "adm-secret-123")
    return db_path


@pytest.fixture
def tickets_client(api_client, handoff_db):
    return api_client


def _make_diagnosis(api_client, user_id="1001", conversation_id="conv-d1",
                    query="机器不出水"):
    """创建一条 waiting_user 诊断，写入服务端快照（槽位/证据/缺口/待答问题）。"""
    store = api_client.app.state.container.diagnosis_store
    record, _ = store.create(user_id, conversation_id, query)
    state = {
        "query": query,
        "slots": {
            "model": "X20",
            "error_code": "E03",
            "checks_done": ["清空尘盒"],
        },
        "evidence": [
            {
                "evidence_id": "ev-1", "kind": "device", "source": "设备运行状态",
                "snippet": "滤网堵塞，吸力下降", "available": True,
                "observed_at": "2026-11-22T00:00:00+00:00", "error_code": "",
                "locator": "internal/secret/path.csv",
            },
            {
                "evidence_id": "ev-2", "kind": "gap", "source": "设备日志",
                "snippet": "日志查询失败", "available": False,
                "observed_at": "2026-11-22T00:00:01+00:00",
                "error_code": "TOOL_UNAVAILABLE",
            },
        ],
        "completed_steps": [
            {"step": {"description": "查询设备运行状态"}, "result": {"success": True}},
        ],
        "pending_question": {
            "question_id": "q1", "slots": ["error_code"], "question": "错误码是多少？",
        },
    }
    return store.save(
        record["diagnosis_id"], int(record["version"]), STATUS_WAITING_USER,
        state=state, report="# 诊断报告\n疑似滤网堵塞",
    )


def _handoff_body(record, **overrides):
    body = {
        "user_question": "帮我转人工",
        "user_id": record["user_id"],
        "conversation_id": record["conversation_id"],
        "diagnosis_id": record["diagnosis_id"],
        "diagnosis_version": record["version"],
        "client_message_id": "msg-1",
    }
    body.update(overrides)
    return body


# ===================================================================== 归属校验


def test_handoff_rejects_other_users_diagnosis(tickets_client, handoff_db):
    record = _make_diagnosis(tickets_client, user_id="1001")
    resp = tickets_client.post(
        "/api/handoff", json=_handoff_body(record, user_id="1002"),
    )
    assert resp.status_code == 404
    assert resp.json()["error_code"] == "DIAGNOSIS_NOT_FOUND"
    assert _count_tickets(handoff_db) == 0, "归属校验失败不得建单"


def test_handoff_rejects_foreign_conversation(tickets_client, handoff_db):
    record = _make_diagnosis(tickets_client, conversation_id="conv-d1")
    resp = tickets_client.post(
        "/api/handoff", json=_handoff_body(record, conversation_id="conv-other"),
    )
    assert resp.status_code == 404
    assert resp.json()["error_code"] == "DIAGNOSIS_NOT_FOUND"
    assert _count_tickets(handoff_db) == 0


def test_handoff_rejects_stale_version(tickets_client, handoff_db):
    record = _make_diagnosis(tickets_client)
    resp = tickets_client.post(
        "/api/handoff", json=_handoff_body(record, diagnosis_version=record["version"] - 1),
    )
    assert resp.status_code == 409
    payload = resp.json()
    assert payload["error_code"] == "DIAGNOSIS_VERSION_CONFLICT"
    assert payload["current_version"] == record["version"]
    assert _count_tickets(handoff_db) == 0


# ===================================================================== 服务端摘要


def test_handoff_builds_summary_from_server_snapshot(tickets_client, handoff_db):
    record = _make_diagnosis(tickets_client)
    resp = tickets_client.post("/api/handoff", json=_handoff_body(
        record,
        # 客户端自报摘要（含伪造结论），服务端必须忽略
        evidence_summary={
            "summary_source": "client",
            "confirmed_facts": ["用户已自行更换主板"],
            "checks_done": ["更换主板"],
        },
        diagnostic_result="客户端伪造的诊断结论",
    ))
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert created["diagnosis_id"] == record["diagnosis_id"]
    assert created["diagnosis_linked"] is True
    assert len(created["access_key"]) == 43

    row = _ticket_row(handoff_db, created["ticket_id"])
    assert row["user_id"] == "1001"
    assert row["diagnosis_version"] == record["version"]
    summary = json.loads(row["diagnosis_context"])["evidence_summary"]
    dumped = json.dumps(summary, ensure_ascii=False)
    assert "更换主板" not in dumped, "客户端证据摘要不得进入工单"
    assert summary["summary_source"] == "server_diagnosis_snapshot"
    assert any("X20" in fact for fact in summary["confirmed_facts"])
    assert any(item["evidence_id"] == "ev-1" for item in summary["references"])
    assert any(gap.get("error_code") == "TOOL_UNAVAILABLE" for gap in summary["gaps"])
    assert "internal/secret" not in dumped, "摘要不得携带内部路径"
    assert "客户端伪造" not in (row["diagnostic_result"] or "")

    diag = tickets_client.app.state.container.diagnosis_store.get(
        record["diagnosis_id"], user_id="1001"
    )
    assert diag["status"] == STATUS_HANDED_OFF
    assert diag["ticket_id"] == created["ticket_id"]


# ===================================================================== 幂等与一致性


def test_idempotent_retry_does_not_duplicate_or_leak_key(tickets_client, handoff_db):
    record = _make_diagnosis(tickets_client)
    first = tickets_client.post("/api/handoff", json=_handoff_body(record))
    assert first.status_code == 201
    created = first.json()

    second = tickets_client.post("/api/handoff", json=_handoff_body(record))
    assert second.status_code == 200
    replay = second.json()
    assert replay["ticket_id"] == created["ticket_id"]
    assert replay.get("idempotent_replay") is True
    assert replay["diagnosis_linked"] is True
    assert "access_key" not in replay, "重放不得再次下发凭证"
    assert _count_tickets(handoff_db) == 1


def test_link_failure_rolls_back_ticket(tickets_client, handoff_db, monkeypatch):
    record = _make_diagnosis(tickets_client)
    store = tickets_client.app.state.container.diagnosis_store

    def _boom(*args, **kwargs):
        raise DiagnosisStoreError("模拟关联失败")

    monkeypatch.setattr(store, "attach_ticket", _boom)
    resp = tickets_client.post("/api/handoff", json=_handoff_body(record))

    assert resp.status_code == 503
    assert resp.json()["error_code"] == "SERVICE_UNAVAILABLE"
    assert "access_key" not in resp.json()
    assert _count_tickets(handoff_db) == 0, "关联失败必须回滚工单，不留半成品"
    diag = store.get(record["diagnosis_id"], user_id="1001")
    assert diag["status"] == STATUS_WAITING_USER, "关联失败不得标记已转人工"
    assert not (diag["ticket_id"] or "").strip()


def test_already_handed_off_diagnosis_reuses_bound_ticket(tickets_client, handoff_db):
    """SSE 自动建单后再点转人工：返回已有工单，不重复建单、不下发新凭证。"""
    record = _make_diagnosis(tickets_client)
    diag_store = tickets_client.app.state.container.diagnosis_store
    from api.handoff_store import HandoffStore

    store = HandoffStore(str(handoff_db))
    ticket, _ = store.create(
        user_question="自动建单", user_id="1001",
        conversation_id=record["conversation_id"],
    )
    diag_store.attach_ticket(
        record["diagnosis_id"], "1001", ticket["ticket_id"], int(record["version"]),
    )

    resp = tickets_client.post("/api/handoff", json={
        "user_question": "再转一次人工",
        "user_id": "1001",
        "conversation_id": record["conversation_id"],
        "diagnosis_id": record["diagnosis_id"],
        "client_message_id": "another-key",
    })
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ticket_id"] == ticket["ticket_id"]
    assert payload["idempotent_replay"] is True
    assert payload["diagnosis_linked"] is True
    assert "access_key" not in payload
    assert _count_tickets(handoff_db) == 1
