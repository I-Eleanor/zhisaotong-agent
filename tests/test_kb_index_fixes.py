"""发布重试、向量身份、完整源快照和维护/取消顺序的离线回归。"""

import os
import threading

import pytest

from rag.kb_builder import build_generation, cleanup_generations
from rag.kb_generation import BuildBusyError
from rag.kb_manifest import KnowledgeManifest, sha256_hex
from tests.test_kb_generation import (
    BlockingEmbeddings,
    CountingEmbeddings,
    FailingEmbeddings,
    _make_vs,
    _write,
)


@pytest.mark.parametrize("reopen", [False, True])
def test_retry_after_scan_commit_and_embedding_failure_rebuilds_active(monkeypatch, tmp_path, reopen):
    _write(tmp_path, "a.txt", "V1 filter instructions")
    failing = FailingEmbeddings()
    vs = _make_vs(monkeypatch, tmp_path, failing)
    first = vs.rebuild()
    source = _write(tmp_path, "a.txt", "V2 filter instructions")
    failing.fail = True
    failed = vs.rebuild()
    assert failed.status == "failed"
    assert vs.generation_store.get_active()[0] == first.generation
    with KnowledgeManifest(vs.settings["kb_sync"]["manifest_db"]) as manifest:
        assert manifest.get("a.txt")["content_hash"] == sha256_hex(source.read_bytes())
    failing.fail = False
    if reopen:
        vs.close()
        vs = _make_vs(monkeypatch, tmp_path, CountingEmbeddings())
    retried = vs.rebuild()
    assert retried.published, "扫描清单不是发布记录；同内容重试必须补建 V2"
    assert retried.embedded_documents == ["a.txt"]
    assert vs.generation_store.documents(retried.generation)["a.txt"]["content_hash"] == sha256_hex(source.read_bytes())
    assert all("V2" in d.page_content for d in vs.search_with_scores("filter"))


def test_full_retention_without_source_changes_remains_no_changes(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "filter instructions")
    vs = _make_vs(monkeypatch, tmp_path, max_retained_generations=1)
    first = vs.rebuild()
    assert first.published
    again = vs.rebuild()
    assert again.status == "no_changes"
    assert again.generation == first.generation
    assert len(vs.generation_store.records()) == 1


def test_read_failed_carry_is_not_silent_no_changes_and_recovers(monkeypatch, tmp_path):
    path = _write(tmp_path, "a.txt", "V1 filter instructions")
    vs = _make_vs(monkeypatch, tmp_path)
    assert vs.rebuild().published
    path.write_bytes(b"\xffinvalid text")
    _write(tmp_path, "b.txt", "battery instructions")
    carried = vs.rebuild()
    assert carried.published and carried.carried_documents == ["a.txt"]
    again = vs.rebuild()
    assert again.status != "no_changes"
    assert again.counts["read_failed"] == 1
    _write(tmp_path, "a.txt", "V2 readable filter instructions")
    recovered = vs.rebuild()
    assert recovered.published and recovered.embedded_documents == ["a.txt"]
    assert recovered.reused_documents == ["b.txt"]


class OtherSpaceEmbeddings(CountingEmbeddings):
    kb_embedding_identity = "tests:inverted-sha256-fake-v1"

    def _vec(self, text):
        return [-v for v in super()._vec(text)]


def test_same_dimension_different_identity_cannot_carry_old_vectors(monkeypatch, tmp_path):
    path = _write(tmp_path, "a.txt", "V1 filter instructions")
    reader = _make_vs(monkeypatch, tmp_path)
    first = reader.rebuild()
    path.write_bytes(b"\xffunreadable")
    _write(tmp_path, "b.txt", "new battery instructions")
    changed = _make_vs(monkeypatch, tmp_path, OtherSpaceEmbeddings())
    failed = changed.rebuild()
    assert failed.status == "failed" and not failed.published
    assert "incompatible_embedding_carry_over" in failed.note
    assert changed.generation_store.get_active()[0] == first.generation
    assert reader.search_with_scores("filter", source_files="a.txt")
    _write(tmp_path, "a.txt", "V2 readable filter instructions")
    healed = changed.rebuild()
    assert healed.published and healed.reused_chunk_count == 0
    assert set(healed.embedded_documents) == {"a.txt", "b.txt"}


def test_query_rejects_another_embedding_space_until_rebuild(monkeypatch, tmp_path):
    from utils.exceptions import RetrievalError

    _write(tmp_path, "a.txt", "filter instructions")
    original = _make_vs(monkeypatch, tmp_path)
    assert original.rebuild().published
    changed = _make_vs(monkeypatch, tmp_path, OtherSpaceEmbeddings())
    with pytest.raises(RetrievalError, match="不兼容"):
        changed.search_with_scores("filter")
    assert original.search_with_scores("filter")
    assert changed.rebuild().published
    assert changed.search_with_scores("filter")
    with pytest.raises(RetrievalError, match="不兼容"):
        original.search_with_scores("filter")


def test_carry_requires_document_process_compatibility(monkeypatch, tmp_path):
    source = _write(tmp_path, "a.txt", "V1 filter instructions")
    vs = _make_vs(monkeypatch, tmp_path)
    first = vs.rebuild()
    source.write_bytes(b"\xffunreadable")
    _write(tmp_path, "b.txt", "new battery instructions")
    vs.settings["chunk_size"] += 1
    result = vs.rebuild()
    assert result.status == "failed" and not result.published
    assert "incompatible_embedding_carry_over" in result.note
    assert vs.generation_store.get_active()[0] == first.generation


def test_effective_factory_path_override_forces_reembedding(monkeypatch, tmp_path):
    import model.factory as factory

    model_a = tmp_path / "model-a"
    model_b = tmp_path / "model-b"
    model_a.mkdir()
    model_b.mkdir()
    constructed = []

    class LocalStub(CountingEmbeddings):
        def __init__(self, model_name, **kwargs):
            super().__init__()
            self.inverted = model_name == str(model_b)
            constructed.append(model_name)

        def _vec(self, text):
            values = super()._vec(text)
            return [-v for v in values] if self.inverted else values

    monkeypatch.setattr(factory, "validate_before_use", lambda mode: None)
    monkeypatch.setattr(factory, "SentenceTransformerEmbeddings", LocalStub)
    monkeypatch.setattr(factory, "rag_conf", {
        "embedding_model_name": "local-embedding", "embedding_local_path": str(model_a),
    })
    monkeypatch.setenv("LOCAL_EMBEDDING_PATH", str(model_a))
    first_model = factory._build_embedding_model()
    _write(tmp_path, "a.txt", "filter instructions")
    vs = _make_vs(monkeypatch, tmp_path, first_model)
    first = vs.rebuild()
    monkeypatch.setenv("LOCAL_EMBEDDING_PATH", str(model_b))
    second_model = factory._build_embedding_model()
    changed = _make_vs(monkeypatch, tmp_path, second_model)
    second = changed.rebuild()
    assert constructed == [str(model_a), str(model_b)]
    assert first_model.kb_embedding_identity != second_model.kb_embedding_identity
    assert second.published and second.embedded_documents == ["a.txt"]
    assert second.reused_chunk_count == 0
    assert vs.generation_store.get(first.generation)["embedding_id"] != changed.generation_store.get(second.generation)["embedding_id"]


def test_unknown_injected_models_do_not_guess_compatibility(monkeypatch, tmp_path):
    class Unknown(CountingEmbeddings):
        kb_embedding_identity = None

    _write(tmp_path, "a.txt", "filter instructions")
    first_service = _make_vs(monkeypatch, tmp_path, Unknown())
    assert first_service.rebuild().published
    assert first_service.rebuild().status == "no_changes"
    other = _make_vs(monkeypatch, tmp_path, Unknown())
    result = other.rebuild()
    assert result.published and result.embedded_documents == ["a.txt"]
    assert result.reused_chunk_count == 0


@pytest.mark.parametrize("change", ["restore", "add", "remove", "failed_changed", "failed_recovered", "unavailable"])
def test_complete_source_snapshot_checked_before_publish(monkeypatch, tmp_path, change):
    import rag.kb_manifest as manifest_mod

    _write(tmp_path, "a.txt", "V1 filter instructions")
    _write(tmp_path, "b.txt", "V1 battery instructions")
    reader = _make_vs(monkeypatch, tmp_path)
    first = reader.rebuild()
    if change == "restore":
        (tmp_path / "kb" / "a.txt").unlink()
    elif change.startswith("failed_"):
        (tmp_path / "kb" / "a.txt").write_bytes(b"\xffinvalid one")
    _write(tmp_path, "b.txt", "V2 battery instructions")
    blocking = BlockingEmbeddings()
    builder = _make_vs(monkeypatch, tmp_path, blocking)
    result = {}
    worker = threading.Thread(target=lambda: result.setdefault("value", builder.rebuild()))
    worker.start()
    try:
        assert blocking.started.wait(5)
        if change == "restore":
            _write(tmp_path, "a.txt", "restored filter instructions")
        elif change == "add":
            _write(tmp_path, "new.txt", "new source instructions")
        elif change == "remove":
            (tmp_path / "kb" / "a.txt").unlink()
        elif change == "failed_changed":
            (tmp_path / "kb" / "a.txt").write_bytes(b"\xfeinvalid two")
        elif change == "failed_recovered":
            _write(tmp_path, "a.txt", "recovered filter instructions")
        elif change == "unavailable":
            real_scandir = manifest_mod.os.scandir

            def denied(path):
                if os.path.normpath(path) == os.path.normpath(tmp_path / "kb"):
                    raise PermissionError("source temporarily unavailable")
                return real_scandir(path)

            monkeypatch.setattr(manifest_mod.os, "scandir", denied)
    finally:
        blocking.gate.set()
        worker.join(10)
    assert not worker.is_alive()
    assert result["value"].status == "abandoned"
    assert builder.generation_store.get_active()[0] == first.generation
    assert all("V1" in d.page_content for d in reader.search_with_scores("instructions"))


def test_failed_deletion_then_partial_enumeration_keeps_active_documents(monkeypatch, tmp_path):
    import rag.kb_manifest as manifest_mod

    _write(tmp_path, "locked/a.txt", "V1 filter instructions")
    _write(tmp_path, "b.txt", "V1 battery instructions")
    embeddings = FailingEmbeddings()
    vs = _make_vs(monkeypatch, tmp_path, embeddings)
    first = vs.rebuild()
    (tmp_path / "kb" / "locked" / "a.txt").unlink()
    _write(tmp_path, "b.txt", "V2 battery instructions")
    embeddings.fail = True
    assert vs.rebuild().status == "failed"
    embeddings.fail = False
    _write(tmp_path, "locked/a.txt", "V1 filter instructions")
    real_scandir = manifest_mod.os.scandir

    def denied(path):
        if os.path.basename(path) == "locked":
            raise PermissionError("denied")
        return real_scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(manifest_mod.os, "scandir", denied)
        failed = vs.rebuild()
    assert failed.status == "failed"
    assert failed.error == "SourceUnavailableError"
    assert failed.generation is None, "枚举不全时不新建影子代"
    assert vs.generation_store.get_active()[0] == first.generation
    assert vs.search_with_scores("filter", source_files="a.txt")
    healed = vs.rebuild()
    assert healed.published
    assert set(vs.generation_store.documents(healed.generation)) == {"locked/a.txt", "b.txt"}


def test_cleanup_failure_does_not_mark_generation_deleted(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "V1 filter instructions")
    vs = _make_vs(monkeypatch, tmp_path)
    first = vs.rebuild()
    _write(tmp_path, "a.txt", "V2 filter instructions")
    assert vs.rebuild().published
    real_delete = vs.chroma_client.delete_collection

    def denied(name, **kwargs):
        if name == first.collection_name:
            raise OSError("collection locked")
        return real_delete(name, **kwargs)

    monkeypatch.setattr(vs.chroma_client, "delete_collection", denied)
    result = vs.cleanup_generations(force=True, keep_previous=0)
    assert result["deleted"] == []
    assert result["skipped"][0]["reason"] == "delete_failed"
    assert vs.generation_store.get(first.generation)["status"] == "superseded"
    assert vs.generation_store.retained_collection_count() == 2
    assert vs.chroma_client.get_collection(first.collection_name).count() > 0


def test_cleanup_excludes_building_and_ready_records(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "filter instructions")
    vs = _make_vs(monkeypatch, tmp_path)
    assert vs.rebuild().published
    records = []
    for build_id in ("pending-build", "pending-ready"):
        generation = vs.generation_store.create_generation(
            build_id=build_id, collection_prefix="pending_", process_fingerprint="fp",
            embedding_id="fake", embedding_dim=32, source_root=str(tmp_path / "kb"),
            build_generation=1,
        )
        record = vs.generation_store.get(generation)
        vs.chroma_client.create_collection(record["collection_name"])
        records.append(record)
        if build_id == "pending-ready":
            vs.generation_store.finish_generation(
                generation=generation, build_id=build_id, document_count=0, chunk_count=0,
                reused_chunk_count=0, embedded_chunk_count=0, documents=[],
            )
    result = vs.cleanup_generations(force=True, keep_previous=0)
    assert result["deleted"] == []
    assert [vs.generation_store.get(r["generation"])["status"] for r in records] == ["building", "ready"]
    assert all(vs.chroma_client.get_collection(r["collection_name"]) is not None for r in records)


def test_cleanup_and_build_mutually_exclude_across_service_instances(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "V1 filter instructions")
    old = _make_vs(monkeypatch, tmp_path)
    assert old.rebuild().published
    _write(tmp_path, "a.txt", "V2 filter instructions")
    blocking = BlockingEmbeddings()
    builder = _make_vs(monkeypatch, tmp_path, blocking, build_lock_stale_seconds=0)
    box = {}
    worker = threading.Thread(target=lambda: box.setdefault("result", builder.rebuild()))
    worker.start()
    try:
        assert blocking.started.wait(5)
        with pytest.raises(BuildBusyError):
            old.cleanup_generations(force=True, keep_previous=0)
        with pytest.raises(BuildBusyError):
            old.rebuild()
    finally:
        blocking.gate.set()
        worker.join(10)
    assert box["result"].published


def test_reader_selection_registration_and_cleanup_share_lock(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "V1 filter instructions")
    reader = _make_vs(monkeypatch, tmp_path)
    first = reader.rebuild()
    maintenance = _make_vs(monkeypatch, tmp_path)
    selected = threading.Event()
    register = threading.Event()
    registered = threading.Event()
    release_reader = threading.Event()
    cleanup_attempted = threading.Event()
    cleanup_done = threading.Event()
    box = {}
    original_target = reader._active_target

    def paused_target():
        value = original_target()
        selected.set()
        assert register.wait(5)
        return value

    def run_reader():
        with reader._active_view() as (generation, chroma):
            registered.set()
            assert release_reader.wait(5)
            box["read"] = (generation, chroma.get(include=[])["ids"])

    def run_cleanup():
        cleanup_attempted.set()
        box["cleanup"] = cleanup_generations(maintenance, force=True, keep_previous=0)
        cleanup_done.set()

    monkeypatch.setattr(reader, "_active_target", paused_target)
    query = threading.Thread(target=run_reader)
    query.start()
    cleaner = None
    try:
        assert selected.wait(5)
        _write(tmp_path, "a.txt", "V2 filter instructions")
        assert maintenance.rebuild().published
        cleaner = threading.Thread(target=run_cleanup)
        cleaner.start()
        assert cleanup_attempted.wait(5)
        assert not cleanup_done.wait(0.1), "cleanup 必须等待读者目标选择/注册完成"
        register.set()
        assert registered.wait(5)
        assert cleanup_done.wait(5)
        assert box["cleanup"]["deleted"] == []
        assert box["cleanup"]["skipped"][0]["reason"] == "in_use"
    finally:
        register.set()
        release_reader.set()
        query.join(10)
        if cleaner is not None:
            cleaner.join(10)
    assert box["read"][0] == first.generation and box["read"][1]
    result = maintenance.cleanup_generations(force=True, keep_previous=0)
    assert first.collection_name in {r["collection"] for r in result["deleted"]}


@pytest.mark.parametrize("phase", ["probing_embedding", "scanning", "building", "verifying", "publishing"])
def test_cancellation_at_each_phase_keeps_old_active(monkeypatch, tmp_path, phase):
    _write(tmp_path, "a.txt", "V1 filter instructions")
    vs = _make_vs(monkeypatch, tmp_path)
    first = vs.rebuild()
    _write(tmp_path, "a.txt", "V2 filter instructions")
    cancelled = threading.Event()
    gate = threading.RLock()
    cancelled.publication_lock = gate

    def on_phase(name):
        if name == phase:
            with gate:
                cancelled.set()

    result = build_generation(vs, cancel_event=cancelled, on_phase=on_phase)
    assert result.status == "cancelled" and not result.published
    assert result.active_after == first.generation
    assert vs.generation_store.get_active()[0] == first.generation


def test_cancellation_during_embedding_never_publishes(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "V1 filter instructions")
    vs = _make_vs(monkeypatch, tmp_path)
    first = vs.rebuild()
    _write(tmp_path, "a.txt", "V2 filter instructions")
    blocking = BlockingEmbeddings()
    vs2 = _make_vs(monkeypatch, tmp_path, blocking)
    cancelled = threading.Event()
    gate = threading.RLock()
    cancelled.publication_lock = gate
    box = {}
    worker = threading.Thread(target=lambda: box.setdefault("result", build_generation(
        vs2, cancel_event=cancelled,
    )))
    worker.start()
    try:
        assert blocking.started.wait(5)
        with gate:
            cancelled.set()
    finally:
        blocking.gate.set()
        worker.join(10)
    assert box["result"].status == "cancelled"
    assert vs2.generation_store.get_active()[0] == first.generation
    assert vs2.generation_store.get(box["result"].generation)["status"] == "abandoned"


def test_cancel_waiting_for_publish_gate_cannot_publish(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "V1 filter instructions")
    vs = _make_vs(monkeypatch, tmp_path)
    first = vs.rebuild()
    _write(tmp_path, "a.txt", "V2 filter instructions")
    cancelled = threading.Event()
    publishing = threading.Event()
    gate = threading.RLock()
    cancelled.publication_lock = gate
    box = {}
    gate.acquire()
    worker = threading.Thread(target=lambda: box.setdefault("result", build_generation(
        vs, cancel_event=cancelled,
        on_phase=lambda phase: publishing.set() if phase == "publishing" else None,
    )))
    worker.start()
    try:
        assert publishing.wait(5)
        cancelled.set()
    finally:
        gate.release()
        worker.join(10)
    assert box["result"].status == "cancelled"
    assert vs.generation_store.get_active()[0] == first.generation


def test_cancel_after_committed_publish_keeps_published_result(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "V1 filter instructions")
    vs = _make_vs(monkeypatch, tmp_path)
    assert vs.rebuild().published
    _write(tmp_path, "a.txt", "V2 filter instructions")
    cancelled = threading.Event()
    committed = threading.Event()
    finish_publish = threading.Event()
    cancel_attempted = threading.Event()
    gate = threading.RLock()
    cancelled.publication_lock = gate
    original_activate = vs.generation_store.activate_generation
    box = {}

    def activated(**kwargs):
        result = original_activate(**kwargs)
        assert result
        committed.set()
        assert finish_publish.wait(5)
        return result

    def cancel():
        cancel_attempted.set()
        with gate:
            cancelled.set()

    monkeypatch.setattr(vs.generation_store, "activate_generation", activated)
    worker = threading.Thread(target=lambda: box.setdefault("result", build_generation(
        vs, cancel_event=cancelled,
    )))
    stopper = None
    worker.start()
    try:
        assert committed.wait(5)
        stopper = threading.Thread(target=cancel)
        stopper.start()
        assert cancel_attempted.wait(5)
        assert not cancelled.is_set(), "提交先持锁，取消须等待发布结果确认"
    finally:
        finish_publish.set()
        worker.join(10)
        if stopper is not None:
            stopper.join(10)
    result = box["result"]
    assert cancelled.is_set() and result.published and not result.error
    assert vs.generation_store.get_active()[0] == result.generation


def test_source_changes_while_waiting_for_publish_gate_are_rechecked(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "V1 filter instructions")
    vs = _make_vs(monkeypatch, tmp_path)
    first = vs.rebuild()
    _write(tmp_path, "a.txt", "V2 filter instructions")
    publishing = threading.Event()
    cancelled = threading.Event()
    gate = threading.RLock()
    cancelled.publication_lock = gate
    box = {}
    gate.acquire()
    worker = threading.Thread(target=lambda: box.setdefault("result", build_generation(
        vs, cancel_event=cancelled,
        on_phase=lambda phase: publishing.set() if phase == "publishing" else None,
    )))
    worker.start()
    try:
        assert publishing.wait(5)
        _write(tmp_path, "new.txt", "new instructions after ready")
    finally:
        gate.release()
        worker.join(10)
    assert box["result"].status == "abandoned"
    assert vs.generation_store.get_active()[0] == first.generation


def test_cancel_during_scan_stops_before_embedding(monkeypatch, tmp_path):
    import rag.kb_manifest as manifest_mod

    _write(tmp_path, "a.txt", "V1 filter instructions")
    vs = _make_vs(monkeypatch, tmp_path, CountingEmbeddings())
    first = vs.rebuild()
    _write(tmp_path, "a.txt", "V2 filter instructions")
    _write(tmp_path, "b.txt", "battery instructions")
    cancelled = threading.Event()
    reads = []
    reader = manifest_mod.read_stable_snapshot

    def read_then_cancel(path, **kwargs):
        data = reader(path, **kwargs)
        reads.append(path)
        cancelled.set()
        return data

    vs.embedding_function.texts.clear()
    monkeypatch.setattr(manifest_mod, "read_stable_snapshot", read_then_cancel)
    result = build_generation(vs, cancel_event=cancelled)
    assert result.status == "cancelled" and result.generation is None
    assert len(reads) == 1 and vs.embedding_function.texts == []
    assert vs.generation_store.get_active()[0] == first.generation
