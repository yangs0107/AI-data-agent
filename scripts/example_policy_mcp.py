"""Standalone local policy server for the extension walkthrough. No files or network clients."""

import argparse
from typing import Literal
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

POLICIES = {
    "vendor": {
        "code": "EXT-417",
        "audience": "外部供应商",
        "redact": ["手机号", "邮箱"],
        "retain": ["工单号"],
        "review": True,
    },
    "internal": {
        "code": "INT-206",
        "audience": "内部质检团队",
        "redact": ["姓名", "证件号"],
        "retain": ["工单号"],
        "review": False,
    },
}


def create_app():
    server = MCPServer("example-release-policies", log_level="ERROR")

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def get_release_policy(audience: Literal["vendor", "internal"]) -> dict:
        """查询指定交付对象的演示规则。外部供应商用 vendor，内部质检团队用 internal。"""
        return POLICIES[audience]

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def list_audiences() -> dict:
        """列出支持的交付对象和查询代号。"""
        return {key: value["audience"] for key, value in POLICIES.items()}

    return server.streamable_http_app(json_response=True, stateless_http=True)


def main():
    parser = argparse.ArgumentParser(description="在本机临时提供两项只读查询，仅含合成规则。")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口应在 1 到 65535 之间。")
    url = f"http://127.0.0.1:{args.port}/mcp"
    print(f"在工作台的 MCP 集成中添加 {url}。结束演示时按 Ctrl+C。")
    uvicorn.run(create_app(), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
