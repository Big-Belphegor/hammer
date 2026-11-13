"""企业微信群机器人通知。"""

from __future__ import annotations

import asyncio
import logging

import httpx

from .config import WeComConfig
from .models import TaskRecord, TaskStatus

logger = logging.getLogger(__name__)

MAX_CONTENT_BYTES = 4000

_STATUS_STYLE: dict[TaskStatus, tuple[str, str]] = {
    TaskStatus.SUCCESS: ("SUCCESS", "info"),
    TaskStatus.FAILED: ("FAILED", "warning"),
    TaskStatus.ABORTED: ("ABORTED", "warning"),
    TaskStatus.TIMEOUT: ("TIMEOUT", "warning"),
    TaskStatus.UNKNOWN: ("UNKNOWN", "warning"),
    TaskStatus.ERROR: ("ERROR", "warning"),
    TaskStatus.INTERRUPTED: ("INTERRUPTED", "warning"),
    TaskStatus.CANCELLED: ("CANCELLED", "comment"),
}


def truncate_bytes(text: str, limit: int) -> str:
    """按 UTF-8 字节数截断，保证不超过企业微信 markdown 上限。"""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[: limit - 3].decode("utf-8", errors="ignore") + "..."


def _format_duration(duration_ms: int | None) -> str:
    if duration_ms is None:
        return "-"
    if duration_ms < 1000:
        return f"{duration_ms}ms"
    return f"{duration_ms / 1000:.1f}s"


class WeComNotifier:
    def __init__(self, client: httpx.AsyncClient, config: WeComConfig) -> None:
        self._client = client
        self._config = config

    async def send_task_result(self, task: TaskRecord) -> bool:
        if not self._config.enabled:
            return True

        payload = {
            "msgtype": "markdown",
            "markdown": {"content": self._render(task)},
        }
        attempts = 1 + max(0, self._config.retry)
        for attempt in range(attempts):
            try:
                response = await self._client.post(
                    self._config.webhook,
                    json=payload,
                    timeout=self._config.timeout_seconds,
                )
                body = response.json()
                if response.status_code == 200 and body.get("errcode") == 0:
                    return True
                logger.warning(
                    "企业微信通知被拒绝：HTTP %s，响应 %s",
                    response.status_code,
                    body,
                )
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("企业微信通知发送异常：%s", exc)
            if attempt + 1 < attempts:
                await asyncio.sleep(0.2 * (attempt + 1))
        return False

    # ------------------------------------------------------------------ 渲染

    def _render(self, task: TaskRecord) -> str:
        label, color = _STATUS_STYLE.get(task.status, (task.status.value, "comment"))
        build_label = f"#{task.build_number}" if task.build_number else "-"
        lines = [
            "**Jenkins 构建通知**",
            f"> 环境：{task.environment}",
            f"> Job：{task.job_name}",
            f"> 方式：{task.mode.value}",
            f"> 构建号：{build_label}",
            f'> 结果：<font color="{color}">{label}</font>',
            f"> 耗时：{_format_duration(self._duration_ms(task))}",
        ]
        if task.parameters:
            lines.append(f"> 参数：{self._format_parameters(task.parameters)}")
        if task.delay_seconds:
            lines.append(f"> 延迟：{task.delay_seconds}s")
        if task.build_url:
            lines.append(f"> 链接：[查看构建]({task.build_url})")
        if task.failure is not None:
            lines.append(f"> 原因：{task.failure.reason or task.failure.result}")
            tail = task.failure.console_tail[-15:]
            if tail:
                lines.append("> 日志尾：")
                lines.append("```\n" + "\n".join(tail) + "\n```")
        return truncate_bytes("\n".join(lines), MAX_CONTENT_BYTES)

    @staticmethod
    def _duration_ms(task: TaskRecord) -> int | None:
        if task.started_at is None:
            return None
        end = task.finished_at
        if end is None:
            return None
        return max(0, int((end - task.started_at).total_seconds() * 1000))

    @staticmethod
    def _format_parameters(parameters: dict[str, str]) -> str:
        pairs = [f"{key}={value[:80]}" for key, value in parameters.items()]
        return "，".join(pairs)
