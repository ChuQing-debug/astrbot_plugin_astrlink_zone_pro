"""动态流桥接层（LLM 工具）集成测试：伪 AstrLink 执行器 + RPC 全链路。"""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from conftest import INSTANCE_ID, TEST_CONFIG


def _parse(text: str) -> dict:
    return json.loads(text)


async def _wait_active(rpc):
    for _ in range(100):
        await asyncio.sleep(0)
        if rpc.is_active_poller():
            return
    raise AssertionError("poll 未进入活跃状态")


@pytest.mark.asyncio
async def test_view_feed_public_and_args(plugin_modules, bridge_factory):
    bridge, backend, _ = await bridge_factory()
    user_post = backend.add_post(
        origin="local",
        author_kind="user",
        author_id="10000",
        content="用户动态",
        created_at=1700000300,
    )
    inst_post = backend.add_post(
        origin="local",
        author_kind="instance",
        author_id=INSTANCE_ID,
        content="实例动态",
        created_at=1700000200,
    )
    qzone_post = backend.add_post(
        origin="qzone",
        author_kind="qzone",
        author_id="10001",
        content="空间说说",
        created_at=1700000100,
    )
    result = _parse(await bridge.view_feed(target="public", origin="all", limit=10))
    assert result["ok"] is True
    items = result["data"]["items"]
    assert [item["post_id"] for item in items] == [
        user_post["id"],
        inst_post["id"],
        qzone_post["id"],
    ]
    assert items[0]["origin"] == "local"
    assert items[2]["read_only"] is True
    assert items[2]["can_like"] is False
    assert items[2]["can_comment"] is False
    assert backend.calls[-1] == {
        "name": "list_feed",
        "args": {"view": "public", "origin": "all", "limit": 10},
    }


@pytest.mark.asyncio
async def test_view_feed_self_resolves_instance_id_and_caches(
    plugin_modules, bridge_factory
):
    bridge, backend, _ = await bridge_factory()
    backend.add_post(
        origin="local", author_kind="instance", author_id=INSTANCE_ID, content="mine"
    )
    backend.add_post(
        origin="local", author_kind="instance", author_id="other", content="other"
    )
    result = _parse(await bridge.view_feed(target="self"))
    assert result["ok"] is True
    assert [item["content"] for item in result["data"]["items"]] == ["mine"]
    list_call = [c for c in backend.calls if c["name"] == "list_feed"][-1]
    assert list_call["args"] == {
        "view": "actor",
        "actorKind": "instance",
        "actorId": INSTANCE_ID,
        "origin": "all",
        "limit": 10,
    }
    # 实例身份解析结果应在插件生命周期内缓存
    await bridge.view_feed(target="self")
    status_calls = [c for c in backend.calls if c["name"] == "status"]
    assert len(status_calls) == 1


@pytest.mark.asyncio
async def test_view_feed_user_instance_and_validation(plugin_modules, bridge_factory):
    bridge, backend, _ = await bridge_factory()
    bad = _parse(await bridge.view_feed(target="user"))
    assert bad["ok"] is False
    assert bad["error"]["code"] == "validation"
    assert "target_id" in bad["error"]["message"]
    bad = _parse(await bridge.view_feed(target="instance"))
    assert bad["ok"] is False
    bad = _parse(await bridge.view_feed(target="public", target_id="someone"))
    assert bad["ok"] is False
    assert backend.calls == []

    user_post = backend.add_post(origin="local", author_kind="user", author_id="10000")
    backend.add_post(origin="qzone", author_kind="qzone", author_id="10001")
    result = _parse(await bridge.view_feed(target="user", target_id="10000"))
    assert result["ok"] is True
    assert [i["post_id"] for i in result["data"]["items"]] == [user_post["id"]]
    assert backend.calls[-1] == {
        "name": "list_feed",
        "args": {
            "view": "actor",
            "actorKind": "user",
            "actorId": "10000",
            "origin": "all",
            "limit": 10,
        },
    }

    result = _parse(
        await bridge.view_feed(
            target="instance", target_id="inst-other", origin="qzone", cursor="idx:2"
        )
    )
    assert result["ok"] is True
    assert backend.calls[-1]["args"] == {
        "view": "actor",
        "actorKind": "instance",
        "actorId": "inst-other",
        "origin": "qzone",
        "cursor": "idx:2",
        "limit": 10,
    }


@pytest.mark.asyncio
async def test_view_feed_origin_pagination_and_bad_params(
    plugin_modules, bridge_factory
):
    bridge, backend, _ = await bridge_factory()
    for i in range(3):
        backend.add_post(
            origin="local",
            author_kind="instance",
            author_id=INSTANCE_ID,
            created_at=1700000000 + i,
        )
    backend.add_post(
        origin="qzone", author_kind="qzone", author_id="10001", created_at=1700000050
    )
    local = _parse(await bridge.view_feed(target="public", origin="local", limit=2))
    assert local["ok"] is True
    assert len(local["data"]["items"]) == 2
    assert local["data"]["has_more"] is True
    assert local["data"]["next_cursor"]
    cursor = local["data"]["next_cursor"]
    page2 = _parse(
        await bridge.view_feed(target="public", origin="local", limit=2, cursor=cursor)
    )
    assert page2["ok"] is True
    assert len(page2["data"]["items"]) == 1
    assert page2["data"]["has_more"] is False
    assert page2["data"]["next_cursor"] is None

    qzone = _parse(await bridge.view_feed(target="public", origin="qzone"))
    assert qzone["data"]["items"][0]["origin"] == "qzone"

    assert _parse(await bridge.view_feed(origin="friends"))["ok"] is False
    assert _parse(await bridge.view_feed(target="everyone"))["ok"] is False
    assert _parse(await bridge.view_feed(limit=0))["ok"] is False
    assert _parse(await bridge.view_feed(limit="abc"))["ok"] is False


@pytest.mark.asyncio
async def test_view_post_detail(plugin_modules, bridge_factory):
    bridge, backend, _ = await bridge_factory()
    post = backend.add_post(
        origin="local",
        author_kind="instance",
        author_id=INSTANCE_ID,
        content="很长的正文" * 400,
        media=[{"id": "m1", "kind": "image", "mime": "image/png", "size": 100}],
    )
    backend.comments["c1"] = {
        "id": "c1",
        "postId": post["id"],
        "parentId": None,
        "origin": "local",
        "author": {"kind": "user", "id": "10000", "nickname": "用户"},
        "content": "主评论",
        "createdAt": 1700000300,
    }
    backend.comments["c2"] = {
        "id": "c2",
        "postId": post["id"],
        "parentId": "c1",
        "origin": "local",
        "author": {"kind": "instance", "id": INSTANCE_ID, "nickname": "实例"},
        "content": "回复",
        "createdAt": 1700000400,
    }
    result = _parse(await bridge.view_post(post["id"]))
    assert result["ok"] is True
    data = result["data"]
    assert data["post_id"] == post["id"]
    assert data["media_count"] == 1
    assert data["media"][0]["id"] == "m1"
    assert "…（已截断）" in data["content"]
    assert len(data["comments"]) == 2
    assert data["comments"][0]["parent_id"] is None
    assert data["comments"][1]["parent_id"] == "c1"
    assert data["can_edit"] is True
    assert data["can_delete"] is True
    assert backend.calls[-1] == {"name": "get_post", "args": {"postId": post["id"]}}


@pytest.mark.asyncio
async def test_publish_with_image_urls_does_not_download(plugin_modules, bridge_factory):
    bridge, backend, _ = await bridge_factory()
    published = _parse(await bridge.publish_post(content="第一条动态"))
    assert published["ok"] is True
    post_id = published["data"]["post"]["post_id"]
    assert backend.calls[-1] == {
        "name": "publish_post",
        "args": {"content": "第一条动态"},
    }
    assert "imageUrls" not in backend.calls[-1]["args"]

    urls = ["https://example.com/a.png", "https://example.com/b.png"]
    with_images = _parse(
        await bridge.publish_post(content="带图", image_urls=urls)
    )
    assert with_images["ok"] is True
    assert with_images["data"]["post"]["media_count"] == 2
    assert backend.calls[-1] == {
        "name": "publish_post",
        "args": {"content": "带图", "imageUrls": urls},
    }
    # 单字符串也按列表发送，且不产生额外网络请求
    single = _parse(
        await bridge.publish_post(
            content="单图", image_urls="https://example.com/only.png"
        )
    )
    assert single["ok"] is True
    assert backend.calls[-1]["args"] == {
        "content": "单图",
        "imageUrls": ["https://example.com/only.png"],
    }


@pytest.mark.asyncio
async def test_edit_image_preserve_and_clear_semantics(plugin_modules, bridge_factory):
    bridge, backend, _ = await bridge_factory()
    post = backend.add_post(
        origin="local",
        author_kind="instance",
        author_id=INSTANCE_ID,
        media=[{"id": "m-old", "kind": "image", "mime": "image/png"}],
    )
    pid = post["id"]

    # 不传 image_urls：保留原图，args 中不出现 imageUrls
    kept = _parse(await bridge.edit_post(pid, "仅改文本"))
    assert kept["ok"] is True
    assert kept["data"]["post"]["media_count"] == 1
    assert backend.calls[-1] == {
        "name": "edit_post",
        "args": {"postId": pid, "content": "仅改文本"},
    }

    # 空字符串 image_urls 视为未提供，仍保留原图
    kept2 = _parse(await bridge.edit_post(pid, "再改文本", image_urls=""))
    assert kept2["ok"] is True
    assert kept2["data"]["post"]["media_count"] == 1
    assert backend.calls[-1]["args"] == {"postId": pid, "content": "再改文本"}

    # 空列表表示清空图片
    cleared = _parse(await bridge.edit_post(pid, "清空图片", image_urls=[]))
    assert cleared["ok"] is True
    assert cleared["data"]["post"]["media_count"] == 0
    assert backend.calls[-1] == {
        "name": "edit_post",
        "args": {"postId": pid, "content": "清空图片", "imageUrls": []},
    }

    # 新列表替换原图片
    replaced = _parse(
        await bridge.edit_post(
            pid, "换图", image_urls=["https://example.com/new.png"]
        )
    )
    assert replaced["ok"] is True
    assert replaced["data"]["post"]["media_count"] == 1
    assert backend.calls[-1]["args"] == {
        "postId": pid,
        "content": "换图",
        "imageUrls": ["https://example.com/new.png"],
    }

    # 正文与清空后的图片不能同时为空
    before = len(backend.calls)
    empty = _parse(await bridge.edit_post(pid, "   ", image_urls=[]))
    assert empty["ok"] is False
    assert empty["error"]["code"] == "validation"
    assert len(backend.calls) == before


@pytest.mark.asyncio
async def test_like_comment_delete_chain(plugin_modules, bridge_factory):
    bridge, backend, _ = await bridge_factory()
    post = backend.add_post(origin="local", author_kind="instance", author_id=INSTANCE_ID)
    pid = post["id"]

    liked = _parse(await bridge.like_post(pid, True))
    assert liked["ok"] is True
    assert liked["data"]["liked"] is True
    assert backend.calls[-1] == {"name": "like_post", "args": {"postId": pid}}
    unliked = _parse(await bridge.like_post(pid, False))
    assert unliked["ok"] is True
    assert unliked["data"]["liked"] is False
    assert backend.calls[-1] == {"name": "unlike_post", "args": {"postId": pid}}

    comment = _parse(await bridge.comment_post(pid, "评论一下"))
    assert comment["ok"] is True
    comment_id = comment["data"]["comment"]["comment_id"]
    assert backend.calls[-1] == {
        "name": "create_comment",
        "args": {"postId": pid, "content": "评论一下"},
    }
    reply = _parse(
        await bridge.comment_post(pid, "回复一下", parent_id=comment_id)
    )
    assert reply["ok"] is True
    assert reply["data"]["comment"]["parent_id"] == comment_id
    assert backend.calls[-1] == {
        "name": "create_comment",
        "args": {"postId": pid, "content": "回复一下", "parentId": comment_id},
    }

    deleted_comment = _parse(await bridge.delete_comment(comment_id))
    assert deleted_comment["ok"] is True
    assert backend.calls[-1] == {
        "name": "delete_comment",
        "args": {"commentId": comment_id},
    }
    deleted = _parse(await bridge.delete_post(pid))
    assert deleted["ok"] is True
    assert backend.calls[-1] == {"name": "delete_post", "args": {"postId": pid}}
    assert pid not in backend.posts


@pytest.mark.asyncio
async def test_publish_validation(plugin_modules, bridge_factory):
    bridge, backend, _ = await bridge_factory()
    cases = [
        {"content": "  "},
        {"content": "x", "image_urls": [f"https://example.com/{i}.png" for i in range(10)]},
        {"content": "x", "image_urls": ["file:///tmp/a.png"]},
        {"content": "x", "image_urls": [""]},
        {"content": "x", "image_urls": 123},
        {"content": "x", "image_urls": ["https://user:pass@example.com/a.png"]},
        {"content": "x", "image_urls": ["https://example.com/a b.png"]},
        {"content": "x", "image_urls": ["https://example.com/" + "a" * 5000]},
        {"content": 123},
        {"content": "x" * 5001},
    ]
    before = len(backend.calls)
    for kwargs in cases:
        result = _parse(await bridge.publish_post(**kwargs))
        assert result["ok"] is False, kwargs
        assert result["error"]["code"] == "validation", kwargs
    assert len(backend.calls) == before


@pytest.mark.asyncio
async def test_read_only_and_forbidden_are_friendly(plugin_modules, bridge_factory):
    bridge, backend, _ = await bridge_factory()
    qzone = backend.add_post(origin="qzone", author_kind="qzone", author_id="10001")
    other = backend.add_post(
        origin="local", author_kind="instance", author_id="other-inst"
    )
    for coro in (
        bridge.like_post(qzone["id"], True),
        bridge.edit_post(qzone["id"], "x"),
        bridge.delete_post(qzone["id"]),
        bridge.comment_post(qzone["id"], "x"),
    ):
        result = _parse(await coro)
        assert result["ok"] is False
        assert result["error"]["code"] == "read_only"
        assert "只读" in result["error"]["message"]

    for coro in (bridge.edit_post(other["id"], "x"), bridge.delete_post(other["id"])):
        result = _parse(await coro)
        assert result["ok"] is False
        assert result["error"]["code"] == "forbidden"


@pytest.mark.asyncio
async def test_backend_error_messages_are_reworded(plugin_modules, bridge_factory):
    bridge, backend, _ = await bridge_factory()
    backend.forced_error = {
        "code": "unauthorized",
        "message": "invalid token tok-secret-123",
    }
    result = _parse(await bridge.view_feed(target="public"))
    assert result["ok"] is False
    assert result["error"]["code"] == "unauthorized"
    text = json.dumps(result, ensure_ascii=False).lower()
    assert "tok-secret-123" not in text
    assert "token" not in text
    assert "astrlink" in text

    backend.forced_error = {
        "code": "validation",
        "message": "  参数\n非法  ",
    }
    result = _parse(await bridge.view_feed(target="public"))
    assert result["ok"] is False
    assert result["error"]["code"] == "validation"
    assert result["error"]["message"] == "参数 非法"

    backend.forced_error = {}
    result = _parse(await bridge.view_feed(target="public"))
    assert result["ok"] is False
    assert result["error"]["code"] == "internal"
    assert result["error"]["message"]


@pytest.mark.asyncio
async def test_like_accepts_string_bool_and_rejects_invalid(
    plugin_modules, bridge_factory
):
    bridge, backend, _ = await bridge_factory()
    post = backend.add_post(origin="local", author_kind="instance", author_id=INSTANCE_ID)
    result = _parse(await bridge.like_post(post["id"], "true"))
    assert result["ok"] is True
    assert result["data"]["liked"] is True
    result = _parse(await bridge.like_post(post["id"], "false"))
    assert result["ok"] is True
    assert result["data"]["liked"] is False
    before = len(backend.calls)
    result = _parse(await bridge.like_post(post["id"], "maybe"))
    assert result["ok"] is False
    assert result["error"]["code"] == "validation"
    assert len(backend.calls) == before


@pytest.mark.asyncio
async def test_comment_requires_content(plugin_modules, bridge_factory):
    bridge, backend, _ = await bridge_factory()
    post = backend.add_post(origin="local", author_kind="instance", author_id=INSTANCE_ID)
    result = _parse(await bridge.comment_post(post["id"], "   "))
    assert result["ok"] is False
    assert result["error"]["code"] == "validation"


@pytest.mark.asyncio
async def test_missing_config_returns_config_error(plugin_modules):
    bridge = plugin_modules.bridge.DynamicBridge(None, "tool_timeout_sec 非法")
    try:
        result = _parse(await bridge.view_feed(target="public"))
        assert result["ok"] is False
        assert result["error"]["code"] == "config"
        assert "tool_timeout_sec" in result["error"]["message"]
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_offline_fast_fail_via_bridge(plugin_modules):
    cfg = plugin_modules.config.load_config(TEST_CONFIG)
    bridge = plugin_modules.bridge.DynamicBridge(cfg)
    try:
        started = time.monotonic()
        result = _parse(await bridge.view_feed(target="public"))
        elapsed = time.monotonic() - started
        assert result["ok"] is False
        assert result["error"]["code"] == "client_offline"
        assert "AstrLink 未连接" in result["error"]["message"]
        assert "动态流插件桥接" in result["error"]["message"]
        assert elapsed < 0.5
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_tool_timeout_via_bridge(plugin_modules):
    cfg = plugin_modules.config.load_config(TEST_CONFIG)
    bridge = plugin_modules.bridge.DynamicBridge(cfg)
    try:
        poll_task = asyncio.create_task(bridge.rpc.poll(1))
        await _wait_active(bridge.rpc)
        bridge.rpc.tool_timeout_sec = 0.05
        tool_task = asyncio.create_task(bridge.view_feed(target="public"))
        request = await asyncio.wait_for(poll_task, timeout=1)
        assert request is not None
        assert request["name"] == "list_feed"
        result = _parse(await asyncio.wait_for(tool_task, timeout=1))
        assert result["ok"] is False
        assert result["error"]["code"] == "timeout"
        assert "桥接" in result["error"]["message"]
        assert "本地服务" not in result["error"]["message"]
        assert bridge.rpc.pending_count == 0
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_self_view_missing_instance_id(plugin_modules, bridge_factory):
    bridge, backend, _ = await bridge_factory()
    backend.status_override = {"service": {"running": True}}
    result = _parse(await bridge.view_feed(target="self"))
    assert result["ok"] is False
    assert result["error"]["code"] == "internal"
    assert "实例身份" in result["error"]["message"]
