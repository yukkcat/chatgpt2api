"""Stored ChatGPT conversations behind the OpenAI-compatible text interface.

Text requests normally run as temporary upstream conversations: every request
resends the full message history and nothing is kept in the Upstream Account.
A caller may opt in to a stored conversation instead. The conversation is
saved in one Upstream Account's history, later turns send only the new
messages, and the caller can read the conversation back, including replies
whose stream was interrupted and files attached to earlier turns.

A conversation handle names the Upstream Account and the upstream
conversation. It is signed for the User Key identity that created it, so
another identity cannot continue or read it.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from services.account_service import RefreshCredentialsChangedError, TerminalRefreshTokenError, account_service
from services.config import config
from services.image_failure import is_reply_message
from services.image_storage_service import image_media_type
from services.openai_backend_api import OpenAIBackendAPI
from utils.diagnostics import diagnostic_excerpt
from utils.helper import UpstreamHTTPError
from utils.log import logger

HANDLE_PREFIX = "conv_"
UPSTREAM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
FILE_ID_RE = re.compile(r"^file[-_][A-Za-z0-9_-]{8,128}$")
USER_CONTENT_TYPES = {"text", "multimodal_text"}


def conversation_owner(identity: dict[str, object]) -> str:
    """The identity a conversation handle is signed for."""
    return str(identity.get("id") or "")


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail={"error": "conversation not found", "code": "conversation_not_found"})


def _bad_request(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"error": message, "code": "invalid_conversation"})


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _signature(owner: str, payload: str) -> str:
    key = hashlib.sha256(("conversation-handle\n" + config.auth_key).encode("utf-8")).digest()
    digest = hmac.new(key, (owner + "\n" + payload).encode("utf-8"), hashlib.sha256).digest()
    return _b64(digest)


def encode_handle(owner: str, account_id: str, conversation_id: str) -> str:
    payload = _b64(json.dumps({"a": account_id, "c": conversation_id}, separators=(",", ":")).encode("utf-8"))
    return f"{HANDLE_PREFIX}{payload}.{_signature(owner, payload)}"


def decode_handle(owner: str, handle: str) -> tuple[str, str]:
    """Return ``(account_id, conversation_id)`` or raise 404 for an unknown handle."""
    text = str(handle or "").strip()
    if not owner or not text.startswith(HANDLE_PREFIX) or len(text) > 512:
        raise _not_found()
    payload, _, signature = text[len(HANDLE_PREFIX):].partition(".")
    if not payload or not hmac.compare_digest(signature, _signature(owner, payload)):
        raise _not_found()
    try:
        data = json.loads(_unb64(payload))
    except (ValueError, binascii.Error):
        raise _not_found() from None
    account_id = str(data.get("a") or "") if isinstance(data, dict) else ""
    conversation_id = str(data.get("c") or "") if isinstance(data, dict) else ""
    if not UPSTREAM_ID_RE.match(account_id) or not UPSTREAM_ID_RE.match(conversation_id):
        raise _not_found()
    return account_id, conversation_id


def account_backend(account_id: str) -> OpenAIBackendAPI:
    """Open the Upstream Account that holds a stored conversation."""
    account = account_service.get_account_by_id(account_id)
    if not account or not account_service._is_account_selectable(account, allow_limited=True, allow_image_pending=True):
        raise HTTPException(
            status_code=409,
            detail={
                "error": "the upstream account holding this conversation is unavailable",
                "code": "conversation_account_unavailable",
            },
        )
    try:
        token = account_service.ensure_access_token(str(account.get("access_token") or ""), event="stored_conversation")
    except (TerminalRefreshTokenError, RefreshCredentialsChangedError) as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "the upstream account holding this conversation is unavailable",
                "code": "conversation_account_unavailable",
            },
        ) from exc
    backend = OpenAIBackendAPI(access_token=token)
    setattr(backend, "account_email", str(account.get("email") or "").strip())
    return backend


def _read_upstream(backend: OpenAIBackendAPI, conversation_id: str) -> dict[str, Any]:
    try:
        return backend._get_conversation(conversation_id)
    except UpstreamHTTPError as exc:
        if exc.status_code == 404:
            raise _not_found() from exc
        raise


@dataclass
class StoredConversation:
    """One text request that runs in a stored upstream conversation.

    ``conversation_id`` is empty for a new conversation and is filled from
    the stream. ``message_id`` and ``title`` are the result of this turn.
    """

    owner: str
    account_id: str = ""
    conversation_id: str = ""
    parent_message_id: str = ""
    message_id: str = ""
    title: str = ""
    continuing: bool = False

    @property
    def handle(self) -> str:
        if not self.account_id or not self.conversation_id:
            return ""
        return encode_handle(self.owner, self.account_id, self.conversation_id)

    def backend(self) -> OpenAIBackendAPI | None:
        """The pinned backend for a continued conversation, else None (normal selection)."""
        return account_backend(self.account_id) if self.continuing else None

    def start(self, backend: OpenAIBackendAPI) -> None:
        """Bind this attempt to the backend's account and resolve where to continue."""
        if not self.continuing:
            account = account_service.get_account(str(getattr(backend, "access_token", "") or "")) or {}
            self.account_id = str(account.get("management_id") or "")
            self.conversation_id = ""
            self.title = ""
            return
        if not self.parent_message_id:
            self.parent_message_id = str(_read_upstream(backend, self.conversation_id).get("current_node") or "")
            if not self.parent_message_id:
                raise _not_found()

    def observe(self, event: dict[str, Any]) -> None:
        if not self.conversation_id:
            self.conversation_id = str(event.get("conversation_id") or "")
        raw = event.get("raw")
        if isinstance(raw, dict) and raw.get("type") == "title_generation" and raw.get("title"):
            self.title = str(raw.get("title"))

    def finish(self, backend: OpenAIBackendAPI, reply_message_id: str) -> None:
        if not self.conversation_id:
            raise RuntimeError("upstream did not return a conversation id")
        self.message_id = reply_message_id
        if self.message_id:
            return
        # The stream ended without a terminal reply message; the reply text is
        # already delivered, so a failed read only leaves message_id empty and
        # the next turn continues from the conversation's current node.
        try:
            document = backend._get_conversation(self.conversation_id)
        except Exception as exc:
            logger.warning({
                "event": "stored_conversation_read_failed",
                "error": diagnostic_excerpt(exc, 300),
            })
            return
        self.message_id = str(document.get("current_node") or "")
        self.title = self.title or str(document.get("title") or "")

    def projection(self) -> dict[str, Any]:
        result: dict[str, Any] = {"id": self.handle, "chatgpt_conversation_id": self.conversation_id}
        if self.message_id:
            result["message_id"] = self.message_id
        if self.title:
            result["title"] = self.title
        return result


def stored_conversation_from_body(body: dict[str, Any]) -> StoredConversation | None:
    """Parse the optional ``conversation`` request field of a text request."""
    value = body.get("conversation")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _bad_request("conversation must be an object")
    owner = str(body.get("_conversation_owner") or "")
    handle = str(value.get("id") or "").strip()
    parent = str(value.get("parent_message_id") or "").strip()
    if not handle:
        if value.get("store") is not True:
            raise _bad_request("conversation requires store: true or an id")
        if parent:
            raise _bad_request("parent_message_id requires a conversation id")
        return StoredConversation(owner=owner)
    if parent and not UPSTREAM_ID_RE.match(parent):
        raise _bad_request("invalid parent_message_id")
    account_id, conversation_id = decode_handle(owner, handle)
    return StoredConversation(
        owner=owner,
        account_id=account_id,
        conversation_id=conversation_id,
        parent_message_id=parent,
        continuing=True,
    )


def _message_text(message: dict[str, Any]) -> str:
    parts = (message.get("content") or {}).get("parts") or []
    return "".join(part for part in parts if isinstance(part, str))


def _message_time(message: dict[str, Any]) -> float:
    try:
        return float(message.get("create_time") or 0)
    except (TypeError, ValueError):
        return 0.0


def _create_time(mapping: dict[str, Any], node_id: str) -> float:
    return _message_time((mapping.get(node_id) or {}).get("message") or {})


def _current_branch(mapping: dict[str, Any], current_node: str) -> list[dict[str, Any]]:
    """Messages from the root to ``current_node``, followed by any newer reply in progress."""
    path: list[str] = []
    seen: set[str] = set()
    node = current_node
    while node and node in mapping and node not in seen:
        seen.add(node)
        path.append(node)
        node = str((mapping.get(node) or {}).get("parent") or "")
    path.reverse()
    node = current_node
    while node in mapping:
        children = [child for child in (mapping[node].get("children") or []) if child in mapping and child not in seen]
        if not children:
            break
        node = max(children, key=lambda child: _create_time(mapping, child))
        seen.add(node)
        path.append(node)
    return [(mapping[node].get("message") or {}) for node in path]


def _attachments(message: dict[str, Any]) -> list[dict[str, Any]]:
    items = []
    for item in (message.get("metadata") or {}).get("attachments") or []:
        if not isinstance(item, dict) or not FILE_ID_RE.match(str(item.get("id") or "")):
            continue
        attachment = {"id": str(item["id"]), "name": str(item.get("name") or "")}
        for source, target in (("mime_type", "mime_type"), ("mimeType", "mime_type"), ("size", "size"), ("width", "width"), ("height", "height")):
            if item.get(source) not in (None, ""):
                attachment[target] = item[source]
        items.append(attachment)
    return items


def conversation_messages(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Project the current branch into user messages and one assistant reply per turn."""
    mapping = document.get("mapping") if isinstance(document.get("mapping"), dict) else {}
    messages: list[dict[str, Any]] = []
    for message in _current_branch(mapping, str(document.get("current_node") or "")):
        role = str((message.get("author") or {}).get("role") or "").strip().lower()
        content_type = str((message.get("content") or {}).get("content_type") or "").strip().lower()
        metadata = message.get("metadata") or {}
        if role == "user":
            if content_type not in USER_CONTENT_TYPES or metadata.get("is_visually_hidden_from_conversation"):
                continue
            item = {
                "id": str(message.get("id") or ""),
                "role": "user",
                "content": _message_text(message),
                "created_at": int(_message_time(message)),
            }
            if attachments := _attachments(message):
                item["attachments"] = attachments
            messages.append(item)
            continue
        if not is_reply_message(role, content_type, str(message.get("recipient") or "")):
            continue
        text = _message_text(message)
        reply = messages[-1] if messages and messages[-1]["role"] == "assistant" else None
        if reply is None:
            reply = {"id": "", "role": "assistant", "content": "", "created_at": int(_message_time(message))}
            messages.append(reply)
        elif text and reply["content"]:
            text = "\n\n" + text
        reply["id"] = str(message.get("id") or "")
        reply["content"] += text
        reply["status"] = str(message.get("status") or "")
        reply["end_turn"] = message.get("end_turn") is True
    return messages


def read_conversation(owner: str, handle: str) -> dict[str, Any]:
    account_id, conversation_id = decode_handle(owner, handle)
    with account_backend(account_id) as backend:
        document = _read_upstream(backend, conversation_id)
    return {
        "id": handle,
        "object": "conversation",
        "created_at": int(float(document.get("create_time") or 0)),
        "title": str(document.get("title") or ""),
        "chatgpt_conversation_id": conversation_id,
        "current_message_id": str(document.get("current_node") or ""),
        "messages": conversation_messages(document),
    }


def read_conversation_file(owner: str, handle: str, file_id: str) -> tuple[bytes, str]:
    """Return the bytes and media type of a file attached to the conversation."""
    account_id, conversation_id = decode_handle(owner, handle)
    if not FILE_ID_RE.match(str(file_id or "")):
        raise HTTPException(status_code=404, detail={"error": "file not found", "code": "file_not_found"})
    with account_backend(account_id) as backend:
        document = _read_upstream(backend, conversation_id)
        mapping = document.get("mapping") if isinstance(document.get("mapping"), dict) else {}
        attached = {
            attachment["id"]
            for node in mapping.values()
            for attachment in _attachments((node or {}).get("message") or {})
        }
        data = backend.download_conversation_file(conversation_id, file_id) if file_id in attached else None
    if not data:
        raise HTTPException(status_code=404, detail={"error": "file not found", "code": "file_not_found"})
    return data, image_media_type(payload=data) or "application/octet-stream"
