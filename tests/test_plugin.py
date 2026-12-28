"""插件生命周期、工具注册、静态边界与配置 schema 测试。"""

from __future__ import annotations

import asyncio
import json
import sys

import pytest


async def _wait_active(rpc):
    for _ in range(100):
        await asyncio.sleep(0)
        if rpc.is_active_poller():
            return
    raise AssertionError("poll 未进入活跃状态")


@pytest.mark.asyncio
async def test_initialize_and_terminate_cleanup(plugin_factory, web_request):
    plugin, context = plugin_factory()
    assert len(context.web_apis) == 3
    await plugin.initialize()
    web_request.reset({"waitSeconds": 1})
    poll_task = asyncio.create_task(plugin._handle_link_poll())
    await _wait_active(plugin._rpc)
    tool_task = asyncio.create_task(plugin.llm_view_feed(object(), target="public"))
    await asyncio.sleep(0)
    await plugin.terminate()
    poll_response = await asyncio.wait_for(poll_task, timeout=1)
    assert poll_response.status_code == 200
    tool_result = json.loads(await asyncio.wait_for(tool_task, timeout=1))
    assert tool_result["ok"] is False
    assert tool_result["error"]["code"] == "client_offline"
    assert plugin._rpc.pending_count == 0
    status = await plugin._handle_link_status()
    assert status.data["data"]["activePoller"] is False
    assert status.data["data"]["pending"] == 0
    web_request.reset({"waitSeconds": 1})
    stopped_poll = await plugin._handle_link_poll()
    assert stopped_poll.status_code == 503
    assert stopped_poll.data["code"] == "client_offline"


@pytest.mark.asyncio
async def test_initialize_with_bad_config_does_not_raise(plugin_factory):
    plugin, context = plugin_factory({"max_poll_wait_sec": 0})
    await plugin.initialize()
    assert len(context.web_apis) == 3
    assert plugin._rpc is None
    result = json.loads(await plugin.llm_view_feed(object(), target="public"))
    assert result["ok"] is False
    assert result["error"]["code"] == "config"


def test_plugin_registers_exactly_eight_llm_tools(plugin_modules):
    Plugin = plugin_modules.main.AstrLinkZonePlugin
    tools = {
        name: getattr(Plugin, name)
        for name in dir(Plugin)
        if name.startswith("llm_") and hasattr(getattr(Plugin, name), "_llm_tool_name")
    }
    assert len(tools) == 8
    names = {fn._llm_tool_name for fn in tools.values()}
    assert names == {
        "astrlink_view_feed",
        "astrlink_view_post",
        "astrlink_publish_post",
        "astrlink_edit_post",
        "astrlink_delete_post",
        "astrlink_like_post",
        "astrlink_comment_post",
        "astrlink_delete_comment",
    }
    for fn in tools.values():
        doc = fn.__doc__ or ""
        assert "只读" in doc, fn.__name__
        assert "QQ空间" in doc or "QQ 空间" in doc, fn.__name__
        assert "AstrLink" in doc and ("桥接" in doc or "客户端" in doc), fn.__name__
        assert "本地服务" not in doc, fn.__name__
        assert "令牌" not in doc, fn.__name__


def test_plugin_has_no_forbidden_integrations():
    """静态检查（AST）：无 Qzone/OneBot/Cookie/命令注册/出站 HTTP 库。"""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    sources = [root / "main.py", *sorted((root / "core").glob("*.py"))]
    forbidden_names = {
        "get_cookies",
        "call_action",
        "get_client",
        "filter_command",
        "aiohttp",
        "requests",
        "httpx",
        "urllib3",
    }
    forbidden_attrs = {"command", "get_cookies", "call_action", "get_client"}
    forbidden_strings = (
        "qzone.qq.com",
        "user.qzone",
        "ic2.qzone",
        "taotao.qq.com",
        "本地服务",
        "astrlink_base_url",
        "instance_token",
        "heartbeat_interval_sec",
        "request_timeout_sec",
    )
    forbidden_imports = {"aiohttp", "requests", "httpx", "urllib3"}

    for path in sources:
        text = path.read_text(encoding="utf-8")
        for marker in forbidden_strings:
            assert marker not in text, f"{path.name}: 发现遗留内容 {marker}"
        tree = ast.parse(text, filename=str(path))
        docstring_nodes = set()
        for node in ast.walk(tree):
            if (
                isinstance(
                    node,
                    (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
                )
                and node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
            ):
                docstring_nodes.add(id(node.body[0].value))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in forbidden_imports, f"{path.name}: import {alias.name}"
                    assert not alias.name.startswith("urllib.request")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert module.split(".")[0] not in forbidden_imports, (
                    f"{path.name}: from {module}"
                )
                assert not module.startswith("urllib.request")
            elif isinstance(node, ast.Name):
                assert node.id not in forbidden_names, f"{path.name}: 发现 {node.id}"
            elif isinstance(node, ast.Attribute):
                assert node.attr not in forbidden_attrs, (
                    f"{path.name}: 发现 .{node.attr}"
                )
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) in docstring_nodes:
                    continue
                lowered = node.value.lower()
                for marker in forbidden_strings:
                    assert marker not in lowered, f"{path.name}: 发现 {marker}"
                assert "get_cookies" not in lowered, f"{path.name}: 发现 get_cookies"

    schema = (root / "_conf_schema.json").read_text(encoding="utf-8")
    assert "qzone.qq.com" not in schema
    assert "astrlink_base_url" not in schema
    requirements = (root / "requirements.txt").read_text(encoding="utf-8").lower()
    assert "aiohttp" not in requirements


def test_tool_docstrings_match_signatures():
    """AstrBot 从 docstring 的 Args 段解析工具参数；参数名/类型必须与函数签名一致。"""
    import inspect
    import re

    import docstring_parser
    from conftest import PACKAGE_NAME

    Plugin = sys.modules[f"{PACKAGE_NAME}.main"].AstrLinkZonePlugin
    supported = {"string", "number", "object", "array", "boolean"}
    py_to_json = {
        "int": "number",
        "float": "number",
        "bool": "boolean",
        "str": "string",
        "dict": "object",
        "list": "array",
    }

    tools = [
        name
        for name in dir(Plugin)
        if name.startswith("llm_") and hasattr(getattr(Plugin, name), "_llm_tool_name")
    ]
    assert tools
    for method_name in tools:
        fn = getattr(Plugin, method_name)
        doc = docstring_parser.parse(fn.__doc__ or "")
        params = [p for p in doc.params]
        doc_names = [p.arg_name for p in params]
        sig = inspect.signature(fn)
        sig_params = [
            p.name
            for p in list(sig.parameters.values())[2:]  # 跳过 self, event
        ]
        assert doc_names == sig_params, (
            f"{method_name}: docstring 参数 {doc_names} != 签名 {sig_params}"
        )
        for param in params:
            assert param.type_name, f"{method_name}.{param.arg_name} 缺少类型注释"
            match = re.match(r"(\w+)\[(\w+)\]", param.type_name)
            type_name = match.group(1) if match else param.type_name
            sub_type = match.group(2) if match else None
            mapped = py_to_json.get(type_name, type_name)
            assert mapped in supported, (
                f"{method_name}.{param.arg_name} 类型不受支持: {param.type_name}"
            )
            if sub_type:
                assert py_to_json.get(sub_type, sub_type) in supported
            assert param.description, f"{method_name}.{param.arg_name} 缺少参数说明"
        assert doc.description and len(doc.description.strip()) > 10, (
            f"{method_name} 缺少工具描述"
        )
        for p in list(sig.parameters.values())[2:]:
            if p.default is not inspect.Parameter.empty and p.default not in (None, ""):
                entry = next(x for x in params if x.arg_name == p.name)
                assert "可选" in (entry.description or ""), (
                    f"{method_name}.{p.name} 应标注可选"
                )


def test_metadata_yaml_required_fields():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    text = (root / "metadata.yaml").read_text(encoding="utf-8")
    fields = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip().strip('"').strip("'")
    for required in ("name", "desc", "version", "author"):
        assert fields.get(required), f"metadata.yaml 缺少 {required}"
    assert fields["name"] == "astrbot_plugin_astrlink_zone_pro"
    assert fields["name"].isidentifier(), "name 必须是合法 Python 标识符"
    assert fields["display_name"] == "AstrLinkZonePro"
    assert fields["version"] == "0.1.1"
    assert fields["repo"].startswith("https://")
    assert fields["astrbot_version"] == ">=4.27.4"
    assert "AstrLink" in fields["desc"]


def test_config_schema_declares_new_fields_only():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    schema = json.loads((root / "_conf_schema.json").read_text(encoding="utf-8"))
    assert set(schema) == {"tool_timeout_sec", "max_poll_wait_sec"}
    tool_timeout = schema["tool_timeout_sec"]
    assert tool_timeout["type"] == "int"
    assert tool_timeout["default"] == 45
    assert tool_timeout["slider"]["min"] == 5
    assert tool_timeout["slider"]["max"] == 120
    max_poll = schema["max_poll_wait_sec"]
    assert max_poll["type"] == "int"
    assert max_poll["default"] == 20
    assert max_poll["slider"]["min"] == 1
    assert max_poll["slider"]["max"] == 30
    for entry in schema.values():
        assert "secret" not in entry
        assert entry.get("description")
