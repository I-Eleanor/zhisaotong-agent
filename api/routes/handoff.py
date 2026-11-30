"""人工转接工单接口。

用户侧：
- POST  /api/handoff
        创建工单（pending），生成随机 access_key；
        响应返回完整工单 + 明文 access_key（仅此一次，库中只存哈希）
        携带 diagnosis_id 时：先校验诊断归属（user_id / conversation_id /
        version），摘要由服务端诊断快照生成（不采信客户端 evidence_summary），
        建单后原子关联诊断；关联失败则回滚工单，不谎报「已转人工」
- GET   /api/handoff/{ticket_id}?access_key=xxx
        用户凭 access_key 查询自己的工单（常量时间哈希比较）；
        缺失 / 错误 / 工单不存在一律 404，不泄露存在性

conversation_id 仅用于会话关联展示，不再作为用户访问凭证。
user_id 是演示身份标识（客户端可自报，不构成认证），仅用于归属校验与
幂等作用域；真正的凭证仍然只有 access_key。

管理端（会话 Cookie 鉴权，需设置 ADMIN_TOKEN 环境变量；未配置时接口整体禁用 403）：
- POST  /api/admin/login                          登录，提交 ADMIN_TOKEN，成功下发 HttpOnly 会话 Cookie
- GET   /api/admin/handoffs?status=&limit=&offset=   分页列表
- GET   /api/admin/handoffs/{ticket_id}              详情
- POST  /api/admin/handoffs/{ticket_id}/reply        保存 human_reply 并更新状态

管理端鉴权一律校验服务端会话（Cookie admin_session），旧版请求头鉴权方式已弃用。
所有接口均不回显 access_key / access_key_hash。
"""
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from agent.diagnostic.handoff_summary import build_diagnosis_summary
from agent.diagnostic.state_store import (
    STATUS_CANCELLED,
    STATUS_HANDED_OFF,
    STATUS_RUNNING,
    DiagnosisBusyError,
    DiagnosisNotFoundError,
    DiagnosisStoreError,
    DiagnosisTerminalError,
    DiagnosisTicketConflictError,
    DiagnosisVersionConflictError,
)
from agent.services.device_registry import normalize_user_id
from api.admin_session import (
    SESSION_COOKIE_NAME,
    admin_enabled,
    admin_token_matches,
    session_store,
    session_ttl_seconds,
)
from api.handoff_store import VALID_STATUSES, HandoffStore, HandoffStoreError
from api.schemas import AdminLoginRequest, HandoffCreateRequest, HandoffReplyRequest
from utils import error_codes
from utils.logger_handler import log_safe_text, logger
from utils.request_context import get_request_id

router = APIRouter(tags=["handoff"])

# 管理端列表分页上限
HANDOFF_LIST_LIMIT_MAX = 100


def _get_store() -> HandoffStore | JSONResponse:
    """构造存储实例；环境变量未配置时返回统一的 503 响应。"""
    try:
        return HandoffStore()
    except HandoffStoreError as e:
        logger.warning({
            "event": "handoff_store_unavailable",
            "request_id": get_request_id(),
            "error_msg": log_safe_text(str(e)),
        })
        return JSONResponse(
            status_code=503,
            content={
                "error_code": error_codes.HANDOFF_DB_NOT_CONFIGURED,
                "safe_message": "工单服务未配置，请联系管理员。",
                "request_id": get_request_id(),
            },
        )


def _admin_guard(request: Request) -> JSONResponse | None:
    """管理接口鉴权：ADMIN_TOKEN 未配置 → 403 禁用；无/无效/过期会话 Cookie → 401。"""
    if not admin_enabled():
        logger.warning({
            "event": "handoff_admin_disabled",
            "request_id": get_request_id(),
        })
        return JSONResponse(
            status_code=403,
            content={
                "error_code": error_codes.HANDOFF_ADMIN_DISABLED,
                "safe_message": "管理接口未启用。",
                "request_id": get_request_id(),
            },
        )
    sid = request.cookies.get(SESSION_COOKIE_NAME, "")
    if not sid or not session_store.get(sid):
        logger.warning({"event": "handoff_admin_auth_failed", "request_id": get_request_id()})
        return JSONResponse(
            status_code=401,
            content={
                "error_code": error_codes.HANDOFF_ADMIN_REQUIRED,
                "safe_message": "需要有效的管理会话。",
                "request_id": get_request_id(),
            },
        )
    return None


def _not_found(rid: str) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content={
            "error_code": error_codes.HANDOFF_TICKET_NOT_FOUND,
            "safe_message": "工单不存在。",
            "request_id": rid,
        },
    )


def _store_error(e: HandoffStoreError) -> JSONResponse:
    logger.error({
        "event": "handoff_store_error",
        "request_id": get_request_id(),
        "error_msg": log_safe_text(str(e)),
    })
    return JSONResponse(
        status_code=500,
        content={
            "error_code": error_codes.INTERNAL_ERROR,
            "safe_message": "工单服务暂时异常，请稍后重试。",
            "request_id": get_request_id(),
        },
    )


def _validate_status(status: str | None) -> str | None:
    """查询参数 status 合法性校验；非法返回 None（由调用方转 422）。"""
    if status is None or status in VALID_STATUSES:
        return status
    return None


def _diag_error(
    status_code: int,
    error_code: str,
    safe_message: str,
    rid: str,
    **extra,
) -> JSONResponse:
    """诊断关联相关的统一安全错误响应（不含内部细节）。"""
    return JSONResponse(
        status_code=status_code,
        content={
            "error_code": error_code,
            "safe_message": safe_message,
            "request_id": rid,
            **extra,
        },
    )


def _load_diagnosis(request: Request, body: HandoffCreateRequest, user_id: str):
    """校验诊断归属，返回 (记录, 错误响应)。

    归属口径与 /api/diagnose 一致：diagnosis_id + user_id 必须匹配，
    传入的 conversation_id 若与持久记录不一致视为不属于该用户。
    所有不匹配统一 404 DIAGNOSIS_NOT_FOUND，不确认诊断是否存在。
    """
    rid = get_request_id()
    container = getattr(request.app.state, "container", None)
    if container is None:
        return None, _diag_error(
            503, error_codes.SERVICE_UNAVAILABLE, "服务暂时不可用，请稍后重试。", rid,
        )
    try:
        store = container.diagnosis_store
    except DiagnosisStoreError:
        logger.error({"event": "handoff_diagnosis_store_unavailable", "request_id": rid})
        return None, _diag_error(
            503, error_codes.SERVICE_UNAVAILABLE, "服务暂时不可用，请稍后重试。", rid,
        )
    try:
        record = store.get(body.diagnosis_id or "", user_id=user_id)
    except DiagnosisStoreError:
        logger.error({"event": "handoff_diagnosis_lookup_failed", "request_id": rid})
        return None, _diag_error(
            503, error_codes.SERVICE_UNAVAILABLE, "服务暂时不可用，请稍后重试。", rid,
        )
    if record is None:
        logger.warning({
            "event": "handoff_diagnosis_denied",
            "reason": "not_found_or_owner_mismatch",
            "request_id": rid,
        })
        return None, _diag_error(
            404, error_codes.DIAGNOSIS_NOT_FOUND, "诊断不存在或已失效。", rid,
        )
    supplied_cid = (body.conversation_id or "").strip()
    bound_cid = (record.get("conversation_id") or "").strip()
    if supplied_cid and supplied_cid != bound_cid:
        logger.warning({
            "event": "handoff_diagnosis_denied",
            "reason": "conversation_mismatch",
            "request_id": rid,
        })
        return None, _diag_error(
            404, error_codes.DIAGNOSIS_NOT_FOUND, "诊断不存在或已失效。", rid,
        )
    return record, None


def _replay_payload(ticket: dict, linked: bool) -> dict:
    """幂等重放响应：不携带 access_key（凭证只在下发那一次出现）。"""
    return {**ticket, "idempotent_replay": True, "diagnosis_linked": linked}


def _drop_ticket(store: HandoffStore, ticket: dict, rid: str, reason: str) -> None:
    """关联失败时回滚刚创建的工单，避免留下「已建单但没转人工」的半成品。"""
    ticket_id = ticket.get("ticket_id", "")
    try:
        store.delete(ticket_id)
        logger.warning({
            "event": "handoff_ticket_rolled_back",
            "ticket_id": ticket_id,
            "reason": reason,
            "request_id": rid,
        })
    except HandoffStoreError:
        logger.error({
            "event": "handoff_ticket_rollback_failed",
            "ticket_id": ticket_id,
            "reason": reason,
            "request_id": rid,
        })


@router.post("/admin/login")
def admin_login(body: AdminLoginRequest):
    """管理端登录。ADMIN_TOKEN 校验通过后建立服务端会话并下发 HttpOnly Cookie。

    ADMIN_TOKEN 未配置 → 403 禁用；令牌错误 → 401。响应不回显令牌。
    """
    rid = get_request_id()
    if not admin_enabled():
        logger.warning({
            "event": "handoff_admin_disabled",
            "request_id": rid,
        })
        return JSONResponse(
            status_code=403,
            content={
                "error_code": error_codes.HANDOFF_ADMIN_DISABLED,
                "safe_message": "管理接口未启用。",
                "request_id": rid,
            },
        )
    if not admin_token_matches(body.admin_token):
        logger.warning({"event": "handoff_admin_login_failed", "request_id": rid})
        return JSONResponse(
            status_code=401,
            content={
                "error_code": error_codes.HANDOFF_ADMIN_REQUIRED,
                "safe_message": "管理员令牌无效。",
                "request_id": rid,
            },
        )
    sid = session_store.create(session_ttl_seconds())
    ttl = session_ttl_seconds()
    logger.info({"event": "handoff_admin_login_success", "request_id": rid})
    response = JSONResponse(
        status_code=200,
        content={"success": True, "message": "登录成功", "request_id": rid},
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=sid,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=ttl,
        path="/",
    )
    return response


@router.post("/handoff")
def create_handoff(body: HandoffCreateRequest, request: Request):
    """用户提交人工转接工单。返回完整工单（status=pending）+ 明文 access_key。

    携带 diagnosis_id 时的强一致语义：
    1. 先做归属校验（user_id + conversation_id）与版本校验，不通过直接 404/409，
       不建单、不泄漏诊断内容；
    2. 排查摘要（已确认事实 / 已查项 / 缺口 / 引用）由服务端诊断快照生成，
       客户端 evidence_summary 不作为事实来源；
    3. 建单后原子关联诊断；关联失败则回滚工单并返回错误——
       绝不出现「响应已转人工、诊断却没关联」；
    4. 幂等作用域 (user_id, conversation_id, client_message_id)：重试返回已建工单，
       不重复建单、不重新下发 access_key。
    """
    rid = get_request_id()
    store = _get_store()
    if isinstance(store, JSONResponse):
        return store

    user_id = normalize_user_id(body.user_id)
    conversation_id = (body.conversation_id or "").strip() or None
    diagnosis: dict | None = None
    summary: dict | None = None

    if body.diagnosis_id:
        diagnosis, denial = _load_diagnosis(request, body, user_id)
        if denial is not None:
            return denial
        conversation_id = (diagnosis.get("conversation_id") or "").strip() or conversation_id

        # 幂等重试：同一作用域已建单则原样返回（不再下发凭证）。
        # 同键指向另一条诊断时明确冲突，不把旧工单当成本次转人工的结果。
        try:
            existing = store.find_idempotent_ticket(
                user_id, conversation_id or "", body.client_message_id or "",
                body.diagnosis_id,
            )
        except HandoffStoreError as e:
            return _store_error(e)
        if existing is not None:
            prior_diag = (existing.get("diagnosis_id") or "").strip()
            if prior_diag != body.diagnosis_id:
                # 同键命中的工单不是本诊断建的：不能当作本次转人工的重放结果
                logger.warning({
                    "event": "handoff_idempotency_conflict",
                    "ticket_id": existing.get("ticket_id", ""),
                    "request_id": rid,
                })
                return _diag_error(
                    409, error_codes.IDEMPOTENCY_KEY_CONFLICT,
                    "该幂等键已用于其他请求，请更换 client_message_id。", rid,
                )
            logger.info({
                "event": "handoff_idempotent_replay",
                "ticket_id": existing.get("ticket_id", ""),
                "diagnosis_id": body.diagnosis_id,
                "request_id": rid,
            })
            return JSONResponse(
                status_code=200,
                content=_replay_payload(
                    existing,
                    linked=(diagnosis.get("ticket_id") or "") == existing.get("ticket_id"),
                ),
            )

        # 诊断已转人工（典型为 SSE 自动建单）：返回已有工单，不重复建单
        bound_ticket = (diagnosis.get("ticket_id") or "").strip()
        if diagnosis.get("status") == STATUS_HANDED_OFF:
            if not bound_ticket:
                return _diag_error(
                    409, error_codes.DIAGNOSIS_TERMINAL,
                    "该诊断已转人工，请联系客服核对工单。", rid,
                    status=diagnosis.get("status"),
                )
            try:
                bound = store.get(bound_ticket)
            except HandoffStoreError as e:
                return _store_error(e)
            if bound is not None:
                logger.info({
                    "event": "handoff_diagnosis_already_linked",
                    "ticket_id": bound_ticket,
                    "diagnosis_id": body.diagnosis_id,
                    "request_id": rid,
                })
                return JSONResponse(
                    status_code=200,
                    content=_replay_payload(bound, linked=True),
                )
            return _diag_error(
                409, error_codes.DIAGNOSIS_TERMINAL,
                "该诊断已转人工，但原工单不存在，请联系客服。", rid,
                status=diagnosis.get("status"),
            )

        if diagnosis.get("status") == STATUS_RUNNING:
            return _diag_error(
                409, error_codes.DIAGNOSIS_BUSY,
                "诊断仍在进行中，请等待本轮结束再转人工。", rid,
                status=diagnosis.get("status"),
            )
        if diagnosis.get("status") == STATUS_CANCELLED:
            return _diag_error(
                409, error_codes.DIAGNOSIS_TERMINAL,
                "该诊断已取消，无法转人工。", rid,
                status=diagnosis.get("status"),
            )
        if body.diagnosis_version is not None and int(body.diagnosis_version) != int(
            diagnosis.get("version") or 0
        ):
            return _diag_error(
                409, error_codes.DIAGNOSIS_VERSION_CONFLICT,
                "诊断状态已更新，请刷新后再转人工。", rid,
                current_version=int(diagnosis.get("version") or 0),
                status=diagnosis.get("status"),
            )

        summary = build_diagnosis_summary(diagnosis)

    # 摘要来源：有诊断关联时一律用服务端快照；无诊断时才采用客户端上下文
    evidence_summary: Any = None
    pending_question: Any = None
    retrieval_sources: Any = None
    diagnostic_result: str = ""
    if summary is not None:
        if body.evidence_summary is not None:
            logger.info({
                "event": "handoff_client_evidence_ignored",
                "diagnosis_id": body.diagnosis_id or "",
                "client_evidence_keys": sorted(body.evidence_summary)[:20],
                "request_id": rid,
            })
        evidence_summary = summary
        pending_question = summary.get("pending_question")
        retrieval_sources = summary.get("references") or None
        diagnostic_result = (diagnosis.get("report") or "") if diagnosis else ""
    else:
        evidence_summary = body.evidence_summary
        pending_question = body.pending_question
        retrieval_sources = body.retrieval_sources
        diagnostic_result = body.diagnostic_result

    try:
        ticket, access_key = store.create(
            user_question=body.user_question.strip(),
            user_id=user_id,
            conversation_id=conversation_id,
            recent_conversations=body.recent_conversations,
            conversation_summary=body.conversation_summary,
            retrieval_sources=retrieval_sources,
            diagnostic_result=diagnostic_result,
            handoff_reason=body.handoff_reason,
            diagnosis_id=body.diagnosis_id,
            diagnosis_version=(
                int(diagnosis.get("version") or 0) if diagnosis else body.diagnosis_version
            ),
            evidence_summary=evidence_summary,
            pending_question=pending_question,
            client_message_id=body.client_message_id,
        )
    except HandoffStoreError as e:
        return _store_error(e)

    # ---------- 建单 + 诊断关联：失败即回滚，语义与响应保持一致 ----------
    linked = False
    if diagnosis is not None:
        try:
            attached = request.app.state.container.diagnosis_store.attach_ticket(
                body.diagnosis_id or "",
                user_id,
                ticket["ticket_id"],
                int(diagnosis.get("version") or 0),
            )
        except DiagnosisVersionConflictError as e:
            _drop_ticket(store, ticket, rid, "diagnosis_version_conflict")
            return _diag_error(
                409, error_codes.DIAGNOSIS_VERSION_CONFLICT,
                "诊断状态已更新，请刷新后再转人工。", rid,
                current_version=e.current_version,
            )
        except DiagnosisBusyError:
            _drop_ticket(store, ticket, rid, "diagnosis_busy")
            return _diag_error(
                409, error_codes.DIAGNOSIS_BUSY,
                "诊断仍在进行中，请等待本轮结束再转人工。", rid,
            )
        except DiagnosisTicketConflictError as e:
            _drop_ticket(store, ticket, rid, "diagnosis_ticket_conflict")
            logger.warning({
                "event": "handoff_diagnosis_ticket_conflict",
                "diagnosis_id": body.diagnosis_id or "",
                "existing_ticket_id": e.ticket_id,
                "request_id": rid,
            })
            return _diag_error(
                409, error_codes.DIAGNOSIS_TICKET_CONFLICT,
                "该诊断已关联其他工单，请勿重复转人工。", rid,
                ticket_id=e.ticket_id,
            )
        except DiagnosisTerminalError as e:
            _drop_ticket(store, ticket, rid, "diagnosis_terminal")
            return _diag_error(
                409, error_codes.DIAGNOSIS_TERMINAL,
                "该诊断已结束，无法转人工。", rid, status=e.status,
            )
        except DiagnosisNotFoundError:
            _drop_ticket(store, ticket, rid, "diagnosis_not_found")
            return _diag_error(
                404, error_codes.DIAGNOSIS_NOT_FOUND, "诊断不存在或已失效。", rid,
            )
        except DiagnosisStoreError:
            _drop_ticket(store, ticket, rid, "diagnosis_store_error")
            logger.error({
                "event": "handoff_diagnosis_link_failed",
                "ticket_id": ticket["ticket_id"],
                "diagnosis_id": body.diagnosis_id or "",
                "request_id": rid,
            })
            return _diag_error(
                503, error_codes.SERVICE_UNAVAILABLE, "服务暂时不可用，请稍后重试。", rid,
            )
        linked = True
        if (attached.get("ticket_id") or "") != ticket["ticket_id"]:
            # 理论上不可达：attach_ticket 成功必然写回 ticket_id
            _drop_ticket(store, ticket, rid, "diagnosis_link_mismatch")
            logger.error({
                "event": "handoff_diagnosis_link_mismatch",
                "diagnosis_id": body.diagnosis_id or "",
                "request_id": rid,
            })
            return _diag_error(
                503, error_codes.SERVICE_UNAVAILABLE, "服务暂时不可用，请稍后重试。", rid,
            )

    logger.info({
        "event": "handoff_ticket_created",
        "ticket_id": ticket["ticket_id"],
        "conversation_id": ticket["conversation_id"],
        "diagnosis_id": body.diagnosis_id or "",
        "diagnosis_linked": linked,
        "request_id": rid,
    })
    # 明文 access_key 仅在创建响应中出现一次；后续任何接口不再返回
    payload = {**ticket, "diagnosis_linked": linked}
    if access_key:
        payload["access_key"] = access_key
        return JSONResponse(status_code=201, content=payload)
    payload["idempotent_replay"] = True
    return JSONResponse(status_code=200, content=payload)


@router.get("/handoff/{ticket_id}")
def get_handoff(ticket_id: str, access_key: str | None = Query(default=None)):
    """用户凭 access_key 查询工单；缺失 / 错误 / 不存在统一 404。"""
    rid = get_request_id()
    store = _get_store()
    if isinstance(store, JSONResponse):
        return store
    try:
        ticket = store.get_by_access_key(ticket_id, access_key or "")
    except HandoffStoreError as e:
        return _store_error(e)
    if ticket is None:
        # 三种失败同响应：缺失凭证 / 错误凭证 / 工单不存在，不泄露存在性
        logger.warning({
            "event": "handoff_user_get_rejected",
            "ticket_id": ticket_id,
            "has_access_key": bool(access_key),
            "request_id": rid,
        })
        return _not_found(rid)
    return ticket


@router.get("/admin/handoffs")
def list_handoffs(
    request: Request,
    status: str | None = None,
    limit: int = Query(default=20, ge=1),
    offset: int = Query(default=0, ge=0),
):
    """管理端分页查询工单，可按状态过滤，created_at 倒序。"""
    guard = _admin_guard(request)
    if guard is not None:
        return guard
    if limit > HANDOFF_LIST_LIMIT_MAX:
        limit = HANDOFF_LIST_LIMIT_MAX
    store = _get_store()
    if isinstance(store, JSONResponse):
        return store
    if status is not None and _validate_status(status) is None:
        return JSONResponse(
            status_code=422,
            content={"detail": f"status 必须是 {'/'.join(sorted(VALID_STATUSES))} 之一"},
        )
    try:
        total, items = store.list_tickets(status=status, limit=limit, offset=offset)
    except HandoffStoreError as e:
        return _store_error(e)
    return {"total": total, "limit": limit, "offset": offset, "items": items}


@router.get("/admin/handoffs/{ticket_id}")
def admin_get_handoff(request: Request, ticket_id: str):
    """管理端查询单个工单详情。"""
    guard = _admin_guard(request)
    if guard is not None:
        return guard
    rid = get_request_id()
    store = _get_store()
    if isinstance(store, JSONResponse):
        return store
    try:
        ticket = store.get(ticket_id)
    except HandoffStoreError as e:
        return _store_error(e)
    if ticket is None:
        return _not_found(rid)
    return ticket


@router.post("/admin/handoffs/{ticket_id}/reply")
def reply_handoff(request: Request, ticket_id: str, body: HandoffReplyRequest):
    """管理端回复工单：保存 human_reply 并更新状态（缺省置为 resolved）。"""
    guard = _admin_guard(request)
    if guard is not None:
        return guard
    rid = get_request_id()
    store = _get_store()
    if isinstance(store, JSONResponse):
        return store
    try:
        ticket = store.reply(
            ticket_id,
            human_reply=body.human_reply.strip(),
            status=body.status or "resolved",
        )
    except HandoffStoreError as e:
        return _store_error(e)
    if ticket is None:
        return _not_found(rid)
    logger.info({
        "event": "handoff_ticket_replied",
        "ticket_id": ticket_id,
        "status": ticket.get("status"),
        "request_id": rid,
    })
    return ticket
