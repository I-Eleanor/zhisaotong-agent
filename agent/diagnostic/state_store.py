"""诊断状态 SQLite 持久化存储（标准库 sqlite3，无 ORM）。

设计要点：
- 单机部署，一个诊断一行；每次操作独立短连接，写操作使用 BEGIN IMMEDIATE
  做版本 CAS（expected_version），保证同一诊断并发恢复只有一个成功；
- 归属校验：diagnosis_id + user_id 匹配才返回记录，否则统一 NotFound
  （不泄露存在性）；conversation_id 由 API 层再校验一次；
- 幂等：
  * 新建诊断携带 client_message_id 时，同一会话内同键只创建一次；
  * 恢复/取消携带 client_message_id 时，同一诊断内同键只执行一次；
- 重启恢复：进程启动时把残留 running 记录标记为 failed（SERVICE_RESTARTED），
  避免客户端看到永远运行中的悬挂诊断；
- 中断检测：执行期间定期 heartbeat() 续租；running 超过租约且无心跳时，
  下一次恢复请求按「中断」收尾（failed + DIAGNOSIS_STREAM_ABORTED）再接管，
  防止客户端离开后诊断永久卡在 running/BUSY；
- 只保存诊断状态（槽位、问题、证据摘要、报告、工单号），不保存原始工具响应、
  密钥或绝对路径。

状态机：created → running → waiting_user → running → … → completed
                            ├→ handed_off
                            ├→ cancelled     （用户显式取消）
                            └→ failed        （执行失败 / 中断 / 服务重启）
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from utils import error_codes
from utils.logger_handler import logger

# 项目根目录（本文件位于 agent/diagnostic/）
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "diagnosis_state.db"

STATUS_CREATED = "created"
STATUS_RUNNING = "running"
STATUS_WAITING_USER = "waiting_user"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_HANDED_OFF = "handed_off"
STATUS_CANCELLED = "cancelled"

VALID_STATUSES: frozenset[str] = frozenset({
    STATUS_CREATED, STATUS_RUNNING, STATUS_WAITING_USER,
    STATUS_COMPLETED, STATUS_FAILED, STATUS_HANDED_OFF, STATUS_CANCELLED,
})
TERMINAL_STATUSES: frozenset[str] = frozenset({
    STATUS_COMPLETED, STATUS_FAILED, STATUS_HANDED_OFF, STATUS_CANCELLED,
})

# running 记录的租约（秒）：执行线程会定期 heartbeat() 续租；
# 超过租约没有任何心跳，视为执行线程已失联（客户端断开/线程卡死），
# 下一次恢复请求按「中断」收尾并接管，避免诊断永久停在 running/BUSY。
DEFAULT_RUN_LEASE_SECONDS = 600
RUN_LEASE_ENV = "DIAGNOSIS_RUN_LEASE_SECONDS"


def run_lease_seconds() -> float:
    """读取执行租约（可用 DIAGNOSIS_RUN_LEASE_SECONDS 覆盖，便于测试/部署调参）。"""
    raw = os.getenv(RUN_LEASE_ENV, "").strip()
    if not raw:
        return float(DEFAULT_RUN_LEASE_SECONDS)
    try:
        value = float(raw)
    except ValueError:
        return float(DEFAULT_RUN_LEASE_SECONDS)
    return value if value > 0 else float(DEFAULT_RUN_LEASE_SECONDS)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS diagnoses (
    diagnosis_id      TEXT PRIMARY KEY,
    conversation_id   TEXT NOT NULL,
    user_id           TEXT NOT NULL,
    status            TEXT NOT NULL,
    version           INTEGER NOT NULL,
    client_message_id TEXT,
    state_json        TEXT NOT NULL DEFAULT '{}',
    report            TEXT NOT NULL DEFAULT '',
    ticket_id         TEXT,
    error_code        TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_diagnoses_conversation ON diagnoses(conversation_id);
CREATE INDEX IF NOT EXISTS idx_diagnoses_user ON diagnoses(user_id);
CREATE INDEX IF NOT EXISTS idx_diagnoses_status ON diagnoses(status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_diagnoses_create_idem
    ON diagnoses(conversation_id, client_message_id)
    WHERE client_message_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS diagnosis_actions (
    diagnosis_id      TEXT NOT NULL,
    client_message_id TEXT NOT NULL,
    action            TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    PRIMARY KEY (diagnosis_id, client_message_id)
);
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def is_run_stale(updated_at: Any, lease_seconds: float | None = None) -> bool:
    """running 记录是否已超出执行租约（没有任何心跳）。

    时间无法解析时按「未过期」处理：宁可返回 409 BUSY 让人重试，
    也不要把正在执行的诊断误判为失联而抢占。
    """
    moment = _parse_iso(updated_at)
    if moment is None:
        return False
    lease = run_lease_seconds() if lease_seconds is None else float(lease_seconds)
    return (datetime.now(UTC) - moment).total_seconds() > lease


def normalize_request_query(query: str | None) -> str:
    """幂等比较用的查询归一化（去首尾空白；不做语义改写）。"""
    return (query or "").strip()


def action_fingerprint(query: str | None, answers: list[dict] | None) -> str:
    """恢复请求内容指纹：同一诊断内同一 client_message_id 只允许同一份内容。

    指纹只用于「同键不同内容」的冲突判定，不落原始问答文本之外的信息：
    query + 排序后的 slot/value 对，哈希后截断保存。
    """
    normalized = {
        "query": normalize_request_query(query),
        "answers": sorted(
            (
                {
                    "slot": str(a.get("slot") or "").strip(),
                    "value": str(a.get("value") or "").strip(),
                }
                for a in (answers or [])
                if isinstance(a, dict)
            ),
            key=lambda item: (item["slot"], item["value"]),
        ),
    }
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def assert_same_create_request(record: dict, query: str | None) -> None:
    """首轮幂等键内容比对：同键不同 query 必须明确冲突，不得重放旧结果。"""
    prior = normalize_request_query((record.get("state") or {}).get("query"))
    if prior != normalize_request_query(query):
        raise DiagnosisIdempotencyConflictError(record.get("diagnosis_id", ""))


class DiagnosisStoreError(Exception):
    """存储层内部错误（建表 / 连接失败等）。"""


class DiagnosisNotFoundError(DiagnosisStoreError):
    """诊断不存在或不属于当前用户（统一 404，不泄露存在性）。"""


class DiagnosisBusyError(DiagnosisStoreError):
    """诊断正在执行（409 DIAGNOSIS_BUSY）。"""


class DiagnosisTerminalError(DiagnosisStoreError):
    """诊断已结束，不能恢复（409 DIAGNOSIS_TERMINAL）。"""

    def __init__(self, status: str = ""):
        super().__init__("诊断已结束")
        self.status = status


class DiagnosisVersionConflictError(DiagnosisStoreError):
    """expected_version 与当前版本不一致（409，响应携带 current_version）。"""

    def __init__(self, current_version: int):
        super().__init__("诊断状态版本冲突")
        self.current_version = int(current_version)


class DiagnosisIdempotentReplay(DiagnosisStoreError):
    """同一幂等键已处理过：直接重放首次结果，不重复执行。"""

    def __init__(self, record: dict):
        super().__init__("幂等重放")
        self.record = record


class DiagnosisIdempotencyConflictError(DiagnosisStoreError):
    """同一幂等键被用于不同请求内容（409 IDEMPOTENCY_KEY_CONFLICT）。

    不能把首次结果当成新请求的答案重放，否则用户会拿到与本次提问无关的
    旧报告；因此显式冲突，要求客户端换用新的 client_message_id。
    """

    def __init__(self, diagnosis_id: str = ""):
        super().__init__("幂等键内容冲突")
        self.diagnosis_id = diagnosis_id


class DiagnosisTicketConflictError(DiagnosisStoreError):
    """诊断已关联到另一张工单（409 DIAGNOSIS_TICKET_CONFLICT）。"""

    def __init__(self, ticket_id: str = ""):
        super().__init__("诊断已关联其他工单")
        self.ticket_id = ticket_id


class DiagnosisStore:
    """诊断状态存储。db_path 可注入（测试用临时库）。"""

    def __init__(self, db_path: str | os.PathLike[str] | None = None, recover: bool = True):
        configured = os.getenv("DIAGNOSIS_DB_PATH", "").strip()
        self.db_path = str(db_path or configured or DEFAULT_DB_PATH)
        parent = os.path.dirname(os.path.abspath(self.db_path))
        try:
            os.makedirs(parent, exist_ok=True)
            with self._db() as conn:
                conn.executescript(_SCHEMA)
            self._migrate()
        except (OSError, sqlite3.Error) as e:
            raise DiagnosisStoreError(f"初始化诊断数据库失败：{type(e).__name__}") from e
        if recover:
            self.recover_interrupted()

    def _migrate(self) -> None:
        """非破坏性迁移：补齐幂等指纹列与用户级幂等索引。

        - `diagnosis_actions.request_fingerprint`：新增列，存量行为空串，
          语义为「只重放、不判内容冲突」，旧数据仍可正常重放；
        - `diagnoses(user_id, client_message_id)` 唯一索引：与 API 层用户级幂等
          作用域保持一致；若历史数据已存在重复（旧版缺陷留下的重复诊断），
          降级为普通索引并告警，绝不删除用户数据（新的重复仍由事务内检查阻止）。
        """
        with self._db() as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(diagnosis_actions)")}
            if columns and "request_fingerprint" not in columns:
                conn.execute(
                    "ALTER TABLE diagnosis_actions "
                    "ADD COLUMN request_fingerprint TEXT NOT NULL DEFAULT ''"
                )
        try:
            with self._db() as conn:
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_diagnoses_user_create_idem
                    ON diagnoses(user_id, client_message_id)
                    WHERE client_message_id IS NOT NULL
                    """
                )
        except sqlite3.IntegrityError:
            logger.warning({
                "event": "diagnosis_duplicate_idempotency_keys",
                "detail": "历史数据存在同用户重复 client_message_id，跳过唯一索引；"
                          "幂等仍由 BEGIN IMMEDIATE 事务内检查保证",
            })
            with self._db() as conn:
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_diagnoses_user_create_lookup
                    ON diagnoses(user_id, client_message_id)
                    WHERE client_message_id IS NOT NULL
                    """
                )

    # ------------------------------------------------------------------ 连接 / 序列化

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @contextlib.contextmanager
    def _db(self):
        """短连接上下文：异常回滚、正常提交，退出时关闭（Windows 下不滞留文件句柄）。"""
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _dump_state(state: dict | None) -> str:
        return json.dumps(state or {}, ensure_ascii=False)

    @staticmethod
    def _load_state(raw: Any) -> dict:
        if isinstance(raw, str) and raw.strip():
            try:
                loaded = json.loads(raw)
                return loaded if isinstance(loaded, dict) else {}
            except (ValueError, TypeError):
                return {}
        return {}

    def _row_to_record(self, row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        record = dict(row)
        record["state"] = self._load_state(record.pop("state_json", ""))
        return record

    # ------------------------------------------------------------------ 创建 / 查询

    def create(
        self,
        user_id: str,
        conversation_id: str,
        query: str,
        client_message_id: str | None = None,
        history: list[dict] | None = None,
    ) -> tuple[dict, bool]:
        """创建诊断；同一用户同一 client_message_id 只创建一条（幂等）。

        幂等作用域是 `(user_id, client_message_id)`，与 API 路由层一致：
        首轮尚无 conversation_id 时服务端每次请求都会新建会话，若仍按
        `(conversation_id, client_message_id)` 判定，客户端重试就会重复建诊断。
        判定在 `BEGIN IMMEDIATE` 事务内完成（跨进程串行），并与用户级唯一索引
        同源；同键不同 content 明确抛冲突，不重放错误结果。

        返回 (record, created)：created=False 表示幂等命中，不重复创建。
        """
        if client_message_id:
            existing = self.get_by_user_create_idempotency(user_id, client_message_id)
            if existing is not None:
                assert_same_create_request(existing, query)
                return existing, False

        diagnosis_id = f"diag-{uuid.uuid4().hex[:12]}"
        now = _now_iso()
        state = {
            "query": query,
            "history": list(history or []),
            "slots": {},
            "answers": [],
            "asked_questions": [],
            "pending_question": None,
            "pending_steps": [],
            "completed_steps": [],
            "iteration_count": 0,
            "evidence": [],
            "report": "",
            "messages": [],
            "failure": None,
        }
        try:
            with self._db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if client_message_id:
                    row = conn.execute(
                        """
                        SELECT * FROM diagnoses
                        WHERE user_id = ? AND client_message_id = ?
                        ORDER BY created_at, diagnosis_id LIMIT 1
                        """,
                        (user_id, client_message_id),
                    ).fetchone()
                    if row is not None:
                        conn.execute("ROLLBACK")
                        existing = self._row_to_record(row)
                        assert existing is not None
                        assert_same_create_request(existing, query)
                        return existing, False
                conn.execute(
                    """
                    INSERT INTO diagnoses (
                        diagnosis_id, conversation_id, user_id, status, version,
                        client_message_id, state_json, report, ticket_id, error_code,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, '', NULL, '', ?, ?)
                    """,
                    (
                        diagnosis_id, conversation_id, user_id, STATUS_CREATED, 1,
                        client_message_id, self._dump_state(state), now, now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM diagnoses WHERE diagnosis_id = ?", (diagnosis_id,)
                ).fetchone()
                conn.execute("COMMIT")
        except sqlite3.IntegrityError:
            existing = self.get_by_user_create_idempotency(user_id, client_message_id or "")
            if existing is not None:
                assert_same_create_request(existing, query)
                return existing, False
            raise DiagnosisStoreError("创建诊断失败：幂等键冲突") from None
        except sqlite3.Error as e:
            raise DiagnosisStoreError(f"创建诊断失败：{type(e).__name__}") from e
        record = self._row_to_record(row)
        assert record is not None
        return record, True

    def get_by_user_create_idempotency(self, user_id: str, client_message_id: str) -> dict | None:
        """按用户级幂等键查首轮诊断（无 conversation_id 重试也能命中首次结果）。"""
        if not user_id or not client_message_id:
            return None
        try:
            with self._db() as conn:
                row = conn.execute(
                    """
                    SELECT * FROM diagnoses
                    WHERE user_id = ? AND client_message_id = ?
                    ORDER BY created_at, diagnosis_id LIMIT 1
                    """,
                    (user_id, client_message_id),
                ).fetchone()
        except sqlite3.Error as e:
            raise DiagnosisStoreError(f"查询幂等记录失败：{type(e).__name__}") from e
        return self._row_to_record(row)

    def get_by_create_idempotency(self, conversation_id: str, client_message_id: str) -> dict | None:
        if not conversation_id or not client_message_id:
            return None
        try:
            with self._db() as conn:
                row = conn.execute(
                    """
                    SELECT * FROM diagnoses
                    WHERE conversation_id = ? AND client_message_id = ?
                    """,
                    (conversation_id, client_message_id),
                ).fetchone()
        except sqlite3.Error as e:
            raise DiagnosisStoreError(f"查询幂等记录失败：{type(e).__name__}") from e
        return self._row_to_record(row)

    def get(
        self,
        diagnosis_id: str,
        user_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict | None:
        """按 ID 查询；携带 user_id / conversation_id 时一并校验归属。

        归属不符与不存在返回同一个 None（API 统一 404，不泄露存在性）。
        """
        if not diagnosis_id:
            return None
        try:
            with self._db() as conn:
                row = conn.execute(
                    "SELECT * FROM diagnoses WHERE diagnosis_id = ?", (diagnosis_id,)
                ).fetchone()
        except sqlite3.Error as e:
            raise DiagnosisStoreError(f"查询诊断失败：{type(e).__name__}") from e
        record = self._row_to_record(row)
        if record is None:
            return None
        if user_id is not None and record.get("user_id") != user_id:
            return None
        if conversation_id is not None and record.get("conversation_id") != conversation_id:
            return None
        return record

    # ------------------------------------------------------------------ 执行 / 状态迁移

    def has_action(self, diagnosis_id: str, client_message_id: str | None) -> bool:
        """该诊断是否已处理过这个幂等键（用于终态重试直接重放而非报 409）。"""
        if not diagnosis_id or not client_message_id:
            return False
        try:
            with self._db() as conn:
                row = conn.execute(
                    """
                    SELECT 1 FROM diagnosis_actions
                    WHERE diagnosis_id = ? AND client_message_id = ?
                    """,
                    (diagnosis_id, client_message_id),
                ).fetchone()
        except sqlite3.Error as e:
            raise DiagnosisStoreError(f"查询幂等记录失败：{type(e).__name__}") from e
        return row is not None

    def begin_run(
        self,
        diagnosis_id: str,
        user_id: str,
        expected_version: int | None = None,
        client_message_id: str | None = None,
        action: str = "run",
        request_fingerprint: str | None = None,
        lease_seconds: float | None = None,
    ) -> dict:
        """原子进入 running：校验归属 / 状态 / 版本 / 幂等，成功则 version+1。

        - running 且心跳在租约内 → DiagnosisBusyError（真的在跑）；
        - running 但已超出租约（执行线程失联，典型为客户端断开后线程卡死）
          → 按「中断」收尾（状态内记录 last_interrupt）后由本次请求接管，
          不让诊断永久卡在 running/BUSY；旧线程若迟到写库，版本 CAS 会拒绝；
        - 终态 → DiagnosisTerminalError；
        - expected_version 不匹配 → DiagnosisVersionConflictError；
        - 同诊断同 client_message_id 已执行且内容一致 → DiagnosisIdempotentReplay；
        - 同键但请求内容不同 → DiagnosisIdempotencyConflictError（不重放旧结果）。
        """
        now = _now_iso()
        try:
            with self._db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM diagnoses WHERE diagnosis_id = ?", (diagnosis_id,)
                ).fetchone()
                if row is None or row["user_id"] != user_id:
                    conn.execute("ROLLBACK")
                    raise DiagnosisNotFoundError("诊断不存在")
                # 幂等键已处理：内容一致才重放首次占用，内容不同明确冲突
                if client_message_id:
                    seen = conn.execute(
                        """
                        SELECT request_fingerprint FROM diagnosis_actions
                        WHERE diagnosis_id = ? AND client_message_id = ?
                        """,
                        (diagnosis_id, client_message_id),
                    ).fetchone()
                    if seen is not None:
                        stored = (seen["request_fingerprint"] or "").strip()
                        conn.execute("ROLLBACK")
                        if request_fingerprint and stored and stored != request_fingerprint:
                            raise DiagnosisIdempotencyConflictError(diagnosis_id)
                        raise DiagnosisIdempotentReplay(self._row_to_record(row) or {})
                status = row["status"]
                takeover_state: dict | None = None
                if status == STATUS_RUNNING:
                    if not is_run_stale(row["updated_at"], lease_seconds):
                        conn.execute("ROLLBACK")
                        raise DiagnosisBusyError("诊断正在执行")
                    # 租约过期：把上一次失联的执行按中断收尾，再交给本次执行
                    takeover_state = self._load_state(row["state_json"])
                    takeover_state["last_interrupt"] = {
                        "outcome": "interrupted",
                        "error_code": error_codes.DIAGNOSIS_STREAM_ABORTED,
                        "reason": "执行线程超出租约没有心跳，判定为中断",
                        "last_seen_at": row["updated_at"],
                        "detected_at": now,
                    }
                    logger.warning({
                        "event": "diagnosis_stale_run_reclaimed",
                        "diagnosis_id": diagnosis_id,
                        "last_seen_at": row["updated_at"],
                    })
                if status in TERMINAL_STATUSES:
                    conn.execute("ROLLBACK")
                    raise DiagnosisTerminalError(status)
                if expected_version is not None and int(row["version"]) != int(expected_version):
                    current = int(row["version"])
                    conn.execute("ROLLBACK")
                    raise DiagnosisVersionConflictError(current)
                if client_message_id:
                    conn.execute(
                        """
                        INSERT INTO diagnosis_actions (
                            diagnosis_id, client_message_id, action, created_at, request_fingerprint
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (diagnosis_id, client_message_id, action, now, request_fingerprint or ""),
                    )
                new_version = int(row["version"]) + 1
                if takeover_state is None:
                    conn.execute(
                        """
                        UPDATE diagnoses
                        SET status = ?, version = ?, updated_at = ?
                        WHERE diagnosis_id = ? AND version = ?
                        """,
                        (STATUS_RUNNING, new_version, now, diagnosis_id, int(row["version"])),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE diagnoses
                        SET status = ?, version = ?, state_json = ?, updated_at = ?
                        WHERE diagnosis_id = ? AND version = ?
                        """,
                        (
                            STATUS_RUNNING, new_version, self._dump_state(takeover_state),
                            now, diagnosis_id, int(row["version"]),
                        ),
                    )
                row = conn.execute(
                    "SELECT * FROM diagnoses WHERE diagnosis_id = ?", (diagnosis_id,)
                ).fetchone()
                conn.execute("COMMIT")
        except sqlite3.Error as e:
            raise DiagnosisStoreError(f"更新诊断状态失败：{type(e).__name__}") from e
        record = self._row_to_record(row)
        assert record is not None
        return record

    def heartbeat(self, diagnosis_id: str, expected_version: int | None = None) -> bool:
        """续租：仅刷新 running 记录的 updated_at（不推进版本、不改状态）。

        返回 True 表示续租成功；记录已不是该版本的 running 时返回 False
        （执行已结束或被取消），调用方应停止续租。失败绝不抛异常打断主流程。
        """
        now = _now_iso()
        sql = """
            UPDATE diagnoses SET updated_at = ?
            WHERE diagnosis_id = ? AND status = ?
        """
        params: list[Any] = [now, diagnosis_id, STATUS_RUNNING]
        if expected_version is not None:
            sql += " AND version = ?"
            params.append(int(expected_version))
        try:
            with self._db() as conn:
                cursor = conn.execute(sql, tuple(params))
                return bool(cursor.rowcount)
        except sqlite3.Error as e:
            logger.warning({
                "event": "diagnosis_heartbeat_failed",
                "diagnosis_id": diagnosis_id,
                "detail": type(e).__name__,
            })
            return False

    def save(
        self,
        diagnosis_id: str,
        expected_version: int,
        status: str,
        state: dict | None = None,
        report: str | None = None,
        error_code: str = "",
        pending_question: dict | None = None,
        ticket_id: str | None = None,
    ) -> dict:
        """CAS 保存状态：status + state_json（可选 report/ticket/error）。

        版本不匹配说明该诊断已被其他请求推进 → DiagnosisVersionConflictError，
        调用方不得覆盖别人的结果。
        """
        if status not in VALID_STATUSES:
            raise DiagnosisStoreError(f"非法诊断状态：{status}")
        now = _now_iso()
        try:
            with self._db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM diagnoses WHERE diagnosis_id = ?", (diagnosis_id,)
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise DiagnosisNotFoundError("诊断不存在")
                if int(row["version"]) != int(expected_version):
                    current = int(row["version"])
                    conn.execute("ROLLBACK")
                    raise DiagnosisVersionConflictError(current)
                payload = state if state is not None else self._load_state(row["state_json"])
                if pending_question is not None:
                    payload = {**payload, "pending_question": pending_question}
                new_version = int(row["version"]) + 1
                conn.execute(
                    """
                    UPDATE diagnoses
                    SET status = ?, version = ?, state_json = ?, report = ?,
                        error_code = ?, ticket_id = COALESCE(?, ticket_id), updated_at = ?
                    WHERE diagnosis_id = ? AND version = ?
                    """,
                    (
                        status, new_version, self._dump_state(payload),
                        report if report is not None else row["report"],
                        error_code, ticket_id, now, diagnosis_id, int(row["version"]),
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM diagnoses WHERE diagnosis_id = ?", (diagnosis_id,)
                ).fetchone()
                conn.execute("COMMIT")
        except sqlite3.Error as e:
            raise DiagnosisStoreError(f"保存诊断状态失败：{type(e).__name__}") from e
        record = self._row_to_record(row)
        assert record is not None
        return record

    def cancel(self, diagnosis_id: str, user_id: str, expected_version: int | None = None) -> dict:
        """取消诊断（幂等）：已取消直接返回；终态 / 版本冲突按契约报错。"""
        record = self.get(diagnosis_id, user_id=user_id)
        if record is None:
            raise DiagnosisNotFoundError("诊断不存在")
        if record["status"] == STATUS_CANCELLED:
            return record
        if record["status"] in TERMINAL_STATUSES:
            raise DiagnosisTerminalError(record["status"])
        verify = record["version"] if expected_version is None else expected_version
        return self.save(
            diagnosis_id,
            expected_version=verify,
            status=STATUS_CANCELLED,
            state=record["state"],
            error_code="DIAGNOSIS_CANCELLED",
        )

    def attach_ticket(
        self,
        diagnosis_id: str,
        user_id: str,
        ticket_id: str,
        version: int | None = None,
    ) -> dict:
        """把工单号原子挂到诊断上（转人工关联的唯一入口）。

        规则与工单建单保持一致，避免「显示已转人工但实际没关联」：
        - created / waiting_user → handed_off（终态），version+1；
        - completed / failed（已出报告或已失败）→ 只记录 ticket_id，
          不改终态（人工仍能看到报告与工单关联）；
        - 同一 ticket_id 重复挂载 → 幂等返回，不重复计数；
        - 已关联其他工单 → DiagnosisTicketConflictError；
        - running → DiagnosisBusyError（执行中不允许转人工，避免 CAS 冲突）；
        - cancelled → DiagnosisTerminalError；
        - 归属不符 / 不存在 → DiagnosisNotFoundError（统一 404，不泄露存在性）；
        - version 不匹配 → DiagnosisVersionConflictError（带 current_version）。
        """
        if not diagnosis_id or not ticket_id:
            raise DiagnosisStoreError("诊断标识或工单标识为空")
        now = _now_iso()
        try:
            with self._db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM diagnoses WHERE diagnosis_id = ?", (diagnosis_id,)
                ).fetchone()
                if row is None or not user_id or row["user_id"] != user_id:
                    conn.execute("ROLLBACK")
                    raise DiagnosisNotFoundError("诊断不存在")
                current_version = int(row["version"])
                status = row["status"]
                bound = (row["ticket_id"] or "").strip()
                if bound and bound != ticket_id:
                    conn.execute("ROLLBACK")
                    raise DiagnosisTicketConflictError(bound)
                if bound == ticket_id and status == STATUS_HANDED_OFF:
                    conn.execute("ROLLBACK")
                    record = self._row_to_record(row)
                    assert record is not None
                    return record
                if version is not None and int(version) != current_version:
                    conn.execute("ROLLBACK")
                    raise DiagnosisVersionConflictError(current_version)
                if status == STATUS_RUNNING:
                    conn.execute("ROLLBACK")
                    raise DiagnosisBusyError("诊断正在执行，稍后再转人工")
                if status in (STATUS_CANCELLED, STATUS_HANDED_OFF):
                    conn.execute("ROLLBACK")
                    raise DiagnosisTerminalError(status)
                new_status = (
                    status if status in (STATUS_COMPLETED, STATUS_FAILED)
                    else STATUS_HANDED_OFF
                )
                new_version = current_version + 1
                conn.execute(
                    """
                    UPDATE diagnoses
                    SET status = ?, ticket_id = ?, version = ?, updated_at = ?
                    WHERE diagnosis_id = ? AND version = ?
                    """,
                    (new_status, ticket_id, new_version, now, diagnosis_id, current_version),
                )
                row = conn.execute(
                    "SELECT * FROM diagnoses WHERE diagnosis_id = ?", (diagnosis_id,)
                ).fetchone()
                conn.execute("COMMIT")
        except sqlite3.Error as e:
            raise DiagnosisStoreError(f"关联工单失败：{type(e).__name__}") from e
        record = self._row_to_record(row)
        assert record is not None
        return record

    def mark_handed_off(
        self, diagnosis_id: str, ticket_id: str, version: int | None = None,
        user_id: str | None = None,
    ) -> dict | None:
        """诊断转人工（宽松包装）：失败时不抛异常，返回当前记录。

        仅保留给不需要强一致语义的调用方；建单主流程必须使用
        `attach_ticket`，否则会出现「建单成功但关联失败」却对用户显示已转人工。
        """
        record = self.get(diagnosis_id, user_id=user_id)
        if record is None:
            return None
        try:
            return self.attach_ticket(
                diagnosis_id, record["user_id"], ticket_id, version,
            )
        except DiagnosisStoreError:
            return self.get(diagnosis_id, user_id=user_id)

    def recover_interrupted(self) -> int:
        """进程启动恢复：残留 running → failed（服务重启），返回处理条数。"""
        now = _now_iso()
        try:
            with self._db() as conn:
                cursor = conn.execute(
                    """
                    UPDATE diagnoses
                    SET status = ?, error_code = 'SERVICE_RESTARTED', updated_at = ?
                    WHERE status = ?
                    """,
                    (STATUS_FAILED, now, STATUS_RUNNING),
                )
                return int(cursor.rowcount or 0)
        except sqlite3.Error as e:
            raise DiagnosisStoreError(f"恢复悬挂诊断失败：{type(e).__name__}") from e


__all__ = [
    "DiagnosisStore",
    "DiagnosisStoreError",
    "DiagnosisNotFoundError",
    "DiagnosisBusyError",
    "DiagnosisTerminalError",
    "DiagnosisVersionConflictError",
    "DiagnosisTicketConflictError",
    "DiagnosisIdempotentReplay",
    "DiagnosisIdempotencyConflictError",
    "action_fingerprint",
    "assert_same_create_request",
    "normalize_request_query",
    "STATUS_CREATED",
    "STATUS_RUNNING",
    "STATUS_WAITING_USER",
    "STATUS_COMPLETED",
    "STATUS_FAILED",
    "STATUS_HANDED_OFF",
    "STATUS_CANCELLED",
    "VALID_STATUSES",
    "TERMINAL_STATUSES",
    "DEFAULT_DB_PATH",
    "DEFAULT_RUN_LEASE_SECONDS",
    "run_lease_seconds",
    "is_run_stale",
]
