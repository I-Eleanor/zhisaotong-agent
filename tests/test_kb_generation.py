"""影子索引构建与无空窗发布：离线集成测试。

全部使用 FakeEmbeddings + 真正的临时 Chroma / SQLite（不联网、不加载真实模型），
只验证工程语义：复用、发布、失败保持、并发无空窗、CAS、限额与清理。
真实模型质量不在本测试范围内。
"""

import os
import threading

import pytest
from langchain_core.documents import Document

from rag.kb_generation import GenerationStore, RetentionLimitError
from tests.conftest import FakeEmbeddings
from utils.config_handler import chroma_conf


class CountingEmbeddings(FakeEmbeddings):
    """记录被送去 Embedding 的文本，用于断言未变文档没有重复计算。"""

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
    })
    settings.update(overrides)
    # 代号/限额类开关属于 kb_sync 段，测试里允许用顶层参数便捷覆盖
    for key in ("max_retained_generations", "max_total_chunks", "collection_prefix",
                "build_lock_stale_seconds"):
        if key in overrides:
            sync[key] = overrides[key]
    settings["kb_sync"] = sync
    os.makedirs(settings["data_path"], exist_ok=True)
    return settings


def _make_vs(monkeypatch, tmp_path, embeddings=None, **overrides):
    import rag.vector_store as vmod

    settings = _settings(tmp_path, **overrides)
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


def _remove(tmp_path, name):
    os.remove(tmp_path / "kb" / name)

def test_build_publishes_and_query_uses_active_generation(monkeypatch, tmp_path):
    _write(tmp_path, "滤网.txt", "滤网每三个月更换一次。\n")
    vs = _make_vs(monkeypatch, tmp_path)

    result = vs.rebuild()

    assert result.published and result.status == "published"
    assert result.generation == 1
    assert result.document_count == 1 and result.chunk_count >= 1
    assert vs.generation_status()["active_generation"] == 1

    docs = vs.search_with_scores("滤网 更换")
    assert docs and any("滤网" in d.page_content for d in docs)
    assert all(d.metadata.get("document_id") == "滤网.txt" for d in docs)
    assert all(d.metadata.get("source_file") == "滤网.txt" for d in docs)


def test_unchanged_document_reuses_vectors(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "滤网每三个月更换一次，平时用软布擦拭。\n")
    _write(tmp_path, "b.txt", "电池避免长期亏电存放，建议两到三年更换。\n")
    embeddings = CountingEmbeddings()
    vs = _make_vs(monkeypatch, tmp_path, embeddings)

    first = vs.rebuild()
    assert first.published
    assert first.embedded_documents == ["a.txt", "b.txt"]
    embeddings.texts.clear()

    _write(tmp_path, "a.txt", "滤网需要每两个月检查一次，防止灰尘堵塞。\n")
    second = vs.rebuild()

    assert second.published
    assert second.embedded_documents == ["a.txt"]
    assert second.reused_documents == ["b.txt"]
    assert second.reused_chunk_count > 0 and second.embedded_chunk_count > 0
    assert all("电池" not in text for text in embeddings.texts), "未变文档不得重复 Embedding"

    docs = vs.search_with_scores("电池 寿命")
    assert docs and any("电池" in d.page_content for d in docs), "复用向量仍可检索"


def test_delete_published_and_duplicate_content_not_cross_deleted(monkeypatch, tmp_path):
    same = "滤网清洁提示：每月清理一次滤网灰尘。\n"
    _write(tmp_path, "dup1.txt", same)
    _write(tmp_path, "dup2.txt", same)
    _write(tmp_path, "other.txt", "电池避免长期亏电。\n")
    vs = _make_vs(monkeypatch, tmp_path)
    vs.rebuild()

    _remove(tmp_path, "dup2.txt")
    second = vs.rebuild()
    assert "dup2.txt" in second.deleted_documents
    sources = {d.metadata["document_id"] for d in vs.search_with_scores("滤网 灰尘")}
    assert "dup1.txt" in sources and "dup2.txt" not in sources, "同内容不同路径不得被互删"

    _remove(tmp_path, "dup1.txt")
    vs.rebuild()
    docs = vs.search_with_scores("滤网 灰尘")
    assert all("滤网清洁提示" not in d.page_content for d in docs), "删除发布后旧内容不再命中"


def test_concurrent_query_during_build_sees_complete_old_generation(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "旧版本：滤网寿命三个月。\n")
    _write(tmp_path, "b.txt", "电池保养：避免亏电。\n")
    vs_old = _make_vs(monkeypatch, tmp_path, FakeEmbeddings())
    first = vs_old.rebuild()
    assert first.published

    _write(tmp_path, "a.txt", "新版本：滤网寿命六个月。\n")
    blocking = BlockingEmbeddings()
    vs_new = _make_vs(monkeypatch, tmp_path, blocking)
    box = {}
    worker = threading.Thread(target=lambda: box.setdefault("result", vs_new.rebuild()))
    worker.start()
    assert blocking.started.wait(5), "构建应进入 Embedding 阶段"

    docs = vs_old.search_with_scores("滤网 寿命")
    assert docs and any("旧版本" in d.page_content for d in docs), "构建期必须能查到完整旧代"
    assert all("新版本" not in d.page_content for d in docs), "构建期不得出现半套/混合结果"
    assert vs_old.generation_status()["active_generation"] == first.generation

    blocking.gate.set()
    worker.join(10)
    assert not worker.is_alive()

    second = box["result"]
    assert second.published and second.generation == first.generation + 1

    docs = vs_old.search_with_scores("滤网 寿命")
    assert any("新版本" in d.page_content for d in docs), "发布后新查询使用新代"
    assert all("旧版本" not in d.page_content for d in docs), "发布后旧内容不再命中"

def test_failed_build_keeps_active_and_restart_reads_persisted_active(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "滤网每三个月更换一次。\n")
    vs = _make_vs(monkeypatch, tmp_path, FakeEmbeddings())
    first = vs.rebuild()
    assert first.published

    _write(tmp_path, "a.txt", "滤网每两个月更换一次。\n")
    failing = FailingEmbeddings()
    failing.fail = True
    vs_failing = _make_vs(monkeypatch, tmp_path, failing)
    second = vs_failing.rebuild()

    assert second.status == "failed" and not second.published
    assert second.generation is not None
    docs = vs.search_with_scores("滤网 更换")
    assert docs and any("三个月" in d.page_content for d in docs), "失败时活动旧版必须保持可用"
    status = vs.generation_status()
    assert status["active_generation"] == first.generation
    assert any(g["status"] == "failed" for g in status["generations"]), "未发布半成品可识别"

    restarted = _make_vs(monkeypatch, tmp_path, FakeEmbeddings())
    assert restarted.generation_status()["active_generation"] == first.generation
    docs = restarted.search_with_scores("滤网 更换")
    assert docs and any("三个月" in d.page_content for d in docs), "重启后仍读到最后成功活动版"


def test_source_change_during_build_abandons_without_publish(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "旧内容：滤网三个月。\n")
    vs = _make_vs(monkeypatch, tmp_path, FakeEmbeddings())
    first = vs.rebuild()
    assert first.published

    _write(tmp_path, "a.txt", "中间内容：滤网六个月。\n")
    blocking = BlockingEmbeddings()
    vs_new = _make_vs(monkeypatch, tmp_path, blocking)
    box = {}
    worker = threading.Thread(target=lambda: box.setdefault("result", vs_new.rebuild()))
    worker.start()
    assert blocking.started.wait(5)

    _write(tmp_path, "a.txt", "最终内容：滤网十二个月。\n")
    blocking.gate.set()
    worker.join(10)

    result = box["result"]
    assert result.status == "abandoned" and not result.published
    docs = vs.search_with_scores("滤网")
    assert any("旧内容" in d.page_content for d in docs)
    assert all("最终内容" not in d.page_content for d in docs)
    assert vs.generation_status()["active_generation"] == first.generation


def test_cas_activation_rejects_late_build(tmp_path):
    store = GenerationStore(str(tmp_path / "gen.db"))

    def make_ready(build_id):
        generation = store.create_generation(
            build_id=build_id, collection_prefix="c_", process_fingerprint="fp",
            embedding_id="fake", embedding_dim=2, source_root=str(tmp_path),
            build_generation=1,
        )
        store.finish_generation(
            generation=generation, build_id=build_id, document_count=0, chunk_count=0,
            reused_chunk_count=0, embedded_chunk_count=0, documents=[],
        )
        return generation

    g1 = make_ready("b1")
    g2 = make_ready("b2")
    g3 = make_ready("b3")
    assert store.activate_generation(expected_generation=None, generation=g1, build_id="b1")
    assert store.activate_generation(expected_generation=g1, generation=g2, build_id="b2")
    assert store.get_active()[0] == g2

    # 晚完成的旧构建（期望指针仍是 g1）不得覆盖当前 g2
    assert not store.activate_generation(expected_generation=g1, generation=g3, build_id="b3")
    assert store.get_active()[0] == g2


def test_retention_limit_refuses_and_cleanup_is_explicit(monkeypatch, tmp_path):
    _write(tmp_path, "a.txt", "滤网内容第一版。\n")
    vs = _make_vs(monkeypatch, tmp_path, FakeEmbeddings(), max_retained_generations=2)
    first = vs.rebuild()
    _write(tmp_path, "a.txt", "滤网内容第二版。\n")
    second = vs.rebuild()
    assert second.published

    _write(tmp_path, "a.txt", "滤网内容第三版。\n")
    with pytest.raises(RetentionLimitError):
        vs.rebuild()
    status = vs.generation_status()
    assert status["active_generation"] == second.generation
    docs = vs.search_with_scores("滤网")
    assert any("第二版" in d.page_content for d in docs), "达到上限时活动索引保持不变"

    plan = vs.cleanup_generations(force=False, keep_previous=0)
    assert plan["deleted"] == [] and plan["maintenance_required"]
    names = {c.name for c in vs.chroma_client.list_collections()}
    assert first.collection_name in names, "未显式维护时不得删除集合"

    cleaned = vs.cleanup_generations(force=True, keep_previous=0)
    assert first.collection_name in {item["collection"] for item in cleaned["deleted"]}
    names = {c.name for c in vs.chroma_client.list_collections()}
    assert first.collection_name not in names
    assert vs.generation_status()["retained_generations"] == 1

    third = vs.rebuild()
    assert third.published, "清理后可继续构建"


def test_rag_and_directed_retrieval_use_active_generation(monkeypatch, tmp_path):
    _write(tmp_path, "故障排除.txt", "旧版本：吸力下降请更换滤网。\n")
    vs = _make_vs(monkeypatch, tmp_path, FakeEmbeddings())

    from agent.knowledge_agent import KnowledgeAgent
    from rag.rag_service import RagSummarizeService
    from rag.reranker import NoopReranker

    # 只验证检索链路走活动代号：跳过真实 LCEL 链与重排模型
    rag = RagSummarizeService.__new__(RagSummarizeService)
    rag.vector_store = vs
    rag.reranker = NoopReranker()
    rag.confidence_threshold = 0.0
    rag._invoke_chain = lambda query, context: "回答"
    vs.rebuild()

    _write(tmp_path, "故障排除.txt", "新版本：吸力下降请先清理尘盒再检查滤网。\n")
    rebuilt = vs.rebuild()
    assert rebuilt.published

    result = rag.rag_with_sources("吸力下降怎么办")
    assert result["sources"]
    assert any(s["document"] == "故障排除.txt" for s in result["sources"])

    context = KnowledgeAgent(rag_service=rag).search_troubleshooting_strict("吸力下降")
    assert "新版本" in context
    assert "旧版本" not in context, "定向 source_file 检索必须使用活动代号"


def test_legacy_collection_adopted_before_first_generation(monkeypatch, tmp_path):
    _write(tmp_path, "legacy.txt", "滤网清洁：每月清理一次。\n")
    vs = _make_vs(monkeypatch, tmp_path, FakeEmbeddings())
    vs.vector_store.add_documents([
        Document(
            page_content="滤网清洁：每月清理一次。",
            metadata={"source_file": "legacy.txt", "chunk_index": 0, "page": -1},
        )
    ])

    docs = vs.search_with_scores("滤网")
    assert docs, "首次构建前旧集合仍可检索"
    status = vs.generation_status()
    assert status["active_generation"] == 1
    assert status["active_collection"] == "agent"

    result = vs.rebuild()
    assert result.published and result.active_before == 1
    assert result.embedded_documents == ["legacy.txt"], "旧库向量不可证明可复用，首次构建全量计算"
    assert any(g["legacy"] for g in vs.generation_status()["generations"])


def test_build_lock_is_exclusive_across_builders(monkeypatch, tmp_path):
    """构建互斥：已有构建锁时显式 BUSY，不排队、不合并；释放后可重新构建。"""
    from rag.kb_generation import BuildBusyError

    _write(tmp_path, "a.txt", "滤网内容。\n")
    vs = _make_vs(monkeypatch, tmp_path, FakeEmbeddings())
    vs.generation_store.acquire_build("holder", 60)
    try:
        with pytest.raises(BuildBusyError):
            vs.rebuild()
    finally:
        vs.generation_store.release_build("holder")

    result = vs.rebuild()
    assert result.published


def test_empty_knowledge_base_publishes_explicitly(monkeypatch, tmp_path):
    """空知识库是显式合法的发布：构建成功、检索返回空，不做删库重建。"""
    vs = _make_vs(monkeypatch, tmp_path, FakeEmbeddings())
    empty = vs.rebuild()
    assert empty.published and empty.document_count == 0 and empty.chunk_count == 0
    assert vs.search_with_scores("任意问题") == []

    _write(tmp_path, "a.txt", "滤网每三个月更换。\n")
    assert vs.rebuild().published
    _remove(tmp_path, "a.txt")
    cleared = vs.rebuild()
    assert cleared.published and cleared.document_count == 0
    assert vs.search_with_scores("滤网 更换") == [], "删除唯一文档后新代为合法的空索引"


def test_cleanup_skips_collection_with_active_reader(monkeypatch, tmp_path):
    """在途读者存在时不删该集合（进程内引用计数兜底）。"""
    _write(tmp_path, "a.txt", "滤网第一版。\n")
    vs = _make_vs(monkeypatch, tmp_path, FakeEmbeddings())
    first = vs.rebuild()
    _write(tmp_path, "a.txt", "滤网第二版。\n")
    assert vs.rebuild().published

    vs._readers[first.collection_name] = 1
    try:
        plan = vs.cleanup_generations(force=True, keep_previous=0)
    finally:
        vs._readers[first.collection_name] = 0
    assert any(item["reason"] == "in_use" for item in plan["skipped"])
    names = {c.name for c in vs.chroma_client.list_collections()}
    assert first.collection_name in names, "有在途读者时不得删除旧集合"

    cleaned = vs.cleanup_generations(force=True, keep_previous=0)
    assert first.collection_name in {item["collection"] for item in cleaned["deleted"]}
