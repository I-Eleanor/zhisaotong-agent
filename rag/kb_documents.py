"""知识库文档身份与安全落盘：上传/替换/删除共用的路径规则。

三条约定（与 `rag/kb_manifest.py` 的清单口径一致）：

1. `document_id` = 源目录内的规范化相对路径（`/` 分隔、NFC 归一），是稳定主键；
2. `source_file` = basename，保留与现有 Chroma 元数据、`source_file` 定向检索兼容；
3. 上传先在同目录临时文件写完并 `fsync`，再 `os.replace` 原子换名；
   读取方永远只会看到「旧文件」或「完整新文件」，不会看到写了一半的内容。

为什么不用随机文件名：随机名会让「同一个逻辑文档的每次上传」都成为新身份，
替换永远被判成新增；按原始文件名（必要时加序号）落盘，重传同一份内容可以识别为不变，
需要覆盖时由调用方显式声明文档身份（`replace=true` 或 PUT 到具体 document_id）。
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sqlite3
import tempfile
import unicodedata
from pathlib import Path

MAX_DOCUMENT_ID_LENGTH = 200
MAX_ALLOCATE_ATTEMPTS = 200
TEMP_PREFIX = ".kb-upload-"
TEMP_SUFFIX = ".tmp"

_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")


class DocumentPathError(ValueError):
    """文档身份/路径不合法（越界、绝对路径、非法字符、扩展名不允许）。"""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_document_id(raw: str, allowed_types: tuple[str, ...] | list[str]) -> str:
    """把客户端给的文档身份规范成安全的相对路径；不合法直接拒绝。"""
    if not isinstance(raw, str):
        raise DocumentPathError("document_id 必须是字符串")
    value = unicodedata.normalize("NFC", raw.strip()).replace("\\", "/")
    if not value:
        raise DocumentPathError("document_id 不能为空")
    if len(value) > MAX_DOCUMENT_ID_LENGTH:
        raise DocumentPathError(f"document_id 过长（最大 {MAX_DOCUMENT_ID_LENGTH} 字符）")
    if value.startswith("/") or _DRIVE_PREFIX.match(value):
        raise DocumentPathError("document_id 必须是相对路径")
    if value.endswith("/"):
        raise DocumentPathError("document_id 不能以分隔符结尾")

    parts = value.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise DocumentPathError("document_id 不能包含空段、'.' 或 '..'")
        if any(ord(ch) < 32 for ch in part):
            raise DocumentPathError("document_id 包含控制字符")
        if part.endswith(".") or part.endswith(" "):
            raise DocumentPathError("document_id 的文件名不能以点或空格结尾")
        stem = part.split(".")[0].upper()
        if stem in _WINDOWS_RESERVED:
            raise DocumentPathError("document_id 使用了系统保留文件名")

    name = parts[-1]
    ext = os.path.splitext(name)[1].lstrip(".").lower()
    if not ext:
        raise DocumentPathError("document_id 缺少扩展名")
    if ext not in {str(t).lower() for t in allowed_types}:
        raise DocumentPathError(f"不支持的文档类型: .{ext}")
    return "/".join(parts)


def document_path(root: str, document_id: str) -> str:
    """document_id → 绝对路径，并校验仍在根目录内（防符号链接逃逸）。"""
    root_abs = os.path.realpath(os.path.abspath(root))
    candidate = os.path.realpath(os.path.join(root_abs, *document_id.split("/")))
    try:
        inside = os.path.commonpath([root_abs, candidate]) == root_abs
    except ValueError:
        inside = False
    if not inside:
        raise DocumentPathError("document_id 指向知识库目录之外")
    if candidate == root_abs:
        raise DocumentPathError("document_id 不能指向目录本身")
    return candidate


def path_exists(path: str) -> bool:
    return os.path.isfile(path)


def read_existing_sha256(path: str) -> str | None:
    """读出已存在文件的哈希；读不到返回 None（按需要写入处理）。"""
    try:
        with open(path, "rb") as handle:
            digest = hashlib.sha256()
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def allocate_document_id(root: str, filename: str, allowed_types) -> str:
    """为一次新建上传分配身份：优先用原文件名，占用时加 `__n` 后缀。

    同目录同名冲突不做静默覆盖：新建上传各自保留独立身份，
    覆盖必须由调用方显式指定（`replace=true` 或 PUT 具体 document_id）。
    """
    base = normalize_document_id(filename, allowed_types)
    if not path_exists(document_path(root, base)):
        return base

    stem, ext = os.path.splitext(base)
    for index in range(2, MAX_ALLOCATE_ATTEMPTS + 2):
        candidate = f"{stem}__{index}{ext}"
        if not path_exists(document_path(root, candidate)):
            return candidate
    raise DocumentPathError("同名文档过多，请改用显式 document_id 上传")


def _query_manifest(manifest_db: str, sql: str, params: tuple) -> list[dict]:
    """只读查询清单库；库/表缺失或读失败时返回空列表（不创建文件）。"""
    if not manifest_db or not os.path.isfile(manifest_db):
        return []
    try:
        uri = Path(manifest_db).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def lookup_active_documents(manifest_db: str, source_file: str) -> list[str]:
    """按 basename 查清单里仍在活动的 document_id（只读，不创建数据库）。

    用于让「重新上传同名文件」命中已有的逻辑文档，而不是每次生成新身份；
    清单不存在 / 表缺失 / 读失败都返回空列表（不影响新建上传）。
    """
    rows = _query_manifest(
        manifest_db,
        "SELECT document_id FROM kb_documents WHERE source_file = ? AND status = 'active'"
        " ORDER BY document_id",
        (source_file,),
    )
    return [row["document_id"] for row in rows]


def read_documents(manifest_db: str, status: str | None = None, limit: int = 2000) -> list[dict]:
    """只读列出清单文档（不创建数据库、不泄露绝对路径）。"""
    sql = (
        "SELECT document_id, source_file, status, size_bytes, last_change, last_seen_at"
        " FROM kb_documents"
    )
    params: tuple = ()
    if status:
        sql += " WHERE status = ?"
        params = (status,)
    sql += " ORDER BY document_id LIMIT ?"
    params += (int(limit),)
    return _query_manifest(manifest_db, sql, params)


def atomic_write(root: str, document_id: str, data: bytes) -> str:
    """同目录临时文件写完 + fsync，再原子替换目标文件。"""
    target = document_path(root, document_id)
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)

    descriptor, temp_path = tempfile.mkstemp(dir=parent, prefix=TEMP_PREFIX, suffix=TEMP_SUFFIX)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_path)
        raise
    return target


def remove_document(root: str, document_id: str) -> str:
    """删除受控目录内的文档文件；不做递归删除，不跟随目录外链接。"""
    target = document_path(root, document_id)
    if not os.path.isfile(target):
        raise FileNotFoundError(document_id)
    os.remove(target)
    return target
