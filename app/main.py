"""FastAPI 应用：纯异步受理 + 串行队列 + 企业微信通知。"""

from __future__ import annotations

import logging
import secrets
import uuid
from contextlib import asynccontextmanager
from typing import Annotated, AsyncIterator

import httpx
from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .config import AppConfig, load_config
from .errors import BizError, ErrorCode, ModeMatrixError
from .jenkins import JenkinsClient, JenkinsError, JenkinsUnauthorized, JenkinsUnavailable, JobNotFound
from .models import (
    ApiResponse,
    EnvironmentInfo,
    EnvironmentList,
    TaskRecord,
    TaskView,
    TriggerAccepted,
    TriggerRequest,
    normalize_trigger,
    now,
)
from .wecom import WeComNotifier
from .worker import QueueWorker, TaskStore

logger = logging.getLogger(__name__)


def _new_task_id() -> str:
    return f"T-{now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6].upper()}"


def create_app(config: AppConfig | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        resolved = config if config is not None else load_config()
        http_client = httpx.AsyncClient(headers={"User-Agent": "jenkins-trigger/0.1"})
        jenkins = JenkinsClient(http_client, resolved)
        notifier = WeComNotifier(http_client, resolved.wecom)
        store = TaskStore(resolved.queue.task_history)
        worker = QueueWorker(resolved, jenkins, notifier, store)

        application.state.config = resolved
        application.state.jenkins = jenkins
        application.state.worker = worker
        application.state.store = store

        await worker.start()
        logger.info(
            "服务启动：环境=%s，队列上限=%s",
            ",".join(resolved.jenkins.environments),
            resolved.queue.max_size,
        )
        try:
            yield
        finally:
            await worker.stop()
            await jenkins.aclose()
            await http_client.aclose()
            logger.info("服务已停止")

    app = FastAPI(title="Jenkins Trigger Service", version="0.1.0", lifespan=lifespan)

    # ------------------------------------------------------------------ 中间件

    @app.middleware("http")
    async def attach_request_id(request: Request, call_next):  # type: ignore[no-untyped-def]
        request.state.request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex
        response = await call_next(request)
        response.headers["X-Request-Id"] = request.state.request_id
        return response

    # ------------------------------------------------------------------ 异常处理

    def request_id_of(request: Request) -> str:
        return getattr(request.state, "request_id", uuid.uuid4().hex)

    def error_response(
        request: Request,
        status_code: int,
        code: ErrorCode,
        message: str,
        data: dict[str, object] | None = None,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status_code,
            content={
                "code": code.value,
                "message": message,
                "requestId": request_id_of(request),
                "data": data,
            },
        )

    @app.exception_handler(BizError)
    async def handle_biz_error(request: Request, exc: BizError) -> JSONResponse:
        return error_response(request, exc.http_status, exc.code, exc.message, exc.data)

    @app.exception_handler(JenkinsError)
    async def handle_jenkins_error(request: Request, exc: JenkinsError) -> JSONResponse:
        if isinstance(exc, JobNotFound):
            return error_response(request, 404, ErrorCode.JOB_NOT_FOUND, str(exc))
        if isinstance(exc, JenkinsUnauthorized):
            return error_response(request, 502, ErrorCode.JENKINS_UNAUTHORIZED, str(exc))
        if isinstance(exc, JenkinsUnavailable):
            return error_response(request, 502, ErrorCode.JENKINS_UNAVAILABLE, str(exc))
        return error_response(request, 502, ErrorCode.JENKINS_UNAVAILABLE, str(exc))

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        details = [
            {
                "field": ".".join(str(part) for part in error["loc"] if part != "body"),
                "message": error["msg"],
            }
            for error in exc.errors()
        ]
        return error_response(
            request, 400, ErrorCode.PARAM_INVALID, "请求参数不合法", {"errors": details}
        )

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("未预期异常：%s %s", request.method, request.url.path)
        return error_response(request, 500, ErrorCode.INTERNAL_ERROR, "服务内部错误")

    # ------------------------------------------------------------------ 鉴权

    async def require_token(
        request: Request,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        expected = request.app.state.config.server.api_token
        if not expected:
            return
        if not authorization or not authorization.lower().startswith("bearer "):
            raise BizError(ErrorCode.UNAUTHORIZED, "缺少 Authorization: Bearer Token", 401)
        token = authorization[7:].strip()
        if not secrets.compare_digest(token, expected):
            raise BizError(ErrorCode.UNAUTHORIZED, "服务 Token 无效", 401)

    # ------------------------------------------------------------------ 路由

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/v1/environments", response_model=ApiResponse[EnvironmentList])
    async def list_environments(
        request: Request, _token: None = Depends(require_token)
    ) -> ApiResponse[EnvironmentList]:
        current: AppConfig = request.app.state.config
        data = EnvironmentList(
            environments=[
                EnvironmentInfo(name=name, base_url=environment.base_url)
                for name, environment in current.jenkins.environments.items()
            ]
        )
        return ApiResponse[EnvironmentList](request_id=request_id_of(request), data=data)

    @app.post(
        "/api/v1/jenkins/builds",
        status_code=202,
        response_model=ApiResponse[TriggerAccepted],
    )
    async def trigger_build(
        payload: TriggerRequest,
        request: Request,
        _token: None = Depends(require_token),
    ) -> ApiResponse[TriggerAccepted]:
        current: AppConfig = request.app.state.config
        environment = current.jenkins.environments.get(payload.environment)
        if environment is None:
            raise BizError(
                ErrorCode.ENV_NOT_FOUND, f"环境未配置：{payload.environment}", 400
            )

        try:
            parameters, delay_seconds = normalize_trigger(payload)
        except ModeMatrixError as exc:
            raise BizError(
                ErrorCode.PARAM_INVALID, str(exc), 400, {"field": exc.field}
            ) from exc

        # 准入校验：Job 必须存在，避免无效任务占用队列
        await request.app.state.jenkins.ensure_job(environment, payload.job_name)

        task = TaskRecord(
            task_id=_new_task_id(),
            environment=payload.environment,
            job_name=payload.job_name,
            mode=payload.mode,
            parameters=parameters,
            delay_seconds=delay_seconds,
            accepted_at=now(),
        )
        position = request.app.state.worker.submit(task)
        task.position = position

        return ApiResponse[TriggerAccepted](
            request_id=request_id_of(request),
            data=TriggerAccepted(
                task_id=task.task_id,
                status=task.status,
                position=position,
                mode=task.mode,
                accepted_at=task.accepted_at,
            ),
        )

    @app.get("/api/v1/tasks/{task_id}", response_model=ApiResponse[TaskView])
    async def get_task(
        task_id: str,
        request: Request,
        _token: None = Depends(require_token),
    ) -> ApiResponse[TaskView]:
        task = request.app.state.store.get(task_id)
        if task is None:
            raise BizError(ErrorCode.TASK_NOT_FOUND, f"任务不存在：{task_id}", 404)
        return ApiResponse[TaskView](
            request_id=request_id_of(request),
            data=TaskView.from_record(task),
        )

    return app


app = create_app()
