"""插件配置解析与校验。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

DEFAULT_TOOL_TIMEOUT = 45
MIN_TOOL_TIMEOUT = 5
MAX_TOOL_TIMEOUT = 120

DEFAULT_MAX_POLL_WAIT = 20
MIN_MAX_POLL_WAIT = 1
MAX_MAX_POLL_WAIT = 30


class ConfigError(ValueError):
    """配置非法；错误信息不包含任何敏感值。"""


@dataclass(frozen=True)
class PluginConfig:
    tool_timeout_sec: int
    max_poll_wait_sec: int


def _as_int(value: object, default: int) -> int | None:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return int(text)
        except ValueError:
            return None
    return None


def load_config(raw: Mapping[str, object] | None) -> PluginConfig:
    """从 AstrBot 配置字典读取并校验插件配置；缺失项回退默认值，非法值抛 ConfigError。"""
    data: Mapping[str, object] = raw if isinstance(raw, Mapping) else {}

    tool_timeout = _as_int(data.get("tool_timeout_sec"), DEFAULT_TOOL_TIMEOUT)
    if tool_timeout is None:
        raise ConfigError("tool_timeout_sec 必须是整数")
    if not MIN_TOOL_TIMEOUT <= tool_timeout <= MAX_TOOL_TIMEOUT:
        raise ConfigError(
            f"tool_timeout_sec 必须在 {MIN_TOOL_TIMEOUT}~{MAX_TOOL_TIMEOUT} 秒之间"
        )

    max_poll_wait = _as_int(data.get("max_poll_wait_sec"), DEFAULT_MAX_POLL_WAIT)
    if max_poll_wait is None:
        raise ConfigError("max_poll_wait_sec 必须是整数")
    if not MIN_MAX_POLL_WAIT <= max_poll_wait <= MAX_MAX_POLL_WAIT:
        raise ConfigError(
            f"max_poll_wait_sec 必须在 {MIN_MAX_POLL_WAIT}~{MAX_MAX_POLL_WAIT} 秒之间"
        )

    return PluginConfig(
        tool_timeout_sec=tool_timeout,
        max_poll_wait_sec=max_poll_wait,
    )
