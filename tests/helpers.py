"""测试辅助：配置构造与内存 ASGI 客户端。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import httpx

from app.config import AppConfig
from app.main import create_app

AUTH_HEADERS = {"Authorization": "Bearer test-token"}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def build_config(**overrides: Any) -> AppConfig:
    data: dict[str, Any] = {
        "server": {"apiToken": "test-token"},
        "jenkins": {
            "environments": {
                "dev": {
                    "baseUrl": "http://jenkins.test",
                    "username": "user",
                    "password": "token",
                }
            }
        },
        "queue": {
            "maxSize": 10,
            "queueTimeoutSeconds": 5,
            "buildTimeoutSeconds": 5,
            "pollIntervalSeconds": 0.01,
            "consoleTailLines": 5,
            "taskHistory": 50,
        },
        "wecom": {"enabled": False},
    }
    return AppConfig.model_validate(deep_merge(data, overrides))


@asynccontextmanager
async def running_app(config: AppConfig) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(config)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            yield client
