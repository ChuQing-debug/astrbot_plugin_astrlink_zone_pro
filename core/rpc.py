"""AstrLinkZonePro 插件 RPC 传输层。

插件不主动向 AstrLink 发起 HTTP 请求：LLM 工具把请求放入内存队列并等待结果，
AstrLink 客户端通过 AstrBot 插件扩展 Web API 长轮询领取请求，在本地执行后回传结果。
"""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any

from .config import PluginConfig

ACTIVE_POLL_WINDOW_SEC = 5.0
POLL_REFRESH_SEC = 1.0
MAX_ERROR_MESSAGE_LEN = 300

CLIENT_OFFLINE_MESSAGE = (
    "AstrLink 未连接：请先启动 AstrLink 并启用该实例的动态流插件桥接"
)

_FALLBACK_MESSAGES: dict[str, str] = {
    "validation": "请求参数不合法，请检查后重试",
    "forbidden": "没有权限执行该操作（只能修改或删除本实例自己发布的本地动态）",
    "read_only": "QQ 空间来源的动态为只读内容，不支持点赞、评论、编辑或删除",
    "not_found": "目标动态或评论不存在，可能已被删除",
    "conflict": "操作冲突，请刷新后重试",
    "unauthorized": (
        "AstrLink 桥接请求未通过认证，请在 AstrLink 设置 → 动态流中检查该实例的 AstrBot OpenAPI 配置"
    ),
    "internal": "AstrLink 内部错误，请稍后重试",
    "network": "AstrLink 暂时不可用，请稍后重试",
    "legacy_unavailable": "AstrLink 暂时不可用，请稍后重试",
    "legacy_auth_failed": "外部来源凭据无效，请在 AstrLink 设置 → 动态流中重新配置",
    "client_offline": CLIENT_OFFLINE_MESSAGE,
    "timeout": "AstrLink 未在限定时间内响应，请确认 AstrLink 正在运行并已启用该实例的动态流插件桥接",
}

_FIXED_MESSAGE_CODES = frozenset({"unauthorized", "read_only"})


class FeedClientError(Exception):
    """RPC 错误：携带稳定的错误码与可直接展示给工具调用方的中文提示。"""

    def __init__(self, code: str, message: str, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass(frozen=True)
class FeedListPage:
    items: list[dict[str, Any]]
    next_cursor: str | None
    has_more: bool


@dataclass(frozen=True)
class _RpcResult:
    ok: bool
    data: Any = None
    error: FeedClientError | None = None


@dataclass
class _PendingRequest:
    request_id: str
    name: str
    args: dict[str, Any]
    future: asyncio.Future[_RpcResult]
    created_at: float


def sanitize_error_message(message: str) -> str:
    """规范化并截断错误提示，不向工具调用方暴露过长或带控制字符的文本。"""
    text = " ".join(str(message).strip().split())
    return text[:MAX_ERROR_MESSAGE_LEN]


def normalize_remote_error(error: object) -> FeedClientError:
    """把 AstrLink 回传的 error 对象规范化为 FeedClientError。"""
    raw_code: str | None = None
    raw_message: str | None = None
    if isinstance(error, dict):
        code_value = error.get("code")
        if isinstance(code_value, str) and code_value.strip():
            raw_code = code_value.strip()
        message_value = error.get("message")
        if isinstance(message_value, str) and message_value.strip():
            raw_message = message_value.strip()
        nested = error.get("error")
        if isinstance(nested, dict):
            if raw_code is None:
                nested_code = nested.get("code")
                if isinstance(nested_code, str) and nested_code.strip():
                    raw_code = nested_code.strip()
            if raw_message is None:
                nested_message = nested.get("message")
                if isinstance(nested_message, str) and nested_message.strip():
                    raw_message = nested_message.strip()
        detail = error.get("detail")
        if raw_message is None and isinstance(detail, str) and detail.strip():
            raw_message = detail.strip()
    elif isinstance(error, str) and error.strip():
        raw_message = error.strip()

    code = (raw_code or "").strip().lower().replace("-", "_")
    if code in ("readonly", "read_only"):
        code = "read_only"
    if not code:
        code = "internal"

    if code in _FIXED_MESSAGE_CODES:
        message = _FALLBACK_MESSAGES[code]
    else:
        message = sanitize_error_message(
            raw_message or _FALLBACK_MESSAGES.get(code, "AstrLink 请求失败")
        )
    return FeedClientError(code, message)


def normalize_poll_wait(value: object, max_wait: int) -> float:
    """解析 poll 请求的 waitSeconds：缺失/非法回退上限，合法值限制在 1..max_wait。"""
    maximum = float(max(1, int(max_wait)))
    if value is None or isinstance(value, bool):
        return maximum
    candidate: float | None = None
    if isinstance(value, (int, float)):
        candidate = float(value)
    elif isinstance(value, str) and value.strip():
        try:
            candidate = float(value.strip())
        except ValueError:
            candidate = None
    if candidate is None or not math.isfinite(candidate):
        return maximum
    return max(1.0, min(maximum, candidate))


def _parse_page(data: object) -> FeedListPage:
    if not isinstance(data, dict):
        raise FeedClientError("internal", "AstrLink 返回的动态列表格式不正确")
    items = data.get("items")
    if not isinstance(items, list):
        items = []
    items = [item for item in items if isinstance(item, dict)]
    next_cursor = data.get("nextCursor", data.get("next_cursor"))
    if not isinstance(next_cursor, str) or not next_cursor:
        next_cursor = None
    has_more = bool(data.get("hasMore", data.get("has_more", next_cursor is not None)))
    return FeedListPage(items=items, next_cursor=next_cursor, has_more=has_more)


class FeedRpcTransport:
    """插件与 AstrLink 之间的内存请求队列与长轮询传输。"""

    def __init__(self, config: PluginConfig):
        self.config = config
        self.tool_timeout_sec = float(config.tool_timeout_sec)
        self.max_poll_wait_sec = int(config.max_poll_wait_sec)
        self._pending: dict[str, _PendingRequest] = {}
        self._queue: deque[str] = deque()
        self._wakeup = asyncio.Event()
        self._last_poll_at: float | None = None
        self._closed = False

    # --- 状态 ---

    @property
    def pending_count(self) -> int:
        """当前未完成（排队中或已派发待回传结果）的工具请求数。"""
        return len(self._pending)

    @property
    def last_poll_at(self) -> float | None:
        return self._last_poll_at

    @property
    def closed(self) -> bool:
        return self._closed

    def is_active_poller(self, now: float | None = None) -> bool:
        """最近 active 窗口内是否有 AstrLink 轮询。"""
        if self._closed or self._last_poll_at is None:
            return False
        current = time.time() if now is None else now
        return (current - self._last_poll_at) <= ACTIVE_POLL_WINDOW_SEC

    # --- AstrLink 侧接口 ---

    async def poll(self, wait_seconds: object = None) -> dict[str, Any] | None:
        """等待并领取一个待执行请求；超时/关闭/取消时返回 None 或抛出取消。"""
        if self._closed:
            return None
        wait = normalize_poll_wait(wait_seconds, self.max_poll_wait_sec)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        self._last_poll_at = time.time()
        while True:
            if self._closed:
                return None
            request = self._next_request()
            if request is not None:
                self._last_poll_at = time.time()
                return request
            remaining = deadline - loop.time()
            if remaining <= 0:
                self._last_poll_at = time.time()
                return None
            # 先 clear 再复查，避免在 clear 与 wait 之间丢失唤醒。
            self._wakeup.clear()
            request = self._next_request()
            if request is not None:
                self._last_poll_at = time.time()
                return request
            if self._closed:
                return None
            try:
                await asyncio.wait_for(
                    self._wakeup.wait(),
                    timeout=min(remaining, POLL_REFRESH_SEC),
                )
            except asyncio.TimeoutError:
                # 长轮询挂起期间持续刷新时间戳，使 activePoller 在长轮询期间保持为 true。
                self._last_poll_at = time.time()

    def resolve_result(
        self,
        request_id: str,
        ok: bool,
        *,
        data: Any = None,
        error: object = None,
    ) -> bool:
        """用 AstrLink 回传的结果完成对应请求；未知/已过期返回 False。"""
        pending = self._pending.get(request_id)
        if pending is None or pending.future.done():
            self._pending.pop(request_id, None)
            return False
        self._pending.pop(request_id, None)
        try:
            self._queue.remove(request_id)
        except ValueError:
            pass
        if ok:
            pending.future.set_result(_RpcResult(ok=True, data=data))
        else:
            pending.future.set_result(
                _RpcResult(ok=False, error=normalize_remote_error(error))
            )
        return True

    def _next_request(self) -> dict[str, Any] | None:
        while self._queue:
            request_id = self._queue.popleft()
            pending = self._pending.get(request_id)
            if pending is None:
                continue
            if pending.future.done():
                self._pending.pop(request_id, None)
                continue
            return {
                "id": request_id,
                "name": pending.name,
                "args": dict(pending.args),
            }
        return None

    # --- 工具侧调用接口 ---

    def _require_online(self) -> None:
        if self._closed:
            raise FeedClientError("client_offline", CLIENT_OFFLINE_MESSAGE)
        last = self._last_poll_at
        if last is None or (time.time() - last) > ACTIVE_POLL_WINDOW_SEC:
            raise FeedClientError("client_offline", CLIENT_OFFLINE_MESSAGE)

    async def call(
        self,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """入队一个 RPC 请求并等待 AstrLink 回传结果。"""
        self._require_online()
        effective_timeout = (
            self.tool_timeout_sec if timeout is None else float(timeout)
        )
        loop = asyncio.get_running_loop()
        request_id = uuid.uuid4().hex
        pending = _PendingRequest(
            request_id=request_id,
            name=name,
            args=dict(args or {}),
            future=loop.create_future(),
            created_at=time.time(),
        )
        self._pending[request_id] = pending
        self._queue.append(request_id)
        self._wakeup.set()
        try:
            result = await asyncio.wait_for(pending.future, timeout=effective_timeout)
        except asyncio.TimeoutError:
            self._discard(request_id)
            raise FeedClientError(
                "timeout",
                (
                    f"AstrLink 未在 {effective_timeout:g} 秒内响应："
                    "请确认 AstrLink 正在运行并已启用该实例的动态流插件桥接"
                ),
            ) from None
        except asyncio.CancelledError:
            self._discard(request_id)
            raise
        if result.ok:
            return result.data
        raise result.error or FeedClientError("internal", "AstrLink 请求失败")

    def _discard(self, request_id: str) -> None:
        pending = self._pending.pop(request_id, None)
        try:
            self._queue.remove(request_id)
        except ValueError:
            pass
        if pending is not None and not pending.future.done():
            pending.future.cancel()

    async def close(self) -> None:
        """关闭传输：取消所有挂起请求并唤醒长轮询。"""
        self._closed = True
        pending_items = list(self._pending.values())
        self._pending.clear()
        self._queue.clear()
        for pending in pending_items:
            if not pending.future.done():
                pending.future.set_result(
                    _RpcResult(
                        ok=False,
                        error=FeedClientError(
                            "client_offline",
                            "AstrLink 插件正在停止，请求已取消",
                        ),
                    )
                )
        self._wakeup.set()

    # --- 业务操作封装（返回与旧 HTTP 客户端一致的数据形状） ---

    async def status(self) -> dict[str, Any]:
        data = await self.call("status", {})
        return data if isinstance(data, dict) else {}

    async def list_feed(
        self,
        *,
        view: str,
        actor_kind: str | None = None,
        actor_id: str | None = None,
        origin: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> FeedListPage:
        args: dict[str, Any] = {"view": view}
        if actor_kind is not None:
            args["actorKind"] = actor_kind
        if actor_id is not None:
            args["actorId"] = actor_id
        if origin is not None:
            args["origin"] = origin
        if cursor is not None:
            args["cursor"] = cursor
        if limit is not None:
            args["limit"] = limit
        data = await self.call("list_feed", args)
        return _parse_page(data)

    async def get_post(self, post_id: str) -> dict[str, Any]:
        data = await self.call("get_post", {"postId": post_id})
        if not isinstance(data, dict):
            raise FeedClientError("internal", "AstrLink 返回的动态详情格式不正确")
        return data

    async def publish_post(
        self, content: str, image_urls: list[str] | None = None
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"content": content}
        if image_urls is not None:
            args["imageUrls"] = list(image_urls)
        data = await self.call("publish_post", args)
        if not isinstance(data, dict):
            raise FeedClientError("internal", "AstrLink 返回的发布结果格式不正确")
        return data

    async def edit_post(
        self,
        post_id: str,
        content: str,
        image_urls: list[str] | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"postId": post_id, "content": content}
        if image_urls is not None:
            args["imageUrls"] = list(image_urls)
        data = await self.call("edit_post", args)
        if not isinstance(data, dict):
            raise FeedClientError("internal", "AstrLink 返回的编辑结果格式不正确")
        return data

    async def delete_post(self, post_id: str) -> None:
        await self.call("delete_post", {"postId": post_id})

    async def like_post(self, post_id: str) -> None:
        await self.call("like_post", {"postId": post_id})

    async def unlike_post(self, post_id: str) -> None:
        await self.call("unlike_post", {"postId": post_id})

    async def create_comment(
        self, post_id: str, content: str, parent_id: str | None = None
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"postId": post_id, "content": content}
        if parent_id:
            args["parentId"] = parent_id
        data = await self.call("create_comment", args)
        if not isinstance(data, dict):
            raise FeedClientError("internal", "AstrLink 返回的评论结果格式不正确")
        return data

    async def delete_comment(self, comment_id: str) -> None:
        await self.call("delete_comment", {"commentId": comment_id})
