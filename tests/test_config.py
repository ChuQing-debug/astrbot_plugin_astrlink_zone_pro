"""配置校验单元测试。"""

from __future__ import annotations

import pytest


def test_load_config_ok(plugin_modules, base_config):
    cfg = plugin_modules.config.load_config(base_config)
    assert cfg.tool_timeout_sec == 5
    assert cfg.max_poll_wait_sec == 1


@pytest.mark.parametrize("raw", [{}, None, {"legacy": "ignored"}, {"tool_timeout_sec": ""}])
def test_load_config_defaults_and_ignores_missing_or_legacy(plugin_modules, raw):
    cfg = plugin_modules.config.load_config(raw)
    assert cfg.tool_timeout_sec == 45
    assert cfg.max_poll_wait_sec == 20


def test_load_config_accepts_string_ints(plugin_modules):
    cfg = plugin_modules.config.load_config(
        {"tool_timeout_sec": "120", "max_poll_wait_sec": "30"}
    )
    assert cfg.tool_timeout_sec == 120
    assert cfg.max_poll_wait_sec == 30


@pytest.mark.parametrize("value", [4, 121, 0, -5])
def test_tool_timeout_range(plugin_modules, base_config, value):
    base_config["tool_timeout_sec"] = value
    with pytest.raises(plugin_modules.config.ConfigError):
        plugin_modules.config.load_config(base_config)


@pytest.mark.parametrize("value", [0, 31, -1, 100])
def test_max_poll_wait_range(plugin_modules, base_config, value):
    base_config["max_poll_wait_sec"] = value
    with pytest.raises(plugin_modules.config.ConfigError):
        plugin_modules.config.load_config(base_config)


@pytest.mark.parametrize("field", ["tool_timeout_sec", "max_poll_wait_sec"])
@pytest.mark.parametrize("value", ["abc", True, 5.5, {"x": 1}])
def test_non_integer_values(plugin_modules, base_config, field, value):
    base_config[field] = value
    with pytest.raises(plugin_modules.config.ConfigError):
        plugin_modules.config.load_config(base_config)


def test_config_error_message_is_safe(plugin_modules, base_config):
    base_config["tool_timeout_sec"] = 999
    with pytest.raises(plugin_modules.config.ConfigError) as excinfo:
        plugin_modules.config.load_config(base_config)
    text = str(excinfo.value)
    assert "tool_timeout_sec" in text
    assert "本地服务" not in text
    assert "base_url" not in text
    assert "token" not in text.lower()
