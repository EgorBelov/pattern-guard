import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path

if __name__ == "__main__":
    project_dir = Path(__file__).resolve().parent
    sys.path.insert(0, str(project_dir / "src"))

from settings import env_text, load_config

# ASGI imports contracts (and builds their registry) before lifespan starts.
if __name__ == "__main__":
    load_config(project_dir)
else:
    load_config()

import httpx
from fastapi import FastAPI

from api.errors import HANDLERS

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
        api_key = env_text("PGUARD_API_KEY", "")
        if not api_key:
            raise RuntimeError("PGUARD_API_KEY is required")
        app.state.api_key = api_key.encode()

    editor = env_text("PGUARD_RULES_KEY").strip().encode()
    if editor and (len(editor) < 32 or editor == env_text("PGUARD_API_KEY").strip().encode()):
        raise RuntimeError("PGUARD_RULES_KEY must be independent and at least 32 bytes")
    app.state.rules_key = editor if app.state.require_api_key else b""
    app.state.tenant_id = env_text("PGUARD_TENANT_ID", "local")
    app.state.integration_id = env_text("PGUARD_INTEGRATION_ID", "api")
    app.state.profiles = ProfileStore.from_env()
    cache_settings = CacheSettings()
    app.state.database_configured = bool(env_text("DATABASE_URL"))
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


def configured_lifespan(app: FastAPI):
    load_config()
    return lifespan(app)


def create_app(*, require_api_key: bool = True, read_env: bool = False) -> FastAPI:
    application = FastAPI(
        title="Pattern Guard", version="0.1.0", lifespan=configured_lifespan if read_env else lifespan,
        docs_url="/docs", redoc_url=None,
        exception_handlers=HANDLERS,
    )
    application.state.require_api_key = require_api_key
    application.include_router(create_router(require_api_key=require_api_key))
    return application


if __name__ == "__main__":
    import uvicorn

    app = create_app(require_api_key=bool(env_text("PGUARD_API_KEY")))
    uvicorn.run(app, host="127.0.0.1")
else:
    app = create_app(read_env=True)
