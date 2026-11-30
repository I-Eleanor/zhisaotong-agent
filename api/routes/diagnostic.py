"""诊断接口（SSE 流式 + 多轮状态持久化）。

会话模型与 /api/chat 一致：
- user_id 未传时使用默认演示用户 1001；
- conversation_id 未传时服务端新建会话，SSE 首个 session 事件返回；
- conversation_id 归属其他用户时返回 403 安全错误；
- 同一会话的历史（此前的诊断提问与报告）作为本轮诊断的上下文，
  设备状态 / 日志数据仍由 MCP 工具实时查询（模拟设备数据）。

多轮状态（升级新增）：
- 每次执行前在 SQLite 中原子占用诊断（running，version+1），同一诊断并发恢复
  只有一个成功，其余返回 409 DIAGNOSIS_BUSY；
- 信息不足时产出 question 并落 waiting_user，携带 diagnosis_id + version；
- 恢复必须带 diagnosis_id + 正确 expected_version + answers，版本不符 409；
- client_message_id 是幂等键：重复提交返回首次结果，不重复执行；
  * 新建按 (user_id, client_message_id) 判定：首轮没有 conversation_id 时
    每次重试都会新建会话，按会话判定就会重复建诊断；判定在事务内完成，
    与用户级唯一索引同源；
  * 恢复按 (diagnosis_id, client_message_id) 判定，同键不同内容返回
    409 IDEMPOTENCY_KEY_CONFLICT，不把旧结果当成本次请求的答案；
- 恢复请求的归属以 SQLite 诊断记录为准，不依赖进程内存会话：服务重启后
  内存会话丢失也能续接同一条诊断（沿用原 conversation_id），且不抢占他人会话；
- SSE 消费端断开时不会停在 running：桥接层在 done 之前收到断开就调用收尾
  （RunFinalizer 一次性落库），按已产出内容判定结局——
  * 已转人工 → handed_off；
  * 已下发追问 → waiting_user（可带 answers 续接）；
  * 已下发报告 → completed（执行完成，仅投递中断）；
  * 其余 → failed + DIAGNOSIS_STREAM_ABORTED（中断，可重新发起）。
  迟到的执行线程再收尾时被忽略，不会覆盖已落库的中断终态；
  若执行线程超出租约仍无心跳，下一次恢复请求会按中断收尾并接管该诊断；
- 转人工时工单携带排查摘要；诊断置 handed_off。
"""
import inspect
import time

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from agent.diagnostic.handoff_summary import build_diagnosis_summary
from agent.diagnostic.outcomes import (
    OUTCOME_FAILED,
    STATUS_BY_OUTCOME,
    RunFinalizer,
    outcome_from_parts,
)
from agent.diagnostic.state_store import (
    STATUS_WAITING_USER,
    TERMINAL_STATUSES,
    DiagnosisBusyError,
    DiagnosisIdempotencyConflictError,
    DiagnosisIdempotentReplay,
    DiagnosisNotFoundError,
    DiagnosisStoreError,
    DiagnosisTerminalError,
    DiagnosisVersionConflictError,
    action_fingerprint,
    assert_same_create_request,
)
from agent.events import (
    EVENT_TYPE_DONE,
    EVENT_TYPE_EVIDENCE,
    EVENT_TYPE_HANDOFF_CREATED,
    EVENT_TYPE_QUESTION,
    EVENT_TYPE_REPORT,
    EVENT_TYPE_SESSION,
    make_event,
)
from agent.services.device_registry import normalize_user_id
from agent.services.session_store import ConversationAccessDeniedError
from api.container import AppContainer, get_app_container
from api.schemas import DiagnoseRequest, DiagnosisCancelRequest
from api.session_support import denied_response, resolve_session, restore_session
from api.streaming import sse_bridge
from utils import error_codes
from utils.logger_handler import logger, safe_exception_fields
from utils.request_context import get_request_id

router = APIRouter()

_SAFE_MESSAGES = {
    error_codes.DIAGNOSIS_NOT_FOUND: "诊断不存在或无权访问。",
    error_codes.DIAGNOSIS_BUSY: "该诊断正在执行中，请稍后重试。",
    error_codes.DIAGNOSIS_TERMINAL: "该诊断已结束，请发起新的诊断。",
    error_codes.DIAGNOSIS_VERSION_CONFLICT: "诊断状态已变化，请刷新后重试。",
    error_codes.IDEMPOTENCY_KEY_CONFLICT: "该请求标识已用于不同内容，请换用新的请求标识。",
}


def _diag_error(status_code: int, code: str, rid: str, **extra) -> JSONResponse:
    """诊断相关安全错误响应（不含内部异常细节）。"""
    body = {
        "error_code": code,
        "safe_message": _SAFE_MESSAGES.get(code, "请求无法完成。"),
        "request_id": rid,
    }
    body.update(extra)
    return JSONResponse(status_code=status_code, content=body)


def _public_record(record: dict) -> dict:
    """对外暴露的诊断快照：不含会话历史原文、原始工具响应与任何凭证。"""
    state = record.get("state") or {}
    return {
        "diagnosis_id": record.get("diagnosis_id"),
        "conversation_id": record.get("conversation_id"),
        "user_id": record.get("user_id"),
        "status": record.get("status"),
        "version": record.get("version"),
        "query": state.get("query", ""),
        "slots": state.get("slots") or {},
        "asked_questions": state.get("asked_questions") or [],
        "pending_question": state.get("pending_question"),
        "completed_steps": state.get("completed_steps") or [],
        "pending_action": state.get("pending_action"),
        "evidence": state.get("evidence") or [],
        "report": record.get("report") or "",
        # 执行结局（completed / waiting_user / handed_off / failed / interrupted / cancelled）
        # 与结构化报告大纲（事实 / 假设 / 缺口，含证据 ID 关联）
        "execution": state.get("execution") or "",
        "report_outline": state.get("report_outline") or {},
        "last_interrupt": state.get("last_interrupt"),
        "ticket_id": record.get("ticket_id"),
        "error_code": record.get("error_code") or "",
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
    }


def _status_for_outcome(outcome: str) -> str:
    """执行结局 → 对外状态（used by done 事件的 status 字段）。"""
    return STATUS_BY_OUTCOME.get(outcome, "failed")


def _session_event(conversation_id: str, user_id: str, diagnosis_id: str, status: str, version: int):
    return make_event(
        EVENT_TYPE_SESSION,
        agent="orchestrator",
        content="",
        conversation_id=conversation_id,
        user_id=user_id,
        diagnosis_id=diagnosis_id,
        status=status,
        version=version,
    )


def _replay_stream(record: dict):
    """不重复执行，直接把已持久化的状态按 SSE 事件重放（幂等/查询用）。"""
    state = record.get("state") or {}
    diagnosis_id = record.get("diagnosis_id")
    version = int(record.get("version") or 0)
    status = record.get("status") or ""

    def gen():
        yield _session_event(
            record.get("conversation_id", ""), record.get("user_id", ""),
            diagnosis_id, status, version,
        )
        question = state.get("pending_question")
        if question:
            yield make_event(
                EVENT_TYPE_QUESTION, agent="diagnostic",
                content=question.get("question", ""),
                diagnosis_id=diagnosis_id, version=version, status=STATUS_WAITING_USER,
                **question,
            )
        for ev in state.get("evidence") or []:
            if isinstance(ev, dict):
                yield make_event(EVENT_TYPE_EVIDENCE, agent="diagnostic", content="", **ev)
        report = record.get("report") or ""
        if report:
            yield make_event(EVENT_TYPE_REPORT, agent="diagnostic", content=report)
        yield make_event(
            EVENT_TYPE_DONE, agent="diagnostic",
            diagnosis_id=diagnosis_id, version=version, status=status,
        )

    return gen()


def _durable_state(
    sink: dict,
    query: str,
    history: list[dict],
    prior: dict | None,
    answers: list[dict],
    report: str,
) -> dict:
    """把图内最终状态转为可 JSON 持久化的结构（不含事件）。"""
    prior = prior or {}

    def dump(item):
        return item.model_dump() if hasattr(item, "model_dump") else item

    return {
        "query": query,
        "history": history[-20:],
        "slots": sink.get("slots") or prior.get("slots") or {},
        "answers": list(prior.get("answers") or []) + list(answers or []),
        "asked_questions": [dump(q) for q in (sink.get("asked_questions") or prior.get("asked_questions") or [])],
        "pending_question": sink.get("pending_question"),
        "pending_steps": [dump(s) for s in (sink.get("pending_steps") or [])],
        "completed_steps": [dump(c) for c in (sink.get("completed_steps") or [])],
        "iteration_count": int(sink.get("iteration_count") or 0),
        "evidence": [e for e in (sink.get("evidence") or []) if isinstance(e, dict)],
        "report": report,
        "report_outline": sink.get("report_outline") or {},
        "pending_action": sink.get("pending_action") or None,
        "last_interrupt": prior.get("last_interrupt"),
        "messages": prior.get("messages") or [],
    }


def _handoff_context(record: dict, started_version: int, client_message_id: str | None) -> dict:
    """把诊断状态整理为转人工工单可读摘要（已确认事实 / 缺口 / 引用）。

    摘要统一由 `build_diagnosis_summary` 从服务端快照生成：/api/handoff 建单时
    会用同一函数重新生成，不采信客户端提交的 evidence_summary。
    """
    summary = build_diagnosis_summary(record)
    return {
        "diagnosis_id": record.get("diagnosis_id"),
        "diagnosis_version": started_version,
        "report": record.get("report") or "",
        "evidence_summary": {
            "summary_source": summary["summary_source"],
            "confirmed_facts": summary["confirmed_facts"],
            "checks_done": summary["checks_done"],
            "evidence": summary["evidence"],
            "gaps": summary["gaps"],
            "assumptions": summary["assumptions"],
            "report_outline": summary["report_outline"],
            "pending_action": summary["pending_action"],
            "data_source": summary["data_source"],
        },
        "pending_question": summary["pending_question"],
        "references": summary["references"],
        "client_message_id": client_message_id,
    }


@router.post("/diagnose")
async def diagnose(request: DiagnoseRequest, container: AppContainer = Depends(get_app_container)):  # noqa: B008
    """诊断 Agent 流式输出排查过程 + 最终报告，支持追问恢复与幂等重试。

    返回 SSE 流，首个事件为 session（conversation_id / user_id / diagnosis_id /
    status / version），之后事件 type 含 plan / step / replan / question /
    evidence / report / done。
    """
    rid = get_request_id()
    user_id = normalize_user_id(request.user_id)
    query = (request.query or "").strip()
    try:
        store = container.diagnosis_store
    except DiagnosisStoreError:
        logger.error({"event": "diagnosis_store_unavailable", "request_id": rid})
        return _diag_error(503, error_codes.SERVICE_UNAVAILABLE, rid)

    # ---------------- 会话解析：归属优先，服务重启安全 ----------------
    if request.diagnosis_id:
        # 恢复请求以 SQLite 持久归属记录为准：重启后内存会话虽已丢失，也不能用
        # 「新建会话」产生的新 conversation_id 去校验诊断归属，否则必然 404。
        try:
            probe = store.get(request.diagnosis_id, user_id=user_id)
        except DiagnosisStoreError:
            logger.error({"event": "diagnosis_store_error", "request_id": rid})
            return _diag_error(503, error_codes.SERVICE_UNAVAILABLE, rid)
        if probe is None:
            return _diag_error(404, error_codes.DIAGNOSIS_NOT_FOUND, rid)
        bound_conversation = (probe.get("conversation_id") or "").strip()
        supplied = (request.conversation_id or "").strip()
        if supplied and supplied != bound_conversation:
            live = container.session_store.get(supplied)
            if live is not None:
                # 会话仍在内存中：他人会话一律 403；本用户的其他会话视为不属于该诊断
                if live.get("user_id") != user_id:
                    return denied_response(rid)
                return _diag_error(404, error_codes.DIAGNOSIS_NOT_FOUND, rid)
            # 内存中已无该会话（典型为服务重启）：继续按持久归属恢复
        try:
            session = restore_session(
                container, user_id, bound_conversation,
                messages=((probe.get("state") or {}).get("history") or []),
            )
        except ConversationAccessDeniedError:
            return denied_response(rid)
    else:
        try:
            if request.conversation_id:
                session = resolve_session(container, request.user_id, request.conversation_id)
            else:
                # 首轮无会话标识 + 幂等键：先按用户级幂等键判定，避免重试时
                # 「每次都新建会话」导致重复建诊断（对话/诊断两条路径共用同一语义）。
                if request.client_message_id:
                    try:
                        existing = store.get_by_user_create_idempotency(
                            user_id, request.client_message_id,
                        )
                    except DiagnosisStoreError:
                        logger.error({"event": "diagnosis_store_error", "request_id": rid})
                        return _diag_error(503, error_codes.SERVICE_UNAVAILABLE, rid)
                    if existing is not None:
                        try:
                            assert_same_create_request(existing, query)
                        except DiagnosisIdempotencyConflictError:
                            return _diag_error(409, error_codes.IDEMPOTENCY_KEY_CONFLICT, rid)
                        return sse_bridge(lambda: _replay_stream(existing), request_id=rid)
                session = resolve_session(container, request.user_id, None)
        except ConversationAccessDeniedError:
            return denied_response(rid)

    conversation_id = session["conversation_id"]
    user_id = session["user_id"]
    history = session["messages"]
    orchestrator = container.orchestrator
    answers = [a.model_dump() for a in (request.answers or [])]

    prior_record: dict | None = None
    prior_state: dict | None = None
    started_version = 0

    try:
        if request.diagnosis_id:
            record = store.get(request.diagnosis_id, user_id=user_id, conversation_id=conversation_id)
            if record is None:
                return _diag_error(404, error_codes.DIAGNOSIS_NOT_FOUND, rid)
            # begin_run 在事务内区分仍在执行与租约失联，并负责版本校验，
            # 不能在这里提前拒绝所有 running，否则过期执行永远无法恢复。
            if record["status"] in TERMINAL_STATUSES:
                # 同一幂等键的重复提交：重放首次结果，不再报终态错误
                if store.has_action(record["diagnosis_id"], request.client_message_id):
                    replay_record = record
                    return sse_bridge(lambda: _replay_stream(replay_record), request_id=rid)
                return _diag_error(409, error_codes.DIAGNOSIS_TERMINAL, rid, status=record["status"])
            if request.expected_version is not None and int(record["version"]) != request.expected_version:
                return _diag_error(
                    409, error_codes.DIAGNOSIS_VERSION_CONFLICT, rid,
                    current_version=record["version"], status=record["status"],
                )
            if record["status"] == STATUS_WAITING_USER and not answers:
                # 未带回答：只返回当前状态（等价于 GET），不重复执行
                replay_record = record
                return sse_bridge(lambda: _replay_stream(replay_record), request_id=rid)
            prior_record = record
            prior_state = record.get("state") or {}
            query = query or prior_state.get("query", "")
            record = store.begin_run(
                record["diagnosis_id"], user_id,
                expected_version=request.expected_version,
                client_message_id=request.client_message_id,
                action="resume",
                request_fingerprint=action_fingerprint(query, answers),
            )
            prior_state = record.get("state") or prior_state
        else:
            if not query:
                return _diag_error(422, "INVALID_REQUEST", rid)
            if request.client_message_id:
                # 与存储层同一作用域（user_id, client_message_id）：同键同内容重放，
                # 同键不同内容明确冲突，绝不把首次结果当成本次请求的答案。
                existing = store.get_by_user_create_idempotency(user_id, request.client_message_id)
                if existing is not None:
                    assert_same_create_request(existing, query)
                    replay_record = existing
                    return sse_bridge(lambda: _replay_stream(replay_record), request_id=rid)
            created, _ = store.create(
                user_id, conversation_id, query,
                client_message_id=request.client_message_id,
                history=history,
            )
            record = store.begin_run(
                created["diagnosis_id"], user_id,
                client_message_id=request.client_message_id,
                action="create",
            )
    except DiagnosisIdempotentReplay as e:
        # 异常变量在 except 块结束时会被删除；lambda 是延迟执行的，
        # 必须先绑定到普通局部变量，否则流启动时拿不到记录（NameError）。
        replay_record = e.record
        return sse_bridge(lambda: _replay_stream(replay_record), request_id=rid)
    except DiagnosisIdempotencyConflictError:
        return _diag_error(409, error_codes.IDEMPOTENCY_KEY_CONFLICT, rid)
    except DiagnosisBusyError:
        return _diag_error(409, error_codes.DIAGNOSIS_BUSY, rid)
    except DiagnosisTerminalError as e:
        return _diag_error(409, error_codes.DIAGNOSIS_TERMINAL, rid, status=e.status)
    except DiagnosisVersionConflictError as e:
        return _diag_error(
            409, error_codes.DIAGNOSIS_VERSION_CONFLICT, rid, current_version=e.current_version,
        )
    except DiagnosisNotFoundError:
        return _diag_error(404, error_codes.DIAGNOSIS_NOT_FOUND, rid)
    except DiagnosisStoreError:
        logger.error({"event": "diagnosis_store_error", "request_id": rid})
        return _diag_error(503, error_codes.SERVICE_UNAVAILABLE, rid)

    diagnosis_id = record["diagnosis_id"]
    started_version = int(record["version"])
    next_version = started_version + 1
    handoff_context = _handoff_context(
        prior_record or record, started_version, request.client_message_id,
    )
    # 工单归属口径与诊断一致：SSE 自动建单也写入 user_id，
    # 使幂等键作用域（用户 + 会话 + 键）两条建单路径保持相同。
    handoff_context["user_id"] = user_id
    user_text = query
    if answers:
        answer_text = "；".join(f"{a['slot']}={a['value']}" for a in answers)
        user_text = f"{query}（补充：{answer_text}）" if query else f"补充信息：{answer_text}"

    finalizer = RunFinalizer(store, diagnosis_id, started_version)
    # 执行过程上下文：生产线程写入；SSE 断开回调只读。
    # 收尾由 finalizer 的单次落库保证，先后到达的线程不会互相覆盖。
    ctx: dict = {
        "sink": {},
        "report_parts": [],
        "pending_question": None,
        "ticket_id": None,
        "question_asked": False,
        "report_emitted": False,
        "exception": False,
        "completed": False,
        "outcome": "",
        "heartbeat_at": 0.0,
    }
    HEARTBEAT_INTERVAL = 20.0

    def _build_durable(outcome: str) -> tuple[str, dict]:
        """把当前已收集的执行产物整理为可持久化状态（含执行结局）。"""
        report = "".join(ctx["report_parts"]).strip() or ctx["sink"].get("final_report") or ""
        durable = _durable_state(ctx["sink"], query, history, prior_state, answers, report)
        durable["execution"] = outcome
        if ctx["pending_question"]:
            durable["pending_question"] = ctx["pending_question"]
        return report, durable

    def _finalize(outcome: str) -> None:
        """收尾：单次落库 + 会话追加（只做一次）。"""
        if finalizer.finalized:
            return
        report, durable = _build_durable(outcome)
        try:
            _record, fresh = finalizer.finalize(
                outcome, state=durable, report=report, ticket_id=ctx["ticket_id"],
            )
        except Exception as e:  # 收尾失败不能拖垮请求
            logger.error({
                "event": "diagnosis_finalize_error",
                "diagnosis_id": diagnosis_id,
                **safe_exception_fields(e),
            })
            return
        if not fresh:
            return
        # 会话落库：本轮用户输入 + 助手追问/报告（供后续轮次上下文）
        try:
            container.session_store.append_message(conversation_id, "user", user_text)
            assistant_text = report or (ctx["pending_question"] or {}).get("question", "")
            if assistant_text:
                container.session_store.append_message(conversation_id, "assistant", assistant_text)
        except Exception as e:  # 会话存储不可用不应影响诊断结果
            logger.warning({
                "event": "diagnosis_session_append_failed",
                "diagnosis_id": diagnosis_id,
                **safe_exception_fields(e),
            })

    def _on_abort() -> None:
        """SSE 客户端在 done 之前离开：立即按「中断/已产出内容」收尾。"""
        if finalizer.finalized:
            return
        outcome = outcome_from_parts(
            ticket_id=ctx["ticket_id"],
            question_asked=ctx["question_asked"],
            report_emitted=ctx["report_emitted"],
            exception=ctx["exception"],
        )
        logger.info({
            "event": "diagnosis_stream_aborted",
            "diagnosis_id": diagnosis_id,
            "outcome": outcome,
            "report_length": len("".join(ctx["report_parts"])),
        })
        _finalize(outcome)

    def run():
        def gen():
            yield _session_event(conversation_id, user_id, diagnosis_id, "running", started_version)
            sink: dict = ctx["sink"]
            report_parts: list[str] = ctx["report_parts"]
            try:
                exec_kwargs = {
                    "mode": "diagnostic",
                    "conversation_id": conversation_id,
                    "diagnostic_state": prior_state,
                    "answers": answers,
                    "sink": sink,
                    "handoff_context": handoff_context,
                }
                # 兼容测试替身/旧版 Orchestrator：只传其签名声明支持的参数
                try:
                    params = inspect.signature(orchestrator.execute).parameters
                    accepts_var_kw = any(
                        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
                    )
                    if params and not accepts_var_kw:
                        exec_kwargs = {k: v for k, v in exec_kwargs.items() if k in params}
                except (TypeError, ValueError):
                    pass
                for event in orchestrator.execute(query or user_text, history, **exec_kwargs):
                    etype = event.get("type")
                    # 执行期间续租：防止正常的长任务被「超出租约」误判为中断
                    if time.monotonic() - ctx["heartbeat_at"] > HEARTBEAT_INTERVAL:
                        ctx["heartbeat_at"] = time.monotonic()
                        store.heartbeat(diagnosis_id, expected_version=started_version)
                    if etype == EVENT_TYPE_REPORT:
                        report_parts.append(event.get("content", "") or "")
                        ctx["report_emitted"] = True
                    elif etype == EVENT_TYPE_QUESTION:
                        pending_question = {
                            k: (event.get("data") or {}).get(k)
                            for k in ("question_id", "slots", "question", "options")
                        }
                        pending_question["question"] = pending_question.get("question") \
                            or event.get("content", "")
                        ctx["pending_question"] = pending_question
                        ctx["question_asked"] = True
                    elif etype == EVENT_TYPE_HANDOFF_CREATED:
                        ctx["ticket_id"] = (event.get("data") or {}).get("ticket_id")

                    if etype in (EVENT_TYPE_QUESTION, EVENT_TYPE_EVIDENCE, EVENT_TYPE_REPORT):
                        data = dict(event.get("data") or {})
                        data.update({"diagnosis_id": diagnosis_id, "version": next_version})
                        if etype == EVENT_TYPE_QUESTION:
                            data["status"] = STATUS_WAITING_USER
                        event = {**event, "data": data}

                    if etype == EVENT_TYPE_DONE:
                        outcome = outcome_from_parts(
                            ticket_id=ctx["ticket_id"],
                            question_asked=ctx["question_asked"],
                            report_emitted=bool(report_parts),
                            exception=False,
                        )
                        if not report_parts and not ctx["question_asked"] and not ctx["ticket_id"]:
                            outcome = OUTCOME_FAILED
                        ctx["outcome"] = outcome
                        ctx["completed"] = True
                        event = {
                            **event,
                            "data": {
                                **(event.get("data") or {}),
                                "diagnosis_id": diagnosis_id,
                                "version": next_version,
                                "status": _status_for_outcome(outcome),
                                "outcome": outcome,
                            },
                        }
                    yield event
            except Exception as e:
                ctx["exception"] = True
                logger.error({
                    "event": "diagnosis_route_error",
                    "diagnosis_id": diagnosis_id,
                    "request_id": rid,
                    **safe_exception_fields(e),
                })
                yield make_event(
                    "error", agent="diagnostic",
                    content="诊断流程执行失败，请稍后重试。",
                    error_code=error_codes.INTERNAL_ERROR,
                    request_id=rid,
                    diagnosis_id=diagnosis_id,
                    version=next_version,
                )
            finally:
                outcome = ctx["outcome"] if ctx["completed"] else outcome_from_parts(
                    ticket_id=ctx["ticket_id"],
                    question_asked=ctx["question_asked"],
                    report_emitted=bool(report_parts) and not ctx["exception"],
                    exception=ctx["exception"],
                )
                _finalize(outcome)

        return gen()

    return sse_bridge(run, request_id=rid, on_abort=_on_abort)


@router.get("/diagnose/{diagnosis_id}")
def get_diagnosis(
    diagnosis_id: str,
    user_id: str | None = None,
    container: AppContainer = Depends(get_app_container),  # noqa: B008
):
    """查询诊断当前实际状态（刷新 / SSE 断线 / 切换会话后恢复用）。

    归属不符与不存在统一 404，不泄露诊断是否存在。
    """
    record = container.diagnosis_store.get(diagnosis_id, user_id=normalize_user_id(user_id))
    if record is None:
        return _diag_error(404, error_codes.DIAGNOSIS_NOT_FOUND, get_request_id())
    return _public_record(record)


@router.post("/diagnose/{diagnosis_id}/cancel")
def cancel_diagnosis(
    diagnosis_id: str,
    request: DiagnosisCancelRequest | None = None,
    user_id: str | None = None,
    container: AppContainer = Depends(get_app_container),  # noqa: B008
):
    """取消诊断（幂等）。已结束返回 409，版本冲突返回 current_version。"""
    rid = get_request_id()
    body = request or DiagnosisCancelRequest()
    try:
        record = container.diagnosis_store.cancel(
            diagnosis_id, normalize_user_id(user_id), body.expected_version,
        )
    except DiagnosisNotFoundError:
        return _diag_error(404, error_codes.DIAGNOSIS_NOT_FOUND, rid)
    except DiagnosisTerminalError as e:
        return _diag_error(409, error_codes.DIAGNOSIS_TERMINAL, rid, status=e.status)
    except DiagnosisVersionConflictError as e:
        return _diag_error(
            409, error_codes.DIAGNOSIS_VERSION_CONFLICT, rid, current_version=e.current_version,
        )
    except DiagnosisStoreError:
        return _diag_error(503, error_codes.SERVICE_UNAVAILABLE, rid)
    return _public_record(record)
