"""知识库文档身份、内容哈希与增删改对账（阶段 1：只读扫描 + 独立 SQLite 清单）。

为什么不用现有 `md5.text`：
    `md5.text` 只有一个全局哈希列表，只能回答「这个内容见过没有」，无法回答
    「哪一份文档变了 / 哪一份被删了」，也区分不了新增与修改，因此这里单独建清单，
    不改动活动向量库（不写 Chroma、不删向量、不切活动集合指针）。

身份规则（关键）：
    document_id = 源目录内的规范化相对路径（POSIX 分隔符 + Unicode NFC），是稳定身份；
    source_file = basename，保留与现有 Chroma 元数据、`source_file` 定向检索的兼容；
    content_hash = 文件字节的 SHA-256——是「内容」而不是「身份」：
        同内容不同路径会产生两条独立记录（不合并、不去重）；
        同 basename 不同子目录也是两条独立记录（但会在报告里提示过滤歧义）。

一致性规则：
    只有源目录被完整枚举（无 listdir 错误、根目录存在）时才推断删除；
    目录缺失 / 权限错误 / 部分目录读不到 → 只报告，不批量标记删除。
    hash 与解析基于同一份稳定快照：读取前后比对 size + mtime_ns，变化则重试；
    文件仍在写入（重试耗尽）→ 记为 read_failed、不写入清单（保留上一次成功记录）。
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from langchain_core.documents import Document

from rag.kb_generation import check_build_cancelled
from utils.config_handler import chroma_conf, rag_conf
from utils.file_handler import pdf_loader
from utils.logger_handler import log_safe_text, logger, safe_exception_fields
from utils.path_tool import get_abs_path

# 扫描状态（报告与清单共用）
STATUS_ADDED = "added"
STATUS_MODIFIED = "modified"
STATUS_UNCHANGED = "unchanged"
STATUS_DELETED = "deleted"
STATUS_READ_FAILED = "read_failed"
STATUS_REJECTED = "rejected"

_STATUSES = (STATUS_ADDED, STATUS_MODIFIED, STATUS_UNCHANGED, STATUS_DELETED,
             STATUS_READ_FAILED, STATUS_REJECTED)

DOC_STATUS_ACTIVE = "active"
DOC_STATUS_DELETED = "deleted"

DEFAULT_ALLOWED_TYPES = ("txt", "pdf")
DEFAULT_MANIFEST_DB = "data/kb_manifest.db"


class ManifestError(Exception):
    """清单层的可预期失败（数据库不可用、路径不属于源目录等）。"""


class PathOutsideRootError(ManifestError):
    """目标路径解析后落在源目录之外（`..` / 绝对路径 / 指向目录外的符号链接）。"""


class UnstableContentError(ManifestError):
    """读取期间文件仍在变化，无法得到稳定快照。"""


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_root(root_dir: str) -> str:
    return os.path.realpath(os.path.abspath(root_dir))


def normalize_document_id(root_dir: str, abs_path: str) -> tuple[str, str]:
    """把源目录内的文件路径规范化成 (document_id, source_file)。

    越界（`..` 逃逸、绝对路径在根之外、符号链接指向根之外）一律抛
    PathOutsideRootError，而不是静默降级成 basename。
    """
    root = _canonical_root(root_dir)
    target = os.path.realpath(os.path.abspath(abs_path))
    try:
        common = os.path.commonpath([root, target])
    except ValueError as e:  # Windows 跨盘符 / 混合绝对相对路径
        raise PathOutsideRootError(f"path is not under root: {abs_path}") from e
    if os.path.normcase(common) != os.path.normcase(root):
        raise PathOutsideRootError(f"path escapes root: {abs_path}")

    rel = os.path.relpath(target, root)
    if rel in ("", ".") or rel == os.pardir or rel.startswith(os.pardir + os.sep):
        raise PathOutsideRootError(f"path escapes root: {abs_path}")

    rel_posix = rel.replace(os.sep, "/")
    if os.altsep:
        rel_posix = rel_posix.replace(os.altsep, "/")
    if rel_posix.startswith("/") or rel_posix.startswith("../"):
        raise PathOutsideRootError(f"path escapes root: {abs_path}")

    document_id = unicodedata.normalize("NFC", rel_posix)
    source_file = unicodedata.normalize("NFC", os.path.basename(target))
    return document_id, source_file


def build_process_fingerprint(processing: dict) -> str:
    payload = json.dumps(processing, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256_hex(payload.encode("utf-8"))


def describe_processing(
    *,
    chroma_settings: dict | None = None,
    rag_settings: dict | None = None,
    embedding_id: str | None = None,
    embedding_dim: int | None = None,
    loader_encoding: str = "utf-8",
    allowed_types: Sequence[str] = DEFAULT_ALLOWED_TYPES,
) -> dict:
    """描述「会影响向量复用」的处理配置，供 build_process_fingerprint 使用。

    涵盖：切分参数（chunk_size / chunk_overlap / separators）、解析方式与编码、
    Embedding 模型标识与维度、允许的文件类型。任何一项变化都意味旧向量不可复用。
    """
    chroma_settings = chroma_settings if chroma_settings is not None else chroma_conf
    rag_settings = rag_settings if rag_settings is not None else rag_conf
    if embedding_id is None:
        from model.factory import effective_embedding_identity

        embedding_id = effective_embedding_identity(rag_settings)

    return {
        "chunker": {
            "type": "RecursiveCharacterTextSplitter",
            "chunk_size": chroma_settings.get("chunk_size"),
            "chunk_overlap": chroma_settings.get("chunk_overlap"),
            "separators": list(chroma_settings.get("separators") or []),
        },
        "parser": {
            "loader_encoding": loader_encoding,
            "txt": "text:utf-8",
            "pdf": "pdf:pypdf",
        },
        "embedding": {"id": embedding_id, "dim": embedding_dim},
        "allowed_types": [str(t).lower().lstrip(".") for t in allowed_types],
    }


def read_stable_snapshot(path: str, retries: int = 3, interval: float = 0.05) -> bytes:
    """读取一份稳定快照：前后 stat 一致（size 与 mtime_ns）才返回字节。"""
    attempts = max(1, int(retries))
    last_reason = "file changed during read"
    for attempt in range(attempts):
        try:
            st_before = os.stat(path)
            with open(path, "rb") as f:
                data = f.read()
            st_after = os.stat(path)
        except OSError:
            raise
        if (st_before.st_size == st_after.st_size == len(data)
                and st_before.st_mtime_ns == st_after.st_mtime_ns):
            return data
        last_reason = (
            f"size/mtime changed during read (attempt {attempt + 1}/{attempts}, "
            f"size_before={st_before.st_size}, size_after={st_after.st_size})"
        )
        if attempt + 1 < attempts:
            time.sleep(interval)
    raise UnstableContentError(last_reason)


def parse_snapshot_document(file_type: str, data: bytes, scratch_dir: str | None = None) -> list[Document]:
    """从同一份快照字节解析文档，避免「哈希读一个版本、解析读另一个版本」。

    PDF 需要路径型 loader：把快照写成临时副本（默认系统 TEMP，本机可指到 D 盘）再解析，
    解析结束立即删除副本。解析失败原样抛给调用方，由扫描侧记为 read_failed。
    """
    ft = str(file_type).lower().lstrip(".")
    if ft == "txt":
        return [Document(page_content=data.decode("utf-8"))]
    if ft == "pdf":
        tmp_dir = scratch_dir or tempfile.gettempdir()
        os.makedirs(tmp_dir, exist_ok=True)
        tmp_path = os.path.join(tmp_dir, f"kb_parse_{uuid.uuid4().hex}.pdf")
        try:
            with open(tmp_path, "wb") as f:
                f.write(data)
            return pdf_loader(tmp_path)
        finally:
            with contextlib.suppress(OSError):
                os.remove(tmp_path)
    raise ValueError(f"unsupported file type: {ft}")


_IGNORED_FILE_NAMES = (".ds_store", "thumbs.db")
_IGNORED_SUFFIXES = ("~", ".swp", ".swo", ".tmp", ".crdownload", ".part")


def _is_indexable_name(name: str, allowed_types: Sequence[str]) -> bool:
    lowered = name.lower()
    if lowered in _IGNORED_FILE_NAMES:
        return False
    if lowered.endswith(_IGNORED_SUFFIXES):
        return False
    return lowered.endswith(tuple(f".{t.lower().lstrip('.')}" for t in allowed_types))


def _iter_files(root: str, allowed_types: Sequence[str], errors: list[dict]) -> Iterator[str]:
    """递归枚举源目录下的候选文件（不跟随符号链接目录，逐目录记录读失败）。"""
    stack: list[str] = [root]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as it:
                entries = sorted(list(it), key=lambda e: e.name)
        except OSError as e:
            errors.append({
                "kind": "listdir",
                "path": _relative_for_log(root, directory),
                "error": type(e).__name__,
            })
            continue

        for entry in entries:
            try:
                if entry.is_symlink():
                    if os.path.isdir(entry.path):
                        errors.append({
                            "kind": "symlink_dir_skipped",
                            "path": _relative_for_log(root, entry.path),
                        })
                        continue
                    if _is_indexable_name(entry.name, allowed_types):
                        yield entry.path
                elif entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    if _is_indexable_name(entry.name, allowed_types):
                        yield entry.path
            except OSError as e:
                errors.append({
                    "kind": "stat",
                    "path": _relative_for_log(root, entry.path),
                    "error": type(e).__name__,
                })


def _relative_for_log(root: str, path: str) -> str:
    try:
        rel = os.path.relpath(path, root).replace(os.sep, "/")
    except ValueError:
        rel = os.path.basename(path)
    return log_safe_text(rel)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_documents (
    document_id TEXT PRIMARY KEY,
    source_file TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    process_fingerprint TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    status TEXT NOT NULL,
    first_seen_generation INTEGER NOT NULL,
    last_scan_generation INTEGER NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_change TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_kb_documents_hash ON kb_documents(content_hash);
CREATE INDEX IF NOT EXISTS idx_kb_documents_source ON kb_documents(source_file);
CREATE INDEX IF NOT EXISTS idx_kb_documents_status ON kb_documents(status);

CREATE TABLE IF NOT EXISTS kb_scans (
    scan_id TEXT PRIMARY KEY,
    root_path TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    generation INTEGER NOT NULL,
    complete INTEGER NOT NULL,
    added_count INTEGER NOT NULL DEFAULT 0,
    modified_count INTEGER NOT NULL DEFAULT 0,
    unchanged_count INTEGER NOT NULL DEFAULT 0,
    deleted_count INTEGER NOT NULL DEFAULT 0,
    read_failed_count INTEGER NOT NULL DEFAULT 0,
    rejected_count INTEGER NOT NULL DEFAULT 0,
    note TEXT
);
"""


class KnowledgeManifest:
    """独立 SQLite 清单：文档身份、内容哈希、处理指纹、状态与代号（generation）。"""

    def __init__(self, db_path: str):
        self.db_path = os.path.abspath(db_path)
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            self._conn = sqlite3.connect(self.db_path, timeout=10)
        except sqlite3.Error as e:
            raise ManifestError(f"cannot open manifest db: {type(e).__name__}") from e
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # ---- 生命周期 -------------------------------------------------
    def close(self) -> None:
        with contextlib.suppress(sqlite3.Error):
            self._conn.close()

    def __enter__(self) -> KnowledgeManifest:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ---- 代号 -----------------------------------------------------
    def next_generation(self) -> int:
        row = self._conn.execute("SELECT COALESCE(MAX(generation), 0) + 1 AS g FROM kb_scans").fetchone()
        return int(row["g"])

    # ---- 读 -------------------------------------------------------
    def get(self, document_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM kb_documents WHERE document_id = ?", (document_id,)
        ).fetchone()
        return dict(row) if row else None

    def records(self, status: str | None = None) -> list[dict]:
        if status:
            rows = self._conn.execute(
                "SELECT * FROM kb_documents WHERE status = ? ORDER BY document_id", (status,)
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM kb_documents ORDER BY document_id"
            ).fetchall()
        return [dict(r) for r in rows]

    def summary(self) -> dict:
        counts = {DOC_STATUS_ACTIVE: 0, DOC_STATUS_DELETED: 0}
        for row in self._conn.execute(
            "SELECT status, COUNT(*) AS n FROM kb_documents GROUP BY status"
        ):
            counts[row["status"]] = int(row["n"])
        last_scan, = self._conn.execute(
            "SELECT scan_id FROM kb_scans ORDER BY generation DESC LIMIT 1"
        ).fetchone() or (None,)
        return {"documents": counts, "document_total": sum(counts.values()), "last_scan_id": last_scan}

    def scan_history(self, limit: int = 20) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM kb_scans ORDER BY generation DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- 写 -------------------------------------------------------
    def apply_observation(
        self,
        *,
        document_id: str,
        source_file: str,
        content_hash: str,
        process_fingerprint: str,
        size_bytes: int,
        generation: int,
        change: str,
        observed_at: str,
    ) -> None:
        prev = self.get(document_id)
        if prev is None:
            self._conn.execute(
                "INSERT INTO kb_documents (document_id, source_file, content_hash, process_fingerprint,"
                " size_bytes, status, first_seen_generation, last_scan_generation, first_seen_at,"
                " last_seen_at, last_change, deleted_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (document_id, source_file, content_hash, process_fingerprint, int(size_bytes),
                 DOC_STATUS_ACTIVE, generation, generation, observed_at, observed_at, change),
            )
        else:
            self._conn.execute(
                "UPDATE kb_documents SET source_file = ?, content_hash = ?, process_fingerprint = ?,"
                " size_bytes = ?, status = ?, last_scan_generation = ?, last_seen_at = ?,"
                " last_change = ?, deleted_at = NULL WHERE document_id = ?",
                (source_file, content_hash, process_fingerprint, int(size_bytes), DOC_STATUS_ACTIVE,
                 generation, observed_at, change, document_id),
            )
        self._conn.commit()

    def mark_deleted(self, document_ids: Iterable[str], generation: int, observed_at: str) -> int:
        ids = list(document_ids)
        if not ids:
            return 0
        rows = self._conn.execute(
            "SELECT document_id FROM kb_documents WHERE status = ? AND document_id IN ("
            + ",".join("?" for _ in ids) + ")",
            (DOC_STATUS_ACTIVE, *ids),
        ).fetchall()
        deletable = [row["document_id"] for row in rows]
        if not deletable:
            return 0
        self._conn.executemany(
            "UPDATE kb_documents SET status = ?, last_change = ?, last_scan_generation = ?,"
            " deleted_at = ? WHERE document_id = ?",
            [(DOC_STATUS_DELETED, STATUS_DELETED, generation, observed_at, doc_id)
             for doc_id in deletable],
        )
        self._conn.commit()
        return len(deletable)

    def record_scan(self, report: ScanReport) -> None:
        counts = report.counts()
        self._conn.execute(
            "INSERT OR REPLACE INTO kb_scans (scan_id, root_path, started_at, finished_at, generation,"
            " complete, added_count, modified_count, unchanged_count, deleted_count,"
            " read_failed_count, rejected_count, note)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (report.scan_id, report.root, report.started_at, report.finished_at, report.generation,
             1 if report.complete else 0,
             counts[STATUS_ADDED], counts[STATUS_MODIFIED], counts[STATUS_UNCHANGED],
             counts[STATUS_DELETED], counts[STATUS_READ_FAILED], counts[STATUS_REJECTED],
             report.note),
        )
        self._conn.commit()


@dataclass
class ScanEntry:
    document_id: str
    source_file: str
    status: str
    reason: str = ""
    content_hash: str | None = None
    size_bytes: int | None = None
    stat_signature: tuple[int, int] | None = None

    def to_dict(self) -> dict:
        return {
            "document_id": self.document_id,
            "source_file": self.source_file,
            "status": self.status,
            "reason": self.reason,
            "content_hash": self.content_hash,
            "size_bytes": self.size_bytes,
        }


@dataclass
class ScanReport:
    scan_id: str
    root: str
    generation: int
    started_at: str
    finished_at: str = ""
    complete: bool = False
    deletions_skipped: bool = False
    entries: list[ScanEntry] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    duplicates: list[dict] = field(default_factory=list)
    source_file_collisions: list[dict] = field(default_factory=list)
    note: str = ""

    def counts(self) -> dict:
        out = {status: 0 for status in _STATUSES}
        for entry in self.entries:
            out[entry.status] = out.get(entry.status, 0) + 1
        return out

    def by_status(self, status: str) -> list[ScanEntry]:
        return [e for e in self.entries if e.status == status]

    def to_dict(self) -> dict:
        return {
            "scan_id": self.scan_id,
            "root": self.root,
            "generation": self.generation,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "complete": self.complete,
            "deletions_skipped": self.deletions_skipped,
            "counts": self.counts(),
            "entries": [e.to_dict() for e in self.entries],
            "errors": self.errors,
            "duplicates": self.duplicates,
            "source_file_collisions": self.source_file_collisions,
            "note": self.note,
        }


def _collect_duplicates(entries: Sequence[ScanEntry]) -> list[dict]:
    """同内容不同路径：报告出来，但两条记录各自独立（内容哈希不等于身份）。"""
    by_hash: dict[str, list[str]] = {}
    for entry in entries:
        if entry.status in (STATUS_ADDED, STATUS_MODIFIED, STATUS_UNCHANGED) and entry.content_hash:
            by_hash.setdefault(entry.content_hash, []).append(entry.document_id)
    return [
        {"content_hash": h, "document_ids": sorted(ids)}
        for h, ids in sorted(by_hash.items())
        if len(ids) > 1
    ]


def _collect_source_file_collisions(entries: Sequence[ScanEntry]) -> list[dict]:
    """同 basename 不同目录：清单按 document_id 区分，但按 source_file 过滤会命中多份。"""
    by_name: dict[str, list[str]] = {}
    for entry in entries:
        if entry.status in (STATUS_ADDED, STATUS_MODIFIED, STATUS_UNCHANGED):
            by_name.setdefault(entry.source_file, []).append(entry.document_id)
    return [
        {"source_file": name, "document_ids": sorted(ids)}
        for name, ids in sorted(by_name.items())
        if len(ids) > 1
    ]


def scan_knowledge_base(
    root_dir: str,
    manifest: KnowledgeManifest,
    process_fingerprint: str,
    *,
    allowed_types: Sequence[str] = DEFAULT_ALLOWED_TYPES,
    read_retries: int = 3,
    retry_interval: float = 0.05,
    scratch_dir: str | None = None,
    scan_id: str | None = None,
    cancel_event: threading.Event | None = None,
) -> ScanReport:
    """完整扫描源目录并与清单对账，返回可序列化的报告。

    失败语义：单个文件的读取/解析问题不抛异常，只记进报告；
    清单数据库问题才抛 ManifestError。根目录不存在或枚举不全 → complete=False，
    本次不推断删除。
    """
    check_build_cancelled(cancel_event)
    root = os.path.abspath(root_dir)
    report = ScanReport(
        scan_id=scan_id or uuid.uuid4().hex,
        root=root,
        generation=manifest.next_generation(),
        started_at=_now_iso(),
    )
    errors: list[dict] = report.errors

    if not os.path.isdir(root):
        report.complete = False
        report.deletions_skipped = True
        report.note = "root_not_directory: 未推断删除"
        errors.append({"kind": "root_not_directory", "path": log_safe_text(os.path.basename(root))})
        report.finished_at = _now_iso()
        return report

    observed_at = report.started_at
    seen: set[str] = set()

    for path in _iter_files(root, allowed_types, errors):
        check_build_cancelled(cancel_event)
        file_name = os.path.basename(path)
        file_type = os.path.splitext(file_name)[1].lstrip(".").lower()

        try:
            document_id, source_file = normalize_document_id(root, path)
        except PathOutsideRootError:
            report.entries.append(ScanEntry(
                document_id=log_safe_text(file_name),
                source_file=log_safe_text(file_name),
                status=STATUS_REJECTED,
                reason="path_outside_root",
            ))
            continue

        seen.add(document_id)
        try:
            observed_stat = os.stat(path)
            stat_signature = (observed_stat.st_size, observed_stat.st_mtime_ns)
        except OSError:
            stat_signature = None

        try:
            data = read_stable_snapshot(path, retries=read_retries, interval=retry_interval)
        except UnstableContentError as e:
            report.entries.append(ScanEntry(
                document_id=document_id, source_file=source_file,
                status=STATUS_READ_FAILED, reason=f"unstable_content: {e}",
                stat_signature=stat_signature,
            ))
            continue
        except OSError as e:
            report.entries.append(ScanEntry(
                document_id=document_id, source_file=source_file,
                status=STATUS_READ_FAILED, reason=f"read_error: {type(e).__name__}",
                stat_signature=stat_signature,
            ))
            continue

        content_hash = sha256_hex(data)

        try:
            parse_snapshot_document(file_type, data, scratch_dir=scratch_dir)
        except Exception as e:  # 解析失败：不更新清单，保留上次成功记录
            report.entries.append(ScanEntry(
                document_id=document_id, source_file=source_file,
                status=STATUS_READ_FAILED, reason=f"parse_error: {type(e).__name__}",
                content_hash=content_hash, size_bytes=len(data), stat_signature=stat_signature,
            ))
            logger.warning({
                "event": "kb_scan_parse_failed",
                "document_id": document_id,
                **safe_exception_fields(e),
            })
            continue

        check_build_cancelled(cancel_event)
        prev = manifest.get(document_id)
        if prev is None:
            change, reason = STATUS_ADDED, ""
        elif prev["status"] != DOC_STATUS_ACTIVE:
            change, reason = STATUS_ADDED, "restored_from_deleted"
        elif prev["content_hash"] != content_hash:
            change, reason = STATUS_MODIFIED, "content_changed"
        elif prev["process_fingerprint"] != process_fingerprint:
            change, reason = STATUS_MODIFIED, "process_changed"
        else:
            change, reason = STATUS_UNCHANGED, ""

        manifest.apply_observation(
            document_id=document_id,
            source_file=source_file,
            content_hash=content_hash,
            process_fingerprint=process_fingerprint,
            size_bytes=len(data),
            generation=report.generation,
            change=change,
            observed_at=observed_at,
        )
        report.entries.append(ScanEntry(
            document_id=document_id, source_file=source_file,
            status=change, reason=reason, content_hash=content_hash, size_bytes=len(data),
        ))

    check_build_cancelled(cancel_event)
    enumeration_complete = not errors
    report.complete = enumeration_complete

    if enumeration_complete:
        active_ids = [rec["document_id"] for rec in manifest.records(status=DOC_STATUS_ACTIVE)]
        to_delete = [doc_id for doc_id in active_ids if doc_id not in seen]
        if to_delete:
            manifest.mark_deleted(to_delete, report.generation, observed_at)
            for doc_id in sorted(to_delete):
                report.entries.append(ScanEntry(
                    document_id=doc_id, source_file=os.path.basename(doc_id),
                    status=STATUS_DELETED, reason="missing_from_source",
                ))
    else:
        report.deletions_skipped = True
        report.note = "incomplete_enumeration: 未推断删除"

    report.duplicates = _collect_duplicates(report.entries)
    report.source_file_collisions = _collect_source_file_collisions(report.entries)
    report.finished_at = _now_iso()
    manifest.record_scan(report)
    return report


class SourceSnapshotChangedError(ManifestError):
    """扫描后的完整文件集合、内容或读取状态变化，需要重新扫描。"""


def verify_source_snapshot(report: ScanReport, *, allowed_types: Sequence[str],
                           read_retries: int = 3, retry_interval: float = 0.05,
                           scratch_dir: str | None = None,
                           cancel_event: threading.Event | None = None) -> None:
    """发布前只读核对完整集合，不更新扫描清单；持续读失败可保留上一成功版本。"""
    expected = {
        e.document_id: e for e in report.entries
        if e.status not in (STATUS_DELETED, STATUS_REJECTED)
    }

    def enumerate_paths():
        check_build_cancelled(cancel_event)
        errors: list[dict] = []
        paths = {}
        for path in _iter_files(report.root, allowed_types, errors):
            check_build_cancelled(cancel_event)
            try:
                doc_id, _ = normalize_document_id(report.root, path)
            except PathOutsideRootError:
                continue
            paths[doc_id] = path
        if errors or not os.path.isdir(report.root):
            raise SourceSnapshotChangedError("source_enumeration_unavailable_before_publish")
        if set(paths) != set(expected):
            raise SourceSnapshotChangedError("source_file_set_changed_after_scan")
        return paths

    paths = enumerate_paths()
    for doc_id, entry in expected.items():
        check_build_cancelled(cancel_event)
        path = paths[doc_id]
        if entry.status == STATUS_READ_FAILED and entry.content_hash is None:
            try:
                st = os.stat(path)
                signature = (st.st_size, st.st_mtime_ns)
            except OSError:
                signature = None
            if signature != entry.stat_signature:
                raise SourceSnapshotChangedError(f"failed_source_changed: {doc_id}")
        try:
            data = read_stable_snapshot(path, retries=read_retries, interval=retry_interval)
        except (OSError, UnstableContentError) as exc:
            if entry.status == STATUS_READ_FAILED and entry.content_hash is None:
                continue
            raise SourceSnapshotChangedError(f"source_unreadable_after_scan: {doc_id}") from exc
        if entry.content_hash is not None and sha256_hex(data) != entry.content_hash:
            raise SourceSnapshotChangedError(f"source_content_changed_after_scan: {doc_id}")
        if entry.status == STATUS_READ_FAILED:
            try:
                parse_snapshot_document(
                    os.path.splitext(path)[1], data, scratch_dir=scratch_dir
                )
            except Exception:
                # 同一失败状态及内容可沿用；恢复可读后必须重新构建而非发布旧内容。
                continue
            raise SourceSnapshotChangedError(f"source_read_recovered_after_scan: {doc_id}")
    enumerate_paths()


def resolve_manifest_db_path(explicit: str | None = None) -> str:
    """清单库路径：显式参数 > chroma.yml 的 kb_sync.manifest_db > 默认 data/kb_manifest.db。"""
    if explicit:
        return explicit if os.path.isabs(explicit) else get_abs_path(explicit)
    sync_conf = (chroma_conf or {}).get("kb_sync") or {}
    configured = sync_conf.get("manifest_db") or DEFAULT_MANIFEST_DB
    if os.path.isabs(str(configured)):
        return str(configured)
    return get_abs_path(str(configured))


def _sync_setting(name: str, default):
    sync_conf = (chroma_conf or {}).get("kb_sync") or {}
    return sync_conf.get(name, default)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI：只读扫描并打印报告（JSON 或摘要）。不改向量库，不启动服务。"""
    parser = argparse.ArgumentParser(description="知识库文档身份扫描与增删改对账（阶段 1，只读）")
    parser.add_argument("--data-path", default=None, help="源目录，默认取 chroma.yml 的 data_path")
    parser.add_argument("--manifest-db", default=None, help="清单 SQLite 路径")
    parser.add_argument("--scratch-dir", default=None, help="PDF 解析临时目录（默认系统 TEMP）")
    parser.add_argument("--embedding-id", default=None)
    parser.add_argument("--embedding-dim", type=int, default=None)
    parser.add_argument("--json", action="store_true", help="输出完整 JSON 报告")
    args = parser.parse_args(argv)

    data_path = args.data_path or get_abs_path(str(chroma_conf.get("data_path", "data")))
    db_path = resolve_manifest_db_path(args.manifest_db)
    scratch = args.scratch_dir or (_sync_setting("scratch_dir", "") or None)

    processing = describe_processing(embedding_id=args.embedding_id, embedding_dim=args.embedding_dim)
    fingerprint = build_process_fingerprint(processing)

    with KnowledgeManifest(db_path) as manifest:
        report = scan_knowledge_base(
            data_path,
            manifest,
            fingerprint,
            read_retries=int(_sync_setting("read_retries", 3)),
            retry_interval=float(_sync_setting("retry_interval_seconds", 0.05)),
            scratch_dir=scratch,
        )

    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        counts = report.counts()
        print(f"scan_id={report.scan_id} generation={report.generation} complete={report.complete}")
        print("counts=" + json.dumps(counts, ensure_ascii=False, sort_keys=True))
        if report.deletions_skipped:
            print("deletions_skipped=True（枚举不完整，未推断删除）")
        for entry in report.entries:
            if entry.status != STATUS_UNCHANGED:
                print(f"  [{entry.status}] {entry.document_id} {entry.reason}".rstrip())
    return 0 if report.complete else 2


if __name__ == "__main__":
    sys.exit(main())
