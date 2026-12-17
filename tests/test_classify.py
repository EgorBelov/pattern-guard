import os
import runpy
import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx
from psycopg import OperationalError

from contracts.models import ClassifyRequest
from llm.config import LLMSettings
from llm.gateway import InvalidModelOutput, ProviderFailure
from main import app, create_app, lifespan


AUTHORIZATION = {"Authorization": "Bearer classify-test-key"}


@asynccontextmanager
async def api_client(database_url: str | None = None):
    with patch.dict(os.environ, {
        "PGUARD_API_KEY": "classify-test-key", "LLM_PROVIDER": "mock", "LLM_TIMEOUT_SECONDS": "1",
    }):
        if database_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = database_url
        async with lifespan(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                yield client


class ClassifyTests(unittest.IsolatedAsyncioTestCase):
    def test_direct_launch_loads_dotenv_before_configuring_the_app(self):
        source = Path(__file__).resolve().parents[1] / "main.py"
        with TemporaryDirectory() as directory:
            script = Path(directory) / source.name
            script.write_bytes(source.read_bytes())
            script.with_name(".env").write_text(
                "LLM_PROVIDER=deepseek\nLLM_API_KEY=test-provider-key\nPGUARD_API_KEY=test-local-key\n",
                encoding="utf-8",
            )
            for overrides, provider, requires_key in (
                ({}, "deepseek", True),
                ({"LLM_PROVIDER": "mock", "PGUARD_API_KEY": ""}, "mock", False),
            ):
                with (
                    self.subTest(provider=provider),
                    patch.dict(os.environ, overrides, clear=True),
                    patch.object(sys, "path", sys.path.copy()),
                    patch("uvicorn.run") as run,
                ):
                    runpy.run_path(str(script), run_name="__main__")
                    run.assert_called_once()
                    application = run.call_args.args[0]
                    self.assertEqual(LLMSettings.from_env().provider, provider)
                    self.assertEqual(application.state.require_api_key, requires_key)

    async def test_asgi_startup_loads_config_before_auth_and_gateway(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"LLM_MAX_CONCURRENCY": "3"}, clear=True):
            root = Path(directory)
            (root / ".env").write_text(
                "PGUARD_API_KEY=test-key\nLLM_PROVIDER=mock\nPGUARD_WORKER_CONCURRENCY=8\nLLM_MAX_CONCURRENCY=5\n",
                encoding="utf-8",
            )
            from settings import load_config, worker_concurrency
            with patch("main.load_config", lambda: load_config(root)):
                async with app.router.lifespan_context(app):
                    self.assertEqual(app.state.api_key, b"test-key")
                    self.assertEqual(worker_concurrency(), 8)
                    self.assertEqual(app.state.gateway.settings.max_concurrency, 3)

    async def test_local_classification_without_api_key(self):
        application = create_app(require_api_key=False)
        transport = httpx.ASGITransport(app=application)
        with patch.dict(os.environ, {"LLM_PROVIDER": "mock"}, clear=True):
            async with (
                lifespan(application),
                httpx.AsyncClient(transport=transport, base_url="http://test") as client,
            ):
                result = await client.post("/v1/classify", json={"text": "Спасибо!"})
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["provider"], "mock")
                scheme = (await client.get("/openapi.json")).json()
                self.assertNotIn("security", scheme["paths"]["/v1/classify"]["post"])

    async def test_imported_app_requires_api_key(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(RuntimeError, "PGUARD_API_KEY is required"):
            async with lifespan(app):
                self.fail("Startup succeeded without an API key")

    async def test_direct_classification_without_storage(self):
        payload = {"text": "Спасибо!"}
        async with api_client() as client:
            self.assertEqual((await client.get("/health")).status_code, 200)
            self.assertEqual((await client.get("/live")).status_code, 200)
            self.assertEqual((await client.get("/ready")).status_code, 200)
            self.assertEqual((await client.post("/v1/classify", json=payload)).status_code, 401)
            result = await client.post("/v1/classify", json=payload, headers=AUTHORIZATION)
            self.assertEqual(result.status_code, 200, result.text)
            verdict = result.json()
            self.assertEqual(verdict["provider"], "mock")
            self.assertEqual(verdict["recommendation"], "allow")
            self.assertEqual(verdict["profile_id"], "default")
            self.assertEqual(len(verdict["profile_digest"]), 12)
            self.assertNotIn("job_id", verdict)

            ambiguous_context = {**payload, "context": [{"message_id": "message", "text": "Родитель"}]}
            result = await client.post("/v1/classify", json=ambiguous_context, headers=AUTHORIZATION)
            self.assertEqual(result.status_code, 200)
            duplicate = {**ambiguous_context, "message_id": "message"}
            result = await client.post("/v1/classify", json=duplicate, headers=AUTHORIZATION)
            self.assertEqual(result.status_code, 422)

            queued = {**payload, "message_id": "m1", "event_id": "e1", "version": 1}
            result = await client.post("/v1/messages", json=queued, headers=AUTHORIZATION)
            self.assertEqual(result.status_code, 503)
            result = await client.get(f"/v1/jobs/{uuid4()}", headers=AUTHORIZATION)
            self.assertEqual(result.status_code, 503)

    def test_default_message_ids_are_generated_per_request(self):
        ids = {ClassifyRequest(text="synthetic").message_id for _ in range(3)}
        self.assertEqual(len(ids), 3)
        for message_id in ids:
            self.assertRegex(message_id, r"^msg-[a-f0-9]{12}$")

    async def test_unknown_profile_is_rejected(self):
        async with api_client() as client:
            result = await client.post(
                "/v1/classify",
                json={"text": "Спасибо!", "profile_id": "missing"},
                headers=AUTHORIZATION,
            )
        self.assertEqual(result.status_code, 422)
        self.assertEqual(result.json()["detail"], "Unknown profile")

    async def test_unavailable_database_skips_worker_and_preserves_direct_classification(self):
        with (
            patch("main.Storage", autospec=True) as storage,
            patch("main.background_worker") as worker,
        ):
            storage.return_value.initialize.side_effect = OperationalError("connection refused")
            async with api_client("postgresql:///unavailable") as client:
                self.assertEqual((await client.get("/health")).status_code, 503)
                result = await client.post(
                    "/v1/classify", json={"text": "Спасибо!"}, headers=AUTHORIZATION,
                )
                self.assertEqual(result.status_code, 200)
                result = await client.get(f"/v1/jobs/{uuid4()}", headers=AUTHORIZATION)
                self.assertEqual(result.status_code, 503)
                self.assertEqual(result.json()["detail"], "Database unavailable")
            worker.assert_not_called()
            storage.return_value.close.assert_awaited_once()

    async def test_direct_classification_reports_an_invalid_model_answer(self):
        async with api_client() as client:
            with patch.object(app.state.gateway, "classify", side_effect=InvalidModelOutput) as classify:
                result = await client.post(
                    "/v1/classify", json={"text": "Спасибо!"}, headers=AUTHORIZATION,
                )
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.json()["detail"], "invalid_model_output")
        self.assertEqual(classify.await_count, 2)
        self.assertEqual(classify.await_args.kwargs, {"retry_format": True})

    async def test_direct_classification_passes_through_retry_after(self):
        failure = ProviderFailure("provider_http_429", temporary=True, retry_after=12)
        async with api_client() as client:
            with patch.object(app.state.gateway, "classify", side_effect=failure):
                result = await client.post(
                    "/v1/classify", json={"text": "Спасибо!"}, headers=AUTHORIZATION,
                )
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.headers["Retry-After"], "12")


class CapabilitiesTests(unittest.IsolatedAsyncioTestCase):
    async def test_capabilities_without_db(self):
        from registry import get_registry

        async with api_client() as client:
            path = "/v1/capabilities"
            self.assertEqual((await client.get(path)).status_code, 401)
            data = (await client.get(path, headers=AUTHORIZATION)).json()
            registry = get_registry()
            self.assertEqual(data["registry_digest"], registry.digest)
            self.assertEqual([item["code"] for item in data["signals"]], list(registry.codes))
            fields = ClassifyRequest.model_json_schema()["properties"]
            self.assertEqual(data["limits"]["job_wait_seconds"], 5)
            self.assertEqual(data["limits"]["context"], fields["context"]["maxItems"])
            self.assertEqual(data["limits"]["text"], fields["text"]["maxLength"])

    async def test_integration_and_safe_errors(self):
        async with api_client() as client:
            for path in ("/v1/profiles", "/v1/profiles/default", "/v1/integration/status"):
                self.assertEqual((await client.get(path)).status_code, 401)
                self.assertEqual((await client.get(path, headers=AUTHORIZATION)).status_code, 200)
            result = await client.get("/v1/integration/status", headers=AUTHORIZATION)
            self.assertFalse(result.json()["accepting_messages"])
            result = await client.post("/v1/classify", headers=AUTHORIZATION, json={"text": "🙂" * 4096})
            self.assertEqual(result.status_code, 200)
            result = await client.post("/v1/classify", headers=AUTHORIZATION, json={"text": "private" * 1000})
            self.assertNotIn("private", result.text)
            self.assertEqual(result.json()["error"]["code"], "validation_error")
            self.assertEqual(result.json()["error"]["request_id"], result.headers["X-Request-ID"])
