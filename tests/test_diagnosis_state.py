"""诊断状态存储单元测试：版本 CAS / 归属 / 幂等 / 终态 / 重启恢复。"""
import pytest

from agent.diagnostic.state_store import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_HANDED_OFF,
    STATUS_WAITING_USER,
    DiagnosisBusyError,
    DiagnosisIdempotencyConflictError,
    DiagnosisIdempotentReplay,
    DiagnosisNotFoundError,
    DiagnosisStore,
    DiagnosisTerminalError,
    DiagnosisVersionConflictError,
)


@pytest.fixture
def store(tmp_path):
    return DiagnosisStore(db_path=tmp_path / "diag.db")


def test_create_and_get_with_ownership(store):
    record, created = store.create("1001", "conv-1", "不吸尘", client_message_id="m1")
    assert created is True
    assert record["status"] == "created" and record["version"] == 1

    assert store.get(record["diagnosis_id"], user_id="1001") is not None
    # 归属不符与不存在都返回 None（API 统一 404，不泄露存在性）
    assert store.get(record["diagnosis_id"], user_id="1002") is None
    assert store.get(record["diagnosis_id"], conversation_id="other") is None
    assert store.get("diag-not-exist", user_id="1001") is None


def test_create_idempotency_same_conversation(store):
    first, created1 = store.create("1001", "conv-1", "不吸尘", client_message_id="m1")
    second, created2 = store.create("1001", "conv-1", "不吸尘", client_message_id="m1")
    assert created1 is True and created2 is False
    assert second["diagnosis_id"] == first["diagnosis_id"]
    # 幂等作用域是 (user_id, client_message_id)：首轮没有 conversation_id 时，
    # 服务端每次重试都会新建会话，若按会话判定就会重复建诊断，故同键跨会话仍返回首次记录。
    third, created3 = store.create("1001", "conv-2", "不吸尘", client_message_id="m1")
    assert created3 is False and third["diagnosis_id"] == first["diagnosis_id"]
    # 换用户或换幂等键仍是不同诊断
    other_user, created_other = store.create("1002", "conv-3", "不吸尘", client_message_id="m1")
    assert created_other is True and other_user["diagnosis_id"] != first["diagnosis_id"]
    fourth, created4 = store.create("1001", "conv-4", "不吸尘", client_message_id="m2")
    assert created4 is True and fourth["diagnosis_id"] != first["diagnosis_id"]


def test_create_idempotency_key_with_different_query_conflicts(store):
    first, _ = store.create("1001", "conv-1", "不吸尘", client_message_id="m-conflict")
    with pytest.raises(DiagnosisIdempotencyConflictError):
        store.create("1001", "conv-2", "漏水", client_message_id="m-conflict")
    # 冲突不产生新记录，首次结果保持不变
    found = store.get_by_user_create_idempotency("1001", "m-conflict")
    assert found is not None and found["diagnosis_id"] == first["diagnosis_id"]


def test_begin_run_busy_and_version_conflict(store):
    record, _ = store.create("1001", "conv-1", "不吸尘")
    running = store.begin_run(record["diagnosis_id"], "1001", expected_version=1)
    assert running["status"] == "running" and running["version"] == 2

    with pytest.raises(DiagnosisBusyError):
        store.begin_run(record["diagnosis_id"], "1001")

    store.save(record["diagnosis_id"], 2, STATUS_WAITING_USER, state={"pending_question": {"judge": 1}})
    with pytest.raises(DiagnosisVersionConflictError) as exc:
        store.begin_run(record["diagnosis_id"], "1001", expected_version=1)
    assert exc.value.current_version == 3


def test_begin_run_other_user_is_not_found(store):
    record, _ = store.create("1001", "conv-1", "不吸尘")
    with pytest.raises(DiagnosisNotFoundError):
        store.begin_run(record["diagnosis_id"], "1002")


def test_terminal_state_cannot_resume(store):
    record, _ = store.create("1001", "conv-1", "不吸尘")
    store.begin_run(record["diagnosis_id"], "1001")
    store.save(record["diagnosis_id"], 2, STATUS_COMPLETED, report="done")
    with pytest.raises(DiagnosisTerminalError):
        store.begin_run(record["diagnosis_id"], "1001")


def test_resume_idempotent_key_replays(store):
    record, _ = store.create("1001", "conv-1", "不吸尘")
    store.begin_run(record["diagnosis_id"], "1001", client_message_id="m-resume")
    store.save(record["diagnosis_id"], 2, STATUS_WAITING_USER)
    # 第一次恢复占用成功
    second = store.begin_run(record["diagnosis_id"], "1001", client_message_id="m-resume-2")
    assert second["version"] == 4
    store.save(record["diagnosis_id"], second["version"], STATUS_COMPLETED, report="ok")
    assert store.has_action(record["diagnosis_id"], "m-resume-2") is True
    assert store.has_action(record["diagnosis_id"], "m-unknown") is False

    # 同一键再次进入（终态）：begin_run 抛 IdempotentReplay，携带原记录
    with pytest.raises(DiagnosisIdempotentReplay) as exc:
        store.begin_run(
            record["diagnosis_id"], "1001",
            client_message_id="m-resume",
            expected_version=2,
        )
    assert exc.value.record["diagnosis_id"] == record["diagnosis_id"]


def test_cancel_idempotent_and_terminal(store):
    record, _ = store.create("1001", "conv-1", "不吸尘")
    store.begin_run(record["diagnosis_id"], "1001")
    cancelled = store.cancel(record["diagnosis_id"], "1001")
    assert cancelled["status"] == "cancelled"
    # 再次取消幂等返回
    again = store.cancel(record["diagnosis_id"], "1001")
    assert again["status"] == "cancelled"
    with pytest.raises(DiagnosisTerminalError):
        store.begin_run(record["diagnosis_id"], "1001")


def test_mark_handed_off(store):
    record, _ = store.create("1001", "conv-1", "不吸尘")
    store.begin_run(record["diagnosis_id"], "1001")
    store.save(record["diagnosis_id"], 2, STATUS_WAITING_USER)
    updated = store.mark_handed_off(record["diagnosis_id"], "ticket-1")
    assert updated["status"] == STATUS_HANDED_OFF
    assert updated["ticket_id"] == "ticket-1"


def test_recover_interrupted_marks_failed(tmp_path):
    db = tmp_path / "diag.db"
    first = DiagnosisStore(db_path=db)
    record, _ = first.create("1001", "conv-1", "不吸尘")
    first.begin_run(record["diagnosis_id"], "1001")

    # 模拟进程重启：新实例初始化时把残留 running 置 failed
    second = DiagnosisStore(db_path=db)
    recovered = second.get(record["diagnosis_id"], user_id="1001")
    assert recovered["status"] == STATUS_FAILED
    assert recovered["error_code"] == "SERVICE_RESTARTED"
