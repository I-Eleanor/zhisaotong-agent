"""知识库 API 源身份与事件循环响应性回归，不调用真实模型或网络。"""

import asyncio
import threading
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from api.container import AppContainer, get_app_container
from api.routes import knowledge
from tests.conftest import StubKbSync
from tests.test_kb_sync import _make_vs, _settings


@pytest.fixture
def knowledge_app(monkeypatch, tmp_path):
    app = FastAPI()
    app.include_router(knowledge.router, prefix="/api")
    container = AppContainer()
    container._kb_sync = StubKbSync()
    app.dependency_overrides[get_app_container] = lambda: container
    monkeypatch.setattr(knowledge, "_data_dir", lambda: str(tmp_path / "kb"))
    monkeypatch.setattr(knowledge, "resolve_manifest_db_path", lambda: str(tmp_path / "manifest.db"))

    @app.get("/event-loop-check")
    async def event_loop_check():
        return {"ready": True}

    yield app, container
    container.close()


def _upload(client, content, **form):
    return client.post(
        "/api/knowledge/upload", files={"files": ("guide.txt", content, "text/plain")},
        data=form or None,
    )


def test_duplicate_upload_source_matches_built_metadata(knowledge_app, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    app, _container = knowledge_app
    settings = _settings(tmp_path)
    monkeypatch.setattr(knowledge, "resolve_manifest_db_path", lambda: settings["kb_sync"]["manifest_db"])
    with TestClient(app) as client:
        first = _upload(client, b"original document content")
        second = _upload(client, b"different document content")
    assert first.status_code == second.status_code == 200
    item = second.json()["items"][0]
    assert item["document_id"] == item["source_file"] == "guide__2.txt"
    assert item["action"] == "duplicate_name"
    vs = _make_vs(monkeypatch, settings)
    try:
        result = vs.rebuild()
        assert result.published
        rows = vs.generation_store.documents(result.generation)
        assert rows["guide__2.txt"]["source_file"] == item["source_file"]
        docs = vs.search_with_scores("different document", source_files=[item["source_file"]])
        assert docs and all(doc.metadata["source_file"] == item["source_file"] for doc in docs)
    finally:
        vs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["upload", "replace", "rebuild"])
async def test_blocking_io_and_initialization_leave_event_loop_responsive(
    knowledge_app, monkeypatch, tmp_path, operation,
):
    app, container = knowledge_app
    entered, release = threading.Event(), threading.Event()
    timed_out = []
    event_loop_thread = threading.get_ident()
    io_threads = []
    loop = asyncio.get_running_loop()
    entered_async = asyncio.Event()

    def block():
        io_threads.append(threading.get_ident())
        entered.set()
        loop.call_soon_threadsafe(entered_async.set)
        if not release.wait(3):
            timed_out.append(True)

    if operation in {"upload", "replace"}:
        original_plan = knowledge._plan_upload

        def slow_plan(*args, **kwargs):
            block()
            return original_plan(*args, **kwargs)

        monkeypatch.setattr(knowledge, "_plan_upload", slow_plan)
        if operation == "replace":
            path = tmp_path / "kb" / "guide.txt"
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"original content")
    else:
        class SlowContainer(AppContainer):
            @property
            def vector_store(self):
                block()
                return SimpleNamespace(
                    rebuild=lambda: SimpleNamespace(
                        status="no_changes", generation=1, build_id="offline-build", chunk_count=2,
                    ),
                )

        app.dependency_overrides[get_app_container] = lambda: SlowContainer()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://offline-test") as client:
        async def request():
            if operation == "rebuild":
                return await client.post("/api/knowledge/rebuild")
            url = "/api/knowledge/upload" if operation == "upload" else "/api/knowledge/documents/guide.txt"
            method = client.post if operation == "upload" else client.put
            return await method(url, files={"files": ("guide.txt", b"new content", "text/plain")})

        pending = asyncio.create_task(request())
        try:
            await asyncio.wait_for(entered_async.wait(), timeout=5)
            assert entered.is_set() and not timed_out, "阻塞操作必须在线程池等待，而非卡住事件循环"
            response = await asyncio.wait_for(client.get("/event-loop-check"), timeout=1)
            assert response.status_code == 200 and response.json() == {"ready": True}
            assert not pending.done(), "探针完成时 IO / 初始化仍应受控阻塞"
        finally:
            release.set()
            response = await asyncio.wait_for(pending, timeout=10)
        assert response.status_code == 200
    assert io_threads and all(worker != event_loop_thread for worker in io_threads)
    assert not timed_out


@pytest.mark.parametrize("after_publish", [False, True], ids=["cancel-before-publish", "already-published"])
def test_manual_rebuild_close_keeps_resources_until_response(monkeypatch, tmp_path, after_publish):
    from api.container import ContainerState
    from tests.test_kb_sync import BlockingEmbeddings, _write
    from utils.exceptions import AgentProjectError

    settings = _settings(tmp_path)
    _write(tmp_path, "a.txt", "old baseline source")
    embeddings = BlockingEmbeddings()
    embeddings.gate.set()
    vs = _make_vs(monkeypatch, settings, embeddings)
    assert vs.rebuild().published
    container = AppContainer()
    container._vector_store = vs
    entered, gate, closed = threading.Event(), threading.Event(), threading.Event()
    original_release, original_close = vs.generation_store.release_build, vs.close
    outcomes = []

    def close_vector():
        original_close()
        closed.set()

    monkeypatch.setattr(vs, "close", close_vector)
    if after_publish:
        def release_after_gate(build_id):
            entered.set()
            assert gate.wait(15)
            return original_release(build_id)

        monkeypatch.setattr(vs.generation_store, "release_build", release_after_gate)
    else:
        embeddings.started.clear()
        embeddings.gate.clear()
        entered, gate = embeddings.started, embeddings.gate
    _write(tmp_path, "a.txt", "new candidate source for manual rebuild")

    def run_rebuild():
        try:
            outcomes.append(knowledge._rebuild(container))
        except AgentProjectError as exc:
            outcomes.append(exc)

    worker = threading.Thread(target=run_rebuild)
    worker.start()
    try:
        assert entered.wait(15)
        container.close()
        assert container.state is ContainerState.CLOSING and not closed.is_set()
        gate.set()
        worker.join(timeout=15)
        assert not worker.is_alive() and closed.wait(5)
        assert container.closed and len(outcomes) == 1
        if after_publish:
            assert outcomes[0].success and outcomes[0].generation == 2
        else:
            assert isinstance(outcomes[0], AgentProjectError)
        from rag.kb_generation import GenerationStore

        store = GenerationStore(settings["kb_sync"]["generation_db"])
        try:
            assert store.get_active()[0] == (2 if after_publish else 1)
        finally:
            store.close()
    finally:
        gate.set()
        worker.join(timeout=15)
        if not closed.is_set():
            original_close()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("field", [
    "manual_timeout_seconds", "shutdown_timeout_seconds", "debounce_seconds",
    "retry_backoff_seconds", "retry_interval_seconds", "build_lock_stale_seconds",
    "poll.interval_seconds", "poll.settle_seconds", "poll.max_interval_seconds",
])
def test_nonfinite_sync_times_rejected(monkeypatch, field, value):
    from utils import config_validator

    raw = {"poll": {"enabled": True}}
    if field.startswith("poll."):
        raw["poll"][field.split(".", 1)[1]] = value
    else:
        raw[field] = value
    monkeypatch.setattr(config_validator, "chroma_conf", {"kb_sync": raw})
    fields = {name for name, _error in config_validator.validate_kb_sync_config()}
    assert f"kb_sync.{field}" in fields


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_model_timeout_rejected(monkeypatch, value):
    from utils import config_validator

    settings = dict(config_validator.rag_conf)
    settings["llm_timeout_seconds"] = value
    monkeypatch.setattr(config_validator, "rag_conf", settings)
    assert "llm_timeout_seconds" in {name for name, _ in config_validator.validate_model_config()}
