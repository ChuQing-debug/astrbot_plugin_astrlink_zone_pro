"""插件扩展 Web API 路由测试：路由注册、封套/状态码、长轮询往返与异常兜底。"""

from __future__ import annotations

import asyncio
import json

import pytest
from conftest import INSTANCE_ID


def _payload(response):
    return response.data


async def _wait_active(rpc):
    for _ in range(100):
        await asyncio.sleep(0)
        if rpc.is_active_poller():
            return
    raise AssertionError("poll 未进入活跃状态")


def test_web_routes_registered(plugin_factory):
    plugin, context = plugin_factory()
    routes = {entry["route"]: entry for entry in context.web_apis}
    assert set(routes) == {
        "/astrbot_plugin_astrlink_zone_pro/link/status",
        "/astrbot_plugin_astrlink_zone_pro/link/poll",
        "/astrbot_plugin_astrlink_zone_pro/link/result",
    }
    assert routes["/astrbot_plugin_astrlink_zone_pro/link/status"]["methods"] == ["GET"]
    assert routes["/astrbot_plugin_astrlink_zone_pro/link/poll"]["methods"] == ["POST"]
    assert routes["/astrbot_plugin_astrlink_zone_pro/link/result"]["methods"] == ["POST"]
    for entry in routes.values():
        assert callable(entry["handler"])
        assert entry["desc"]


@pytest.mark.asyncio
async def test_status_initial_and_poll_timeout(plugin_factory, web_request):
    plugin, _ = plugin_factory()
    status = await plugin._handle_link_status()
    assert status.status_code == 200
    assert _payload(status) == {
        "ok": True,
        "data": {
            "pluginVersion": "0.1.1",
            "pending": 0,
            "activePoller": False,
        },
    }
    assert "lastPollAt" not in _payload(status)["data"]

    web_request.reset({"waitSeconds": 1})
    loop = asyncio.get_running_loop()
    started = loop.time()
    polled = await plugin._handle_link_poll()
    assert loop.time() - started >= 0.8
    assert polled.status_code == 200
    assert _payload(polled) == {
        "ok": True,
        "data": {
            "request": None,
            "pluginVersion": "0.1.1",
            "pending": 0,
        },
    }
    status = await plugin._handle_link_status()
    data = _payload(status)["data"]
    assert data["activePoller"] is True
    assert isinstance(data["lastPollAt"], int)


@pytest.mark.asyncio
async def test_web_poll_and_result_roundtrip(plugin_factory, web_request):
    plugin, _ = plugin_factory()
    web_request.reset({"waitSeconds": 1})
    poll_task = asyncio.create_task(plugin._handle_link_poll())
    await _wait_active(plugin._rpc)
    tool_task = asyncio.create_task(plugin.llm_publish_post(object(), content="hi"))
    poll_response = await asyncio.wait_for(poll_task, timeout=1)
    polled = _payload(poll_response)
    assert poll_response.status_code == 200
    assert polled["ok"] is True
    request_payload = polled["data"]["request"]
    assert request_payload["name"] == "publish_post"
    assert request_payload["args"] == {"content": "hi"}
    assert isinstance(request_payload["id"], str) and request_payload["id"]
    assert polled["data"]["pluginVersion"] == "0.1.1"
    assert polled["data"]["pending"] == 1

    status = await plugin._handle_link_status()
    status_data = _payload(status)["data"]
    assert status_data["pending"] == 1
    assert status_data["activePoller"] is True
    assert isinstance(status_data["lastPollAt"], int)

    post_dto = {
        "id": "post-1",
        "origin": "local",
        "author": {"kind": "instance", "id": INSTANCE_ID, "nickname": "测试实例"},
        "content": "hi",
        "media": [],
        "createdAt": 1700000000,
        "stats": {"likes": 0, "comments": 0},
        "likedByMe": False,
        "canEdit": True,
        "canDelete": True,
        "canLike": True,
        "canComment": True,
    }
    web_request.reset(
        {"id": request_payload["id"], "ok": True, "data": post_dto}
    )
    result_response = await plugin._handle_link_result()
    assert result_response.status_code == 200
    assert _payload(result_response) == {"ok": True, "data": {"accepted": True}}

    tool_result = json.loads(await asyncio.wait_for(tool_task, timeout=1))
    assert tool_result["ok"] is True
    assert tool_result["data"]["published"] is True
    assert tool_result["data"]["post"]["post_id"] == "post-1"

    status = await plugin._handle_link_status()
    assert _payload(status)["data"]["pending"] == 0

    # 重复回传同一个 id 视为不存在/已过期
    duplicate = await plugin._handle_link_result()
    assert duplicate.status_code == 404
    assert _payload(duplicate) == {
        "ok": False,
        "code": "not_found",
        "message": "请求不存在或已过期",
        "error": {"code": "not_found", "message": "请求不存在或已过期"},
    }


@pytest.mark.asyncio
async def test_web_error_result_roundtrip(plugin_factory, web_request):
    plugin, _ = plugin_factory()
    web_request.reset({"waitSeconds": 1})
    poll_task = asyncio.create_task(plugin._handle_link_poll())
    await _wait_active(plugin._rpc)
    tool_task = asyncio.create_task(
        plugin.llm_like_post(object(), post_id="post-1", liked=True)
    )
    poll_response = await asyncio.wait_for(poll_task, timeout=1)
    request_payload = _payload(poll_response)["data"]["request"]
    assert request_payload["name"] == "like_post"
    assert request_payload["args"] == {"postId": "post-1"}

    web_request.reset(
        {
            "id": request_payload["id"],
            "ok": False,
            "error": {"code": "read_only", "message": "changed"},
        }
    )
    result_response = await plugin._handle_link_result()
    assert result_response.status_code == 200
    assert _payload(result_response) == {"ok": True, "data": {"accepted": True}}

    tool_result = json.loads(await asyncio.wait_for(tool_task, timeout=1))
    assert tool_result["ok"] is False
    assert tool_result["error"]["code"] == "read_only"
    assert "只读" in tool_result["error"]["message"]


@pytest.mark.asyncio
async def test_unknown_result_404_and_invalid_bodies(plugin_factory, web_request):
    plugin, _ = plugin_factory()

    web_request.reset({"id": "missing", "ok": True, "data": {}})
    response = await plugin._handle_link_result()
    assert response.status_code == 404
    assert _payload(response) == {
        "ok": False,
        "code": "not_found",
        "message": "请求不存在或已过期",
        "error": {"code": "not_found", "message": "请求不存在或已过期"},
    }

    for payload in (
        {},
        {"id": "", "ok": True},
        {"id": 123, "ok": True},
        {"id": "x", "ok": "yes"},
        {"id": "x"},
        [],
    ):
        web_request.reset(payload)
        response = await plugin._handle_link_result()
        assert response.status_code == 400, payload
        body = _payload(response)
        assert body["ok"] is False
        assert body["code"] == "validation"
        assert body["error"]["code"] == "validation"

    web_request.reset(error=RuntimeError("secret-json-error"))
    response = await plugin._handle_link_result()
    assert response.status_code == 400
    assert "secret-json-error" not in json.dumps(_payload(response))


@pytest.mark.asyncio
async def test_poll_passes_wait_seconds_and_handles_bad_body(
    plugin_factory, web_request, monkeypatch
):
    plugin, _ = plugin_factory()
    captured = []

    async def fake_poll(wait_seconds=None):
        captured.append(wait_seconds)
        return None

    monkeypatch.setattr(plugin._rpc, "poll", fake_poll)
    web_request.reset({"waitSeconds": 7})
    response = await plugin._handle_link_poll()
    assert response.status_code == 200
    assert captured[-1] == 7

    web_request.reset(None)
    response = await plugin._handle_link_poll()
    assert response.status_code == 200
    assert captured[-1] is None

    web_request.reset(error=RuntimeError("bad json"))
    response = await plugin._handle_link_poll()
    assert response.status_code == 200
    assert captured[-1] is None

    web_request.reset([1, 2, 3])
    response = await plugin._handle_link_poll()
    assert response.status_code == 200
    assert captured[-1] is None


@pytest.mark.asyncio
async def test_handlers_return_safe_error_on_exception(
    plugin_factory, web_request, monkeypatch
):
    plugin, _ = plugin_factory()

    async def boom(*args, **kwargs):
        raise RuntimeError("secret-internal-detail")

    monkeypatch.setattr(plugin._rpc, "poll", boom)
    web_request.reset({"waitSeconds": 1})
    response = await plugin._handle_link_poll()
    assert response.status_code == 500
    payload = _payload(response)
    assert payload["ok"] is False
    assert payload["code"] == "internal"
    assert "secret-internal-detail" not in json.dumps(payload)

    def boom_sync(*args, **kwargs):
        raise RuntimeError("secret-internal-detail")

    monkeypatch.setattr(plugin._rpc, "resolve_result", boom_sync)
    web_request.reset({"id": "x", "ok": True, "data": {}})
    response = await plugin._handle_link_result()
    assert response.status_code == 500
    assert response.data["code"] == "internal"
    assert "secret-internal-detail" not in json.dumps(response.data)

    def boom_property(*args, **kwargs):
        raise RuntimeError("secret-status-detail")

    monkeypatch.setattr(plugin._rpc, "is_active_poller", boom_property)
    response = await plugin._handle_link_status()
    assert response.status_code == 500
    assert response.data["code"] == "internal"
    assert "secret-status-detail" not in json.dumps(response.data)


@pytest.mark.asyncio
async def test_long_poll_cancellation_propagates(plugin_factory, web_request):
    plugin, _ = plugin_factory()
    web_request.reset({"waitSeconds": 1})
    poll_task = asyncio.create_task(plugin._handle_link_poll())
    await _wait_active(plugin._rpc)
    poll_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await poll_task


@pytest.mark.asyncio
async def test_invalid_config_plugin_web_behavior(plugin_factory, web_request):
    plugin, context = plugin_factory({"tool_timeout_sec": 1})
    assert len(context.web_apis) == 3
    assert plugin._rpc is None

    status = await plugin._handle_link_status()
    assert status.status_code == 200
    assert _payload(status)["data"] == {
        "pluginVersion": "0.1.1",
        "pending": 0,
        "activePoller": False,
    }

    web_request.reset({"waitSeconds": 1})
    polled = await plugin._handle_link_poll()
    assert polled.status_code == 503
    assert _payload(polled)["ok"] is False
    assert _payload(polled)["code"] == "config"

    web_request.reset({"id": "x", "ok": True, "data": {}})
    resulted = await plugin._handle_link_result()
    assert resulted.status_code == 503
    assert _payload(resulted)["code"] == "config"

    tool_result = json.loads(await plugin.llm_view_feed(object(), target="public"))
    assert tool_result["ok"] is False
    assert tool_result["error"]["code"] == "config"
