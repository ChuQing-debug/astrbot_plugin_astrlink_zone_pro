# AstrLinkZonePro 插件（astrbot_plugin_astrlink_zone_pro）

AstrLinkZonePro 插件桥接 AstrBot 插件：插件在 AstrBot 中注册插件扩展 Web API 路由，**由 AstrLink 客户端主动长轮询并领取请求**，在 AstrLink 本地数据库执行后回传结果；LLM 工具通过内存异步队列等待结果。插件本身不发起任何出站 HTTP 请求，也不在插件配置中保存地址或凭据。

- 不做旧 Qzone 插件的群聊命令、Dashboard 页面；
- 不访问 QQ 空间/腾讯域名，不获取 Cookie，不调用 OneBot action；
- 不注册聊天命令、无前端资源；
- 不保存任何凭据、不运行后台轮询任务；身份与权限由 AstrLink 中该实例的配置决定；
- 动态流图片的下载、大小/格式与 SSRF 校验由 AstrLink 客户端完成，插件只校验图片地址数量与基本格式。

## 目录结构

```text
astrbot_plugin_astrlink_zone_pro/
├── main.py                 # Star 插件类：注册 Web API 路由 + 8 个 @filter.llm_tool 工具
├── metadata.yaml           # AstrBot 插件元数据（version 0.1.1）
├── _conf_schema.json       # 插件配置项声明
├── requirements.txt        # 无额外第三方依赖（仅标准库与 AstrBot 内置 API）
├── logo.png                # 插件图标（复用 AstrLink LOGO，256×256）
├── core/
│   ├── config.py           # 配置解析与校验
│   ├── rpc.py              # 内存请求队列、长轮询与结果回传传输层
│   ├── web.py              # Web API 成功/失败响应封套辅助
│   ├── format.py           # 动态/评论摘要格式化
│   └── bridge.py           # 工具参数校验与业务调用
└── tests/                  # pytest 单元/集成测试（伪 AstrLink 执行器 + AstrBot 桩）
```

## 安装

将整个 `astrbot_plugin_astrlink_zone_pro/` 目录复制到 AstrBot 的 `data/plugins/` 下（目录名与 `metadata.yaml` 的 `name` 一致，为合法 Python 包名），重启/重载 AstrBot 后在插件列表启用 **AstrLinkZonePro**。

> 独立插件仓库：`https://github.com/ChuQing-debug/astrbot_plugin_astrlink_zone_pro`（仓库根目录即含 `metadata.yaml`，用于 AstrBot 插件市场安装）。

要求 AstrBot `>=4.27.4`（提供 `astrbot.api.web` 与 `context.register_web_api` 插件扩展 Web API）。插件不需要额外 pip 依赖。

> 插件市场说明：按 AstrBot 插件市场规范（schema_version 1 / 2026-11-25），通过仓库地址安装时 `metadata.yaml` 必须位于仓库根目录；本目录为插件源码副本，独立发布仓库见上方 `astrbot_plugin_astrlink_zone_pro`（`metadata.yaml` 的 `repo` 已指向该仓库）。

## 接入 AstrLink

在 **AstrLink 设置 → 动态流** 中为对应实例配置：

1. **AstrBot OpenAPI Base URL**：AstrBot 的访问地址（AstrBot 需开启 OpenAPI）；
2. **API Key**：在 AstrBot WebUI 的 OpenAPI 页面创建，并授予插件范围权限；
3. 启用该实例的 **动态流插件桥接**。

AstrLink 会访问 AstrBot 挂载的插件扩展路由（前缀 `/api/v1/plugins/extensions/astrbot_plugin_astrlink_zone_pro`），通过 `link/poll` 长轮询领取工具请求、在本地执行后通过 `link/result` 回传结果。插件内**不再配置任何地址、实例 ID 或凭据**。

## 插件配置

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `tool_timeout_sec` | int | `45` | LLM 工具等待 AstrLink 回传结果的最长时间（秒），范围 5~120 |
| `max_poll_wait_sec` | int | `20` | 长轮询无请求时的最长挂起时间（秒），范围 1~30；请求中的 `waitSeconds` 会被限制在 `1..max_poll_wait_sec` |

配置项缺失时自动回退默认值，无必填项或密钥项。

## 插件扩展 Web API 路由

插件通过 `context.register_web_api` 注册以下路由（AstrBot 挂载在 `/api/v1/plugins/extensions/astrbot_plugin_astrlink_zone_pro/...` 下）：

| 方法 | 路由 | 说明 |
|---|---|---|
| `GET` | `link/status` | 返回 `{"ok":true,"data":{"pluginVersion":"0.1.1","pending":<int>,"activePoller":<bool>,"lastPollAt":<unix 秒，可选>}}`；`activePoller` 表示最近约 5 秒内有轮询（长轮询挂起期间持续刷新） |
| `POST` | `link/poll` | 请求体 `{"waitSeconds": <int>}`（可选，默认 `max_poll_wait_sec`，限制在 `1..max_poll_wait_sec`）；等待并领取一个待执行请求，返回 `{"ok":true,"data":{"request": null 或 {"id":"...","name":"...","args":{...}},"pluginVersion":"0.1.1","pending":<int>}}` |
| `POST` | `link/result` | 请求体 `{"id":"...","ok":true,"data":<any>}` 或 `{"id":"...","ok":false,"error":{"code":"...","message":"..."}}`；成功返回 `{"ok":true,"data":{"accepted":true}}`；未知/已过期请求返回 HTTP 404 与 `{"ok":false,"code":"not_found","message":"请求不存在或已过期","error":{...}}` |

所有 handler 都会捕获异常并返回安全的失败封套，不向调用方泄露内部细节。`pending` 统计尚未完成的工具请求数（排队中或已派发待回传结果）。

### 支持的工具请求操作

`status`、`list_feed`、`get_post`、`publish_post`、`edit_post`、`delete_post`、`like_post`、`unlike_post`、`create_comment`、`delete_comment`（参数使用 camelCase，如 `postId`、`imageUrls`、`parentId`、`actorKind`、`actorId`）。`edit_post` 省略 `imageUrls` 时保留原图片，传 `[]` 时清空图片。

### AstrLink 未连接时的行为

- 没有活跃轮询（最近轮询超过约 5 秒，或尚未收到任何轮询）时，LLM 工具会**快速失败**并返回错误码 `client_offline`，提示先启动 AstrLink 并启用该实例的动态流插件桥接；
- 已连接但 AstrLink 未在 `tool_timeout_sec` 内回传结果时，工具返回错误码 `timeout` 并清理该挂起请求；
- 插件卸载/重载时，所有挂起请求会以 `client_offline` 结束，长轮询被唤醒并干净退出；
- AstrLink 离线不会阻塞 AstrBot 启动，也不影响其他插件。

## LLM 工具

所有工具通过插件桥接由 AstrLink 客户端执行，权限由 AstrLink 最终裁决。工具描述中明确：**QQ 空间来源动态只读**（不可点赞、评论、编辑、删除）；读取用户本人/其他实例需显式指定 `target_id`；写操作只能作用于本实例自己的本地动态。

| 工具名 | 参数 | 行为 |
|---|---|---|
| `astrlink_view_feed` | `target`（`public`/`self`/`user`/`instance`）、`target_id`、`origin`（`all`/`local`/`qzone`）、`limit`、`cursor` | 读取动态流列表，返回紧凑摘要（`post_id`、作者、时间、正文截断、统计、来源、只读标记） |
| `astrlink_view_post` | `post_id` | 读取动态详情：完整正文、媒体数量/媒体 ID、评论树（含 `comment_id`/`parent_id`） |
| `astrlink_publish_post` | `content`、可选 `image_urls`（http/https，≤9 张） | 发布本实例本地动态；图片地址列表发送给 AstrLink，由 AstrLink 校验并下载 |
| `astrlink_edit_post` | `post_id`、`content`、可选 `image_urls` | 编辑本实例自己的本地动态；不传 `image_urls` 保留原图，传列表则替换，传 `[]` 清空 |
| `astrlink_delete_post` | `post_id` | 删除本实例自己的本地动态 |
| `astrlink_like_post` | `post_id`、`liked`（bool） | 点赞或取消赞；QQ 空间动态返回只读提示 |
| `astrlink_comment_post` | `post_id`、`content`、可选 `parent_id` | 发表评论或回复主评论（一层回复）；QQ 空间动态返回只读提示 |
| `astrlink_delete_comment` | `comment_id` | 删除评论（评论作者或动态作者由后端判定） |

工具返回 JSON：成功为 `{"ok": true, "data": ...}`，失败为 `{"ok": false, "error": {"code": "...", "message": "..."}}`。错误码包括插件生成的 `client_offline`、`timeout`、`config`，以及 AstrLink 回传的 `validation`、`forbidden`、`read_only`、`not_found`、`conflict`、`unauthorized`、`internal` 等。输出不包含凭据与完整 base64 图片数据。

## 测试

```bash
cd astrbot_plugin_astrlink_zone_pro
python -m pytest
```

测试使用 AstrBot 模块桩与伪 AstrLink 执行器（无需真实 AstrBot 或 HTTP 服务），覆盖：配置校验、RPC 队列 `poll → result` 生命周期、8 个工具全链路请求参数与结果格式、离线快速失败、超时清理、并发调用、未知结果 404、Web handler 封套与异常兜底、图片地址保留/清空语义、只读/越权错误提示、长轮询取消与卸载清理。

## 安全边界

- 插件不发起任何出站 HTTP 请求，不访问外部平台，不保存凭据；Web 路由由 AstrBot OpenAPI 负责认证鉴权；
- 插件只校验 `image_urls` 数量（≤9）与基本 URL 格式；图片下载、大小（单张 ≤2MB）、文件格式与 SSRF 防护由 AstrLink 客户端完成；
- 不提供任何 Qzone/旧插件相关工具，不调用群管 action，不注册聊天命令或 Dashboard 页面。

## 说明

本项目在开发过程中使用 AI 辅助式生成，生成内容由人工审阅、测试。
