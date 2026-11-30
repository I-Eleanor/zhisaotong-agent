"""知识库索引代号（generation）状态与活动指针：影子构建、短事务 CAS 发布。

为什么单独存一份 SQLite（默认落在向量库目录 `kb_generations.db`）：
    活动指针描述的是「向量库当前在服务哪一代」，与向量数据放在同一个持久化目录，
    应用重启 / 整个目录搬迁后仍能读到同一个最后成功版本；
    它和 `data/kb_manifest.db`（源文档身份清单）解耦，两边各自只读自己的数据。

一致性与失败语义（单机、单应用进程）：
    - 构建期旧代继续服务：新代在独立 Chroma collection 里构建，校验通过前不碰指针；
    - 发布 = 一个 `BEGIN IMMEDIATE` 短事务：先校验指针仍是构建开始时那一代（CAS），
      再切指针并把旧代标记 superseded；CAS 失败说明期间已有更新的版本生效，
      本次构建放弃（晚完成的旧构建不覆盖新版本）；
    - 不声称 SQLite + Chroma 是分布式原子事务：Chroma 写入先完成并校验，
      指针切换只是「哪一代对查询可见」的单行状态；
    - 构建互斥：`kb_state.build_lock` 一行 + 过期时间；同进程 / 跨进程都通过它
      显式 BUSY，不引入任务中间件；
    - 进程崩溃留下的 `building` 记录是可识别的半成品（可被标记 abandoned、
      由维护清理删除），不会被误当成已发布版本。

明确不支持：多 worker / 多副本并发写、跨机器共享。多进程同时构建会得到 BUSY。
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import UTC, datetime

from utils.exceptions import AgentProjectError

STATUS_BUILDING = "building"
STATUS_READY = "ready"
STATUS_ACTIVE = "active"
STATUS_SUPERSEDED = "superseded"
STATUS_FAILED = "failed"
STATUS_ABANDONED = "abandoned"
STATUS_DELETED = "deleted"

DEFAULT_GENERATION_DB = "kb_generations.db"


class GenerationError(AgentProjectError):
    """索引代号层的可预期失败（数据库不可用、状态不一致等）。"""

    stage = "knowledge"
    safe_message = "知识库索引更新失败，当前仍使用上一版本"


class BuildBusyError(GenerationError):
    """已有构建在进行中（同进程或跨进程），显式 BUSY，不排队、不合并。"""

    retryable = True
    safe_message = "知识库索引正在构建中，请稍后再试"


class BuildCancelledError(GenerationError):
    """取消发生在发布之前；本次构建保留旧活动代。"""

    safe_message = "知识库索引构建已取消，当前仍使用上一版本"


def check_build_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise BuildCancelledError("build_cancelled")


class RetentionLimitError(GenerationError):
    """保留代号数量或分块总量达到上限：拒绝构建、保留活动索引，不无界堆积。"""

    safe_message = "知识库索引保留数量已达上限，请先执行维护清理"


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_generations (
    generation INTEGER PRIMARY KEY,
    build_id TEXT NOT NULL UNIQUE,
    collection_name TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    activated_at TEXT,
    process_fingerprint TEXT NOT NULL DEFAULT '',
    embedding_id TEXT,
    embedding_dim INTEGER,
    source_root TEXT,
    build_generation INTEGER,
    document_count INTEGER NOT NULL DEFAULT 0,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    reused_chunk_count INTEGER NOT NULL DEFAULT 0,
    embedded_chunk_count INTEGER NOT NULL DEFAULT 0,
    legacy INTEGER NOT NULL DEFAULT 0,
    reusable INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_kb_generations_status ON kb_generations(status);

CREATE TABLE IF NOT EXISTS kb_generation_documents (
    generation INTEGER NOT NULL,
    document_id TEXT NOT NULL,
    source_file TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    process_fingerprint TEXT NOT NULL,
    chunk_count INTEGER NOT NULL,
    reused INTEGER NOT NULL DEFAULT 0,
    carried_over INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (generation, document_id)
);

CREATE TABLE IF NOT EXISTS kb_state (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


class _Transaction:
    """IMMEDIATE 事务上下文：进入即拿写锁，异常回滚。"""

    def __init__(self, store: GenerationStore):
        self._store = store

    def __enter__(self):
        self._store._conn.execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self._store._conn.execute("COMMIT")
        else:
            with contextlib.suppress(sqlite3.Error):
                self._store._conn.execute("ROLLBACK")
        return False
class GenerationStore:
    """索引代号状态库（单文件 SQLite，单写者；跨线程用一把锁串行化）。"""

    def __init__(self, db_path: str):
        self.db_path = os.path.abspath(db_path)
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        try:
            # isolation_level=None：由本模块显式 BEGIN / COMMIT 控制事务边界
            self._conn = sqlite3.connect(
                self.db_path, timeout=10, check_same_thread=False, isolation_level=None
            )
        except sqlite3.Error as e:
            raise GenerationError(f"cannot open generation db: {type(e).__name__}") from e
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)

    # ---- 生命周期 -------------------------------------------------
    def close(self) -> None:
        with self._lock, contextlib.suppress(sqlite3.Error):
            self._conn.close()

    # ---- 内部工具 -------------------------------------------------
    def _tx(self):
        return _Transaction(self)

    def _get_state(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM kb_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row and row["value"] not in (None, "") else None

    def _set_state(self, key: str, value: str | None) -> None:
        if value is None:
            self._conn.execute("DELETE FROM kb_state WHERE key = ?", (key,))
        else:
            self._conn.execute(
                "INSERT OR REPLACE INTO kb_state (key, value) VALUES (?, ?)", (key, value)
            )

    # ---- 活动指针（每次检索都读，保证切换后新查询立即用新一代） ----
    def get_active(self) -> tuple[int, str] | None:
        with self._lock:
            raw_gen = self._get_state("active_generation")
            if raw_gen is None:
                return None
            try:
                generation = int(raw_gen)
            except ValueError as e:
                raise GenerationError("active pointer corrupted") from e
            row = self._conn.execute(
                "SELECT generation, collection_name, status FROM kb_generations WHERE generation = ?",
                (generation,),
            ).fetchone()
            if row is None:
                raise GenerationError("active generation record missing")
            if row["status"] != STATUS_ACTIVE:
                raise GenerationError("active generation status inconsistent")
            return generation, row["collection_name"]

    # ---- 构建互斥 -------------------------------------------------
    def acquire_build(self, build_id: str, stale_seconds: float = 1800.0) -> None:
        """拿构建锁；已有未过期构建 → BuildBusyError。过期的锁视为崩溃残留并接管。"""
        with self._lock:
            # 读-判-写必须在同一个 IMMEDIATE 事务里，跨进程才不会同时拿到锁
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT value FROM kb_state WHERE key = 'build_lock'"
                ).fetchone()
                if row and row["value"]:
                    try:
                        lock = json.loads(row["value"])
                    except json.JSONDecodeError:
                        lock = {}
                    started = float(lock.get("started_at") or 0)
                    if time.time() - started < float(stale_seconds):
                        self._conn.execute("ROLLBACK")
                        raise BuildBusyError(
                            f"build already running: build_id={lock.get('build_id', 'unknown')}"
                        )
                self._conn.execute(
                    "INSERT OR REPLACE INTO kb_state (key, value) VALUES ('build_lock', ?)",
                    (json.dumps({"build_id": build_id, "started_at": time.time()}),),
                )
                self._conn.execute("COMMIT")
            except BuildBusyError:
                raise
            except sqlite3.Error as e:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.execute("ROLLBACK")
                raise GenerationError(f"acquire build lock failed: {type(e).__name__}") from e

    def release_build(self, build_id: str) -> None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kb_state WHERE key = 'build_lock'"
            ).fetchone()
            if not row or not row["value"]:
                return
            with contextlib.suppress(json.JSONDecodeError):
                if json.loads(row["value"]).get("build_id") == build_id:
                    self._conn.execute("DELETE FROM kb_state WHERE key = 'build_lock'")

    def mark_stale_builds(self, stale_seconds: float = 1800.0) -> int:
        """把超时仍停在 building 的记录标记为 abandoned（崩溃残留的半成品）。"""
        cutoff = time.time() - float(stale_seconds)
        with self._lock:
            rows = self._conn.execute(
                "SELECT generation, build_id, created_at FROM kb_generations WHERE status = ?",
                (STATUS_BUILDING,),
            ).fetchall()
            stale = []
            for row in rows:
                try:
                    created = datetime.fromisoformat(row["created_at"]).timestamp()
                except ValueError:
                    created = 0.0
                if created < cutoff:
                    stale.append(row["generation"])
            for generation in stale:
                self._conn.execute(
                    "UPDATE kb_generations SET status = ?, note = ?, updated_at = ?"
                    " WHERE generation = ? AND status = ?",
                    (STATUS_ABANDONED, "stale_building_recovered", _now_iso(),
                     generation, STATUS_BUILDING),
                )
            return len(stale)

    # ---- 代号记录 -------------------------------------------------
    def create_generation(
        self,
        *,
        build_id: str,
        collection_prefix: str = "agent_gen_",
        process_fingerprint: str,
        embedding_id: str | None,
        embedding_dim: int | None,
        source_root: str,
        build_generation: int | None,
        note: str = "",
    ) -> int:
        with self._lock, self._tx():
            generation = int(
                self._conn.execute(
                    "SELECT COALESCE(MAX(generation), 0) + 1 AS g FROM kb_generations"
                ).fetchone()["g"]
            )
            now = _now_iso()
            collection_name = f"{collection_prefix}{generation}"
            self._conn.execute(
                "INSERT INTO kb_generations (generation, build_id, collection_name, status,"
                " created_at, updated_at, process_fingerprint, embedding_id, embedding_dim,"
                " source_root, build_generation, note, reusable)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (generation, build_id, collection_name, STATUS_BUILDING, now, now,
                 process_fingerprint, embedding_id, embedding_dim, source_root,
                 build_generation, note, 1),
            )
            return generation
    def finish_generation(
        self,
        *,
        generation: int,
        build_id: str,
        document_count: int,
        chunk_count: int,
        reused_chunk_count: int,
        embedded_chunk_count: int,
        documents: list[dict],
        note: str = "",
    ) -> None:
        with self._lock, self._tx():
            cur = self._conn.execute(
                "UPDATE kb_generations SET status = ?, document_count = ?, chunk_count = ?,"
                " reused_chunk_count = ?, embedded_chunk_count = ?, note = ?, updated_at = ?,"
                " error = NULL WHERE generation = ? AND build_id = ? AND status = ?",
                (STATUS_READY, int(document_count), int(chunk_count), int(reused_chunk_count),
                 int(embedded_chunk_count), note, _now_iso(), generation, build_id,
                 STATUS_BUILDING),
            )
            if cur.rowcount != 1:
                raise GenerationError("generation is not in building state")
            self._conn.executemany(
                "INSERT OR REPLACE INTO kb_generation_documents (generation, document_id,"
                " source_file, content_hash, process_fingerprint, chunk_count, reused,"
                " carried_over) VALUES (?,?,?,?,?,?,?,?)",
                [
                    (generation, d["document_id"], d["source_file"], d["content_hash"],
                     d["process_fingerprint"], int(d["chunk_count"]),
                     1 if d.get("reused") else 0, 1 if d.get("carried_over") else 0)
                    for d in documents
                ],
            )

    def fail_generation(self, generation: int, build_id: str, reason: str,
                        status: str = STATUS_FAILED) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE kb_generations SET status = ?, error = ?, updated_at = ?"
                " WHERE generation = ? AND build_id = ? AND status IN (?, ?)",
                (status, reason, _now_iso(), generation, build_id, STATUS_BUILDING, STATUS_READY),
            )

    def activate_generation(self, *, expected_generation: int | None, generation: int,
                            build_id: str, cancel_event: threading.Event | None = None) -> bool:
        """CAS 发布；调用方共享发布锁时，取消检查到提交与取消请求严格排序。"""
        with self._lock:
            check_build_cancelled(cancel_event)
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                check_build_cancelled(cancel_event)
                raw = self._get_state("active_generation")
                current = int(raw) if raw is not None else None
                if current != expected_generation:
                    self._conn.execute("ROLLBACK")
                    return False
                row = self._conn.execute(
                    "SELECT collection_name, status, build_id FROM kb_generations"
                    " WHERE generation = ?",
                    (generation,),
                ).fetchone()
                if row is None or row["build_id"] != build_id or row["status"] != STATUS_READY:
                    self._conn.execute("ROLLBACK")
                    return False
                now = _now_iso()
                if current is not None:
                    self._conn.execute(
                        "UPDATE kb_generations SET status = ?, updated_at = ?"
                        " WHERE generation = ? AND status = ?",
                        (STATUS_SUPERSEDED, now, current, STATUS_ACTIVE),
                    )
                cur = self._conn.execute(
                    "UPDATE kb_generations SET status = ?, activated_at = ?, updated_at = ?"
                    " WHERE generation = ? AND status = ?",
                    (STATUS_ACTIVE, now, now, generation, STATUS_READY),
                )
                if cur.rowcount != 1:
                    self._conn.execute("ROLLBACK")
                    return False
                self._set_state("active_generation", str(generation))
                self._set_state("active_collection", row["collection_name"])
                check_build_cancelled(cancel_event)
                self._conn.execute("COMMIT")
                return True
            except BuildCancelledError:
                self._conn.execute("ROLLBACK")
                raise
            except sqlite3.Error as e:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.execute("ROLLBACK")
                raise GenerationError(f"activate failed: {type(e).__name__}") from e

    # ---- 旧库兼容接入 ---------------------------------------------
    def adopt_legacy(self, *, collection_name: str, chunk_count: int,
                     process_fingerprint: str = "") -> int:
        """把已存在的旧集合登记为第 1 代活动版本（不移动、不删除任何向量）。

        旧集合没有 document_id 级清单，向量是否可按当前配置复用不可证明，
        因此 `reusable=0`：首次影子构建会对未变文档做全量 Embedding（成本明确、
        正确性优先），旧集合本身保留以便回退。
        """
        with self._lock, self._tx():
            existing = self._get_state("active_generation")
            if existing is not None:
                return int(existing)
            generation = int(
                self._conn.execute(
                    "SELECT COALESCE(MAX(generation), 0) + 1 AS g FROM kb_generations"
                ).fetchone()["g"]
            )
            now = _now_iso()
            self._conn.execute(
                "INSERT INTO kb_generations (generation, build_id, collection_name, status,"
                " created_at, updated_at, activated_at, process_fingerprint, legacy, reusable,"
                " chunk_count, note)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (generation, f"legacy-{uuid.uuid4().hex[:12]}", collection_name, STATUS_ACTIVE,
                 now, now, now, process_fingerprint, 1, 0, int(chunk_count),
                 "legacy_collection_adopted"),
            )
            self._set_state("active_generation", str(generation))
            self._set_state("active_collection", collection_name)
            return generation

    # ---- 读 -------------------------------------------------------
    def get(self, generation: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM kb_generations WHERE generation = ?", (generation,)
            ).fetchone()
            return dict(row) if row else None

    def records(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM kb_generations ORDER BY generation"
            ).fetchall()
            return [dict(r) for r in rows]

    def retained_collection_count(self) -> int:
        """仍占用磁盘的代号数量（含已替换但仍保留的旧代）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM kb_generations WHERE status != ?", (STATUS_DELETED,)
            ).fetchone()
            return int(row["n"])

    def mark_collection_removed(self, generation: int, note: str = "") -> None:
        """清理后保留历史记录，只把代号标记为 deleted（不再占用保留额度）。"""
        with self._lock:
            self._conn.execute(
                "UPDATE kb_generations SET status = ?, note = ?, updated_at = ?"
                " WHERE generation = ? AND status NOT IN (?, ?, ?)",
                (STATUS_DELETED, note, _now_iso(), generation,
                 STATUS_ACTIVE, STATUS_BUILDING, STATUS_READY),
            )

    def documents(self, generation: int) -> dict[str, dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM kb_generation_documents WHERE generation = ?", (generation,)
            ).fetchall()
            return {r["document_id"]: dict(r) for r in rows}


def resolve_generation_db_path(persist_directory: str, sync_settings: dict | None = None) -> str:
    """代号库路径：`kb_sync.generation_db` 显式配置优先，否则落在向量库目录内。"""
    configured = str((sync_settings or {}).get("generation_db") or DEFAULT_GENERATION_DB)
    if os.path.isabs(configured):
        return configured
    return os.path.join(os.path.abspath(persist_directory), configured)
