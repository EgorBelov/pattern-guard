import os
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch
from uuid import uuid4

import httpx
from psycopg import OperationalError

from contracts.models import ClassifyRequest
from llm.gateway import InvalidModelOutput, ProviderFailure
from main import app, lifespan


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
    async def test_direct_classification_without_storage(self):
        payload = {"text": "Спасибо!"}
        async with api_client() as client:
            self.assertEqual((await client.get("/health")).status_code, 200)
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
        self.assertEqual(result.json(), {"detail": "unknown profile: missing"})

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
                self.assertEqual(result.json(), {"detail": "Database unavailable"})
            worker.assert_not_called()
            storage.return_value.close.assert_awaited_once()

    async def test_direct_classification_reports_an_invalid_model_answer(self):
        async with api_client() as client:
            with patch.object(app.state.gateway, "classify", side_effect=InvalidModelOutput) as classify:
                result = await client.post(
                    "/v1/classify", json={"text": "Спасибо!"}, headers=AUTHORIZATION,
                )
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.json(), {"detail": "invalid_model_output"})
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
