"""FastAPI application factory."""

from __future__ import annotations

import logging
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from .errors import install_error_handlers

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("claims.api")

API_VERSION = "1.0.0"


def create_app() -> FastAPI:
    app = FastAPI(
        title="Claims Triage & Settlement Reconciliation API",
        version=API_VERSION,
        description=(
            "Deterministic triage + SQL reconciliation. Money math and "
            "pass/fail checks are rule- and SQL-driven; the optional AI "
            "summary endpoint only rephrases what the rules found."
        ),
    )
    app.logger = logger  # used by the unhandled-error handler

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:4173",
            "http://127.0.0.1:4173",
        ],
        allow_origin_regex=r"http://localhost:\d+",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:16]
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    from .api import claims, reconciliations  # imported here to avoid cycles

    app.include_router(claims.router)
    app.include_router(reconciliations.router)

    @app.get("/health", tags=["ops"])
    @app.get("/api/v1/health", tags=["ops"])
    def health():
        return {"status": "ok", "version": API_VERSION}

    install_error_handlers(app)
    return app


app = create_app()
