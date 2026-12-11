import asyncio
import os
import sys
from contextlib import asynccontextmanager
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
from worker.runner import background_worker, connect_storage, reconnect


async def recover_queue(app: FastAPI, cache_settings: CacheSettings, stopping: asyncio.Event) -> None:
    storage = await reconnect(stopping)
    if storage is None:
        return
    state = app.state
    state.storage = storage
    if cache_settings.mode == "postgres":
        state.signal_memo.store = cache_settings.create(storage)
    async with background_worker(storage, state.gateway, state.profiles, state.signal_memo):
        await stopping.wait()


@asynccontextmanager
async def queue_worker(app: FastAPI, cache_settings: CacheSettings):
    state = app.state
    if state.storage is not None:
        async with background_worker(state.storage, state.gateway, state.profiles, state.signal_memo):
            yield
    elif state.database_configured:
        stopping = asyncio.Event()
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(recover_queue(app, cache_settings, stopping))
            try:
                yield
            finally:
                stopping.set()
    else:
        yield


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
    storage = await connect_storage(Storage()) if app.state.database_configured else None
    app.state.storage = storage
    try:
        warn_provider_data(settings)
        async with httpx.AsyncClient(timeout=settings.timeout) as client:
            gateway = Gateway(settings, client)
            app.state.gateway = gateway
            async with SignalMemo(cache_settings.create(storage)) as memo:
                app.state.signal_memo = memo
                async with queue_worker(app, cache_settings):
                    yield
    finally:
        if app.state.storage is not None:
            await app.state.storage.close()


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
