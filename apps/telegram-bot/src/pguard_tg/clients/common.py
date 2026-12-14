import logging


class ApiError(Exception):
    def __init__(self, code: str, *, status: int = 0, retryable: bool = False,
                 retry_after: int = 0, request_id: str | None = None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after
        self.request_id = request_id


def quiet_http_logs() -> None:
    # Telegram tokens are part of the URL. Never log wire traces in this process.
    for name in ('httpx', 'httpcore', 'httpcore.connection', 'httpcore.http11', 'httpcore.http2'):
        logging.getLogger(name).setLevel(logging.WARNING)
