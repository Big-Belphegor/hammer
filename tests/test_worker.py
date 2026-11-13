"""串行队列与状态流转测试。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.config import AppConfig
from app.errors import BizError, ErrorCode
from app.jenkins import BuildInfo, QueueTimeout
from app.models import TaskRecord, TaskStatus, TriggerMode
from app.worker import QueueWorker, TaskStore
from tests.helpers import build_config


class FakeJenkins:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []
        self.build_result = "SUCCESS"
        self.queue_error: Exception | None = None

    async def trigger(
        self,
        environment: Any,
        job_name: str,
        mode: TriggerMode,
        parameters: dict[str, str],
        delay_seconds: int | None,
    ) -> int:
        self.events.append(("start", job_name))
        await asyncio.sleep(0.01)
        self.events.append(("end", job_name))
        return len(self.events)

    async def wait_for_queue(
        self,
        environment: Any,
        queue_id: int,
        timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> int:
        if self.queue_error is not None:
            raise self.queue_error
        return 1

    async def wait_for_build(
        self,
        environment: Any,
        job_name: str,
        build_number: int,
        timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> BuildInfo:
        return BuildInfo(
            number=build_number,
            result=self.build_result,
            duration_ms=10,
            url=f"http://jenkins.test/job/{job_name}/{build_number}/",
        )

    async def console_tail(
        self,
        environment: Any,
        job_name: str,
        build_number: int,
        lines: int,
    ) -> list[str]:
        return ["line-1", "line-2"]


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[TaskRecord] = []

    async def send_task_result(self, task: TaskRecord) -> bool:
        self.sent.append(task)
        return True


def make_task(job_name: str = "job-a") -> TaskRecord:
    return TaskRecord(
        task_id=f"T-{job_name}",
        environment="dev",
        job_name=job_name,
        mode=TriggerMode.BUILD,
    )


async def wait_for(predicate, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("等待条件超时")


@pytest.fixture
def config() -> AppConfig:
    return build_config()


async def test_processes_serially_in_submission_order(config: AppConfig) -> None:
    jenkins = FakeJenkins()
    notifier = FakeNotifier()
    worker = QueueWorker(config, jenkins, notifier, TaskStore())  # type: ignore[arg-type]
    await worker.start()
    try:
        worker.submit(make_task("job-a"))
        worker.submit(make_task("job-b"))
        await wait_for(lambda: len(notifier.sent) == 2)
    finally:
        await worker.stop()

    assert jenkins.events == [
        ("start", "job-a"),
        ("end", "job-a"),
        ("start", "job-b"),
        ("end", "job-b"),
    ]
    assert [task.task_id for task in notifier.sent] == ["T-job-a", "T-job-b"]
    assert all(task.status is TaskStatus.SUCCESS for task in notifier.sent)


async def test_failed_build_collects_console_tail(config: AppConfig) -> None:
    jenkins = FakeJenkins()
    jenkins.build_result = "FAILURE"
    notifier = FakeNotifier()
    store = TaskStore()
    worker = QueueWorker(config, jenkins, notifier, store)  # type: ignore[arg-type]
    await worker.start()
    try:
        worker.submit(make_task("job-a"))
        await wait_for(lambda: len(notifier.sent) == 1)
    finally:
        await worker.stop()

    task = store.get("T-job-a")
    assert task is not None
    assert task.status is TaskStatus.FAILED
    assert task.failure is not None
    assert task.failure.result == "FAILURE"
    assert task.failure.console_tail == ["line-1", "line-2"]


async def test_queue_timeout_maps_to_timeout_status(config: AppConfig) -> None:
    jenkins = FakeJenkins()
    jenkins.queue_error = QueueTimeout("排队超时（1s）：等待 executor")
    notifier = FakeNotifier()
    store = TaskStore()
    worker = QueueWorker(config, jenkins, notifier, store)  # type: ignore[arg-type]
    await worker.start()
    try:
        worker.submit(make_task("job-a"))
        await wait_for(lambda: len(notifier.sent) == 1)
    finally:
        await worker.stop()

    task = store.get("T-job-a")
    assert task is not None
    assert task.status is TaskStatus.TIMEOUT
    assert task.failure is not None
    assert task.failure.result == "QUEUE_TIMEOUT"


async def test_queue_full_is_rejected(config: AppConfig) -> None:
    limited = build_config(queue={"maxSize": 1})
    worker = QueueWorker(limited, FakeJenkins(), FakeNotifier(), TaskStore())  # type: ignore[arg-type]

    worker.submit(make_task("job-a"))
    with pytest.raises(BizError) as exc_info:
        worker.submit(make_task("job-b"))

    assert exc_info.value.code is ErrorCode.QUEUE_FULL
    assert exc_info.value.http_status == 429


async def test_stop_cancels_pending_tasks(config: AppConfig) -> None:
    worker = QueueWorker(config, FakeJenkins(), FakeNotifier(), TaskStore())  # type: ignore[arg-type]
    pending = make_task("job-a")
    worker.submit(pending)

    await worker.stop()

    assert pending.status is TaskStatus.CANCELLED


async def test_task_store_evicts_terminal_tasks() -> None:
    store = TaskStore(capacity=2)
    first = make_task("job-a")
    first.status = TaskStatus.SUCCESS
    second = make_task("job-b")
    second.status = TaskStatus.SUCCESS
    store.add(first)
    store.add(second)

    third = make_task("job-c")
    store.add(third)

    assert store.get("T-job-a") is None
    assert store.get("T-job-b") is not None
    assert store.get("T-job-c") is not None
