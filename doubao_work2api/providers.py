"""Optional OpenAI/Anthropic-compatible external upstream providers.

The built-in path remains the DoubaoWork account pool.  This module adds a
small, opt-in routing layer for gateways such as Sub2API, one-api, new-api or
LiteLLM: a model that is not present in the Doubao catalog can be forwarded to
a configured external endpoint with the original request body.

Configuration is intentionally local-first: ``data/providers.json`` is read at
startup.  When an account vault is supplied the document is AES-GCM encrypted
at rest, matching the existing account storage.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .private_json import save_private_json
from .vault import AccountVault

_PROTOCOLS = {"auto", "openai", "anthropic", "responses"}
_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_MAX_MODELS = 512
_MAX_MODEL_LENGTH = 256


class ProviderConfigError(ValueError):
    """Raised when providers.json is invalid; the caller keeps old config."""


@dataclass(slots=True)
class Provider:
    id: str
    base_url: str
    api_key: str = ""
    api_key_env: str = ""
    models: tuple[str, ...] = ()
    model_map: dict[str, str] = field(default_factory=dict)
    protocol: str = "auto"
    enabled: bool = True
    timeout: float = 180.0
    display_name: str = ""
    auth: str = "both"
    headers: dict[str, str] = field(default_factory=dict)
    failures: int = 0
    cooldown_until: float = 0.0

    @property
    def available(self) -> bool:
        return self.enabled and self.cooldown_until <= time.time()

    def secret(self) -> str:
        if self.api_key:
            return self.api_key
        if self.api_key_env:
            return os.environ.get(self.api_key_env, "")
        return ""

    def matches(self, model: str) -> bool:
        value = (model or "").strip().lower()
        return any(fnmatch.fnmatchcase(value, pattern.lower()) for pattern in self.models)

    def supports(self, protocol: str) -> bool:
        return self.protocol == "auto" or self.protocol == protocol

    def resolve_model(self, model: str) -> str:
        value = (model or "").strip()
        if value in self.model_map:
            return self.model_map[value]
        lowered = value.lower()
        for pattern, target in self.model_map.items():
            if fnmatch.fnmatchcase(lowered, pattern.lower()):
                return target
        return value

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "base_url": self.base_url,
            "models": list(self.models),
            "model_map": dict(self.model_map),
            "protocol": self.protocol,
            "enabled": self.enabled,
            "timeout": self.timeout,
            "display_name": self.display_name,
            "auth": self.auth,
            "headers": dict(self.headers),
            "has_api_key": bool(self.secret()),
            "api_key_env": self.api_key_env,
            "available": self.available,
            "cooldown_seconds": max(0, int(self.cooldown_until - time.time())),
            "consecutive_failures": self.failures,
        }

    def to_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "id": self.id,
            "base_url": self.base_url,
            "models": list(self.models),
            "model_map": dict(self.model_map),
            "protocol": self.protocol,
            "enabled": self.enabled,
            "timeout": self.timeout,
            "display_name": self.display_name,
            "auth": self.auth,
            "headers": dict(self.headers),
        }
        if self.api_key:
            document["api_key"] = self.api_key
        if self.api_key_env:
            document["api_key_env"] = self.api_key_env
        return document

    def record_success(self) -> None:
        self.failures = 0
        self.cooldown_until = 0.0

    def record_failure(self) -> None:
        self.failures += 1
        if self.failures >= 3:
            self.cooldown_until = time.time() + 30.0

    def endpoint(self, path: str) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/v1") and path.startswith("/v1/"):
            return base + path[3:]
        return base + path


class ProviderRegistry:
    def __init__(self, path: Path | None, *, vault: AccountVault | None = None) -> None:
        self.path = path
        self.vault = vault
        self.providers: list[Provider] = []
        self.load()

    def load(self) -> None:
        if self.path is None or not self.path.exists():
            self.providers = []
            return
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(document, dict) and "ciphertext" in document:
                if self.vault is None:
                    raise ProviderConfigError("providers.json 已加密，但未配置解密密钥。")
                document = self.vault.decode(document)
            rows = document.get("providers", []) if isinstance(document, dict) else document
            if not isinstance(rows, list):
                raise ProviderConfigError("providers 必须是列表。")
            self.providers = [self._parse(row, index) for index, row in enumerate(rows)]
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise ProviderConfigError(f"providers.json 无效：{exc}") from exc

    def save(self, rows: list[dict[str, Any]]) -> None:
        if not isinstance(rows, list):
            raise ProviderConfigError("providers 必须是列表。")
        existing = {provider.id: provider for provider in self.providers}
        prepared: list[dict[str, Any]] = []
        for row in rows:
            if isinstance(row, dict) and not row.get("api_key") and not row.get("api_key_env"):
                previous = existing.get(str(row.get("id", "")))
                if previous is not None and (previous.api_key or previous.api_key_env):
                    row = dict(row)
                    if previous.api_key:
                        row["api_key"] = previous.api_key
                    else:
                        row["api_key_env"] = previous.api_key_env
            prepared.append(row)
        parsed = [self._parse(row, index) for index, row in enumerate(prepared)]
        ids = [provider.id for provider in parsed]
        if len(ids) != len(set(ids)):
            raise ProviderConfigError("provider id 不能重复。")
        document: dict[str, Any] = {"providers": [provider.to_document() for provider in parsed]}
        if self.path is not None:
            if self.vault is not None:
                document = self.vault.encode(document)
            save_private_json(self.path, document)
        self.providers = parsed

    def public_list(self) -> list[dict[str, Any]]:
        return [provider.public_dict() for provider in self.providers]

    def match(self, model: str, protocol: str) -> Provider | None:
        value = (model or "").strip()
        if not value:
            return None
        candidates = [
            provider for provider in self.providers
            if provider.available and provider.supports(protocol) and provider.matches(value)
        ]
        if not candidates:
            return None
        exact = [provider for provider in candidates if value.lower() in {item.lower() for item in provider.models}]
        return (exact or candidates)[0]

    def supports_model(self, model: str) -> bool:
        value = (model or "").strip()
        return bool(value) and any(provider.enabled and provider.matches(value) for provider in self.providers)

    def model_cards(self) -> list[tuple[str, str]]:
        result: list[tuple[str, str]] = []
        seen: set[str] = set()
        for provider in self.providers:
            if not provider.enabled:
                continue
            for model in provider.models:
                if "*" in model or "?" in model or model.lower() in seen:
                    continue
                seen.add(model.lower())
                result.append((model, f"provider:{provider.id}"))
        return result

    def _parse(self, row: Any, index: int) -> Provider:
        if not isinstance(row, dict):
            raise ProviderConfigError(f"providers[{index}] 必须是对象。")
        provider_id = row.get("id")
        if not isinstance(provider_id, str) or not _ID_PATTERN.fullmatch(provider_id):
            raise ProviderConfigError(f"providers[{index}].id 只能包含小写字母、数字、- 和 _。")
        base_url = row.get("base_url")
        if not isinstance(base_url, str) or not _valid_base_url(base_url):
            raise ProviderConfigError(f"providers[{index}].base_url 必须是 http/https 地址，且不能带查询串或片段。")
        api_key = row.get("api_key", "")
        api_key_env = row.get("api_key_env", "")
        if api_key is not None and not isinstance(api_key, str):
            raise ProviderConfigError(f"providers[{index}].api_key 必须是字符串。")
        if api_key_env is not None and not isinstance(api_key_env, str):
            raise ProviderConfigError(f"providers[{index}].api_key_env 必须是字符串。")
        api_key = (api_key or "").strip()
        api_key_env = (api_key_env or "").strip()
        if len(api_key) > 4096:
            raise ProviderConfigError(f"providers[{index}].api_key 过长。")
        if api_key_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", api_key_env):
            raise ProviderConfigError(f"providers[{index}].api_key_env 不是合法的环境变量名。")
        if not api_key and not api_key_env:
            raise ProviderConfigError(f"providers[{index}] 必须提供 api_key 或 api_key_env。")

        models = row.get("models")
        if not isinstance(models, list) or not models or len(models) > _MAX_MODELS:
            raise ProviderConfigError(f"providers[{index}].models 必须是非空字符串列表。")
        normalized_models: list[str] = []
        for model in models:
            if not isinstance(model, str) or not model.strip() or len(model) > _MAX_MODEL_LENGTH:
                raise ProviderConfigError(f"providers[{index}].models 含无效模型名。")
            normalized_models.append(model.strip())
        if len({model.lower() for model in normalized_models}) != len(normalized_models):
            raise ProviderConfigError(f"providers[{index}].models 不能重复。")

        model_map = row.get("model_map", {})
        if model_map is None:
            model_map = {}
        if not isinstance(model_map, dict):
            raise ProviderConfigError(f"providers[{index}].model_map 必须是对象。")
        normalized_map: dict[str, str] = {}
        for source, target in model_map.items():
            if not isinstance(source, str) or not isinstance(target, str) or not source.strip() or not target.strip():
                raise ProviderConfigError(f"providers[{index}].model_map 的键和值必须是非空字符串。")
            if len(source) > _MAX_MODEL_LENGTH or len(target) > _MAX_MODEL_LENGTH:
                raise ProviderConfigError(f"providers[{index}].model_map 模型名过长。")
            normalized_map[source.strip()] = target.strip()

        protocol = row.get("protocol", "auto")
        if protocol not in _PROTOCOLS:
            raise ProviderConfigError(f"providers[{index}].protocol 必须是 {sorted(_PROTOCOLS)} 之一。")

        enabled = row.get("enabled", True)
        if type(enabled) is not bool:
            raise ProviderConfigError(f"providers[{index}].enabled 必须是布尔值。")
        timeout = row.get("timeout", 180.0)
        if type(timeout) not in (int, float) or not 1 <= float(timeout) <= 3600:
            raise ProviderConfigError(f"providers[{index}].timeout 必须在 1-3600 秒之间。")
        display_name = row.get("display_name", "")
        if display_name is not None and not isinstance(display_name, str):
            raise ProviderConfigError(f"providers[{index}].display_name 必须是字符串。")
        auth = row.get("auth", "both")
        if auth not in {"both", "bearer", "x-api-key"}:
            raise ProviderConfigError(f"providers[{index}].auth 必须是 both、bearer 或 x-api-key。")
        headers = row.get("headers", {})
        if headers is None:
            headers = {}
        if not isinstance(headers, dict):
            raise ProviderConfigError(f"providers[{index}].headers 必须是对象。")
        normalized_headers: dict[str, str] = {}
        for name, value in headers.items():
            if not isinstance(name, str) or not isinstance(value, str) or not name.strip():
                raise ProviderConfigError(f"providers[{index}].headers 的键和值必须是非空字符串。")
            if len(name) > 128 or len(value) > 4096:
                raise ProviderConfigError(f"providers[{index}].headers 过长。")
            normalized_headers[name.strip()] = value.strip()

        return Provider(
            id=provider_id,
            base_url=base_url.rstrip("/"),
            api_key=api_key,
            api_key_env=api_key_env,
            models=tuple(normalized_models),
            model_map=normalized_map,
            protocol=protocol,
            enabled=enabled,
            timeout=float(timeout),
            display_name=(display_name or provider_id).strip()[:128],
            auth=auth,
            headers=normalized_headers,
        )


def _valid_base_url(value: str) -> bool:
    if len(value) > 2048:
        return False
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return False
    if parts.username or parts.password or parts.query or parts.fragment:
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    return port is None or 0 < port < 65536


def provider_headers(provider: Provider, *, protocol: str, incoming: dict[str, str], stream: bool = False) -> dict[str, str]:
    """Build the upstream auth and protocol headers without leaking client keys."""
    secret = provider.secret()
    headers: dict[str, str] = {
        "content-type": "application/json",
        "accept": incoming.get("accept", "text/event-stream" if stream else "application/json"),
    }
    if provider.auth in {"both", "bearer"}:
        headers["authorization"] = f"Bearer {secret}"
    if provider.auth in {"both", "x-api-key"}:
        headers["x-api-key"] = secret
    if protocol == "anthropic":
        headers["anthropic-version"] = incoming.get("anthropic-version", "2023-06-01")
        if incoming.get("anthropic-beta"):
            headers["anthropic-beta"] = incoming["anthropic-beta"]
    for name in ("user-agent", "x-request-id", "openai-organization", "openai-project"):
        if incoming.get(name):
            headers[name] = incoming[name]
    headers.update(provider.headers)
    return headers
