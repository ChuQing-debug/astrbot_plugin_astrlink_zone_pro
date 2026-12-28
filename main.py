"""AstrLinkZonePro 插件桥接（AstrBot Star 插件）。

本插件在 AstrBot 中注册插件扩展 Web API 路由（`/astrbot_plugin_astrlink_zone_pro/link/...`），
由 AstrLink 客户端长轮询领取 LLM 工具发出的动态流请求，在 AstrLink 本地执行后回传结果。
插件不主动发起任何出站 HTTP 请求，不保存任何凭据，不访问 QQ 空间接口、不获取 Cookie、
不调用 OneBot action，也不注册聊天命令或 Dashboard 页面。
"""

from __future__ import annotations

import asyncio
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.api.web import request

from . import PLUGIN_VERSION
from .core.bridge import DynamicBridge
from .core.config import ConfigError, PluginConfig, load_config
from .core.web import error_response, ok_response

ROUTE_PREFIX = "/astrbot_plugin_astrlink_zone_pro"
ROUTE_STATUS = f"{ROUTE_PREFIX}/link/status"
ROUTE_POLL = f"{ROUTE_PREFIX}/link/poll"
ROUTE_RESULT = f"{ROUTE_PREFIX}/link/result"

_CONFIG_ERROR_MESSAGE = "插件配置无效，请在 AstrBot 插件配置中修正后重载"


class AstrLinkZonePlugin(Star):
    """AstrLinkZonePro 插件桥接。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self._raw_config: dict[str, Any] = (
            dict(config) if isinstance(config, dict) else {}
        )
        self._config: PluginConfig | None = None
        self._config_error: str | None = None
        try:
            self._config = load_config(self._raw_config)
        except ConfigError as exc:
            self._config_error = str(exc)
            logger.warning("[astrlink_zone] 配置不完整或非法：%s", self._config_error)
        self._bridge = DynamicBridge(self._config, self._config_error)
        self._rpc = self._bridge.rpc
        self._register_web_apis()

    # --- 生命周期 ---

    def _register_web_apis(self) -> None:
        routes = (
            (ROUTE_STATUS, self._handle_link_status, ["GET"], "AstrLink 桥接状态"),
            (ROUTE_POLL, self._handle_link_poll, ["POST"], "AstrLink 桥接长轮询"),
            (ROUTE_RESULT, self._handle_link_result, ["POST"], "AstrLink 桥接结果回传"),
        )
        for route, handler, methods, desc in routes:
            try:
                self.context.register_web_api(route, handler, methods, desc)
            except Exception:  # noqa: BLE001 - 兼容不同 AstrBot 版本，不阻塞插件加载
                logger.warning("[astrlink_zone] 注册 Web API 路由失败：%s", route)

    async def initialize(self) -> None:
        """插件加载后的提示；路由已在 __init__ 注册，无需后台任务。"""
        if self._config_error or self._config is None:
            logger.warning(
                "[astrlink_zone] 插件配置无效，工具调用将返回配置错误：%s",
                self._config_error,
            )
            return
        logger.info("[astrlink_zone] 动态流插件桥接已就绪，等待 AstrLink 客户端轮询")

    async def terminate(self) -> None:
        """关闭桥接传输并取消所有挂起请求，唤醒正在等待的长轮询。"""
        await self._bridge.close()

    # --- 插件扩展 Web API（供 AstrLink 客户端轮询与回传结果） ---

    async def _read_json_body(self) -> dict[str, Any]:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001 - 空 body / 解析失败按空对象处理
            return {}
        return payload if isinstance(payload, dict) else {}

    async def _handle_link_status(self, **_: Any) -> Any:
        try:
            rpc = self._rpc
            data: dict[str, Any] = {
                "pluginVersion": PLUGIN_VERSION,
                "pending": rpc.pending_count if rpc is not None else 0,
                "activePoller": rpc.is_active_poller() if rpc is not None else False,
            }
            last_poll_at = rpc.last_poll_at if rpc is not None else None
            if last_poll_at is not None:
                data["lastPollAt"] = int(last_poll_at)
            return ok_response(data)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 不向调用方泄露内部细节
            logger.warning("[astrlink_zone] 处理 link/status 失败")
            return error_response(
                "internal", "插件内部错误，请稍后重试", status_code=500
            )

    async def _handle_link_poll(self, **_: Any) -> Any:
        try:
            rpc = self._rpc
            if rpc is None:
                return error_response(
                    "config", _CONFIG_ERROR_MESSAGE, status_code=503
                )
            if rpc.closed:
                return error_response(
                    "client_offline",
                    "AstrLink 插件桥接已停止，请重新启用插件",
                    status_code=503,
                )
            body = await self._read_json_body()
            request_payload = await rpc.poll(body.get("waitSeconds"))
            return ok_response(
                {
                    "request": request_payload,
                    "pluginVersion": PLUGIN_VERSION,
                    "pending": rpc.pending_count,
                }
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 不向调用方泄露内部细节
            logger.warning("[astrlink_zone] 处理 link/poll 失败")
            return error_response(
                "internal", "插件内部错误，请稍后重试", status_code=500
            )

    async def _handle_link_result(self, **_: Any) -> Any:
        try:
            rpc = self._rpc
            if rpc is None:
                return error_response(
                    "config", _CONFIG_ERROR_MESSAGE, status_code=503
                )
            body = await self._read_json_body()
            request_id = body.get("id")
            if not isinstance(request_id, str) or not request_id.strip():
                return error_response(
                    "validation", "id 必须是非空字符串", status_code=400
                )
            ok = body.get("ok")
            if not isinstance(ok, bool):
                return error_response(
                    "validation", "ok 必须是布尔值", status_code=400
                )
            request_id = request_id.strip()
            if ok:
                accepted = rpc.resolve_result(
                    request_id, True, data=body.get("data")
                )
            else:
                error = body.get("error")
                if error is None and ("code" in body or "message" in body):
                    error = {
                        "code": body.get("code"),
                        "message": body.get("message"),
                    }
                accepted = rpc.resolve_result(
                    request_id, False, error=error
                )
            if not accepted:
                return error_response(
                    "not_found", "请求不存在或已过期", status_code=404
                )
            return ok_response({"accepted": True})
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 不向调用方泄露内部细节
            logger.warning("[astrlink_zone] 处理 link/result 失败")
            return error_response(
                "internal", "插件内部错误，请稍后重试", status_code=500
            )

    # --- LLM 工具（动态流数据桥） ---

    @filter.llm_tool(name="astrlink_view_feed")
    async def llm_view_feed(
        self,
        event: AstrMessageEvent,
        target: str = "public",
        target_id: str = "",
        origin: str = "all",
        limit: int = 10,
        cursor: str = "",
    ) -> str:
        """通过 AstrLink 插件桥接查看 AstrLink 动态流列表。

        返回 JSON：ok 为 true 时 data.items 为动态摘要数组（含 post_id、作者、时间、正文截断、统计、来源与只读标记）。
        QQ空间来源的动态全部只读，不可点赞、评论、编辑或删除。读取用户本人或其他实例的动态时，
        必须显式指定 target=user 或 target=instance 并提供 target_id；写操作只能作用于本实例自己的本地动态。
        本工具由 AstrLink 客户端通过插件桥接执行，AstrLink 未连接时会快速返回 client_offline 错误。

        Args:
            target (string): 可选。读取范围：public=公共动态流，self=本实例自己的动态，user=指定用户（需 target_id），instance=指定实例（需 target_id）；默认 public。
            target_id (string): 可选。目标用户或实例的 ID；target 为 user 或 instance 时必填。
            origin (string): 可选。来源筛选：all=全部，local=仅本地动态，qzone=仅 QQ 空间来源（只读）；默认 all。
            limit (number): 可选。返回条数，1~50，默认 10。
            cursor (string): 可选。上一页返回的 next_cursor，用于加载更多。

        Returns:
            JSON 字符串。
        """
        return await self._bridge.view_feed(
            target=target,
            target_id=target_id,
            origin=origin,
            limit=limit,
            cursor=cursor,
        )

    @filter.llm_tool(name="astrlink_view_post")
    async def llm_view_post(self, event: AstrMessageEvent, post_id: str = "") -> str:
        """通过 AstrLink 插件桥接查看动态详情（完整正文、图片数量与媒体 ID、评论树）。

        返回 JSON：含 post_id、作者、正文、媒体列表、点赞/评论统计、权限标记（只读动态的 can_* 均为 false）
        与 comments 数组（每条含 comment_id、parent_id、作者、正文、是否可删除）。
        QQ空间来源的动态全部只读，不可点赞、评论、编辑或删除。
        本工具由 AstrLink 客户端通过插件桥接执行。

        Args:
            post_id (string): 动态 ID（post_id）。

        Returns:
            JSON 字符串。
        """
        return await self._bridge.view_post(post_id=post_id)

    @filter.llm_tool(name="astrlink_publish_post")
    async def llm_publish_post(
        self,
        event: AstrMessageEvent,
        content: str = "",
        image_urls: list[str] | None = None,
    ) -> str:
        """以本实例身份发布一条本地动态（由 AstrLink 客户端通过插件桥接执行）。

        仅能发布到本实例自己的动态流；作者身份由 AstrLink 中该实例的配置决定，不能冒充用户或其他实例。
        QQ空间来源的动态全部只读，不可点赞、评论、编辑或删除。图片仅支持 http/https 地址，最多 9 张；
        图片下载、大小与格式校验由 AstrLink 客户端完成。

        Args:
            content (string): 可选。动态正文，可为空但正文与图片不能同时为空。
            image_urls (array[string]): 可选。要随动态发布的图片地址列表（http/https，最多 9 张；由 AstrLink 下载并校验）。

        Returns:
            JSON 字符串，含新动态的 post_id 与摘要。
        """
        return await self._bridge.publish_post(content=content, image_urls=image_urls)

    @filter.llm_tool(name="astrlink_edit_post")
    async def llm_edit_post(
        self,
        event: AstrMessageEvent,
        post_id: str = "",
        content: str = "",
        image_urls: list[str] | None = None,
    ) -> str:
        """编辑本实例自己发布的本地动态（由 AstrLink 客户端通过插件桥接执行）。

        仅能编辑本实例自己的本地动态；编辑他人动态、QQ空间来源动态会被 AstrLink 拒绝（只读）。
        QQ空间来源的动态全部只读，不可点赞、评论、编辑或删除。
        不传 image_urls 时保留原有图片；传入 image_urls 时以新图片列表替换原图片。

        Args:
            post_id (string): 要编辑的动态 ID（post_id）。
            content (string): 可选。编辑后的正文；只改图片时可留空。
            image_urls (array[string]): 可选。替换后的图片地址列表（http/https，最多 9 张；由 AstrLink 下载并校验）；不传则保留原图片。

        Returns:
            JSON 字符串，含编辑后的动态摘要。
        """
        return await self._bridge.edit_post(
            post_id=post_id, content=content, image_urls=image_urls
        )

    @filter.llm_tool(name="astrlink_delete_post")
    async def llm_delete_post(self, event: AstrMessageEvent, post_id: str = "") -> str:
        """删除本实例自己发布的本地动态（由 AstrLink 客户端通过插件桥接执行）。

        仅能删除本实例自己的本地动态；删除他人动态或 QQ空间来源动态会被 AstrLink 拒绝（只读）。
        QQ空间来源的动态全部只读，不可点赞、评论、编辑或删除。

        Args:
            post_id (string): 要删除的动态 ID（post_id）。

        Returns:
            JSON 字符串，含删除结果。
        """
        return await self._bridge.delete_post(post_id=post_id)

    @filter.llm_tool(name="astrlink_like_post")
    async def llm_like_post(
        self, event: AstrMessageEvent, post_id: str = "", liked: bool = True
    ) -> str:
        """对本地动态点赞或取消赞（由 AstrLink 客户端通过插件桥接执行）。

        仅能对本地动态点赞/取消赞；QQ空间来源动态只读，点赞/取消赞会返回只读提示。
        同一实例对同一动态只计一次点赞，取消赞后再次点赞生效。

        Args:
            post_id (string): 目标动态 ID（post_id）。
            liked (boolean): 可选。true=点赞，false=取消赞，默认 true。

        Returns:
            JSON 字符串，含操作结果。
        """
        return await self._bridge.like_post(post_id=post_id, liked=liked)

    @filter.llm_tool(name="astrlink_comment_post")
    async def llm_comment_post(
        self,
        event: AstrMessageEvent,
        post_id: str = "",
        content: str = "",
        parent_id: str = "",
    ) -> str:
        """在本地动态下发表评论，或回复某条已有主评论（仅支持一层回复；由 AstrLink 客户端通过插件桥接执行）。

        仅能评论本地动态；QQ空间来源动态只读，评论或回复会返回只读提示。
        回复时 parent_id 必须指向该动态下的一条主评论（parent_id 为空的主评论）。

        Args:
            post_id (string): 目标动态 ID（post_id）。
            content (string): 可选。评论正文；发表评论时不能为空。
            parent_id (string): 可选。要回复的主评论 ID（comment_id）；留空表示发表一级评论。

        Returns:
            JSON 字符串，含新评论的 comment_id 与内容。
        """
        return await self._bridge.comment_post(
            post_id=post_id, content=content, parent_id=parent_id
        )

    @filter.llm_tool(name="astrlink_delete_comment")
    async def llm_delete_comment(
        self, event: AstrMessageEvent, comment_id: str = ""
    ) -> str:
        """删除评论（由 AstrLink 客户端通过插件桥接执行）。

        仅能删除本实例自己发表的评论，或本实例动态下符合权限的评论；QQ空间来源评论只读，不可删除。
        QQ空间来源的动态全部只读，不可点赞、评论、编辑或删除。

        Args:
            comment_id (string): 要删除的评论 ID（comment_id）。

        Returns:
            JSON 字符串，含删除结果。
        """
        return await self._bridge.delete_comment(comment_id=comment_id)
