"""API routers."""

from __future__ import annotations

from fastapi import APIRouter

from .api_keys import router as api_keys_router
from .chat import router as chat_router
from .connections import router as connections_router
from .private_endpoints import router as private_endpoints_router

api_router = APIRouter()
api_router.include_router(connections_router)
api_router.include_router(api_keys_router)
api_router.include_router(chat_router)
api_router.include_router(private_endpoints_router)

__all__ = ["api_router"]
