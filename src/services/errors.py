class ServiceError(Exception):
    """Expected failure with a public, stable error message."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail
