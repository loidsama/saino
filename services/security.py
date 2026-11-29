from __future__ import annotations

import ipaddress
from pathlib import Path
import re
from typing import Iterable
from urllib.parse import quote, urlparse

import httpx
import requests


LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}

_BEARER_PATTERN = re.compile(r"(?i)\b(Bearer|Basic)\s+[^\s,;\"'<>]+")
_AUTH_HEADER_PATTERN = re.compile(r"(?i)(Authorization\s*[:=]\s*)([^\s,;\"'<>]+(?:\s+[^\s,;\"'<>]+)?)")
_KEY_VALUE_PATTERN = re.compile(
    r"(?i)\b(ark_api_key|api[_-]?key|access[_-]?token|auth[_-]?token|mcp_auth_token|secret)\s*([:=])\s*([^\s,;\"'&<>]+)"
)
_URL_USERINFO_PATTERN = re.compile(r"(https?://)([^/\s:@]+:[^/\s@]+)@")


def is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    normalized = host.strip().lower().strip("[]")
    if normalized in LOOPBACK_HOSTS:
        return True
    try:
        addr = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    return addr.is_loopback


def is_loopback_url(url: str | None) -> bool:
    if not url:
        return False
    parsed = urlparse(url.strip())
    return is_loopback_host(parsed.hostname)


def validate_service_endpoint_url(url: str, *, service_label: str = "外部服务") -> str:
    candidate = (url or "").strip()
    if not candidate:
        raise ValueError(f"{service_label}地址不能为空。")

    parsed = urlparse(candidate)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"{service_label}地址仅支持 HTTPS，或本地开发测试的 HTTP 回环地址。")

    if not parsed.hostname:
        raise ValueError(f"{service_label}地址格式无效，缺少主机名。")

    if parsed.username or parsed.password:
        raise ValueError(f"{service_label}地址不得内嵌用户名或密钥。")

    if parsed.query or parsed.fragment:
        raise ValueError(f"{service_label}地址不得包含查询参数或片段参数。")

    if scheme == "http" and not is_loopback_host(parsed.hostname):
        raise ValueError(f"远程{service_label}必须使用 HTTPS；HTTP 仅允许 127.0.0.1 / localhost / ::1 回环地址。")

    return candidate.rstrip("/")


def redact_sensitive_text(text: str | None, extra_secrets: Iterable[str] = ()) -> str:
    if not text:
        return ""

    cleaned = str(text)
    for secret in extra_secrets:
        token = (secret or "").strip()
        if len(token) >= 4:
            cleaned = cleaned.replace(token, "[REDACTED]")

    cleaned = _URL_USERINFO_PATTERN.sub(r"\1[REDACTED]@", cleaned)
    cleaned = _BEARER_PATTERN.sub(r"\1 [REDACTED]", cleaned)
    cleaned = _AUTH_HEADER_PATTERN.sub(r"\1[REDACTED]", cleaned)
    cleaned = _KEY_VALUE_PATTERN.sub(r"\1\2[REDACTED]", cleaned)
    return cleaned


def sanitize_upstream_error(
    exc: BaseException,
    *,
    service_label: str = "模型服务",
    extra_secrets: Iterable[str] = (),
) -> str:
    if isinstance(exc, (httpx.TimeoutException, requests.Timeout, TimeoutError)):
        return f"{service_label}请求超时，请检查服务地址或稍后重试。"

    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        return _status_code_message(status_code, service_label=service_label)

    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return _status_code_message(exc.response.status_code, service_label=service_label)

    if isinstance(exc, (httpx.RequestError, requests.ConnectionError, ConnectionError, OSError)):
        return f"无法连接到{service_label}，请检查端点地址与网络状态。"

    raw_message = redact_sensitive_text(str(exc), extra_secrets=extra_secrets).strip()
    if not raw_message:
        return f"{service_label}调用失败，请稍后重试。"

    # Keep concise, single-line sanitized reason without raw payload dumps.
    single_line = " ".join(raw_message.splitlines()).strip()
    return single_line[:180]


def _status_code_message(status_code: int, *, service_label: str) -> str:
    if status_code in {401, 403}:
        return f"{service_label}鉴权失败（HTTP {status_code}），请检查密钥是否有效。"
    if status_code == 404:
        return f"{service_label}端点或模型不存在（HTTP 404），请核对地址与模型名。"
    if status_code == 429:
        return f"{service_label}请求过于频繁或配额受限（HTTP 429），请稍后重试。"
    if 300 <= status_code < 400:
        return f"{service_label}返回了重定向响应（HTTP {status_code}），出于凭据安全已拒绝跟随重定向。"
    if 500 <= status_code <= 599:
        return f"{service_label}上游异常（HTTP {status_code}），请稍后重试。"
    return f"{service_label}请求被拒绝（HTTP {status_code}），请检查配置参数。"


def sanitize_identifier_segment(value: str, *, field_name: str = "参数") -> str:
    candidate = (value or "").strip()
    if not candidate:
        raise ValueError(f"{field_name}不能为空。")
    if any(ch in candidate for ch in ("/", "\\", ":", "\x00")) or ".." in candidate:
        raise ValueError(f"{field_name}包含非法路径字符。")
    cleaned = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", candidate).strip("._ ")
    if not cleaned or cleaned in {".", ".."} or ".." in cleaned:
        raise ValueError(f"{field_name}格式无效。")
    return cleaned


def sanitize_public_path(raw_path: str | Path | None, *, base_dirs: Iterable[Path] = ()) -> str:
    if raw_path is None:
        return ""
    text = str(raw_path).strip()
    if not text:
        return ""

    candidate = Path(text)
    if not candidate.is_absolute():
        normalized_parts = [part for part in candidate.parts if part not in ("", ".")]
        if normalized_parts and ".." not in normalized_parts:
            return Path(*normalized_parts).as_posix()
        return candidate.name

    try:
        resolved = candidate.resolve()
    except OSError:
        return candidate.name

    for base_dir in base_dirs:
        try:
            resolved_base = base_dir.resolve()
            if resolved.is_relative_to(resolved_base):
                return resolved.relative_to(resolved_base).as_posix()
        except OSError:
            continue

    return candidate.name


def build_content_disposition(prefix: str, task_id: str, extension: str) -> str:
    ext = "." + extension.lstrip(".")
    clean_prefix = re.sub(r"[\r\n\x00\"\\/]+", "_", (prefix or "report").strip()).strip("._ ") or "report"
    clean_task = re.sub(r"[^A-Za-z0-9_-]+", "", (task_id or "").strip()) or "task"
    ascii_prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", clean_prefix).strip("._") or "report"
    ascii_filename = f"{ascii_prefix}_{clean_task}{ext}"
    utf8_filename = f"{clean_prefix}_{clean_task}{ext}"
    if utf8_filename == ascii_filename:
        return f'attachment; filename="{ascii_filename}"'
    encoded_utf8 = quote(utf8_filename, safe="")
    return f'attachment; filename="{ascii_filename}"; filename*=UTF-8\'\'{encoded_utf8}'

