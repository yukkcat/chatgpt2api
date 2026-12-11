"""Declared tool capabilities for the OpenAI-compatible surface.

The compatibility backend only executes web search tools. Every other tool
definition in a request (``function`` tools, ``code_interpreter``, ...) is
silently ignored, which makes agent-style clients believe they hold tools they
never get called for. This module keeps the pure classification helpers that
let the API *declare* that gap instead of hiding it:

* ``web_search_tool`` re-exports the predicates used to gate search requests;
* ``openai_v1_chat_complete`` attaches ``warnings`` to text responses;
* ``openai_v1_models`` advertises ``supported_tools`` per model.

Keep this module dependency free so it can be imported from anywhere.
"""

from __future__ import annotations

from typing import Any, Iterable

WEB_SEARCH_TOOL_TYPES = frozenset({"web_search", "web_search_preview", "web_search_preview_2025_03_11"})
TOOLS_DROPPED_CODE = "tools_dropped"


def tool_type(tool: object) -> str:
    return str(tool.get("type") or "").strip() if isinstance(tool, dict) else ""


def tool_label(tool: object) -> str:
    """Human readable label: ``type`` alone, or ``type:name`` when a name exists."""

    kind = tool_type(tool)
    name = ""
    if isinstance(tool, dict):
        function = tool.get("function")
        if isinstance(function, dict):
            name = str(function.get("name") or "").strip()
        name = name or str(tool.get("name") or "").strip()
    if kind and name:
        return f"{kind}:{name}"
    return kind or name


def iter_tools(body: dict[str, Any]) -> Iterable[dict[str, Any]]:
    tools = body.get("tools")
    if not isinstance(tools, list):
        return ()
    return [tool for tool in tools if isinstance(tool, dict)]


def unsupported_tool_labels(
    body: dict[str, Any],
    allowed_types: Iterable[str] = WEB_SEARCH_TOOL_TYPES,
) -> list[str]:
    """Labels of requested tools the backend will not execute, in request order."""

    allowed = set(allowed_types)
    labels: list[str] = []
    for tool in iter_tools(body):
        if tool_type(tool) in allowed:
            continue
        label = tool_label(tool) or "unknown"
        if label not in labels:
            labels.append(label)
    return labels


def has_unsupported_tools(body: dict[str, Any], allowed_types: Iterable[str]) -> bool:
    return bool(unsupported_tool_labels(body, allowed_types))


def tools_dropped_warning(
    body: dict[str, Any],
    allowed_types: Iterable[str] = WEB_SEARCH_TOOL_TYPES,
) -> dict[str, Any] | None:
    """Extra response field describing ignored tools, or ``None`` when nothing dropped."""

    dropped = unsupported_tool_labels(body, allowed_types)
    if not dropped:
        return None
    supported = sorted(set(allowed_types))
    return {
        "code": TOOLS_DROPPED_CODE,
        "message": (
            "This backend only executes web search tools "
            f"({', '.join(supported)}); the following requested tools were not run: "
            f"{', '.join(dropped)}."
        ),
        "unsupported_tools": dropped,
        "supported_tools": supported,
    }
