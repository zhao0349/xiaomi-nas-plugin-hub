"""Shared runtime boundary error primitive."""

from __future__ import annotations

from http import HTTPStatus


class SecurityBoundaryError(RuntimeError):
    """Structured error raised when a request violates a security boundary."""

    def __init__(self, code: str, message: str, status: int = int(HTTPStatus.FORBIDDEN)) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
