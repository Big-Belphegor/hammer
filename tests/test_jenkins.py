"""Jenkins 三种触发方式与轮询测试（respx 模拟）。"""

from __future__ import annotations

import base64
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from app.config import AppConfig, JenkinsEnvironmentConfig
from app.jenkins import (
    BuildTimeout,
    JenkinsClient,
    JenkinsUnauthorized,
    JobNotFound,
    QueueCancelled,
    QueueTimeout,
    TriggerRejected,
)
from app.models import TriggerMode


@pytest.fixture
def environment() -> JenkinsEnvironmentConfig:
    return JenkinsEnvironmentConfig(
        base_url="http://jenkins.test", username="user", password="token"
    )


@pytest.fixture
def config(environment: JenkinsEnvironmentConfig) -> AppConfig:
    return AppConfig.model_validate(
        {
            "jenkins": {
                "environments": {"dev": environment.model_dump(by_alias=True)}
            },
            "wecom": {"enabled": False},
        }
    )


@pytest.fixture
async def jenkins(config: AppConfig):
    async with httpx.AsyncClient() as client:
        yield JenkinsClient(client, config)


async def test_ensure_job_ok(jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig) -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.get(
            url__regex=r"http://jenkins\.test/job/order/job/svc/api/json.*"
        ).mock(return_value=httpx.Response(200, json={"name": "svc"}))

        await jenkins.ensure_job(environment, "order/svc")

        assert route.called


async def test_uses_username_password_basic_auth(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    expected = "Basic " + base64.b64encode(b"user:token").decode("ascii")
    with respx.mock(assert_all_called=False) as router:
        route = router.get(url__regex=r"http://jenkins\.test/job/svc/api/json.*").mock(
            return_value=httpx.Response(200, json={"name": "svc"})
        )

        await jenkins.ensure_job(environment, "svc")

        assert route.calls.last.request.headers["Authorization"] == expected


async def test_ensure_job_missing(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r"http://jenkins\.test/job/missing/api/json.*").mock(
            return_value=httpx.Response(404)
        )

        with pytest.raises(JobNotFound):
            await jenkins.ensure_job(environment, "missing")


async def test_ensure_job_unauthorized(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r"http://jenkins\.test/job/svc/api/json.*").mock(
            return_value=httpx.Response(403)
        )

        with pytest.raises(JenkinsUnauthorized):
            await jenkins.ensure_job(environment, "svc")


async def test_trigger_build_mode(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.post("http://jenkins.test/job/order/job/svc/build").mock(
            return_value=httpx.Response(
                201, headers={"Location": "http://jenkins.test/queue/item/42/"}
            )
        )

        queue_id = await jenkins.trigger(environment, "order/svc", TriggerMode.BUILD, {}, None)

        assert queue_id == 42
        assert route.calls.last.request.content == b""


async def test_trigger_build_with_parameters(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.post(
            "http://jenkins.test/job/order/job/svc/buildWithParameters"
        ).mock(
            return_value=httpx.Response(201, headers={"Location": "/queue/item/7/"})
        )

        queue_id = await jenkins.trigger(
            environment,
            "order/svc",
            TriggerMode.BUILD_WITH_PARAMETERS,
            {"BRANCH": "release/1.2", "DRY_RUN": "false"},
            None,
        )

        assert queue_id == 7
        body = parse_qs(route.calls.last.request.content.decode())
        assert body == {"BRANCH": ["release/1.2"], "DRY_RUN": ["false"]}


async def test_trigger_delayed_build(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.post(
            "http://jenkins.test/job/order/job/svc/buildWithParameters",
            params={"delay": "30"},
        ).mock(return_value=httpx.Response(201, headers={"Location": "/queue/item/8/"}))

        queue_id = await jenkins.trigger(
            environment,
            "order/svc",
            TriggerMode.DELAYED_BUILD,
            {"BRANCH": "main"},
            30,
        )

        assert queue_id == 8
        assert route.calls.last.request.url.params["delay"] == "30"


async def test_trigger_delayed_build_without_parameters(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.post(
            "http://jenkins.test/job/svc/build", params={"delay": "5"}
        ).mock(return_value=httpx.Response(201, headers={"Location": "/queue/item/9/"}))

        queue_id = await jenkins.trigger(environment, "svc", TriggerMode.DELAYED_BUILD, {}, 5)

        assert queue_id == 9
        assert route.calls.last.request.url.params["delay"] == "5"


async def test_trigger_rejected(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post("http://jenkins.test/job/svc/build").mock(
            return_value=httpx.Response(400, text="parameter missing")
        )

        with pytest.raises(TriggerRejected):
            await jenkins.trigger(environment, "svc", TriggerMode.BUILD, {}, None)


async def test_crumb_header_is_sent(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    environment = environment.model_copy(update={"crumb_issuer": True})
    with respx.mock(assert_all_called=False) as router:
        router.get("http://jenkins.test/crumbIssuer/api/json").mock(
            return_value=httpx.Response(
                200, json={"crumb": "abc123", "crumbRequestField": "Jenkins-Crumb"}
            )
        )
        route = router.post("http://jenkins.test/job/svc/build").mock(
            return_value=httpx.Response(201, headers={"Location": "/queue/item/1/"})
        )

        await jenkins.trigger(environment, "svc", TriggerMode.BUILD, {}, None)

        assert route.calls.last.request.headers["Jenkins-Crumb"] == "abc123"


async def test_csrf_denial_is_reported_as_crumb_problem(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    """403 不能笼统报成「认证失败」：缺 crumb 时给出可操作的提示。"""
    with respx.mock(assert_all_called=False) as router:
        router.post("http://jenkins.test/job/svc/build").mock(
            return_value=httpx.Response(
                403, text="<html>No valid crumb was included in the request</html>"
            )
        )

        with pytest.raises(JenkinsUnauthorized) as excinfo:
            await jenkins.trigger(environment, "svc", TriggerMode.BUILD, {}, None)

    assert "CSRF" in str(excinfo.value)
    assert "crumbIssuer" in str(excinfo.value)
    assert "认证失败" not in str(excinfo.value)
    assert excinfo.value.status_code == 403
    assert excinfo.value.csrf is True


async def test_403_permission_denied_is_not_labelled_auth_failure(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post("http://jenkins.test/job/svc/build").mock(
            return_value=httpx.Response(403, text="<html>Access Denied</html>")
        )

        with pytest.raises(JenkinsUnauthorized) as excinfo:
            await jenkins.trigger(environment, "svc", TriggerMode.BUILD, {}, None)

    assert "权限" in str(excinfo.value)
    assert excinfo.value.csrf is False


async def test_401_reports_credential_error(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post("http://jenkins.test/job/svc/build").mock(
            return_value=httpx.Response(401)
        )

        with pytest.raises(JenkinsUnauthorized, match="401"):
            await jenkins.trigger(environment, "svc", TriggerMode.BUILD, {}, None)


async def test_stale_crumb_is_refreshed_and_retried(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    environment = environment.model_copy(update={"crumb_issuer": True})
    with respx.mock(assert_all_called=False) as router:
        crumb_route = router.get("http://jenkins.test/crumbIssuer/api/json").mock(
            side_effect=[
                httpx.Response(
                    200, json={"crumb": "stale", "crumbRequestField": "Jenkins-Crumb"}
                ),
                httpx.Response(
                    200, json={"crumb": "fresh", "crumbRequestField": "Jenkins-Crumb"}
                ),
            ]
        )
        build_route = router.post("http://jenkins.test/job/svc/build").mock(
            side_effect=[
                httpx.Response(403, text="No valid crumb was included in the request"),
                httpx.Response(201, headers={"Location": "/queue/item/11/"}),
            ]
        )

        queue_id = await jenkins.trigger(environment, "svc", TriggerMode.BUILD, {}, None)

    assert queue_id == 11
    assert crumb_route.call_count == 2
    assert build_route.calls[0].request.headers["Jenkins-Crumb"] == "stale"
    assert build_route.calls[1].request.headers["Jenkins-Crumb"] == "fresh"


async def test_crumb_retry_happens_at_most_once(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    environment = environment.model_copy(update={"crumb_issuer": True})
    with respx.mock(assert_all_called=False) as router:
        router.get("http://jenkins.test/crumbIssuer/api/json").mock(
            return_value=httpx.Response(
                200, json={"crumb": "always-invalid", "crumbRequestField": "Jenkins-Crumb"}
            )
        )
        build_route = router.post("http://jenkins.test/job/svc/build").mock(
            return_value=httpx.Response(
                403, text="No valid crumb was included in the request"
            )
        )

        with pytest.raises(JenkinsUnauthorized):
            await jenkins.trigger(environment, "svc", TriggerMode.BUILD, {}, None)

    assert build_route.call_count == 2


async def test_wait_for_queue(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r"http://jenkins\.test/queue/item/42/api/json.*").mock(
            side_effect=[
                httpx.Response(200, json={"id": 42, "why": "waiting for executor"}),
                httpx.Response(200, json={"id": 42, "executable": {"number": 7}}),
            ]
        )

        number = await jenkins.wait_for_queue(
            environment, 42, timeout_seconds=1, poll_interval_seconds=0.01
        )

        assert number == 7


async def test_wait_for_queue_encodes_tree_brackets(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    """tree 中的 [] 必须编码：Tomcat 对请求行里的裸方括号直接返回 400。"""
    with respx.mock(assert_all_called=False) as router:
        route = router.get(url__regex=r"http://jenkins\.test/queue/item/42/api/json.*").mock(
            return_value=httpx.Response(200, json={"executable": {"number": 7}})
        )

        number = await jenkins.wait_for_queue(
            environment, 42, timeout_seconds=1, poll_interval_seconds=0.01
        )

    assert number == 7
    request = route.calls.last.request
    assert request.url.params["tree"] == "id,why,cancelled,executable[number,url]"
    assert "executable%5Bnumber%2Curl%5D" in str(request.url)


async def test_wait_for_queue_cancelled(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r"http://jenkins\.test/queue/item/42/api/json.*").mock(
            return_value=httpx.Response(200, json={"id": 42, "cancelled": True})
        )

        with pytest.raises(QueueCancelled):
            await jenkins.wait_for_queue(
                environment, 42, timeout_seconds=1, poll_interval_seconds=0.01
            )


async def test_wait_for_queue_timeout(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r"http://jenkins\.test/queue/item/42/api/json.*").mock(
            return_value=httpx.Response(200, json={"id": 42, "why": "waiting"})
        )

        with pytest.raises(QueueTimeout):
            await jenkins.wait_for_queue(
                environment, 42, timeout_seconds=0.05, poll_interval_seconds=0.01
            )


async def test_wait_for_build(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r"http://jenkins\.test/job/order/job/svc/7/api/json.*").mock(
            side_effect=[
                httpx.Response(200, json={"number": 7, "building": True}),
                httpx.Response(
                    200,
                    json={
                        "number": 7,
                        "building": False,
                        "result": "SUCCESS",
                        "duration": 1234,
                        "url": "http://jenkins.test/job/order/job/svc/7/",
                    },
                ),
            ]
        )

        info = await jenkins.wait_for_build(
            environment, "order/svc", 7, timeout_seconds=1, poll_interval_seconds=0.01
        )

        assert info.result == "SUCCESS"
        assert info.duration_ms == 1234


async def test_wait_for_build_timeout(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r"http://jenkins\.test/job/svc/7/api/json.*").mock(
            return_value=httpx.Response(200, json={"number": 7, "building": True})
        )

        with pytest.raises(BuildTimeout):
            await jenkins.wait_for_build(
                environment, "svc", 7, timeout_seconds=0.05, poll_interval_seconds=0.01
            )


async def test_console_tail(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    text = "\n".join(f"line-{index}" for index in range(100))
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r"http://jenkins\.test/job/svc/7/consoleText.*").mock(
            return_value=httpx.Response(200, text=text)
        )

        tail = await jenkins.console_tail(environment, "svc", 7, 3)

        assert tail == ["line-97", "line-98", "line-99"]


async def test_job_url_encodes_segments(jenkins: JenkinsClient) -> None:
    from app.config import JenkinsEnvironmentConfig as EnvConfig

    environment = EnvConfig(base_url="http://jenkins.test", username="u", password="t")

    assert (
        jenkins.job_url(environment, "folder/with space/job")
        == "http://jenkins.test/job/folder/job/with%20space/job/job"
    )


async def test_insecure_environment_uses_dedicated_client(
    jenkins: JenkinsClient, environment: JenkinsEnvironmentConfig
) -> None:
    insecure = environment.model_copy(update={"verify_ssl": False})

    assert jenkins._client_for(insecure) is not jenkins._client
    assert jenkins._client_for(insecure) is jenkins._client_for(insecure)
    await jenkins.aclose()
