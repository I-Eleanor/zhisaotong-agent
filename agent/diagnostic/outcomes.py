"""诊断执行结局（outcome）语义与最终状态落库器。

执行结局定义（与 SQLite status 分开，status 只表达状态机位置）：

    completed     正常执行完成，报告已产出          → completed
    waiting_user  信息不足暂停，可带 answers 续接   → waiting_user
    handed_off    已转人工（工单创建成功）          → handed_off
    cancelled     用户主动取消（由 cancel 接口写入） → cancelled
    failed        执行异常失败                     → failed / INTERNAL_ERROR
    interrupted   执行被中断（客户端断开/线程失联）  → failed / DIAGNOSIS_STREAM_ABORTED

「中断」和「取消」是两种不同语义：
- 中断（interrupted）：执行方失联，结果不完整，允许重新发起新的诊断；
- 取消（cancelled）：用户显式要求停止，属于终态，不做任何续接。

RunFinalizer 保证每条诊断的最终状态只被**第一次**收尾写入一次：
客户端断开时由 SSE 桥接层先收尾，迟到的执行线程再调用 finalize 时直接忽略，
不会用「completed」覆盖已经落库的「failed / STREAM_ABORTED」。
即使收尾与另一请求（如 cancel）撞车，也由 save() 的版本 CAS 拒绝覆盖，
被拒绝的一方只记录日志，不改写别人的终态。
"""
from __future__ import annotations

import threading

from agent.diagnostic.state_store import (
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_HANDED_OFF,
    STATUS_WAITING_USER,
    DiagnosisStore,
    DiagnosisStoreError,
    DiagnosisVersionConflictError,
)
from utils import error_codes
from utils.logger_handler import logger, safe_exception_fields

OUTCOME_COMPLETED = "completed"
OUTCOME_WAITING_USER = "waiting_user"
OUTCOME_HANDED_OFF = "handed_off"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_FAILED = "failed"
OUTCOME_INTERRUPTED = "interrupted"

# 执行结局 → 状态机状态（interrupted 与 failed 都是 failed，区别在 error_code）
STATUS_BY_OUTCOME: dict[str, str] = {
    OUTCOME_COMPLETED: STATUS_COMPLETED,
    OUTCOME_WAITING_USER: STATUS_WAITING_USER,
    OUTCOME_HANDED_OFF: STATUS_HANDED_OFF,
    OUTCOME_CANCELLED: STATUS_CANCELLED,
    OUTCOME_FAILED: STATUS_FAILED,
    OUTCOME_INTERRUPTED: STATUS_FAILED,
}

# 落库时默认错误码（已显式给出 error_code 时不覆盖）
ERROR_CODE_BY_OUTCOME: dict[str, str] = {
    OUTCOME_FAILED: error_codes.INTERNAL_ERROR,
    OUTCOME_INTERRUPTED: error_codes.DIAGNOSIS_STREAM_ABORTED,
}


class RunFinalizer:
    """单次执行的收尾器：线程安全地只落库一次。

    usage:
        fin = RunFinalizer(store, diagnosis_id, started_version)
        record, fresh = fin.finalize(OUTCOME_COMPLETED, state=durable, report=report)
    """

    def __init__(self, store: DiagnosisStore, diagnosis_id: str, expected_version: int):
        self._store = store
        self._diagnosis_id = diagnosis_id
        self._expected_version = int(expected_version)
        self._lock = threading.Lock()
        self._done = False
        self._record: dict | None = None
        self._outcome: str = ""

    @property
    def finalized(self) -> bool:
        return self._done

    @property
    def outcome(self) -> str:
        """首次收尾使用的结局；尚未收尾时为空串。"""
        return self._outcome

    def finalize(
        self,
        outcome: str,
        *,
        state: dict | None = None,
        report: str = "",
        error_code: str = "",
        ticket_id: str | None = None,
    ) -> tuple[dict | None, bool]:
        """收尾落库；返回 (record, fresh)。fresh=True 表示本次真正写入。

        之后的所有调用（迟到的执行线程、重复的断开回调）一律返回
        (已落库记录, False)，不覆盖已有终态。
        """
        status = STATUS_BY_OUTCOME.get(outcome)
        if status is None:
            raise DiagnosisStoreError(f"未知执行结局：{outcome}")
        code = error_code or ERROR_CODE_BY_OUTCOME.get(outcome, "")

        with self._lock:
            if self._done:
                return self._record, False
            # 先在锁内占位，避免两个收尾同时写库（真正写库在锁外，减少持锁时间）
            self._done = True
            self._outcome = outcome

        try:
            record = self._store.save(
                self._diagnosis_id,
                expected_version=self._expected_version,
                status=status,
                state=state,
                report=report,
                error_code=code,
                ticket_id=ticket_id,
            )
        except DiagnosisVersionConflictError as e:
            # 状态已被其他请求推进（典型为用户取消）：绝不覆盖，回读真实状态
            logger.warning({
                "event": "diagnosis_finalize_version_conflict",
                "diagnosis_id": self._diagnosis_id,
                "outcome": outcome,
                "current_version": e.current_version,
            })
            record = self._safe_get()
        except DiagnosisStoreError as e:
            logger.error({
                "event": "diagnosis_finalize_failed",
                "diagnosis_id": self._diagnosis_id,
                "outcome": outcome,
                **safe_exception_fields(e),
            })
            record = None

        with self._lock:
            self._record = record
        return record, True

    def _safe_get(self) -> dict | None:
        try:
            return self._store.get(self._diagnosis_id)
        except DiagnosisStoreError:
            return None


def outcome_from_parts(
    *,
    ticket_id: str | None,
    question_asked: bool,
    report_emitted: bool,
    exception: bool,
) -> str:
    """根据已产出内容推断结局（用于客户端断开等没有 done 事件的路径）。

    已产出的东西不因断开而作废：
    - 已创建工单 → handed_off；
    - 已下发追问 → waiting_user（用户可带 answers 续接）；
    - 执行异常 → failed（即使已产出部分报告，也不当作完成）；
    - 已下发报告 → completed（执行完成，只是投递被中断）；
    - 其余 → interrupted（执行中断，允许重新发起）。
    """
    if ticket_id:
        return OUTCOME_HANDED_OFF
    if question_asked:
        return OUTCOME_WAITING_USER
    if exception:
        return OUTCOME_FAILED
    if report_emitted:
        return OUTCOME_COMPLETED
    return OUTCOME_INTERRUPTED


__all__ = [
    "RunFinalizer",
    "outcome_from_parts",
    "OUTCOME_COMPLETED",
    "OUTCOME_WAITING_USER",
    "OUTCOME_HANDED_OFF",
    "OUTCOME_CANCELLED",
    "OUTCOME_FAILED",
    "OUTCOME_INTERRUPTED",
    "STATUS_BY_OUTCOME",
    "ERROR_CODE_BY_OUTCOME",
]
