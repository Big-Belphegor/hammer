"""配置加载：单个 JSON 文件 + 环境变量占位符。"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

DEFAULT_CONFIG_PATH = "config/config.json"
_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class ConfigError(RuntimeError):
    """配置缺失或不合法，启动阶段直接失败。"""


def to_camel(value: str) -> str:
    head, *tail = value.split("_")
    return head + "".join(part.capitalize() for part in tail)


class CamelModel(BaseModel):
    """JSON 使用 camelCase，Python 侧使用 snake_case。"""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
    )


class ServerConfig(CamelModel):
    api_token: str = ""
    host: str = "0.0.0.0"
    port: int = 8000


class JenkinsEnvironmentConfig(CamelModel):
    base_url: str
    username: str = ""
    password: str = ""
    crumb_issuer: bool = False
    verify_ssl: bool = True
    connect_timeout_seconds: float = Field(default=3.0, gt=0)
    read_timeout_seconds: float = Field(default=10.0, gt=0)

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        value = value.rstrip("/")
        if not value.startswith(("http://", "https://")):
            raise ValueError("baseUrl 必须以 http:// 或 https:// 开头")
        return value


class JenkinsConfig(CamelModel):
    environments: dict[str, JenkinsEnvironmentConfig]

    @field_validator("environments")
    @classmethod
    def _check_environments(
        cls, value: dict[str, JenkinsEnvironmentConfig]
    ) -> dict[str, JenkinsEnvironmentConfig]:
        if not value:
            raise ValueError("jenkins.environments 至少配置一个环境")
        return value


class QueueConfig(CamelModel):
    max_size: int = Field(default=100, ge=1)
    queue_timeout_seconds: float = Field(default=60.0, gt=0)
    build_timeout_seconds: float = Field(default=1800.0, gt=0)
    poll_interval_seconds: float = Field(default=3.0, gt=0)
    console_tail_lines: int = Field(default=50, ge=0, le=500)
    task_history: int = Field(default=500, ge=1)


class WeComConfig(CamelModel):
    enabled: bool = True
    webhook: str = ""
    timeout_seconds: float = Field(default=3.0, gt=0)
    retry: int = Field(default=1, ge=0, le=5)


class AppConfig(CamelModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    jenkins: JenkinsConfig
    queue: QueueConfig = Field(default_factory=QueueConfig)
    wecom: WeComConfig

    @model_validator(mode="after")
    def _check_wecom(self) -> "AppConfig":
        if self.wecom.enabled and not self.wecom.webhook:
            raise ValueError("wecom.enabled=true 时必须配置 webhook")
        return self


def _substitute(value: Any, path: str) -> Any:
    """递归替换 ${VAR}，缺失变量直接失败，避免带着残缺配置启动。"""
    if isinstance(value, dict):
        return {key: _substitute(item, f"{path}.{key}") for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute(item, f"{path}[{index}]") for index, item in enumerate(value)]
    if isinstance(value, str):

        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in os.environ:
                raise ConfigError(f"环境变量 {name} 未定义（配置项 {path}）")
            return os.environ[name]

        return _ENV_PATTERN.sub(replace, value)
    return value


def load_config(path: str | Path | None = None) -> AppConfig:
    raw_path = path or os.environ.get("CONFIG_PATH", DEFAULT_CONFIG_PATH)
    file_path = Path(raw_path)
    if not file_path.is_file():
        raise ConfigError(f"配置文件不存在：{file_path}")

    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"配置文件不是合法 JSON：{exc}") from exc

    try:
        return AppConfig.model_validate(_substitute(raw, "config"))
    except ValidationError as exc:
        raise ConfigError(f"配置校验失败：{exc}") from exc
