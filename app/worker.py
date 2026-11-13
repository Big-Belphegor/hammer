"""串行队列：单消费者逐条执行，保证不会并发触发 Jenkins。"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from contextlib import suppress
from typing import Protocol

from .config import AppConfig, JenkinsEnvironmentConfig
from .errors import BizError, ErrorCode
from .jenkins import (
    BuildInfo,
    BuildTimeout,
    JenkinsClient,
    JenkinsError,
    JenkinsUnauthorized,
    JenkinsUnavailable,
    JobNotFound,
    QueueCancelled,
    QueueLost,
    QueueTimeout,
    TriggerRejected,
)
from .models import (
    TERMINAL_STATUSES,
    FailureInfo,
    TaskRecord,
    TaskStatus,
    now,
)

logger = logging.getLogger(__name__)


class Notifier(Protocol):
    async def send_task_result(self, task: TaskRecord) -> bool: ...


class TaskStore:
    """内存任务表，超出容量时优先淘汰最早的终态任务。"""

    def __init__(self, capacity: int = 500) -> None:
        self._items: OrderedDict[str, TaskRecord] = OrderedDict()
        self._capacity = max(1, capacity)

    def add(self, task: TaskRecord) -> None:
        self._items[task.task_id] = task
        self._evict()

    def get(self, task_id: str) -> TaskRecord | None:
        return self._items.get(task_id)

    def __len__(self) -> int:
        return len(self._items)

    def _evict(self) -> None:
        while len(self._items) > self._capacity:
            removable = next(
                (key for key, item in self._items.items() if item.status in TERMINAL_STATUSES),
                None,
            )
            if removable is None:
                return
            del self._items[removable]


class QueueWorker:
    def __init__(
        self,
        config: AppConfig,
        jenkins: JenkinsClient,
        notifier: Notifier,
        store: TaskStore,
    ) -> None:
        self._config = config
        self._jenkins = jenkins
        self._notifier = notifier
        self._store = store
        self._queue: asyncio.Queue[str] = asyncio.Queue(maxsize=config.queue.max_size)
        self._consumer: asyncio.Task[None] | None = None
        self._current_task_id: str | None = None

    # ------------------------------------------------------------------ 生命周期

    async def start(self) -> None:
        if self._consumer is None:
            self._consumer = asyncio.create_task(self._consume(), name="jenkins-queue-consumer")

    async def stop(self) -> None:
        if self._consumer is not None:
            self._consumer.cancel()
            with suppress(asyncio.CancelledError):
                await self._consumer
            self._consumer = None

        while True:
            try:
                task_id = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            task = self._store.get(task_id)
            if task is not None and task.status is TaskStatus.QUEUED:
                task.status = TaskStatus.CANCELLED
                task.reason = "服务停机，任务未执行"
                task.finished_at = now()
            self._queue.task_done()

    # ------------------------------------------------------------------ 提交

    def submit(self, task: TaskRecord) -> int:
        if self._queue.full():
            raise BizError(
                ErrorCode.QUEUE_FULL,
                f"队列已满（上限 {self._config.queue.max_size}）",
                429,
            )
        self._store.add(task)
        self._queue.put_nowait(task.task_id)
        return self._queue.qsize()

    @property
    def pending(self) -> int:
        return self._queue.qsize()

    # ------------------------------------------------------------------ 消费

    async def _consume(self) -> None:
        while True:
            task_id = await self._queue.get()
            try:
                task = self._store.get(task_id)
                if task is None or task.status is not TaskStatus.QUEUED:
                    continue
                self._current_task_id = task_id
                await self._execute(task)
            except asyncio.CancelledError:
                if self._current_task_id is not None:
                    pending = self._store.get(self._current_task_id)
                    if pending is not None and pending.status is TaskStatus.QUEUED:
                        pending.status = TaskStatus.CANCELLED
                        pending.reason = "服务停机，任务未执行"
                        pending.finished_at = now()
                raise
            except Exception:  # pragma: no cover - 防御性兜底
                logger.exception("任务执行出现未捕获异常：%s", task_id)
            finally:
                self._current_task_id = None
                self._queue.task_done()

    async def _execute(self, task: TaskRecord) -> None:
        environment = self._config.jenkins.environments.get(task.environment)
        task.status = TaskStatus.RUNNING
        task.started_at = now()

        if environment is None:
            self._fail(task, TaskStatus.ERROR, "ENV_NOT_FOUND", f"环境未配置：{task.environment}")
        else:
            try:
                task.queue_id = await self._jenkins.trigger(
                    environment,
                    task.job_name,
                    task.mode,
                    task.parameters,
                    task.delay_seconds,
                )
                task.build_number = await self._jenkins.wait_for_queue(
                    environment,
                    task.queue_id,
                    self._config.queue.queue_timeout_seconds,
                    self._config.queue.poll_interval_seconds,
                )
                info = await self._jenkins.wait_for_build(
                    environment,
                    task.job_name,
                    task.build_number,
                    self._config.queue.build_timeout_seconds,
                    self._config.queue.poll_interval_seconds,
                )
                await self._apply_build(task, environment, info)
            except asyncio.CancelledError:
                task.status = TaskStatus.INTERRUPTED
                task.reason = "服务停机，任务被中断"
                task.finished_at = now()
                raise
            except JobNotFound as exc:
                self._fail(task, TaskStatus.FAILED, "JOB_NOT_FOUND", str(exc))
            except TriggerRejected as exc:
                self._fail(task, TaskStatus.FAILED, "TRIGGER_REJECTED", str(exc))
            except QueueCancelled as exc:
                self._fail(task, TaskStatus.FAILED, "QUEUE_CANCELLED", str(exc))
            except QueueLost as exc:
                self._fail(task, TaskStatus.ERROR, "QUEUE_LOST", str(exc))
            except QueueTimeout as exc:
                self._fail(task, TaskStatus.TIMEOUT, "QUEUE_TIMEOUT", str(exc))
            except BuildTimeout as exc:
                self._fail(task, TaskStatus.TIMEOUT, "BUILD_TIMEOUT", str(exc))
            except JenkinsUnauthorized as exc:
                self._fail(task, TaskStatus.ERROR, "JENKINS_UNAUTHORIZED", str(exc))
            except JenkinsUnavailable as exc:
                self._fail(task, TaskStatus.ERROR, "JENKINS_UNAVAILABLE", str(exc))
            except JenkinsError as exc:
                self._fail(task, TaskStatus.ERROR, "JENKINS_ERROR", str(exc))
            except Exception as exc:  # pragma: no cover - 防御性兜底
                logger.exception("任务执行失败：%s", task.task_id)
                self._fail(task, TaskStatus.ERROR, "INTERNAL_ERROR", str(exc))

        task.finished_at = task.finished_at or now()
        await self._notify(task)

    async def _apply_build(
        self,
        task: TaskRecord,
        environment: JenkinsEnvironmentConfig,
        info: BuildInfo,
    ) -> None:
        result = (info.result or "UNKNOWN").upper()
        task.build_result = result
        task.build_url = info.url

        if result == "SUCCESS":
            task.status = TaskStatus.SUCCESS
        elif result in {"FAILURE", "UNSTABLE"}:
            task.status = TaskStatus.FAILED
            task.failure = FailureInfo(result=result, reason=f"构建结果为 {result}")
        elif result == "ABORTED":
            task.status = TaskStatus.ABORTED
            task.failure = FailureInfo(result=result, reason="构建被中止")
        else:
            task.status = TaskStatus.UNKNOWN
            task.failure = FailureInfo(result=result, reason="无法确认构建结果")

        if task.status in {TaskStatus.FAILED, TaskStatus.ABORTED, TaskStatus.UNKNOWN}:
            if task.build_number is not None:
                try:
                    tail = await self._jenkins.console_tail(
                        environment,
                        task.job_name,
                        task.build_number,
                        self._config.queue.console_tail_lines,
                    )
                except JenkinsError:
                    tail = []
                if task.failure is not None:
                    task.failure.console_tail = tail

    @staticmethod
    def _fail(task: TaskRecord, status: TaskStatus, result: str, reason: str) -> None:
        task.status = status
        task.reason = reason
        task.failure = FailureInfo(result=result, reason=reason)

    async def _notify(self, task: TaskRecord) -> None:
        try:
            task.notified = await self._notifier.send_task_result(task)
        except Exception:  # pragma: no cover - 通知失败绝不影响主流程
            logger.exception("企业微信通知发送失败：%s", task.task_id)
