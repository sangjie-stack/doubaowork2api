import json

import pytest
from fastapi.testclient import TestClient

from doubao_work2api.anthropic import (
    AnthropicBadRequest,
    anthropic_stream,
    anthropic_to_chat,
    chat_to_anthropic,
)
from doubao_work2api.app import create_app
from doubao_work2api.config import Settings


def test_basic_request_conversion():
    chat = anthropic_to_chat(
        {
            "model": "deepseek-v4.1-flash",
            "max_tokens": 1024,
            "system": [{"type": "text", "text": "You are terse."}],
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [
                {
                    "name": "read_file",
                    "description": "Read a file",
                    "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
                }
            ],
            "tool_choice": {"type": "any", "disable_parallel_tool_use": True},
        },
        "default-model",
    )
    assert chat.model == "deepseek-v4.1-flash"
    assert chat.messages[0].role == "system"
    assert chat.messages[0].content == "You are terse."
    assert chat.messages[1].content.startswith("hi")
    assert "Gateway compatibility note" in chat.messages[1].content
    assert "read_file" in chat.messages[1].content
    assert chat.max_tokens == 1024
    assert chat.tools[0]["function"]["name"] == "read_file"
    assert chat.tool_choice == "required"
    assert chat.parallel_tool_calls is False


def test_system_role_inside_messages_is_folded():
    chat = anthropic_to_chat(
        {
            "max_tokens": 16,
            "system": "top",
            "messages": [
                {"role": "system", "content": [{"type": "text", "text": "inner"}]},
                {"role": "user", "content": "hi"},
            ],
        },
        "m",
    )
    assert chat.messages[0].role == "system"
    assert chat.messages[0].content == "top\ninner"
    assert chat.messages[1].content == "hi"


def test_claude_code_context_reminders_are_stripped():
    chat = anthropic_to_chat(
        {
            "max_tokens": 32,
            "messages": [
                {
                    "role": "user",
                    "content": "<system-reminder>deferred tools via ToolSearch</system-reminder>\n读取 hello.txt",
                }
            ],
        },
        "m",
    )
    assert chat.messages[0].content == "读取 hello.txt"


def test_all_reminder_message_is_preserved():
    text = "<system-reminder>only context</system-reminder>"
    chat = anthropic_to_chat({"max_tokens": 8, "messages": [{"role": "user", "content": text}]}, "m")
    assert chat.messages[0].content == text


def test_tool_directive_is_attached_to_last_user_turn():
    chat = anthropic_to_chat(
        {
            "max_tokens": 32,
            "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
            "messages": [
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "second"},
            ],
        },
        "m",
    )
    assert chat.messages[-1].content.startswith("second")
    assert "Gateway compatibility note" in chat.messages[-1].content
    assert "Read" in chat.messages[-1].content


def test_tool_use_and_tool_result_roundtrip():
    chat = anthropic_to_chat(
        {
            "max_tokens": 512,
            "messages": [
                {"role": "user", "content": "inspect"},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "checking"},
                        {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "a.txt"}},
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "hello"},
                        {"type": "text", "text": "continue"},
                    ],
                },
            ],
        },
        "m",
    )
    assistant = chat.messages[1]
    assert assistant.content == "checking"
    assert assistant.tool_calls[0]["id"] == "toolu_1"
    tool = chat.messages[2]
    assert tool.role == "tool"
    assert tool.tool_call_id == "toolu_1"
    assert tool.content == "hello"
    assert chat.messages[3].content == "continue"


def test_image_block_conversion():
    chat = anthropic_to_chat(
        {
            "max_tokens": 64,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "what is this"},
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"},
                        },
                    ],
                }
            ],
        },
        "m",
    )
    parts = chat.messages[0].content
    assert parts[0] == {"type": "text", "text": "what is this"}
    assert parts[1]["image_url"]["url"] == "data:image/png;base64,QUJD"


def test_invalid_requests_raise_bad_request():
    with pytest.raises(AnthropicBadRequest):
        anthropic_to_chat({"messages": []}, "m")
    with pytest.raises(AnthropicBadRequest):
        anthropic_to_chat({"max_tokens": 0, "messages": [{"role": "user", "content": "x"}]}, "m")
    with pytest.raises(AnthropicBadRequest):
        anthropic_to_chat(
            {"max_tokens": 10, "messages": [{"role": "user", "content": [{"type": "video"}]}]},
            "m",
        )


def test_response_conversion_with_tool_calls():
    result = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "done",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 7},
    }
    message = chat_to_anthropic(result, model="m")
    assert message["type"] == "message"
    assert message["stop_reason"] == "tool_use"
    assert message["content"][0] == {"type": "text", "text": "done"}
    assert message["content"][1]["input"] == {"path": "a.txt"}
    assert message["usage"] == {"input_tokens": 12, "output_tokens": 7}


async def fake_source():
    yield 'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n'
    yield (
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1",'
        '"function":{"name":"read_file","arguments":"{\\"path\\":\\"a.txt\\"}"}}]}}]}\n\n'
    )
    yield 'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}],"usage":{"completion_tokens":9}}\n\n'
    yield "data: [DONE]\n\n"


@pytest.mark.asyncio
async def test_stream_emits_anthropic_event_sequence():
    events = [event async for event in anthropic_stream(fake_source(), model="m", input_tokens=11)]
    names = [line.split(":", 1)[1].strip() for event in events for line in event.splitlines() if line.startswith("event:")]
    assert names[0] == "message_start"
    assert "content_block_start" in names
    assert "content_block_delta" in names
    assert any('"input_json_delta"' in event for event in events)
    assert names[-2:] == ["message_delta", "message_stop"]
    delta = json.loads(next(line[5:].strip() for line in events[-2].splitlines() if line.startswith("data:")))
    assert delta["delta"]["stop_reason"] == "tool_use"
    assert delta["usage"]["output_tokens"] == 9


def test_messages_route_requires_auth_and_returns_anthropic_errors(tmp_path):
    settings = Settings(
        api_key="secret",
        accounts_dir=tmp_path / "accounts",
        data_dir=tmp_path / "data",
    )
    with TestClient(create_app(settings)) as client:
        denied = client.post("/v1/messages", json={"max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]})
        assert denied.status_code == 401
        assert denied.json()["type"] == "error"
        missing = client.post(
            "/v1/messages",
            headers={"x-api-key": "secret"},
            json={"max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert missing.status_code == 503
        assert missing.json()["error"]["type"] == "api_error"
        claude = client.post(
            "/v1/messages",
            headers={"x-api-key": "secret"},
            json={"model": "claude-sonnet-4-5", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert claude.status_code == 503
        unknown = client.post(
            "/v1/messages",
            headers={"x-api-key": "secret"},
            json={"model": "not-a-model", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert unknown.status_code == 400
        counted = client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": "secret"},
            json={"model": "deepseek-v4.1-flash", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert counted.status_code == 200
        assert counted.json()["input_tokens"] > 0
