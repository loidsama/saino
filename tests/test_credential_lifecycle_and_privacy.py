from __future__ import annotations

import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Iterator
import urllib.request

from fastapi.testclient import TestClient
import httpx
import pytest
import websockets

from agent.core import SainoAgent
from api import server
from config.settings import reset_settings_cache
from services.credential_store import reset_credential_manager_for_tests
from services.custom_domain import CustomDomainDatasetService, CustomDomainSkillService, SQLGenerationService
from services.db import Database
from tests.test_langgraph_regression import seed_synthetic_company_evidence


KEY_A = "SYNTHETIC-KEY-ALPHA-7101"
KEY_B = "SYNTHETIC-KEY-BETA-7102"
KEY_INVALID = "SYNTHETIC-KEY-INVALID-9999"
KEY_LEGACY_ENV = "SYNTHETIC-LEGACY-ENV-0000"


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _find_browser_binary() -> str | None:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ]
    for path in candidates:
        if Path(path).is_file():
            return path
    return shutil.which("msedge") or shutil.which("chrome")


@contextmanager
def run_local_ark_mock_server() -> Iterator[dict[str, Any]]:
    """Local HTTP server emulating Ark /api/v3/chat/completions with auth recording & fault injection."""
    port = _free_tcp_port()
    state: dict[str, Any] = {
        "valid_keys": {KEY_A, KEY_B},
        "auth_log": [],
        "mode": "normal",  # "normal" | "transient_503_once" | "slow_error"
        "in_flight_event": threading.Event(),
        "release_event": threading.Event(),
        "transient_count": 0,
    }
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
            try:
                body = json.loads(raw_body) if raw_body else {}
            except json.JSONDecodeError:
                body = {}

            auth_header = self.headers.get("Authorization", "")
            prompt_text = ""
            messages = body.get("messages") or []
            if messages and isinstance(messages[0], dict):
                prompt_text = str(messages[0].get("content", ""))

            is_ping = prompt_text.strip() == "ping" and body.get("max_tokens") == 1
            with lock:
                state["auth_log"].append(
                    {
                        "auth": auth_header,
                        "is_ping": is_ping,
                        "path": self.path,
                        "prompt_head": prompt_text[:60],
                    }
                )
                current_mode = state["mode"]
                valid_keys = set(state["valid_keys"])

            token = auth_header.removeprefix("Bearer ").strip() if auth_header.startswith("Bearer ") else ""
            if token not in valid_keys:
                # Deliberately include raw token in upstream error body to verify Saino redacts/filters it!
                err_payload = json.dumps({"error": {"message": f"upstream rejected key {token} Header Authorization: {auth_header}"}}).encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err_payload)))
                self.end_headers()
                self.wfile.write(err_payload)
                return

            if not is_ping and current_mode == "transient_503_once":
                with lock:
                    state["transient_count"] += 1
                    count = state["transient_count"]
                if count == 1:
                    state["in_flight_event"].set()
                    state["release_event"].wait(timeout=3.0)
                    err_payload = json.dumps({"error": f"temporary upstream overload for {auth_header}"}).encode("utf-8")
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_payload)))
                    self.end_headers()
                    self.wfile.write(err_payload)
                    return

            if not is_ping and current_mode == "slow_error":
                state["in_flight_event"].set()
                state["release_event"].wait(timeout=3.0)
                err_payload = json.dumps({"error": f"upstream failure with {auth_header}"}).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err_payload)))
                self.end_headers()
                self.wfile.write(err_payload)
                return

            # Return valid JSON when prompt expects JSON (PreferenceParser / CustomDomain SQL), else text answer.
            if "JSON" in prompt_text or "json" in prompt_text:
                if "used_tables" in prompt_text:
                    # Extract profiled table name from prompt
                    import re

                    m = re.search(r'"table_name":\s*"([^"]+)"', prompt_text)
                    tbl = m.group(1) if m else "orders"
                    reply_content = json.dumps(
                        {
                            "sql": f"SELECT region, SUM(amount) AS total_amount FROM {tbl} GROUP BY region LIMIT 10;",
                            "used_tables": [tbl],
                            "assumptions": ["llm_generated_sql"],
                            "validation_notes": ["verified"],
                        },
                        ensure_ascii=False,
                    )
                elif "skill_name" in prompt_text:
                    reply_content = json.dumps(
                        {
                            "skill_name": "Synthetic Domain SQL Skill",
                            "domain_focus": "Synthetic domain",
                            "problem_statement": "Read-only SQL generation",
                            "key_entities": ["orders"],
                            "metrics": ["amount"],
                            "dimensions": ["region"],
                            "join_hints": [],
                            "filter_hints": [],
                            "business_rules": ["Use profiled columns"],
                            "sql_guardrails": ["Read-only SQL"],
                            "requires_external_context": False,
                            "network_enrichment_plan": [],
                        },
                        ensure_ascii=False,
                    )
                else:
                    reply_content = json.dumps(
                        {
                            "report_style": "concise",
                            "focus_priority": "finance_first",
                            "preferred_topics": ["finance", "cashflow"],
                            "suppressed_topics": [],
                            "tone_preference": "investment_research",
                            "summary_first": True,
                            "evidence_strictness": "standard",
                            "preferred_output_emphasis": ["summary", "score"],
                            "domain_hint": "game",
                            "user_intent_raw": "重点看现金流",
                            "confidence": 0.91,
                        },
                        ensure_ascii=False,
                    )
            else:
                reply_content = "基于合成披露证据，公司经营现金流与核心业务保持稳健。"

            resp_bytes = json.dumps(
                {"choices": [{"message": {"role": "assistant", "content": reply_content}}]},
                ensure_ascii=False,
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_bytes)))
            self.end_headers()
            self.wfile.write(resp_bytes)

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        state["base_url"] = f"http://127.0.0.1:{port}/api/v3"
        yield state
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2.0)


def test_admin_security_headers_csrf_and_env_mode_boundary(
    temp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("LLM_CONFIG_MODE", "ui")
    monkeypatch.setenv("ARK_API_KEY", KEY_LEGACY_ENV)
    reset_settings_cache()
    reset_credential_manager_for_tests()

    api_client = TestClient(server.app)

    # 1) Even when ARK_API_KEY exists in env, default ui mode starts unconfigured and sets Cache-Control: no-store.
    status_resp = api_client.get("/settings/model")
    assert status_resp.status_code == 200
    assert status_resp.headers.get("cache-control") == "no-store"
    status_data = status_resp.json()["data"]
    assert status_data["llm_ready"] is False
    assert status_data["config_source"] == "unconfigured"
    assert status_data["config_mode"] == "ui"
    assert KEY_LEGACY_ENV not in status_resp.text

    # 2) Reject requests without X-Saino-Manage-Request header (anti-CSRF beyond CORS).
    no_header_resp = api_client.post(
        "/settings/model",
        json={"api_key": KEY_A, "ark_base_url": "http://127.0.0.1:9999/api/v3", "model_name": "demo"},
    )
    assert no_header_resp.status_code == 403
    assert no_header_resp.headers.get("cache-control") == "no-store"

    # 3) Reject cross-site Origin even if custom header is present.
    cross_origin_resp = api_client.post(
        "/settings/model",
        headers={"X-Saino-Manage-Request": "1", "Origin": "https://attacker.example"},
        json={"api_key": KEY_A, "ark_base_url": "http://127.0.0.1:9999/api/v3", "model_name": "demo"},
    )
    assert cross_origin_resp.status_code == 403

    # 4) Reject DNS-rebinding untrusted Host header.
    rebind_resp = api_client.delete(
        "/settings/model",
        headers={"X-Saino-Manage-Request": "1", "Host": "evil-rebind.example:8000"},
    )
    assert rebind_resp.status_code == 403

    # 5) 422 validation errors on /settings/model never echo raw input secrets.
    malformed_resp = api_client.post(
        "/settings/model",
        headers={"X-Saino-Manage-Request": "1"},
        json={"api_key": KEY_A, "ark_timeout_seconds": 99999},
    )
    assert malformed_resp.status_code == 422
    assert malformed_resp.headers.get("cache-control") == "no-store"
    assert KEY_A not in malformed_resp.text

    # 6) Explicit deployment mode LLM_CONFIG_MODE=env reports env source and rejects UI overwrite/delete with 409.
    with run_local_ark_mock_server() as mock_ark:
        monkeypatch.setenv("LLM_CONFIG_MODE", "env")
        monkeypatch.setenv("ARK_API_KEY", KEY_A)
        monkeypatch.setenv("ARK_BASE_URL", mock_ark["base_url"])
        monkeypatch.setenv("MODEL_NAME", "doubao-seed-2-0-pro-260215")
        reset_settings_cache()
        reset_credential_manager_for_tests()

        env_status = api_client.get("/settings/model").json()["data"]
        assert env_status["config_mode"] == "env"
        assert env_status["config_source"] == "env"
        assert env_status["llm_ready"] is True

        overwrite_env = api_client.post(
            "/settings/model",
            headers={"X-Saino-Manage-Request": "1"},
            json={"api_key": KEY_B, "ark_base_url": mock_ark["base_url"], "model_name": "doubao-seed-2-0-pro-260215"},
        )
        assert overwrite_env.status_code == 409
        assert KEY_B not in overwrite_env.text

        delete_env = api_client.delete("/settings/model", headers={"X-Saino-Manage-Request": "1"})
        assert delete_env.status_code == 409
        assert os.environ["ARK_API_KEY"] == KEY_A

    monkeypatch.setenv("LLM_CONFIG_MODE", "ui")
    monkeypatch.setenv("ARK_API_KEY", "")
    reset_settings_cache()
    reset_credential_manager_for_tests()


def test_concurrency_retry_invalidation_and_privacy_zero_residue(
    temp_db: Database,
    work_tmp_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    seed_synthetic_company_evidence(temp_db, company_code="900001")
    raw_dir = work_tmp_dir / "raw"
    monkeypatch.setenv("DATA_RAW_DIR", str(raw_dir))
    monkeypatch.setenv("LLM_CONFIG_MODE", "ui")
    monkeypatch.setenv("ARK_API_KEY", KEY_LEGACY_ENV)
    monkeypatch.setenv("ARK_MAX_RETRIES", "1")
    reset_settings_cache()
    manager = reset_credential_manager_for_tests()

    caplog.set_level(logging.INFO)

    original_db = server.db
    original_agent = server.agent
    original_ds = server.custom_domain_dataset_service
    original_sk = server.custom_domain_skill_service
    original_sql = server.sql_generation_service

    agent = SainoAgent(db=temp_db)
    ds_service = CustomDomainDatasetService(db=temp_db)
    sk_service = CustomDomainSkillService(db=temp_db, llm_client=agent.llm_client)
    sql_service = SQLGenerationService(
        db=temp_db,
        dataset_service=ds_service,
        skill_service=sk_service,
        llm_client=agent.llm_client,
    )
    server.db = temp_db
    server.agent = agent
    server.custom_domain_dataset_service = ds_service
    server.custom_domain_skill_service = sk_service
    server.sql_generation_service = sql_service

    api_client = TestClient(server.app)
    manage_headers = {"X-Saino-Manage-Request": "1", "Origin": "http://127.0.0.1:5173"}

    try:
        with run_local_ark_mock_server() as mock_ark:
            # 1) Configure Key A
            r_cfg_a = api_client.post(
                "/settings/model",
                headers=manage_headers,
                json={"api_key": KEY_A, "ark_base_url": mock_ark["base_url"], "model_name": "doubao-seed-2-0-pro-260215"},
            )
            assert r_cfg_a.status_code == 200
            assert KEY_A not in r_cfg_a.text

            # Failed verification with KEY_INVALID must NOT overwrite Key A and must NOT leak KEY_INVALID!
            r_invalid = api_client.post(
                "/settings/model",
                headers=manage_headers,
                json={"api_key": KEY_INVALID, "ark_base_url": mock_ark["base_url"], "model_name": "doubao-seed-2-0-pro-260215"},
            )
            assert r_invalid.status_code == 400
            assert KEY_INVALID not in r_invalid.text
            assert api_client.get("/settings/model").json()["data"]["llm_ready"] is True

            # Verify /ask, /analyze (with preference_note), and /custom-domain/sql/generate use Key A
            mock_ark["auth_log"].clear()
            ask_a = api_client.post("/ask", json={"company_code": "900001", "question": "现金流情况如何？"})
            assert ask_a.status_code == 200

            analyze_a = api_client.post(
                "/analyze",
                json={"company_code": "900001", "query": "请生成企业体检报告", "preference_note": "重点看现金流"},
            )
            assert analyze_a.status_code == 200
            report_task_id = analyze_a.json()["data"]["task_id"]

            api_client.post(
                "/custom-domain/datasets/upload",
                data={"domain_key": "syn_sales"},
                files={"files": ("orders.csv", b"order_id,region,amount\n1,North,100\n2,South,200\n", "text/csv")},
            )
            sql_a = api_client.post(
                "/custom-domain/sql/generate",
                json={"domain_key": "syn_sales", "question": "Sum amount by region"},
            )
            assert sql_a.status_code == 200
            assert sql_a.json()["data"]["assumptions"] == ["llm_generated_sql"]
            assert all(entry["auth"] == f"Bearer {KEY_A}" for entry in mock_ark["auth_log"])
            assert len(mock_ark["auth_log"]) >= 3

            # 2) Replace with Key B -> subsequent requests use ONLY Key B (never Key A)
            r_cfg_b = api_client.post(
                "/settings/model",
                headers=manage_headers,
                json={"api_key": KEY_B, "ark_base_url": mock_ark["base_url"], "model_name": "doubao-seed-2-0-pro-260215"},
            )
            assert r_cfg_b.status_code == 200
            mock_ark["auth_log"].clear()

            ask_b = api_client.post("/ask", json={"company_code": "900001", "question": "核心业务如何？"})
            assert ask_b.status_code == 200
            assert [entry["auth"] for entry in mock_ark["auth_log"]] == [f"Bearer {KEY_B}"]

            # 3) Retry + concurrent deletion test:
            # Start an /ask request that hits transient 503 on attempt 1; while in-flight, delete credentials!
            # Attempt 2 (retry) MUST NOT send Key B after deletion!
            mock_ark["auth_log"].clear()
            mock_ark["in_flight_event"].clear()
            mock_ark["release_event"].clear()
            mock_ark["transient_count"] = 0
            mock_ark["mode"] = "transient_503_once"

            concurrent_outcome: dict[str, Any] = {}

            def run_inflight_ask() -> None:
                try:
                    concurrent_outcome["result"] = agent.ask("900001", "并发删除重试测试")
                except Exception as exc:
                    concurrent_outcome["error"] = str(exc)

            worker = threading.Thread(target=run_inflight_ask)
            worker.start()
            assert mock_ark["in_flight_event"].wait(timeout=3.0)

            # Delete while attempt 1 is in flight!
            del_resp_1 = api_client.delete("/settings/model", headers=manage_headers)
            assert del_resp_1.status_code == 200
            assert del_resp_1.json()["data"]["llm_ready"] is False
            assert del_resp_1.json()["data"]["config_source"] == "unconfigured"

            # Release attempt 1's 503 response -> retry attempt 2 must immediately abort without hitting mock_ark!
            mock_ark["release_event"].set()
            worker.join(timeout=3.0)

            assert "尚未完成配置" in concurrent_outcome.get("error", "")
            # Only the 1 already-sent in-flight request reached the server; retry did NOT send Key B!
            assert len(mock_ark["auth_log"]) == 1

            # Repeated delete is idempotent and preserves reports & datasets
            del_resp_2 = api_client.delete("/settings/model", headers=manage_headers)
            assert del_resp_2.status_code == 200
            assert del_resp_2.json()["data"] == del_resp_1.json()["data"]

            # Subsequent /ask and /custom-domain/sql/generate after delete send ZERO requests to mock_ark!
            mock_ark["auth_log"].clear()
            mock_ark["mode"] = "normal"

            ask_after_del = api_client.post("/ask", json={"company_code": "900001", "question": "删除后追问"})
            assert ask_after_del.status_code == 503
            assert KEY_A not in ask_after_del.text and KEY_B not in ask_after_del.text

            api_client.post(
                "/custom-domain/datasets/upload",
                data={"domain_key": "syn_after_delete"},
                files={"files": ("orders2.csv", b"order_id,region,amount\n1,East,50\n", "text/csv")},
            )
            sql_after_del = api_client.post(
                "/custom-domain/sql/generate",
                json={"domain_key": "syn_after_delete", "question": "Sum amount by region"},
            )
            assert sql_after_del.status_code == 200
            assert sql_after_del.json()["data"]["skill_profile"]["source"] == "heuristic"
            assert mock_ark["auth_log"] == []

            # Reports and exports remain intact after deleting model API configuration!
            assert api_client.get(f"/reports/{report_task_id}").status_code == 200
            md_text = api_client.get(f"/reports/{report_task_id}/markdown").text
            html_text = api_client.get(f"/reports/{report_task_id}/html").text
            pdf_bytes = api_client.get(f"/reports/{report_task_id}/pdf").content
            health_text = api_client.get("/health").text

            # 4) Privacy zero-residue verification across logs, DB, files, health, and exports
            all_markers = (KEY_A, KEY_B, KEY_INVALID, KEY_LEGACY_ENV)
            db_bytes = temp_db.db_path.read_bytes()
            for marker in all_markers:
                assert marker not in caplog.text
                assert marker not in health_text
                assert marker not in md_text
                assert marker not in html_text
                assert marker.encode("utf-8") not in pdf_bytes
                assert marker.encode("utf-8") not in db_bytes

            for file_path in work_tmp_dir.rglob("*"):
                if file_path.is_file():
                    raw_file = file_path.read_bytes()
                    for marker in all_markers:
                        assert marker.encode("utf-8") not in raw_file
    finally:
        server.db = original_db
        server.agent = original_agent
        server.custom_domain_dataset_service = original_ds
        server.custom_domain_skill_service = original_sk
        server.sql_generation_service = original_sql
        manager.clear()
        monkeypatch.setenv("ARK_API_KEY", "")
        reset_settings_cache()


def test_real_browser_frontend_config_lifecycle_storage_and_backend_restart(work_tmp_dir: Path):
    browser_bin = _find_browser_binary()
    if not browser_bin:
        pytest.skip("No local Edge/Chrome binary available for headless browser E2E check.")

    db_path = work_tmp_dir / "e2e.db"
    raw_dir = work_tmp_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    e2e_db = Database(db_path=db_path)
    seed_synthetic_company_evidence(e2e_db, company_code="900001")

    app_port = _free_tcp_port()
    base_app_url = f"http://127.0.0.1:{app_port}"
    local_http = httpx.Client(trust_env=False, timeout=5.0)
    no_proxy_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def start_backend_process(log_file: Path) -> subprocess.Popen[bytes]:
        env = os.environ.copy()
        env["DATABASE_PATH"] = str(db_path)
        env["DATA_RAW_DIR"] = str(raw_dir)
        env["LLM_CONFIG_MODE"] = "ui"
        # Seed legacy env key to verify startup & restart in ui mode NEVER fall back to it!
        env["ARK_API_KEY"] = KEY_LEGACY_ENV
        handle = log_file.open("ab")
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "api.server:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(app_port),
            ],
            cwd=str(Path(__file__).resolve().parent.parent),
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
        )
        proc._log_handle = handle  # type: ignore[attr-defined]
        deadline = time.time() + 12.0
        while time.time() < deadline:
            try:
                r = local_http.get(f"{base_app_url}/health", timeout=1.0)
                if r.status_code == 200:
                    return proc
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("Timed out waiting for uvicorn subprocess to start")

    def stop_backend_process(proc: subprocess.Popen[bytes]) -> None:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3.0)
        handle = getattr(proc, "_log_handle", None)
        if handle:
            handle.close()

    server_log = work_tmp_dir / "backend_e2e.log"
    cdp_port = _free_tcp_port()
    profile_dir = work_tmp_dir / "browser_profile"

    with run_local_ark_mock_server() as mock_ark:
        backend_proc = start_backend_process(server_log)
        browser_proc = subprocess.Popen(
            [
                browser_bin,
                "--headless=new",
                "--disable-gpu",
                "--no-proxy-server",
                "--no-first-run",
                "--no-default-browser-check",
                f"--remote-debugging-port={cdp_port}",
                f"--user-data-dir={profile_dir}",
                f"{base_app_url}/",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        try:
            # Discover CDP page WebSocket endpoint
            ws_url = ""
            deadline = time.time() + 10.0
            while time.time() < deadline:
                try:
                    with no_proxy_opener.open(f"http://127.0.0.1:{cdp_port}/json", timeout=1.0) as resp:
                        targets = json.loads(resp.read().decode("utf-8"))
                    page_target = next((t for t in targets if t.get("type") == "page" and base_app_url in t.get("url", "")), None)
                    if page_target and page_target.get("webSocketDebuggerUrl"):
                        ws_url = page_target["webSocketDebuggerUrl"]
                        break
                except Exception:
                    pass
                time.sleep(0.1)
            assert ws_url, "Failed to connect to headless browser CDP target"

            async def drive_ui_session() -> None:
                msg_id = 0

                async with websockets.connect(ws_url, max_size=8 * 1024 * 1024) as ws:
                    async def cdp_call(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
                        nonlocal msg_id
                        msg_id += 1
                        target_id = msg_id
                        await ws.send(json.dumps({"id": target_id, "method": method, "params": params or {}}))
                        while True:
                            raw = json.loads(await ws.recv())
                            if raw.get("id") == target_id:
                                if "error" in raw:
                                    raise RuntimeError(str(raw["error"]))
                                return raw.get("result", {})

                    async def eval_js(expression: str) -> Any:
                        res = await cdp_call(
                            "Runtime.evaluate",
                            {"expression": expression, "awaitPromise": True, "returnByValue": True},
                        )
                        if "exceptionDetails" in res:
                            raise RuntimeError(str(res["exceptionDetails"]))
                        return res.get("result", {}).get("value")

                    async def wait_for_js(predicate_expr: str, timeout: float = 8.0) -> Any:
                        end = time.time() + timeout
                        last_val = None
                        while time.time() < end:
                            last_val = await eval_js(predicate_expr)
                            if last_val:
                                return last_val
                            await asyncio.sleep(0.08)
                        diag = await eval_js("document.querySelector('.model-config-modal')?.innerText || document.body.innerText")
                        raise AssertionError(f"Timed out waiting for JS condition: {predicate_expr} (last={last_val}, modal={diag!r})")

                    await cdp_call("Page.enable")
                    await cdp_call("Runtime.enable")

                    # Wait for Vue sidebar to render "模型 API 配置" button & initial "未配置" status
                    await wait_for_js(
                        "Boolean(document.querySelector('.sidebar-model-card__button')) && "
                        "document.querySelector('.sidebar-model-card')?.innerText.includes('未配置')"
                    )

                    # Open modal via sidebar button
                    await eval_js("document.querySelector('.sidebar-model-card__button').click()")
                    await wait_for_js("Boolean(document.querySelector('.model-config-modal'))")

                    modal_text = await eval_js("document.querySelector('.model-config-modal').innerText")
                    assert "密钥仅本次服务运行有效" in modal_text

                    # Fill local mock Ark base URL and Key A -> verify "已填写（待验证）" BEFORE clicking "一键配置"
                    fill_script = f"""
                    (async () => {{
                      const setVal = (sel, val) => {{
                        const el = document.querySelector(sel);
                        el.value = val;
                        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                      }};
                      setVal('input[name="ark_base_url"]', {json.dumps(mock_ark["base_url"])});
                      setVal('input[name="ark_runtime_secret"]', {json.dumps(KEY_A)});
                      await new Promise((r) => setTimeout(r, 30));
                      return document.querySelector('.model-config-status-strip').innerText;
                    }})()
                    """
                    strip_before = await eval_js(fill_script)
                    assert "已填写（待验证）" in strip_before
                    assert "已验证可用" not in strip_before

                    # Click "一键配置" for Key A
                    await eval_js("document.querySelector('.model-config-modal button[type=\"submit\"]').click()")
                    await wait_for_js(
                        "document.querySelector('.model-config-status-strip')?.innerText.includes('已验证可用')"
                    )
                    # Password input must be cleared on success
                    pw_after_a = await eval_js("document.querySelector('input[name=\"ark_runtime_secret\"]').value")
                    assert pw_after_a == ""

                    # Verify /ask uses Key A
                    mock_ark["auth_log"].clear()
                    r_ask_a = local_http.post(f"{base_app_url}/ask", json={"company_code": "900001", "question": "测试A"})
                    assert r_ask_a.status_code == 200
                    assert [x["auth"] for x in mock_ark["auth_log"]] == [f"Bearer {KEY_A}"]

                    # Replace with Key B from UI
                    await eval_js(
                        f"""
                        (async () => {{
                          const el = document.querySelector('input[name="ark_runtime_secret"]');
                          el.value = {json.dumps(KEY_B)};
                          el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                          await new Promise((r) => setTimeout(r, 30));
                          document.querySelector('.model-config-modal button[type="submit"]').click();
                        }})()
                        """
                    )
                    await wait_for_js("document.querySelector('input[name=\"ark_runtime_secret\"]')?.value === ''")
                    await asyncio.sleep(0.15)

                    mock_ark["auth_log"].clear()
                    r_ask_b = local_http.post(f"{base_app_url}/ask", json={"company_code": "900001", "question": "测试B"})
                    assert r_ask_b.status_code == 200
                    assert [x["auth"] for x in mock_ark["auth_log"]] == [f"Bearer {KEY_B}"]

                    # Click "一键删除" in UI -> verify current page AND refreshed page show "未配置"
                    await eval_js("document.querySelector('.model-config-modal .secondary-button--danger').click()")
                    await wait_for_js(
                        "document.querySelector('.sidebar-model-card')?.innerText.includes('未配置')"
                    )

                    # Browser storage & URL check before reload
                    storage_snapshot = await eval_js(
                        "JSON.stringify({ls: {...localStorage}, ss: {...sessionStorage}, cookie: document.cookie, href: location.href})"
                    )
                    for secret in (KEY_A, KEY_B, KEY_LEGACY_ENV):
                        assert secret not in storage_snapshot

                    # Reload browser page -> must still show "未配置"
                    await cdp_call("Page.reload", {"ignoreCache": True})
                    await wait_for_js(
                        "Boolean(document.querySelector('.sidebar-model-card')) && "
                        "document.querySelector('.sidebar-model-card').innerText.includes('未配置')"
                    )

                    # Re-configure Key B via UI, then restart backend process and reload browser -> must be "未配置"!
                    await eval_js("document.querySelector('.sidebar-model-card__button').click()")
                    await wait_for_js("Boolean(document.querySelector('.model-config-modal'))")
                    await eval_js(
                        f"""
                        (async () => {{
                          const setVal = (sel, val) => {{
                            const el = document.querySelector(sel);
                            el.value = val;
                            el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                          }};
                          setVal('input[name="ark_base_url"]', {json.dumps(mock_ark["base_url"])});
                          setVal('input[name="ark_runtime_secret"]', {json.dumps(KEY_B)});
                          await new Promise((r) => setTimeout(r, 30));
                          document.querySelector('.model-config-modal button[type="submit"]').click();
                        }})()
                        """
                    )
                    await wait_for_js(
                        "document.querySelector('.sidebar-model-card')?.innerText.includes('已验证可用')"
                    )

                    # Restart backend subprocess while browser stays open
                    nonlocal backend_proc
                    stop_backend_process(backend_proc)
                    backend_proc = start_backend_process(server_log)

                    await cdp_call("Page.reload", {"ignoreCache": True})
                    await wait_for_js(
                        "Boolean(document.querySelector('.sidebar-model-card')) && "
                        "document.querySelector('.sidebar-model-card').innerText.includes('未配置')"
                    )

                    # Verify /ask after backend restart is unconfigured and sends zero keys
                    mock_ark["auth_log"].clear()
                    r_after_restart = local_http.post(
                        f"{base_app_url}/ask",
                        json={"company_code": "900001", "question": "重启后追问"},
                    )
                    assert r_after_restart.status_code == 503
                    assert mock_ark["auth_log"] == []

                    final_storage = await eval_js(
                        "JSON.stringify({ls: {...localStorage}, ss: {...sessionStorage}, cookie: document.cookie, href: location.href, html: document.documentElement.innerHTML})"
                    )
                    for secret in (KEY_A, KEY_B, KEY_LEGACY_ENV):
                        assert secret not in final_storage

            asyncio.run(drive_ui_session())

            # Inspect backend subprocess logs & SQLite DB for zero residue
            log_text = server_log.read_text(encoding="utf-8", errors="replace")
            db_raw = db_path.read_bytes()
            for secret in (KEY_A, KEY_B, KEY_LEGACY_ENV):
                assert secret not in log_text
                assert secret.encode("utf-8") not in db_raw
        finally:
            local_http.close()
            browser_proc.terminate()
            try:
                browser_proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                browser_proc.kill()
            stop_backend_process(backend_proc)
