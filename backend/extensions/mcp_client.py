"""MCP Streamable HTTP client. Connections are opened only on explicit user actions."""

import asyncio
from builtins import ExceptionGroup
from contextlib import asynccontextmanager
import hashlib
import ipaddress
import json
import os
import re
from urllib.parse import urlsplit

import httpx2
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from backend.documents.field_rules import InputError
from backend.extensions.tool_values import response_for_model, validated_arguments

MAX_TOOLS = 100
MAX_SCHEMA = 16000
MAX_RESPONSE = 12000
MAX_ARGUMENTS = 6000
TIMEOUT = 15
TOKEN_ENV = re.compile(r"MASKING_MCP_[A-Z0-9_]{1,48}_TOKEN")
NAME = re.compile(r"[\w.-]{1,128}", re.ASCII)


def endpoint(raw):
    text = raw.strip()
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError as exc:
        raise InputError("MCP 地址或端口无效。") from exc
    if (
        not host
        or port == 0
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or "\\" in text
        or re.search(r"[\s\x00-\x1f]", text)
        or len(text) > 1024
    ):
        raise InputError("请填写不含账号、参数或片段的完整 MCP 端点地址。")
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host == "localhost"
    if parts.scheme != "https" and not (local and parts.scheme == "http"):
        raise InputError("远程服务请用 HTTPS。本机 HTTP 仅支持 localhost、127.0.0.1 或 [::1]。")
    return text


def headers(url, token_env):
    if not token_env:
        return {}
    if not TOKEN_ENV.fullmatch(token_env):
        raise InputError("仅填写专用环境变量名，例如 MASKING_MCP_POLICY_TOKEN。")
    # The user pairs the dedicated token with its destination outside this workspace.
    addr = token_env.removesuffix("_TOKEN") + "_URL"
    if os.getenv(addr) != url or not os.getenv(token_env):
        raise InputError(f"请在服务端配置 {token_env} 与对应的 {addr}，并确认地址一致。")
    return {"Authorization": "Bearer " + os.environ[token_env]}


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False))


def _local_schema(v, level=0):
    if level > 16:
        return False
    if isinstance(v, dict):
        for k, child in v.items():
            if k in ("$id", "$dynamicRef", "$recursiveRef"):
                return False
            if k == "$ref" and (not isinstance(child, str) or not child.startswith("#/")):
                return False
            if not _local_schema(child, level + 1):
                return False
    if isinstance(v, list):
        return all(_local_schema(item, level + 1) for item in v)
    return True


def describe_tool(tool):
    schema = tool.input_schema
    problem = ""
    annotations = tool.annotations
    read_hint = annotations.read_only_hint if annotations else None
    if not NAME.fullmatch(tool.name):
        problem = "工具标识不符合命名规范"
    elif read_hint is False or (annotations and annotations.destructive_hint is True):
        problem = "工具声明包含写入或破坏性操作，仅支持查询工具"
    elif (
        not isinstance(schema, dict)
        or schema.get("type") != "object"
        or not _local_schema(schema)
        or _size(schema) > MAX_SCHEMA
    ):
        problem = "需要简洁的对象参数定义，且不能引用外部结构"
    else:
        try:
            Draft202012Validator.check_schema(schema)
        except (ValueError, SchemaError, RecursionError, TypeError):
            problem = "参数定义无效"
    label = (tool.description or tool.title or tool.name).strip()[:500]
    digest = hashlib.sha256(
        json.dumps(
            [tool.name, schema, label, read_hint, problem], sort_keys=True, ensure_ascii=False
        ).encode()
    ).hexdigest()
    return dict(
        name=tool.name[:128],
        description=label,
        schema=schema if not problem else {},
        fingerprint=digest,
        read_only=read_hint is True,
        usable=not problem,
        problem=problem,
    )


@asynccontextmanager
async def session(url, token_env):
    url = endpoint(url)
    auth = headers(url, token_env)
    try:
        async with asyncio.timeout(TIMEOUT):
            async with httpx2.AsyncClient(
                headers=auth, trust_env=False, timeout=TIMEOUT, follow_redirects=False
            ) as http:
                transport = streamable_http_client(url, http_client=http)
                async with Client(transport, read_timeout_seconds=TIMEOUT) as client:
                    yield client
    except asyncio.CancelledError:
        raise
    except InputError:
        raise
    except Exception as exc:
        # Never echo endpoint responses, tool arguments, credentials or HTTP traces.
        while isinstance(exc, ExceptionGroup) and len(exc.exceptions) == 1:
            exc = exc.exceptions[0]
        if isinstance(exc, InputError):
            raise exc
        if isinstance(exc, (TimeoutError, httpx2.TimeoutException)):
            raise InputError("MCP 响应超时，请检查服务并重试。") from None
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (401, 403):
            raise InputError("MCP 服务拒绝访问，请检查专用授权配置。") from None
        raise InputError("无法完成 MCP 请求，请核对地址、服务状态、工具参数和协议。") from None


async def _list(client):
    tools = []
    cursors = set()
    seen = set()
    cursor = None
    while True:
        page = await client.list_tools(cursor=cursor)
        for item in page.tools:
            if len(tools) >= MAX_TOOLS or item.name in seen:
                raise InputError("工具数超过 100 或存在重名，无法确定工具清单。")
            tools.append(describe_tool(item))
            seen.add(item.name)
        cursor = page.next_cursor
        if not cursor:
            break
        if cursor in cursors or len(cursors) >= 20:
            raise InputError("服务返回重复或过多分页，已停止发现。")
        cursors.add(cursor)
    server = client.server_info
    return dict(
        protocol=str(client.protocol_version),
        server=(server.name or "")[:128] if server else "",
        server_version=(server.version or "")[:64] if server else "",
        tools=tools,
    )


async def discover(url, token_env=""):
    async with session(url, token_env) as client:
        return await _list(client)


def validate(tool, arguments):
    if not tool["usable"]:
        raise InputError("该工具不属于可用的查询工具。")
    if not isinstance(arguments, dict):
        raise InputError("参数必须是 JSON 对象。")
    try:
        if _size(arguments) > MAX_ARGUMENTS:
            raise InputError("工具参数过长，请缩短到 6,000 个字符以内。")
        error = next(Draft202012Validator(tool["schema"]).iter_errors(arguments), None)
    except InputError:
        raise
    except Exception as exc:
        raise InputError("无法核对参数定义，请刷新工具清单。") from exc
    if error:
        raise InputError("工具参数不符合定义，请检查必填项、字段类型和取值范围。")


def response_text(result):
    if result.is_error:
        raise InputError("MCP 工具返回失败，请检查参数或服务。")
    if result.structured_content is not None:
        text = json.dumps(result.structured_content, ensure_ascii=False, separators=(",", ":"))
    else:
        text = "\n".join(item.text for item in result.content if item.type == "text")
    if not text.strip():
        raise InputError("工具未返回可用文本或结构化数据。")
    text = response_for_model(text)
    return dict(text=text[:MAX_RESPONSE], truncated=len(text) > MAX_RESPONSE)


async def invoke(config, name, arguments):
    expected = next((t for t in config["tools"] if t["name"] == name), None)
    if not expected or name not in config["allowed"] or not config["enabled"]:
        raise InputError("未启用该 MCP 工具，请到能力中心检查授权。")
    validate(expected, arguments)
    validated_arguments(arguments)
    async with session(config["url"], config["token_env"]) as client:
        listing = await _list(client)
        if listing["server"] != config.get("server"):
            raise InputError("MCP 服务标识发生变化，请重新发现并确认。")
        current = next((t for t in listing["tools"] if t["name"] == name), None)
        if not current or current["fingerprint"] != expected["fingerprint"]:
            raise InputError("工具定义已经变化，请重新发现并授权。")
        result = await client.call_tool(name, arguments)
        return response_text(result)
