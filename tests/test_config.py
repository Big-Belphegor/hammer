"""配置加载测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.config import ConfigError, load_config


def config_payload() -> dict:
    return {
        "server": {"apiToken": "token"},
        "jenkins": {
            "environments": {
                "dev": {
                    "baseUrl": "http://jenkins.test",
                    "username": "user",
                    "password": "plain-password",
                }
            }
        },
        "wecom": {"enabled": False},
    }


def write_config(directory: Path, payload: dict) -> Path:
    path = directory / "config.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_loads_defaults_and_environment(config_dir: Path) -> None:
    config = load_config(write_config(config_dir, config_payload()))

    environment = config.jenkins.environments["dev"]
    assert environment.base_url == "http://jenkins.test"
    assert environment.password == "plain-password"
    assert environment.crumb_issuer is False
    assert environment.verify_ssl is True
    assert environment.connect_timeout_seconds == 3
    assert config.queue.max_size == 100
    assert config.queue.poll_interval_seconds == 3


def test_substitutes_environment_variables(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JENKINS_PASSWORD", "secret-password")
    payload = config_payload()
    payload["jenkins"]["environments"]["dev"]["password"] = "${JENKINS_PASSWORD}"

    config = load_config(write_config(config_dir, payload))

    assert config.jenkins.environments["dev"].password == "secret-password"


def test_missing_environment_variable_fails(config_dir: Path) -> None:
    payload = config_payload()
    payload["jenkins"]["environments"]["dev"]["password"] = "${MISSING_JENKINS_PASSWORD}"

    with pytest.raises(ConfigError, match="MISSING_JENKINS_PASSWORD"):
        load_config(write_config(config_dir, payload))


def test_missing_file_fails(config_dir: Path) -> None:
    with pytest.raises(ConfigError, match="配置文件不存在"):
        load_config(config_dir / "nope.json")


def test_invalid_json_fails(config_dir: Path) -> None:
    path = config_dir / "config.json"
    path.write_text("{not-json", encoding="utf-8")

    with pytest.raises(ConfigError, match="不是合法 JSON"):
        load_config(path)


def test_unknown_field_fails(config_dir: Path) -> None:
    payload = config_payload()
    payload["jenkins"]["environments"]["dev"]["baseURL"] = "typo"

    with pytest.raises(ConfigError, match="配置校验失败"):
        load_config(write_config(config_dir, payload))


def test_wecom_requires_webhook_when_enabled(config_dir: Path) -> None:
    payload = config_payload()
    payload["wecom"] = {"enabled": True, "webhook": ""}

    with pytest.raises(ConfigError, match="webhook"):
        load_config(write_config(config_dir, payload))


def test_empty_environments_rejected(config_dir: Path) -> None:
    payload = config_payload()
    payload["jenkins"]["environments"] = {}

    with pytest.raises(ConfigError, match="至少配置一个环境"):
        load_config(write_config(config_dir, payload))


def test_base_url_must_be_http(config_dir: Path) -> None:
    payload = config_payload()
    payload["jenkins"]["environments"]["dev"]["baseUrl"] = "jenkins.test"

    with pytest.raises(ConfigError, match="baseUrl"):
        load_config(write_config(config_dir, payload))
