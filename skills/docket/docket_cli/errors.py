"""Structured error types for Docket V2."""

from __future__ import annotations

from typing import Any


class DocketError(Exception):
    """Base error with a machine-readable error code and optional details."""

    default_code = "DOCKET_ERROR"

    def __init__(
        self,
        code: str | None = None,
        message: str = "",
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = code or self.default_code
        self.message = message or self.code
        self.details = dict(details) if details is not None else None
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error": {
                "code": self.code,
                "message": self.message,
                "details": self.details,
            }
        }
        return payload


class ValidationError(DocketError):
    default_code = "VALIDATION_ERROR"


class AuthError(DocketError):
    default_code = "AUTH_ERROR"


class ConflictError(DocketError):
    default_code = "CONFLICT"


class NotFoundError(DocketError):
    default_code = "NOT_FOUND"


class IdempotencyError(DocketError):
    default_code = "IDEMPOTENCY_CONFLICT"


class StorageError(DocketError):
    default_code = "STORAGE_ERROR"
