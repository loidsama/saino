from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from services.credential_store import RuntimeCredentialManager, get_credential_manager
from services.security import sanitize_upstream_error


logger = logging.getLogger(__name__)

_TRANSIENT_STATUS_CODES = {502, 503, 504}


class LLMClient:
    """Stateless-credential LLM client backed by RuntimeCredentialManager.

    Instances never cache API keys, Authorization headers, or mutable Settings credentials.
    Every request and retry acquires the active runtime credential snapshot dynamically.
    """

    def __init__(self, credential_manager: RuntimeCredentialManager | None = None) -> None:
        self._credential_manager = credential_manager

    @property
    def credential_manager(self) -> RuntimeCredentialManager:
        return self._credential_manager or get_credential_manager()

    @property
    def is_ready(self) -> bool:
        return self.credential_manager.is_ready

    @property
    def last_error(self) -> str | None:
        return self.credential_manager.last_error

    def generate_report(self, prompt: str, evidence: list[dict[str, Any]]) -> str:
        del evidence
        return self._call_ark(prompt)

    def answer_question(self, prompt: str, evidence: list[dict[str, Any]]) -> str:
        evidence_lines: list[str] = []
        for item in (evidence or [])[:6]:
            source = str(item.get("source", "")).strip()
            page_no = int(item.get("page_no") or 0)
            citation = f"{source} P{page_no}" if page_no > 0 else source
            snippet = str(item.get("quote") or item.get("chunk_text") or item.get("text") or "").strip()
            if snippet:
                evidence_lines.append(f"- [{citation}] {snippet[:240]}")
        full_prompt = f"{prompt}\n参考证据：\n" + "\n".join(evidence_lines) if evidence_lines else prompt
        return self._call_ark(full_prompt)

    def generate_json(self, prompt: str) -> dict[str, Any]:
        content = self._call_ark(prompt)
        match = re.search(r"\{.*\}", content, flags=re.DOTALL)
        if not match:
            raise RuntimeError("model did not return a JSON object")
        try:
            payload = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise RuntimeError("model returned invalid JSON") from None
        if not isinstance(payload, dict):
            raise RuntimeError("model JSON response must be an object")
        return payload

    def _call_ark(self, prompt: str) -> str:
        manager = self.credential_manager
        acquired = manager.acquire_for_request()
        if acquired is None:
            message = manager.build_unconfigured_message()
            manager.record_error(None, message)
            raise RuntimeError(message)

        snapshot, http_client = acquired
        max_attempts = max(1, snapshot.max_retries + 1)

        for attempt in range(max_attempts):
            if attempt > 0:
                reacquired = manager.acquire_for_request()
                if reacquired is None:
                    message = manager.build_unconfigured_message()
                    raise RuntimeError(message)
                snapshot, http_client = reacquired

            raw_key = snapshot.api_key.get_secret_value()
            url = f"{snapshot.ark_base_url.rstrip('/')}/chat/completions"
            payload = {
                "model": snapshot.model_name,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
            }
            headers = {
                "Authorization": f"Bearer {raw_key}",
                "Content-Type": "application/json",
            }

            try:
                response = http_client.post(url, json=payload, headers=headers, timeout=snapshot.timeout_seconds)
                if response.status_code < 200 or response.status_code >= 300:
                    raise httpx.HTTPStatusError(
                        f"HTTP {response.status_code}",
                        request=response.request,
                        response=response,
                    )
                data = response.json()
                content = str(data["choices"][0]["message"]["content"] or "").strip()
                if not content:
                    raise ValueError("真实模型返回了空内容。")
                manager.clear_error(snapshot.generation)
                return content
            except Exception as exc:
                is_transient = isinstance(exc, (httpx.TimeoutException, httpx.TransportError)) or (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code in _TRANSIENT_STATUS_CODES
                )
                if is_transient and attempt + 1 < max_attempts:
                    continue

                sanitized = sanitize_upstream_error(exc, service_label="真实模型", extra_secrets=[raw_key])
                manager.record_error(snapshot.generation, sanitized, extra_secrets=[raw_key])
                logger.warning("Ark request failed: %s", sanitized)
                raise RuntimeError(f"真实模型调用失败：{sanitized}") from None

        raise RuntimeError("真实模型调用失败：未知错误。")
