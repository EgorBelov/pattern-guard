import logging
import os
import sys
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path

if __name__ == "__main__":
    project_dir = Path(__file__).resolve().parent
    sys.path.insert(0, str(project_dir / "src"))

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from psycopg import OperationalError

from api.routers import create_router
from cache.memo import SignalMemo
from cache.store import CacheSettings
from llm.config import LLMSettings
from llm.gateway import Gateway, warn_provider_data
from moderation.profile import ProfileStore
from storage.postgres import Storage
from worker.runner import background_worker


logger = logging.getLogger(__name__)


@asynccontextmanager
async def optional_storage(configured: bool):
    if not configured:
        yield None
        return
    storage = Storage()
    try:
        await storage.open()
        await storage.initialize()
    except OperationalError:
        await storage.close()
        logger.warning("PostgreSQL unavailable. Starting without the queue worker")
        yield None
    except BaseException:
        await storage.close()
        raise
    else:
        try:
            yield storage
        finally:
            await storage.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if app.state.require_api_key:
        api_key = os.environ.get("PGUARD_API_KEY", "")
        if not api_key:
            raise RuntimeError("PGUARD_API_KEY is required")
        app.state.api_key = api_key.encode()

    app.state.tenant_id = os.environ.get("PGUARD_TENANT_ID", "local")
    app.state.integration_id = os.environ.get("PGUARD_INTEGRATION_ID", "api")
    app.state.profiles = ProfileStore.from_env()
    cache_settings = CacheSettings()
    app.state.database_configured = bool(os.environ.get("DATABASE_URL"))
    settings = LLMSettings.from_env()
    async with optional_storage(app.state.database_configured) as storage:
        app.state.storage = storage
        warn_provider_data(settings)
        async with httpx.AsyncClient(timeout=settings.timeout) as client:
            gateway = Gateway(settings, client)
            app.state.gateway = gateway
            async with SignalMemo(cache_settings.create(storage)) as memo:
                app.state.signal_memo = memo
                worker = background_worker(storage, gateway, app.state.profiles, memo) if storage else nullcontext()
                async with worker:
                    yield


async def database_unavailable(_request: Request, _error: OperationalError) -> JSONResponse:
    return JSONResponse({"detail": "Database unavailable"}, status_code=503)


def create_app(*, require_api_key: bool = True) -> FastAPI:
    application = FastAPI(
        title="Pattern Guard", version="0.1.0", lifespan=lifespan, docs_url="/docs", redoc_url=None,
        exception_handlers={OperationalError: database_unavailable},
    )
    application.state.require_api_key = require_api_key
    application.include_router(create_router(require_api_key=require_api_key))
    return application


if __name__ == "__main__":
    import uvicorn
    from dotenv import load_dotenv

    load_dotenv(project_dir / ".env", override=False)
    app = create_app(require_api_key=bool(os.environ.get("PGUARD_API_KEY")))
    uvicorn.run(app, host="127.0.0.1")
else:
    app = create_app()
