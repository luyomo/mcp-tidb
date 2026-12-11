"""Read-only natural-language assistant endpoint.

Thin HTTP wrapper around :func:`app.chat.run_chat`: it authenticates the caller
exactly like the other routes (same OIDC bearer / ``sub`` scoping) and hands the
conversation to the tool-calling loop. No MFA is required because every tool is
read-only.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status

from ..chat import ChatError, run_chat
from ..schemas import ChatRequest, ChatResponse
from ..security import get_bearer_token, get_subject
from ..service import AdminService
from .connections import _proxy_mcp, get_service

router = APIRouter(prefix="/api", tags=["chat"])


@router.post("/chat", response_model=ChatResponse)
def chat(
    payload: ChatRequest,
    request: Request,
    token: str = Depends(get_bearer_token),
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> ChatResponse:
    """Answer a question about the caller's connections, keys and unlock state."""
    settings = request.app.state.settings
    if not settings.chat_enabled:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Chat is not configured. Set MCP_ADMIN_CHAT_MODEL and "
                "MCP_ADMIN_CHAT_API_KEY."
            ),
        )

    if not payload.messages:
        return ChatResponse(
            text="Ask me about your connections, credentials, or unlock state."
        )

    def unlock_status() -> dict:
        """Best-effort unlock state; mirrors ``GET /api/keys`` semantics."""
        try:
            return _proxy_mcp(request, token, "/unlock-status", method="GET")
        except Exception as exc:  # noqa: BLE001 - status is best-effort
            return {"available": False, "message": str(exc)}

    try:
        text = run_chat(
            settings=settings,
            service=service,
            sub=sub,
            messages=payload.messages,
            unlock_status=unlock_status,
        )
    except ChatError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return ChatResponse(text=text)
