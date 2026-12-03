"""FastAPI application factory. Run: `uvicorn graphbuilder.main:app`."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse

from . import __version__
from .api import router
from .api_admin import router as admin_router
from .api_rag import router as rag_router
from .api_structured import router as structured_router
from .config import get_settings
from .db import init_engine
from .graph import get_graph_store
from .oidc_login import router as oidc_router
from .saml_login import router as saml_router

log = logging.getLogger("graphbuilder")


def _configure_logging() -> None:
    logging.basicConfig(
        level=get_settings().log_level,
        format='{"ts":"%(asctime)s","lvl":"%(levelname)s","log":"%(name)s","msg":"%(message)s"}',
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    _configure_logging()
    init_engine()
    stop = threading.Event()
    t = None
    if get_settings().inline_worker:
        from .jobs import worker_loop

        t = threading.Thread(target=worker_loop, args=(stop,), daemon=True, name="inline-worker")
        t.start()
    yield
    stop.set()
    if t:
        t.join(timeout=5)
    get_graph_store().close()


def create_app() -> FastAPI:
    s = get_settings()
    app = FastAPI(title="OntologyBuilder", version=__version__, lifespan=lifespan,
                  docs_url="/api/docs", openapi_url="/api/openapi.json")
    app.add_middleware(GZipMiddleware, minimum_size=2048, compresslevel=5)   # big graph/skeleton payloads
    app.add_middleware(CORSMiddleware, allow_origins=[o.strip() for o in s.cors_origins.split(",") if o.strip()],
                       allow_methods=["*"], allow_headers=["*"], allow_credentials=True)

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        t0 = time.monotonic()
        try:
            response = await call_next(request)
        except Exception:
            log.exception("unhandled error rid=%s path=%s", rid, request.url.path)
            response = JSONResponse({"detail": "internal error", "request_id": rid}, status_code=500)
        response.headers["x-request-id"] = rid
        if request.url.path.startswith("/api"):
            log.info("rid=%s %s %s %s %dms", rid, request.method, request.url.path, response.status_code,
                     int((time.monotonic() - t0) * 1000))
        return response

    app.include_router(router)
    app.include_router(structured_router)
    app.include_router(rag_router)
    app.include_router(admin_router)
    from . import extensions

    for r in extensions.load():
        app.include_router(r)
    app.include_router(oidc_router)
    app.include_router(saml_router)

    return app


app = create_app()
