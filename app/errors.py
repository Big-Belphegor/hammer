"""业务错误与错误码。"""

from __future__ import annotations

from enum import Enum
from typing import Any


class ErrorCode(str, Enum):
    OK = "0"
    PARAM_INVALID = "PARAM_INVALID"
    ENV_NOT_FOUND = "ENV_NOT_FOUND"
    UNAUTHORIZED = "UNAUTHORIZED"
    JOB_NOT_FOUND = "JOB_NOT_FOUND"
    TASK_NOT_FOUND = "TASK_NOT_FOUND"
    QUEUE_FULL = "QUEUE_FULL"
    JENKINS_UNAUTHORIZED = "JENKINS_UNAUTHORIZED"
    JENKINS_UNAVAILABLE = "JENKINS_UNAVAILABLE"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class BizError(Exception):
    """可直接映射为 HTTP 响应的业务异常。"""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        http_status: int = 400,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.data = data


class ModeMatrixError(Exception):
    """mode 与 parameters / delaySeconds 组合非法。"""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
