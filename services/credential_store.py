from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from typing import Any, Iterable, Literal

import httpx
from pydantic import SecretStr

from config.settings import DEFAULT_ARK_BASE_URL, DEFAULT_MODEL_NAME, get_settings
from services.security import is_loopback_url, redact_sensitive_text, sanitize_upstream_error, validate_service_endpoint_url


logger = logging.getLogger(__name__)

ConfigMode = Literal["ui", "env"]
ConfigSource = Literal["ui", "env", "unconfigured"]


class CredentialModeError(RuntimeError):
    """Raised when attempting UI credential mutations while running in env-managed mode."""


class CredentialVerificationError(ValueError):
    """Raised when candidate model credentials fail validation or live verification."""


@dataclass(frozen=True)
class RuntimeCredentialSnapshot:
    generation: int
    api_key: SecretStr
    ark_base_url: str
    model_name: str
    timeout_seconds: float
    max_retries: int
    config_source: Literal["ui", "env"]

    def __repr__(self) -> str:
        return (
            f"RuntimeCredentialSnapshot(generation={self.generation}, "
            f"model_name={self.model_name!r}, ark_base_url={self.ark_base_url!r}, "
            f"config_source={self.config_source!r})"
        )


class RuntimeCredentialManager:
    """Single in-memory holder for model API credentials.

    In default ``ui`` mode:
    - Credentials only exist in process memory after passing live verification.
    - Startup, deletion, and backend restart never read or fall back to ``.env`` / ``ARK_API_KEY``.
    - Replacing or deleting credentials increments ``generation``, closes pooled HTTP connections,
      clears cached error state, and prevents subsequent requests or retries from reusing old keys.
    """

    def __init__(self, *, transport: httpx.BaseTransport | None = None) -> None:
        self._lock = threading.RLock()
        self._transport = transport
        self._generation: int = 0
        self._active: RuntimeCredentialSnapshot | None = None
        self._http_client: httpx.Client | None = None
        self._last_error: str | None = None
        self._mode: ConfigMode = "ui"
        self._default_base_url: str = DEFAULT_ARK_BASE_URL
        self._default_model_name: str = DEFAULT_MODEL_NAME
        self._default_timeout_seconds: float = 30.0
        self._default_max_retries: int = 1
        self._warned_multi_worker = False
        self.sync_with_settings()

    def sync_with_settings(self) -> None:
        settings = get_settings()
        with self._lock:
            new_mode: ConfigMode = settings.llm_config_mode
            self._default_base_url = (settings.ark_base_url or DEFAULT_ARK_BASE_URL).strip() or DEFAULT_ARK_BASE_URL
            self._default_model_name = (settings.model_name or DEFAULT_MODEL_NAME).strip() or DEFAULT_MODEL_NAME
            self._default_timeout_seconds = float(max(1, int(settings.ark_timeout_seconds or 30)))
            self._default_max_retries = max(0, int(settings.ark_max_retries))

            if new_mode == "ui":
                self._check_single_worker_constraint()
                if self._mode == "env" or (self._active and self._active.config_source == "env"):
                    self._invalidate_locked()
                self._mode = "ui"
                return

            # Explicit legacy deployment mode: LLM_CONFIG_MODE=env
            self._mode = "env"
            raw_key = settings.ark_api_key.get_secret_value().strip()
            raw_url = (settings.ark_base_url or "").strip()
            raw_model = (settings.model_name or "").strip()

            if not raw_key or not raw_url or not raw_model:
                self._invalidate_locked()
                return

            try:
                validated_url = validate_service_endpoint_url(raw_url, service_label="模型服务")
            except ValueError as exc:
                self._invalidate_locked()
                self._last_error = redact_sensitive_text(str(exc), extra_secrets=[raw_key])
                return

            current = self._active
            if (
                current is not None
                and current.config_source == "env"
                and current.api_key.get_secret_value() == raw_key
                and current.ark_base_url == validated_url
                and current.model_name == raw_model
                and current.timeout_seconds == self._default_timeout_seconds
                and current.max_retries == self._default_max_retries
                and self._http_client is not None
            ):
                return

            self._generation += 1
            self._close_client_locked()
            self._http_client = self._create_http_client(
                timeout_seconds=self._default_timeout_seconds,
                target_url=validated_url,
            )
            self._active = RuntimeCredentialSnapshot(
                generation=self._generation,
                api_key=SecretStr(raw_key),
                ark_base_url=validated_url,
                model_name=raw_model,
                timeout_seconds=self._default_timeout_seconds,
                max_retries=self._default_max_retries,
                config_source="env",
            )
            self._last_error = None

    def _check_single_worker_constraint(self) -> None:
        if self._warned_multi_worker:
            return
        for env_name in ("WEB_CONCURRENCY", "UVICORN_WORKERS"):
            raw = (os.getenv(env_name) or "").strip()
            if raw.isdigit() and int(raw) > 1:
                self._warned_multi_worker = True
                raise RuntimeError(
                    f"界面密钥管理模式（LLM_CONFIG_MODE=ui）仅支持单进程内存运行，检测到 {env_name}={raw}。"
                    "请使用 --workers 1 启动，或显式切换为 LLM_CONFIG_MODE=env。"
                )

    @property
    def config_mode(self) -> ConfigMode:
        with self._lock:
            return self._mode

    @property
    def config_source(self) -> ConfigSource:
        with self._lock:
            if self._active is not None:
                return self._active.config_source
            if self._mode == "env":
                return "env"
            return "unconfigured"

    @property
    def is_ready(self) -> bool:
        with self._lock:
            return self._active is not None

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    def verify_and_apply(
        self,
        *,
        api_key: str,
        ark_base_url: str | None = None,
        model_name: str | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._mode != "ui":
                raise CredentialModeError("当前服务由部署环境管理模型凭据（LLM_CONFIG_MODE=env），不支持在界面覆盖配置。")
            fallback_url = self._default_base_url
            fallback_model = self._default_model_name
            fallback_timeout = self._default_timeout_seconds
            max_retries = self._default_max_retries

        normalized_key = (api_key or "").strip()
        if not normalized_key:
            raise CredentialVerificationError("请输入有效的模型 API Key。")

        normalized_model = (model_name if model_name is not None else fallback_model).strip()
        if not normalized_model:
            raise CredentialVerificationError("模型名称不能为空。")

        candidate_url_raw = (ark_base_url if ark_base_url is not None else fallback_url).strip()
        try:
            validated_url = validate_service_endpoint_url(candidate_url_raw, service_label="模型服务")
        except ValueError as exc:
            raise CredentialVerificationError(redact_sensitive_text(str(exc), extra_secrets=[normalized_key])) from None

        resolved_timeout = float(timeout_seconds if timeout_seconds is not None else fallback_timeout)
        if resolved_timeout <= 0 or resolved_timeout > 120:
            raise CredentialVerificationError("请求超时时间需在 1 到 120 秒之间。")

        # Probe candidate credentials BEFORE mutating active configuration.
        # If verification fails, any previously verified credential remains untouched and active.
        self._probe_candidate(
            api_key=normalized_key,
            ark_base_url=validated_url,
            model_name=normalized_model,
            timeout_seconds=min(resolved_timeout, 15.0),
        )

        with self._lock:
            if self._mode != "ui":
                raise CredentialModeError("当前服务由部署环境管理模型凭据（LLM_CONFIG_MODE=env），不支持在界面覆盖配置。")
            self._generation += 1
            old_client = self._http_client
            self._http_client = self._create_http_client(
                timeout_seconds=resolved_timeout,
                target_url=validated_url,
            )
            self._active = RuntimeCredentialSnapshot(
                generation=self._generation,
                api_key=SecretStr(normalized_key),
                ark_base_url=validated_url,
                model_name=normalized_model,
                timeout_seconds=resolved_timeout,
                max_retries=max_retries,
                config_source="ui",
            )
            self._last_error = None
            status = self._public_status_locked()

        if old_client is not None:
            try:
                old_client.close()
            except Exception:
                pass

        logger.info("Runtime model configuration verified and activated for model=%s via %s", normalized_model, validated_url)
        return status

    def clear(self) -> dict[str, Any]:
        old_client: httpx.Client | None = None
        with self._lock:
            if self._mode != "ui":
                raise CredentialModeError("当前服务由部署环境管理模型凭据（LLM_CONFIG_MODE=env），不支持在界面删除部署凭据。")
            old_client = self._http_client
            self._generation += 1
            self._http_client = None
            self._active = None
            self._last_error = None
            status = self._public_status_locked()

        if old_client is not None:
            try:
                old_client.close()
            except Exception:
                pass

        logger.info("Runtime model configuration cleared from memory.")
        return status

    def acquire_for_request(self) -> tuple[RuntimeCredentialSnapshot, httpx.Client] | None:
        with self._lock:
            if self._mode == "env" and self._active is None:
                self.sync_with_settings()
            if self._active is None or self._http_client is None:
                return None
            return self._active, self._http_client

    def is_current_generation(self, generation: int) -> bool:
        with self._lock:
            return self._active is not None and self._generation == generation

    def record_error(self, generation: int | None, message: str, extra_secrets: Iterable[str] = ()) -> str:
        with self._lock:
            secrets = list(extra_secrets)
            if self._active is not None:
                secrets.append(self._active.api_key.get_secret_value())
            sanitized = redact_sensitive_text(message, extra_secrets=secrets).strip()
            if generation is None:
                if self._active is None:
                    self._last_error = sanitized
            elif self._active is not None and self._generation == generation:
                self._last_error = sanitized
            return sanitized

    def clear_error(self, generation: int) -> None:
        with self._lock:
            if self._active is not None and self._generation == generation:
                self._last_error = None

    def build_unconfigured_message(self) -> str:
        with self._lock:
            if self._mode == "env":
                settings = get_settings()
                missing: list[str] = []
                if not settings.ark_api_key.get_secret_value().strip():
                    missing.append("ARK_API_KEY")
                if not (settings.ark_base_url or "").strip():
                    missing.append("ARK_BASE_URL")
                if not (settings.model_name or "").strip():
                    missing.append("MODEL_NAME")
                suffix = f"，请补充：{', '.join(missing)}" if missing else ""
                return f"真实模型尚未完成配置（部署环境模式）{suffix}"
            return "真实模型尚未完成配置，请先在侧栏“模型 API 配置”中验证并启用密钥。"

    def public_status(self) -> dict[str, Any]:
        with self._lock:
            return self._public_status_locked()

    def health_status(self) -> dict[str, Any]:
        with self._lock:
            active = self._active
            model_name = active.model_name if active else self._default_model_name
            ark_base_url = active.ark_base_url if active else self._default_base_url
            timeout_seconds = int(active.timeout_seconds if active else self._default_timeout_seconds)
            source: ConfigSource = active.config_source if active else ("env" if self._mode == "env" else "unconfigured")
            return {
                "status": "ok",
                "llm_mode": "real",
                "llm_ready": active is not None,
                "ark_base_url": ark_base_url,
                "model_name": model_name,
                "ark_timeout_seconds": timeout_seconds,
                "has_api_key": active is not None,
                "config_mode": self._mode,
                "config_source": source,
                "last_llm_error": self._last_error,
            }

    def _public_status_locked(self) -> dict[str, Any]:
        active = self._active
        source: ConfigSource = active.config_source if active else ("env" if self._mode == "env" else "unconfigured")
        return {
            "llm_ready": active is not None,
            "model_name": active.model_name if active else self._default_model_name,
            "ark_base_url": active.ark_base_url if active else self._default_base_url,
            "config_source": source,
            "config_mode": self._mode,
        }

    def _probe_candidate(
        self,
        *,
        api_key: str,
        ark_base_url: str,
        model_name: str,
        timeout_seconds: float,
    ) -> None:
        url = f"{ark_base_url.rstrip('/')}/chat/completions"
        payload = {
            "model": model_name,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
            "temperature": 0.0,
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        probe_client = self._create_http_client(timeout_seconds=timeout_seconds, target_url=ark_base_url)
        try:
            response = probe_client.post(url, json=payload, headers=headers)
            if response.status_code < 200 or response.status_code >= 300:
                raise httpx.HTTPStatusError(
                    f"HTTP {response.status_code}",
                    request=response.request,
                    response=response,
                )
            data = response.json()
            choices = data.get("choices") if isinstance(data, dict) else None
            if not isinstance(choices, list) or not choices:
                raise ValueError("模型验证响应缺少有效 choices 字段。")
        except Exception as exc:
            reason = sanitize_upstream_error(exc, service_label="模型服务", extra_secrets=[api_key])
            logger.warning("Candidate model API verification failed: %s", reason)
            raise CredentialVerificationError(f"密钥或模型配置验证失败：{reason}") from None
        finally:
            probe_client.close()

    def _create_http_client(self, *, timeout_seconds: float, target_url: str = "") -> httpx.Client:
        return httpx.Client(
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
            trust_env=not is_loopback_url(target_url),
            transport=self._transport,
        )

    def _invalidate_locked(self) -> None:
        self._generation += 1
        self._close_client_locked()
        self._active = None
        self._last_error = None

    def _close_client_locked(self) -> None:
        if self._http_client is not None:
            try:
                self._http_client.close()
            except Exception:
                pass
            self._http_client = None


_DEFAULT_MANAGER: RuntimeCredentialManager | None = None
_MANAGER_INIT_LOCK = threading.Lock()


def get_credential_manager() -> RuntimeCredentialManager:
    global _DEFAULT_MANAGER
    if _DEFAULT_MANAGER is None:
        with _MANAGER_INIT_LOCK:
            if _DEFAULT_MANAGER is None:
                _DEFAULT_MANAGER = RuntimeCredentialManager()
    return _DEFAULT_MANAGER


def sync_credential_manager_with_settings() -> None:
    if _DEFAULT_MANAGER is not None:
        _DEFAULT_MANAGER.sync_with_settings()


def reset_credential_manager_for_tests(*, transport: httpx.BaseTransport | None = None) -> RuntimeCredentialManager:
    global _DEFAULT_MANAGER
    with _MANAGER_INIT_LOCK:
        if _DEFAULT_MANAGER is not None:
            try:
                if _DEFAULT_MANAGER.config_mode == "ui":
                    _DEFAULT_MANAGER.clear()
            except Exception:
                pass
        _DEFAULT_MANAGER = RuntimeCredentialManager(transport=transport)
        return _DEFAULT_MANAGER
