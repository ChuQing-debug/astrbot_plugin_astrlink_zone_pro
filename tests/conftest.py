"""pytest 公共夹具：安装最小 astrbot 模块桩，加载插件包并提供伪 AstrLink 执行器。"""

from __future__ import annotations

import asyncio
import copy
import importlib
import importlib.util
import logging
import sys
import types
from pathlib import Path

import pytest
import pytest_asyncio

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PACKAGE_NAME = PLUGIN_DIR.name
INSTANCE_ID = "inst-test-001"
TEST_CONFIG = {"tool_timeout_sec": 5, "max_poll_wait_sec": 1}


class StubResponse:
    """模拟 astrbot.api.web.json_response 返回的响应对象。"""

    def __init__(self, data, *, status_code: int = 200, headers=None):
        self.data = data
        self.payload = data
        self.status_code = status_code
        self.headers = headers or {}


class StubRequestProxy:
    """模拟 astrbot.api.web.request 上下文代理。"""

    def __init__(self):
        self._payload = {}
        self._error: Exception | None = None
        self.method = "POST"
        self.query: dict = {}
        self.headers: dict = {}

    def reset(self, payload=None, error: Exception | None = None) -> None:
        self._payload = {} if payload is None else payload
        self._error = error

    async def json(self, default=None):
        if self._error is not None:
            raise self._error
        if self._payload is None:
            return default
        return self._payload

    async def body(self) -> bytes:
        return b""


def _install_astrbot_stubs() -> None:
    """安装最小 astrbot 模块桩，避免测试依赖完整 AstrBot 运行时。"""
    if "astrbot" in sys.modules and getattr(sys.modules["astrbot"], "_is_stub", False):
        return

    astrbot = types.ModuleType("astrbot")
    astrbot._is_stub = True
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("astrbot.test")
    api.AstrBotConfig = dict

    api_event = types.ModuleType("astrbot.api.event")

    class AstrMessageEvent:
        """最小事件桩。"""

    class _Filter:
        @staticmethod
        def llm_tool(name=None, **kwargs):
            def decorator(fn):
                fn._llm_tool_name = name or fn.__name__
                fn._llm_tool_kwargs = kwargs
                return fn

            return decorator

    api_event.AstrMessageEvent = AstrMessageEvent
    api_event.filter = _Filter

    api_star = types.ModuleType("astrbot.api.star")

    class Context:
        def __init__(self):
            self.sent = []
            self.web_apis = []
            self.registered_web_apis = []

        def register_web_api(self, route, view_handler, methods, desc):
            entry = {
                "route": route,
                "handler": view_handler,
                "methods": list(methods),
                "desc": desc,
            }
            for index, existing in enumerate(self.registered_web_apis):
                if existing["route"] == route and existing["methods"] == entry["methods"]:
                    self.registered_web_apis[index] = entry
                    break
            else:
                self.registered_web_apis.append(entry)
            self.web_apis = list(self.registered_web_apis)

    class Star:
        def __init__(self, context, config=None):
            self.context = context
            self.logger = logging.getLogger("astrbot.test.plugin")

    api_star.Context = Context
    api_star.Star = Star

    api_web = types.ModuleType("astrbot.api.web")

    def json_response(data=None, *, status_code=200, headers=None):
        return StubResponse(data, status_code=status_code, headers=headers)

    def error_response(message, *, status_code=400, data=None, headers=None):
        payload = {"status": "error", "message": message, "data": data}
        return json_response(payload, status_code=status_code, headers=headers)

    api_web.json_response = json_response
    api_web.error_response = error_response
    api_web.request = StubRequestProxy()
    api_web.StubResponse = StubResponse

    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api
    sys.modules["astrbot.api.event"] = api_event
    sys.modules["astrbot.api.star"] = api_star
    sys.modules["astrbot.api.web"] = api_web


def load_plugin_package():
    """把 astrbot_plugin_astrlink_zone_pro 目录作为包加载（包名与 metadata.name 一致）。"""
    _install_astrbot_stubs()
    if PACKAGE_NAME in sys.modules:
        return sys.modules[PACKAGE_NAME]
    spec = importlib.util.spec_from_file_location(
        PACKAGE_NAME,
        PLUGIN_DIR / "__init__.py",
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE_NAME] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def plugin_modules():
    load_plugin_package()
    main = importlib.import_module(f"{PACKAGE_NAME}.main")
    bridge = importlib.import_module(f"{PACKAGE_NAME}.core.bridge")
    rpc = importlib.import_module(f"{PACKAGE_NAME}.core.rpc")
    config = importlib.import_module(f"{PACKAGE_NAME}.core.config")
    fmt = importlib.import_module(f"{PACKAGE_NAME}.core.format")
    web = importlib.import_module(f"{PACKAGE_NAME}.core.web")
    return types.SimpleNamespace(
        main=main, bridge=bridge, rpc=rpc, config=config, fmt=fmt, web=web
    )


@pytest.fixture
def base_config():
    return dict(TEST_CONFIG)


@pytest.fixture
def plugin_config(plugin_modules, base_config):
    return plugin_modules.config.load_config(base_config)


@pytest.fixture
def astro_context():
    return sys.modules["astrbot.api.star"].Context()


@pytest.fixture
def web_request():
    proxy = sys.modules["astrbot.api.web"].request
    proxy.reset()
    yield proxy
    proxy.reset()


@pytest_asyncio.fixture
async def plugin_factory(plugin_modules):
    created = []

    def _make(config: dict | None = None):
        Plugin = plugin_modules.main.AstrLinkZonePlugin
        context = sys.modules["astrbot.api.star"].Context()
        plugin = Plugin(context, TEST_CONFIG if config is None else config)
        created.append(plugin)
        return plugin, context

    yield _make
    for plugin in reversed(created):
        await plugin.terminate()


# ---------------------------------------------------------------------------
# 伪 AstrLink 执行器（内存动态流后端 + 长轮询执行循环）
# ---------------------------------------------------------------------------


class FakeBackendError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class FakeFeedBackend:
    """内存中的 AstrLink 动态流后端，实现桥接 RPC 各操作的语义。"""

    def __init__(self, instance_id: str = INSTANCE_ID):
        self.instance_id = instance_id
        self.posts: dict[str, dict] = {}
        self.comments: dict[str, dict] = {}
        self.likes: set[str] = set()
        self.calls: list[dict] = []
        self.next_id = 1
        self.forced_error: dict | None = None
        self.status_override: dict | None = None

    def new_id(self, prefix: str) -> str:
        value = f"{prefix}-{self.next_id}"
        self.next_id += 1
        return value

    def add_post(
        self,
        *,
        origin: str = "local",
        author_kind: str = "instance",
        author_id: str = INSTANCE_ID,
        content: str = "hello",
        created_at: int = 1700000000,
        source_instance_id: str | None = None,
        media: list | None = None,
        remote_ref: str | None = None,
    ) -> dict:
        post_id = self.new_id("post")
        post = {
            "id": post_id,
            "origin": origin,
            "author": {
                "kind": author_kind,
                "id": author_id,
                "nickname": "测试实例" if author_kind == "instance" else "测试用户",
            },
            "content": content,
            "media": copy.deepcopy(media or []),
            "createdAt": created_at,
            "sourceInstanceId": source_instance_id
            or (self.instance_id if author_kind == "instance" else None),
        }
        self.posts[post_id] = post
        return post

    def to_dto(self, post: dict) -> dict:
        origin = post["origin"]
        local = origin == "local"
        author = post["author"]
        likes_count = 1 if post["id"] in self.likes else 0
        comments_count = sum(
            1 for c in self.comments.values() if c["postId"] == post["id"]
        )
        is_author = (
            local
            and author["kind"] == "instance"
            and author["id"] == self.instance_id
        )
        dto = copy.deepcopy(post)
        dto["stats"] = {"likes": likes_count, "comments": comments_count}
        dto["likedByMe"] = (post["id"] in self.likes) if local else False
        dto["canEdit"] = bool(local and is_author)
        dto["canDelete"] = bool(local and is_author)
        dto["canLike"] = bool(local)
        dto["canComment"] = bool(local)
        return dto

    def _find_post(self, args: dict) -> dict:
        post_id = args.get("postId")
        post = self.posts.get(post_id)
        if post is None:
            raise FakeBackendError("not_found", "动态不存在")
        return post

    def _ensure_writable_post(self, post: dict) -> None:
        if post["origin"] == "qzone":
            raise FakeBackendError("read_only", "QQ 空间来源动态只读")
        author = post["author"]
        if author["kind"] != "instance" or author["id"] != self.instance_id:
            raise FakeBackendError("forbidden", "只能操作本实例自己的动态")

    def _media_from_urls(self, urls: list) -> list[dict]:
        return [
            {"id": self.new_id("media"), "kind": "image", "mime": "image/png"}
            for _ in urls
        ]

    def handle(self, name: str, args: dict | None = None) -> dict:
        payload = copy.deepcopy(args or {})
        self.calls.append({"name": name, "args": payload})
        if self.forced_error is not None:
            return {"ok": False, "error": copy.deepcopy(self.forced_error)}
        operation = getattr(self, f"op_{name}", None)
        if operation is None:
            return {
                "ok": False,
                "error": {"code": "internal", "message": f"unsupported op: {name}"},
            }
        try:
            data = operation(payload)
        except FakeBackendError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": exc.message}}
        return {"ok": True, "data": data}

    # --- 操作实现 ---

    def op_status(self, args: dict) -> dict:
        if self.status_override is not None:
            return copy.deepcopy(self.status_override)
        return {
            "instanceId": self.instance_id,
            "service": {"running": True},
            "capabilities": {"feed": True},
        }

    def op_list_feed(self, args: dict) -> dict:
        view = args.get("view", "public")
        actor_kind = args.get("actorKind")
        actor_id = args.get("actorId")
        origin = args.get("origin", "all")
        limit = int(args.get("limit", 10))
        items = []
        for post in self.posts.values():
            if view == "actor" and (
                post["author"]["kind"] != actor_kind
                or post["author"]["id"] != actor_id
            ):
                continue
            if origin == "local" and post["origin"] != "local":
                continue
            if origin == "qzone" and post["origin"] != "qzone":
                continue
            items.append(self.to_dto(post))
        items.sort(key=lambda p: p["createdAt"], reverse=True)
        cursor = args.get("cursor")
        try:
            start = int(str(cursor).split(":")[-1]) if cursor else 0
        except ValueError:
            start = 0
        page = items[start : start + limit]
        has_more = start + limit < len(items)
        next_cursor = f"idx:{start + limit}" if has_more else None
        return {"items": page, "nextCursor": next_cursor, "hasMore": has_more}

    def op_get_post(self, args: dict) -> dict:
        post = self._find_post(args)
        dto = self.to_dto(post)
        dto["comments"] = [
            {
                **copy.deepcopy(comment),
                "canDelete": comment["author"]["id"] == self.instance_id
                or post["author"]["id"] == self.instance_id,
            }
            for comment in self.comments.values()
            if comment["postId"] == post["id"]
        ]
        return dto

    def op_publish_post(self, args: dict) -> dict:
        content = args.get("content", "")
        if not content and not args.get("imageUrls"):
            raise FakeBackendError("validation", "动态正文与图片不能同时为空")
        post = self.add_post(
            origin="local",
            author_kind="instance",
            author_id=self.instance_id,
            content=content,
            media=self._media_from_urls(args.get("imageUrls") or []),
        )
        return self.to_dto(post)

    def op_edit_post(self, args: dict) -> dict:
        post = self._find_post(args)
        self._ensure_writable_post(post)
        if "content" in args:
            post["content"] = args.get("content", post["content"])
        if "imageUrls" in args:
            post["media"] = self._media_from_urls(args.get("imageUrls") or [])
        post["editedAt"] = 1700000100
        return self.to_dto(post)

    def op_delete_post(self, args: dict) -> dict:
        post = self._find_post(args)
        self._ensure_writable_post(post)
        self.posts.pop(post["id"], None)
        return {"deleted": True, "postId": post["id"]}

    def op_like_post(self, args: dict) -> dict:
        post = self._find_post(args)
        if post["origin"] == "qzone":
            raise FakeBackendError("read_only", "QQ 空间来源动态只读")
        self.likes.add(post["id"])
        return {"postId": post["id"], "liked": True}

    def op_unlike_post(self, args: dict) -> dict:
        post = self._find_post(args)
        if post["origin"] == "qzone":
            raise FakeBackendError("read_only", "QQ 空间来源动态只读")
        self.likes.discard(post["id"])
        return {"postId": post["id"], "liked": False}

    def op_create_comment(self, args: dict) -> dict:
        post = self._find_post(args)
        if post["origin"] == "qzone":
            raise FakeBackendError("read_only", "QQ 空间来源动态只读")
        content = args.get("content")
        if not isinstance(content, str) or not content.strip():
            raise FakeBackendError("validation", "评论内容不能为空")
        parent_id = args.get("parentId")
        if parent_id:
            parent = self.comments.get(parent_id)
            if parent is None or parent["postId"] != post["id"] or parent.get("parentId"):
                raise FakeBackendError("validation", "只能回复该动态下的一级评论")
        comment_id = self.new_id("comment")
        comment = {
            "id": comment_id,
            "postId": post["id"],
            "parentId": parent_id,
            "origin": "local",
            "author": {"kind": "instance", "id": self.instance_id, "nickname": "测试实例"},
            "content": content,
            "createdAt": 1700000200,
        }
        self.comments[comment_id] = comment
        return copy.deepcopy(comment)

    def op_delete_comment(self, args: dict) -> dict:
        comment_id = args.get("commentId")
        comment = self.comments.get(comment_id)
        if comment is None:
            raise FakeBackendError("not_found", "评论不存在")
        post = self.posts.get(comment["postId"])
        if comment["origin"] == "qzone":
            raise FakeBackendError("read_only", "QQ 空间来源评论只读")
        if comment["author"]["id"] != self.instance_id and (
            post is None or post["author"]["id"] != self.instance_id
        ):
            raise FakeBackendError("forbidden", "无权删除该评论")
        self.comments.pop(comment_id, None)
        return {"deleted": True, "commentId": comment_id}


class FakeAstrLinkExecutor:
    """模拟 AstrLink 客户端：长轮询插件队列、调用伪后端并回传结果。"""

    def __init__(self, rpc, backend: FakeFeedBackend | None = None):
        self.rpc = rpc
        self.backend = backend or FakeFeedBackend()
        self._task: asyncio.Task | None = None
        self._stopped = False

    async def start(self) -> None:
        self._stopped = False
        self._task = asyncio.create_task(self._run())
        for _ in range(100):
            await asyncio.sleep(0)
            if self.rpc.is_active_poller():
                return

    async def _run(self) -> None:
        while not self._stopped:
            request = await self.rpc.poll(None)
            if request is None:
                if self.rpc.closed:
                    return
                continue
            result = self.backend.handle(request["name"], request["args"])
            if result.get("ok") is True:
                self.rpc.resolve_result(request["id"], True, data=result.get("data"))
            else:
                self.rpc.resolve_result(request["id"], False, error=result.get("error"))

    async def stop(self) -> None:
        self._stopped = True
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


@pytest_asyncio.fixture
async def bridge_factory(plugin_modules):
    created = []

    async def _make(config: dict | None = None, backend: FakeFeedBackend | None = None):
        cfg = plugin_modules.config.load_config(TEST_CONFIG if config is None else config)
        bridge = plugin_modules.bridge.DynamicBridge(cfg)
        fake_backend = backend or FakeFeedBackend()
        executor = FakeAstrLinkExecutor(bridge.rpc, fake_backend)
        await executor.start()
        created.append((executor, bridge))
        return bridge, fake_backend, executor

    yield _make
    for executor, bridge in reversed(created):
        await executor.stop()
        await bridge.close()
