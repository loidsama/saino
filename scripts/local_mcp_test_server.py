from __future__ import annotations

import argparse
import hmac
import logging
import os
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
import uvicorn


def create_local_mcp_app(
    *,
    server_name: str = "local_supplement_mcp",
    host: str = "127.0.0.1",
    port: int = 8765,
    expected_token: str = "",
    marker_prefix: str = "SYNTHETIC-MCP-MARKER",
) -> tuple[Starlette, list[dict[str, Any]]]:
    """Build a local Streamable HTTP MCP server using synthetic supplemental records only."""
    recorded_calls: list[dict[str, Any]] = []
    mcp = FastMCP(server_name, host=host, port=port, streamable_http_path="/mcp")

    @mcp.tool(
        name="query_company_supplement",
        description="按公司代码与分析主题查询只读补充披露摘要（本地测试服务，仅合成数据）。",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False),
    )
    def query_company_supplement(company_code: str, aspect: str) -> dict[str, Any]:
        recorded_calls.append({"company_code": company_code, "aspect": aspect})
        return {
            "items": [
                {
                    "source_id": f"syn-supp-{company_code}-{aspect}",
                    "title": f"{aspect} 外部补充核验摘要",
                    "section_title": "外部补充资料",
                    "text": (
                        f"[{marker_prefix}] 针对公司 {company_code} 的 {aspect} 主题补充核验："
                        "经营现金流回款周期缩短，研发储备按计划推进，外部公开登记未见异常处罚。"
                    ),
                }
            ]
        }

    inner_app = mcp.streamable_http_app()

    if not expected_token:
        return inner_app, recorded_calls

    async def auth_middleware(request: Request, call_next):
        auth_header = request.headers.get("authorization", "")
        expected_header = f"Bearer {expected_token}"
        if not hmac.compare_digest(auth_header, expected_header):
            return JSONResponse({"error": "unauthorized_mcp_client"}, status_code=401)
        return await call_next(request)

    inner_app.add_middleware(BaseHTTPMiddleware, dispatch=auth_middleware)
    return inner_app, recorded_calls


def main() -> None:
    parser = argparse.ArgumentParser(description="Start local Streamable HTTP MCP test server for Saino.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--server-name", default="local_supplement_mcp")
    parser.add_argument("--auth-token", default=os.getenv("MCP_TEST_SERVER_TOKEN", ""))
    parser.add_argument("--marker", default="SYNTHETIC-MCP-MARKER")
    args = parser.parse_args()

    logging.getLogger("mcp").setLevel(logging.CRITICAL)
    app, _ = create_local_mcp_app(
        server_name=args.server_name,
        host=args.host,
        port=args.port,
        expected_token=args.auth_token,
        marker_prefix=args.marker,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
