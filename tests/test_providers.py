from __future__ import annotations

import json
from contextlib import contextmanager

import httpx
import pytest
from fastapi.testclient import TestClient

from doubao_work2api import app as app_module
from doubao_work2api.app import create_app
from doubao_work2api.config import Settings
from doubao_work2api.providers import ProviderConfigError, ProviderRegistry


def settings(tmp_path, *, api_key: str = "secret") -> Settings:
    return Settings(
        api_key=api_key,
        accounts_dir=tmp_path / "accounts",
        data_dir=tmp_path / "data",
        request_timeout_seconds=5,
    )


@contextmanager
def admin_client(app):
    with TestClient(app) as client:
        response = client.post("/admin/login", json={"password": "admin"})
        assert response.status_code == 200
        yield client


def write_providers(tmp_path, rows):
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "providers.json").write_text(
        json.dumps({"providers": rows}, ensure_ascii=False), encoding="utf-8"
    )


def provider_row(**overrides):
    row = {
        "id": "sub2api",
        "base_url": "http://sub2api.test",
        "api_key": "sk-upstream",
        "models": ["claude-*"],
        "protocol": "anthropic",
    }
    row.update(overrides)
    return row


def test_registry_matching_and_mapping(tmp_path):
    write_providers(
        tmp_path,
        [provider_row(model_map={"claude-*": "person-kimi-k3-1-pro-highspeed-261111"})],
    )
    registry = ProviderRegistry(tmp_path / "data" / "providers.json")
    provider = registry.match("claude-sonnet-4-5", "anthropic")
    assert provider is not None
    assert provider.resolve_model("claude-sonnet-4-5") == "person-kimi-k3-1-pro-highspeed-261111"
    assert registry.match("claude-sonnet-4-5", "openai") is None
    assert registry.match("gpt-5", "anthropic") is None


def test_registry_rejects_unsafe_base_url(tmp_path):
    with pytest.raises(ProviderConfigError):
        ProviderRegistry(
            tmp_path / "data" / "providers.json"
        ).save([provider_row(base_url="file:///etc/passwd")])


def test_external_anthropic_forwarding(tmp_path, monkeypatch):
    write_providers(tmp_path, [provider_row()])
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-5",
                "content": [{"type": "text", "text": "OK"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 3, "output_tokens": 1},
            },
        )

    original = httpx.AsyncClient

    class FakeClient(original):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(app_module.httpx, "AsyncClient", FakeClient)
    with TestClient(create_app(settings(tmp_path))) as client:
        response = client.post(
            "/v1/messages",
            headers={"x-api-key": "secret", "anthropic-version": "2023-06-01"},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 200
    assert response.headers["x-gateway-provider"] == "sub2api"
    assert captured["url"] == "http://sub2api.test/v1/messages"
    assert captured["headers"]["authorization"] == "Bearer sk-upstream"
    assert captured["headers"]["x-api-key"] == "sk-upstream"
    assert captured["body"]["model"] == "claude-sonnet-4-5"


def test_external_openai_forwarding_and_model_listing(tmp_path, monkeypatch):
    write_providers(
        tmp_path,
        [
            provider_row(
                protocol="openai",
                models=["gpt-5"],
                model_map={"gpt-5": "upstream-gpt-5"},
            )
        ],
    )
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "id": "chatcmpl_test",
                "object": "chat.completion",
                "model": "upstream-gpt-5",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
            },
        )

    original = httpx.AsyncClient

    class FakeClient(original):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(app_module.httpx, "AsyncClient", FakeClient)
    with TestClient(create_app(settings(tmp_path))) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret"},
            json={"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]},
        )
        listed = client.get("/v1/models", headers={"Authorization": "Bearer secret"})
    assert response.status_code == 200
    assert captured["url"] == "http://sub2api.test/v1/chat/completions"
    assert captured["body"]["model"] == "upstream-gpt-5"
    assert listed.status_code == 200
    assert "gpt-5" in [item["id"] for item in listed.json()["data"]]


def test_admin_provider_endpoint_masks_secret(tmp_path):
    with admin_client(create_app(settings(tmp_path))) as client:
        saved = client.put(
            "/admin/providers",
            json={"providers": [provider_row()]},
        )
        listed = client.get("/admin/providers")
    assert saved.status_code == 200
    assert listed.status_code == 200
    assert listed.json()["providers"][0]["has_api_key"] is True
    assert "sk-upstream" not in listed.text


def test_external_responses_forwarding(tmp_path, monkeypatch):
    write_providers(
        tmp_path,
        [provider_row(protocol="responses", models=["gpt-5"], model_map={"gpt-5": "upstream-gpt-5"})],
    )
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "id": "resp_test",
                "object": "response",
                "model": "upstream-gpt-5",
                "output": [],
                "status": "completed",
            },
        )

    original = httpx.AsyncClient

    class FakeClient(original):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(app_module.httpx, "AsyncClient", FakeClient)
    with TestClient(create_app(settings(tmp_path))) as client:
        response = client.post(
            "/v1/responses",
            headers={"Authorization": "Bearer secret"},
            json={"model": "gpt-5", "input": "hi"},
        )
    assert response.status_code == 200
    assert captured["url"] == "http://sub2api.test/v1/responses"
    assert captured["body"]["model"] == "upstream-gpt-5"


def test_admin_provider_round_trip_keeps_existing_secret(tmp_path):
    with admin_client(create_app(settings(tmp_path))) as client:
        first = client.put("/admin/providers", json={"providers": [provider_row()]})
        assert first.status_code == 200
        listed = client.get("/admin/providers").json()["providers"]
        second = client.put("/admin/providers", json={"providers": listed})
        assert second.status_code == 200
        stored = client.app.state.providers.providers[0]
    assert stored.secret() == "sk-upstream"
    assert "sk-upstream" not in second.text


def test_external_forwarding_requires_model_permission(tmp_path, monkeypatch):
    write_providers(tmp_path, [provider_row()])
    app = create_app(settings(tmp_path))
    assert app.state.providers.match("claude-sonnet-4-5", "anthropic") is not None
    with admin_client(app) as client:
        created = client.post(
            "/admin/keys",
            json={"name": "restricted", "models": ["seed-lite-7b"]},
        )
        assert created.status_code == 200
        key = created.json()["key"]
        response = client.post(
            "/v1/messages",
            headers={"x-api-key": key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 403
