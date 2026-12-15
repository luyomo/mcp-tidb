"""Natural-language admin assistant, spoken over the AG-UI protocol.

Runs an OpenAI-compatible tool-calling loop over a small, **read-only**
allowlist of :class:`~app.service.AdminService` methods. The assistant can
inspect the caller's connections, credentials and unlock state, but can never
mutate anything -- credential writes need the client-side ``K_user`` and stay in
the typed forms.

The loop streams AG-UI events (``text/event-stream``) instead of returning one
JSON blob. Alongside the read-only tools it declares a *client-side* tool,
``request_unlock_passphrase``: when the model calls it the server emits the tool
call and ends the run with an AG-UI **interrupt** (``RUN_FINISHED`` carrying a
``passphrase_required`` interrupt) instead of running it. The trusted browser UI
shows the passphrase modal, derives ``K_user`` locally, unlocks, and resumes the
run with the *result* as a ``resume`` entry; the server turns that answer into
the tool result and continues the loop. The master passphrase therefore never
reaches the model or this server.

This module speaks plain ``/chat/completions`` over ``urllib`` (no SDK
dependency), so any OpenAI-compatible endpoint works via ``chat_base_url``.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable, Iterator

from .config import Settings
from .service import (
    AdminService,
    ConnectionTestError,
    ForbiddenError,
    NotFoundError,
)

log = logging.getLogger("mcp_admin.chat")

#: AG-UI protocol version this endpoint speaks.
AGUI_PROTOCOL_VERSION = "1.0"
#: Maximum model <-> tool round-trips before giving up (guards against loops).
MAX_TOOL_ROUNDS = 6
#: Timeout for a single model call, in seconds.
CHAT_TIMEOUT = 60.0

SYSTEM_PROMPT = """You are the assistant for the MCP Admin console.

You help the signed-in operator understand their database connection profiles,
credentials and unlock state. You have tools that read this data; every tool is
already scoped to the current operator, so you never need an owner id.

Rules:
- All of your own tools are READ-ONLY. Never claim to create, edit or delete
  anything: you have no such tools. Point the operator at the console forms.
- To unlock a credential (put it in the MCP server's memory so tools can use it)
  call `request_unlock_passphrase` with the target credential ids. That hands a
  passphrase prompt to the operator's browser, which derives the key and performs
  the unlock locally. You never see the passphrase and must never ask for it.
  Credentials that do not need unlocking can be locked from the console only.
- Prefer calling a tool before answering questions about connections or keys.
- Be concise. Summarise lists as short bullets, and mention ids the operator can
  act on.
- If a tool returns an error, relay it plainly instead of inventing data.
"""

#: Tools the *browser* runs. The server emits the call and ends the run with an
#: interrupt so the trusted UI can collect the secret and resolve it; the call
#: is never executed here.
CLIENT_TOOLS = {"request_unlock_passphrase"}

#: ``reason`` on the interrupt the browser switches on to show the passphrase
#: modal. The passphrase never rides the protocol: the browser derives ``K_user``
#: locally, unlocks, and resolves the interrupt with the *result* below.
PASSPHRASE_INTERRUPT_REASON = "passphrase_required"

#: JSON Schema for the answer the browser sends back. It describes the unlock
#: outcome, not the passphrase -- the secret is a client-owned field and never a
#: protocol value.
_PASSPHRASE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean"},
        "message": {"type": "string"},
        "credentials": {"type": "integer"},
        "expires_in": {"type": "integer"},
    },
    "required": ["ok"],
}

#: OpenAI function-calling schemas for the read-only allowlist plus the one
#: client-side tool.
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
    {
        "type": "function",
        "function": {
            "name": "request_unlock_passphrase",
            "description": (
                "Ask the operator to enter their master passphrase so a credential "
                "can be unlocked on the MCP server. The prompt, key derivation and "
                "unlock all happen in the operator's browser; only the result comes "
                "back. Call this when the operator asks to unlock or use a credential."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "user_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": (
                            "Credential ids to unlock; omit to unlock every "
                            "credential the operator owns."
                        ),
                    },
                    "ttl_seconds": {
                        "type": "integer",
                        "description": (
                            "Seconds before the unlock auto-locks; omit or 0 for no "
                            "expiry."
                        ),
                    },
                },
            },
        },
    },
]


class ChatError(Exception):
    """The assistant could not complete the request (configuration/upstream)."""


# -- AG-UI event helpers ------------------------------------------------------


def _event(kind: str, **fields: Any) -> dict[str, Any]:
    """Build one AG-UI event object."""
    return {"type": kind, **fields}


def _sse(event: dict[str, Any]) -> str:
    """Frame an AG-UI event as a Server-Sent-Events ``data:`` line."""
    return f"data: {json.dumps(event, default=str)}\n\n"


# -- AG-UI <-> OpenAI message conversion -------------------------------------


def _content_text(content: Any) -> str:
    """Flatten an AG-UI message ``content`` (string or parts) into plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                chunks.append(part["text"])
        return "".join(chunks)
    return ""


def _to_openai_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map AG-UI messages onto OpenAI ``chat`` roles, keeping tool calls."""
    converted: list[dict[str, Any]] = []
    for message in messages or []:
        role = str(message.get("role") or "user").lower()
        if role == "assistant":
            text = _content_text(message.get("content"))
            tool_calls = message.get("toolCalls")
            if not text and not tool_calls:
                continue
            entry: dict[str, Any] = {"role": "assistant"}
            entry["content"] = text or (None if tool_calls else "")
            if tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": str(call.get("id") or ""),
                        "type": "function",
                        "function": {
                            "name": str((call.get("function") or {}).get("name") or ""),
                            "arguments": str(
                                (call.get("function") or {}).get("arguments") or "{}"
                            ),
                        },
                    }
                    for call in tool_calls
                ]
            converted.append(entry)
        elif role == "tool":
            converted.append(
                {
                    "role": "tool",
                    "tool_call_id": str(message.get("toolCallId") or ""),
                    "content": _content_text(message.get("content")),
                }
            )
        elif role in ("user", "system", "developer"):
            converted.append(
                {
                    "role": "system" if role == "developer" else role,
                    "content": _content_text(message.get("content")),
                }
            )
        # activity / reasoning records carry no model-visible text; skip them.
    return converted


# -- client-side tool / interrupt handling -----------------------------------


def _safe_args(args_text: str) -> dict[str, Any]:
    """Parse a tool-call ``arguments`` string, tolerating junk."""
    try:
        args = json.loads(args_text or "{}")
    except ValueError:
        return {}
    return args if isinstance(args, dict) else {}


def _pending_client_call(messages: list[dict[str, Any]]) -> str | None:
    """Return the id of the last unanswered client-side tool call, if any.

    A resume run carries the whole transcript, so the assistant tool call the
    interrupt concerns is still there with no ``tool`` answer. That is how the
    browser's answer (``run_input.resume``) is matched back to a ``tool_call_id``
    so the OpenAI tool ledger stays consistent.
    """
    answered = {
        str(message.get("toolCallId") or "")
        for message in messages or []
        if str(message.get("role") or "").lower() == "tool"
    }
    pending: str | None = None
    for message in messages or []:
        if str(message.get("role") or "").lower() != "assistant":
            continue
        for call in message.get("toolCalls") or []:
            name = str((call.get("function") or {}).get("name") or "")
            call_id = str(call.get("id") or "")
            if name in CLIENT_TOOLS and call_id and call_id not in answered:
                pending = call_id
    return pending


def _append_resume_answer(
    conversation: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    resume: list[dict[str, Any]],
) -> None:
    """Turn a resume answer into the tool result the pending client call needs.

    The browser resolves the ``passphrase_required`` interrupt with the unlock
    *result*. Its payload becomes the tool result; a cancelled entry (or an
    absent payload) becomes an error result so the model learns nothing changed.
    """
    call_id = _pending_client_call(messages)
    if not call_id:
        return
    answer: Any = None
    for entry in resume or []:
        if (
            str(entry.get("status") or "") == "resolved"
            and entry.get("payload") is not None
        ):
            answer = entry.get("payload")
            break
    if answer is None:
        content = json.dumps({"error": "The operator did not provide the passphrase."})
    else:
        content = json.dumps(answer, default=str)
    conversation.append({"role": "tool", "tool_call_id": call_id, "content": content})


def _repair_tool_call_ledger(conversation: list[dict[str, Any]]) -> None:
    """Answer any assistant tool call left dangling in the transcript.

    OpenAI-compatible endpoints reject a history where an assistant message
    declares ``tool_calls`` without a following ``tool`` message for each id.
    That happens when a run stops on a client-side tool interrupt (the browser
    owns the answer) and the operator then starts a *new* turn instead of
    resolving it: the unanswered call rides along in the history. Synthesise an
    error result so the ledger stays balanced; a real result already present is
    left untouched.
    """
    answered = {
        str(message.get("tool_call_id") or "")
        for message in conversation
        if message.get("role") == "tool"
    }
    repaired: list[dict[str, Any]] = []
    for message in conversation:
        repaired.append(message)
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            call_id = str(call.get("id") or "")
            if not call_id or call_id in answered:
                continue
            repaired.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(
                        {"error": "The pending action was not completed."}
                    ),
                }
            )
            answered.add(call_id)
    conversation[:] = repaired


# -- read-only tool execution -------------------------------------------------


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


def _run_tool(
    name: str,
    args_text: str,
    *,
    service: AdminService,
    sub: str,
    unlock_status: Callable[[], dict[str, Any]],
) -> str:
    """Execute a read-only tool and serialise the result (never raises)."""
    try:
        args = json.loads(args_text or "{}")
        if not isinstance(args, dict):
            args = {}
    except ValueError:
        args = {}
    try:
        result = _execute_tool(
            name, args, service=service, sub=sub, unlock_status=unlock_status
        )
        return json.dumps(result, default=str)
    except (NotFoundError, ForbiddenError, ConnectionTestError) as exc:
        return json.dumps({"error": str(exc)})
    except (KeyError, ValueError, TypeError) as exc:
        return json.dumps({"error": f"Invalid arguments: {exc}"})
    except Exception as exc:  # noqa: BLE001 - surface, never crash the loop
        log.error("chat tool %s failed (cause=%s)", name, type(exc).__name__)
        return json.dumps({"error": f"{type(exc).__name__}: {exc}"})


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


def run_agui(
    *,
    settings: Settings,
    service: AdminService,
    sub: str,
    run_input: dict[str, Any],
    unlock_status: Callable[[], dict[str, Any]],
) -> Iterator[str]:
    """Stream AG-UI events for one run.

    Yields SSE-framed AG-UI events: run lifecycle, assistant text, read-only
    tool calls/results, and -- when the model asks to unlock -- a
    ``request_unlock_passphrase`` tool call with no result, which ends the run
    and leaves the browser to resolve it.
    """
    thread_id = str(run_input.get("threadId") or "")
    run_id = str(run_input.get("runId") or "")
    yield _sse(_event("RUN_STARTED", threadId=thread_id, runId=run_id))

    if not settings.chat_enabled:
        yield _sse(
            _event(
                "RUN_ERROR",
                message=(
                    "Chat is not configured. Set MCP_ADMIN_CHAT_MODEL and "
                    "MCP_ADMIN_CHAT_API_KEY."
                ),
            )
        )
        return

    agui_messages = run_input.get("messages") or []
    conversation: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        *_to_openai_messages(agui_messages),
    ]
    # A resume run continues one that stopped on an interrupt: fold the browser's
    # answer into the pending client tool call so the model sees the result.
    resume = run_input.get("resume") or []
    if resume:
        _append_resume_answer(conversation, agui_messages, resume)
    # A history can still carry an unanswered client tool call when the operator
    # started a new turn instead of resolving the prompt; keep the ledger valid.
    _repair_tool_call_ledger(conversation)

    interrupt: dict[str, Any] | None = None
    try:
        for _ in range(MAX_TOOL_ROUNDS):
            data = _chat_completion(settings, conversation)
            choices = data.get("choices") or []
            if not choices:
                yield _sse(_event("RUN_ERROR", message="Model returned no choices"))
                return
            message = choices[0].get("message") or {}

            text = (message.get("content") or "").strip()
            message_id: str | None = None
            if text:
                message_id = f"msg_{uuid.uuid4().hex}"
                yield _sse(
                    _event("TEXT_MESSAGE_START", messageId=message_id, role="assistant")
                )
                yield _sse(
                    _event("TEXT_MESSAGE_CONTENT", messageId=message_id, delta=text)
                )
                yield _sse(_event("TEXT_MESSAGE_END", messageId=message_id))

            tool_calls = message.get("tool_calls") or []
            if not tool_calls:
                break

            conversation.append(
                {
                    "role": "assistant",
                    "content": message.get("content") or "",
                    "tool_calls": tool_calls,
                }
            )

            awaiting_client = False
            for call in tool_calls:
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                call_id = str(call.get("id") or f"call_{uuid.uuid4().hex}")
                args_text = str(function.get("arguments") or "{}")

                start: dict[str, Any] = {"toolCallId": call_id, "toolCallName": name}
                if message_id:
                    start["parentMessageId"] = message_id
                yield _sse(_event("TOOL_CALL_START", **start))
                yield _sse(
                    _event("TOOL_CALL_ARGS", toolCallId=call_id, delta=args_text)
                )
                yield _sse(_event("TOOL_CALL_END", toolCallId=call_id))

                if name in CLIENT_TOOLS:
                    # Leave the call unanswered: the browser owns it. The run
                    # ends so the UI can collect the passphrase and resume.
                    awaiting_client = True
                    args = _safe_args(args_text)
                    interrupt = {
                        "id": call_id,
                        "reason": PASSPHRASE_INTERRUPT_REASON,
                        "message": (
                            "Enter your master passphrase to unlock the selected "
                            "credential(s)."
                        ),
                        "toolCallId": call_id,
                        "responseSchema": _PASSPHRASE_RESPONSE_SCHEMA,
                        "metadata": {
                            "user_ids": args.get("user_ids"),
                            "ttl_seconds": args.get("ttl_seconds"),
                        },
                    }
                    continue

                content = _run_tool(
                    name,
                    args_text,
                    service=service,
                    sub=sub,
                    unlock_status=unlock_status,
                )
                yield _sse(
                    _event(
                        "TOOL_CALL_RESULT",
                        messageId=f"tool_{uuid.uuid4().hex}",
                        toolCallId=call_id,
                        content=content,
                        role="tool",
                    )
                )
                conversation.append(
                    {"role": "tool", "tool_call_id": call_id, "content": content}
                )

            if awaiting_client:
                break

        if interrupt is not None:
            # Hand the passphrase prompt to the browser as an interrupt; the run
            # resumes with the unlock result (never the passphrase itself).
            yield _sse(
                _event(
                    "RUN_FINISHED",
                    threadId=thread_id,
                    runId=run_id,
                    outcome={"type": "interrupt", "interrupts": [interrupt]},
                )
            )
        else:
            yield _sse(_event("RUN_FINISHED", threadId=thread_id, runId=run_id))
    except ChatError as exc:
        log.warning("AG-UI run failed (cause=%s)", type(exc).__name__)
        yield _sse(_event("RUN_ERROR", message=str(exc)))
    except Exception as exc:  # noqa: BLE001 - never break the stream
        log.error("AG-UI run failed (cause=%s)", type(exc).__name__)
        yield _sse(_event("RUN_ERROR", message=f"{type(exc).__name__}: {exc}"))
