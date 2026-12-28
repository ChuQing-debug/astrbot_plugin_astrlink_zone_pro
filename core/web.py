"""插件 Web API 响应封套辅助。

统一输出 `{"ok": true, "data": ...}` 与
`{"ok": false, "code": "...", "message": "...", "error": {"code": "...", "message": "..."}}`
封套，避免各 handler 手工拼接导致格式不一致。
"""

from __future__ import annotations

from typing import Any

from astrbot.api.web import json_response


def ok_response(data: Any, *, status_code: int = 200) -> Any:
    """返回成功封套。"""
    return json_response({"ok": True, "data": data}, status_code=status_code)


def error_response(code: str, message: str, *, status_code: int = 400) -> Any:
    """返回失败封套：同时提供顶层 code/message 与嵌套 error 对象。"""
    error = {"code": code, "message": message}
    payload = {
        "ok": False,
        "code": code,
        "message": message,
        "error": error,
    }
    return json_response(payload, status_code=status_code)
