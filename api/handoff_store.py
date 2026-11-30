"""轻量人工工单存储（SQLite 标准库，无 ORM）。

设计要点：
- 仅使用标准库 sqlite3：与 Chroma 向量库、内存对话记忆完全隔离，互不影响；
- 路径由环境变量 HANDOFF_DB_PATH 配置，未配置时 HandoffStoreError
  （路由层转换为 503 HANDOFF_DB_NOT_CONFIGURED），绝不静默落到默认路径；
- 每次操作独立开短连接（同步 def 路由跑在线程池，连接不复用即天然线程安全），
  初始化时自动建表，并对存量库做「先补列、再建索引」的可重复迁移：
  只加列/加索引，不删列、不改写既有行，旧工单数据完整保留；
- 用户访问凭证为创建时生成的随机 access_key（token_urlsafe(32)，高熵）：
  数据库只存 SHA-256 哈希（access_key_hash），明文仅在创建响应中出现一次；
  行转换（_row_to_ticket）始终剥离哈希列，任何接口不得回显凭证材料；
- 幂等键作用域为 (user_id, conversation_id, client_message_id)：
  同一用户同一会话内重试不重复建单、不重复下发凭证；
  不同用户 / 不同会话复用同一键互不影响；
- retrieval_sources 入库序列化为 JSON 文本，读取时尽力解析回原结构，
  解析失败返回原始字符串（写入方可能是字符串也可能是列表）。
"""
import hashlib
import json
import os
import secrets
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any

from utils.logger_handler import logger

# 工单状态机：pending → processing → resolved / closed
STATUS_PENDING = "pending"
STATUS_PROCESSING = "processing"
STATUS_RESOLVED = "resolved"
STATUS_CLOSED = "closed"

VALID_STATUSES: frozenset[str] = frozenset({
    STATUS_PENDING, STATUS_PROCESSING, STATUS_RESOLVED, STATUS_CLOSED,
})

# 建表语句只负责「新库」；任何索引都必须在补列完成后再建。
# 旧库升级时 CREATE TABLE IF NOT EXISTS 不会改表结构，若索引写在这里，
# 就可能在 ALTER 补列之前引用不存在的列（历史故障：no such column diagnosis_id）。
_SCHEMA = """
CREATE TABLE IF NOT EXISTS handoff_tickets (
    ticket_id            TEXT PRIMARY KEY,
    access_key_hash      TEXT NOT NULL,
    user_id              TEXT NOT NULL DEFAULT '',
    conversation_id      TEXT NOT NULL,
    user_question        TEXT NOT NULL,
    recent_conversations TEXT NOT NULL DEFAULT '',
    conversation_summary TEXT NOT NULL DEFAULT '',
    retrieval_sources    TEXT NOT NULL DEFAULT '',
    diagnostic_result    TEXT NOT NULL DEFAULT '',
    handoff_reason       TEXT NOT NULL DEFAULT '',
    diagnosis_id         TEXT,
    diagnosis_version    INTEGER,
    diagnosis_context    TEXT NOT NULL DEFAULT '',
    client_message_id    TEXT,
    status               TEXT NOT NULL DEFAULT 'pending',
    human_reply          TEXT,
    human_replies        TEXT,
    live_messages        TEXT NOT NULL DEFAULT '',
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
"""

# 存量库补列清单（按版本追加，只增不改）：列名 → 列定义。
# 每次启动都按 PRAGMA 现状逐列判断，已存在即跳过，因此迁移可重复执行。
_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("human_replies", "TEXT"),
    ("live_messages", "TEXT NOT NULL DEFAULT ''"),
    ("diagnosis_id", "TEXT"),
    ("diagnosis_version", "INTEGER"),
    ("diagnosis_context", "TEXT NOT NULL DEFAULT ''"),
    ("client_message_id", "TEXT"),
    ("user_id", "TEXT NOT NULL DEFAULT ''"),
)

# 幂等键作用域：同一用户 + 同一会话内，同一 client_message_id 只建一张工单。
# 不同用户 / 不同会话使用相同键互不影响（旧版按 diagnosis_id 判定，
# 作用域与「用户/会话」不一致，重试判定可能跨会话）。
_IDEM_UNIQUE_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_handoff_tickets_scope_idem
    ON handoff_tickets(user_id, conversation_id, client_message_id)
    WHERE client_message_id IS NOT NULL
"""
_IDEM_LOOKUP_INDEX = """
CREATE INDEX IF NOT EXISTS idx_handoff_tickets_scope_lookup
    ON handoff_tickets(user_id, conversation_id, client_message_id)
    WHERE client_message_id IS NOT NULL
"""

# access_key 随机字节数（token_urlsafe(32) → 43 字符 URL 安全文本，约 192 bit 熵）
ACCESS_KEY_BYTES = 32


class HandoffStoreError(Exception):
    """存储层内部错误（建表 / 连接失败等）。"""


class HandoffStore:
    """人工工单 SQLite 存储。"""

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or os.getenv("HANDOFF_DB_PATH", "")
        if not self.db_path:
            raise HandoffStoreError("未配置 HANDOFF_DB_PATH 环境变量，无法使用工单存储")
        parent = os.path.dirname(os.path.abspath(self.db_path))
        try:
            os.makedirs(parent, exist_ok=True)
            with self._connect() as conn:
                conn.executescript(_SCHEMA)
                self._migrate(conn)
        except sqlite3.Error as e:
            raise HandoffStoreError(
                f"初始化工单数据库失败：{type(e).__name__}: {e}"
            ) from e

    @staticmethod
    def _columns(conn: sqlite3.Connection) -> set[str]:
        return {row["name"] for row in conn.execute("PRAGMA table_info(handoff_tickets)")}

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """非破坏性增量迁移：先补列，再建索引，可重复执行。

        顺序是硬性要求：所有索引都引用（可能刚刚才补上的）列，必须先 ALTER 再
        CREATE INDEX，否则旧库会在初始化阶段直接失败。迁移只加列/加索引，
        不删列、不改写既有行，旧工单数据完整保留。
        """
        existing = self._columns(conn)
        for column, ddl in _MIGRATION_COLUMNS:
            if column not in existing:
                conn.execute(f"ALTER TABLE handoff_tickets ADD COLUMN {column} {ddl}")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_handoff_tickets_conversation "
            "ON handoff_tickets(conversation_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_handoff_tickets_status "
            "ON handoff_tickets(status)"
        )
        # 唯一索引单独一段：历史数据若已存在同作用域重复键，降级为普通索引
        # （不删数据、不改行），重复建单仍由事务内查询 + 业务层兜底阻止。
        try:
            with self._connect() as idem_conn:
                idem_conn.execute(_IDEM_UNIQUE_INDEX)
        except sqlite3.IntegrityError:
            logger.warning({
                "event": "handoff_duplicate_idempotency_keys",
                "detail": "历史工单存在同用户/会话重复 client_message_id，"
                          "唯一索引降级为普通索引；建单幂等仍由查询拦截",
            })
            with self._connect() as lookup_conn:
                lookup_conn.execute(_IDEM_LOOKUP_INDEX)
        except sqlite3.Error as e:
            raise HandoffStoreError(
                f"创建幂等索引失败：{type(e).__name__}"
            ) from e

    # ------------------------------------------------------------------ 连接

    def _connect(self) -> sqlite3.Connection:
        db_path = self.db_path
        assert db_path is not None  # __init__ 已校验 HANDOFF_DB_PATH 非空
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat(timespec="seconds")

    # ------------------------------------------------------------------ 序列化

    @staticmethod
    def _dump_sources(retrieval_sources: Any) -> str:
        if retrieval_sources is None:
            return ""
        if isinstance(retrieval_sources, str):
            return retrieval_sources
        return json.dumps(retrieval_sources, ensure_ascii=False)

    @staticmethod
    def _loads_maybe(raw: Any) -> Any:
        if isinstance(raw, str) and raw[:1] in ("[", "{"):
            try:
                return json.loads(raw)
            except (ValueError, TypeError):
                pass
        return raw

    @staticmethod
    def _hash_access_key(access_key: str) -> str:
        """access_key 只存 SHA-256 哈希（密钥本身高熵，无需慢哈希）。"""
        return hashlib.sha256(access_key.encode("utf-8")).hexdigest()

    @staticmethod
    def _load_replies(raw: Any) -> list[dict]:
        """解析多轮人工回复日志（JSON 数组）。兼容旧单条 human_reply。"""
        loaded = HandoffStore._loads_maybe(raw)
        if isinstance(loaded, list) and all(isinstance(x, dict) for x in loaded):
            return [x for x in loaded if x.get("content")]
        return []

    @staticmethod
    def _load_messages(raw: Any) -> list[dict]:
        """解析工单的实时对话日志（live_messages，JSON 数组）。"""
        loaded = HandoffStore._loads_maybe(raw)
        if isinstance(loaded, list) and all(isinstance(x, dict) for x in loaded):
            return loaded
        return []

    @staticmethod
    def _row_to_ticket(row: sqlite3.Row | dict | None) -> dict | None:
        if row is None:
            return None
        ticket = dict(row)
        # 凭证材料永不外泄：哈希列在任何对外形态中都被剥离
        ticket.pop("access_key_hash", None)
        legacy = (ticket.get("human_reply") or "").strip()
        replies = HandoffStore._load_replies(ticket.get("human_replies"))
        ticket.pop("human_replies", None)
        # 旧库仅有单条 human_reply 时补成回复历史，避免历史回复丢失
        if not replies and legacy:
            replies = [{"content": legacy, "created_at": ticket.get("updated_at")}]
        ticket["replies"] = replies
        ticket["human_reply"] = (replies[-1]["content"] if replies else None) or (legacy or None)
        ticket["live_messages"] = HandoffStore._load_messages(ticket.get("live_messages"))
        ticket["retrieval_sources"] = HandoffStore._loads_maybe(ticket.get("retrieval_sources"))
        ticket["recent_conversations"] = HandoffStore._loads_maybe(ticket.get("recent_conversations"))
        ticket["diagnosis_context"] = HandoffStore._loads_maybe(ticket.get("diagnosis_context")) or {}
        if not isinstance(ticket["diagnosis_context"], dict):
            ticket["diagnosis_context"] = {}
        return ticket

    def find_by_diagnosis_idempotency(self, diagnosis_id: str, client_message_id: str) -> dict | None:
        """同一诊断 + 同一幂等键的工单已存在时返回它（兼容旧版作用域，重试不重复建单）。"""
        if not diagnosis_id or not client_message_id:
            return None
        try:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT * FROM handoff_tickets
                    WHERE diagnosis_id = ? AND client_message_id = ?
                    ORDER BY created_at, ticket_id LIMIT 1
                    """,
                    (diagnosis_id, client_message_id),
                ).fetchone()
        except sqlite3.Error as e:
            raise HandoffStoreError(f"查询工单幂等记录失败：{type(e).__name__}") from e
        return self._row_to_ticket(row)

    def find_by_idempotency_scope(
        self,
        user_id: str,
        conversation_id: str,
        client_message_id: str,
    ) -> dict | None:
        """按「用户 + 会话 + 幂等键」查已存在工单（重试不重复建单的作用域）。

        幂等键只在同一用户同一会话内生效：不同用户或不同会话复用同一个
        client_message_id 视为不同请求，互不干扰。
        """
        if not client_message_id:
            return None
        try:
            with self._connect() as conn:
                if conversation_id:
                    row = conn.execute(
                        """
                        SELECT * FROM handoff_tickets
                        WHERE user_id = ? AND conversation_id = ? AND client_message_id = ?
                        ORDER BY created_at, ticket_id LIMIT 1
                        """,
                        (user_id or "", conversation_id, client_message_id),
                    ).fetchone()
                else:
                    # 未提供会话标识时按用户级作用域判定（避免重复建单）
                    row = conn.execute(
                        """
                        SELECT * FROM handoff_tickets
                        WHERE user_id = ? AND client_message_id = ?
                        ORDER BY created_at, ticket_id LIMIT 1
                        """,
                        (user_id or "", client_message_id),
                    ).fetchone()
        except sqlite3.Error as e:
            raise HandoffStoreError(f"查询工单幂等记录失败：{type(e).__name__}") from e
        return self._row_to_ticket(row)

    def find_idempotent_ticket(
        self,
        user_id: str,
        conversation_id: str,
        client_message_id: str,
        diagnosis_id: str | None = None,
    ) -> dict | None:
        """幂等重试查单：先按用户/会话作用域，再回退旧版（诊断 + 键）。

        回退分支只用于升级前已建的老工单：它们的 user_id 列为空，
        按新作用域查不到；若此时仍按新键建单，会重复建单并再次下发凭证。
        """
        found = self.find_by_idempotency_scope(user_id, conversation_id, client_message_id)
        if found is None and diagnosis_id:
            found = self.find_by_diagnosis_idempotency(diagnosis_id, client_message_id)
        return found

    # ------------------------------------------------------------------ 写入

    def create(
        self,
        user_question: str,
        conversation_id: str | None = None,
        recent_conversations: Any = None,
        conversation_summary: str = "",
        retrieval_sources: Any = None,
        diagnostic_result: str = "",
        handoff_reason: str = "",
        diagnosis_id: str | None = None,
        diagnosis_version: int | None = None,
        evidence_summary: Any = None,
        pending_question: Any = None,
        client_message_id: str | None = None,
        diagnosis_context: Any = None,
        user_id: str = "",
    ) -> tuple[dict, str]:
        """创建工单（status=pending），生成随机 access_key。

        返回 (工单字典[不含凭证], 明文 access_key)：明文只在创建时返回一次，
        数据库仅存哈希。conversation_id 仅用于会话关联，不是访问凭证。
        recent_conversations 为最近对话内容，序列化 JSON 存储（与
        retrieval_sources 同规则）。

        诊断关联（升级新增）：diagnosis_id / diagnosis_version 记录来源诊断；
        evidence_summary / pending_question / diagnosis_context 序列化为
        diagnosis_context JSON，供人工查看排查摘要（已确认事实、缺口、引用）；
        幂等键作用域为 (user_id, conversation_id, client_message_id)：
        同一作用域重试返回 (已存在工单, "")，不重复建单、不重新下发凭证；
        不同用户 / 不同会话使用同一键互不影响。
        """
        conversation = (conversation_id or "").strip() or uuid.uuid4().hex
        scope_user = (user_id or "").strip()
        if client_message_id:
            existing = self.find_idempotent_ticket(
                scope_user, conversation, client_message_id, diagnosis_id,
            )
            if existing is not None:
                return existing, ""

        context: dict = {}
        if isinstance(diagnosis_context, dict):
            context.update(diagnosis_context)
        if evidence_summary is not None:
            context["evidence_summary"] = evidence_summary
        if pending_question is not None:
            context["pending_question"] = pending_question
        access_key = secrets.token_urlsafe(ACCESS_KEY_BYTES)
        now = self._now()
        stored = {
            "ticket_id": uuid.uuid4().hex,
            "access_key_hash": self._hash_access_key(access_key),
            "user_id": scope_user,
            "conversation_id": conversation,
            "user_question": user_question,
            "recent_conversations": self._dump_sources(recent_conversations),
            "conversation_summary": conversation_summary or "",
            "retrieval_sources": self._dump_sources(retrieval_sources),
            "diagnostic_result": diagnostic_result or "",
            "handoff_reason": handoff_reason or "",
            "diagnosis_id": diagnosis_id,
            "diagnosis_version": diagnosis_version,
            "diagnosis_context": json.dumps(context, ensure_ascii=False) if context else "",
            "client_message_id": client_message_id,
            "status": STATUS_PENDING,
            "human_reply": None,
            "live_messages": json.dumps([{
                "role": "user",
                "content": user_question,
                "created_at": now,
            }], ensure_ascii=False),
            "created_at": now,
            "updated_at": now,
        }
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO handoff_tickets (
                        ticket_id, access_key_hash, user_id, conversation_id, user_question,
                        recent_conversations, conversation_summary, retrieval_sources,
                        diagnostic_result, handoff_reason, diagnosis_id, diagnosis_version,
                        diagnosis_context, client_message_id, status, human_reply,
                        live_messages, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        stored["ticket_id"], stored["access_key_hash"], stored["user_id"],
                        stored["conversation_id"], stored["user_question"],
                        stored["recent_conversations"], stored["conversation_summary"],
                        stored["retrieval_sources"], stored["diagnostic_result"],
                        stored["handoff_reason"], stored["diagnosis_id"],
                        stored["diagnosis_version"], stored["diagnosis_context"],
                        stored["client_message_id"], stored["status"],
                        stored["human_reply"], stored["live_messages"],
                        stored["created_at"], stored["updated_at"],
                    ),
                )
        except sqlite3.IntegrityError:
            # 并发重试撞上唯一索引：返回已存在工单（无新凭证）
            existing = self.find_idempotent_ticket(
                scope_user, conversation, client_message_id or "", diagnosis_id,
            )
            if existing is not None:
                return existing, ""
            raise HandoffStoreError("创建工单失败：幂等键冲突") from None
        except sqlite3.Error as e:
            raise HandoffStoreError(f"创建工单失败：{type(e).__name__}") from e
        ticket = self._row_to_ticket(stored)
        assert ticket is not None  # stored 为字典，_row_to_ticket 必然返回字典
        return ticket, access_key

    def delete(self, ticket_id: str) -> bool:
        """删除工单（仅用于建单后诊断关联失败的补偿回滚）。

        不属于常规业务操作：工单刚创建、尚未对用户下发，关联失败时删除它
        才能保证「建单成功」与「诊断已转人工」语义一致，不留半成品工单。
        返回是否确有行被删除。
        """
        if not ticket_id:
            return False
        try:
            with self._connect() as conn:
                cursor = conn.execute(
                    "DELETE FROM handoff_tickets WHERE ticket_id = ?", (ticket_id,)
                )
                return bool(cursor.rowcount)
        except sqlite3.Error as e:
            raise HandoffStoreError(f"删除工单失败：{type(e).__name__}") from e

    def reply(self, ticket_id: str, human_reply: str, status: str = STATUS_RESOLVED) -> dict | None:
        """追加一条人工回复并更新状态；空回复仅更新状态（用于结束工单而不追加）。

        多轮回复会累积存储（human_replies 为 JSON 数组），不覆盖历史。
        工单不存在返回 None。
        """
        now = self._now()
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT human_replies, human_reply, live_messages FROM handoff_tickets WHERE ticket_id = ?",
                    (ticket_id,),
                ).fetchone()
                if row is None:
                    return None
                replies = HandoffStore._load_replies(row["human_replies"])
                live = HandoffStore._load_messages(row["live_messages"])
                legacy = (row["human_reply"] or "").strip()
                if not replies and legacy:
                    replies = [{"content": legacy, "created_at": None}]
                text = (human_reply or "").strip()
                if text:
                    replies.append({"content": text, "created_at": now})
                    live.append({"role": "human", "content": text, "created_at": now})
                serialized = json.dumps(replies, ensure_ascii=False)
                live_serialized = json.dumps(live, ensure_ascii=False)
                last = replies[-1]["content"] if replies else None
                conn.execute(
                    "UPDATE handoff_tickets SET human_reply = ?, human_replies = ?, live_messages = ?, status = ?, updated_at = ? WHERE ticket_id = ?",
                    (last, serialized, live_serialized, status, now, ticket_id),
                )
                full = conn.execute(
                    "SELECT * FROM handoff_tickets WHERE ticket_id = ?", (ticket_id,)
                ).fetchone()
        except sqlite3.Error as e:
            raise HandoffStoreError(f"更新工单失败：{type(e).__name__}") from e
        return self._row_to_ticket(full)

    # ------------------------------------------------------------------ 读取

    def get(self, ticket_id: str) -> dict | None:
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM handoff_tickets WHERE ticket_id = ?", (ticket_id,)
                ).fetchone()
        except sqlite3.Error as e:
            raise HandoffStoreError(f"查询工单失败：{type(e).__name__}") from e
        return self._row_to_ticket(row)

    def list_tickets(
        self,
        status: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[int, list[dict]]:
        """按 created_at 倒序分页。返回 (过滤后的总数, 当前页工单列表)。"""
        where = "WHERE status = ?" if status else ""
        params: list[Any] = [status] if status else []
        try:
            with self._connect() as conn:
                total = conn.execute(
                    f"SELECT COUNT(*) FROM handoff_tickets {where}", params  # noqa: S608
                ).fetchone()[0]
                rows = conn.execute(
                    f"""
                    SELECT * FROM handoff_tickets {where}
                    ORDER BY created_at DESC, ticket_id DESC
                    LIMIT ? OFFSET ?
                    """,  # noqa: S608
                    [*params, limit, offset],
                ).fetchall()
        except sqlite3.Error as e:
            raise HandoffStoreError(f"查询工单列表失败：{type(e).__name__}") from e
        tickets = [t for t in (self._row_to_ticket(r) for r in rows) if t is not None]
        return int(total), tickets

    def get_active_by_conversation(self, conversation_id: str) -> dict | None:
        """取某会话最近一张未结束（pending/processing）的工单；无则 None。"""
        if not conversation_id:
            return None
        try:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT * FROM handoff_tickets
                    WHERE conversation_id = ? AND status IN (?, ?)
                    ORDER BY created_at DESC, ticket_id DESC LIMIT 1
                    """,
                    (conversation_id, STATUS_PENDING, STATUS_PROCESSING),
                ).fetchone()
        except sqlite3.Error as e:
            raise HandoffStoreError(f"查询活动工单失败：{type(e).__name__}") from e
        return self._row_to_ticket(row)

    def append_user_message(self, conversation_id: str, content: str) -> dict | None:
        """人工接管期间，把用户新消息追加到活动工单的实时对话日志。

        返回更新后的工单（未找到活动工单时返回 None）。
        """
        if not conversation_id or not (content or "").strip():
            return None
        now = self._now()
        try:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT * FROM handoff_tickets
                    WHERE conversation_id = ? AND status IN (?, ?)
                    ORDER BY created_at DESC, ticket_id DESC LIMIT 1
                    """,
                    (conversation_id, STATUS_PENDING, STATUS_PROCESSING),
                ).fetchone()
                if row is None:
                    return None
                live = HandoffStore._load_messages(row["live_messages"])
                live.append({"role": "user", "content": content.strip(), "created_at": now})
                conn.execute(
                    "UPDATE handoff_tickets SET live_messages = ?, updated_at = ? WHERE ticket_id = ?",
                    (json.dumps(live, ensure_ascii=False), now, row["ticket_id"]),
                )
                full = conn.execute(
                    "SELECT * FROM handoff_tickets WHERE ticket_id = ?", (row["ticket_id"],)
                ).fetchone()
        except sqlite3.Error as e:
            raise HandoffStoreError(f"追加用户消息失败：{type(e).__name__}") from e
        return self._row_to_ticket(full)

    def get_by_access_key(self, ticket_id: str, access_key: str) -> dict | None:
        """用户侧查询凭证校验：access_key 与库中哈希匹配才返回工单。

        ticket 不存在、键为空或哈希不匹配统一返回 None（路由层一律 404，
        不泄露工单存在性）；比较使用 secrets.compare_digest 防时序侧信道。
        """
        if not ticket_id or not access_key:
            return None
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM handoff_tickets WHERE ticket_id = ?", (ticket_id,)
                ).fetchone()
        except sqlite3.Error as e:
            raise HandoffStoreError(f"查询工单失败：{type(e).__name__}") from e
        if row is None:
            return None
        stored = self._hash_access_key(access_key)
        if not secrets.compare_digest(stored, row["access_key_hash"]):
            return None
        return self._row_to_ticket(row)
