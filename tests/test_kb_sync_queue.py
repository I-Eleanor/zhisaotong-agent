"""同步失败、源变更及关闭交错的确定性回归；真实临时 Chroma / SQLite。"""

import threading
import time
from types import SimpleNamespace

import pytest

from api.container import AppContainer, ContainerState
from rag.kb_sync import JOB_FAILED, JOB_SUCCEEDED, KbSyncService, directory_signature
from tests.test_kb_sync import (
    BlockingEmbeddings,
    FailingEmbeddings,
    _make_vs,
    _settings,
    _write,
)
from utils.exceptions import ContainerStateError


def _clock(monkeypatch):
    import rag.kb_sync as sync_module

    current = [1000.0]
    monkeypatch.setattr(sync_module, "time", SimpleNamespace(
        time=lambda: current[0], monotonic=time.monotonic,
    ))
    return current


def _latest(service):
    with service._lock:
        return service._pending or service._running or service._finished[-1]


def _done(service, ticket):
    job = service._find_job(ticket["job_id"])
    assert job is not None and job.done.wait(20), "同步作业必须有界结束"
    return service.get_job(job.job_id)


def _poll_change(service):
    service._poll_tick()
    service._poll_tick()
    return _latest(service).to_dict()


def test_poll_failure_retries_unchanged_source_after_backoff(monkeypatch, tmp_path):
    clock = _clock(monkeypatch)
    settings = _settings(tmp_path, poll={"enabled": True})
    _write(tmp_path, "a.txt", "baseline content")
    embeddings = FailingEmbeddings()
    vs = _make_vs(monkeypatch, settings, embeddings)
    service = KbSyncService(lambda: vs, settings)
    try:
        assert _done(service, service.request_sync())["status"] == JOB_SUCCEEDED
        baseline = service._last_signature
        _write(tmp_path, "a.txt", "changed content must be retried")
        embeddings.fail = True
        failed = _done(service, _poll_change(service))
        assert failed["status"] == JOB_FAILED
        assert service._last_signature == baseline
        assert service._poll_failures == 1 and not service._poll_paused
        assert service._poll_retry_at > clock[0]

        embeddings.fail = False
        clock[0] = service._poll_retry_at - 1
        for _ in range(5):
            service._poll_tick()
        assert _latest(service).job_id == failed["job_id"], "退避期间不得忙转重建"
        clock[0] = service._poll_retry_at
        service._poll_tick()
        retried = _done(service, _latest(service).to_dict())
        assert retried["job_id"] != failed["job_id"]
        assert retried["status"] == JOB_SUCCEEDED
        assert service._poll_failures == 0 and not service._retry_needed
        assert any("must be retried" in doc.page_content for doc in vs.search_with_scores("content"))
    finally:
        service.stop()
        vs.close()


def test_poll_read_failure_carry_retries_after_permission_recovers(monkeypatch, tmp_path):
    import rag.kb_manifest as manifest_module

    clock = _clock(monkeypatch)
    settings = _settings(tmp_path, poll={"enabled": True})
    source = _write(tmp_path, "a.txt", "V1 source content")
    vs = _make_vs(monkeypatch, settings)
    service = KbSyncService(lambda: vs, settings)
    original_read = manifest_module.read_stable_snapshot
    blocked = [False]

    def read(path, **kwargs):
        if blocked[0] and str(path) == str(source):
            raise PermissionError("temporary read failure")
        return original_read(path, **kwargs)

    monkeypatch.setattr(manifest_module, "read_stable_snapshot", read)
    try:
        assert _done(service, service.request_sync())["status"] == JOB_SUCCEEDED
        _write(tmp_path, "a.txt", "V2 source content")
        blocked[0] = True
        failed = _done(service, _poll_change(service))
        assert failed["status"] == JOB_FAILED and failed["error"] == "source_read_failed"
        assert any("V1" in doc.page_content for doc in vs.search_with_scores("source"))
        blocked[0] = False
        clock[0] = service._poll_retry_at + 1
        service._poll_tick()
        retried = _done(service, _latest(service).to_dict())
        assert retried["status"] == JOB_SUCCEEDED
        assert any("V2" in doc.page_content for doc in vs.search_with_scores("source"))
    finally:
        service.stop()
        vs.close()


def test_poll_failure_budget_pauses_and_manual_success_recovers(monkeypatch, tmp_path):
    clock = _clock(monkeypatch)
    settings = _settings(tmp_path, poll={"enabled": True, "max_consecutive_failures": 2})
    _write(tmp_path, "a.txt", "baseline content")
    embeddings = FailingEmbeddings()
    vs = _make_vs(monkeypatch, settings, embeddings)
    service = KbSyncService(lambda: vs, settings)
    try:
        assert _done(service, service.request_sync())["status"] == JOB_SUCCEEDED
        _write(tmp_path, "a.txt", "pending changed content")
        embeddings.fail = True
        assert _done(service, _poll_change(service))["status"] == JOB_FAILED
        clock[0] = service._poll_retry_at
        service._poll_tick()
        last = _done(service, _latest(service).to_dict())
        assert last["status"] == JOB_FAILED
        assert service._poll_failures == 2 and service._poll_paused
        clock[0] += 10000
        for _ in range(5):
            service._poll_tick()
        assert _latest(service).job_id == last["job_id"]
        embeddings.fail = False
        assert _done(service, service.request_sync("manual"))["status"] == JOB_SUCCEEDED
        assert not service._poll_paused and service._poll_failures == 0
        _write(tmp_path, "a.txt", "another change after manual recovery")
        assert _done(service, _poll_change(service))["status"] == JOB_SUCCEEDED
    finally:
        service.stop()
        vs.close()


def test_poll_settle_window_restarts_for_each_new_signature(monkeypatch, tmp_path):
    clock = _clock(monkeypatch)
    settings = _settings(tmp_path, poll={"enabled": True, "settle_seconds": 5})
    source = _write(tmp_path, "a.txt", "V0")
    service = KbSyncService(lambda: pytest.fail("settling must not load resources"), settings)
    service._poll_tick()
    _write(tmp_path, "a.txt", "V1 first change")
    service._poll_tick()
    first = service._settle_since
    clock[0] += 4
    source.write_text("V2 later signature needs a full window", encoding="utf-8")
    service._poll_tick()
    assert service._settle_since == clock[0] and service._settle_since != first
    clock[0] += 2
    service._poll_tick()
    assert service._pending is None and service._running is None and not service._finished
    service.stop()


def test_publish_then_source_change_is_not_acknowledged_as_synced(monkeypatch, tmp_path):
    _clock(monkeypatch)
    settings = _settings(tmp_path, poll={"enabled": True})
    _write(tmp_path, "a.txt", "V0 baseline content")
    vs = _make_vs(monkeypatch, settings)
    service = KbSyncService(lambda: vs, settings)
    published, finish = threading.Event(), threading.Event()
    try:
        assert _done(service, service.request_sync())["status"] == JOB_SUCCEEDED
        old_signature = service._last_signature
        original_release = vs.generation_store.release_build
        calls = []

        def release_after_gate(build_id):
            calls.append(build_id)
            if len(calls) == 1:
                published.set()
                assert finish.wait(15)
            return original_release(build_id)

        monkeypatch.setattr(vs.generation_store, "release_build", release_after_gate)
        _write(tmp_path, "a.txt", "V1 published content")
        ticket = _poll_change(service)
        assert published.wait(15)
        _write(tmp_path, "a.txt", "V2 later source content must not disappear")
        latest_signature = directory_signature(service.data_dir, service.allowed_types)
        finish.set()
        assert _done(service, ticket)["status"] == JOB_SUCCEEDED
        assert service._last_signature == old_signature
        assert service._last_signature != latest_signature and service._retry_needed
        service._poll_tick()
        followup = _done(service, _latest(service).to_dict())
        assert followup["job_id"] != ticket["job_id"] and followup["status"] == JOB_SUCCEEDED
        assert service._last_signature == latest_signature
        assert any("V2 later" in doc.page_content for doc in vs.search_with_scores("content"))
        before = len(calls)
        for _ in range(10):
            service._poll_tick()
        assert len(calls) == before, "成功对账后相同源不得重复排队"
    finally:
        finish.set()
        service.stop()
        vs.close()


def test_stop_waiting_on_committed_publication_reports_success(monkeypatch, tmp_path):
    settings = _settings(tmp_path, sync={"shutdown_timeout_seconds": 0.01})
    _write(tmp_path, "a.txt", "V0 baseline source")
    vs = _make_vs(monkeypatch, settings)
    service = KbSyncService(lambda: vs, settings)
    container = AppContainer()
    container._vector_store, container._kb_sync = vs, service
    committed, release, stopping, closed = (threading.Event() for _ in range(4))
    original_activate = vs.generation_store.activate_generation
    original_close = vs.close
    original_cancel = service._cancel_event.set

    def activate_after_commit(**kwargs):
        activated = original_activate(**kwargs)
        committed.set()
        assert release.wait(15)
        return activated

    def cancel():
        stopping.set()
        original_cancel()

    def close_vector():
        original_close()
        closed.set()

    closer = threading.Thread(target=container.close)
    try:
        assert _done(service, service.request_sync())["status"] == JOB_SUCCEEDED
        monkeypatch.setattr(vs.generation_store, "activate_generation", activate_after_commit)
        monkeypatch.setattr(vs, "close", close_vector)
        monkeypatch.setattr(service._cancel_event, "set", cancel)
        _write(tmp_path, "a.txt", "V1 committed before cancellation source")
        ticket = service.request_sync()
        assert committed.wait(15)
        closer.start()
        assert stopping.wait(5)
        closer.join(timeout=2)
        assert not closer.is_alive(), "发布锁内阻塞不能让停止调用方无界等待"
        assert container.state is ContainerState.CLOSING
        assert vs.generation_store.get_active()[0] == 2 and not closed.is_set()
        release.set()
        result = _done(service, ticket)
        assert result["status"] == JOB_SUCCEEDED and result["active_after"] == 2
        assert not result["error"] and closed.wait(5)
    finally:
        release.set()
        if closer.ident is not None:
            closer.join(timeout=15)
        service.stop(timeout=10)
        if not closed.is_set():
            original_close()


def test_poll_new_source_during_build_queues_one_followup(monkeypatch, tmp_path):
    _clock(monkeypatch)
    settings = _settings(tmp_path, poll={"enabled": True})
    _write(tmp_path, "a.txt", "V0 old source")
    embeddings = BlockingEmbeddings()
    embeddings.gate.set()
    vs = _make_vs(monkeypatch, settings, embeddings)
    service = KbSyncService(lambda: vs, settings)
    try:
        assert _done(service, service.request_sync())["status"] == JOB_SUCCEEDED
        embeddings.started.clear()
        embeddings.gate.clear()
        _write(tmp_path, "a.txt", "V1 source during slow embedding")
        first = _poll_change(service)
        assert embeddings.started.wait(15)
        for _ in range(5):
            service._poll_tick()
        assert service._pending is None, "相同在途快照不能重复占队列"
        _write(tmp_path, "a.txt", "V2 latest source requires followup")
        service._poll_tick()
        service._poll_tick()
        with service._lock:
            followup = service._pending
        assert followup is not None and followup.job_id != first["job_id"]
        _write(tmp_path, "a.txt", "V3 final source replaces queued snapshot")
        for _ in range(10):
            service._poll_tick()
        with service._lock:
            assert service._pending is followup, "后续快照只更新唯一待执行位"
        embeddings.gate.set()
        assert _done(service, first)["status"] == JOB_FAILED, "过期源快照不能发布"
        assert _done(service, followup.to_dict())["status"] == JOB_SUCCEEDED
        assert any("V3 final" in doc.page_content for doc in vs.search_with_scores("source"))
        before = len(service._finished)
        for _ in range(10):
            service._poll_tick()
        assert len(service._finished) == before and service._pending is None
    finally:
        embeddings.gate.set()
        service.stop()
        vs.close()


def test_first_poll_is_lazy_but_restart_keeps_unsynced_change(monkeypatch, tmp_path):
    settings = _settings(tmp_path, poll={"enabled": True})
    _write(tmp_path, "a.txt", "V0 baseline source")
    first = KbSyncService(lambda: pytest.fail("first baseline must stay lazy"), settings)
    first._poll_tick()
    confirmed = first._last_signature
    assert first._pending is None and first._running is None
    _write(tmp_path, "a.txt", "V1 pending source before restart")
    first._poll_tick()
    ticket = first.request_sync("poll", debounce=3600)
    first.stop()
    assert first.get_job(ticket["job_id"])["status"] == JOB_FAILED
    assert first._load_signature() == confirmed

    vs = _make_vs(monkeypatch, settings)
    second = KbSyncService(lambda: vs, settings)
    try:
        result = _done(second, _poll_change(second))
        assert result["status"] == JOB_SUCCEEDED
        assert any("V1 pending" in doc.page_content for doc in vs.search_with_scores("source"))
    finally:
        second.stop()
        vs.close()


def test_cli_timeout_defers_vector_store_close_until_worker_finishes(monkeypatch, tmp_path):
    import rag.kb_sync as sync_module
    import rag.vector_store as vector_module

    settings = _settings(tmp_path, sync={
        "manual_timeout_seconds": 1, "shutdown_timeout_seconds": 0.01,
    })
    _write(tmp_path, "a.txt", "source for CLI controlled timeout")
    embeddings = BlockingEmbeddings()
    vs = _make_vs(monkeypatch, settings, embeddings)
    closed = threading.Event()
    original_close = vs.close

    def close_vector():
        original_close()
        closed.set()

    monkeypatch.setattr(vs, "close", close_vector)
    monkeypatch.setattr(vector_module, "VectorStoreService", lambda: vs)
    monkeypatch.setattr(sync_module, "chroma_conf", settings)
    codes = []
    runner = threading.Thread(target=lambda: codes.append(sync_module.main(["--sync", "--json"])))
    runner.start()
    try:
        assert embeddings.started.wait(15)
        runner.join(timeout=5)
        assert not runner.is_alive() and codes == [1]
        assert not closed.is_set(), "CLI 超时返回时不能关闭在途构建使用的SQLite"
        assert vs.generation_store.get_active() is None
        embeddings.gate.set()
        assert closed.wait(15)
        from rag.kb_generation import GenerationStore

        store = GenerationStore(settings["kb_sync"]["generation_db"])
        try:
            assert store.get_active() is None, "CLI 取消返回后不能发布新代"
        finally:
            store.close()
    finally:
        embeddings.gate.set()
        runner.join(timeout=15)
        if not closed.is_set():
            original_close()


def test_stop_pending_job_is_terminal_and_wakes_waiters(tmp_path):
    settings = _settings(tmp_path)
    service = KbSyncService(lambda: pytest.fail("pending job must not load resources"), settings)
    ticket = service.request_sync("upload", debounce=3600)
    job = service._find_job(ticket["job_id"])
    assert service.stop(timeout=2)
    assert job.done.is_set()
    result = service.wait_job(job.job_id, timeout=0)
    assert result["status"] == JOB_FAILED
    assert result["phase"] == "cancelled" and result["error"] == "cancelled"
    assert result["finished_at"] and service._pending is None
    assert not service._worker.is_alive()


@pytest.mark.parametrize("after_publish", [False, True], ids=["cancel-before-publish", "already-published"])
def test_container_close_defers_resources_until_worker_finally(monkeypatch, tmp_path, after_publish):
    settings = _settings(tmp_path, sync={"shutdown_timeout_seconds": 0.01})
    _write(tmp_path, "a.txt", "V0 old indexed content")
    embeddings = BlockingEmbeddings()
    embeddings.gate.set()
    vs = _make_vs(monkeypatch, settings, embeddings)
    service = KbSyncService(lambda: vs, settings)
    container = AppContainer()
    container._vector_store = vs
    container._kb_sync = service
    entered, gate, closed = threading.Event(), threading.Event(), threading.Event()
    original_close = vs.close
    original_release = vs.generation_store.release_build

    def close_vector():
        original_close()
        closed.set()

    monkeypatch.setattr(vs, "close", close_vector)
    try:
        assert _done(service, service.request_sync())["status"] == JOB_SUCCEEDED
        _write(tmp_path, "a.txt", "V1 new candidate indexed content")
        if after_publish:
            def release_after_gate(build_id):
                entered.set()
                assert gate.wait(15)
                return original_release(build_id)

            monkeypatch.setattr(vs.generation_store, "release_build", release_after_gate)
        else:
            embeddings.started.clear()
            embeddings.gate.clear()
            entered = embeddings.started
            gate = embeddings.gate
        ticket = service.request_sync()
        assert entered.wait(15)
        assert vs.generation_store.get_active()[0] == (2 if after_publish else 1)
        start = time.monotonic()
        container.close()
        assert time.monotonic() - start < 2, "关闭不得无限 join 在途模型调用"
        assert not closed.is_set() and container.state is ContainerState.CLOSING
        assert vs.generation_store.get_active()[0] == (2 if after_publish else 1)
        with pytest.raises(ContainerStateError):
            _ = container.vector_store
        container.close()
        gate.set()
        result = _done(service, ticket)
        assert closed.wait(15), "工作线程收尾后必须释放底层资源"
        with container._close_done:
            assert container._close_done.wait_for(lambda: container.closed, timeout=5)
        service._worker.join(timeout=5)
        assert container.closed and not service._worker.is_alive()
        assert result["status"] == (JOB_SUCCEEDED if after_publish else JOB_FAILED)
        if after_publish:
            assert result["active_after"] == 2 and not result["error"]
        from rag.kb_generation import GenerationStore

        store = GenerationStore(settings["kb_sync"]["generation_db"])
        try:
            assert store.get_active()[0] == (2 if after_publish else 1)
        finally:
            store.close()
    finally:
        gate.set()
        embeddings.gate.set()
        service.stop(timeout=10)
        if not closed.is_set():
            original_close()
