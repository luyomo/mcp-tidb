"""AG-UI natural-language assistant endpoint.

Exposes the read-only assistant as an AG-UI agent: it authenticates the caller
exactly like the other routes (same OIDC bearer / ``sub`` scoping) and streams
AG-UI events over SSE so the browser can drive it with an ``@ag-ui/client``
``HttpAgent``. No MFA is required because every server-side tool is read-only;
the one mutating action (unlock) is a *client-side* tool the browser runs with
the master passphrase, which the server never sees.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from ..chat import AGUI_PROTOCOL_VERSION, run_agui
from ..schemas import AgUiRunInput
from ..security import get_bearer_token, get_subject
from ..service import AdminService
from .connections import _aggregate_unlock_status, get_service

router = APIRouter(prefix="/api", tags=["chat"])


@router.post("/agui/chat")
def agui_chat(
    payload: AgUiRunInput,
    request: Request,
    token: str = Depends(get_bearer_token),
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> StreamingResponse:
    """Stream one AG-UI run answering questions about the caller's data.

    The assistant may also hand the browser a ``request_unlock_passphrase``
    tool call, which the client UI resolves with the locally-derived key.
    """

    def unlock_status() -> dict:
        """Best-effort unlock state; mirrors ``GET /api/keys`` semantics."""
        available, unlocked, expires_in, message = _aggregate_unlock_status(
            service, token
        )
        if not available:
            return {
                "available": False,
                "message": message or "Could not reach any MCP server",
            }
        return {
            "available": True,
            "unlocked": sorted(unlocked),
            "expires_in": expires_in,
        }

    # A sync generator: Starlette runs it in a threadpool while the request
    # streams, which keeps the blocking model/DB calls off the event loop.
    events = run_agui(
        settings=request.app.state.settings,
        service=service,
        sub=sub,
        run_input=payload.model_dump(),
        unlock_status=unlock_status,
    )
    return StreamingResponse(
        events,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


__all__ = ["router", "AGUI_PROTOCOL_VERSION"]
