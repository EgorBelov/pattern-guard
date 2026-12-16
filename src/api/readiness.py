"""Container readiness requires the queue, not just direct classification."""

import httpx

from settings import env_text


def ready():
    headers = {'Authorization': 'Bearer ' + env_text('PGUARD_API_KEY')}
    with httpx.Client(base_url='http://127.0.0.1:8000', trust_env=False, timeout=2) as client:
        if client.get('/ready').status_code != 200:
            return False
        status = client.get('/v1/integration/status', headers=headers).raise_for_status().json()
        return status['queue_enabled'] and status['database_available'] and status['workers_active'] > 0


if __name__ == '__main__':
    try:
        raise SystemExit(0 if ready() else 1)
    except (httpx.HTTPError, KeyError, ValueError):
        raise SystemExit(1) from None
