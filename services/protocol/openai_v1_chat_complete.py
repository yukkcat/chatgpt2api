from __future__ import annotations

import json
import time
import uuid
from typing import Any, Iterable, Iterator

from fastapi import HTTPException

from services.protocol.chat_completion_cache import cache_key, chat_completion_cache, normalize_text_messages
from services.protocol.conversation import (
    ConversationRequest,
    MISSING_IMAGE_OPTION,
    ImageOutput,
    collect_image_outputs,
    collect_text,
    count_message_image_tokens,
    count_message_text_tokens,
    count_text_tokens,
    encode_images,
    normalize_messages,
    stream_image_outputs_with_pool,
    stream_text_deltas,
    text_backend,
    validate_image_output_request,
)
from services.protocol.reasoning import thinking_effort_from_body
from services.protocol.tool_prompt import (
    build_tool_prompt,
    parse_tool_calls,
    streamable_text,
    strip_tool_markup,
    tool_call_markup,
    tool_meta,
)
from services.protocol.web_search_tool import (
    WEB_SEARCH_TOOL_TYPES,
    has_unsupported_tools,
    is_web_search_chat_request,
    message_text,
    run_web_search,
    search_query_from_messages,
    text_with_url_citations,
)
from utils.helper import build_chat_image_markdown_content, extract_chat_image, extract_chat_prompt, is_image_chat_request, parse_image_count
from utils.image_tokens import (
    chat_usage_from_image_usage,
    count_image_inputs_tokens,
    count_image_output_items_tokens,
    image_usage,
    image_output_metadata,
)

TOOL_UNAVAILABLE_SYSTEM_MESSAGE = (
    "This compatibility backend cannot execute local tools, shell commands, non-search tools, "
    "or file operations. Do not claim to have run tools or inspected external resources. "
    "If a user asks you to use a tool, say that tool execution is unavailable through this backend."
)

FUNCTION_TOOL_TYPE = "function"
SYSTEM_ROLES = {"system", "developer"}
TOOL_RESULT_TEMPLATE = "Tool result ({tool_call_id}):\n{content}"


def completion_chunk(model: str, delta: dict[str, Any], finish_reason: str | None = None, completion_id: str = "", created: int | None = None) -> dict[str, Any]:
    return {
        "id": completion_id or f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion.chunk",
        "created": created or int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }


def completion_response(
    model: str,
    content: str,
    created: int | None = None,
    messages: list[dict[str, Any]] | None = None,
    annotations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    prompt_text_tokens = count_message_text_tokens(messages, model) if messages else 0
    prompt_image_tokens = count_message_image_tokens(messages, model) if messages else 0
    prompt_tokens = prompt_text_tokens + prompt_image_tokens
    completion_tokens = count_text_tokens(content, model) if messages else 0
    message = {"role": "assistant", "content": content}
    if annotations:
        message["annotations"] = annotations
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": created or int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": "stop",
        }],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "prompt_tokens_details": {
                "text_tokens": prompt_text_tokens,
                "image_tokens": prompt_image_tokens,
                "cached_tokens": 0,
            },
            "completion_tokens_details": {
                "text_tokens": completion_tokens,
                "image_tokens": 0,
                "reasoning_tokens": 0,
            },
        },
    }


def _with_log_metadata(
    payload: dict[str, Any],
    account_email: str = "",
    conversation_id: str = "",
    image_urls: Iterable[str] | None = None,
    image_attempts: Iterable[dict[str, Any]] | None = None,
    image_data: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if account_email:
        payload["_account_email"] = account_email
    if conversation_id:
        payload["_conversation_id"] = conversation_id
    urls = [str(url).strip() for url in image_urls or [] if str(url).strip()]
    if urls:
        payload["_image_urls"] = list(dict.fromkeys(urls))
    attempts = [dict(item) for item in image_attempts or [] if isinstance(item, dict)]
    if attempts:
        payload["_image_attempts"] = attempts
    if image_data:
        payload["_image_metadata"] = image_output_metadata(image_data)
    return payload


def _backend_account_email(backend: object) -> str:
    return str(getattr(backend, "account_email", "") or "").strip()


def stream_text_chat_completion(
    backend,
    messages: list[dict[str, Any]],
    model: str,
    thinking_effort: str = "",
) -> Iterator[dict[str, Any]]:
    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    sent_role = False
    request = ConversationRequest(model=model, messages=messages, thinking_effort=thinking_effort)
    for delta_text in stream_text_deltas(backend, request):
        if not sent_role:
            sent_role = True
            yield _with_log_metadata(
                completion_chunk(model, {"role": "assistant", "content": delta_text}, None, completion_id, created),
                _backend_account_email(backend),
            )
        else:
            yield _with_log_metadata(
                completion_chunk(model, {"content": delta_text}, None, completion_id, created),
                _backend_account_email(backend),
            )
    if not sent_role:
        yield _with_log_metadata(
            completion_chunk(model, {"role": "assistant", "content": ""}, None, completion_id, created),
            _backend_account_email(backend),
        )
    yield _with_log_metadata(completion_chunk(model, {}, "stop", completion_id, created), _backend_account_email(backend))


def collect_chat_content(chunks: Iterable[dict[str, Any]]) -> str:
    parts: list[str] = []
    for chunk in chunks:
        choices = chunk.get("choices")
        first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        delta = first.get("delta") if isinstance(first.get("delta"), dict) else {}
        content = str(delta.get("content") or "")
        if content:
            parts.append(content)
    return "".join(parts)


def chat_messages_from_body(body: dict[str, Any]) -> list[dict[str, Any]]:
    messages = body.get("messages")
    if isinstance(messages, list) and messages:
        return [message for message in messages if isinstance(message, dict)]
    prompt = str(body.get("prompt") or "").strip()
    if prompt:
        return [{"role": "user", "content": prompt}]
    raise HTTPException(status_code=400, detail={"error": "messages or prompt is required"})


def chat_image_args(body: dict[str, Any]) -> tuple[str, str, int, list[tuple[bytes, str, str]], str | None, object, object, object]:
    model = str(body.get("model") or "gpt-image-2").strip() or "gpt-image-2"
    prompt = extract_chat_prompt(body)
    if not prompt:
        raise HTTPException(status_code=400, detail={"error": "prompt is required"})
    images = [
        (data, f"image_{idx}.png", mime)
        for idx, (data, mime) in enumerate(extract_chat_image(body), start=1)
    ]
    base_url = str(body.get("base_url") or "").strip() or None
    output_format = body.get("output_format")
    frame_count = body.get("frame_count", MISSING_IMAGE_OPTION)
    frame_duration_ms = body.get("frame_duration_ms", MISSING_IMAGE_OPTION)
    validate_image_output_request(
        model,
        output_format,
        stream=bool(body.get("stream")),
        has_references=bool(images),
    )
    return model, prompt, parse_image_count(body.get("n")), images, base_url, output_format, frame_count, frame_duration_ms


def function_tools(body: dict[str, Any]) -> list[dict[str, Any]]:
    """OpenAI `type: function` tools, which the web backend can only emulate in the prompt."""
    tools = body.get("tools")
    if not isinstance(tools, list):
        return []
    return [
        tool for tool in tools
        if isinstance(tool, dict)
        and str(tool.get("type") or FUNCTION_TOOL_TYPE).strip() == FUNCTION_TOOL_TYPE
        and tool_meta(tool)[0]
    ]


def tool_call_arguments(call: dict[str, Any]) -> str:
    function = call.get("function") if isinstance(call.get("function"), dict) else {}
    arguments = function.get("arguments", call.get("arguments"))
    if isinstance(arguments, str):
        return arguments
    return json.dumps(arguments or {}, ensure_ascii=False)


def tool_history_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Render tool calls and tool results as prompt text, since the backend cannot execute them."""
    output: list[dict[str, Any]] = []
    for message in messages:
        role = str(message.get("role") or "").strip().lower()
        if role == "tool":
            output.append({
                "role": "user",
                "content": TOOL_RESULT_TEMPLATE.format(
                    tool_call_id=str(message.get("tool_call_id") or "").strip(),
                    content=message_text(message.get("content")),
                ),
            })
            continue
        calls = message.get("tool_calls")
        if role == "assistant" and isinstance(calls, list) and calls:
            blocks = [
                tool_call_markup(tool_meta(call)[0], tool_call_arguments(call))
                for call in calls
                if isinstance(call, dict) and tool_meta(call)[0]
            ]
            text = message_text(message.get("content"))
            content = "\n\n".join(part for part in (text, *blocks) if part)
            output.append({"role": "assistant", "content": content})
            continue
        output.append({key: value for key, value in message.items() if key != "tool_calls"})
    return output


def with_adapter_system_message(messages: list[dict[str, Any]], content: str) -> list[dict[str, Any]]:
    """Insert an adapter system message after the caller's own system prompt, never before it."""
    if not content:
        return messages
    index = 0
    while index < len(messages) and str(messages[index].get("role") or "").strip().lower() in SYSTEM_ROLES:
        index += 1
    return [*messages[:index], {"role": "system", "content": content}, *messages[index:]]


def text_chat_parts(body: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    model = str(body.get("model") or "auto").strip() or "auto"
    raw_messages = chat_messages_from_body(body)
    tools = function_tools(body)
    if tools:
        raw_messages = tool_history_messages(raw_messages)
    messages = normalize_text_messages(normalize_messages(raw_messages))
    tool_prompt = build_tool_prompt(tools)
    if tool_prompt:
        messages = with_adapter_system_message(messages, tool_prompt)
    elif has_unsupported_tools(body, WEB_SEARCH_TOOL_TYPES | {FUNCTION_TOOL_TYPE}):
        messages = with_adapter_system_message(messages, TOOL_UNAVAILABLE_SYSTEM_MESSAGE)
    return model, messages


def chat_completion_annotations(annotations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    output = []
    for item in annotations:
        if item.get("type") != "url_citation":
            continue
        output.append({
            "type": "url_citation",
            "url_citation": {
                "start_index": item.get("start_index", 0),
                "end_index": item.get("end_index", 0),
                "url": item.get("url", ""),
                "title": item.get("title", ""),
            },
        })
    return output


def web_search_chat_response(messages: list[dict[str, Any]], model: str) -> dict[str, Any]:
    query = search_query_from_messages(messages)
    if not query:
        raise HTTPException(status_code=400, detail={"error": "messages or prompt is required for web search"})
    text, annotations = text_with_url_citations(run_web_search(query))
    return completion_response(
        model,
        text,
        messages=messages,
        annotations=chat_completion_annotations(annotations),
    )


def stream_web_search_chat_completion(messages: list[dict[str, Any]], model: str) -> Iterator[dict[str, Any]]:
    query = search_query_from_messages(messages)
    if not query:
        raise HTTPException(status_code=400, detail={"error": "messages or prompt is required for web search"})
    text, _annotations = text_with_url_citations(run_web_search(query))
    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    yield completion_chunk(model, {"role": "assistant", "content": text}, None, completion_id, created)
    yield completion_chunk(model, {}, "stop", completion_id, created)


def image_result_content(result: dict[str, Any]) -> str:
    data = result.get("data")
    if isinstance(data, list) and data:
        return build_chat_image_markdown_content(result)
    return str(result.get("message") or "Image generation completed.")


def image_chat_response(body: dict[str, Any]) -> dict[str, Any]:
    model, prompt, n, images, base_url, output_format, frame_count, frame_duration_ms = chat_image_args(body)
    result = collect_image_outputs(stream_image_outputs_with_pool(ConversationRequest(
        prompt=prompt,
        model=model,
        n=n,
        response_format="b64_json",
        output_format=output_format,
        frame_count=frame_count,
        frame_duration_ms=frame_duration_ms,
        images=encode_images(images) or None,
        base_url=base_url,
        message_as_error=True,
        call_id=str(body.get("_call_id") or ""),
        trace_image_perf=bool(body.get("_trace_image_perf")),
    )))
    response = completion_response(model, image_result_content(result), int(result.get("created") or 0) or None)
    usage = image_usage(
        input_text_tokens=count_text_tokens(prompt, model),
        input_image_tokens=count_image_inputs_tokens(images, model),
        output_tokens=count_image_output_items_tokens(result.get("data")),
    )
    response["usage"] = chat_usage_from_image_usage(usage)
    _with_log_metadata(
        response,
        str(result.get("_account_email") or ""),
        str(result.get("_conversation_id") or ""),
        result.get("_image_urls") if isinstance(result.get("_image_urls"), list) else None,
        result.get("_image_attempts") if isinstance(result.get("_image_attempts"), list) else None,
        result.get("data"),
    )
    return response


def image_chat_events(body: dict[str, Any]) -> Iterator[dict[str, Any]]:
    model, prompt, n, images, base_url, output_format, frame_count, frame_duration_ms = chat_image_args(body)
    image_outputs = stream_image_outputs_with_pool(ConversationRequest(
        prompt=prompt,
        model=model,
        n=n,
        response_format="b64_json",
        output_format=output_format,
        frame_count=frame_count,
        frame_duration_ms=frame_duration_ms,
        images=encode_images(images) or None,
        base_url=base_url,
        message_as_error=True,
        call_id=str(body.get("_call_id") or ""),
        trace_image_perf=bool(body.get("_trace_image_perf")),
    ))
    yield from stream_image_chat_completion(image_outputs, model)


def stream_image_chat_completion(image_outputs: Iterable[ImageOutput], model: str) -> Iterator[dict[str, Any]]:
    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    sent_role = False
    sent_text = ""
    for output in image_outputs:
        content = ""
        if output.kind == "progress":
            content = output.text
            sent_text += content
        elif output.kind == "result":
            content = build_chat_image_markdown_content({"data": output.data})
        elif output.kind == "message":
            content = output.text[len(sent_text):] if output.text.startswith(sent_text) else output.text
        if not content:
            continue
        if not sent_role:
            sent_role = True
            yield _with_log_metadata(
                completion_chunk(model, {"role": "assistant", "content": content}, None, completion_id, created),
                output.account_email,
                output.conversation_id,
                output.image_urls,
                output.image_attempts,
                output.data if output.kind == "result" else None,
            )
        else:
            yield _with_log_metadata(
                completion_chunk(model, {"content": content}, None, completion_id, created),
                output.account_email,
                output.conversation_id,
                output.image_urls,
                output.image_attempts,
                output.data if output.kind == "result" else None,
            )
    if not sent_role:
        yield completion_chunk(model, {"role": "assistant", "content": ""}, None, completion_id, created)
    yield completion_chunk(model, {}, "stop", completion_id, created)


def text_completion_response(
    model: str,
    messages: list[dict[str, Any]],
    thinking_effort: str,
    tools: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    backend = text_backend()
    text = collect_text(backend, ConversationRequest(model=model, messages=messages, thinking_effort=thinking_effort))
    if tools:
        response = tool_completion_response(model, text, messages)
    else:
        response = completion_response(model, text, None, messages)
    return _with_log_metadata(response, _backend_account_email(backend))


def tool_call_payloads(calls: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    return [
        {
            "id": f"call_{uuid.uuid4().hex[:24]}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
        }
        for name, arguments in calls
    ]


def tool_completion_response(model: str, text: str, messages: list[dict[str, Any]]) -> dict[str, Any]:
    calls = parse_tool_calls(text)
    if not calls:
        return completion_response(model, strip_tool_markup(text), None, messages)
    response = completion_response(model, text, None, messages)
    response["choices"][0]["message"] = {
        "role": "assistant",
        "content": strip_tool_markup(text) or None,
        "tool_calls": tool_call_payloads(calls),
    }
    response["choices"][0]["finish_reason"] = "tool_calls"
    return response


def stream_tool_chat_completion(
    backend,
    messages: list[dict[str, Any]],
    model: str,
    thinking_effort: str = "",
) -> Iterator[dict[str, Any]]:
    """Stream a completion that swallows prompt-level tool markup and emits OpenAI `tool_calls`."""
    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    account_email = _backend_account_email(backend)
    current_text = ""
    streamed_text = ""
    started = False

    def chunk(delta: dict[str, Any], finish_reason: str | None = None) -> dict[str, Any]:
        return _with_log_metadata(
            completion_chunk(model, delta, finish_reason, completion_id, created),
            account_email,
        )

    for raw_chunk in stream_text_chat_completion(backend, messages, model, thinking_effort):
        if not account_email:
            account_email = str(raw_chunk.get("_account_email") or "").strip()
        choices = raw_chunk.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
        text_delta = str(delta.get("content") or "")
        if text_delta:
            current_text += text_delta
            visible_text = streamable_text(current_text)
            if visible_text.startswith(streamed_text) and len(visible_text) > len(streamed_text):
                piece = visible_text[len(streamed_text):]
                streamed_text = visible_text
                if started:
                    yield chunk({"content": piece})
                else:
                    started = True
                    yield chunk({"role": "assistant", "content": piece})
        if not choice.get("finish_reason"):
            continue
        calls = parse_tool_calls(current_text)
        final_text = strip_tool_markup(current_text)
        if calls:
            if final_text.startswith(streamed_text) and len(final_text) > len(streamed_text):
                piece = final_text[len(streamed_text):]
                streamed_text = final_text
                if started:
                    yield chunk({"content": piece})
                else:
                    started = True
                    yield chunk({"role": "assistant", "content": piece})
            if not started:
                started = True
                yield chunk({"role": "assistant", "content": ""})
            tool_calls = tool_call_payloads(calls)
            for index, tool_call in enumerate(tool_calls):
                yield chunk({"tool_calls": [{**tool_call, "index": index}]})
            yield chunk({}, "tool_calls")
            return
        if not started:
            yield chunk({"role": "assistant", "content": final_text})
        elif final_text.startswith(streamed_text) and len(final_text) > len(streamed_text):
            yield chunk({"content": final_text[len(streamed_text):]})
        yield chunk({}, "stop")
        return
    yield chunk({}, "stop")


def handle(body: dict[str, Any]) -> dict[str, Any] | Iterator[dict[str, Any]]:
    if body.get("stream"):
        if is_image_chat_request(body):
            validate_image_output_request(
                str(body.get("model") or "gpt-image-2").strip() or "gpt-image-2",
                body.get("output_format"),
                stream=True,
            )
            return image_chat_events(body)
        model, messages = text_chat_parts(body)
        tools = function_tools(body)
        if is_web_search_chat_request(body) and not has_unsupported_tools(body, WEB_SEARCH_TOOL_TYPES):
            return stream_web_search_chat_completion(messages, model)
        thinking_effort = thinking_effort_from_body(body)
        key = cache_key(body, messages, stream=True)
        if tools:
            return chat_completion_cache.get_or_compute_stream(
                key,
                lambda: stream_tool_chat_completion(text_backend(), messages, model, thinking_effort),
            )
        return chat_completion_cache.get_or_compute_stream(
            key,
            lambda: stream_text_chat_completion(text_backend(), messages, model, thinking_effort),
        )
    if is_image_chat_request(body):
        return image_chat_response(body)
    model, messages = text_chat_parts(body)
    tools = function_tools(body)
    if is_web_search_chat_request(body) and not has_unsupported_tools(body, WEB_SEARCH_TOOL_TYPES):
        return web_search_chat_response(messages, model)
    thinking_effort = thinking_effort_from_body(body)
    key = cache_key(body, messages, stream=False)
    return chat_completion_cache.get_or_compute_response(
        key,
        lambda: text_completion_response(model, messages, thinking_effort, tools),
    )
