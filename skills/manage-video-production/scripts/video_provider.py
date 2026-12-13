#!/usr/bin/env python3
"""Configurable REST adapter for Seedance-compatible video APIs."""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping


class VideoProviderError(RuntimeError):
    """A sanitized provider error, with response certainty for paid submits."""

    def __init__(self, message: str, *, response_received: bool = False, status_code: int | None = None):
        super().__init__(message)
        self.response_received = response_received
        self.status_code = status_code


class BalanceExhaustedError(VideoProviderError):
    """Raised when the provider reports a depleted balance or billing limit."""


Transport = Callable[[str, str, dict[str, str], bytes | None, dict[str, Path] | None], tuple[int, bytes]]

_SIGNED_QUERY_KEYS = re.compile(
    r"(?i)([?&](?:signature|token|access_token|api[_-]?key|authorization|X-Amz-[A-Za-z0-9_-]+|sig|key)=)[^&#]*"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[^\s,;]+")
_JSON_SECRET_FIELD = re.compile(
    r"(?i)([\"']?\b(?:api[_-]?key|access[_-]?token|authorization|token|secret)\b[\"']?\s*:\s*)[\"'][^\"']*[\"']"
)
_KEY_VALUE = re.compile(r"(?i)(\b(?:api[_-]?key|access[_-]?token|authorization|token|secret)\b\s*[:=]\s*)['\"]?[^\s,'\"}]+")
_BILLING_MARKERS = re.compile(
    r"(?i)(insufficient[_ -]?(?:funds|balance)|balance[_ -]?(?:exhausted|insufficient|low)|"
    r"quota[_ -]?exceeded|billing[_ -]?(?:error|limit)|payment[_ -]?required|credit[_ -]?(?:exhausted|low)|no[_ -]?credits)"
)


def _redact_url(url: str) -> str:
    return _SIGNED_QUERY_KEYS.sub(r"\1[REDACTED]", url)


def _redact_text(value: str, secrets: list[str]) -> str:
    result = _BEARER.sub("Bearer [REDACTED]", value)
    result = _JSON_SECRET_FIELD.sub(r'\1"[REDACTED]"', result)
    result = _KEY_VALUE.sub(r"\1[REDACTED]", result)
    result = _SIGNED_QUERY_KEYS.sub(r"\1[REDACTED]", result)
    for secret in secrets:
        if secret:
            result = result.replace(secret, "[REDACTED]")
    return result[:1200]


def _loopback(hostname: str | None) -> bool:
    if not hostname:
        return False
    normalized = hostname.strip("[]").lower()
    if normalized == "localhost":
        return True
    if normalized == "::1":
        return True
    return normalized == "127.0.0.1"


def _as_bytes(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


class SeedanceVideoProvider:
    """REST adapter with injectable transport for deterministic offline tests.

    ``transport`` receives ``(method, url, headers, body, files)``. JSON request
    bodies are UTF-8 bytes; file values are local paths. It returns an HTTP status
    and raw response bytes. The default implementation uses urllib.
    """

    def __init__(self, config: Mapping[str, Any] | None, profile: Mapping[str, Any], transport: Transport | None = None):
        self.config = dict(config or {})
        self.profile = dict(profile)
        self.mode = str(self.profile.get("mode", "live")).lower()
        self.route_alias = str(self.config.get("route_alias") or self.profile.get("profile_name") or "default")
        self.transport = transport or self._default_transport
        self.base_url = str(self.config.get("base_url") or self.profile.get("base_url") or "").rstrip("/")
        self.endpoints = dict(self.profile.get("endpoints") or {})
        overrides = self.config.get("endpoints")
        if isinstance(overrides, Mapping):
            self.endpoints.update({str(key): str(value) for key, value in overrides.items()})
        self._secrets = [
            str(self.config[key]) for key in ("api_key", "token", "access_token", "secret")
            if self.config.get(key)
        ]
        self.headers = {str(key): str(value) for key, value in (self.config.get("headers") or {}).items()}
        self._secrets.extend(
            value for key, value in self.headers.items()
            if re.search(r"(?i)(key|token|secret|authorization)", key) and value
        )
        token = self.config.get("api_key") or self.config.get("token") or self.config.get("access_token")
        if token:
            self.headers.setdefault("Authorization", f"Bearer {token}")
        self.headers.setdefault("Accept", "application/json")
        self.get_retries = max(0, int(self.config.get("get_retries", 2)))
        self.backoff_seconds = max(0.0, float(self.config.get("backoff_seconds", 0.1)))
        self._validate_endpoints()

    def _endpoint_url(self, key: str, **values: str) -> str:
        if key not in self.endpoints:
            raise VideoProviderError(f"Provider profile is missing endpoint {key!r}")
        endpoint = str(self.endpoints[key]).format(**values)
        parsed = urllib.parse.urlsplit(endpoint)
        if parsed.scheme:
            return endpoint
        if not self.base_url:
            raise VideoProviderError(f"Provider profile has no base_url for endpoint {key!r}")
        return self.base_url + "/" + endpoint.lstrip("/")

    def _validate_endpoints(self) -> None:
        if self.mode not in {"live", "fixture"}:
            raise ValueError("Provider profile mode must be 'live' or 'fixture'")
        for key, endpoint in self.endpoints.items():
            try:
                expanded = str(endpoint).format(id="fixture-id")
            except (KeyError, ValueError) as error:
                raise ValueError(f"Invalid endpoint template for {key}: {error}") from error
            parsed = urllib.parse.urlsplit(expanded)
            if not parsed.scheme:
                if not self.base_url:
                    raise ValueError(f"Endpoint {key!r} requires base_url")
                parsed = urllib.parse.urlsplit(self.base_url + "/" + expanded.lstrip("/"))
            if self.mode == "live":
                if parsed.scheme.lower() != "https" or not parsed.netloc:
                    raise ValueError(f"Live endpoint {key!r} must use HTTPS")
            elif self.mode == "fixture":
                if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
                    raise ValueError(f"Fixture endpoint {key!r} must be an absolute HTTP(S) endpoint")
                if parsed.scheme.lower() == "http" and not _loopback(parsed.hostname):
                    raise ValueError(f"Fixture HTTP endpoint {key!r} must use a loopback host")

    def _default_transport(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        files: dict[str, Path] | None,
    ) -> tuple[int, bytes]:
        request_headers = dict(headers)
        payload = body
        if files:
            boundary = "----seedance-" + uuid.uuid4().hex
            chunks: list[bytes] = []
            if body:
                try:
                    fields = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    fields = {}
                if isinstance(fields, dict):
                    for name, value in fields.items():
                        chunks.extend([
                            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n".encode(),
                            str(value).encode("utf-8"), b"\r\n",
                        ])
            for field, path in files.items():
                file_path = Path(path)
                filename = file_path.name.replace('"', "")
                content_type = "application/octet-stream"
                chunks.extend([
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{filename}\"\r\nContent-Type: {content_type}\r\n\r\n".encode(),
                    file_path.read_bytes(), b"\r\n",
                ])
            chunks.append(f"--{boundary}--\r\n".encode())
            payload = b"".join(chunks)
            request_headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif payload is not None:
            request_headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(url, data=payload, headers=request_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=float(self.config.get("timeout_seconds", 60))) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            safe = _redact_text(str(error), self._secrets)
            raise VideoProviderError(f"Transport failed for {_redact_url(url)}: {safe}") from error

    def _request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        files: dict[str, Path] | None = None,
        retry_get: bool = False,
    ) -> tuple[int, bytes]:
        attempts = self.get_retries + 1 if method == "GET" and retry_get else 1
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                status, response = self.transport(method, url, dict(self.headers), body, files)
                if not isinstance(status, int) or not isinstance(response, (bytes, bytearray)):
                    raise TypeError("transport must return (int status_code, raw bytes)")
                response = bytes(response)
                if 200 <= status < 300:
                    message = _redact_text(response.decode("utf-8", errors="replace"), self._secrets)
                    if _BILLING_MARKERS.search(message):
                        raise BalanceExhaustedError(
                            f"Provider reported a billing or balance limit for {_redact_url(url)}: {message}",
                            response_received=True,
                            status_code=status,
                        )
                    return status, response
                message = _redact_text(response.decode("utf-8", errors="replace"), self._secrets)
                text_to_check = message or f"HTTP {status}"
                error_type = BalanceExhaustedError if status == 402 or _BILLING_MARKERS.search(text_to_check) else VideoProviderError
                error = error_type(
                    f"Provider returned HTTP {status} for {_redact_url(url)}: {text_to_check}",
                    response_received=True,
                    status_code=status,
                )
                if (
                    method == "GET" and retry_get
                    and not isinstance(error, BalanceExhaustedError)
                    and status in {408, 425, 429, 500, 502, 503, 504}
                ):
                    last_error = error
                    if attempt + 1 < attempts:
                        time.sleep(self.backoff_seconds * (2 ** attempt))
                        continue
                raise error
            except VideoProviderError as error:
                if error.response_received:
                    raise
                last_error = error
            except Exception as error:  # A dropped connection may follow a paid POST.
                last_error = error
                if method != "GET" or not retry_get:
                    safe = _redact_text(str(error), self._secrets)
                    raise VideoProviderError(
                        f"Transport failed for {_redact_url(url)}: {safe}", response_received=False
                    ) from error
            if attempt + 1 < attempts:
                time.sleep(self.backoff_seconds * (2 ** attempt))
        safe = _redact_text(str(last_error or "unknown transport error"), self._secrets)
        raise VideoProviderError(f"GET retries exhausted for {_redact_url(url)}: {safe}") from last_error

    def _json_request(self, method: str, url: str, *, body: dict[str, Any] | None = None, retry_get: bool = False) -> dict[str, Any]:
        encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8") if body is not None else None
        _, raw = self._request(method, url, body=encoded, retry_get=retry_get)
        if not raw:
            return {}
        try:
            value = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            safe = _redact_text(raw.decode("utf-8", errors="replace"), self._secrets)
            raise VideoProviderError(f"Provider returned invalid JSON: {safe}", response_received=True) from error
        if not isinstance(value, dict):
            raise VideoProviderError("Provider JSON response must be an object", response_received=True)
        return value

    def upload_asset(self, path: str | Path, media_type: str) -> dict[str, Any]:
        normalized = str(media_type).lower()
        key = {"image": "upload_image", "video": "upload_video", "audio": "upload_audio"}.get(normalized)
        if not key:
            raise ValueError(f"Unsupported upload media_type: {media_type}")
        url = self._endpoint_url(key)
        _, raw = self._request("POST", url, files={"file": Path(path)})
        try:
            response = json.loads(raw.decode("utf-8-sig")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            safe = _redact_text(raw.decode("utf-8", errors="replace"), self._secrets)
            raise VideoProviderError(f"Upload returned invalid JSON: {safe}", response_received=True) from error
        if not isinstance(response, dict):
            raise VideoProviderError("Upload response must be a JSON object", response_received=True)
        filename_field = self.profile.get("response_fields", {}).get("upload_filename_field", "filename")
        filename = response.get(filename_field)
        if not isinstance(filename, str) or not filename.strip():
            raise VideoProviderError(f"Upload response is missing {filename_field!r}", response_received=True)
        return {**response, "filename": filename}

    def upload_image(self, path: str | Path) -> dict[str, Any]:
        return self.upload_asset(path, "image")

    def upload_video(self, path: str | Path) -> dict[str, Any]:
        return self.upload_asset(path, "video")

    def upload_audio(self, path: str | Path) -> dict[str, Any]:
        return self.upload_asset(path, "audio")

    def submit_video(self, payload: dict[str, Any]) -> dict[str, Any]:
        if (
            self.mode == "live"
            and self.profile.get("verified_for_live_image_jobs") is not True
            and any(payload.get(key) for key in ("reference_images", "background_master", "character_turnaround", "keyframes"))
        ):
            raise VideoProviderError(
                "Live image-backed video submission is blocked: profile is not verified for live image jobs"
            )
        response = self._json_request("POST", self._endpoint_url("submit_video"), body=payload)
        fields = self.profile.get("response_fields", {})
        job_id_field = fields.get("job_id_field", "id")
        status_field = fields.get("status_field", "status")
        remote_id = response.get(job_id_field)
        if remote_id is None or str(remote_id).strip() == "":
            raise VideoProviderError(f"Video submit response is missing {job_id_field!r}", response_received=True)
        return {**response, "remote_id": str(remote_id), "status": response.get(status_field, "submitted")}

    def submit(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.submit_video(payload)

    def poll(self, remote_id: str) -> dict[str, Any]:
        response = self._json_request(
            "GET", self._endpoint_url("get_video", id=urllib.parse.quote(str(remote_id), safe="")), retry_get=True
        )
        status_field = self.profile.get("response_fields", {}).get("status_field", "status")
        if status_field in response and "status" not in response:
            response["status"] = response[status_field]
        return response

    def download(self, remote_id: str) -> bytes:
        _, raw = self._request(
            "GET",
            self._endpoint_url("download_video", id=urllib.parse.quote(str(remote_id), safe="")),
            retry_get=True,
        )
        return raw


__all__ = ["BalanceExhaustedError", "SeedanceVideoProvider", "VideoProviderError"]
