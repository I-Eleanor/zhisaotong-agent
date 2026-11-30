"""知识库增量同步 / 更新期查询一致性：故障场景回归（离线、确定性）。

全部使用 FakeEmbeddings + 真实临时 Chroma / SQLite：
- 不联网、不加载真实模型、不调用付费 API；
- 只证明索引一致性与工程行为（旧版继续服务、新版发布、失败保旧、删除语义、代号绑定），
  不能推出真实召回质量 / LLM 准确率 / 生产延迟。
"""

import os
import sqlite3
import threading

import pytest

from rag.kb_builder import SourceUnavailableError
from rag.kb_generation import BuildBusyError
from rag.kb_manifest import UnstableContentError
from tests.conftest import FakeEmbeddings
from utils.config_handler import chroma_conf


class BlockingEmbeddings(FakeEmbeddings):
    """受控慢 Embedding：模拟「新 Embedding 计算耗时」，卡住直到测试释放 gate。"""

    def __init__(self, dim: int = 32):
        super().__init__(dim=dim)
        self.gate = threading.Event()
        self.started = threading.Event()

    def embed_documents(self, texts):
        self.started.set()
        if not self.gate.wait(15):
            raise RuntimeError("gate timeout")
        return super().embed_documents(texts)


class CountingEmbeddings(FakeEmbeddings):
    def __init__(self, dim: int = 32):
        super().__init__(dim=dim)
        self.texts: list[str] = []

    def embed_documents(self, texts):
        self.texts.extend(texts)
        return super().embed_documents(texts)


class FailingEmbeddings(FakeEmbeddings):
    def __init__(self, dim: int = 32):
        super().__init__(dim=dim)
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
    })
    sync.update(overrides.pop("sync", {}) or {})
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


def _contents(docs):
    return [doc.page_content for doc in docs]


# ------------------------------------------------------------------ 代号绑定
def test_query_results_and_sources_are_bound_to_active_generation(monkeypatch, tmp_path):
    """同一次查询的所有结果同代号；发布后新查询立即切到新代号，引用不混代。"""
    from agent.knowledge_agent import KnowledgeAgent
    from rag.rag_service import RagSummarizeService
    from rag.reranker import NoopReranker

    _write(tmp_path, "故障排除.txt", "V1：滤网三个月更换一次。\n")
    settings = _settings(tmp_path)
    vs = _make_vs(monkeypatch, settings)

    rag = RagSummarizeService.__new__(RagSummarizeService)
    rag.vector_store = vs
    rag.reranker = NoopReranker()
    rag.confidence_threshold = 0.0
    rag._invoke_chain = lambda query, context: "回答"

    first = vs.rebuild()
    assert first.published
    docs = vs.search_with_scores("滤网")
    assert docs and {d.metadata.get("generation") for d in docs} == {first.generation}
    result = rag.rag_with_sources("滤网")
    assert result["sources"]
    assert {s["generation"] for s in result["sources"]} == {first.generation}

    _write(tmp_path, "故障排除.txt", "V2：滤网六个月更换一次。\n")
    second = vs.rebuild()
    assert second.published
    docs = vs.search_with_scores("滤网")
    assert {d.metadata.get("generation") for d in docs} == {second.generation}
    context = KnowledgeAgent(rag_service=rag).search_troubleshooting_strict("滤网")
    assert "V2" in context and "V1" not in context


def test_embedding_fingerprint_change_forces_reembedding(monkeypatch, tmp_path):
    """换 Embedding（维度/标识变化）→ 指纹变化，未改文档也必须重算，不复用旧向量。"""
    _write(tmp_path, "a.txt", "滤网三个月更换一次。\n")
    settings = _settings(tmp_path)
    first_embeddings = CountingEmbeddings(dim=32)
    vs = _make_vs(monkeypatch, settings, first_embeddings)
    first = vs.rebuild()
    assert first.published

    # 同一份源文件、不同维度的 Embedding：等价于换模型
    changed = _settings(tmp_path)
    second_embeddings = CountingEmbeddings(dim=16)
    vs2 = _make_vs(monkeypatch, changed, second_embeddings)
    second = vs2.rebuild()

    assert second.published
    assert second.reused_chunk_count == 0, "指纹变化后不得复用旧向量"
    assert second.embedded_documents == ["a.txt"]
    assert second_embeddings.texts, "必须重新计算 Embedding"


# ------------------------------------------------------------------ 源不可用 / 无内容
def test_source_root_disappears_keeps_active_without_publishing_empty(monkeypatch, tmp_path):
    """根目录不存在 = 无法确认任何内容：不发布空索引，活动旧版继续服务。"""
    _write(tmp_path, "a.txt", "V1：滤网三个月。\n")
    settings = _settings(tmp_path)
    vs = _make_vs(monkeypatch, settings)
    first = vs.rebuild()
    assert first.published

    source = tmp_path / "kb"
    moved = tmp_path / "kb_off"
    os.rename(source, moved)
    try:
        failed = vs.rebuild()
        assert failed.status == "failed" and not failed.published
        assert failed.error == SourceUnavailableError.__name__
        assert vs.generation_status()["active_generation"] == first.generation
        docs = vs.search_with_scores("滤网")
        assert docs and any("V1" in text for text in _contents(docs)), "旧代必须继续服务"
    finally:
        os.rename(moved, source)

    after = vs.rebuild()
    assert after.status in ("no_changes", "published")
    assert vs.generation_status()["active_generation"] == first.generation


def test_zero_chunk_documents_never_publish_empty_index(monkeypatch, tmp_path):
    """扫描到文件但切不出任何块：拒绝发布「0 块」空索引，避免静默清空。"""
    _write(tmp_path, "empty.txt", "   \n\n\t\n")
    settings = _settings(tmp_path)
    vs = _make_vs(monkeypatch, settings)

    result = vs.rebuild()
    assert result.status == "failed" and not result.published
    assert result.error == SourceUnavailableError.__name__
    assert vs.generation_status()["active_generation"] is None

    _write(tmp_path, "real.txt", "滤网三个月更换。\n")
    healed = vs.rebuild()
    assert healed.published, "拒绝一次后仍可正常构建"
    assert vs.search_with_scores("滤网")


# ------------------------------------------------------------------ 半写 / 读取失败
def test_unstable_file_carries_previous_version_and_publishes(monkeypatch, tmp_path):
    """半写/读不稳 → 该文档 read_failed，沿用上一代向量；其余变化照常发布。"""
    _write(tmp_path, "a.txt", "V1：滤网三个月。\n")
    settings = _settings(tmp_path)
    vs = _make_vs(monkeypatch, settings)
    first = vs.rebuild()
    assert first.published

    import rag.kb_manifest as manifest_mod

    real_reader = manifest_mod.read_stable_snapshot

    def flaky_reader(path, retries=3, interval=0.05):
        if os.path.basename(str(path)) == "a.txt":
            raise UnstableContentError("simulated partial write")
        return real_reader(path, retries=retries, interval=interval)

    monkeypatch.setattr(manifest_mod, "read_stable_snapshot", flaky_reader)
    _write(tmp_path, "b.txt", "电池避免亏电。\n")

    second = vs.rebuild()
    assert second.published
    assert "a.txt" in second.carried_documents
    assert "b.txt" in second.embedded_documents
    assert second.counts.get("read_failed") == 1
    assert any("V1" in text for text in _contents(vs.search_with_scores("滤网")))


def test_embedding_failure_keeps_previous_and_reports_failed(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "V1：滤网三个月。\n")
    settings = _settings(tmp_path)
    vs = _make_vs(monkeypatch, settings)
    first = vs.rebuild()
    assert first.published

    failing = FailingEmbeddings()
    failing.fail = True
    vs2 = _make_vs(monkeypatch, settings, failing)
    _write(tmp_path, "a.txt", "V2：滤网十二个月。\n")
    failed = vs2.rebuild()

    assert failed.status == "failed" and not failed.published
    assert vs2.generation_status()["active_generation"] == first.generation
    docs = vs2.search_with_scores("滤网")
    assert any("V1" in text for text in _contents(docs)), "失败时旧代继续服务"


# ------------------------------------------------------------------ 并发更新 / 慢计算
def test_slow_embedding_update_keeps_old_until_publish(monkeypatch, tmp_path):
    """慢 Embedding 未完成：查询仍返回完整旧版且绑定旧代号；发布后返回新版。"""
    _write(tmp_path, "a.txt", "V1：滤网三个月。\n")
    _write(tmp_path, "b.txt", "电池避免亏电。\n")
    settings = _settings(tmp_path)
    reader = _make_vs(monkeypatch, settings)
    first = reader.rebuild()
    assert first.published

    _write(tmp_path, "a.txt", "V2：滤网六个月。\n")
    blocking = BlockingEmbeddings()
    builder = _make_vs(monkeypatch, settings, blocking)
    box = {}
    worker = threading.Thread(target=lambda: box.setdefault("result", builder.rebuild()))
    worker.start()
    assert blocking.started.wait(10), "构建应进入 Embedding 阶段"

    docs = reader.search_with_scores("滤网")
    assert docs and any("V1" in text for text in _contents(docs))
    assert all("V2" not in text for text in _contents(docs))
    assert {d.metadata["generation"] for d in docs} == {first.generation}

    blocking.gate.set()
    worker.join(20)
    assert not worker.is_alive()
    second = box["result"]
    assert second.published and second.generation == first.generation + 1

    docs = reader.search_with_scores("滤网")
    assert any("V2" in text for text in _contents(docs))
    assert all("V1" not in text for text in _contents(docs))
    assert {d.metadata["generation"] for d in docs} == {second.generation}


def test_concurrent_build_is_busy_then_recovers(monkeypatch, tmp_path):
    """并发触发：第二个构建得到 BUSY（不双写）；第一个完成后可正常再见 no_changes。"""
    _write(tmp_path, "a.txt", "V1：滤网三个月。\n")
    settings = _settings(tmp_path)
    blocking = BlockingEmbeddings()
    vs = _make_vs(monkeypatch, settings, blocking)
    box = {}
    worker = threading.Thread(target=lambda: box.setdefault("result", vs.rebuild()))
    worker.start()
    assert blocking.started.wait(10)

    with pytest.raises(BuildBusyError):
        vs.rebuild()

    blocking.gate.set()
    worker.join(20)
    assert box["result"].published

    again = vs.rebuild()
    assert again.status == "no_changes" and again.generation == box["result"].generation


def test_owner_keeps_serving_while_reader_in_flight_during_cleanup(monkeypatch, tmp_path):
    """旧代在有在途读者时不删；读者结束后维护清理才删除。"""
    _write(tmp_path, "a.txt", "V1：滤网三个月。\n")
    settings = _settings(tmp_path)
    vs = _make_vs(monkeypatch, settings)
    first = vs.rebuild()
    _write(tmp_path, "a.txt", "V2：滤网六个月。\n")
    second = vs.rebuild()
    assert second.published

    # 旧代有在途读者（等价于一次尚未返回的长查询）→ 维护清理跳过它
    vs._readers[first.collection_name] = 1
    try:
        blocked = vs.cleanup_generations(force=True, keep_previous=0)
        assert any(item.get("reason") == "in_use" for item in blocked["skipped"])
        names = {c.name for c in vs.chroma_client.list_collections()}
        assert first.collection_name in names, "在途读者未结束前不得删除旧集合"
    finally:
        vs._readers[first.collection_name] = 0

    cleaned = vs.cleanup_generations(force=True, keep_previous=0)
    assert first.collection_name in {item["collection"] for item in cleaned["deleted"]}


# ------------------------------------------------------------------ 重启 / 过期构建
def test_restart_after_publish_and_during_build(monkeypatch, tmp_path):
    """发布后重启读活动代；构建中崩溃留下的 building 记录在重启后被识别并恢复。"""
    _write(tmp_path, "a.txt", "V1：滤网三个月。\n")
    settings = _settings(tmp_path)
    vs = _make_vs(monkeypatch, settings)
    first = vs.rebuild()
    assert first.published
    vs.close()

    restarted = _make_vs(monkeypatch, settings)
    assert restarted.generation_status()["active_generation"] == first.generation
    docs = restarted.search_with_scores("滤网")
    assert {d.metadata["generation"] for d in docs} == {first.generation}
    restarted.close()

    # 模拟「构建到一半进程退出」：留下 building 记录与构建锁，没有发布
    from rag.kb_generation import GenerationStore

    store = GenerationStore(str(tmp_path / "kb_generations.db"))
    crashed = store.create_generation(
        build_id="crashed-build",
        collection_prefix="agent_gen_",
        process_fingerprint="fp",
        embedding_id="fake",
        embedding_dim=32,
        source_root=str(tmp_path / "kb"),
        build_generation=1,
    )
    store.close()
    with sqlite3.connect(str(tmp_path / "kb_generations.db")) as conn:
        conn.execute(
            "UPDATE kb_generations SET created_at = ? WHERE generation = ?",
            ("2020-01-01T00:00:00+00:00", crashed),
        )

    settings_stale = _settings(tmp_path, sync={"build_lock_stale_seconds": 1})
    after = _make_vs(monkeypatch, settings_stale)
    _write(tmp_path, "a.txt", "V2：滤网六个月。\n")
    healed = after.rebuild()

    assert healed.published
    records = {g["generation"]: g for g in after.generation_status()["generations"]}
    assert records[crashed]["status"] == "abandoned"
    assert after.generation_status()["active_generation"] == healed.generation
    assert any("V2" in text for text in _contents(after.search_with_scores("滤网")))


def test_repeat_changes_converge_to_latest(monkeypatch, tmp_path):
    """连续多次变更：每次构建都以最新源为准，最终查询只命中最新版本。"""
    _write(tmp_path, "a.txt", "第 1 版：滤网三个月。\n")
    settings = _settings(tmp_path)
    vs = _make_vs(monkeypatch, settings)
    first = vs.rebuild()
    assert first.published

    _write(tmp_path, "a.txt", "第 2 版：滤网六个月。\n")
    second = vs.rebuild()
    _write(tmp_path, "a.txt", "第 3 版：滤网十二个月。\n")
    third = vs.rebuild()
    assert second.published and third.published

    docs = vs.search_with_scores("滤网")
    texts = _contents(docs)
    assert any("第 3 版" in text for text in texts)
    assert all("第 1 版" not in text and "第 2 版" not in text for text in texts)
    assert {d.metadata["generation"] for d in docs} == {third.generation}


def test_all_deleted_publishes_explicit_empty_generation(monkeypatch, tmp_path):
    """全部删除是合法的显式空索引（与「读不到源目录」不同），旧代保留可回退。"""
    _write(tmp_path, "a.txt", "滤网三个月。\n")
    settings = _settings(tmp_path)
    vs = _make_vs(monkeypatch, settings)
    first = vs.rebuild()
    _write(tmp_path, "b.txt", "电池亏电。\n")
    second = vs.rebuild()

    os.remove(tmp_path / "kb" / "a.txt")
    os.remove(tmp_path / "kb" / "b.txt")
    cleared = vs.rebuild()

    assert cleared.published and cleared.document_count == 0
    assert vs.search_with_scores("滤网 电池") == []
    names = {c.name for c in vs.chroma_client.list_collections()}
    assert first.collection_name in names and second.collection_name in names


def test_generation_binding_survives_reopen(monkeypatch, tmp_path):
    """代号不是内存态：另一个实例（等价重启）读到同一活动代并绑定结果。"""
    _write(tmp_path, "a.txt", "滤网三个月。\n")
    settings = _settings(tmp_path)
    vs = _make_vs(monkeypatch, settings)
    built = vs.rebuild()
    vs.close()

    other = _make_vs(monkeypatch, settings)
    try:
        docs = other.search_with_scores("滤网")
        assert docs and {d.metadata["generation"] for d in docs} == {built.generation}
        assert other.generation_status()["active_generation"] == built.generation
    finally:
        other.close()
