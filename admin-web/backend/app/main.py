"""FastAPI application entrypoint for the MCP admin API."""

from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .auth import OIDCVerifier
from .config import load_settings
from .routes import api_router
from .service import AdminService, ConnectionTestError, ForbiddenError, NotFoundError

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
log = logging.getLogger("mcp_admin")

settings = load_settings()

#: Built SPA output (``npm run build`` -> ``frontend/dist``). When present it is
#: served from the same origin as the API so the whole app works behind a single
#: tunnel hostname (``mcp-admin.tidbkit.com``) with no CORS round-trips.
FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("OIDC discovery: %s", settings.oidc_discovery_url)
    app.state.settings = settings
    app.state.verifier = OIDCVerifier(settings)
    if not settings.region:
        raise RuntimeError("MCP_ADMIN_REGION is required")
    log.info("Connecting to meta database...")
    app.state.service = AdminService(
        mcp_server_url=settings.mcp_server_url, region=settings.region
    )
    try:
        app.state.service.assert_deployment_region()
        yield
    finally:
        app.state.service.close()


def create_app() -> FastAPI:
    app = FastAPI(title="MCP Admin API", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(api_router)

    @app.get("/healthz", tags=["meta"])
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/config", tags=["meta"])
    def public_config() -> dict[str, str]:
        return {"region": settings.region or ""}

    @app.exception_handler(NotFoundError)
    async def _not_found(_request: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(ForbiddenError)
    async def _forbidden(_request: Request, exc: ForbiddenError) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @app.exception_handler(ConnectionTestError)
    async def _test_failed(_request: Request, exc: ConnectionTestError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        # Exception text can contain SQL, credentials, or request-derived data,
        # so it is never returned to the client. Log a request id instead and
        # hand the same id back so a report can be correlated with the log.
        request_id = uuid.uuid4().hex
        log.error(
            "Unhandled error on %s %s request_id=%s (cause=%s)",
            request.method,
            request.url.path,
            request_id,
            type(exc).__name__,
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal error", "request_id": request_id},
        )

    # Mounted last so every /api, /docs and /healthz route keeps precedence.
    if FRONTEND_DIST.is_dir():
        app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="spa")

    return app


app = create_app()


def main() -> None:
    import uvicorn

    uvicorn.run("app.main:app", host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
