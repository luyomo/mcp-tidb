"""Read-only natural-language admin assistant.

Runs an OpenAI-compatible tool-calling loop over a small, **read-only**
allowlist of :class:`~app.service.AdminService` methods. The assistant can
inspect the caller's connections, credentials and unlock state, but can never
mutate anything -- credential writes need the client-side ``K_user`` and stay in
the typed forms.

This module speaks plain ``/chat/completions`` over ``urllib`` (no SDK
dependency), so any OpenAI-compatible endpoint works via ``chat_base_url``.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any, Callable

from .config import Settings
from .schemas import ChatMessage
from .service import (
    AdminService,
    ConnectionTestError,
    ForbiddenError,
    NotFoundError,
)

log = logging.getLogger("mcp_admin.chat")

#: Maximum model <-> tool round-trips before giving up (guards against loops).
MAX_TOOL_ROUNDS = 6
#: Timeout for a single model call, in seconds.
CHAT_TIMEOUT = 60.0

SYSTEM_PROMPT = """You are the read-only assistant for the MCP Admin console.

You help the signed-in operator understand their database connection profiles,
credentials and unlock state. You have tools that read this data; every tool is
already scoped to the current operator, so you never need an owner id.

Rules:
- You are READ-ONLY. Never claim to create, edit, delete, unlock or lock
  anything: you have no such tools. If asked to, explain that those actions must
  be done from the console forms (credential writes need the master passphrase).
- Prefer calling a tool before answering questions about connections or keys.
- Be concise. Summarise lists as short bullets, and mention ids the operator can
  act on.
- If a tool returns an error, relay it plainly instead of inventing data.
"""

#: OpenAI function-calling schemas for the read-only allowlist.
TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_connections",
            "description": "List the operator's database connection profiles.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_connection",
            "description": "Get one connection profile by its id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "db_id": {
                        "type": "integer",
                        "description": "Connection profile id from list_connections",
                    }
                },
                "required": ["db_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_users",
            "description": "List the credentials (database users) of a connection profile.",
            "parameters": {
                "type": "object",
                "properties": {
                    "db_id": {"type": "integer", "description": "Connection profile id"}
                },
                "required": ["db_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_keys",
            "description": (
                "List all credentials the operator owns, with their connection "
                "profile and whether each is currently unlocked on the MCP server."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "unlock_status",
            "description": "Report which credentials are unlocked on the MCP server.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "test_connection",
            "description": (
                "Test connectivity with explicit credentials without saving "
                "anything. Only use this if the operator provides a password."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "endpoint": {"type": "string"},
                    "port": {"type": "integer"},
                    "user_name": {"type": "string"},
                    "password": {"type": "string"},
                    "db_name": {"type": "string"},
                },
                "required": [
                    "endpoint",
                    "port",
                    "user_name",
                    "password",
                    "db_name",
                ],
            },
        },
    },
]


class ChatError(Exception):
    """The assistant could not complete the request (configuration/upstream)."""


def _to_openai_messages(messages: list[ChatMessage]) -> list[dict[str, str]]:
    """Map chat messages (``user`` / ``assistant``, or ``ai``) to OpenAI ``chat`` roles."""
    converted: list[dict[str, str]] = []
    for message in messages:
        role = (message.role or "user").lower()
        if role in ("ai", "assistant"):
            role = "assistant"
        elif role not in ("user", "system"):
            role = "user"
        text = message.text or ""
        if role == "assistant" and not text:
            continue
        converted.append({"role": role, "content": text})
    return converted


def _execute_tool(
    name: str,
    args: dict[str, Any],
    *,
    service: AdminService,
    sub: str,
    unlock_status: Callable[[], dict[str, Any]],
) -> Any:
    """Run one read-only tool against the service. Raises on bad input."""
    if name == "list_connections":
        return service.list_connections(sub)
    if name == "get_connection":
        return service.get_connection(sub, int(args["db_id"]))
    if name == "list_users":
        return service.list_users(sub, int(args["db_id"]))
    if name == "list_keys":
        return service.list_keys(sub)
    if name == "unlock_status":
        return unlock_status()
    if name == "test_connection":
        version = service.test_connection(
            endpoint=str(args["endpoint"]),
            port=int(args["port"]),
            user_name=str(args["user_name"]),
            password=str(args["password"]),
            db_name=str(args["db_name"]),
        )
        return {"ok": True, "server_version": version}
    raise ValueError(f"Unknown tool: {name}")


def _chat_completion(
    settings: Settings, messages: list[dict[str, Any]]
) -> dict[str, Any]:
    """Call the OpenAI-compatible ``/chat/completions`` endpoint once."""
    url = settings.chat_base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": settings.chat_model,
        "messages": messages,
        "tools": TOOL_SCHEMAS,
        "tool_choice": "auto",
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {settings.chat_api_key}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=CHAT_TIMEOUT) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(body).get("error", {}).get("message", body)
        except ValueError:
            detail = body
        raise ChatError(f"Model request failed ({exc.code}): {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ChatError(f"Could not reach the model endpoint: {exc}") from exc


def run_chat(
    *,
    settings: Settings,
    service: AdminService,
    sub: str,
    messages: list[ChatMessage],
    unlock_status: Callable[[], dict[str, Any]],
) -> str:
    """Run the read-only tool-calling loop and return the assistant's reply."""
    if not settings.chat_enabled:
        raise ChatError("Chat is not configured")

    conversation: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        *_to_openai_messages(messages),
    ]

    for _ in range(MAX_TOOL_ROUNDS):
        data = _chat_completion(settings, conversation)
        choices = data.get("choices") or []
        if not choices:
            raise ChatError("Model returned no choices")
        message = choices[0].get("message") or {}
        tool_calls = message.get("tool_calls")

        if not tool_calls:
            return (message.get("content") or "").strip() or "No response."

        conversation.append(message)
        for call in tool_calls:
            function = call.get("function") or {}
            name = function.get("name", "")
            try:
                args = json.loads(function.get("arguments") or "{}")
            except ValueError:
                args = {}
            try:
                result = _execute_tool(
                    name, args, service=service, sub=sub, unlock_status=unlock_status
                )
                content = json.dumps(result, default=str)
            except NotFoundError as exc:
                content = json.dumps({"error": str(exc)})
            except ForbiddenError as exc:
                content = json.dumps({"error": str(exc)})
            except ConnectionTestError as exc:
                content = json.dumps({"error": str(exc)})
            except (KeyError, ValueError, TypeError) as exc:
                content = json.dumps({"error": f"Invalid arguments: {exc}"})
            except Exception as exc:  # noqa: BLE001 - surface, never crash the loop
                log.exception("chat tool %s failed", name)
                content = json.dumps({"error": f"{type(exc).__name__}: {exc}"})
            conversation.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id", ""),
                    "content": content,
                }
            )

    return "Sorry, I could not complete that request."
