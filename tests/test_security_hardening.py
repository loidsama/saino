import json
from pathlib import Path

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from api import server
from config.settings import reset_settings_cache
from services import document_upload
from services.custom_domain import CustomDomainDatasetService, SQLGenerationService
from services.document_upload import DocumentUploadService
from services.security import build_content_disposition, sanitize_public_path
from skills.data_ingest import DataIngestSkill


client = TestClient(server.app)


def test_resolve_frontend_asset_blocks_path_traversal(work_tmp_dir: Path):
    dist_dir = work_tmp_dir / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    (dist_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    (dist_dir / "app.js").write_text("console.log(1)", encoding="utf-8")
    secret_file = work_tmp_dir / "secret.env"
    secret_file.write_text("SECRET=1", encoding="utf-8")

    assert server.resolve_frontend_asset(dist_dir, "") == (dist_dir / "index.html").resolve()
    assert server.resolve_frontend_asset(dist_dir, "app.js") == (dist_dir / "app.js").resolve()
    assert server.resolve_frontend_asset(dist_dir, "nonexistent/route") == (dist_dir / "index.html").resolve()

    for payload in ("..\\secret.env", "../secret.env", "assets/../../secret.env", "a\x00b"):
        with pytest.raises(HTTPException) as exc_info:
            server.resolve_frontend_asset(dist_dir, payload)
        assert exc_info.value.status_code == 404


def test_static_catchall_blocks_windows_backslash_traversal():
    if not server.frontend_dist.exists():
        pytest.skip("frontend/dist not built")
    resp = client.get("/..%5c..%5c.env.example")
    assert resp.status_code == 404


def test_upload_rejects_company_code_path_traversal(temp_db, work_tmp_dir, monkeypatch):
    raw_dir = work_tmp_dir / "data" / "raw"
    monkeypatch.setenv("DATA_RAW_DIR", str(raw_dir))
    reset_settings_cache()

    original_db = server.db
    original_upload_service = server.document_upload_service
    server.db = temp_db
    server.document_upload_service = DocumentUploadService(ingestor=DataIngestSkill(db=temp_db))

    try:
        for bad_code in ("../../outside", "..\\..\\outside", "C:\\outside", "foo/bar"):
            resp = client.post(
                "/documents/upload",
                data={"company_code": bad_code, "material_type": "company"},
                files={"files": ("note.txt", b"hello", "text/plain")},
            )
            assert resp.status_code == 400
    finally:
        server.db = original_db
        server.document_upload_service = original_upload_service
        reset_settings_cache()


def test_custom_domain_upload_rejects_traversal_and_hides_absolute_path(temp_db, work_tmp_dir, monkeypatch):
    raw_dir = work_tmp_dir / "data" / "raw"
    monkeypatch.setenv("DATA_RAW_DIR", str(raw_dir))
    reset_settings_cache()

    original_db = server.db
    original_dataset_service = server.custom_domain_dataset_service
    server.db = temp_db
    server.custom_domain_dataset_service = CustomDomainDatasetService(db=temp_db)

    try:
        bad_resp = client.post(
            "/custom-domain/datasets/upload",
            data={"domain_key": "../../escape"},
            files={"files": ("demo.csv", b"a,b\n1,2\n", "text/csv")},
        )
        assert bad_resp.status_code == 400

        ok_resp = client.post(
            "/custom-domain/datasets/upload",
            data={"domain_key": "finance_ops"},
            files={"files": ("demo.csv", b"a,b\n1,2\n", "text/csv")},
        )
        assert ok_resp.status_code == 200
        source_path = ok_resp.json()["data"]["datasets"][0]["source_path"]
        assert not Path(source_path).is_absolute()
        assert str(work_tmp_dir) not in source_path
    finally:
        server.db = original_db
        server.custom_domain_dataset_service = original_dataset_service
        reset_settings_cache()


def test_cross_site_mutations_are_rejected(temp_db):
    original_db = server.db
    server.db = temp_db
    try:
        upload_resp = client.post(
            "/documents/upload",
            headers={"Origin": "https://evil.example"},
            data={"company_code": "002555", "material_type": "company"},
            files={"files": ("note.txt", b"hello", "text/plain")},
        )
        assert upload_resp.status_code == 403

        null_origin_resp = client.post(
            "/custom-domain/datasets/upload",
            headers={"Origin": "null"},
            data={"domain_key": "demo"},
            files={"files": ("demo.csv", b"a,b\n1,2\n", "text/csv")},
        )
        assert null_origin_resp.status_code == 403

        cache_resp = client.delete(
            "/system/cache",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert cache_resp.status_code == 403
    finally:
        server.db = original_db


def test_upload_enforces_file_size_limit(temp_db, work_tmp_dir, monkeypatch):
    raw_dir = work_tmp_dir / "data" / "raw"
    monkeypatch.setenv("DATA_RAW_DIR", str(raw_dir))
    monkeypatch.setattr(document_upload, "MAX_UPLOAD_FILE_BYTES", 32)
    reset_settings_cache()

    original_db = server.db
    original_upload_service = server.document_upload_service
    server.db = temp_db
    server.document_upload_service = DocumentUploadService(ingestor=DataIngestSkill(db=temp_db))

    try:
        resp = client.post(
            "/documents/upload",
            data={"company_code": "002555", "material_type": "company"},
            files={"files": ("big.txt", b"x" * 64, "text/plain")},
        )
        assert resp.status_code == 400
    finally:
        server.db = original_db
        server.document_upload_service = original_upload_service
        reset_settings_cache()


def test_markdown_export_supports_non_ascii_company_code(temp_db):
    report = {
        "task_id": "task-cn",
        "company_code": "三七互娱\"\r\n",
        "query": "体检",
        "report_title": "企业体检报告",
        "summary": "摘要",
        "report_payload": {},
    }
    temp_db.execute(
        "INSERT INTO analysis_task(task_id, company_code, query, task_type, status, result_json) VALUES(?, ?, ?, ?, ?, ?)",
        ("task-cn", "三七互娱", "体检", "analyze", "completed", json.dumps(report, ensure_ascii=False)),
    )
    original_db = server.db
    server.db = temp_db
    try:
        resp = client.get("/reports/task-cn/markdown")
        assert resp.status_code == 200
        cd = resp.headers.get("content-disposition", "")
        assert "\r" not in cd and "\n" not in cd
        assert "filename*=UTF-8''" in cd
    finally:
        server.db = original_db


def test_sql_guardrail_rejects_multi_statement_and_comments():
    with pytest.raises(ValueError):
        SQLGenerationService._ensure_safe_readonly_sql("SELECT 1; SELECT 2;")
    with pytest.raises(ValueError):
        SQLGenerationService._ensure_safe_readonly_sql("/* comment */ DROP TABLE demo")
    assert sanitize_public_path(Path("C:/outside/secret/report.pdf")) == "report.pdf"
    assert "\r" not in build_content_disposition('bad"\r\nname', "id-1", "pdf")
