"""影子索引构建与无空窗发布（在现有 VectorStoreService / RAG 链路上生效）。

核心不变量：
    1. 构建期旧代继续对外服务：新代写在独立 Chroma collection（`agent_gen_<n>`），
       校验通过前不改活动指针，因此不存在「删库重建」造成的空窗；
    2. 发布是短 SQLite 事务 CAS：只有指针仍等于构建开始时的代号才切换，
       晚完成的旧构建不能覆盖新版本；
    3. 未改文档优先复用上一代向量（受支持的公开读取接口 + 指纹/维度/块数校验），
       任一校验不通过就退回重新 Embedding（正确性优先，成本可解释）；
    4. 解析 / Embedding / 写入 / 校验失败、或构建前后源文件变化 → 不发布，
       活动旧版继续服务；失败记录与半成品代号可被识别并由维护清理显式删除；
    5. 单应用进程、单机、小知识库规模；不引入中间件，不声称分布式原子事务。

改写语义：
    - 新增 / 修改：重新切分 + 重新 Embedding；
    - 删除：新代里不写入（旧代保留，清理需显式维护命令）；
    - 未变：复用上一代向量；
    - 读取失败（不稳定 / 解析失败）：沿用上一代向量，不因一次读取失败丢内容。
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sys
import threading
import uuid
from dataclasses import dataclass, field

from langchain_core.documents import Document

from rag.kb_generation import (
    STATUS_ABANDONED,
    STATUS_BUILDING,
    STATUS_DELETED,
    STATUS_FAILED,
    STATUS_READY,
    BuildBusyError,
    BuildCancelledError,
    RetentionLimitError,
    check_build_cancelled,
)
from rag.kb_manifest import (
    STATUS_ADDED,
    STATUS_MODIFIED,
    STATUS_READ_FAILED,
    STATUS_REJECTED,
    STATUS_UNCHANGED,
    KnowledgeManifest,
    SourceSnapshotChangedError,
    build_process_fingerprint,
    describe_processing,
    parse_snapshot_document,
    read_stable_snapshot,
    scan_knowledge_base,
    sha256_hex,
    verify_source_snapshot,
)
from rag.kb_manifest import (
    STATUS_DELETED as SCAN_DELETED,
)
from utils.logger_handler import log_safe_text, logger, safe_exception_fields
from utils.path_tool import get_abs_path

BUILD_STATUS_PUBLISHED = "published"
BUILD_STATUS_FAILED = "failed"
BUILD_STATUS_ABANDONED = "abandoned"
BUILD_STATUS_CANCELLED = "cancelled"
# 扫描后确认无增删改：不新建代号、不重复 Embedding，活动索引保持不变
BUILD_STATUS_NO_CHANGES = "no_changes"

DEFAULT_COLLECTION_PREFIX = "agent_gen_"
DEFAULT_MAX_RETAINED = 4
DEFAULT_MAX_TOTAL_CHUNKS = 50000
DEFAULT_BUILD_LOCK_STALE_SECONDS = 1800
DEFAULT_KEEP_PREVIOUS = 1
DIM_PROBE_TEXT = "__kb_embedding_dim_probe__"


@dataclass
class BuildResult:
    status: str
    build_id: str
    generation: int | None = None
    collection_name: str = ""
    scan_generation: int | None = None
    active_before: int | None = None
    active_after: int | None = None
    document_count: int = 0
    chunk_count: int = 0
    reused_chunk_count: int = 0
    embedded_chunk_count: int = 0
    counts: dict = field(default_factory=dict)
    reused_documents: list = field(default_factory=list)
    embedded_documents: list = field(default_factory=list)
    carried_documents: list = field(default_factory=list)
    deleted_documents: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    phase: str = ""
    note: str = ""
    error: str = ""

    @property
    def published(self) -> bool:
        return self.status == BUILD_STATUS_PUBLISHED

    @property
    def changed(self) -> bool:
        """本次是否实际发布了新代（no_changes 不算变化）。"""
        return self.status == BUILD_STATUS_PUBLISHED

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "published": self.published,
            "changed": self.changed,
            "build_id": self.build_id,
            "generation": self.generation,
            "collection_name": self.collection_name,
            "scan_generation": self.scan_generation,
            "active_before": self.active_before,
            "active_after": self.active_after,
            "document_count": self.document_count,
            "chunk_count": self.chunk_count,
            "reused_chunk_count": self.reused_chunk_count,
            "embedded_chunk_count": self.embedded_chunk_count,
            "counts": self.counts,
            "reused_documents": self.reused_documents,
            "embedded_documents": self.embedded_documents,
            "carried_documents": self.carried_documents,
            "deleted_documents": self.deleted_documents,
            "warnings": self.warnings,
            "phase": self.phase,
            "note": self.note,
            "error": self.error,
        }


def _sync_settings(settings: dict) -> dict:
    return dict((settings or {}).get("kb_sync") or {})


def _resolve_dir(value: str) -> str:
    return value if os.path.isabs(value) else get_abs_path(value)


def _manifest_db_path(settings: dict) -> str:
    sync = _sync_settings(settings)
    configured = str(sync.get("manifest_db") or "data/kb_manifest.db")
    return _resolve_dir(configured)


def _scratch_dir(settings: dict) -> str | None:
    value = _sync_settings(settings).get("scratch_dir") or ""
    return _resolve_dir(str(value)) if value else None
class StaleSourceError(Exception):
    """构建期间源文件已变化：本次构建结果作废，不发布。"""


class VerificationError(Exception):
    """新代校验失败（块数 / 维度 / 覆盖不匹配）：不发布。"""


class BudgetExceededError(Exception):
    """分块总量超过配置上限：拒绝构建，保留活动索引。"""


class SourceUnavailableError(Exception):
    """源目录不可用或没有任何可读文档：拒绝发布，避免把「读不到」当成「知识库被清空」。

    与「空知识库」区分：源目录存在且完整枚举、确实没有文件时，空索引是合法发布；
    根目录缺失、任一目录枚举失败，或扫描到文档却一块也没构建出来时保留旧代。
    """


class _ShadowBuilder:
    def __init__(self, vector_store, build_id: str, on_phase=None, skip_unchanged: bool = True,
                 cancel_event: threading.Event | None = None):
        self.vs = vector_store
        self.build_id = build_id
        self.on_phase = on_phase
        self.skip_unchanged = skip_unchanged
        self.cancel_event = cancel_event
        self.publication_lock = getattr(cancel_event, "publication_lock", None) or contextlib.nullcontext()
        self.embedding_id = vector_store.embedding_identity()
        self._previous_embedding_compatible = False
        self.settings = dict(getattr(vector_store, "settings", {}) or {})
        self.rag_settings = dict(getattr(vector_store, "rag_settings", {}) or {})
        self.sync = _sync_settings(self.settings)
        self.store = vector_store.generation_store
        self.client = vector_store.chroma_client
        self.embedding = vector_store.embedding_function
        self.splitter = vector_store.spliter
        self.data_dir = _resolve_dir(str(self.settings.get("data_path", "data")))
        self.prefix = str(self.sync.get("collection_prefix") or DEFAULT_COLLECTION_PREFIX)
        self.max_retained = int(self.sync.get("max_retained_generations", DEFAULT_MAX_RETAINED))
        self.max_chunks = int(self.sync.get("max_total_chunks", DEFAULT_MAX_TOTAL_CHUNKS))
        self.lock_stale = float(
            self.sync.get("build_lock_stale_seconds", DEFAULT_BUILD_LOCK_STALE_SECONDS)
        )
        self.read_retries = int(self.sync.get("read_retries", 3))
        self.retry_interval = float(self.sync.get("retry_interval_seconds", 0.05))
        self.scratch = _scratch_dir(self.settings)
        self.result = BuildResult(status=BUILD_STATUS_FAILED, build_id=build_id)
        self.dim = 0
        self._written = 0
        self._collection = None

    # ------------------------------------------------------------ 入口
    def run(self) -> BuildResult:
        try:
            return self._run()
        except (BuildBusyError, RetentionLimitError):
            raise
        except Exception as e:  # noqa: BLE001 - 所有构建期失败都必须收敛为「不发布」
            self._mark_failed(e)
            return self.result

    def _run(self) -> BuildResult:
        self.store.mark_stale_builds(self.lock_stale)
        active = self.store.get_active()
        active_before = active[0] if active else None
        self.result.active_before = active_before
        self.result.active_after = active_before

        self._phase("probing_embedding")
        self.dim = len(self.embedding.embed_query(DIM_PROBE_TEXT))
        processing = describe_processing(
            chroma_settings=self.settings,
            rag_settings=self.rag_settings,
            embedding_id=self.embedding_id,
            embedding_dim=self.dim,
            allowed_types=self.settings.get("allow_knowledge_file_type") or ("txt", "pdf"),
        )
        fingerprint = build_process_fingerprint(processing)
        self.process_fingerprint = fingerprint
        self.allowed_types = tuple(processing["allowed_types"])
        self._check_cancelled()

        self._phase("scanning")
        manifest = KnowledgeManifest(_manifest_db_path(self.settings))
        try:
            report = scan_knowledge_base(
                self.data_dir,
                manifest,
                fingerprint,
                allowed_types=tuple(processing["allowed_types"]),
                read_retries=self.read_retries,
                retry_interval=self.retry_interval,
                scratch_dir=self.scratch,
                cancel_event=self.cancel_event,
            )
        finally:
            manifest.close()

        self.result.scan_generation = report.generation
        counts = report.counts()
        self.result.counts = counts
        if not report.complete:
            self.result.warnings.append("incomplete_enumeration: 本次不发布，保留活动代")
            raise SourceUnavailableError("incomplete_source_enumeration")
        self._check_cancelled()

        # 扫描清单可以领先于活动代；只有活动代逐文档的内容和处理指纹一致才可跳过。
        if self.skip_unchanged and self._try_skip_unchanged(report, active_before, fingerprint):
            return self.result

        retained = self.store.retained_collection_count()
        if retained >= self.max_retained:
            raise RetentionLimitError(
                f"retained generations {retained} >= max {self.max_retained}"
            )
        self._phase("building")
        generation = self.store.create_generation(
            build_id=self.build_id,
            collection_prefix=self.prefix,
            process_fingerprint=fingerprint,
            embedding_id=processing["embedding"].get("id"),
            embedding_dim=self.dim,
            source_root=self.data_dir,
            build_generation=report.generation,
            note=report.note,
        )
        self.result.generation = generation
        record = self.store.get(generation) or {}
        collection_name = record.get("collection_name") or f"{self.prefix}{generation}"
        self.result.collection_name = collection_name

        collection = self.client.create_collection(
            name=collection_name, metadata={"hnsw:space": "cosine"}
        )

        prev_records: dict = {}
        prev_collection = None
        prev_reusable = False
        if active_before is not None:
            prev = self.store.get(active_before) or {}
            prev_records = self.store.documents(active_before)
            self._previous_embedding_compatible = bool(
                prev.get("reusable")
                and prev.get("embedding_id") == self.embedding_id
                and prev.get("embedding_dim") == self.dim
            )
            prev_reusable = self._previous_embedding_compatible
            if prev.get("collection_name"):
                try:
                    prev_collection = self.client.get_collection(prev["collection_name"])
                except Exception:
                    self.result.warnings.append("previous_collection_missing")

        doc_rows = self._build_documents(
            report, collection, prev_records, prev_collection, prev_reusable,
            fingerprint,
        )
        # 扫描到应当存在的文档，却没有构建出任何块（例如全部解析失败/全部沿用失败/切分为空）：
        # 发布空索引等于静默清空知识库，这里显式失败并保留活动旧代。
        if sum(int(row["chunk_count"]) for row in doc_rows) == 0:
            expected = [
                e for e in report.entries
                if e.status in (STATUS_ADDED, STATUS_MODIFIED, STATUS_UNCHANGED, STATUS_READ_FAILED)
            ]
            if expected:
                raise SourceUnavailableError(
                    f"no readable documents: {len(expected)} scanned, 0 chunks built"
                )
        self._phase("verifying")
        self._verify(collection, doc_rows)

        total = sum(int(row["chunk_count"]) for row in doc_rows)
        reused = sum(int(row["chunk_count"]) for row in doc_rows if row.get("reused"))
        carried = sum(int(row["chunk_count"]) for row in doc_rows if row.get("carried_over"))
        self.result.document_count = len(doc_rows)
        self.result.chunk_count = total
        self.result.reused_chunk_count = reused + carried
        self.result.embedded_chunk_count = total - reused - carried

        self.store.finish_generation(
            generation=generation,
            build_id=self.build_id,
            document_count=len(doc_rows),
            chunk_count=total,
            # 沿用上一代的块也算复用（内容是上一成功版本），保证 复用 + 重算 = 总块数
            reused_chunk_count=reused + carried,
            embedded_chunk_count=total - reused - carried,
            documents=doc_rows,
            note=report.note,
        )

        self._phase("publishing")
        with self.publication_lock:
            self._check_cancelled()
            self._verify_sources(report)
            self._check_cancelled()
            activated = self.store.activate_generation(
                expected_generation=active_before, generation=generation, build_id=self.build_id,
                cancel_event=self.cancel_event,
            )
            if activated:
                self.result.status = BUILD_STATUS_PUBLISHED
                self.result.active_after = generation
                self.result.phase = "done"
        if activated:
            logger.info({
                "event": "kb_generation_published",
                "build_id": self.build_id,
                "generation": generation,
                "active_before": active_before,
                "document_count": len(doc_rows),
                "chunk_count": total,
                "reused_chunk_count": reused,
            })
        else:
            current = self.store.get_active()
            self.result.active_after = current[0] if current else None
            self.result.status = BUILD_STATUS_ABANDONED
            self.result.note = "cas_failed: 期间已有更新的版本生效，本次结果不发布"
            self.result.phase = "abandoned"
            self.store.fail_generation(
                generation, self.build_id, "cas_failed_superseded", status=STATUS_ABANDONED
            )
            logger.warning({
                "event": "kb_generation_abandoned",
                "build_id": self.build_id,
                "generation": generation,
                "active_after": self.result.active_after,
            })
        return self.result

    # ------------------------------------------------------------ 阶段与空转短路
    def _check_cancelled(self) -> None:
        check_build_cancelled(self.cancel_event)

    def _verify_sources(self, report) -> None:
        try:
            verify_source_snapshot(
                report, allowed_types=self.allowed_types, read_retries=self.read_retries,
                retry_interval=self.retry_interval, scratch_dir=self.scratch,
                cancel_event=self.cancel_event,
            )
        except SourceSnapshotChangedError as exc:
            raise StaleSourceError(str(exc)) from exc

    def _phase(self, name: str) -> None:
        """记录构建阶段；进度回调失败不影响构建本身。"""
        self._check_cancelled()
        self.result.phase = name
        if self.on_phase is not None:
            with contextlib.suppress(Exception):
                self.on_phase(name)
        self._check_cancelled()

    def _collection_exists(self, name: str) -> bool:
        try:
            self.client.get_collection(name)
            return True
        except Exception:
            return False

    def _try_skip_unchanged(self, report, active_before: int | None, fingerprint: str) -> bool:
        """仅活动代已包含本次全部成功快照且没有读取失败时返回 no_changes。"""
        if active_before is None or report.counts().get(STATUS_READ_FAILED):
            return False
        observed = {
            e.document_id: e for e in report.entries
            if e.status in (STATUS_ADDED, STATUS_MODIFIED, STATUS_UNCHANGED)
        }

        record = self.store.get(active_before) or {}
        if not record.get("reusable") or record.get("process_fingerprint") != fingerprint:
            return False
        name = str(record.get("collection_name") or "")
        if not name or not self._collection_exists(name):
            return False
        published = self.store.documents(active_before)
        if set(published) != set(observed):
            return False
        for doc_id, entry in observed.items():
            row = published[doc_id]
            if (row["content_hash"] != entry.content_hash
                    or row["process_fingerprint"] != fingerprint or row.get("carried_over")):
                return False
        self._verify_sources(report)
        self._check_cancelled()

        self.result.status = BUILD_STATUS_NO_CHANGES
        self.result.generation = active_before
        self.result.active_after = active_before
        self.result.collection_name = name
        self.result.document_count = int(record.get("document_count") or 0)
        self.result.chunk_count = int(record.get("chunk_count") or 0)
        self.result.reused_chunk_count = self.result.chunk_count
        self.result.embedded_chunk_count = 0
        self.result.phase = "done"
        self.result.note = "no_changes: 未新建代号"
        logger.info({
            "event": "kb_generation_no_changes",
            "build_id": self.build_id,
            "generation": active_before,
            "document_count": self.result.document_count,
        })
        return True

    # ------------------------------------------------------------ 文档级构建
    def _build_documents(self, report, collection, prev_records,
                         prev_collection, prev_reusable, fingerprint) -> list[dict]:
        self._collection = collection
        doc_rows: list[dict] = []
        for entry in sorted(report.entries, key=lambda e: e.document_id):
            self._check_cancelled()
            if entry.status == STATUS_REJECTED:
                self.result.warnings.append(f"rejected: {entry.document_id}")
                continue
            if entry.status == SCAN_DELETED:
                self.result.deleted_documents.append(entry.document_id)
                continue
            if entry.status == STATUS_READ_FAILED:
                row = self._carry_over(entry.document_id, entry.source_file, prev_records,
                                       prev_collection, self.dim)
                if row:
                    doc_rows.append(row)
                    self.result.carried_documents.append(entry.document_id)
                else:
                    self.result.warnings.append(f"read_failed_without_previous: {entry.document_id}")
                continue

            reuse_row = None
            if prev_reusable and prev_collection is not None:
                prev = prev_records.get(entry.document_id)
                if (prev and prev["content_hash"] == entry.content_hash
                        and prev["process_fingerprint"] == fingerprint):
                    reuse_row = self._reuse(
                        entry.document_id, entry.source_file, entry.content_hash,
                        fingerprint, int(prev["chunk_count"]), prev_collection, collection,
                        carried=False,
                    )
                    if reuse_row is None:
                        self.result.warnings.append(f"reuse_fallback: {entry.document_id}")

            if reuse_row:
                doc_rows.append(reuse_row)
                self.result.reused_documents.append(entry.document_id)
            else:
                doc_rows.append(self._embed(
                    entry, collection, fingerprint
                ))
                self.result.embedded_documents.append(entry.document_id)

        return doc_rows
    # ------------------------------------------------------------ 向量复用 / 写入
    def _fetch_chunks(self, prev_collection, document_id: str, expected_count: int):
        """通过 chromadb 公开 get() 读取上一代向量；任一校验失败返回 None（退回重算）。"""
        try:
            res = prev_collection.get(
                where={"document_id": document_id},
                include=["documents", "embeddings", "metadatas"],
            )
        except Exception:
            return None
        ids = list(res.get("ids") or [])
        if not ids or len(ids) != expected_count:
            return None
        docs = list(res.get("documents") or [])
        metas = list(res.get("metadatas") or [{} for _ in ids])
        embs = res.get("embeddings")
        if embs is None or len(embs) != len(ids):
            return None
        items = []
        for i, chunk_id in enumerate(ids):
            emb = embs[i]
            if emb is None:
                return None
            values = [float(x) for x in emb]
            if len(values) != self.dim:
                return None
            meta = dict(metas[i] or {})
            if meta.get("document_id") not in (None, document_id):
                return None
            items.append({
                "id": chunk_id,
                "text": docs[i] if i < len(docs) else "",
                "embedding": values,
                "metadata": meta,
            })
        items.sort(key=lambda it: _chunk_index(it["metadata"]))
        return items

    def _reuse(self, document_id: str, source_file: str, content_hash: str,
               fingerprint: str, expected_count: int, prev_collection, collection,
               carried: bool):
        items = self._fetch_chunks(prev_collection, document_id, expected_count)
        if not items:
            return None
        ids, texts, embeddings, metas = [], [], [], []
        for index, item in enumerate(items):
            meta = dict(item["metadata"])
            meta.update({
                "document_id": document_id,
                "source_file": source_file,
                "chunk_index": index,
                "content_hash": content_hash,
            })
            meta.setdefault("page", -1)
            ids.append(item["id"])
            texts.append(item["text"])
            embeddings.append(item["embedding"])
            metas.append(meta)
        self._write_chunks(collection, ids, embeddings, texts, metas)
        return {
            "document_id": document_id,
            "source_file": source_file,
            "content_hash": content_hash,
            "process_fingerprint": fingerprint,
            "chunk_count": len(ids),
            "reused": not carried,
            "carried_over": carried,
        }

    def _carry_over(self, document_id: str, source_file: str, prev_records: dict,
                    prev_collection, dim: int):
        """读取失败 / 解析为空的文档：沿用上一代向量（内容回退为上一成功版本）。"""
        self._check_cancelled()
        prev = prev_records.get(document_id)
        if not prev or int(prev["chunk_count"]) <= 0:
            return None
        if (not self._previous_embedding_compatible
                or prev["process_fingerprint"] != self.process_fingerprint):
            raise VerificationError(f"incompatible_embedding_carry_over: {document_id}")
        if prev_collection is None:
            raise VerificationError(f"previous_collection_unavailable: {document_id}")
        row = self._reuse(
            document_id, source_file, prev["content_hash"], prev["process_fingerprint"],
            int(prev["chunk_count"]), prev_collection, self._collection, carried=True,
        )
        if row is None:
            raise VerificationError(f"previous_vectors_unavailable: {document_id}")
        return row

    def _embed(self, entry, collection, fingerprint: str) -> dict:
        self._check_cancelled()
        path = os.path.join(self.data_dir, entry.document_id.replace("/", os.sep))
        data = read_stable_snapshot(
            path, retries=self.read_retries, interval=self.retry_interval
        )
        if sha256_hex(data) != entry.content_hash:
            raise StaleSourceError(f"source changed during build: {entry.document_id}")

        file_type = os.path.splitext(entry.source_file)[1].lstrip(".").lower() or "txt"
        documents: list[Document] = parse_snapshot_document(
            file_type, data, scratch_dir=self.scratch
        )
        split = self.splitter.split_documents(documents)

        ids, texts, metas = [], [], []
        for doc in split:
            text = doc.page_content
            if not text or not text.strip():
                continue
            try:
                page = int(doc.metadata.get("page", -1))
            except (TypeError, ValueError):
                page = -1
            index = len(texts)
            ids.append(hashlib.sha1(
                f"{entry.document_id}|{index}|{entry.content_hash}".encode()
            ).hexdigest())
            texts.append(text)
            metas.append({
                "document_id": entry.document_id,
                "source_file": entry.source_file,
                "file_type": file_type,
                "chunk_index": index,
                "page": page,
                "content_hash": entry.content_hash,
            })

        self._check_cancelled()
        embeddings = self.embedding.embed_documents(texts) if texts else []
        self._check_cancelled()
        if len(embeddings) != len(texts):
            raise VerificationError("embedding count mismatch")
        for vector in embeddings:
            if vector is None or len(vector) != self.dim:
                raise VerificationError("embedding dimension mismatch")
        self._write_chunks(collection, ids, embeddings, texts, metas)
        return {
            "document_id": entry.document_id,
            "source_file": entry.source_file,
            "content_hash": entry.content_hash,
            "process_fingerprint": fingerprint,
            "chunk_count": len(ids),
            "reused": False,
            "carried_over": False,
        }

    def _write_chunks(self, collection, ids, embeddings, texts, metas, batch_size: int = 128):
        if self._written + len(ids) > self.max_chunks:
            raise BudgetExceededError(
                f"chunk budget exceeded: {self._written + len(ids)} > {self.max_chunks}"
            )
        for start in range(0, len(ids), batch_size):
            self._check_cancelled()
            end = start + batch_size
            collection.add(
                ids=ids[start:end],
                embeddings=embeddings[start:end],
                documents=texts[start:end],
                metadatas=metas[start:end],
            )
        self._written += len(ids)

    # ------------------------------------------------------------ 校验与失败收敛
    def _verify(self, collection, doc_rows: list[dict]) -> None:
        expected = sum(int(row["chunk_count"]) for row in doc_rows)
        actual = int(collection.count())
        if actual != expected:
            raise VerificationError(f"chunk count mismatch: {actual} != {expected}")

        for row in doc_rows:
            res = collection.get(
                where={"document_id": row["document_id"]}, include=["embeddings"]
            )
            ids = res.get("ids") or []
            if len(ids) != int(row["chunk_count"]):
                raise VerificationError(f"document chunk count mismatch: {row['document_id']}")
            embeddings = res.get("embeddings")
            if embeddings is None:
                embeddings = []
            for emb in embeddings:
                if emb is None or len(emb) != self.dim:
                    raise VerificationError("stored embedding dimension mismatch")

    def _mark_failed(self, exc: Exception) -> None:
        if self.result.published:
            # CAS 已提交后，取消或日志/进度错误不能把已生效的版本误报成失败。
            return
        cancelled = isinstance(exc, BuildCancelledError)
        abandoned = cancelled or isinstance(exc, StaleSourceError)
        self.result.status = (BUILD_STATUS_CANCELLED if cancelled else
                              BUILD_STATUS_ABANDONED if abandoned else BUILD_STATUS_FAILED)
        self.result.phase = self.result.status
        self.result.error = type(exc).__name__
        self.result.note = log_safe_text(str(exc))[:200]
        if self.result.generation is not None:
            with contextlib.suppress(Exception):
                self.store.fail_generation(
                    self.result.generation,
                    self.build_id,
                    f"{type(exc).__name__}:{self.result.note}"[:300],
                    status=STATUS_ABANDONED if abandoned else STATUS_FAILED,
                )
        logger.error({
            "event": "kb_generation_failed",
            "build_id": self.build_id,
            "generation": self.result.generation,
            "collection_name": self.result.collection_name,
            **safe_exception_fields(exc),
        })


def _chunk_index(metadata: dict) -> int:
    try:
        return int(metadata.get("chunk_index", 0))
    except (TypeError, ValueError):
        return 0

# ---------------------------------------------------------------- 对外入口
def build_generation(vector_store, *, build_id: str | None = None,
                     skip_unchanged: bool = True, on_phase=None,
                     cancel_event: threading.Event | None = None) -> BuildResult:
    """构建一代影子索引并在校验通过后 CAS 发布。

    :param skip_unchanged: 扫描无增删改且活动代可复用时直接返回 `no_changes`，
        不新建代号、不重复 Embedding（上传/删除/手动/轮询共用同一入口）。
    :param on_phase: 可选阶段回调（scanning / building / verifying / publishing / done），
        只用于作业状态展示，异常不影响构建。
    :param cancel_event: 取消信号；读取/构建/发布前检查，取消返回 status=cancelled。
        无法中断正在执行的第三方解析/Embedding 调用，返回后仍会检查并禁止发布。
        若事件带 publication_lock 属性，取消方须持此锁 set()，构建方持同锁完成最终
        源核验、取消检查和 CAS 提交。取消先取得锁则不发布，CAS 先提交则保持 published。
        普通 Event 无此属性时用 nullcontext，仅提供协作检查，不保证检查与提交严格排序。
    :return: BuildResult；`published=False` 表示本次未发布新代（旧活动版继续服务）。
    :raises BuildBusyError: 已有构建进行中（显式 BUSY，不排队）
    :raises RetentionLimitError: 保留代号或分块总量达到上限（活动索引保持不变）
    """
    build_id = build_id or uuid.uuid4().hex[:12]
    builder = _ShadowBuilder(
        vector_store, build_id, on_phase=on_phase, skip_unchanged=skip_unchanged,
        cancel_event=cancel_event,
    )
    maintenance_lock = vector_store.generation_maintenance_lock
    if not maintenance_lock.acquire(blocking=False):
        raise BuildBusyError("build or maintenance already running")
    try:
        builder.store.acquire_build(build_id, builder.lock_stale)
        try:
            return builder.run()
        finally:
            builder.store.release_build(build_id)
    finally:
        maintenance_lock.release()


def cleanup_generations(vector_store, *, keep_previous: int = DEFAULT_KEEP_PREVIOUS,
                        force: bool = False, is_in_use=None) -> dict:
    """维护清理：删除「非活动且超出保留数量」的旧集合。

    默认不删除（返回 maintenance_required），因为单机多进程时无法证明没有在途读者；
    停服维护时显式 `force=True`。`is_in_use(collection_name)` 由应用注入，
    用进程内读者引用计数兜底，正在被查询的集合不删。
    """
    if not force:
        return _cleanup_generations(
            vector_store, keep_previous=keep_previous, force=False, is_in_use=is_in_use
        )
    maintenance_lock = vector_store.generation_maintenance_lock
    if not maintenance_lock.acquire(blocking=False):
        raise BuildBusyError("build or maintenance already running")
    owner = f"cleanup-{uuid.uuid4().hex}"
    store = vector_store.generation_store
    try:
        store.acquire_build(owner, DEFAULT_BUILD_LOCK_STALE_SECONDS)
        try:
            with vector_store.generation_resource_lock:
                return _cleanup_generations(
                    vector_store, keep_previous=keep_previous, force=True, is_in_use=is_in_use
                )
        finally:
            store.release_build(owner)
    finally:
        maintenance_lock.release()


def _cleanup_generations(vector_store, *, keep_previous: int, force: bool, is_in_use) -> dict:
    store = vector_store.generation_store
    client = vector_store.chroma_client
    active = store.get_active()
    active_generation = active[0] if active else None

    removable = [
        rec for rec in store.records()
        if rec["generation"] != active_generation
        and rec["status"] not in (STATUS_DELETED, STATUS_BUILDING, STATUS_READY)
    ]
    removable.sort(key=lambda r: r["generation"], reverse=True)
    candidates = removable[max(0, int(keep_previous)):]

    result = {
        "active_generation": active_generation,
        "deleted": [],
        "skipped": [],
        "maintenance_required": not force,
    }
    if not force:
        result["skipped"] = [
            {"generation": r["generation"], "collection": r["collection_name"],
             "reason": "maintenance_required"}
            for r in candidates
        ]
        return result

    for record in candidates:
        name = record["collection_name"]
        if (vector_store.is_collection_in_use(name)
                or (is_in_use is not None and is_in_use(name))):
            result["skipped"].append(
                {"generation": record["generation"], "collection": name, "reason": "in_use"}
            )
            continue
        try:
            client.delete_collection(name)
        except Exception as exc:
            result["skipped"].append({
                "generation": record["generation"], "collection": name,
                "reason": "delete_failed", "error": type(exc).__name__,
            })
            continue
        store.mark_collection_removed(record["generation"], "cleanup")
        result["deleted"].append(
            {"generation": record["generation"], "collection": name}
        )
    return result


def generation_status(vector_store) -> dict:
    """活动代号与全部代号的只读状态（供 CLI / 运维排查）。"""
    store = vector_store.generation_store
    active = store.get_active()
    active_generation = active[0] if active else None
    records = store.records()
    active_record = next((r for r in records if r["generation"] == active_generation), None)
    return {
        "active_generation": active_generation,
        "active_collection": active[1] if active else None,
        "active_document_count": (active_record or {}).get("document_count", 0),
        "active_chunk_count": (active_record or {}).get("chunk_count", 0),
        "retained_generations": store.retained_collection_count(),
        "generations": [
            {
                "generation": r["generation"],
                "status": r["status"],
                "collection": r["collection_name"],
                "documents": r["document_count"],
                "chunks": r["chunk_count"],
                "reused_chunks": r["reused_chunk_count"],
                "embedded_chunks": r["embedded_chunk_count"],
                "legacy": bool(r["legacy"]),
                "activated_at": r["activated_at"],
                "created_at": r["created_at"],
                "note": r["note"] or "",
                "error": r["error"] or "",
            }
            for r in records
        ],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="知识库影子索引构建 / 状态 / 维护清理")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--build", action="store_true", help="扫描源目录、构建新代并校验发布")
    action.add_argument("--status", action="store_true", help="打印活动代号与全部代号状态")
    action.add_argument("--cleanup", action="store_true", help="删除超出保留数量的旧集合")
    parser.add_argument("--keep-previous", type=int, default=DEFAULT_KEEP_PREVIOUS,
                        help="保留多少个非活动旧代（默认 1）")
    parser.add_argument("--force", action="store_true", help="维护清理必须显式确认（停服执行）")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = parser.parse_args(argv)

    from rag.vector_store import VectorStoreService

    vs = VectorStoreService()
    try:
        if args.cleanup:
            payload = cleanup_generations(
                vs, keep_previous=args.keep_previous, force=args.force,
                is_in_use=vs.is_collection_in_use,
            )
            code = 0
        elif args.build:
            result = build_generation(vs)
            payload = result.to_dict()
            # 无变化是正常结果（不新建代号），不是失败
            code = 0 if (result.published or result.status == BUILD_STATUS_NO_CHANGES) else 1
        else:
            payload = generation_status(vs)
            code = 0
    except BuildBusyError as e:
        payload = {"status": "busy", "message": e.safe_message}
        code = 2
    except RetentionLimitError as e:
        payload = {"status": "limit_reached", "message": e.safe_message}
        code = 3

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
