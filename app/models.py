"""请求 / 响应 / 任务模型。"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Generic, TypeVar

from pydantic import Field, field_validator

from .config import CamelModel
from .errors import ModeMatrixError


def now() -> datetime:
    return datetime.now().astimezone()


class TriggerMode(str, Enum):
    """与 Jenkins 官方触发 API 一一对应。"""

    BUILD = "BUILD"
    BUILD_WITH_PARAMETERS = "BUILD_WITH_PARAMETERS"
    DELAYED_BUILD = "DELAYED_BUILD"


class TaskStatus(str, Enum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    ABORTED = "ABORTED"
    TIMEOUT = "TIMEOUT"
    ERROR = "ERROR"
    UNKNOWN = "UNKNOWN"
    INTERRUPTED = "INTERRUPTED"
    CANCELLED = "CANCELLED"


TERMINAL_STATUSES = frozenset(
    {
        TaskStatus.SUCCESS,
        TaskStatus.FAILED,
        TaskStatus.ABORTED,
        TaskStatus.TIMEOUT,
        TaskStatus.ERROR,
        TaskStatus.UNKNOWN,
        TaskStatus.INTERRUPTED,
        TaskStatus.CANCELLED,
    }
)


class TriggerRequest(CamelModel):
    environment: str = Field(min_length=1, max_length=64)
    job_name: str = Field(min_length=1, max_length=512)
    mode: TriggerMode
    parameters: dict[str, str | int | float | bool] = Field(default_factory=dict)
    delay_seconds: int | None = None

    @field_validator("job_name")
    @classmethod
    def _normalize_job_name(cls, value: str) -> str:
        cleaned = value.strip().strip("/")
        if not cleaned:
            raise ValueError("jobName 不能为空")
        return cleaned

    @field_validator("parameters")
    @classmethod
    def _check_parameter_keys(
        cls, value: dict[str, str | int | float | bool]
    ) -> dict[str, str | int | float | bool]:
        for key in value:
            if not key.strip():
                raise ValueError("参数名不能为空")
            if len(key) > 128:
                raise ValueError("参数名长度不能超过 128")
        return value


def _to_parameter_text(value: str | int | float | bool) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def normalize_trigger(request: TriggerRequest) -> tuple[dict[str, str], int | None]:
    """执行 mode 与参数组合的严格校验，返回可直接提交给 Jenkins 的字符串参数。"""
    parameters = {key: _to_parameter_text(value) for key, value in request.parameters.items()}
    delay = request.delay_seconds

    if request.mode is TriggerMode.BUILD:
        if parameters:
            raise ModeMatrixError("parameters", "mode=BUILD 时不允许传 parameters")
        if delay not in (None, 0):
            raise ModeMatrixError("delaySeconds", "mode=BUILD 时不允许传 delaySeconds")
        return {}, None

    if request.mode is TriggerMode.BUILD_WITH_PARAMETERS:
        if not parameters:
            raise ModeMatrixError("parameters", "mode=BUILD_WITH_PARAMETERS 时 parameters 不能为空")
        if delay not in (None, 0):
            raise ModeMatrixError(
                "delaySeconds", "mode=BUILD_WITH_PARAMETERS 时不允许传 delaySeconds"
            )
        return parameters, None

    if delay is None or not 1 <= delay <= 86400:
        raise ModeMatrixError("delaySeconds", "mode=DELAYED_BUILD 时 delaySeconds 必须为 1-86400")
    return parameters, delay


class FailureInfo(CamelModel):
    result: str
    reason: str | None = None
    console_tail: list[str] = Field(default_factory=list)


class TaskRecord(CamelModel):
    """队列与内存任务表的内部结构。"""

    task_id: str
    environment: str
    job_name: str
    mode: TriggerMode
    parameters: dict[str, str] = Field(default_factory=dict)
    delay_seconds: int | None = None
    status: TaskStatus = TaskStatus.QUEUED
    position: int | None = None
    queue_id: int | None = None
    build_number: int | None = None
    build_url: str | None = None
    build_result: str | None = None
    failure: FailureInfo | None = None
    reason: str | None = None
    accepted_at: datetime = Field(default_factory=now)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    notified: bool = False


class TaskView(CamelModel):
    task_id: str
    environment: str
    job_name: str
    mode: TriggerMode
    parameters: dict[str, str] = Field(default_factory=dict)
    delay_seconds: int | None = None
    status: TaskStatus
    position: int | None = None
    queue_id: int | None = None
    build_number: int | None = None
    build_url: str | None = None
    result: str | None = None
    failure: FailureInfo | None = None
    reason: str | None = None
    accepted_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int | None = None

    @classmethod
    def from_record(cls, task: TaskRecord) -> "TaskView":
        duration_ms: int | None = None
        if task.started_at is not None:
            end = task.finished_at or now()
            duration_ms = max(0, int((end - task.started_at).total_seconds() * 1000))
        return cls(
            task_id=task.task_id,
            environment=task.environment,
            job_name=task.job_name,
            mode=task.mode,
            parameters=task.parameters,
            delay_seconds=task.delay_seconds,
            status=task.status,
            position=task.position,
            queue_id=task.queue_id,
            build_number=task.build_number,
            build_url=task.build_url,
            result=task.build_result,
            failure=task.failure,
            reason=task.reason,
            accepted_at=task.accepted_at,
            started_at=task.started_at,
            finished_at=task.finished_at,
            duration_ms=duration_ms,
        )


class TriggerAccepted(CamelModel):
    task_id: str
    status: TaskStatus
    position: int | None = None
    mode: TriggerMode
    accepted_at: datetime


class EnvironmentInfo(CamelModel):
    name: str
    base_url: str


class EnvironmentList(CamelModel):
    environments: list[EnvironmentInfo]


T = TypeVar("T")


class ApiResponse(CamelModel, Generic[T]):
    code: str = "0"
    message: str = "success"
    request_id: str
    data: T | None = None
