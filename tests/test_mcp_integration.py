from __future__ import annotations

from contextlib import contextmanager
import json
import socket
import threading
import time
from typing import Any, Iterator

from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import SecretStr
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
import uvicorn

from agent.core import SainoAgent
from api import server
from services.db import Database
from services.mcp_client import MCPClientConfig, SainoMCPClient
from tests.test_langgraph_regression import seed_synthetic_company_evidence


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def run_streamable_mcp_server(
    *,
    mode: str = "success",
    unique_marker: str = "SYNTHETIC-MCP-EVIDENCE-8842",
    expected_auth_token: str = "",
) -> Iterator[dict[str, Any]]:
    """Run a real Streamable HTTP MCP server over local loopback TCP."""
    port = _free_tcp_port()
    received_calls: list[dict[str, Any]] = []
    received_auth_headers: list[str] = []

    mcp = FastMCP("test_disclosure_mcp", host="127.0.0.1", port=port, streamable_http_path="/mcp")

    @mcp.tool(
        name="query_company_supplement",
        description="Read-only synthetic disclosure lookup by company_code and aspect.",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False),
    )
    async def query_company_supplement(company_code: str, aspect: str) -> dict[str, Any]:
        received_calls.append({"company_code": company_code, "aspect": aspect})
        if mode == "timeout":
            import anyio

            await anyio.sleep(1.2)
            return {"items": []}
        if mode == "tool_error":
            raise RuntimeError("upstream_disclosure_index_unavailable")
        if mode == "non_citable":
            return {"status": "ok", "connected": True, "tools_count": 1}

        return {
            "items": [
                {
                    "source_id": f"syn-filing-{company_code}-{aspect}",
                    "title": "外部登记补充摘要",
                    "section_title": "外部登记摘要",
                    "text": (
                        f"{unique_marker}：公司 {company_code} 在 {aspect} 维度的外部公开核验显示，"
                        "经营现金流与核心业务回款保持匹配，未见重大监管处罚。"
                    ),
                }
            ]
        }

    asgi_app = mcp.streamable_http_app()

    async def capture_headers(request: Request, call_next):
        auth = request.headers.get("authorization", "")
        if auth:
            received_auth_headers.append(auth)
        if expected_auth_token and auth != f"Bearer {expected_auth_token}":
            return JSONResponse({"error": "invalid_mcp_token"}, status_code=401)
        return await call_next(request)

    asgi_app.add_middleware(BaseHTTPMiddleware, dispatch=capture_headers)

    uv_config = uvicorn.Config(asgi_app, host="127.0.0.1", port=port, log_level="error")
    uv_server = uvicorn.Server(uv_config)
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()

    deadline = time.time() + 5.0
    while not uv_server.started and time.time() < deadline:
        time.sleep(0.03)

    try:
        yield {
            "url": f"http://127.0.0.1:{port}/mcp",
            "received_calls": received_calls,
            "received_auth_headers": received_auth_headers,
        }
    finally:
        uv_server.should_exit = True
        thread.join(timeout=3.0)


def test_mcp_streamable_http_success_path_via_analyze(temp_db: Database):
    seed_synthetic_company_evidence(temp_db, company_code="900001")
    unique_marker = "SYNTHETIC-MCP-EVIDENCE-9917"
    mcp_token = "SYN-MCP-INDEPENDENT-TOKEN-01"

    with run_streamable_mcp_server(
        mode="success",
        unique_marker=unique_marker,
        expected_auth_token=mcp_token,
    ) as srv:
        mcp_config = MCPClientConfig(
            enabled=True,
            server_name="test_disclosure_mcp",
            server_url=srv["url"],
            allowed_tools=("query_company_supplement",),
            timeout_seconds=5.0,
            auth_token=SecretStr(mcp_token),
            target_aspects=("overview", "financial_health"),
        )
        agent = SainoAgent(db=temp_db, mcp_client=SainoMCPClient(config=mcp_config))

        original_db = server.db
        original_agent = server.agent
        server.db = temp_db
        server.agent = agent
        api_client = TestClient(server.app)

        try:
            resp = api_client.post(
                "/analyze",
                json={
                    "company_code": "900001",
                    "query": "请生成企业体检报告",
                    "preference_note": "先给结论和财务重点，不应发送给MCP工具",
                    "top_k": 8,
                },
            )
            assert resp.status_code == 200
            body = resp.json()["data"]
            task_id = body["task_id"]

            # 1) Verify real MCP protocol calls & minimal required arguments ONLY.
            assert len(srv["received_calls"]) == 2
            assert srv["received_calls"] == [
                {"company_code": "900001", "aspect": "overview"},
                {"company_code": "900001", "aspect": "financial_health"},
            ]
            for call_args in srv["received_calls"]:
                assert set(call_args.keys()) == {"company_code", "aspect"}

            # Verify independent MCP auth token was used (never model API key).
            assert all(h == f"Bearer {mcp_token}" for h in srv["received_auth_headers"])

            # 2) Verify skill trace & DB execution log record the MCP tool call.
            mcp_runs = [r for r in body["skill_runs"] if r["skill_type"] == "mcp"]
            assert len(mcp_runs) == 1
            assert mcp_runs[0]["name"] == "MCP:test_disclosure_mcp/query_company_supplement"
            assert mcp_runs[0]["evidence_count"] == 2

            db_logs = temp_db.fetchall(
                "SELECT skill_name, skill_type, status FROM skill_execution_log WHERE task_id = ? AND skill_type = 'mcp'",
                (task_id,),
            )
            assert len(db_logs) == 2
            assert all(row["status"] == "success" for row in db_logs)

            # 3) Verify final report & exports include the unique MCP marker and server/tool/source_id citation without P0.
            serialized_report = json.dumps(body, ensure_ascii=False)
            expected_source = "MCP:test_disclosure_mcp/query_company_supplement · syn-filing-900001-overview"
            assert unique_marker in serialized_report
            assert expected_source in serialized_report
            assert f"{expected_source} P0" not in serialized_report

            mcp_evidence_items = [e for e in body["evidence"] if e.get("mcp_tool") == "query_company_supplement"]
            assert mcp_evidence_items
            assert all(item["page_no"] == 0 for item in mcp_evidence_items)

            md_export = api_client.get(f"/reports/{task_id}/markdown").text
            assert unique_marker in md_export
            assert expected_source in md_export
            assert "P0" not in md_export
        finally:
            server.db = original_db
            server.agent = original_agent


def test_mcp_disabled_timeout_tool_failure_and_non_citable_cases(temp_db: Database):
    seed_synthetic_company_evidence(temp_db, company_code="900001")

    # Case A: MCP disabled -> server receives zero requests; local analysis completes cleanly.
    with run_streamable_mcp_server(mode="success", unique_marker="SHOULD-NOT-BE-CALLED") as srv_disabled:
        disabled_cfg = MCPClientConfig(
            enabled=False,
            server_name="test_disclosure_mcp",
            server_url=srv_disabled["url"],
            allowed_tools=("query_company_supplement",),
        )
        res_disabled = SainoAgent(db=temp_db, mcp_client=SainoMCPClient(config=disabled_cfg)).analyze(
            "900001", "请生成企业体检报告"
        )
        assert srv_disabled["received_calls"] == []
        assert all(r["skill_type"] != "mcp" for r in res_disabled["skill_runs"])
        assert "SHOULD-NOT-BE-CALLED" not in json.dumps(res_disabled, ensure_ascii=False)

    # Case B: MCP timeout -> falls back to local evidence, records concise failure in skill_runs & logs.
    with run_streamable_mcp_server(mode="timeout") as srv_timeout:
        timeout_cfg = MCPClientConfig(
            enabled=True,
            server_name="test_disclosure_mcp",
            server_url=srv_timeout["url"],
            allowed_tools=("query_company_supplement",),
            timeout_seconds=0.25,
        )
        res_timeout = SainoAgent(db=temp_db, mcp_client=SainoMCPClient(config=timeout_cfg)).analyze(
            "900001", "请生成企业体检报告"
        )
        assert res_timeout["total_score"] > 0
        mcp_runs_timeout = [r for r in res_timeout["skill_runs"] if r["skill_type"] == "mcp"]
        assert len(mcp_runs_timeout) == 1
        assert "超时" in mcp_runs_timeout[0]["summary"]
        # Circuit breaker ensures a timed-out server is not hammered across all remaining topics.
        assert len(srv_timeout["received_calls"]) <= 1

    # Case C: MCP tool failure (isError=True) -> report completes with local evidence & concise failure trace.
    with run_streamable_mcp_server(mode="tool_error") as srv_err:
        err_cfg = MCPClientConfig(
            enabled=True,
            server_name="test_disclosure_mcp",
            server_url=srv_err["url"],
            allowed_tools=("query_company_supplement",),
            timeout_seconds=3.0,
            target_aspects=("overview",),
        )
        res_err = SainoAgent(db=temp_db, mcp_client=SainoMCPClient(config=err_cfg)).analyze(
            "900001", "请生成企业体检报告"
        )
        assert len(srv_err["received_calls"]) == 1
        assert res_err["total_score"] > 0
        mcp_runs_err = [r for r in res_err["skill_runs"] if r["skill_type"] == "mcp"]
        assert len(mcp_runs_err) == 1
        assert "未完成" in mcp_runs_err[0]["summary"] or "错误" in mcp_runs_err[0]["summary"]

    # Case D: Non-citable connectivity/status payload -> NOT added as supplemental evidence.
    with run_streamable_mcp_server(mode="non_citable") as srv_ping:
        ping_cfg = MCPClientConfig(
            enabled=True,
            server_name="test_disclosure_mcp",
            server_url=srv_ping["url"],
            allowed_tools=("query_company_supplement",),
            timeout_seconds=3.0,
            target_aspects=("overview",),
        )
        res_ping = SainoAgent(db=temp_db, mcp_client=SainoMCPClient(config=ping_cfg)).analyze(
            "900001", "请生成企业体检报告"
        )
        assert all(not e.get("mcp_tool") for e in res_ping["evidence"])
        mcp_runs_ping = [r for r in res_ping["skill_runs"] if r["skill_type"] == "mcp"]
        assert mcp_runs_ping[0]["evidence_count"] == 0

    # Case E: Non-loopback plain HTTP URL is rejected by security check while report still completes locally.
    insecure_cfg = MCPClientConfig(
        enabled=True,
        server_name="remote_insecure",
        server_url="http://example.com/mcp",
        allowed_tools=("query_company_supplement",),
        timeout_seconds=2.0,
        target_aspects=("overview",),
    )
    res_insecure = SainoAgent(db=temp_db, mcp_client=SainoMCPClient(config=insecure_cfg)).analyze(
        "900001", "请生成企业体检报告"
    )
    assert res_insecure["total_score"] > 0
    mcp_runs_insecure = [r for r in res_insecure["skill_runs"] if r["skill_type"] == "mcp"]
    assert "HTTPS" in mcp_runs_insecure[0]["summary"]
