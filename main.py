import logging
import os
from contextlib import asynccontextmanager, nullcontext

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from psycopg import OperationalError

from api.routers import router
from llm.config import LLMSettings
from llm.gateway import Gateway
from moderation.profile import ProfileStore
from storage.postgres import Storage
from worker.runner import background_worker


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    api_key = os.environ.get("PGUARD_API_KEY", "")
    if not api_key:
        raise RuntimeError("PGUARD_API_KEY is required")

    app.state.api_key = api_key.encode()
    app.state.tenant_id = os.environ.get("PGUARD_TENANT_ID", "local")
    app.state.integration_id = os.environ.get("PGUARD_INTEGRATION_ID", "api")
    app.state.profiles = ProfileStore.from_env()
    app.state.database_configured = bool(os.environ.get("DATABASE_URL"))
    storage = Storage() if app.state.database_configured else None
    if storage is not None:
        try:
            await storage.initialize()
        except OperationalError:
            logger.warning("PostgreSQL unavailable. Starting without the queue worker")
            storage = None
    app.state.storage = storage

    settings = LLMSettings.from_env()
    async with httpx.AsyncClient(timeout=settings.timeout) as client:
        gateway = Gateway(settings, client)
        app.state.gateway = gateway
        worker = background_worker(storage, gateway, app.state.profiles) if storage is not None else nullcontext()
        async with worker:
            yield


app = FastAPI(
    title="Pattern Guard", version="0.1.0", lifespan=lifespan, docs_url=None, redoc_url=None,
)


@app.exception_handler(OperationalError)
async def database_unavailable(_request: Request, _error: OperationalError) -> JSONResponse:
    return JSONResponse({"detail": "Database unavailable"}, status_code=503)


app.include_router(router)
