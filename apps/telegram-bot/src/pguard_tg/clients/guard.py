import asyncio
import hmac
import logging
import re
from uuid import UUID

import httpx
from pydantic import SecretStr, ValidationError

from .common import ApiError, quiet_http_logs
from .contracts import Integration, JobResult, MissingJob

logger = logging.getLogger(__name__)


def _error(response, data) -> ApiError:
    info = data.get('error') if isinstance(data, dict) else None
    if not isinstance(info, dict):
        info = {}
    status = response.status_code
    code = info.get('code')
    if not isinstance(code, str) or not re.fullmatch('[a-z][a-z0-9_]{0,63}', code):
        code = {401: 'invalid_api_key', 403: 'api_forbidden'}.get(status, f'http_{status}')
    request_id = info.get('request_id')
    if not isinstance(request_id, str) or not re.fullmatch('[a-zA-Z0-9_-]{1,128}', request_id):
        request_id = None
    raw = response.headers.get('Retry-After', '')
    delay = int(raw) if re.fullmatch('[0-9]{1,9}', raw) else 0
    return ApiError(code, status=status, retryable=status == 429 or info.get('retryable') is True,
                    retry_after=delay, request_id=request_id)


class GuardClient:
    def __init__(self, base_url: str, api_key: SecretStr, transport=None, *, rules_key: SecretStr | None = None):
        self.rules_key = rules_key
        quiet_http_logs()
        self.supports_wait = False
        self.http = httpx.AsyncClient(base_url=base_url, transport=transport, follow_redirects=False,
                                      trust_env=False, headers={'Authorization': 'Bearer ' + api_key.get_secret_value()})

    async def close(self):
        await self.http.aclose()

    async def rules(self, source, operation, body):
        if not self.rules_key or operation not in ('read', 'validate', 'versions', 'compare', 'history', 'preview'):
            raise ApiError('rules_forbidden')
        path = f'v1/rules/{source}/{operation}'
        result = await self._request(path, body, signed=True)
        if result.get('source_key') != str(source):
            raise ApiError('api_protocol')
        return result

    async def _request(self, path, body=None, expected=200, *, signed=False):
        try:
            async with asyncio.timeout(10):
                request = self.http.build_request('GET' if body is None else 'POST', path, json=body, timeout=10)
                if signed:
                    signed_body = path.encode() + b'\n' + request.content
                    request.headers['X-Rules-Signature'] = hmac.new(
                        self.rules_key.get_secret_value().encode(), signed_body, 'sha256').hexdigest()
                response = await self.http.send(request)
        except (httpx.TimeoutException, TimeoutError):
            raise ApiError('api_timeout', retryable=True) from None
        except httpx.HTTPError:
            raise ApiError('api_connection', retryable=True) from None
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code != expected:
            raise _error(response, data)
        if not isinstance(data, list if path in ('v1/jobs/batch', 'v1/jobs/wait') else dict):
            raise ApiError('api_protocol')
        return data

    async def status(self) -> Integration:
        try:
            return Integration.model_validate(await self._request('v1/integration/status'))
        except ValidationError:
            raise ApiError('api_protocol') from None

    async def ready(self):
        if (await self._request('ready')).get('status') != 'ok':
            raise ApiError('api_not_ready')

    async def capabilities(self):
        caps = await self._request('v1/capabilities')
        limits = caps.get('limits')
        seconds = limits.get('job_wait_seconds') if isinstance(limits, dict) else None
        self.supports_wait = type(seconds) is int and seconds >= 1
        return caps

    async def queue_stats(self):
        return await self._request('v1/queue/stats')

    async def analytics(self, report: str, hours: int) -> dict:
        if report not in ('summary', 'signals', 'usage') or type(hours) is not int or hours not in (1, 24):
            raise ValueError('invalid_analytics_scope')
        return await self._request(f'v1/analytics/{report}?source=live&hours={hours}')

    async def submit(self, payload: dict) -> UUID:
        data = await self._request('v1/messages', payload, 202)
        try:
            return UUID(data['job_id'])
        except (KeyError, ValueError, AttributeError, TypeError):
            raise ApiError('api_protocol') from None

    async def retry(self, job_id: UUID, attempts: int) -> None:
        data = await self._request(f'v1/jobs/{job_id}/retry', {'expected_attempts': attempts}, 202)
        if data.get('job_id') != str(job_id):
            raise ApiError('api_protocol')

    async def get_job(self, job_id: UUID) -> JobResult:
        try:
            job = JobResult.model_validate(await self._request(f'v1/jobs/{job_id}'))
        except ValidationError:
            raise ApiError('api_protocol') from None
        if job.job_id != job_id:
            raise ApiError('api_protocol')
        return job

    async def batch(self, ids: list[UUID]) -> dict[UUID, JobResult | MissingJob | None]:
        # Absent keys are retried. None marks a malformed or duplicate result for a known job.
        body = {'job_ids': [str(i) for i in ids]}
        if self.supports_wait:
            try:
                data = await self._request('v1/jobs/wait', dict(body, timeout_seconds=1))
            except ApiError as exc:
                if exc.status not in (404, 405):
                    raise
                self.supports_wait = False
                data = await self._request('v1/jobs/batch', body)
        else:
            data = await self._request('v1/jobs/batch', body)
        expected = set(ids)
        results = {}
        for item in data:
            try:
                job_id = UUID(item['job_id'])
            except (KeyError, ValueError, AttributeError, TypeError):
                logger.warning('batch_invalid_id')
                continue
            if job_id not in expected:
                logger.warning('batch_unexpected_id')
                continue
            if job_id in results:
                results[job_id] = None
                continue
            try:
                model = JobResult if 'status' in item else MissingJob
                results[job_id] = model.model_validate(item)
            except ValidationError:
                results[job_id] = None
        return results

    async def feedback(self, payload):
        data = await self._request('v1/feedback', payload)
        if data.get('feedback_id') != payload['feedback_id']:
            raise ApiError('feedback_id_mismatch')
