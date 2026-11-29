from __future__ import annotations

import hmac
import logging
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse

from agent.core import SainoAgent
from config.settings import get_settings
from models.schemas import (
    AnalyzeRequest,
    AnalyzeResponse,
    ApiEnvelope,
    AskRequest,
    AskResponse,
    DatasetUploadCapabilityResponse,
    DomainDatasetItem,
    DomainDatasetUploadResponse,
    GenerateSqlRequest,
    GenerateSqlResponse,
    ModelConfigStatusResponse,
    ModelConfigUpdateRequest,
    PromptTemplate,
    ReportDetailResponse,
    ReportHistoryItem,
    SkillInfo,
    UploadCapabilityResponse,
    UploadDocumentResponse,
    UploadedDocumentItem,
)
from services.credential_store import (
    CredentialModeError,
    CredentialVerificationError,
    get_credential_manager,
)
from services.custom_domain import CustomDomainDatasetService, CustomDomainSkillService, SQLGenerationService
from services.db import Database
from services.document_upload import DocumentUploadService
from services.prompt_templates import list_prompt_templates
from services.report_export import ReportExportService
from services.report_pdf import ReportPDFService
from services.security import build_content_disposition, is_loopback_host, redact_sensitive_text
from skills.registry import build_default_registry


MANAGE_HEADER_NAME = "X-Saino-Manage-Request"
MANAGE_HEADER_VALUE = "1"
ADMIN_TOKEN_HEADER_NAME = "X-Saino-Admin-Token"
NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}

settings = get_settings()
logging.basicConfig(level=settings.log_level)
logger = logging.getLogger(__name__)

app = FastAPI(title=f"{settings.app_name} API")
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?",
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=[
        "Accept",
        "Content-Type",
        MANAGE_HEADER_NAME,
        ADMIN_TOKEN_HEADER_NAME,
    ],
)

db = Database()
agent = SainoAgent(db=db)
registry = build_default_registry(db=db, llm_client=agent.llm_client)
pdf_service = ReportPDFService()
export_service = ReportExportService()
document_upload_service = DocumentUploadService()
custom_domain_dataset_service = CustomDomainDatasetService(db=db)
custom_domain_skill_service = CustomDomainSkillService(db=db, llm_client=agent.llm_client)
sql_generation_service = SQLGenerationService(
    db=db,
    dataset_service=custom_domain_dataset_service,
    skill_service=custom_domain_skill_service,
    llm_client=agent.llm_client,
)
frontend_dist = Path(__file__).resolve().parent.parent / "frontend" / "dist"


def _is_no_store_path(path: str) -> bool:
    return path == "/health" or path.startswith("/settings/")


def _is_trusted_local_origin(raw_origin: str) -> bool:
    candidate = (raw_origin or "").strip()
    if not candidate or candidate.lower() == "null":
        return False
    parsed = urlparse(candidate)
    if (parsed.scheme or "").lower() not in {"http", "https"}:
        return False
    if parsed.username or parsed.password:
        return False
    return is_loopback_host(parsed.hostname)


def _extract_host_name(raw_host_header: str) -> str:
    value = (raw_host_header or "").strip()
    if not value:
        return ""
    parsed = urlparse(f"http://{value}")
    return (parsed.hostname or "").strip().lower()


def require_trusted_local_mutation(request: Request) -> None:
    """Block cross-site browser requests, DNS rebinding, and non-local mutations on state-changing routes."""
    active_settings = get_settings()
    enforce_loopback = is_loopback_host(active_settings.api_host)

    client_host = (request.client.host if request.client else "").strip().lower()
    if enforce_loopback and client_host != "testclient" and not is_loopback_host(client_host):
        raise HTTPException(status_code=403, detail="写删操作仅允许本机受信任访问。")

    host_name = _extract_host_name(request.headers.get("host", ""))
    if enforce_loopback and host_name and host_name != "testserver" and not is_loopback_host(host_name):
        raise HTTPException(status_code=403, detail="拒绝非受信任 Host 头访问。")

    origin = request.headers.get("origin", "").strip()
    referer = request.headers.get("referer", "").strip()
    sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()

    if origin:
        if not _is_trusted_local_origin(origin):
            raise HTTPException(status_code=403, detail="拒绝非本机来源的跨站请求。")
    elif referer:
        if not _is_trusted_local_origin(referer):
            raise HTTPException(status_code=403, detail="拒绝非受信任 Referer 的跨站请求。")

    if sec_fetch_site == "cross-site" and not (origin and _is_trusted_local_origin(origin)):
        raise HTTPException(status_code=403, detail="拒绝跨站写删请求。")

    configured_admin_token = active_settings.saino_admin_token.get_secret_value().strip()
    if configured_admin_token:
        provided_token = request.headers.get(ADMIN_TOKEN_HEADER_NAME, "")
        if not hmac.compare_digest(provided_token, configured_admin_token):
            raise HTTPException(status_code=403, detail="管理端令牌校验未通过。")


def require_trusted_admin_request(request: Request) -> None:
    """Defense-in-depth verification for credential mutation endpoints beyond CORS."""
    client_host = (request.client.host if request.client else "").strip().lower()
    if client_host != "testclient" and not is_loopback_host(client_host):
        raise HTTPException(status_code=403, detail="管理接口仅允许本机受信任访问。")

    host_name = _extract_host_name(request.headers.get("host", ""))
    if host_name and host_name != "testserver" and not is_loopback_host(host_name):
        raise HTTPException(status_code=403, detail="拒绝非受信任 Host 头访问管理接口。")

    origin = request.headers.get("origin", "").strip()
    referer = request.headers.get("referer", "").strip()
    sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()

    if origin:
        if not _is_trusted_local_origin(origin):
            raise HTTPException(status_code=403, detail="拒绝非本机来源的跨站管理请求。")
    elif referer:
        if not _is_trusted_local_origin(referer):
            raise HTTPException(status_code=403, detail="拒绝非受信任 Referer 的管理请求。")

    if sec_fetch_site == "cross-site" and not (origin and _is_trusted_local_origin(origin)):
        raise HTTPException(status_code=403, detail="拒绝跨站管理请求。")

    if request.headers.get(MANAGE_HEADER_NAME) != MANAGE_HEADER_VALUE:
        raise HTTPException(status_code=403, detail=f"缺少受信任管理端标识头（{MANAGE_HEADER_NAME}）。")

    configured_admin_token = get_settings().saino_admin_token.get_secret_value().strip()
    if configured_admin_token:
        provided_token = request.headers.get(ADMIN_TOKEN_HEADER_NAME, "")
        if not hmac.compare_digest(provided_token, configured_admin_token):
            raise HTTPException(status_code=403, detail="管理端令牌校验未通过。")


@app.middleware("http")
async def apply_security_headers(request: Request, call_next):
    response = await call_next(request)
    if _is_no_store_path(request.url.path):
        for header_key, header_val in NO_STORE_HEADERS.items():
            response.headers[header_key] = header_val
    return response


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    is_sensitive = request.url.path.startswith("/settings/")
    sanitized_errors = []
    for err in exc.errors():
        entry = {
            "type": err.get("type", "validation_error"),
            "loc": err.get("loc", ()),
            "msg": redact_sensitive_text(str(err.get("msg", "参数格式错误"))),
        }
        sanitized_errors.append(entry)

    headers = dict(NO_STORE_HEADERS) if is_sensitive else {}
    return JSONResponse(status_code=422, content={"detail": sanitized_errors}, headers=headers)


@app.get("/health", response_model=ApiEnvelope)
def health(response: Response) -> ApiEnvelope:
    for key, val in NO_STORE_HEADERS.items():
        response.headers[key] = val
    data = get_credential_manager().health_status()
    data["mcp_enabled"] = bool(get_settings().mcp_enabled)
    return ApiEnvelope(data=data)


@app.get("/settings/model", response_model=ApiEnvelope)
def get_model_settings(response: Response) -> ApiEnvelope:
    for key, val in NO_STORE_HEADERS.items():
        response.headers[key] = val
    status = get_credential_manager().public_status()
    return ApiEnvelope(data=ModelConfigStatusResponse(**status))


@app.post(
    "/settings/model",
    response_model=ApiEnvelope,
    dependencies=[Depends(require_trusted_admin_request)],
)
def update_model_settings(payload: ModelConfigUpdateRequest, response: Response) -> ApiEnvelope:
    for key, val in NO_STORE_HEADERS.items():
        response.headers[key] = val

    raw_key = payload.api_key.get_secret_value()
    try:
        status = get_credential_manager().verify_and_apply(
            api_key=raw_key,
            ark_base_url=payload.ark_base_url,
            model_name=payload.model_name,
            timeout_seconds=payload.ark_timeout_seconds,
        )
    except CredentialModeError as exc:
        raise HTTPException(
            status_code=409,
            detail=redact_sensitive_text(str(exc), extra_secrets=[raw_key]),
            headers=NO_STORE_HEADERS,
        ) from None
    except CredentialVerificationError as exc:
        raise HTTPException(
            status_code=400,
            detail=redact_sensitive_text(str(exc), extra_secrets=[raw_key]),
            headers=NO_STORE_HEADERS,
        ) from None

    return ApiEnvelope(
        data=ModelConfigStatusResponse(**status),
        message="模型 API 配置验证通过并已在当前服务进程启用。",
    )


@app.delete(
    "/settings/model",
    response_model=ApiEnvelope,
    dependencies=[Depends(require_trusted_admin_request)],
)
def delete_model_settings(response: Response) -> ApiEnvelope:
    for key, val in NO_STORE_HEADERS.items():
        response.headers[key] = val

    try:
        status = get_credential_manager().clear()
    except CredentialModeError as exc:
        raise HTTPException(
            status_code=409,
            detail=redact_sensitive_text(str(exc)),
            headers=NO_STORE_HEADERS,
        ) from None

    return ApiEnvelope(
        data=ModelConfigStatusResponse(**status),
        message="已清除当前运行时的模型 API 配置。",
    )


@app.post("/analyze", response_model=ApiEnvelope)
def analyze(request: AnalyzeRequest) -> ApiEnvelope:
    company_code = request.company_code or request.company_name or "macro"
    try:
        result = agent.analyze(
            company_code=company_code,
            query=request.query,
            top_k=request.top_k,
            preference_note=request.preference_note,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=redact_sensitive_text(str(exc))) from None
    return ApiEnvelope(data=AnalyzeResponse(**result))


@app.post("/ask", response_model=ApiEnvelope)
def ask(request: AskRequest) -> ApiEnvelope:
    try:
        result = agent.ask(
            company_code=request.company_code,
            task_id=request.task_id,
            question=request.question,
            top_k=request.top_k,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=redact_sensitive_text(str(exc))) from None
    return ApiEnvelope(data=AskResponse(**result))


@app.get("/skills", response_model=ApiEnvelope)
def skills() -> ApiEnvelope:
    items = [
        SkillInfo(
            skill_id=item["skill_id"],
            name=item["name"],
            skill_type=item["skill_type"],
            description=item["description"],
            skill_layer=item.get("skill_layer"),
            skill_category=item.get("skill_category"),
            goal=item.get("goal"),
            version=item.get("version"),
            trigger_condition=item.get("trigger_condition"),
            applicable_when=item.get("applicable_when", []),
            not_applicable_when=item.get("not_applicable_when", []),
            required_inputs=item.get("required_inputs", []),
            optional_inputs=item.get("optional_inputs", []),
            dependencies=item.get("dependencies", []),
            output_schema=item.get("output_schema", {}),
            evidence_requirements=item.get("evidence_requirements"),
            evaluation_criteria=item.get("evaluation_criteria", []),
            failure_handling=item.get("failure_handling"),
            priority=item.get("priority"),
            tags=item.get("tags", []),
            expert_role=item.get("expert_role"),
            domain_focus=item.get("domain_focus"),
            core_questions=item.get("core_questions", []),
            preferred_terms=item.get("preferred_terms", []),
            translation_rule=item.get("translation_rule"),
            reasoning_style=item.get("reasoning_style"),
        )
        for item in registry.describe()
    ]
    return ApiEnvelope(data=items)


@app.get("/prompt-templates", response_model=ApiEnvelope)
def prompt_templates() -> ApiEnvelope:
    items = [PromptTemplate(**item.model_dump()) for item in list_prompt_templates()]
    return ApiEnvelope(data=items)


@app.get("/documents", response_model=ApiEnvelope)
def list_documents(company_code: str | None = Query(default=None), limit: int = Query(default=50, ge=1, le=100)) -> ApiEnvelope:
    items = [UploadedDocumentItem(**item) for item in db.list_documents(company_code=company_code, limit=limit)]
    return ApiEnvelope(data=items)


@app.get("/documents/capabilities", response_model=ApiEnvelope)
def document_capabilities() -> ApiEnvelope:
    return ApiEnvelope(
        data=UploadCapabilityResponse(
            allowed_file_types=document_upload_service.allowed_file_types,
            accept_extensions=document_upload_service.accept_extensions,
        )
    )


@app.post(
    "/documents/upload",
    response_model=ApiEnvelope,
    dependencies=[Depends(require_trusted_local_mutation)],
)
async def upload_documents(
    files: list[UploadFile] = File(...),
    company_code: str = Form(...),
    company_name: str = Form(default=""),
    material_type: str = Form(default="company"),
    industry_key: str = Form(default="generic"),
) -> ApiEnvelope:
    try:
        items = await document_upload_service.save_and_ingest(
            files=files,
            company_code=company_code,
            company_name=company_name,
            material_type=material_type,
            industry_key=industry_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=redact_sensitive_text(str(exc))) from None
    except Exception as exc:
        logger.warning("document upload failed: %s", redact_sensitive_text(str(exc)))
        raise HTTPException(status_code=500, detail="上传后处理失败，请查看后端日志或稍后重试。") from None

    return ApiEnvelope(
        data=UploadDocumentResponse(
            uploaded_count=len(items),
            company_code=company_code.strip(),
            material_type=material_type,
            allowed_file_types=document_upload_service.allowed_file_types,
            documents=items,
        )
    )


@app.get("/custom-domain/datasets/capabilities", response_model=ApiEnvelope)
def custom_domain_capabilities() -> ApiEnvelope:
    return ApiEnvelope(
        data=DatasetUploadCapabilityResponse(
            allowed_file_types=custom_domain_dataset_service.allowed_file_types,
            accept_extensions=custom_domain_dataset_service.accept_extensions,
        )
    )


@app.get("/custom-domain/datasets", response_model=ApiEnvelope)
def list_custom_domain_datasets(
    domain_key: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> ApiEnvelope:
    items = [
        DomainDatasetItem(**item)
        for item in custom_domain_dataset_service.list_datasets(domain_key=domain_key, limit=limit)
    ]
    return ApiEnvelope(data=items)


@app.post(
    "/custom-domain/datasets/upload",
    response_model=ApiEnvelope,
    dependencies=[Depends(require_trusted_local_mutation)],
)
async def upload_custom_domain_datasets(
    files: list[UploadFile] = File(...),
    domain_key: str = Form(...),
    generate_skill: bool = Form(default=False),
    allow_network_enrichment: bool = Form(default=False),
) -> ApiEnvelope:
    try:
        items = await custom_domain_dataset_service.save_and_profile(files=files, domain_key=domain_key)
        skill_profile = None
        if generate_skill:
            skill_profile = custom_domain_skill_service.get_or_create_skill_profile(
                domain_key=domain_key,
                datasets=items,
                allow_network_enrichment=allow_network_enrichment,
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=redact_sensitive_text(str(exc))) from None
    except Exception as exc:
        logger.warning("custom domain upload failed: %s", redact_sensitive_text(str(exc)))
        raise HTTPException(status_code=500, detail="custom domain dataset upload failed") from None

    return ApiEnvelope(
        data=DomainDatasetUploadResponse(
            uploaded_count=len(items),
            domain_key=items[0]["domain_key"] if items else domain_key.strip().lower(),
            allowed_file_types=custom_domain_dataset_service.allowed_file_types,
            datasets=items,
            generated_skill_profile=skill_profile,
        )
    )


@app.post("/custom-domain/sql/generate", response_model=ApiEnvelope)
def generate_custom_domain_sql(request: GenerateSqlRequest) -> ApiEnvelope:
    try:
        result = sql_generation_service.generate_sql(
            domain_key=request.domain_key,
            question=request.question,
            dataset_ids=request.dataset_ids,
            dialect=request.dialect,
            allow_skill_generation=request.allow_skill_generation,
            allow_network_enrichment=request.allow_network_enrichment,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=redact_sensitive_text(str(exc))) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=redact_sensitive_text(str(exc))) from None
    return ApiEnvelope(data=GenerateSqlResponse(**result))


@app.get("/reports/recent", response_model=ApiEnvelope)
def recent_reports(limit: int = Query(default=6, ge=1, le=20)) -> ApiEnvelope:
    items = [ReportHistoryItem(**item) for item in db.list_recent_tasks(limit=limit)]
    return ApiEnvelope(data=items)


@app.delete(
    "/reports/recent",
    response_model=ApiEnvelope,
    dependencies=[Depends(require_trusted_local_mutation)],
)
def clear_recent_reports() -> ApiEnvelope:
    deleted = db.clear_analysis_history()
    return ApiEnvelope(data={"deleted": deleted})


@app.delete(
    "/system/cache",
    response_model=ApiEnvelope,
    dependencies=[Depends(require_trusted_local_mutation)],
)
def clear_system_cache() -> ApiEnvelope:
    cleared = db.clear_system_cache()
    return ApiEnvelope(
        data={
            "cleared": cleared,
            "preserved": {
                "raw_source_files": True,
                "api_configuration": True,
            },
        }
    )


@app.get("/reports/{task_id}", response_model=ApiEnvelope)
def report_detail(task_id: str) -> ApiEnvelope:
    task = db.get_task(task_id)
    if not task or task.get("task_type") != "analyze":
        raise HTTPException(status_code=404, detail="report task not found")
    result = task.get("result") or None
    if not result:
        raise HTTPException(status_code=404, detail="report result not found")
    return ApiEnvelope(data=ReportDetailResponse(status=task["status"], created_at=task["created_at"], **result))


@app.get("/reports/{task_id}/pdf")
def report_pdf(task_id: str) -> Response:
    result = db.get_task_result(task_id)
    if not result:
        raise HTTPException(status_code=404, detail="report task not found")
    pdf_bytes = pdf_service.build_pdf(result)
    disposition = build_content_disposition(str(result.get("company_code") or "report"), task_id, ".pdf")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": disposition},
    )


@app.get("/reports/{task_id}/markdown")
def report_markdown(task_id: str) -> PlainTextResponse:
    result = db.get_task_result(task_id)
    if not result:
        raise HTTPException(status_code=404, detail="report task not found")
    markdown = export_service.build_markdown(result)
    disposition = build_content_disposition(str(result.get("company_code") or "report"), task_id, ".md")
    return PlainTextResponse(
        content=markdown,
        headers={"Content-Disposition": disposition},
    )


@app.get("/reports/{task_id}/html")
def report_html(task_id: str) -> HTMLResponse:
    result = db.get_task_result(task_id)
    if not result:
        raise HTTPException(status_code=404, detail="report task not found")
    html = export_service.build_html(result)
    return HTMLResponse(content=html)


def resolve_frontend_asset(dist_dir: Path, full_path: str) -> Path:
    if "\\" in full_path or "\x00" in full_path:
        raise HTTPException(status_code=404, detail="asset not found")
    normalized = full_path.lstrip("/")
    if any(segment == ".." for segment in normalized.split("/")):
        raise HTTPException(status_code=404, detail="asset not found")

    resolved_root = dist_dir.resolve()
    if normalized:
        try:
            candidate = (resolved_root / normalized).resolve()
        except (OSError, ValueError):
            raise HTTPException(status_code=404, detail="asset not found") from None
        if not candidate.is_relative_to(resolved_root):
            raise HTTPException(status_code=404, detail="asset not found")
        if candidate != resolved_root and candidate.is_file():
            return candidate

    index_file = (resolved_root / "index.html").resolve()
    if not index_file.is_relative_to(resolved_root) or not index_file.is_file():
        raise HTTPException(status_code=404, detail="frontend index not found")
    return index_file


if frontend_dist.exists():

    @app.get("/", include_in_schema=False)
    def frontend_index() -> FileResponse:
        return FileResponse(resolve_frontend_asset(frontend_dist, ""))


    @app.get("/{full_path:path}", include_in_schema=False)
    def frontend_assets(full_path: str) -> FileResponse:
        return FileResponse(resolve_frontend_asset(frontend_dist, full_path))
