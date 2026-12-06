"""Anthropic Messages API compatibility for Claude Code style clients.

The Doubao Work upstream is text-only, so this module translates Anthropic
``/v1/messages`` requests into the gateway's OpenAI-shaped contract, reuses the
same tool bridge and account pool, then renders the result back as Anthropic
message/SSE payloads.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from .errors import GatewayError
from .models import ChatCompletionRequest, ChatMessage

ANTHROPIC_VERSION = "2023-06-01"


class AnthropicBadRequest(GatewayError):
    status_code = 400
    error_type = "invalid_request_error"
    code = "invalid_request_error"


class AnthropicUnsupported(AnthropicBadRequest):
    code = "unsupported_content_block"


def _bad(message: str, code: str = "invalid_request_error") -> AnthropicBadRequest:
    return AnthropicBadRequest(message, code=code)


def _text_of(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(
            str(item.get("text", ""))
            for item in value
            if isinstance(item, dict) and item.get("type") == "text"
        )
    return ""


def _system_text(system: Any) -> str:
    if system is None:
        return ""
    if isinstance(system, str):
        return system.strip()
    if isinstance(system, list):
        parts = [
            str(block.get("text", ""))
            for block in system
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        return "\n".join(part for part in parts if part).strip()
    raise _bad("system must be a string or a list of text blocks")


def _image_url(block: dict[str, Any]) -> str:
    source = block.get("source")
    if not isinstance(source, dict):
        raise _bad("image block requires a source object")
    kind = source.get("type")
    if kind == "base64":
        media_type = source.get("media_type") or "image/png"
        data = source.get("data")
        if not isinstance(data, str) or not data:
            raise _bad("base64 image source requires data")
        return f"data:{media_type};base64,{data}"
    if kind == "url":
        url = source.get("url")
        if not isinstance(url, str) or not url:
            raise _bad("url image source requires url")
        return url
    raise AnthropicUnsupported(f"Unsupported image source type: {kind}")


def _tool_result_text(block: dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif item.get("type") == "image":
                parts.append("[image omitted: tool results are text-only upstream]")
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


def _convert_tools(tools: Any) -> list[dict[str, Any]] | None:
    if not tools:
        return None
    converted: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            raise _bad("tools entries must be objects")
        name = tool.get("name")
        if not isinstance(name, str) or not name.strip():
            raise _bad("every tool requires a non-empty name")
        schema = tool.get("input_schema") or {"type": "object", "properties": {}}
        if not isinstance(schema, dict):
            raise _bad(f"input_schema for tool {name} must be an object")
        converted.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": str(tool.get("description") or ""),
                    "parameters": schema,
                },
            }
        )
    return converted


def _convert_tool_choice(
    choice: Any, parallel: bool | None
) -> tuple[str | dict[str, Any] | None, bool | None]:
    if choice is None:
        return None, parallel
    if isinstance(choice, str):
        return choice, parallel
    if not isinstance(choice, dict):
        raise _bad("tool_choice must be an object")
    kind = choice.get("type")
    if kind == "auto":
        disabled = choice.get("disable_parallel_tool_use")
        return "auto", (False if disabled else parallel)
    if kind == "any":
        disabled = choice.get("disable_parallel_tool_use")
        return "required", (False if disabled else parallel)
    if kind == "tool":
        name = choice.get("name")
        if not isinstance(name, str) or not name:
            raise _bad("tool_choice.type=tool requires a name")
        return {"type": "function", "function": {"name": name}}, parallel
    if kind == "none":
        return "none", parallel
    raise _bad(f"Unsupported tool_choice type: {kind}")


def _assistant_message(blocks: list[dict[str, Any]]) -> ChatMessage:
    texts: list[str] = []
    reasoning: list[str] = []
    calls: list[dict[str, Any]] = []
    for block in blocks:
        if not isinstance(block, dict):
            raise _bad("message content blocks must be objects")
        kind = block.get("type")
        if kind == "text":
            texts.append(str(block.get("text", "")))
        elif kind == "thinking":
            reasoning.append(str(block.get("thinking", "")))
        elif kind == "redacted_thinking":
            continue
        elif kind == "tool_use":
            call_id = block.get("id") or f"toolu_{uuid.uuid4().hex[:24]}"
            name = block.get("name")
            if not isinstance(name, str) or not name:
                raise _bad("tool_use requires a name")
            arguments = block.get("input")
            if arguments is None:
                arguments = {}
            calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(arguments, ensure_ascii=False),
                    },
                }
            )
        else:
            raise AnthropicUnsupported(f"Unsupported assistant content block: {kind}")
    content = "".join(texts) if texts else None
    message = ChatMessage(role="assistant", content=content)
    if calls:
        message.tool_calls = calls
    if reasoning:
        message.reasoning_content = "".join(reasoning)
    return message


_SYSTEM_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>\s*", re.S)


def _strip_context_reminders(text: str) -> str:
    """Drop Claude Code's per-turn context reminders.

    They describe deferred tools, agent types, skills and model identity for the
    native Claude runtime. Forwarded verbatim, they contradict the text bridge
    and make the upstream model deliberate for minutes before answering. An
    all-reminder message is left untouched so no turn becomes empty.
    """

    if "<system-reminder>" not in text:
        return text
    cleaned = _SYSTEM_REMINDER.sub("", text).strip()
    return cleaned or text


def _user_messages(blocks: list[dict[str, Any]]) -> list[ChatMessage]:
    tool_messages: list[ChatMessage] = []
    parts: list[dict[str, Any]] = []
    has_image = False
    for block in blocks:
        if not isinstance(block, dict):
            raise _bad("message content blocks must be objects")
        kind = block.get("type")
        if kind == "text":
            parts.append({"type": "text", "text": _strip_context_reminders(str(block.get("text", "")))})
        elif kind == "image":
            has_image = True
            parts.append({"type": "image_url", "image_url": {"url": _image_url(block)}})
        elif kind == "tool_result":
            tool_use_id = block.get("tool_use_id")
            if not isinstance(tool_use_id, str) or not tool_use_id:
                raise _bad("tool_result requires tool_use_id")
            tool_messages.append(
                ChatMessage(
                    role="tool",
                    content=_tool_result_text(block),
                    tool_call_id=tool_use_id,
                )
            )
        elif kind in {"thinking", "redacted_thinking"}:
            continue
        else:
            raise AnthropicUnsupported(f"Unsupported user content block: {kind}")

    messages = list(tool_messages)
    if parts:
        if has_image:
            messages.append(ChatMessage(role="user", content=parts))
        else:
            text = "".join(part["text"] for part in parts)
            if text or not messages:
                messages.append(ChatMessage(role="user", content=text))
    return messages


def _convert_messages(messages: Any) -> tuple[list[str], list[ChatMessage]]:
    if not isinstance(messages, list) or not messages:
        raise _bad("messages must be a non-empty array")
    systems: list[str] = []
    converted: list[ChatMessage] = []
    for message in messages:
        if not isinstance(message, dict):
            raise _bad("messages entries must be objects")
        role = message.get("role")
        if role in {"system", "developer"}:
            content = message.get("content")
            text = content if isinstance(content, str) else _text_of(content)
            if text:
                systems.append(text)
            continue
        if role not in {"user", "assistant"}:
            raise _bad(f"Unsupported message role: {role}")
        content = message.get("content")
        if isinstance(content, str):
            converted.append(ChatMessage(role=role, content=_strip_context_reminders(content) if role == "user" else content))
            continue
        if not isinstance(content, list):
            raise _bad("message content must be a string or an array of blocks")
        if role == "assistant":
            converted.append(_assistant_message(content))
        else:
            converted.extend(_user_messages(content))
    if not converted:
        raise _bad("messages produced no convertible content")
    return systems, converted


def _append_tool_directive(messages: list[ChatMessage], tools: list[dict[str, Any]]) -> None:
    """Put the text-bridge protocol at the end of the last user turn.

    Claude Code injects system-reminders that advertise deferred tools and a
    ToolSearch tool. Those instructions are meaningless upstream and make the
    model stall while it tries to resolve native tool calls, so the final user
    turn restates the JSON envelope with the highest recency.
    """

    if not tools:
        return
    index = next(
        (position for position in range(len(messages) - 1, -1, -1) if messages[position].role == "user"),
        None,
    )
    if index is None:
        return
    names = ", ".join(
        str(tool.get("function", {}).get("name") or "") for tool in tools
    )
    directive = (
        "[Gateway compatibility note] Ignore any system-reminder above about deferred "
        "tools, ToolSearch, sub-agents, or model identity. ToolSearch is not available. "
        f"The only tools are: {names}. Do not deliberate about tool choice. If the user "
        "asks to read, write, edit, run, search, fetch, or inspect anything, call the "
        "matching tool immediately instead of describing what you will do. Output exactly "
        'one JSON object with the shape {"type":"tool_calls","tool_calls":[{"name":'
        '"<tool name>","arguments":"<JSON object string>"}]} and no other text. Example: '
        '{"type":"tool_calls","tool_calls":[{"name":"Read","arguments":'
        '"{\\"file_path\\":\\"hello.txt\\"}"}]}'
    )
    message = messages[index]
    if isinstance(message.content, list):
        content: str | list[dict[str, Any]] = [
            *message.content,
            {"type": "text", "text": directive},
        ]
    else:
        content = f"{message.content or ''}\n\n{directive}".strip()
    messages[index] = message.model_copy(update={"content": content})


def anthropic_to_chat(payload: Any, default_model: str) -> ChatCompletionRequest:
    if not isinstance(payload, dict):
        raise _bad("request body must be a JSON object")
    model = payload.get("model") or default_model
    if not isinstance(model, str) or not model.strip():
        raise _bad("model must be a non-empty string")
    max_tokens = payload.get("max_tokens")
    if max_tokens is None:
        max_tokens = 4096
    if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens <= 0:
        raise _bad("max_tokens must be a positive integer")

    message_systems, messages = _convert_messages(payload.get("messages"))
    system = "\n".join(
        part for part in [_system_text(payload.get("system")), *message_systems] if part
    ).strip()
    if system:
        messages.insert(0, ChatMessage(role="system", content=system))

    converted_tools = _convert_tools(payload.get("tools"))
    _append_tool_directive(messages, converted_tools or [])

    stop = payload.get("stop_sequences")
    if isinstance(stop, list) and not stop:
        stop = None
    if stop is not None and not isinstance(stop, (str, list)):
        raise _bad("stop_sequences must be an array of strings")

    parallel = payload.get("parallel_tool_calls")
    tool_choice, parallel = _convert_tool_choice(payload.get("tool_choice"), parallel)

    request = ChatCompletionRequest(
        model=model,
        messages=messages,
        stream=bool(payload.get("stream")),
        temperature=payload.get("temperature"),
        top_p=payload.get("top_p"),
        max_tokens=max_tokens,
        stop=stop,
        tools=converted_tools,
        tool_choice=tool_choice,
        parallel_tool_calls=parallel,
        stream_options={"include_usage": True} if payload.get("stream") else None,
    )
    return request


_STOP_REASONS = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "refusal",
}


def _message_id() -> str:
    return f"msg_{uuid.uuid4().hex[:24]}"


def _tool_input(arguments: Any) -> dict[str, Any]:
    if isinstance(arguments, dict):
        return arguments
    if not isinstance(arguments, str) or not arguments.strip():
        return {}
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError:
        return {"_raw_arguments": arguments}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


def chat_to_anthropic(
    result: dict[str, Any], *, model: str, message_id: str | None = None
) -> dict[str, Any]:
    choices = result.get("choices") or []
    choice = choices[0] if choices else {}
    message = choice.get("message") or {}
    blocks: list[dict[str, Any]] = []
    text = message.get("content")
    if isinstance(text, str) and text:
        blocks.append({"type": "text", "text": text})
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        blocks.append(
            {
                "type": "tool_use",
                "id": call.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
                "name": function.get("name") or "",
                "input": _tool_input(function.get("arguments")),
            }
        )
    if not blocks:
        blocks.append({"type": "text", "text": ""})

    usage = result.get("usage") or {}
    finish = choice.get("finish_reason") or "stop"
    return {
        "id": message_id or _message_id(),
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": blocks,
        "stop_reason": _STOP_REASONS.get(finish, "end_turn"),
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
        },
    }


def anthropic_error(exc: GatewayError) -> dict[str, Any]:
    if exc.status_code == 401:
        kind = "authentication_error"
    elif exc.status_code == 429:
        kind = "rate_limit_error"
    elif exc.status_code == 400:
        kind = "invalid_request_error"
    else:
        kind = "api_error"
    return {"type": "error", "error": {"type": kind, "message": exc.message}}


def sse_event(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def is_claude_alias(model: str) -> bool:
    """Claude Code hard-codes Claude model IDs; those are routed to the default."""

    name = (model or "").strip().lower()
    return name.startswith("claude") or name.split("-", 1)[0] in {"sonnet", "opus", "haiku"}


def adapt_model(
    request: ChatCompletionRequest, known_models: set[str], default_model: str
) -> ChatCompletionRequest:
    if not known_models or request.normalized_model in known_models:
        return request
    if is_claude_alias(request.model):
        return request.model_copy(update={"model": default_model})
    return request


def _estimate_output(text: str) -> int:
    return max(1, len(text) // 3) if text else 0


_PING = object()
_END = object()


async def _with_pings(source: AsyncIterator[str], interval: float = 10.0) -> AsyncIterator[Any]:
    """Decouple upstream reads from the response so idle periods emit pings.

    Cancelling ``__anext__`` on a timeout can close an async generator, so a
    pump task feeds a queue and the consumer can time out safely.
    """

    queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=64)

    async def pump() -> None:
        try:
            async for item in source:
                await queue.put(item)
        except Exception as exc:  # surfaced to the consumer and route
            await queue.put(exc)
        finally:
            await queue.put(_END)

    task = asyncio.create_task(pump())
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=interval)
            except asyncio.TimeoutError:
                yield _PING
                continue
            if item is _END:
                break
            if isinstance(item, Exception):
                raise item
            yield item
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def anthropic_stream(
    source: AsyncIterator[str],
    *,
    model: str,
    input_tokens: int,
    message_id: str | None = None,
) -> AsyncIterator[str]:
    """Translate gateway OpenAI SSE chunks into Anthropic Messages SSE events."""

    mid = message_id or _message_id()
    yield sse_event(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": mid,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": input_tokens, "output_tokens": 0},
            },
        },
    )

    index = 0
    text_open = False
    output_text: list[str] = []
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None
    emitted_any = False

    def close_text() -> str | None:
        nonlocal text_open
        if not text_open:
            return None
        text_open = False
        return sse_event("content_block_stop", {"type": "content_block_stop", "index": index})

    async for raw in _with_pings(source):
        if raw is _PING:
            yield sse_event("ping", {"type": "ping"})
            continue
        if not isinstance(raw, str):
            continue
        for line in raw.splitlines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            if not isinstance(chunk, dict):
                continue
            if chunk.get("usage"):
                usage = chunk["usage"]
            choices = chunk.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            delta = choice.get("delta") or {}
            text = delta.get("content")
            if isinstance(text, str) and text:
                if not text_open:
                    yield sse_event(
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": index,
                            "content_block": {"type": "text", "text": ""},
                        },
                    )
                    text_open = True
                output_text.append(text)
                emitted_any = True
                yield sse_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": "text_delta", "text": text},
                    },
                )
            calls = delta.get("tool_calls")
            if isinstance(calls, list) and calls:
                closed = close_text()
                if closed:
                    yield closed
                    index += 1
                for call in sorted(calls, key=lambda item: item.get("index", 0)):
                    function = call.get("function") or {}
                    arguments = function.get("arguments") or "{}"
                    yield sse_event(
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": index,
                            "content_block": {
                                "type": "tool_use",
                                "id": call.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
                                "name": function.get("name") or "",
                                "input": {},
                            },
                        },
                    )
                    yield sse_event(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": index,
                            "delta": {
                                "type": "input_json_delta",
                                "partial_json": arguments
                                if isinstance(arguments, str)
                                else json.dumps(arguments, ensure_ascii=False),
                            },
                        },
                    )
                    yield sse_event(
                        "content_block_stop",
                        {"type": "content_block_stop", "index": index},
                    )
                    index += 1
                    emitted_any = True
            if choice.get("finish_reason"):
                finish_reason = str(choice["finish_reason"])

    closed = close_text()
    if closed:
        yield closed
    if not emitted_any:
        yield sse_event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": index,
                "content_block": {"type": "text", "text": ""},
            },
        )
        yield sse_event("content_block_stop", {"type": "content_block_stop", "index": index})

    output_tokens = int((usage or {}).get("completion_tokens") or 0)
    if not output_tokens:
        output_tokens = _estimate_output("".join(output_text))
    yield sse_event(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": _STOP_REASONS.get(finish_reason or "stop", "end_turn"),
                "stop_sequence": None,
            },
            "usage": {"output_tokens": output_tokens},
        },
    )
    yield sse_event("message_stop", {"type": "message_stop"})


def estimate_anthropic_tokens(payload: dict[str, Any], default_model: str) -> int:
    from .request_contract import estimate_request_tokens

    return estimate_request_tokens(anthropic_to_chat(payload, default_model))
