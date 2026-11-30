"""阶段 3：上传身份、原子落盘、同步队列与可控轮询的离线测试。

全部使用 FakeEmbeddings + 真实临时 Chroma / SQLite；不联网、不加载真实模型，
只验证工程语义（身份稳定、无变化不重建、并发合并、失败保持、轮询触发与停止）。
"""

import os
import threading
import time

import pytest

from rag.kb_documents import (
    DocumentPathError,
    allocate_document_id,
    atomic_write,
    document_path,
    normalize_document_id,
    read_documents,
)
from rag.kb_sync import (
    JOB_FAILED,
    JOB_NO_CHANGES,
    JOB_SUCCEEDED,
    KbSyncService,
    directory_signature,
    load_sync_config,
)
from tests.conftest import FakeEmbeddings
from utils.config_handler import chroma_conf


class CountingEmbeddings(FakeEmbeddings):
    def __init__(self):
        super().__init__()
        self.texts: list[str] = []

    def embed_documents(self, texts):
        self.texts.extend(texts)
        return super().embed_documents(texts)


class BlockingEmbeddings(FakeEmbeddings):
    """受控慢 Embedding：卡在构建阶段，直到测试释放 gate。"""

    def __init__(self):
        super().__init__()
        self.gate = threading.Event()
        self.started = threading.Event()

    def embed_documents(self, texts):
        self.started.set()
        if not self.gate.wait(10):
            raise RuntimeError("gate timeout")
        return super().embed_documents(texts)


class FailingEmbeddings(FakeEmbeddings):
    def __init__(self):
        super().__init__()
        self.fail = False

    def embed_documents(self, texts):
        if self.fail:
            raise RuntimeError("simulated embedding failure")
        return super().embed_documents(texts)


def _settings(tmp_path, **overrides):
    settings = dict(chroma_conf)
    settings.update({
        "data_path": str(tmp_path / "kb"),
        "persist_directory": str(tmp_path / "chroma"),
        "collection_name": "agent",
        "md5_hex_store": str(tmp_path / "md5.text"),
        "allow_knowledge_file_type": ["txt"],
        "chunk_size": 60,
        "chunk_overlap": 0,
        "separators": ["\n", "。", ""],
    })
    sync = dict(chroma_conf.get("kb_sync") or {})
    sync.update({
        "manifest_db": str(tmp_path / "kb_manifest.db"),
        "generation_db": str(tmp_path / "kb_generations.db"),
        "scratch_dir": str(tmp_path),
        "collection_prefix": "agent_gen_",
        "read_retries": 2,
        "retry_interval_seconds": 0.01,
        "max_retained_generations": 8,
        "max_total_chunks": 10000,
        "build_lock_stale_seconds": 60,
        "debounce_seconds": 0.0,
        "retry_budget": 1,
        "retry_backoff_seconds": 0.01,
        "shutdown_timeout_seconds": 10,
        "poll": {
            "enabled": False,
            "interval_seconds": 30,
            "settle_seconds": 0,
            "max_interval_seconds": 60,
            "max_consecutive_failures": 3,
            "max_files": 100,
        },
    })
    sync.update(overrides.pop("sync", {}) or {})
    if "poll" in overrides:
        sync["poll"] = {**sync["poll"], **overrides.pop("poll")}
    settings.update(overrides)
    settings["kb_sync"] = sync
    os.makedirs(settings["data_path"], exist_ok=True)
    return settings


def _make_vs(monkeypatch, settings, embeddings=None):
    import rag.vector_store as vmod

    monkeypatch.setattr(vmod, "chroma_conf", settings)
    from rag.vector_store import VectorStoreService

    return VectorStoreService(
        embedding_function=embeddings or FakeEmbeddings(),
        persist_directory=settings["persist_directory"],
        collection_name=settings["collection_name"],
    )


def _write(tmp_path, name, text):
    path = tmp_path / "kb" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _wait_until(predicate, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


# ------------------------------------------------------------------ 文档身份
def test_normalize_document_id_rejects_escape_and_bad_types():
    allowed = ("txt", "pdf")
    for bad in ("", "   ", "../a.txt", "/abs/a.txt", "C:/a.txt", "a/../b.txt",
                "a//b.txt", "a.exe", "con.txt", "a /b.txt"):
        with pytest.raises(DocumentPathError):
            normalize_document_id(bad, allowed)
    assert normalize_document_id("手册/滤网 保养.txt", allowed) == "手册/滤网 保养.txt"


def test_document_path_blocks_symlink_escape(tmp_path):
    root = tmp_path / "kb"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.txt").write_text("x", encoding="utf-8")
    link = root / "link.txt"
    try:
        os.symlink(outside / "x.txt", link)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不支持创建符号链接")
    with pytest.raises(DocumentPathError):
        document_path(str(root), "link.txt")


def test_allocate_document_id_never_overwrites(tmp_path):
    root = tmp_path / "kb"
    root.mkdir()
    (root / "a.txt").write_text("v1", encoding="utf-8")
    assert allocate_document_id(str(root), "a.txt", ("txt",)) == "a__2.txt"
    (root / "a__2.txt").write_text("v2", encoding="utf-8")
    assert allocate_document_id(str(root), "a.txt", ("txt",)) == "a__3.txt"


def test_atomic_write_failure_keeps_original_and_cleans_temp(tmp_path, monkeypatch):
    import rag.kb_documents as docs

    root = tmp_path / "kb"
    root.mkdir()
    target = root / "a.txt"
    target.write_text("旧内容", encoding="utf-8")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(docs.os, "replace", boom)
    with pytest.raises(OSError):
        atomic_write(str(root), "a.txt", b"new content")

    assert target.read_text(encoding="utf-8") == "旧内容", "失败不得破坏原文件"
    assert not [p for p in root.iterdir() if p.name.startswith(".kb-upload-")], "临时文件要清理"


def test_read_documents_missing_manifest_is_empty(tmp_path):
    assert read_documents(str(tmp_path / "nope.db")) == []
    assert not (tmp_path / "nope.db").exists(), "只读查询不得创建数据库"


# ------------------------------------------------------------------ 同步队列
def test_sync_publishes_once_and_skips_unchanged(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "滤网每三个月更换一次。\n")
    settings = _settings(tmp_path)
    embeddings = CountingEmbeddings()
    vs = _make_vs(monkeypatch, settings, embeddings)
    service = KbSyncService(lambda: vs, settings)
    try:
        job = service.request_sync("manual")
        first = service.wait_job(job["job_id"], timeout=30)
        assert first["status"] == JOB_SUCCEEDED
        assert first["generation"] == 1 and first["active_after"] == 1
        embedded_texts = len(embeddings.texts)
        assert embedded_texts > 0

        again = service.request_sync("manual")
        second = service.wait_job(again["job_id"], timeout=30)
        assert second["status"] == JOB_NO_CHANGES
        assert second["generation"] == 1
        assert len(embeddings.texts) == embedded_texts, "无变化不得重复 Embedding"
        assert len(vs.generation_status()["generations"]) == 1, "无变化不得新建代号"

        status = service.status()
        assert status["active"]["generation"] == 1
        assert status["active"]["document_count"] == 1
        assert status["last_success_at"]
        assert status["queue"]["running"] is None and status["queue"]["pending"] is None
    finally:
        service.stop()
        vs.close()


def test_queue_coalesces_and_final_state_matches_latest(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "第一版：滤网三个月。\n")
    settings = _settings(tmp_path)
    embeddings = BlockingEmbeddings()
    embeddings.gate.set()
    vs = _make_vs(monkeypatch, settings, embeddings)
    service = KbSyncService(lambda: vs, settings)
    try:
        baseline = service.request_sync("manual")
        assert service.wait_job(baseline["job_id"], timeout=30)["status"] == JOB_SUCCEEDED

        embeddings.started.clear()
        embeddings.gate.clear()
        _write(tmp_path, "a.txt", "第二版：滤网六个月。\n")

        job_a = service.request_sync("manual")
        assert embeddings.started.wait(5), "首个作业应进入 Embedding"
        job_b = service.request_sync("upload")
        job_c = service.request_sync("poll")
        assert job_b["job_id"] == job_c["job_id"], "排队期间必须合并到同一个作业"
        merged = service.get_job(job_b["job_id"])
        assert merged["coalesced"] >= 1

        embeddings.gate.set()
        assert _wait_until(
            lambda: service.status()["queue"]["running"] is None
            and service.status()["queue"]["pending"] is None,
            timeout=30,
        )
        final_a = service.get_job(job_a["job_id"])
        final_b = service.get_job(job_b["job_id"])
        assert final_a["status"] == JOB_SUCCEEDED
        assert final_b["status"] in (JOB_SUCCEEDED, JOB_NO_CHANGES)
        assert final_b["active_after"] == final_a["generation"], "最终状态必须对齐最新成功扫描"

        docs = vs.search_with_scores("滤网")
        assert any("六个月" in d.page_content for d in docs)
        assert all("三个月" not in d.page_content for d in docs)
    finally:
        service.stop()
        embeddings.gate.set()
        vs.close()


def test_failed_build_reports_failure_and_keeps_old_generation(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "旧版本：滤网三个月。\n")
    settings = _settings(tmp_path)
    embeddings = FailingEmbeddings()
    vs = _make_vs(monkeypatch, settings, embeddings)
    service = KbSyncService(lambda: vs, settings)
    try:
        first = service.request_sync("manual")
        assert service.wait_job(first["job_id"], timeout=30)["status"] == JOB_SUCCEEDED

        embeddings.fail = True
        _write(tmp_path, "a.txt", "新版本：滤网十二个月。\n")
        job = service.request_sync("upload")
        failed = service.wait_job(job["job_id"], timeout=30)

        assert failed["status"] == JOB_FAILED
        assert failed["error"], "失败必须带错误代码，不能吞掉"
        assert service.status()["active"]["generation"] == 1
        docs = vs.search_with_scores("滤网")
        assert any("三个月" in d.page_content for d in docs), "失败时旧版继续服务"
    finally:
        service.stop()
        vs.close()


def test_poller_tick_detects_change_and_dispatches(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "滤网三个月。\n")
    settings = _settings(tmp_path, poll={"enabled": True, "settle_seconds": 0})
    vs = _make_vs(monkeypatch, settings)
    service = KbSyncService(lambda: vs, settings)
    try:
        assert service.start_poller() is True
        assert service.status()["poller"]["running"] is True

        service._last_signature = directory_signature(
            service.data_dir, service.allowed_types, 100
        )
        _write(tmp_path, "b.txt", "电池避免长期亏电。\n")

        service._poll_tick()  # 第一次：记录进入稳定窗口
        service._poll_tick()  # 第二次：窗口已满足 → 入队
        queue = service.status()["queue"]
        job = queue["pending"] or queue["running"] or (queue["recent"] or [None])[-1]
        assert job is not None, "目录变化应触发同步作业"

        snapshot = service.wait_job(job["job_id"], timeout=30)
        assert snapshot["status"] in (JOB_SUCCEEDED, JOB_NO_CHANGES)
        assert service.status()["active"]["generation"] == 1
        docs = vs.search_with_scores("电池 亏电")
        assert any("电池" in d.page_content for d in docs)
    finally:
        service.stop()
        assert service.status()["poller"]["running"] is False
        vs.close()


def test_status_does_not_load_vector_store(tmp_path):
    settings = _settings(tmp_path)

    def must_not_be_called():
        raise AssertionError("status() 不得为了展示而加载模型/向量库")

    service = KbSyncService(must_not_be_called, settings)
    status = service.status()
    assert status["poller"]["enabled"] is False
    assert status["service"]["single_process"] is True
    assert status["active"]["generation"] is None
    assert status["manifest"]["available"] is False


def test_directory_signature_subdirectory_error_does_not_confirm_partial_tree(monkeypatch, tmp_path):
    import rag.kb_sync as sync_module

    settings = _settings(tmp_path, poll={"enabled": True})
    _write(tmp_path, "visible.txt", "readable content")
    service = KbSyncService(lambda: pytest.fail("signature error must not load resources"), settings)
    service._poll_tick()
    confirmed = service._last_signature

    def partial_walk(root, *, onerror=None):
        yield str(root), ["unreadable"], ["visible.txt"]
        assert onerror is not None
        onerror(PermissionError("subdirectory unavailable"))

    monkeypatch.setattr(sync_module.os, "walk", partial_walk)
    assert directory_signature(service.data_dir, ["txt"]) is None
    service._poll_tick()
    assert service._last_signature == confirmed
    assert service._load_signature() == confirmed
    assert service._poller_error == "signature_unavailable"
    assert service._pending is None and service._running is None
    service.stop()


def test_sync_config_defaults_and_invalid_values(tmp_path):
    conf = load_sync_config({})
    assert conf.poll_enabled is False
    assert conf.poll_interval_seconds >= 5

    bad = {"kb_sync": {"poll": {"enabled": True, "interval_seconds": "abc"},
                       "manual_timeout_seconds": -1}}
    conf = load_sync_config(bad)
    assert conf.poll_interval_seconds >= 5, "非法周期退回默认值"
    assert conf.manual_timeout_seconds > 0


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), "nan", "inf"])
def test_sync_config_nonfinite_values_use_finite_defaults(value):
    import math

    conf = load_sync_config({"kb_sync": {
        "debounce_seconds": value,
        "manual_timeout_seconds": value,
        "shutdown_timeout_seconds": value,
        "retry_backoff_seconds": value,
        "retry_budget": value,
        "poll": {
            "interval_seconds": value,
            "settle_seconds": value,
            "max_interval_seconds": value,
        },
    }})
    for field in (
        "debounce_seconds", "manual_timeout_seconds", "shutdown_timeout_seconds",
        "retry_backoff_seconds", "poll_interval_seconds", "poll_settle_seconds",
        "poll_max_interval_seconds",
    ):
        assert math.isfinite(getattr(conf, field))
    assert conf.retry_budget >= 0
