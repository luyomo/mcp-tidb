"""API routers."""

from __future__ import annotations

from fastapi import APIRouter

from .connections import router as connections_router

api_router = APIRouter()
api_router.include_router(connections_router)

__all__ = ["api_router"]
