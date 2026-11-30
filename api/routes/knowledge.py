"""知识库管理接口：上传 / 替换 / 删除 / 列表 / 同步状态 / 重建 / 带来源查询。

阶段 3 的统一口径：

- 上传、替换、删除只负责「源文件」这一步，成功后把同步作业放进进程内单写者队列，
  HTTP 立即返回「源文件已保存 / 索引同步已排队」，不宣称索引已生效；
- 队列、手动重建、可选的低频轮询最终都调用 `rag.kb_builder.build_generation`，
  共享同一把构建锁与 CAS 活动指针；扫描无变化时直接返回 no_changes，不新建代号；
- 删除后旧内容在**新代成功发布前**仍可被检索到，这是设计目标（无空窗），
  响应里明确写清楚；
- 构建失败不会吞掉错误：文件保存成功但同步失败时，`sync.status` 与作业状态如实返回。
"""
import os
import sqlite3
import threading
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from api.container import AppContainer, get_app_container
from api.schemas import (
    KnowledgeDeleteResponse,
    KnowledgeDocumentInfo,
    KnowledgeDocumentListResponse,
    KnowledgeRebuildResponse,
    KnowledgeSyncResponse,
    KnowledgeSyncTicket,
    KnowledgeUploadItem,
    KnowledgeUploadResponse,
)
from api.security import limiter
from rag.kb_documents import (
    DocumentPathError,
    allocate_document_id,
    atomic_write,
    document_path,
    lookup_active_documents,
    normalize_document_id,
    read_documents,
    read_existing_sha256,
    remove_document,
    sha256_bytes,
)
from rag.kb_generation import BuildBusyError, GenerationError, RetentionLimitError
from rag.kb_manifest import resolve_manifest_db_path
from rag.kb_sync import SyncUnavailableError
from utils.config_handler import chroma_conf
from utils.exceptions import AgentProjectError
from utils.logger_handler import log_safe_text, log_safe_value, logger, safe_exception_fields
from utils.path_tool import get_abs_path

router = APIRouter()

ALLOWED_EXTENSIONS = tuple(chroma_conf.get("allow_knowledge_file_type", ["txt", "pdf"]))
ALLOWED_MIME_TYPES = {"text/plain", "application/pdf"}
MAX_FILE_SIZE = 10 * 1024 * 1024
MAX_FILE_COUNT = 10
MAX_FILENAME_LENGTH = 255
MAX_TEXT_LENGTH = 5 * 1024 * 1024

SYNC_QUEUED_MESSAGE = "源文件已保存，索引同步已排队"
DELETE_QUEUED_MESSAGE = "源文件已删除，索引同步已排队"
SYNC_UNAVAILABLE_MESSAGE = "源文件已保存，但同步队列暂不可用"
DELETE_PENDING_NOTE = "源文件已删除；新索引发布前，旧内容仍可能被检索到"

UploadAction = Literal["created", "replaced", "unchanged", "duplicate_name"]


def _data_dir() -> str:
    return get_abs_path(chroma_conf["data_path"])


def _validate_upload_file(f: UploadFile) -> str | None:
    if not f.filename:
        return "文件名不能为空"
    if len(f.filename) > MAX_FILENAME_LENGTH:
        return f"文件名过长（最大 {MAX_FILENAME_LENGTH} 字符）"
    ext = os.path.splitext(f.filename)[1].lstrip(".").lower()
    if ext not in ALLOWED_EXTENSIONS:
        return f"不支持的文件类型: .{ext}"
    if f.content_type and f.content_type not in ALLOWED_MIME_TYPES and not f.content_type.startswith("text/"):
        return f"不支持的 MIME 类型: {f.content_type}"
    basename = os.path.basename(f.filename)
    # Reject both separators explicitly so validation is consistent across
    # Windows and POSIX runners; os.path.basename only handles the host OS.
    if basename != f.filename or "/" in f.filename or "\\" in f.filename:
        return "文件名包含非法路径字符"
    return None


async def _read_upload(f: UploadFile) -> tuple[bytes, str]:
    """校验并读出内容；返回 (内容, 错误信息)，失败时内容为空。"""
    err = _validate_upload_file(f)
    if err:
        return b"", err
    content = await f.read()
    if len(content) == 0:
        return b"", f"{f.filename}: 空文件"
    if len(content) > MAX_FILE_SIZE:
        return b"", f"{f.filename}: 文件过大（最大 {MAX_FILE_SIZE // 1024 // 1024}MB）"
    if f.filename and f.filename.endswith(".txt") and len(content) > MAX_TEXT_LENGTH:
        return b"", f"{f.filename}: 文本内容过长"
    return content, ""


_upload_identity_lock = threading.Lock()


def _plan_upload(data_dir: str, filename: str, content: bytes,
                 requested_id: str | None, replace: bool) -> tuple[str, str, UploadAction, bool]:
    # 单应用进程中，分配身份和写入须在同一临界区，避免并发另存互相覆盖。
    with _upload_identity_lock:
        return _write_planned_upload(data_dir, filename, content, requested_id, replace)


def _write_planned_upload(data_dir: str, filename: str, content: bytes,
                          requested_id: str | None, replace: bool) -> tuple[str, str, UploadAction, bool]:
    """决定落盘身份与动作：返回 (document_id, source_file, action, written)。

    规则：
    - 显式 document_id：已存在必须 `replace=true`；不存在则按该身份新建；
    - 未指定身份：优先复用清单里同名（basename）且唯一的逻辑文档；
      同名但内容不同、或存在多个同名文档 → 新建独立身份（`__n` 后缀）并标记
      `duplicate_name`，绝不静默覆盖；
    - 内容与现有文件一致 → `unchanged`，不重写、不触发同步。
    """
    source_name = normalize_document_id(filename, ALLOWED_EXTENSIONS)
    duplicate = False

    if requested_id:
        document_id = normalize_document_id(requested_id, ALLOWED_EXTENSIONS)
        target = document_path(data_dir, document_id)
        exists = os.path.isfile(target)
        if exists and not replace:
            raise DocumentPathError("文档已存在；覆盖请显式 replace=true 或 PUT 该 document_id")
        source_file = document_id.rsplit("/", 1)[-1]
    else:
        source_file = source_name
        matches = lookup_active_documents(resolve_manifest_db_path(), source_file)
        if len(matches) == 1:
            document_id = matches[0]
            target = document_path(data_dir, document_id)
            exists = os.path.isfile(target)
        else:
            # 清单可能尚未初始化或被重置：仍然先看根目录下同名文件，
            # 避免「同内容重传」被误判成新增
            candidate = document_path(data_dir, source_name)
            if os.path.isfile(candidate):
                document_id = source_name
                target = candidate
                exists = True
            else:
                document_id = allocate_document_id(data_dir, source_name, ALLOWED_EXTENSIONS)
                target = document_path(data_dir, document_id)
                exists = False
            duplicate = len(matches) > 1

        if exists and not replace:
            if read_existing_sha256(target) == sha256_bytes(content):
                return document_id, document_id.rsplit("/", 1)[-1], "unchanged", False
            # 同名不同内容：新建独立身份，覆盖必须显式声明
            document_id = allocate_document_id(data_dir, source_name, ALLOWED_EXTENSIONS)
            exists = False
            duplicate = True

    action: UploadAction = (
        "replaced" if exists else ("duplicate_name" if duplicate else "created")
    )
    source_file = document_id.rsplit("/", 1)[-1]
    atomic_write(data_dir, document_id, content)
    logger.info({
        "event": "file_uploaded",
        "original_name": log_safe_text(filename),
        "stored_name": log_safe_text(document_id),
        "size": len(content),
        "action": action,
    })
    return document_id, source_file, action, True


def _enqueue_sync(container: AppContainer, trigger: str,
                  queued_message: str = SYNC_QUEUED_MESSAGE) -> KnowledgeSyncTicket:
    """把同步作业放进单写者队列；失败如实返回 unavailable，不假装已排队。"""
    try:
        job = container.kb_sync.request_sync(trigger)
    except SyncUnavailableError:
        logger.warning({"event": "kb_sync_enqueue_rejected", "trigger": trigger})
        return KnowledgeSyncTicket(status="unavailable", message=SYNC_UNAVAILABLE_MESSAGE)
    except Exception as e:  # noqa: BLE001 - 排队失败不能影响「源文件已保存」这一事实
        logger.warning({
            "event": "kb_sync_enqueue_failed",
            "trigger": trigger,
            **safe_exception_fields(e),
        })
        return KnowledgeSyncTicket(status="unavailable", message=SYNC_UNAVAILABLE_MESSAGE)

    status = "coalesced" if job.get("coalesced") else "queued"
    return KnowledgeSyncTicket(status=status, job_id=job.get("job_id"), message=queued_message)


@router.post("/knowledge/upload", response_model=KnowledgeUploadResponse)
@limiter.limit("10/minute")
async def upload(
    request: Request,
    files: list[UploadFile] = File(...),  # noqa: B008
    document_id: str | None = Form(None),
    replace: bool = Form(False),
    container: AppContainer = Depends(get_app_container),  # noqa: B008
):
    """上传文档：先原子落盘，再把索引同步排入单写者队列。

    - `document_id`：显式文档身份（相对路径）。给了它就只能传一个文件；
    - `replace`：显式声明覆盖已有身份（默认不覆盖，同名不同内容会新建独立身份）；
    - 返回的 `sync.status` 只代表「排队/合并/不可用」，不代表索引已生效。
    """
    if len(files) > MAX_FILE_COUNT:
        raise HTTPException(status_code=400, detail=f"最多上传 {MAX_FILE_COUNT} 个文件")
    if document_id and len(files) > 1:
        raise HTTPException(status_code=400, detail="指定 document_id 时只能上传一个文件")

    data_dir = _data_dir()
    await run_in_threadpool(os.makedirs, data_dir, exist_ok=True)

    items: list[KnowledgeUploadItem] = []
    errors: list[str] = []
    written = 0

    for f in files:
        content, err = await _read_upload(f)
        if err:
            errors.append(err)
            continue
        try:
            doc_id, source_file, action, did_write = await run_in_threadpool(
                _plan_upload, data_dir, f.filename or "", content, document_id, replace
            )
        except DocumentPathError as e:
            errors.append(f"{f.filename}: {e}")
            continue
        except OSError as e:
            logger.warning({"event": "file_upload_write_failed", **safe_exception_fields(e)})
            errors.append(f"{f.filename}: 保存失败")
            continue

        written += 1 if did_write else 0
        items.append(KnowledgeUploadItem(
            document_id=doc_id,
            source_file=source_file,
            size=len(content),
            action=action,
        ))

    if errors:
        logger.warning({"event": "upload_errors", "errors": log_safe_value(errors)})

    sync = _enqueue_sync(container, "upload") if written else None
    if not errors:
        status = "saved"
    elif items:
        status = "partial"
    else:
        status = "failed"
    return KnowledgeUploadResponse(
        success=bool(items),
        file_count=len(items),
        status=status,
        items=items,
        errors=errors,
        sync=sync,
    )


@router.put("/knowledge/documents/{document_id:path}", response_model=KnowledgeUploadResponse)
@limiter.limit("10/minute")
async def replace_document(
    request: Request,
    document_id: str,
    files: list[UploadFile] = File(...),  # noqa: B008
    container: AppContainer = Depends(get_app_container),  # noqa: B008
):
    """替换指定文档身份的内容（显式覆盖）；必须已存在，否则 404。"""
    if len(files) != 1:
        raise HTTPException(status_code=400, detail="替换接口一次只能提交一个文件")

    data_dir = _data_dir()
    try:
        doc_id = normalize_document_id(document_id, ALLOWED_EXTENSIONS)
        target = document_path(data_dir, doc_id)
    except DocumentPathError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if not await run_in_threadpool(os.path.isfile, target):
        raise HTTPException(status_code=404, detail="文档不存在；新建请使用上传接口")

    f = files[0]
    content, err = await _read_upload(f)
    if err:
        raise HTTPException(status_code=400, detail=err)

    try:
        doc_id, source_file, action, did_write = await run_in_threadpool(
            _plan_upload, data_dir, f.filename or "", content, doc_id, True
        )
    except DocumentPathError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except OSError as e:
        logger.warning({"event": "file_replace_write_failed", **safe_exception_fields(e)})
        raise HTTPException(status_code=500, detail="保存失败") from e

    sync = _enqueue_sync(container, "upload") if did_write else None
    return KnowledgeUploadResponse(
        success=True,
        file_count=1,
        status="saved",
        items=[KnowledgeUploadItem(
            document_id=doc_id, source_file=source_file, size=len(content), action=action
        )],
        sync=sync,
    )


@router.delete("/knowledge/documents/{document_id:path}", response_model=KnowledgeDeleteResponse)
@limiter.limit("10/minute")
async def delete_document(
    request: Request,
    document_id: str,
    container: AppContainer = Depends(get_app_container),  # noqa: B008
):
    """删除源文件并排队同步。

    只做受控删除（单文件、必须在知识库目录内）；不会删目录、不做递归。
    新代发布前旧向量仍在服务，响应里明确说明这一点，不宣称「紧急撤回」。
    """
    data_dir = _data_dir()
    try:
        doc_id = normalize_document_id(document_id, ALLOWED_EXTENSIONS)
        await run_in_threadpool(remove_document, data_dir, doc_id)
    except DocumentPathError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail="文档不存在") from e
    except OSError as e:
        logger.warning({"event": "file_delete_failed", **safe_exception_fields(e)})
        raise HTTPException(status_code=500, detail="删除失败") from e

    logger.info({"event": "file_deleted", "document_id": log_safe_text(doc_id)})
    sync = _enqueue_sync(container, "delete", queued_message=DELETE_QUEUED_MESSAGE)
    return KnowledgeDeleteResponse(
        success=True,
        document_id=doc_id,
        removed=True,
        note=DELETE_PENDING_NOTE,
        sync=sync,
    )


def _list_documents(container: AppContainer) -> KnowledgeDocumentListResponse:
    rows = read_documents(resolve_manifest_db_path())
    documents = [
        KnowledgeDocumentInfo(
            document_id=row["document_id"],
            source_file=row["source_file"],
            status=row["status"],
            size_bytes=int(row.get("size_bytes") or 0),
            last_change=row.get("last_change") or "",
            last_seen_at=row.get("last_seen_at") or "",
        )
        for row in rows
    ]
    active = container.kb_sync.status().get("active") or {}
    return KnowledgeDocumentListResponse(
        documents=documents,
        total=len(documents),
        active_generation=active.get("generation"),
        indexed_document_count=active.get("document_count"),
    )


@router.get("/knowledge/documents", response_model=KnowledgeDocumentListResponse)
async def list_documents(container: AppContainer = Depends(get_app_container)):  # noqa: B008
    """列出清单中的文档身份（不含绝对路径），并给出活动索引代号。"""
    return await run_in_threadpool(_list_documents, container)


@router.get("/knowledge/status")
async def knowledge_status(container: AppContainer = Depends(get_app_container)):  # noqa: B008
    """同步队列 / 轮询 / 活动索引 / 清单的只读状态。"""
    return await run_in_threadpool(container.kb_sync.status)


@router.get("/knowledge/sync/jobs/{job_id}")
async def knowledge_job(job_id: str, container: AppContainer = Depends(get_app_container)):  # noqa: B008
    """查询单个同步作业（内存作业表；进程重启后历史作业不再保留）。"""
    job = container.kb_sync.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="作业不存在或已过期")
    return job


@router.post("/knowledge/sync", status_code=202, response_model=KnowledgeSyncResponse)
@limiter.limit("5/minute")
async def trigger_sync(
    request: Request,
    container: AppContainer = Depends(get_app_container),  # noqa: B008
):
    """手动触发一次异步同步（不阻塞等待结果）；结果见 /knowledge/sync/jobs/{job_id}。"""
    try:
        job = container.kb_sync.request_sync("manual")
    except SyncUnavailableError as e:
        raise HTTPException(status_code=503, detail="同步服务正在停止") from e
    except Exception as e:
        raise AgentProjectError("知识库同步排队失败", stage="knowledge_sync", original=e) from e
    status = "coalesced" if job.get("coalesced") else "queued"
    return KnowledgeSyncResponse(
        accepted=True,
        job_id=job.get("job_id"),
        status=status,
        message="同步已排队；完成状态见 /api/knowledge/sync/jobs/{job_id}",
    )


@router.post("/knowledge/rebuild", response_model=KnowledgeRebuildResponse)
@limiter.limit("5/minute")
async def rebuild(request: Request, container: AppContainer = Depends(get_app_container)):  # noqa: B008
    """手动重建：走与队列相同的构建入口（线程池执行，不阻塞事件循环）。

    - 扫描无变化 → 200 + `status=no_changes`（不新建代号、不重复 Embedding）；
    - 有变化 → 影子构建 + 校验 + CAS 发布，返回 build_id / 代号 / 变更计数；
    - 已有构建进行中 → 409（显式 BUSY，不排队）；失败 → 500，旧版继续服务。
    """
    return await run_in_threadpool(_rebuild, container)


def _rebuild(container: AppContainer) -> KnowledgeRebuildResponse:
    """资源首次初始化、构建及 SQLite 状态读取均在线程池内完成。"""
    try:
        return container.run_knowledge_rebuild(_rebuild_response)
    except (BuildBusyError, RetentionLimitError) as e:
        raise HTTPException(status_code=409, detail=e.safe_message) from e
    except AgentProjectError:
        raise
    except Exception as e:
        raise AgentProjectError("知识库重建失败", stage="knowledge_rebuild", original=e) from e


def _rebuild_response(vs, result) -> KnowledgeRebuildResponse:
    optional = _optional_fields(result)
    if result.status == "no_changes":
        return KnowledgeRebuildResponse(
            success=True,
            chunk_count=int(getattr(result, "chunk_count", 0) or 0),
            generation=result.generation,
            build_id=result.build_id,
            status=result.status,
            changed=False,
            last_success_at=_activated_at(vs, optional["active_generation"]),
            **optional,
        )
    if not result.published:
        raise GenerationError(
            f"knowledge rebuild not published: status={result.status} error={result.error}"
        )
    return KnowledgeRebuildResponse(
        success=True,
        chunk_count=vs.count(),
        generation=result.generation,
        build_id=result.build_id,
        status=result.status,
        changed=bool(getattr(result, "changed", True)),
        last_success_at=_activated_at(vs, optional["active_generation"]),
        **optional,
    )


def _optional_fields(result) -> dict:
    """重建结果的补充观测字段（缺失时给 None，兼容测试替身）。"""
    return {
        "document_count": getattr(result, "document_count", None),
        "reused_chunk_count": getattr(result, "reused_chunk_count", None),
        "embedded_chunk_count": getattr(result, "embedded_chunk_count", None),
        "source_generation": getattr(result, "scan_generation", None),
        "active_generation": getattr(result, "active_after", None),
        "counts": getattr(result, "counts", None),
        "phase": getattr(result, "phase", None),
    }


def _activated_at(vector_store, generation: int | None) -> str | None:
    if generation is None:
        return None
    try:
        record = vector_store.generation_store.get(generation) or {}
    except (sqlite3.Error, AttributeError):
        return None
    return record.get("activated_at")


class KnowledgeQueryRequest(BaseModel):
    query: str


@router.post("/knowledge/query")
async def query_with_sources(
    request: KnowledgeQueryRequest,
    container: AppContainer = Depends(get_app_container),  # noqa: B008
):
    """带来源的 RAG 查询，返回答案和结构化来源信息。

    业务异常交给全局 handler 统一转换；未知异常包装成 AgentProjectError 后抛出。
    """
    try:
        rag = container.rag_service
        result = rag.rag_with_sources(request.query)
        return result
    except AgentProjectError:
        raise
    except Exception as e:
        raise AgentProjectError("知识库查询失败", stage="knowledge_query", original=e) from e
