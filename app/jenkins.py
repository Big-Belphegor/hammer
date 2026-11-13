"""Jenkins 官方 REST API 适配：三种触发方式 + 队列/构建轮询。"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from .config import AppConfig, JenkinsEnvironmentConfig
from .models import TriggerMode

QUEUE_ITEM_PATTERN = re.compile(r"/queue/item/(\d+)")
CRUMB_TTL_SECONDS = 600.0
CSRF_DENIAL_MARKERS = ("no valid crumb",)


class JenkinsError(Exception):
    """Jenkins 通信 / 协议异常基类。"""


class JenkinsUnavailable(JenkinsError):
    pass


class JenkinsUnauthorized(JenkinsError):
    """401 凭据错误，或 403 权限不足 / CSRF 校验失败。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        csrf: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.csrf = csrf


class JobNotFound(JenkinsError):
    pass


class TriggerRejected(JenkinsError):
    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"Jenkins 拒绝触发（HTTP {status_code}）：{body.strip()[:300]}")
        self.status_code = status_code
        self.body = body


class QueueCancelled(JenkinsError):
    pass


class QueueLost(JenkinsError):
    pass


class QueueTimeout(JenkinsError):
    pass


class BuildTimeout(JenkinsError):
    pass


def _is_csrf_denial(response: httpx.Response) -> bool:
    """Jenkins 的 CSRF 过滤器会返回 403 并在正文里写明缺少 crumb。"""
    try:
        body = response.text.lower()
    except Exception:  # pragma: no cover - 响应体解码异常时按普通拒绝处理
        return False
    return any(marker in body for marker in CSRF_DENIAL_MARKERS)


def _denied_error(response: httpx.Response) -> JenkinsUnauthorized:
    """把 401/403 区分成「凭据错误」「CSRF 校验失败」「权限不足」，避免一律误报认证失败。"""
    if response.status_code == 401:
        return JenkinsUnauthorized(
            "Jenkins 认证失败（HTTP 401）：账号或密码错误",
            status_code=401,
        )
    if _is_csrf_denial(response):
        return JenkinsUnauthorized(
            "Jenkins 拒绝请求（HTTP 403）：CSRF crumb 缺失或已失效。"
            "该 Jenkins 已开启 CSRF 保护，请把环境配置 crumbIssuer 设为 true",
            status_code=403,
            csrf=True,
        )
    return JenkinsUnauthorized(
        "Jenkins 拒绝请求（HTTP 403）：账号已认证，但缺少 Job/Read 或 Job/Build 权限",
        status_code=403,
    )


@dataclass(slots=True)
class BuildInfo:
    number: int
    result: str | None
    duration_ms: int | None
    url: str | None


class JenkinsClient:
    def __init__(self, client: httpx.AsyncClient, config: AppConfig) -> None:
        self._client = client
        self._config = config
        self._crumbs: dict[str, tuple[str, str, float]] = {}
        self._insecure_clients: dict[str, httpx.AsyncClient] = {}

    async def aclose(self) -> None:
        for client in self._insecure_clients.values():
            await client.aclose()
        self._insecure_clients.clear()

    def _client_for(self, environment: JenkinsEnvironmentConfig) -> httpx.AsyncClient:
        """verifySsl=false 的环境使用独立客户端，避免影响其他环境。"""
        if environment.verify_ssl:
            return self._client
        client = self._insecure_clients.get(environment.base_url)
        if client is None:
            client = httpx.AsyncClient(
                verify=False,
                headers={"User-Agent": "jenkins-trigger/0.1"},
            )
            self._insecure_clients[environment.base_url] = client
        return client

    # ------------------------------------------------------------------ 基础

    def job_url(self, environment: JenkinsEnvironmentConfig, job_name: str) -> str:
        segments = [segment for segment in job_name.split("/") if segment]
        if not segments:
            raise ValueError("jobName 不能为空")
        encoded = "/job/".join(quote(segment, safe="") for segment in segments)
        return f"{environment.base_url}/job/{encoded}"

    def _timeout(self, environment: JenkinsEnvironmentConfig) -> httpx.Timeout:
        return httpx.Timeout(
            connect=environment.connect_timeout_seconds,
            read=environment.read_timeout_seconds,
            write=environment.read_timeout_seconds,
            pool=environment.connect_timeout_seconds,
        )

    async def _send(
        self,
        method: str,
        environment: JenkinsEnvironmentConfig,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        **kwargs: object,
    ) -> httpx.Response:
        auth = (
            httpx.BasicAuth(environment.username, environment.password)
            if environment.username
            else None
        )
        try:
            response = await self._client_for(environment).request(
                method,
                url,
                auth=auth,
                headers=headers,
                timeout=self._timeout(environment),
                **kwargs,  # type: ignore[arg-type]
            )
        except httpx.TimeoutException as exc:
            raise JenkinsUnavailable(f"访问 Jenkins 超时：{url}") from exc
        except httpx.HTTPError as exc:
            raise JenkinsUnavailable(f"访问 Jenkins 失败：{exc}") from exc
        if response.status_code in (401, 403):
            raise _denied_error(response)
        return response

    async def _crumb_headers(self, environment: JenkinsEnvironmentConfig) -> dict[str, str]:
        if not environment.crumb_issuer:
            return {}
        cached = self._crumbs.get(environment.base_url)
        current = time.monotonic()
        if cached is not None and cached[2] > current:
            return {cached[0]: cached[1]}

        response = await self._send(
            "GET", environment, f"{environment.base_url}/crumbIssuer/api/json"
        )
        if response.status_code == 404:
            return {}
        if response.status_code != 200:
            raise JenkinsUnavailable(f"获取 CSRF crumb 失败（HTTP {response.status_code}）")
        try:
            payload = response.json()
        except ValueError as exc:
            raise JenkinsUnavailable("CSRF crumb 响应不是合法 JSON") from exc
        field = payload.get("crumbRequestField") or "Jenkins-Crumb"
        crumb = payload.get("crumb")
        if not crumb:
            raise JenkinsUnavailable("CSRF crumb 响应缺少 crumb 字段")
        self._crumbs[environment.base_url] = (field, crumb, current + CRUMB_TTL_SECONDS)
        return {field: crumb}

    async def _post_build(
        self,
        environment: JenkinsEnvironmentConfig,
        url: str,
        query: dict[str, str],
        data: dict[str, str] | None,
        headers: dict[str, str],
    ) -> httpx.Response:
        """触发构建；crumb 被判定失效时刷新并重试一次。

        CSRF 校验发生在 Jenkins 路由之前，请求尚未受理，重试不会产生重复构建。
        """
        try:
            return await self._send(
                "POST",
                environment,
                url,
                headers=headers,
                params=query or None,
                data=data,
                follow_redirects=False,
            )
        except JenkinsUnauthorized as exc:
            if not (exc.csrf and headers):
                raise
            self._crumbs.pop(environment.base_url, None)
            fresh = await self._crumb_headers(environment)
            return await self._send(
                "POST",
                environment,
                url,
                headers=fresh,
                params=query or None,
                data=data,
                follow_redirects=False,
            )

    # ------------------------------------------------------------------ 业务

    async def ensure_job(
        self, environment: JenkinsEnvironmentConfig, job_name: str
    ) -> None:
        response = await self._send(
            "GET", environment, f"{self.job_url(environment, job_name)}/api/json?tree=name"
        )
        if response.status_code == 200:
            return
        if response.status_code == 404:
            raise JobNotFound(f"Jenkins 中不存在 Job：{job_name}")
        raise JenkinsUnavailable(f"检查 Job 失败（HTTP {response.status_code}）")

    async def trigger(
        self,
        environment: JenkinsEnvironmentConfig,
        job_name: str,
        mode: TriggerMode,
        parameters: dict[str, str],
        delay_seconds: int | None,
    ) -> int:
        """触发构建，返回 Jenkins 队列项 ID。"""
        base_url = self.job_url(environment, job_name)
        headers = await self._crumb_headers(environment)
        query: dict[str, str] = {}
        data: dict[str, str] | None = None

        if mode is TriggerMode.BUILD:
            url = f"{base_url}/build"
        elif mode is TriggerMode.BUILD_WITH_PARAMETERS:
            url = f"{base_url}/buildWithParameters"
            data = parameters
        else:
            if parameters:
                url = f"{base_url}/buildWithParameters"
                data = parameters
            else:
                url = f"{base_url}/build"
            query["delay"] = str(delay_seconds)

        response = await self._post_build(environment, url, query, data, headers)
        if response.status_code in (200, 201, 202):
            location = response.headers.get("Location", "")
            match = QUEUE_ITEM_PATTERN.search(location)
            if match is not None:
                return int(match.group(1))
            raise JenkinsUnavailable(f"触发成功但未返回队列地址：{location or '空'}")
        if response.status_code == 404:
            raise JobNotFound(f"Jenkins 中不存在 Job：{job_name}")
        if response.status_code in (400, 409):
            raise TriggerRejected(response.status_code, response.text)
        raise JenkinsUnavailable(
            f"触发 Job 失败（HTTP {response.status_code}）：{response.text[:300]}"
        )

    async def wait_for_queue(
        self,
        environment: JenkinsEnvironmentConfig,
        queue_id: int,
        timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> int:
        """等待队列项被 Jenkins 分配构建号。"""
        url = f"{environment.base_url}/queue/item/{queue_id}/api/json"
        # tree 里的 [] 必须交给 httpx 编码：Tomcat 会以 400 拒绝请求行中的裸方括号
        tree = "id,why,cancelled,executable[number,url]"
        deadline = time.monotonic() + timeout_seconds
        last_reason = "unknown"
        while True:
            response = await self._send("GET", environment, url, params={"tree": tree})
            if response.status_code == 404:
                raise QueueLost(f"队列项 {queue_id} 不存在（可能被取消或 Jenkins 已重启）")
            if response.status_code != 200:
                raise JenkinsUnavailable(f"查询队列失败（HTTP {response.status_code}）")

            payload = response.json()
            if payload.get("cancelled"):
                raise QueueCancelled(f"队列项 {queue_id} 已被取消")
            executable = payload.get("executable") or {}
            number = executable.get("number")
            if number:
                return int(number)

            last_reason = payload.get("why") or last_reason
            if time.monotonic() >= deadline:
                raise QueueTimeout(f"排队超时（{timeout_seconds:g}s）：{last_reason}")
            await asyncio.sleep(poll_interval_seconds)

    async def wait_for_build(
        self,
        environment: JenkinsEnvironmentConfig,
        job_name: str,
        build_number: int,
        timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> BuildInfo:
        """等待构建结束并返回结果。"""
        url = (
            f"{self.job_url(environment, job_name)}/{build_number}/api/json"
            "?tree=number,result,building,duration,timestamp,url"
        )
        deadline = time.monotonic() + timeout_seconds
        while True:
            response = await self._send("GET", environment, url)
            if response.status_code == 200:
                payload = response.json()
                if not payload.get("building") and payload.get("result"):
                    return BuildInfo(
                        number=int(payload.get("number") or build_number),
                        result=payload.get("result"),
                        duration_ms=payload.get("duration"),
                        url=payload.get("url"),
                    )
            elif response.status_code != 404:
                raise JenkinsUnavailable(f"查询构建失败（HTTP {response.status_code}）")

            if time.monotonic() >= deadline:
                raise BuildTimeout(f"构建超时（{timeout_seconds:g}s）：#{build_number}")
            await asyncio.sleep(poll_interval_seconds)

    async def console_tail(
        self,
        environment: JenkinsEnvironmentConfig,
        job_name: str,
        build_number: int,
        lines: int,
    ) -> list[str]:
        """取控制台末尾若干行，失败时返回空列表。"""
        if lines <= 0:
            return []
        url = f"{self.job_url(environment, job_name)}/{build_number}/consoleText"
        response = await self._send("GET", environment, url)
        if response.status_code != 200:
            return []
        return [line[:500] for line in response.text.splitlines()[-lines:]]
