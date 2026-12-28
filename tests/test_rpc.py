"""RPC 队列传输层测试：长轮询、结果回传、离线快速失败、超时、并发与卸载清理。"""

from __future__ import annotations

import asyncio
import math
import time

import pytest
from conftest import TEST_CONFIG


def _make_rpc(plugin_modules, config=None):
    cfg = plugin_modules.config.load_config(TEST_CONFIG if config is None else config)
    return plugin_modules.rpc.FeedRpcTransport(cfg)


async def _wait_active(rpc):
    for _ in range(100):
        await asyncio.sleep(0)
        if rpc.is_active_poller():
            return
    raise AssertionError("poll 未进入活跃状态")


def test_initial_state(plugin_modules):
    rpc = _make_rpc(plugin_modules)
    assert rpc.pending_count == 0
    assert rpc.last_poll_at is None
    assert rpc.is_active_poller() is False
    assert rpc.closed is False


@pytest.mark.asyncio
async def test_offline_fast_fail(plugin_modules):
    rpc = _make_rpc(plugin_modules)
    started = time.monotonic()
    with pytest.raises(plugin_modules.rpc.FeedClientError) as excinfo:
        await rpc.call("status", {})
    elapsed = time.monotonic() - started
    err = excinfo.value
    assert err.code == "client_offline"
    assert "AstrLink 未连接" in err.message
    assert "插件桥接" in err.message
    assert "本地服务" not in err.message
    assert elapsed < 0.5
    assert rpc.pending_count == 0


@pytest.mark.asyncio
async def test_stale_poller_fails_fast(plugin_modules):
    rpc = _make_rpc(plugin_modules)
    rpc._last_poll_at = time.time() - 10
    assert rpc.is_active_poller() is False
    with pytest.raises(plugin_modules.rpc.FeedClientError) as excinfo:
        await rpc.call("status", {})
    assert excinfo.value.code == "client_offline"
    assert rpc.pending_count == 0


@pytest.mark.asyncio
async def test_poll_result_lifecycle(plugin_modules):
    rpc = _make_rpc(plugin_modules)
    poll_task = asyncio.create_task(rpc.poll(1))
    await _wait_active(rpc)
    call_task = asyncio.create_task(rpc.call("status", {}))
    request = await asyncio.wait_for(poll_task, timeout=1)
    assert request is not None
    assert isinstance(request["id"], str) and request["id"]
    assert request["name"] == "status"
    assert request["args"] == {}
    assert rpc.pending_count == 1
    assert rpc.resolve_result(request["id"], True, data={"instanceId": "inst-1"}) is True
    result = await asyncio.wait_for(call_task, timeout=1)
    assert result == {"instanceId": "inst-1"}
    assert rpc.pending_count == 0
    # 重复回传同一 id 视为未知/过期
    assert rpc.resolve_result(request["id"], True, data={}) is False


@pytest.mark.asyncio
async def test_resolve_error_codes(plugin_modules):
    rpc = _make_rpc(plugin_modules)
    poll_task = asyncio.create_task(rpc.poll(1))
    await _wait_active(rpc)

    async def roundtrip(name, error):
        call_task = asyncio.create_task(rpc.call(name, {}))
        request = await asyncio.wait_for(poll_task, timeout=1)
        assert rpc.resolve_result(request["id"], False, error=error) is True
        return request, call_task

    request, call_task = await roundtrip(
        "like_post", {"code": "read_only", "message": "details"}
    )
    with pytest.raises(plugin_modules.rpc.FeedClientError) as excinfo:
        await call_task
    assert excinfo.value.code == "read_only"
    assert "只读" in excinfo.value.message

    poll_task = asyncio.create_task(rpc.poll(1))
    request, call_task = await roundtrip(
        "status", {"code": "unauthorized", "message": "invalid token tok-secret-123"}
    )
    with pytest.raises(plugin_modules.rpc.FeedClientError) as excinfo:
        await call_task
    assert excinfo.value.code == "unauthorized"
    message = excinfo.value.message
    assert "AstrLink" in message
    assert "OpenAPI" in message
    assert "tok-secret-123" not in message
    assert "token" not in message.lower()

    poll_task = asyncio.create_task(rpc.poll(1))
    request, call_task = await roundtrip(
        "delete_post", {"code": "validation", "message": "参数非法\n请检查"}
    )
    with pytest.raises(plugin_modules.rpc.FeedClientError) as excinfo:
        await call_task
    assert excinfo.value.code == "validation"
    assert excinfo.value.message == "参数非法 请检查"

    poll_task = asyncio.create_task(rpc.poll(1))
    request, call_task = await roundtrip("status", {"not_a_code": True})
    with pytest.raises(plugin_modules.rpc.FeedClientError) as excinfo:
        await call_task
    assert excinfo.value.code == "internal"
    assert excinfo.value.message


@pytest.mark.asyncio
async def test_poll_returns_none_after_wait(plugin_modules):
    rpc = _make_rpc(plugin_modules)
    started = time.monotonic()
    result = await rpc.poll(1)
    elapsed = time.monotonic() - started
    assert result is None
    assert elapsed >= 0.8
    assert rpc.last_poll_at is not None
    assert rpc.is_active_poller() is True
    assert rpc.pending_count == 0


@pytest.mark.asyncio
async def test_poll_cancellation_is_clean(plugin_modules):
    rpc = _make_rpc(plugin_modules)
    poll_task = asyncio.create_task(rpc.poll(1))
    await _wait_active(rpc)
    poll_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await poll_task
    # 取消后队列仍可正常工作
    poll_task = asyncio.create_task(rpc.poll(1))
    await _wait_active(rpc)
    call_task = asyncio.create_task(rpc.call("get_post", {"postId": "p1"}))
    request = await asyncio.wait_for(poll_task, timeout=1)
    assert request is not None
    assert request["name"] == "get_post"
    assert request["args"] == {"postId": "p1"}
    rpc.resolve_result(request["id"], True, data={"id": "p1"})
    assert await asyncio.wait_for(call_task, timeout=1) == {"id": "p1"}


@pytest.mark.asyncio
async def test_multiple_concurrent_calls_resolve_out_of_order(plugin_modules):
    rpc = _make_rpc(plugin_modules)
    poll_task = asyncio.create_task(rpc.poll(1))
    await _wait_active(rpc)
    t1 = asyncio.create_task(rpc.call("get_post", {"postId": "p1"}))
    t2 = asyncio.create_task(rpc.call("like_post", {"postId": "p2"}))
    await asyncio.sleep(0)
    assert rpc.pending_count == 2
    req_a = await asyncio.wait_for(poll_task, timeout=1)
    req_b = await asyncio.wait_for(rpc.poll(1), timeout=1)
    assert req_a is not None and req_b is not None
    assert req_a["id"] != req_b["id"]
    by_name = {req_a["name"]: req_a, req_b["name"]: req_b}
    assert set(by_name) == {"get_post", "like_post"}
    assert rpc.resolve_result(by_name["like_post"]["id"], True, data={"liked": True})
    assert rpc.pending_count == 1
    assert rpc.resolve_result(
        by_name["get_post"]["id"], True, data={"id": "p1"}
    )
    assert rpc.pending_count == 0
    assert await asyncio.wait_for(t1, timeout=1) == {"id": "p1"}
    assert await asyncio.wait_for(t2, timeout=1) == {"liked": True}


@pytest.mark.asyncio
async def test_multiple_pollers_consume_requests_safely(plugin_modules):
    rpc = _make_rpc(plugin_modules)
    p1 = asyncio.create_task(rpc.poll(1))
    await _wait_active(rpc)
    p2 = asyncio.create_task(rpc.poll(1))
    await asyncio.sleep(0)
    call_task = asyncio.create_task(rpc.call("status", {}))
    await asyncio.sleep(0)
    done, pending = await asyncio.wait(
        {p1, p2}, timeout=1, return_when=asyncio.FIRST_COMPLETED
    )
    assert len(done) == 1
    request = next(iter(done)).result()
    assert request is not None
    assert request["name"] == "status"
    rpc.resolve_result(request["id"], True, data={"ok": 1})
    assert await asyncio.wait_for(call_task, timeout=1) == {"ok": 1}
    await rpc.close()
    remaining = await asyncio.wait_for(pending.pop(), timeout=1)
    assert remaining is None


@pytest.mark.asyncio
async def test_tool_timeout_removes_pending(plugin_modules):
    rpc = _make_rpc(plugin_modules)
    poll_task = asyncio.create_task(rpc.poll(1))
    await _wait_active(rpc)
    rpc.tool_timeout_sec = 0.05
    call_task = asyncio.create_task(rpc.call("status", {}))
    request = await asyncio.wait_for(poll_task, timeout=1)
    assert request is not None
    with pytest.raises(plugin_modules.rpc.FeedClientError) as excinfo:
        await asyncio.wait_for(call_task, timeout=1)
    err = excinfo.value
    assert err.code == "timeout"
    assert "桥接" in err.message
    assert "本地服务" not in err.message
    assert rpc.pending_count == 0
    assert rpc.resolve_result(request["id"], True, data={}) is False


@pytest.mark.asyncio
async def test_close_cancels_pending_and_wakes_poller(plugin_modules):
    rpc = _make_rpc(plugin_modules)
    poll_task = asyncio.create_task(rpc.poll(1))
    await _wait_active(rpc)
    call_task = asyncio.create_task(rpc.call("status", {}))
    await asyncio.sleep(0)
    await rpc.close()
    assert rpc.closed is True
    assert rpc.pending_count == 0
    assert rpc.is_active_poller() is False
    poll_result = await asyncio.wait_for(poll_task, timeout=1)
    assert poll_result is None or poll_result["name"] == "status"
    with pytest.raises(plugin_modules.rpc.FeedClientError) as excinfo:
        await asyncio.wait_for(call_task, timeout=1)
    assert excinfo.value.code == "client_offline"
    assert await rpc.poll(1) is None
    with pytest.raises(plugin_modules.rpc.FeedClientError) as excinfo:
        await rpc.call("status", {})
    assert excinfo.value.code == "client_offline"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 20.0),
        (True, 20.0),
        ("abc", 20.0),
        (math.nan, 20.0),
        (0, 1.0),
        (-5, 1.0),
        (100, 20.0),
        (7, 7.0),
        ("3.5", 3.5),
    ],
)
def test_normalize_poll_wait(plugin_modules, value, expected):
    assert plugin_modules.rpc.normalize_poll_wait(value, 20) == expected
    assert plugin_modules.rpc.normalize_poll_wait(value, 1) == (
        expected if expected <= 1 else 1.0
    )
