"""知识库同步队列：上传 / 删除 / 手动重建 / 低频轮询的统一入口（单进程单写者）。

设计不变量：

1. **一个构建入口**：所有触发最终都调用 `rag.kb_builder.build_generation`，
   因此共享同一把构建锁与同一个 CAS 活动指针；并发触发得到 BUSY 或合并，
   不会双写活动指针。
2. **有界队列**：只有一个「待执行位」。排队期间的新请求合并进同一个作业
   （`coalesced` 计数），不会无限堆积；执行期间的新请求会留下一个后续作业，
   保证最终状态对齐最新一次成功扫描。
3. **无变化不新建代**：`build_generation` 扫描后若确认无增删改且活动代可复用，
   直接返回 `no_changes`，不新建代号、不重复 Embedding。
4. **不阻塞事件循环**：作业在独立工作线程里跑；HTTP 上传/删除只做「源文件已保存
   + 同步已排队」，不宣称索引已生效。手动重建在 FastAPI 线程池里同步执行。
5. **轮询默认关闭**：`kb_sync.poll.enabled=false`；开启后由 lifespan 启动一个
   低频线程，按「目录签名 → 稳定窗口 → 入队」的顺序触发，不会每个请求新建线程。
   关闭进程时 `stop()` 取消待执行作业并协商取消在途构建；等待有明确超时。
   超时后底层资源保留到工作线程 finally 收尾，已发布结果仍如实报告成功。
6. **单机单应用进程**：SQLite 状态 + 进程内队列；多 worker / 多副本不在支持范围，
   跨进程并发构建会得到 BUSY。

明确不做：Redis/Celery/Kafka/外部定时任务/文件系统监听（inotify）/
多副本高可用；也不在轮询里做独立的「预扫描」，避免影响构建自己的增删改判定。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from rag.kb_builder import (
    BUILD_STATUS_NO_CHANGES,
    BUILD_STATUS_PUBLISHED,
    build_generation,
)
from rag.kb_generation import (
    BuildBusyError,
    GenerationStore,
    RetentionLimitError,
    resolve_generation_db_path,
)
from utils.config_handler import chroma_conf
from utils.logger_handler import log_safe_text, logger, safe_exception_fields
from utils.path_tool import get_abs_path

JOB_QUEUED = "queued"
JOB_RUNNING = "running"
JOB_SUCCEEDED = "succeeded"
JOB_NO_CHANGES = "no_changes"
JOB_FAILED = "failed"

TERMINAL_STATUSES = {JOB_SUCCEEDED, JOB_NO_CHANGES, JOB_FAILED}

QUEUE_CAPACITY = 1  # 一个待执行位；其余请求合并，不无界堆积
SIGNATURE_FILENAME = "kb_sync_state.json"


class SyncUnavailableError(RuntimeError):
    """同步服务正在停止或不可用（调用方返回「未排队」，不要伪装成已排队）。"""


class BuildCancellation(threading.Event):
    """取消与发布共用 publication_lock；已进入 CAS 的发布先完成，再确认停止。"""

    def __init__(self):
        super().__init__()
        self.publication_lock = threading.RLock()
        self._request_lock = threading.Lock()
        self._requested = False

    def set(self) -> None:
        with self.publication_lock:
            super().set()

    def request(self) -> None:
        """发布临界区被占用时异步协调 set，停止调用方不等待提交锁。"""
        with self._request_lock:
            if self._requested:
                return
            self._requested = True
        if self.publication_lock.acquire(blocking=False):
            try:
                self.set()
            finally:
                self.publication_lock.release()
        else:
            threading.Thread(target=self.set, name="kb-sync-cancel", daemon=True).start()


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _as_float(value, default: float, minimum: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(number) or number < minimum:
        return default
    return number


def _as_int(value, default: int, minimum: int = 0) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if number >= minimum else default


def _as_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


@dataclass(frozen=True)
class SyncConfig:
    debounce_seconds: float = 0.2
    job_history_size: int = 50
    manual_timeout_seconds: float = 300.0
    shutdown_timeout_seconds: float = 15.0
    retry_budget: int = 2
    retry_backoff_seconds: float = 0.2
    poll_enabled: bool = False
    poll_interval_seconds: float = 60.0
    poll_settle_seconds: float = 3.0
    poll_max_interval_seconds: float = 600.0
    poll_max_failures: int = 5
    poll_max_files: int = 2000


def load_sync_config(settings: dict | None = None) -> SyncConfig:
    """从 `chroma.yml` 的 `kb_sync` 段读配置；非法值退回默认（不阻断启动）。"""
    raw = dict((settings or {}).get("kb_sync") or {})
    poll = raw.get("poll")
    poll = dict(poll) if isinstance(poll, dict) else {}
    defaults = SyncConfig()
    return SyncConfig(
        debounce_seconds=_as_float(raw.get("debounce_seconds"), defaults.debounce_seconds, 0.0),
        job_history_size=_as_int(raw.get("job_history_size"), defaults.job_history_size, 1),
        manual_timeout_seconds=_as_float(
            raw.get("manual_timeout_seconds"), defaults.manual_timeout_seconds, 1.0
        ),
        shutdown_timeout_seconds=_as_float(
            raw.get("shutdown_timeout_seconds"), defaults.shutdown_timeout_seconds, 0.0
        ),
        retry_budget=_as_int(raw.get("retry_budget"), defaults.retry_budget, 0),
        retry_backoff_seconds=_as_float(
            raw.get("retry_backoff_seconds"), defaults.retry_backoff_seconds, 0.0
        ),
        poll_enabled=_as_bool(poll.get("enabled"), defaults.poll_enabled),
        poll_interval_seconds=_as_float(
            poll.get("interval_seconds"), defaults.poll_interval_seconds, 5.0
        ),
        poll_settle_seconds=_as_float(
            poll.get("settle_seconds"), defaults.poll_settle_seconds, 0.0
        ),
        poll_max_interval_seconds=_as_float(
            poll.get("max_interval_seconds"), defaults.poll_max_interval_seconds, 5.0
        ),
        poll_max_failures=_as_int(
            poll.get("max_consecutive_failures"), defaults.poll_max_failures, 1
        ),
        poll_max_files=_as_int(poll.get("max_files"), defaults.poll_max_files, 1),
    )


def directory_signature(root: str, allowed_types, max_files: int = 2000) -> str | None:
    """源目录的轻量签名（相对路径 + 大小 + mtime），不读文件内容。

    返回 None 表示「无法判定」（目录不存在 / 读取失败 / 文件数超过上限）：
    此时轮询跳过本轮，不触发构建，也不会误判为「全部删除」。
    """
    if not root or not os.path.isdir(root):
        return None
    allowed = {str(t).lower() for t in (allowed_types or ())}
    parts: list[str] = []
    walk_failed = False

    def on_walk_error(_error: OSError) -> None:
        nonlocal walk_failed
        walk_failed = True

    for dirpath, dirnames, filenames in os.walk(root, onerror=on_walk_error):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            ext = os.path.splitext(name)[1].lstrip(".").lower()
            if allowed and ext not in allowed:
                continue
            full = os.path.join(dirpath, name)
            try:
                stat = os.stat(full)
            except OSError:
                return None
            rel = os.path.relpath(full, root).replace("\\", "/")
            parts.append(f"{rel}|{stat.st_size}|{stat.st_mtime_ns}")
            if len(parts) > max_files:
                return None
    if walk_failed:
        return None
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


@dataclass
class SyncJob:
    job_id: str
    trigger: str
    status: str = JOB_QUEUED
    phase: str = "queued"
    created_at: str = ""
    started_at: str = ""
    finished_at: str = ""
    ready_at: float = 0.0
    build_id: str = ""
    generation: int | None = None
    scan_generation: int | None = None
    active_before: int | None = None
    active_after: int | None = None
    counts: dict = field(default_factory=dict)
    document_count: int = 0
    chunk_count: int = 0
    coalesced: int = 0
    triggers: list = field(default_factory=list)
    error: str = ""
    note: str = ""
    source_signature: str | None = field(default=None, repr=False)
    requested_signature: str | None = field(default=None, repr=False)
    done: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "trigger": self.trigger,
            "triggers": list(self.triggers or [self.trigger]),
            "status": self.status,
            "phase": self.phase,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "build_id": self.build_id,
            "generation": self.generation,
            "scan_generation": self.scan_generation,
            "active_before": self.active_before,
            "active_after": self.active_after,
            "counts": dict(self.counts or {}),
            "document_count": self.document_count,
            "chunk_count": self.chunk_count,
            "coalesced": self.coalesced,
            "error": self.error,
            "note": self.note,
        }


def _job_summary(job: SyncJob | None) -> dict | None:
    return job.to_dict() if job is not None else None


class KbSyncService:
    """单写者同步队列 + 可选低频轮询（FastAPI lifespan 持有）。"""

    def __init__(self, vector_store_provider, settings: dict | None = None):
        self._vs_provider = vector_store_provider
        self.settings = dict(settings or chroma_conf)
        self.conf = load_sync_config(self.settings)
        self.data_dir = self._resolve_dir(str(self.settings.get("data_path") or "data"))
        self.allowed_types = tuple(self.settings.get("allow_knowledge_file_type") or ("txt", "pdf"))
        self._state_path = self._resolve_state_path()

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._pending: SyncJob | None = None
        self._running: SyncJob | None = None
        self._finished: deque[SyncJob] = deque(maxlen=self.conf.job_history_size)
        self._stopping = False
        self._worker: threading.Thread | None = None
        self._poller: threading.Thread | None = None
        self._poll_stop = threading.Event()
        self._cancel_event = BuildCancellation()
        self._worker_exited = threading.Event()
        self._worker_exited.set()
        self._stop_callbacks: list = []

        self._last_signature: str | None = None
        self._signature_loaded = False
        self._observed_signature: str | None = None
        self._retry_needed = False
        self._poll_retry_at = 0.0
        self._settle_since: float | None = None
        self._poll_failures = 0
        self._poll_paused = False
        self._poll_last_check = ""
        self._poll_last_change = ""
        self._poller_error = ""

    # ------------------------------------------------------------ 路径与状态文件
    def _resolve_dir(self, value: str) -> str:
        return value if os.path.isabs(value) else get_abs_path(value)

    def _resolve_state_path(self) -> str | None:
        persist = str(self.settings.get("persist_directory") or "")
        if not persist:
            return None
        directory = self._resolve_dir(persist)
        return os.path.join(directory, SIGNATURE_FILENAME)

    def _load_signature(self) -> str | None:
        if not self._state_path or not os.path.isfile(self._state_path):
            return None
        try:
            with open(self._state_path, encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return None
        value = payload.get("signature") if isinstance(payload, dict) else None
        return value if isinstance(value, str) and value else None

    def _save_signature(self, signature: str | None) -> None:
        if not self._state_path or not signature:
            return
        try:
            directory = os.path.dirname(self._state_path)
            os.makedirs(directory, exist_ok=True)
            temp_path = f"{self._state_path}.{uuid.uuid4().hex[:6]}.tmp"
            with open(temp_path, "w", encoding="utf-8") as handle:
                json.dump({"signature": signature, "updated_at": _now_iso()}, handle)
            os.replace(temp_path, self._state_path)
        except OSError as e:
            logger.warning({"event": "kb_sync_state_write_failed", **safe_exception_fields(e)})

    # ------------------------------------------------------------ 队列
    def _debounce_for(self, trigger: str) -> float:
        return 0.0 if trigger in {"manual", "cli"} else self.conf.debounce_seconds

    def request_sync(self, trigger: str = "manual", note: str = "",
                     debounce: float | None = None, *,
                     source_signature: str | None = None) -> dict:
        """请求一次同步；返回作业快照（可能是合并后的已有作业）。

        :raises SyncUnavailableError: 服务正在停止，未排队
        """
        now = time.time()
        with self._cond:
            if self._stopping:
                raise SyncUnavailableError("sync service is stopping")
            if self._pending is not None:
                job = self._pending
                job.coalesced += 1
                if trigger not in job.triggers:
                    job.triggers.append(trigger)
                if note:
                    job.note = note
                if source_signature is not None:
                    job.requested_signature = source_signature
                self._cond.notify_all()
                logger.info({
                    "event": "kb_sync_job_coalesced",
                    "job_id": job.job_id,
                    "trigger": trigger,
                    "coalesced": job.coalesced,
                })
                return job.to_dict()

            wait = self._debounce_for(trigger) if debounce is None else max(0.0, debounce)
            job = SyncJob(
                job_id=uuid.uuid4().hex[:12],
                trigger=trigger,
                created_at=_now_iso(),
                ready_at=now + wait,
                triggers=[trigger],
                note=note,
                requested_signature=source_signature,
            )
            self._pending = job
            self._ensure_worker_locked()
            self._cond.notify_all()
            logger.info({"event": "kb_sync_job_queued", "job_id": job.job_id, "trigger": trigger})
            return job.to_dict()

    def _ensure_worker_locked(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker_exited.clear()
        self._worker = threading.Thread(target=self._worker_loop, name="kb-sync-worker", daemon=True)
        self._worker.start()

    def _worker_loop(self) -> None:
        try:
            self._run_jobs()
        finally:
            with self._cond:
                self._worker_exited.set()
                callbacks, self._stop_callbacks = self._stop_callbacks, []
                self._cond.notify_all()
            for callback in callbacks:
                try:
                    callback()
                except Exception as e:
                    logger.warning({"event": "kb_sync_stop_callback_failed",
                                    **safe_exception_fields(e)})

    def _run_jobs(self) -> None:
        while True:
            with self._cond:
                while True:
                    if self._stopping:
                        return
                    job = self._pending
                    if job is None:
                        self._cond.wait()
                        continue
                    remaining = job.ready_at - time.time()
                    if remaining > 0:
                        self._cond.wait(timeout=remaining)
                        continue
                    self._pending = None
                    self._running = job
                    job.status = JOB_RUNNING
                    job.phase = "starting"
                    job.started_at = _now_iso()
                    break
            try:
                self._execute(job)
            except Exception as e:  # noqa: BLE001 - 作业线程不得因单次异常退出
                job.status = JOB_FAILED
                job.phase = "failed"
                job.error = "unexpected_error"
                logger.error({
                    "event": "kb_sync_job_crashed",
                    "job_id": job.job_id,
                    **safe_exception_fields(e),
                })
            finally:
                self._finish(job)

    def _execute(self, job: SyncJob) -> None:
        job.build_id = uuid.uuid4().hex[:12]
        if self._cancel_event.is_set():
            self._cancel_job(job)
            return
        try:
            vector_store = self._vs_provider()
        except Exception as e:  # noqa: BLE001 - 模型/向量库不可用属于可预期失败
            self._fail(job, "resource_unavailable", e)
            return

        attempts = 0
        while True:
            if self._cancel_event.is_set():
                self._cancel_job(job)
                return
            if self.conf.poll_enabled:
                job.source_signature = directory_signature(
                    self.data_dir, self.allowed_types, self.conf.poll_max_files
                )
            try:
                result = build_generation(
                    vector_store,
                    build_id=job.build_id,
                    on_phase=lambda phase: self._set_phase(job, phase),
                    cancel_event=self._cancel_event,
                )
                break
            except BuildBusyError as e:
                attempts += 1
                if attempts > self.conf.retry_budget:
                    self._fail(job, "busy", e)
                    return
                if self._cancel_event.wait(self.conf.retry_backoff_seconds * attempts):
                    self._cancel_job(job)
                    return
            except RetentionLimitError as e:
                self._fail(job, "limit_reached", e)
                return
            except Exception as e:  # noqa: BLE001 - 构建内部失败已在结果里收敛，这里兜底
                self._fail(job, "build_error", e)
                return

        job.generation = result.generation
        job.scan_generation = result.scan_generation
        job.active_before = result.active_before
        job.active_after = result.active_after
        job.counts = dict(result.counts or {})
        job.document_count = result.document_count
        job.chunk_count = result.chunk_count

        if result.status == BUILD_STATUS_PUBLISHED and job.counts.get("read_failed", 0):
            # 沿用旧内容保证可查询，不代表最新源已同步；权限恢复后仍需补建。
            job.status = JOB_FAILED
            job.phase = "failed"
            job.error = "source_read_failed"
            job.note = "published_with_previous_content"
        elif result.status == BUILD_STATUS_PUBLISHED:
            job.status = JOB_SUCCEEDED
            job.phase = "done"
            job.note = "published"
        elif result.status == BUILD_STATUS_NO_CHANGES:
            job.status = JOB_NO_CHANGES
            job.phase = "done"
            job.note = "no_changes"
        elif result.status == "cancelled":
            self._cancel_job(job)
        else:
            # 失败细节只进服务端日志；对外只给错误代码，不带路径/异常原文
            job.status = JOB_FAILED
            job.phase = "failed"
            job.error = str(result.error or "not_published")[:80]
            logger.warning({
                "event": "kb_sync_build_not_published",
                "job_id": job.job_id,
                "build_id": job.build_id,
                "build_status": result.status,
                "build_note": log_safe_text(result.note or "")[:200],
            })

    def _set_phase(self, job: SyncJob, phase: str) -> None:
        with self._lock:
            if job.status == JOB_RUNNING:
                job.phase = str(phase)[:40]

    def _fail(self, job: SyncJob, code: str, exc: Exception) -> None:
        job.status = JOB_FAILED
        job.phase = "failed"
        job.error = code
        logger.warning({
            "event": "kb_sync_job_failed",
            "job_id": job.job_id,
            "trigger": job.trigger,
            "error_code": code,
            **safe_exception_fields(exc),
        })

    @staticmethod
    def _cancel_job(job: SyncJob) -> None:
        job.status = JOB_FAILED
        job.phase = "cancelled"
        job.error = "cancelled"

    def _poll_delay(self, failures: int) -> float:
        return min(
            self.conf.poll_interval_seconds * (2 ** min(failures, 5)),
            self.conf.poll_max_interval_seconds,
        )

    def _finish(self, job: SyncJob) -> None:
        succeeded = job.status in (JOB_SUCCEEDED, JOB_NO_CHANGES)
        current = None
        if succeeded and self.conf.poll_enabled:
            current = directory_signature(
                self.data_dir, self.allowed_types, self.conf.poll_max_files
            )
        with self._cond:
            if succeeded:
                if self.conf.poll_enabled:
                    # 只确认构建前捕获且构建后仍相同的快照；后续内容留给下一轮对账。
                    if job.source_signature is not None and current == job.source_signature:
                        self._last_signature = job.source_signature
                        self._retry_needed = False
                        self._observed_signature = None
                        self._settle_since = None
                        self._save_signature(job.source_signature)
                    else:
                        self._retry_needed = True
                        if current != self._observed_signature:
                            self._observed_signature = current
                            self._settle_since = time.time() if current is not None else None
                self._poll_failures = 0
                self._poll_paused = False
                self._poll_retry_at = 0.0
            elif "poll" in (job.triggers or []) and not self._stopping:
                self._retry_needed = True
                self._poll_failures += 1
                self._poll_retry_at = time.time() + self._poll_delay(self._poll_failures)
                if self._poll_failures >= self.conf.poll_max_failures:
                    self._poll_paused = True
                    logger.warning({
                        "event": "kb_poll_paused",
                        "consecutive_failures": self._poll_failures,
                        "max_consecutive_failures": self.conf.poll_max_failures,
                        "hint": "手动同步成功后恢复轮询",
                    })
            job.finished_at = _now_iso()
            if job.status not in TERMINAL_STATUSES:
                job.status = JOB_FAILED
                job.phase = "failed"
                job.error = job.error or "unknown"
            self._finished.append(job)
            if self._running is job:
                self._running = None
            job.done.set()
            self._cond.notify_all()

    def wait_job(self, job_id: str, timeout: float | None = None) -> dict | None:
        """等待某个作业结束（CLI / 测试用）；超时返回当前快照。"""
        deadline = None if timeout is None else time.time() + max(0.0, timeout)
        while True:
            job = self._find_job(job_id)
            if job is None:
                return None
            if deadline is None:
                job.done.wait()
                return job.to_dict()
            remaining = deadline - time.time()
            if remaining <= 0:
                return job.to_dict()
            if job.done.wait(timeout=remaining):
                return job.to_dict()

    def _find_job(self, job_id: str) -> SyncJob | None:
        with self._lock:
            for job in (self._running, self._pending):
                if job is not None and job.job_id == job_id:
                    return job
            for job in reversed(self._finished):
                if job.job_id == job_id:
                    return job
        return None

    def get_job(self, job_id: str) -> dict | None:
        job = self._find_job(job_id)
        return job.to_dict() if job else None

    # ------------------------------------------------------------ 轮询
    def start_poller(self) -> bool:
        """启动低频轮询线程；未开启时什么都不做（保持启动懒加载）。"""
        if not self.conf.poll_enabled:
            logger.info({"event": "kb_poller_disabled", "hint": "kb_sync.poll.enabled=false"})
            return False
        with self._lock:
            if self._poller is not None and self._poller.is_alive():
                return True
            if self._stopping:
                return False
            if not self._signature_loaded:
                self._last_signature = self._load_signature()
                self._signature_loaded = True
            self._poll_stop.clear()
            self._poller = threading.Thread(
                target=self._poll_loop, name="kb-sync-poller", daemon=True
            )
            self._poller.start()
        logger.info({
            "event": "kb_poller_started",
            "interval_seconds": self.conf.poll_interval_seconds,
            "settle_seconds": self.conf.poll_settle_seconds,
            "max_files": self.conf.poll_max_files,
            "single_process_only": True,
        })
        return True

    def _poll_loop(self) -> None:
        while not self._poll_stop.is_set():
            with self._lock:
                interval = self._poll_delay(self._poll_failures)
            if self._poll_stop.wait(interval):
                return
            try:
                self._poll_tick()
            except Exception as e:  # noqa: BLE001 - 轮询线程不得因单次异常退出
                self._poller_error = type(e).__name__
                logger.warning({"event": "kb_poll_failed", **safe_exception_fields(e)})

    def _poll_tick(self) -> None:
        signature = directory_signature(
            self.data_dir, self.allowed_types, self.conf.poll_max_files
        )
        with self._cond:
            if self._stopping:
                return
            self._poll_last_check = _now_iso()
            if signature is None:
                self._poller_error = "signature_unavailable"
                return
            self._poller_error = ""
            if not self._signature_loaded:
                self._last_signature = self._last_signature or self._load_signature()
                self._signature_loaded = True
            if self._last_signature is None and not self._retry_needed:
                # 仅首次启用允许基线初始化，失败重试必须继续对账。
                self._last_signature = signature
                self._save_signature(signature)
                logger.info({"event": "kb_poll_baseline_initialized"})
                return
            if signature == self._last_signature and not self._retry_needed:
                self._observed_signature = None
                self._settle_since = None
                return

            now = time.time()
            if signature != self._observed_signature or self._settle_since is None:
                self._observed_signature = signature
                self._settle_since = now
                self._poll_last_change = _now_iso()
                return
            if now - self._settle_since < self.conf.poll_settle_seconds:
                return
            if self._poll_paused or now < self._poll_retry_at:
                return
            # 相同快照已有在途作业时不再补同一作业；不同快照最多占一个后续位。
            if self._pending is not None and "poll" in self._pending.triggers:
                self._pending.requested_signature = signature
                return
            if self._running is not None and signature in (
                self._running.source_signature, self._running.requested_signature
            ):
                return
            job = self.request_sync("poll", source_signature=signature)
            logger.info({
                "event": "kb_poll_change_detected",
                "job_id": job.get("job_id"),
                "coalesced": job.get("coalesced", 0),
            })

    # ------------------------------------------------------------ 生命周期
    def stop(self, timeout: float | None = None, *, on_stopped=None) -> bool:
        """有界等待取消收尾；超时返回 False，on_stopped 在构建 finally 后释放依赖。"""
        wait_seconds = self.conf.shutdown_timeout_seconds if timeout is None else max(0.0, timeout)
        deadline = time.monotonic() + wait_seconds
        self._poll_stop.set()
        self._cancel_event.request()
        with self._cond:
            self._stopping = True
            pending, self._pending = self._pending, None
            if pending is not None:
                self._cancel_job(pending)
                self._finish(pending)
            run_callback = on_stopped is not None and self._worker_exited.is_set()
            if on_stopped is not None and not run_callback:
                self._stop_callbacks.append(on_stopped)
            self._cond.notify_all()

        if run_callback:
            on_stopped()
        for thread in (self._poller, self._worker):
            if thread is not None and thread is not threading.current_thread() and thread.is_alive():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
        stopped = self._worker_exited.is_set()
        if not stopped:
            logger.warning({
                "event": "kb_sync_shutdown_timeout",
                "timeout_seconds": wait_seconds,
                "hint": "已请求取消；依赖资源保留到构建收尾完成",
            })
        return stopped

    def close(self) -> None:
        self.stop()

    # ------------------------------------------------------------ 状态
    def status(self) -> dict:
        with self._lock:
            running = _job_summary(self._running)
            pending = _job_summary(self._pending)
            recent = [job.to_dict() for job in list(self._finished)[-5:]]
            stopping = self._stopping

        payload: dict = {
            "service": {
                "stopping": stopping,
                "single_process": True,
                "queue_capacity": QUEUE_CAPACITY,
            },
            "queue": {"running": running, "pending": pending, "recent": recent},
            "poller": {
                "enabled": self.conf.poll_enabled,
                "running": bool(self._poller and self._poller.is_alive()),
                "interval_seconds": self.conf.poll_interval_seconds,
                "settle_seconds": self.conf.poll_settle_seconds,
                "max_files": self.conf.poll_max_files,
                "last_check_at": self._poll_last_check,
                "last_change_at": self._poll_last_change,
                "consecutive_failures": self._poll_failures,
                "paused": self._poll_paused,
                "error": self._poller_error,
            },
            "manifest": read_manifest_summary(self.settings),
            "active": None,
            "last_success_at": None,
        }

        try:
            persist = self._resolve_dir(str(self.settings.get("persist_directory") or "chroma_db"))
            store = GenerationStore(
                resolve_generation_db_path(persist, self.settings.get("kb_sync") or {})
            )
            try:
                active = store.get_active()
                generation = active[0] if active else None
                record = store.get(generation) if generation is not None else None
                retained = store.retained_collection_count()
            finally:
                store.close()
            payload["active"] = {
                "available": True,
                "generation": generation,
                "collection": active[1] if active else None,
                "document_count": int((record or {}).get("document_count") or 0),
                "chunk_count": int((record or {}).get("chunk_count") or 0),
                "retained_generations": retained,
                "activated_at": (record or {}).get("activated_at"),
            }
            payload["last_success_at"] = (record or {}).get("activated_at")
        except Exception as e:  # noqa: BLE001 - 状态接口不因依赖不可用而 500
            payload["active"] = {"available": False, "error_code": "index_unavailable"}
            logger.warning({"event": "kb_sync_status_index_unavailable",
                            **safe_exception_fields(e)})

        return payload


def read_manifest_summary(settings: dict) -> dict:
    """只读摘要（不创建数据库、不写清单），供状态接口展示。"""
    import sqlite3

    raw = dict((settings or {}).get("kb_sync") or {})
    configured = str(raw.get("manifest_db") or "data/kb_manifest.db")
    path = configured if os.path.isabs(configured) else get_abs_path(configured)
    if not os.path.isfile(path):
        return {"available": False, "reason": "not_initialized"}
    try:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            conn.row_factory = sqlite3.Row
            counts = {"active": 0, "deleted": 0}
            for row in conn.execute(
                "SELECT status, COUNT(*) AS n FROM kb_documents GROUP BY status"
            ):
                counts[row["status"]] = int(row["n"])
            last = conn.execute(
                "SELECT generation, finished_at, complete, added_count, modified_count,"
                " unchanged_count, deleted_count, read_failed_count, rejected_count"
                " FROM kb_scans ORDER BY generation DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return {"available": False, "reason": "unreadable"}
    return {
        "available": True,
        "documents": counts,
        "last_scan": dict(last) if last else None,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="知识库同步队列（与 API 共用构建入口与锁）")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--sync", action="store_true", help="入队并等待一次同步")
    action.add_argument("--status", action="store_true", help="打印队列/轮询/活动索引状态")
    action.add_argument("--poll-check", action="store_true", help="只做一次目录签名检查（不构建）")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = parser.parse_args(argv)

    vector_store = None

    def _no_vector_store():
        raise RuntimeError("status / poll-check 不加载向量库")

    if args.sync:
        from rag.vector_store import VectorStoreService

        vector_store = VectorStoreService()
        service = KbSyncService(lambda: vector_store)
    else:
        # 状态与签名检查不加载模型/向量库（保持与 API 启动一致的懒加载语义）
        service = KbSyncService(_no_vector_store)
    try:
        if args.poll_check:
            before = service._load_signature()
            current = directory_signature(
                service.data_dir, service.allowed_types, service.conf.poll_max_files
            )
            payload = {
                "changed": before is not None and current != before,
                "signature_known": before is not None,
                "signature_available": current is not None,
            }
            code = 0
        elif args.sync:
            job = service.request_sync("cli")
            snapshot = service.wait_job(job["job_id"], timeout=service.conf.manual_timeout_seconds)
            payload = snapshot or {"status": "unknown", "job_id": job["job_id"]}
            code = 0 if (snapshot or {}).get("status") in (JOB_SUCCEEDED, JOB_NO_CHANGES) else 1
        else:
            payload = service.status()
            code = 0
    finally:
        service.stop(on_stopped=vector_store.close if vector_store is not None else None)

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
