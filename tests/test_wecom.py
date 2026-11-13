"""企业微信通知渲染与发送测试。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import httpx
import pytest
import respx

from app.config import WeComConfig
from app.models import FailureInfo, TaskRecord, TaskStatus, TriggerMode
from app.wecom import MAX_CONTENT_BYTES, WeComNotifier, truncate_bytes

WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test"
WEBHOOK_API = r"https://qyapi\.weixin\.qq\.com/cgi-bin/webhook/send.*"


def make_task(status: TaskStatus = TaskStatus.SUCCESS) -> TaskRecord:
    started = datetime(2026, 11, 12, 14, 30, 0)
    return TaskRecord(
        task_id="T-1",
        environment="dev",
        job_name="order/deploy-service",
        mode=TriggerMode.BUILD_WITH_PARAMETERS,
        parameters={"BRANCH": "release/1.2"},
        status=status,
        build_number=128,
        build_url="http://jenkins.test/job/order/job/deploy-service/128/",
        started_at=started,
        finished_at=started + timedelta(seconds=57),
    )


async def test_sends_markdown_to_webhook() -> None:
    config = WeComConfig(enabled=True, webhook=WEBHOOK, timeout_seconds=1, retry=0)
    task = make_task()

    async with httpx.AsyncClient() as client:
        notifier = WeComNotifier(client, config)
        with respx.mock(assert_all_called=False) as router:
            route = router.post(url__regex=WEBHOOK_API).mock(
                return_value=httpx.Response(200, json={"errcode": 0})
            )

            assert await notifier.send_task_result(task) is True

            request = route.calls.last.request
            payload = json.loads(request.content)

    content = payload["markdown"]["content"]
    assert payload["msgtype"] == "markdown"
    assert "SUCCESS" in content
    assert "#128" in content
    assert "release/1.2" in content
    assert "[查看构建]" in content
    assert "57.0s" in content


async def test_failure_message_contains_reason_and_tail() -> None:
    config = WeComConfig(enabled=True, webhook=WEBHOOK, timeout_seconds=1, retry=0)
    task = make_task(TaskStatus.FAILED)
    task.failure = FailureInfo(
        result="FAILURE", reason="script returned exit code 1", console_tail=["boom"]
    )

    async with httpx.AsyncClient() as client:
        notifier = WeComNotifier(client, config)
        with respx.mock(assert_all_called=False) as router:
            route = router.post(url__regex=WEBHOOK_API).mock(
                return_value=httpx.Response(200, json={"errcode": 0})
            )

            await notifier.send_task_result(task)

            content = json.loads(route.calls.last.request.content)["markdown"]["content"]

    assert "FAILED" in content
    assert "script returned exit code 1" in content
    assert "boom" in content


async def test_disabled_notifier_skips_request() -> None:
    config = WeComConfig(enabled=False, webhook="")
    task = make_task()

    async with httpx.AsyncClient() as client:
        notifier = WeComNotifier(client, config)
        with respx.mock(assert_all_called=False) as router:
            route = router.post(url__regex=WEBHOOK_API).mock(
                return_value=httpx.Response(200, json={"errcode": 0})
            )

            assert await notifier.send_task_result(task) is True
            assert route.call_count == 0


async def test_http_failure_is_swallowed() -> None:
    config = WeComConfig(enabled=True, webhook=WEBHOOK, timeout_seconds=1, retry=0)
    task = make_task()

    async with httpx.AsyncClient() as client:
        notifier = WeComNotifier(client, config)
        with respx.mock(assert_all_called=False) as router:
            router.post(url__regex=WEBHOOK_API).mock(
                return_value=httpx.Response(200, json={"errcode": 93000})
            )

            assert await notifier.send_task_result(task) is False


async def test_network_error_is_swallowed() -> None:
    config = WeComConfig(enabled=True, webhook=WEBHOOK, timeout_seconds=1, retry=0)
    task = make_task()

    async with httpx.AsyncClient() as client:
        notifier = WeComNotifier(client, config)
        with respx.mock(assert_all_called=False) as router:
            router.post(url__regex=WEBHOOK_API).mock(
                side_effect=httpx.ConnectError("boom")
            )

            assert await notifier.send_task_result(task) is False


def test_truncate_bytes_keeps_utf8_boundary() -> None:
    text = "构" * 2000

    truncated = truncate_bytes(text, 100)

    assert len(truncated.encode("utf-8")) <= 100
    assert truncated.endswith("...")


async def test_long_message_respects_wecom_limit() -> None:
    config = WeComConfig(enabled=True, webhook=WEBHOOK)
    task = make_task(TaskStatus.FAILED)
    task.parameters = {f"KEY_{index}": "值" * 100 for index in range(30)}
    task.failure = FailureInfo(
        result="FAILURE", reason="reason", console_tail=["日志" * 200] * 50
    )

    async with httpx.AsyncClient() as client:
        content = WeComNotifier(client, config)._render(task)

    assert len(content.encode("utf-8")) <= MAX_CONTENT_BYTES
