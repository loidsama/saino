from __future__ import annotations

from contextlib import AsyncExitStack
from dataclasses import dataclass, field
import json
import logging
from typing import Any

import anyio
import httpx
import jsonschema
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import SecretStr

from config.settings import Settings, get_settings
from services.security import is_loopback_url, redact_sensitive_text, sanitize_upstream_error, validate_service_endpoint_url
from skills.evidence_ranking import classify_evidence_type, evidence_priority_level, evidence_quote


logger = logging.getLogger(__name__)


class MCPError(RuntimeError):
    """Base error for Saino MCP client operations."""


class MCPConfigurationError(MCPError):
    """Raised when MCP configuration or endpoint URL is invalid."""


class MCPSchemaValidationError(MCPError):
    """Raised when tool arguments do not conform to the discovered MCP inputSchema."""


class MCPTimeoutError(MCPError):
    """Raised when an MCP connection, discovery, or tool call exceeds timeout."""


class MCPToolExecutionError(MCPError):
    """Raised when an MCP tool call fails or returns isError=True."""


@dataclass(frozen=True)
class MCPClientConfig:
    enabled: bool = False
    server_name: str = "supplemental_research"
    server_url: str = ""
    allowed_tools: tuple[str, ...] = ()
    timeout_seconds: float = 8.0
    auth_token: SecretStr = field(default_factory=lambda: SecretStr(""))
    target_aspects: tuple[str, ...] = ()

    def __repr__(self) -> str:
        return (
            f"MCPClientConfig(enabled={self.enabled}, server_name={self.server_name!r}, "
            f"server_url={self.server_url!r}, allowed_tools={self.allowed_tools!r}, "
            f"timeout_seconds={self.timeout_seconds})"
        )

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> MCPClientConfig:
        resolved = settings or get_settings()
        return cls(
            enabled=bool(resolved.mcp_enabled),
            server_name=(resolved.mcp_server_name or "supplemental_research").strip() or "supplemental_research",
            server_url=(resolved.mcp_server_url or "").strip(),
            allowed_tools=tuple(resolved.parsed_mcp_allowed_tools()),
            timeout_seconds=max(0.1, float(resolved.mcp_timeout_seconds or 8.0)),
            auth_token=resolved.mcp_auth_token,
            target_aspects=tuple(resolved.parsed_mcp_target_aspects()),
        )


@dataclass
class MCPEnrichmentOutcome:
    invoked: bool
    status: str  # "skipped" | "success" | "empty" | "failed"
    server_name: str = ""
    tool_name: str = ""
    evidence_items: list[dict[str, Any]] = field(default_factory=list)
    message: str = ""
    transport_failed: bool = False


class SainoMCPClient:
    """Streamable HTTP MCP client for read-only supplemental company evidence retrieval.

    Security & protocol guarantees:
    - Remote endpoints require HTTPS; HTTP is restricted to local loopback addresses.
    - Uses independent ``MCP_AUTH_TOKEN`` (never model ``ARK_API_KEY``), with redirects disabled.
    - Connects via Streamable HTTP, discovers tools via ``list_tools``, checks ``allowed_tools``
      and read-only annotations, validates minimal arguments against ``tool.inputSchema``,
      invokes ``call_tool``, handles timeouts/disconnects, and deterministically closes transport.
    """

    def __init__(
        self,
        config: MCPClientConfig | None = None,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._explicit_config = config
        self._http_transport = http_transport

    @property
    def config(self) -> MCPClientConfig:
        return self._explicit_config or MCPClientConfig.from_settings()

    @property
    def is_enabled(self) -> bool:
        return bool(self.config.enabled)

    def should_enrich_aspect(self, aspect: str) -> bool:
        cfg = self.config
        if not cfg.enabled:
            return False
        if cfg.target_aspects and aspect not in cfg.target_aspects:
            return False
        return True

    def fetch_topic_supplement(
        self,
        *,
        company_code: str,
        aspect: str,
        topic_title: str = "",
    ) -> MCPEnrichmentOutcome:
        cfg = self.config
        if not cfg.enabled:
            return MCPEnrichmentOutcome(invoked=False, status="skipped")
        if cfg.target_aspects and aspect not in cfg.target_aspects:
            return MCPEnrichmentOutcome(invoked=False, status="skipped", server_name=cfg.server_name)

        try:
            return anyio.run(
                self._fetch_topic_supplement_async,
                cfg,
                company_code,
                aspect,
                topic_title,
            )
        except BaseException as exc:
            reason, transport_failed = self._classify_exception(exc, cfg=cfg)
            logger.warning("MCP enrichment failed on server=%s aspect=%s: %s", cfg.server_name, aspect, reason)
            return MCPEnrichmentOutcome(
                invoked=True,
                status="failed",
                server_name=cfg.server_name,
                tool_name=cfg.allowed_tools[0] if cfg.allowed_tools else "",
                evidence_items=[],
                message=reason,
                transport_failed=transport_failed,
            )

    async def _fetch_topic_supplement_async(
        self,
        cfg: MCPClientConfig,
        company_code: str,
        aspect: str,
        topic_title: str,
    ) -> MCPEnrichmentOutcome:
        if not cfg.server_url:
            raise MCPConfigurationError("未配置 MCP_SERVER_URL。")
        if not cfg.allowed_tools:
            raise MCPConfigurationError("未配置 MCP_ALLOWED_TOOLS 工具白名单。")

        validated_url = validate_service_endpoint_url(cfg.server_url, service_label="MCP 服务")
        raw_token = cfg.auth_token.get_secret_value().strip()
        headers: dict[str, str] = {}
        if raw_token:
            headers["Authorization"] = f"Bearer {raw_token}"

        selected_tool_name = cfg.allowed_tools[0]

        try:
            with anyio.fail_after(cfg.timeout_seconds):
                async with AsyncExitStack() as stack:
                    http_client = await stack.enter_async_context(
                        httpx.AsyncClient(
                            headers=headers,
                            timeout=httpx.Timeout(cfg.timeout_seconds),
                            follow_redirects=False,
                            trust_env=not is_loopback_url(validated_url),
                            transport=self._http_transport,
                        )
                    )
                    read_stream, write_stream, _get_session_id = await stack.enter_async_context(
                        streamable_http_client(
                            validated_url,
                            http_client=http_client,
                            terminate_on_close=True,
                        )
                    )
                    session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
                    await session.initialize()

                    tools_response = await session.list_tools()
                    discovered_by_name = {tool.name: tool for tool in (tools_response.tools or [])}

                    matched_tool = None
                    for candidate_name in cfg.allowed_tools:
                        if candidate_name in discovered_by_name:
                            matched_tool = discovered_by_name[candidate_name]
                            break

                    if matched_tool is None:
                        raise MCPToolExecutionError(
                            f"MCP 服务 {cfg.server_name} 未提供白名单内的允许工具（{', '.join(cfg.allowed_tools)}）。"
                        )

                    selected_tool_name = matched_tool.name
                    self._ensure_readonly_tool(matched_tool)

                    arguments = self._build_and_validate_arguments(
                        tool=matched_tool,
                        company_code=company_code,
                        aspect=aspect,
                        topic_title=topic_title,
                    )

                    call_result = await session.call_tool(selected_tool_name, arguments)
                    if getattr(call_result, "isError", False):
                        error_detail = self._extract_error_text(call_result, extra_secrets=[raw_token])
                        raise MCPToolExecutionError(f"工具返回错误：{error_detail}")

                    evidence_items = self._extract_citable_evidence(
                        call_result=call_result,
                        server_name=cfg.server_name,
                        tool_name=selected_tool_name,
                        aspect=aspect,
                    )
                    if not evidence_items:
                        return MCPEnrichmentOutcome(
                            invoked=True,
                            status="empty",
                            server_name=cfg.server_name,
                            tool_name=selected_tool_name,
                            evidence_items=[],
                            message=f"已调用 {cfg.server_name}/{selected_tool_name}，但返回内容不具备可引用证据。",
                        )

                    return MCPEnrichmentOutcome(
                        invoked=True,
                        status="success",
                        server_name=cfg.server_name,
                        tool_name=selected_tool_name,
                        evidence_items=evidence_items,
                        message=(
                            f"已调用 {cfg.server_name}/{selected_tool_name}（主题：{aspect}），"
                            f"补充 {len(evidence_items)} 条可引用证据。"
                        ),
                    )
        except BaseException as exc:
            reason, transport_failed = self._classify_exception(exc, cfg=cfg, tool_name=selected_tool_name)
            logger.warning(
                "MCP tool call failed (%s/%s, aspect=%s): %s",
                cfg.server_name,
                selected_tool_name,
                aspect,
                reason,
            )
            return MCPEnrichmentOutcome(
                invoked=True,
                status="failed",
                server_name=cfg.server_name,
                tool_name=selected_tool_name,
                evidence_items=[],
                message=reason,
                transport_failed=transport_failed,
            )

    @staticmethod
    def _ensure_readonly_tool(tool: Any) -> None:
        annotations = getattr(tool, "annotations", None)
        if annotations is None:
            return
        read_only_hint = getattr(annotations, "readOnlyHint", None)
        destructive_hint = getattr(annotations, "destructiveHint", None)
        if destructive_hint is True or read_only_hint is False:
            raise MCPToolExecutionError(f"工具 {tool.name} 未通过只读安全检查。")

    @staticmethod
    def _build_and_validate_arguments(
        *,
        tool: Any,
        company_code: str,
        aspect: str,
        topic_title: str,
    ) -> dict[str, Any]:
        schema = getattr(tool, "inputSchema", None)
        if not isinstance(schema, dict) or not schema:
            schema = {"type": "object"}

        properties = schema.get("properties")
        required = set(schema.get("required") or [])

        # Send ONLY minimal fields required by the read-only lookup scenario.
        minimal_candidates: dict[str, Any] = {
            "company_code": company_code,
            "aspect": aspect,
        }
        if "query" in required and topic_title:
            minimal_candidates["query"] = topic_title

        if isinstance(properties, dict) and properties:
            arguments = {key: value for key, value in minimal_candidates.items() if key in properties}
        else:
            arguments = {"company_code": company_code, "aspect": aspect}

        try:
            jsonschema.validate(instance=arguments, schema=schema)
        except jsonschema.ValidationError as exc:
            raise MCPSchemaValidationError(f"工具 {tool.name} 参数未通过 schema 校验：{exc.message}") from None

        return arguments

    @classmethod
    def _extract_citable_evidence(
        cls,
        *,
        call_result: Any,
        server_name: str,
        tool_name: str,
        aspect: str,
    ) -> list[dict[str, Any]]:
        raw_records: list[dict[str, Any]] = []

        structured = getattr(call_result, "structuredContent", None)
        if isinstance(structured, dict):
            raw_records.extend(cls._records_from_json_payload(structured))

        for content_block in getattr(call_result, "content", None) or []:
            block_type = getattr(content_block, "type", "")
            if block_type == "resource":
                resource = getattr(content_block, "resource", None)
                uri = str(getattr(resource, "uri", "") or "").strip()
                text = str(getattr(resource, "text", "") or "").strip()
                if uri and text:
                    raw_records.append({"source_id": uri, "text": text})
                continue

            raw_text = str(getattr(content_block, "text", "") or "").strip()
            if not raw_text:
                continue
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError:
                continue
            raw_records.extend(cls._records_from_json_payload(parsed))

        # Deduplicate and normalize only records that carry both source_id and citable content.
        seen: set[tuple[str, int, str]] = set()
        evidence_items: list[dict[str, Any]] = []

        for record in raw_records:
            item = cls._normalize_citable_record(
                record,
                server_name=server_name,
                tool_name=tool_name,
                aspect=aspect,
            )
            if item is None:
                continue
            dedupe_key = (item["source"], item["page_no"], item["chunk_text"])
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            evidence_items.append(item)

        return evidence_items

    @classmethod
    def _records_from_json_payload(cls, payload: Any) -> list[dict[str, Any]]:
        if isinstance(payload, list):
            return [entry for entry in payload if isinstance(entry, dict)]
        if not isinstance(payload, dict):
            return []

        # Ignore metadata-only responses such as tool lists or connectivity pings.
        if "items" in payload and isinstance(payload["items"], list):
            return [entry for entry in payload["items"] if isinstance(entry, dict)]
        if "evidence" in payload and isinstance(payload["evidence"], list):
            return [entry for entry in payload["evidence"] if isinstance(entry, dict)]
        if "result" in payload and isinstance(payload["result"], dict):
            return cls._records_from_json_payload(payload["result"])
        if any(key in payload for key in ("text", "content", "quote", "summary")):
            return [payload]
        return []

    @staticmethod
    def _normalize_citable_record(
        record: dict[str, Any],
        *,
        server_name: str,
        tool_name: str,
        aspect: str,
    ) -> dict[str, Any] | None:
        text = str(
            record.get("text")
            or record.get("content")
            or record.get("quote")
            or record.get("summary")
            or ""
        ).strip()
        source_id = str(
            record.get("source_id")
            or record.get("uri")
            or record.get("doc_id")
            or record.get("id")
            or record.get("source_ref")
            or ""
        ).strip()

        # Require both substantive citable content and an explicit source identifier.
        if len(text) < 4 or not source_id:
            return None

        # Page numbers are ONLY preserved when the source explicitly carries a positive integer page_no.
        raw_page = record.get("page_no")
        page_no = 0
        if isinstance(raw_page, int) and not isinstance(raw_page, bool) and raw_page > 0:
            page_no = raw_page
        elif isinstance(raw_page, str) and raw_page.strip().isdigit() and int(raw_page.strip()) > 0:
            page_no = int(raw_page.strip())

        source_title = str(record.get("title") or record.get("source_label") or "").strip()
        source_display = f"MCP:{server_name}/{tool_name} · {source_id}"
        section_title = str(record.get("section_title") or source_title or "").strip()
        section_path = str(record.get("section_path") or "").strip()

        candidate = {
            "doc_id": f"mcp:{server_name}:{tool_name}:{source_id}",
            "report_type": "mcp_supplement",
            "source": source_display,
            "source_id": source_id,
            "mcp_server": server_name,
            "mcp_tool": tool_name,
            "page_no": page_no,
            "chunk_text": text,
            "text": text,
            "section_title": section_title,
            "section_path": section_path,
            "char_count": len(text),
        }
        candidate["quote"] = evidence_quote(candidate, max_length=200)
        candidate["evidence_type"] = classify_evidence_type(candidate)
        candidate["priority_level"] = max(3, evidence_priority_level(candidate))
        candidate["relevance_score"] = float(record.get("relevance_score") or 32.0)
        candidate["reason"] = f"MCP 补充证据（服务：{server_name}，工具：{tool_name}，来源：{source_id}，主题：{aspect}）"
        return candidate

    @staticmethod
    def _extract_error_text(call_result: Any, *, extra_secrets: list[str]) -> str:
        parts: list[str] = []
        for block in getattr(call_result, "content", None) or []:
            text = str(getattr(block, "text", "") or "").strip()
            if text:
                parts.append(text)
        joined = " ".join(parts).strip() or "未知工具错误"
        return redact_sensitive_text(joined, extra_secrets=extra_secrets)[:140]

    @classmethod
    def _classify_exception(
        cls,
        exc: BaseException,
        *,
        cfg: MCPClientConfig,
        tool_name: str = "",
    ) -> tuple[str, bool]:
        leaf = cls._unwrap_leaf_exception(exc)
        secrets = [cfg.auth_token.get_secret_value()]
        prefix = f"{cfg.server_name}/{tool_name}" if tool_name else cfg.server_name

        if isinstance(leaf, (TimeoutError, httpx.TimeoutException)):
            return f"MCP 调用超时（{prefix}）", True
        if isinstance(leaf, (MCPConfigurationError, MCPSchemaValidationError, MCPToolExecutionError)):
            return redact_sensitive_text(str(leaf), extra_secrets=secrets)[:160], False
        if isinstance(leaf, ValueError):
            return redact_sensitive_text(str(leaf), extra_secrets=secrets)[:160], True
        if isinstance(leaf, (httpx.HTTPError, anyio.ClosedResourceError, ConnectionError, OSError)):
            reason = sanitize_upstream_error(leaf, service_label=f"MCP 服务（{prefix}）", extra_secrets=secrets)
            return reason, True

        reason = sanitize_upstream_error(leaf, service_label=f"MCP 服务（{prefix}）", extra_secrets=secrets)
        return reason, False

    @classmethod
    def _unwrap_leaf_exception(cls, exc: BaseException) -> BaseException:
        if isinstance(exc, BaseExceptionGroup) and exc.exceptions:
            # Prefer TimeoutError or explicit MCPError when wrapped inside an anyio TaskGroup ExceptionGroup.
            for sub in exc.exceptions:
                unwrapped = cls._unwrap_leaf_exception(sub)
                if isinstance(unwrapped, (TimeoutError, httpx.TimeoutException, MCPError)):
                    return unwrapped
            return cls._unwrap_leaf_exception(exc.exceptions[0])
        return exc
