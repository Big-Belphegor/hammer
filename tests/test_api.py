"""HTTP 接口测试。"""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from tests.helpers import AUTH_HEADERS, build_config, running_app

JOB_API = r"http://jenkins\.test/job/dev-svc/api/json.*"
BUILD_API = r"http://jenkins\.test/job/dev-svc/build$"
QUEUE_API = r"http://jenkins\.test/queue/item/9/api/json.*"
BUILD_STATUS_API = r"http://jenkins\.test/job/dev-svc/5/api/json.*"


async def poll_task(client: httpx.AsyncClient, task_id: str, timeout: float = 3.0) -> dict:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        response = await client.get(f"/api/v1/tasks/{task_id}", headers=AUTH_HEADERS)
        payload = response.json()["data"]
        if payload["status"] in {"SUCCESS", "FAILED", "TIMEOUT", "ERROR", "ABORTED"}:
            return payload
        await asyncio.sleep(0.02)
    raise AssertionError("任务未在超时内进入终态")


async def test_requires_bearer_token() -> None:
    async with running_app(build_config()) as client:
        response = await client.get("/api/v1/environments")

    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHORIZED"


async def test_rejects_wrong_token() -> None:
    async with running_app(build_config()) as client:
        response = await client.get(
            "/api/v1/environments", headers={"Authorization": "Bearer wrong"}
        )

    assert response.status_code == 401


async def test_unknown_environment_returns_400() -> None:
    payload = {
        "environment": "nope",
        "jobName": "dev-svc",
        "mode": "BUILD",
    }
    async with running_app(build_config()) as client:
        response = await client.post(
            "/api/v1/jenkins/builds", headers=AUTH_HEADERS, json=payload
        )

    assert response.status_code == 400
    assert response.json()["code"] == "ENV_NOT_FOUND"


async def test_mode_matrix_is_enforced() -> None:
    payload = {
        "environment": "dev",
        "jobName": "dev-svc",
        "mode": "BUILD",
        "parameters": {"BRANCH": "main"},
    }
    async with running_app(build_config()) as client:
        response = await client.post(
            "/api/v1/jenkins/builds", headers=AUTH_HEADERS, json=payload
        )

    assert response.status_code == 400
    body = response.json()
    assert body["code"] == "PARAM_INVALID"
    assert body["data"]["field"] == "parameters"


async def test_missing_delay_for_delayed_build() -> None:
    payload = {
        "environment": "dev",
        "jobName": "dev-svc",
        "mode": "DELAYED_BUILD",
    }
    async with running_app(build_config()) as client:
        response = await client.post(
            "/api/v1/jenkins/builds", headers=AUTH_HEADERS, json=payload
        )

    assert response.status_code == 400
    assert response.json()["data"]["field"] == "delaySeconds"


async def test_unknown_job_returns_404() -> None:
    async with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=JOB_API).mock(return_value=httpx.Response(404))
        async with running_app(build_config()) as client:
            response = await client.post(
                "/api/v1/jenkins/builds",
                headers=AUTH_HEADERS,
                json={"environment": "dev", "jobName": "dev-svc", "mode": "BUILD"},
            )

    assert response.status_code == 404
    assert response.json()["code"] == "JOB_NOT_FOUND"


async def test_accepts_task_and_completes_it() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=JOB_API).mock(
            return_value=httpx.Response(200, json={"name": "dev-svc"})
        )
        router.post(url__regex=BUILD_API).mock(
            return_value=httpx.Response(201, headers={"Location": "/queue/item/9/"})
        )
        router.get(url__regex=QUEUE_API).mock(
            return_value=httpx.Response(200, json={"executable": {"number": 5}})
        )
        router.get(url__regex=BUILD_STATUS_API).mock(
            return_value=httpx.Response(
                200,
                json={
                    "number": 5,
                    "building": False,
                    "result": "SUCCESS",
                    "duration": 1500,
                    "url": "http://jenkins.test/job/dev-svc/5/",
                },
            )
        )

        async with running_app(build_config()) as client:
            response = await client.post(
                "/api/v1/jenkins/builds",
                headers=AUTH_HEADERS,
                json={"environment": "dev", "jobName": "dev-svc", "mode": "BUILD"},
            )

            assert response.status_code == 202
            body = response.json()
            assert body["code"] == "0"
            assert body["data"]["status"] == "QUEUED"
            assert body["data"]["position"] == 1

            task = await poll_task(client, body["data"]["taskId"])

    assert task["status"] == "SUCCESS"
    assert task["buildNumber"] == 5
    assert task["buildUrl"] == "http://jenkins.test/job/dev-svc/5/"
    assert task["durationMs"] is not None


async def test_csrf_denied_trigger_surfaces_crumb_reason() -> None:
    """线上事故回归：Jenkins 开着 CSRF 时，403 要落成可读的 crumb 原因，而不是「认证失败」。"""
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=JOB_API).mock(
            return_value=httpx.Response(200, json={"name": "dev-svc"})
        )
        router.post(url__regex=BUILD_API).mock(
            return_value=httpx.Response(
                403, text="No valid crumb was included in the request"
            )
        )

        async with running_app(build_config()) as client:
            response = await client.post(
                "/api/v1/jenkins/builds",
                headers=AUTH_HEADERS,
                json={"environment": "dev", "jobName": "dev-svc", "mode": "BUILD"},
            )
            assert response.status_code == 202
            task = await poll_task(client, response.json()["data"]["taskId"])

    assert task["status"] == "ERROR"
    assert task["buildNumber"] is None
    assert task["failure"]["result"] == "JENKINS_UNAUTHORIZED"
    assert "CSRF" in task["failure"]["reason"]


async def test_task_not_found() -> None:
    async with running_app(build_config()) as client:
        response = await client.get("/api/v1/tasks/T-missing", headers=AUTH_HEADERS)

    assert response.status_code == 404
    assert response.json()["code"] == "TASK_NOT_FOUND"


async def test_lists_environments() -> None:
    async with running_app(build_config()) as client:
        response = await client.get("/api/v1/environments", headers=AUTH_HEADERS)

    assert response.status_code == 200
    names = [item["name"] for item in response.json()["data"]["environments"]]
    assert names == ["dev"]


async def test_queue_full_returns_429() -> None:
    config = build_config(queue={"maxSize": 1})
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=JOB_API).mock(
            return_value=httpx.Response(200, json={"name": "dev-svc"})
        )
        router.post(url__regex=BUILD_API).mock(
            return_value=httpx.Response(201, headers={"Location": "/queue/item/9/"})
        )
        router.get(url__regex=QUEUE_API).mock(
            return_value=httpx.Response(200, json={"why": "waiting"})
        )

        async with running_app(config) as client:
            first = await client.post(
                "/api/v1/jenkins/builds",
                headers=AUTH_HEADERS,
                json={"environment": "dev", "jobName": "dev-svc", "mode": "BUILD"},
            )
            # 消费者取走第一条后会阻塞在排队轮询上，等待队列腾出空位再提交第二条
            second = await client.post(
                "/api/v1/jenkins/builds",
                headers=AUTH_HEADERS,
                json={"environment": "dev", "jobName": "dev-svc", "mode": "BUILD"},
            )
            for _ in range(50):
                if second.status_code == 202:
                    break
                await asyncio.sleep(0.02)
                second = await client.post(
                    "/api/v1/jenkins/builds",
                    headers=AUTH_HEADERS,
                    json={"environment": "dev", "jobName": "dev-svc", "mode": "BUILD"},
                )
            third = await client.post(
                "/api/v1/jenkins/builds",
                headers=AUTH_HEADERS,
                json={"environment": "dev", "jobName": "dev-svc", "mode": "BUILD"},
            )

    assert first.status_code == 202
    assert second.status_code == 202
    assert third.status_code == 429
    assert third.json()["code"] == "QUEUE_FULL"
