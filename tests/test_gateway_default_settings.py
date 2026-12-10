"""Gateway 开关（gateway_enabled / APP_GATEWAY_ENABLED）解析与回灌回归。"""

from __future__ import annotations

import os

from backend.services import config_mixins, runtime_settings


def test_get_gateway_enabled_precedence(monkeypatch):
    monkeypatch.delenv("APP_GATEWAY_ENABLED", raising=False)
    monkeypatch.setattr(runtime_settings, "_global_settings", lambda: {})
    assert runtime_settings.get_gateway_enabled() is True

    monkeypatch.setenv("APP_GATEWAY_ENABLED", "false")
    assert runtime_settings.get_gateway_enabled() is False

    # 面板全局设置优先于环境变量
    monkeypatch.setattr(
        runtime_settings, "_global_settings", lambda: {"gateway_enabled": True}
    )
    assert runtime_settings.get_gateway_enabled() is True

    monkeypatch.setattr(
        runtime_settings, "_global_settings", lambda: {"gateway_enabled": "off"}
    )
    assert runtime_settings.get_gateway_enabled() is False

    # 非法值回退默认（开启），不阻断执行
    monkeypatch.setattr(
        runtime_settings, "_global_settings", lambda: {"gateway_enabled": "banana"}
    )
    assert runtime_settings.get_gateway_enabled() is True

    # 非 dict 配置 / 空值视为未设置，回退环境变量
    monkeypatch.setattr(runtime_settings, "_global_settings", lambda: None)
    monkeypatch.setenv("APP_GATEWAY_ENABLED", "false")
    assert runtime_settings.get_gateway_enabled() is False
    monkeypatch.setattr(
        runtime_settings, "_global_settings", lambda: {"gateway_enabled": "  "}
    )
    assert runtime_settings.get_gateway_enabled() is False
    monkeypatch.delenv("APP_GATEWAY_ENABLED", raising=False)
    assert runtime_settings.get_gateway_enabled() is True


def test_normalize_gateway_blank_value_is_treated_as_unset():
    # 空值/None/非法值不落成 False，避免导入脏值静默关闭默认开启的网关
    for blank in (None, " ", "enabled", "banana"):
        normalized = config_mixins.normalize_global_settings({"gateway_enabled": blank})
        assert "gateway_enabled" not in normalized
    assert (
        config_mixins.normalize_global_settings({"gateway_enabled": "no"})[
            "gateway_enabled"
        ]
        is False
    )


def test_normalize_and_env_sync_gateway_switch(monkeypatch):
    assert (
        config_mixins.normalize_global_settings({"gateway_enabled": "off"})[
            "gateway_enabled"
        ]
        is False
    )
    assert (
        config_mixins.normalize_global_settings({"gateway_enabled": "1"})[
            "gateway_enabled"
        ]
        is True
    )

    monkeypatch.delenv("APP_GATEWAY_ENABLED", raising=False)
    config_mixins.apply_global_settings_to_env({"gateway_enabled": False})
    assert os.environ["APP_GATEWAY_ENABLED"] == "false"
    config_mixins.apply_global_settings_to_env({"gateway_enabled": True})
    assert os.environ["APP_GATEWAY_ENABLED"] == "true"

    # 未携带该键时保留运维显式环境变量
    config_mixins.apply_global_settings_to_env({})
    assert os.environ["APP_GATEWAY_ENABLED"] == "true"
    monkeypatch.delenv("APP_GATEWAY_ENABLED", raising=False)

    # 非法值不得回灌成 false（否则会静默关闭默认开启的网关）
    config_mixins.apply_global_settings_to_env({"gateway_enabled": "banana"})
    assert "APP_GATEWAY_ENABLED" not in os.environ
