"""Unified API error envelope and database integrity exception mapping."""

from __future__ import annotations

import logging
from typing import Any

from django.db import IntegrityError
from django.db.models.deletion import ProtectedError
from psycopg.errors import CheckViolation, ExclusionViolation, UniqueViolation
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

logger = logging.getLogger(__name__)


class ConflictError(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "The request conflicts with the current state of the resource."
    default_code = "CONFLICT"

    def __init__(
        self,
        detail: str | None = None,
        code: str | None = None,
        errors: dict[str, Any] | list[Any] | None = None,
    ) -> None:
        super().__init__(detail=detail or self.default_detail, code=code or self.default_code)
        self.errors = errors if errors is not None else {}


class SchedulingConflictError(ConflictError):
    default_detail = "The requested time slot conflicts with an existing schedule."
    default_code = "SCHEDULING_CONFLICT"


class ProtectedResourceError(ConflictError):
    default_detail = "Cannot delete this resource because it is referenced by existing records."
    default_code = "RESOURCE_IN_USE"


class DomainValidationError(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_detail = "Validation failed."
    default_code = "VALIDATION_ERROR"

    def __init__(
        self,
        detail: str | None = None,
        code: str | None = None,
        errors: dict[str, Any] | list[Any] | None = None,
    ) -> None:
        super().__init__(detail=detail or self.default_detail, code=code or self.default_code)
        self.errors = errors if errors is not None else {}


class InvalidCredentialsError(APIException):
    """Explicit 401 error for failed logins (avoids DRF SessionAuth 401->403 coercion)."""

    status_code = status.HTTP_401_UNAUTHORIZED
    default_detail = "Invalid email or password."
    default_code = "INVALID_CREDENTIALS"

    def __init__(
        self,
        detail: str | None = None,
        code: str | None = None,
        errors: dict[str, Any] | list[Any] | None = None,
    ) -> None:
        super().__init__(detail=detail or self.default_detail, code=code or self.default_code)
        self.errors = errors if errors is not None else {}


def _extract_constraint_name(exc: IntegrityError) -> str | None:
    cause = getattr(exc, "__cause__", None)
    diag = getattr(cause, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None)
    if constraint_name:
        return str(constraint_name)
    return None


def _normalize_code(raw_code: Any, fallback: str) -> str:
    if isinstance(raw_code, str) and raw_code:
        return raw_code.upper()
    return fallback


def _extract_first_detail(data: Any, fallback: str) -> str:
    if isinstance(data, str):
        return data
    if isinstance(data, list) and data:
        return _extract_first_detail(data[0], fallback)
    if isinstance(data, dict):
        if "detail" in data and isinstance(data["detail"], str):
            return data["detail"]
        for value in data.values():
            return _extract_first_detail(value, fallback)
    return fallback


def custom_exception_handler(exc: Exception, context: dict[str, Any]) -> Response | None:
    """Return a consistent {"code", "detail", "errors"} envelope across DRF and DB errors."""
    if isinstance(exc, ProtectedError):
        protected_models = sorted({obj._meta.model_name for obj in exc.protected_objects})
        return Response(
            {
                "code": "RESOURCE_IN_USE",
                "detail": (
                    "Cannot delete this resource because it is referenced by existing records."
                ),
                "errors": {"referenced_by": protected_models},
            },
            status=status.HTTP_409_CONFLICT,
        )

    if isinstance(exc, IntegrityError):
        cause = getattr(exc, "__cause__", None)
        constraint_name = _extract_constraint_name(exc)
        exc_message = str(exc)

        if (
            isinstance(cause, ExclusionViolation)
            or (constraint_name and constraint_name.startswith("excl_"))
            or "excl_" in exc_message
        ):
            return Response(
                {
                    "code": "SCHEDULING_CONFLICT",
                    "detail": "The requested time slot conflicts with an existing schedule.",
                    "errors": {"constraint": constraint_name} if constraint_name else {},
                },
                status=status.HTTP_409_CONFLICT,
            )

        if isinstance(cause, UniqueViolation):
            return Response(
                {
                    "code": "CONFLICT",
                    "detail": "A record with the provided unique fields already exists.",
                    "errors": {"constraint": constraint_name} if constraint_name else {},
                },
                status=status.HTTP_409_CONFLICT,
            )

        if isinstance(cause, CheckViolation):
            return Response(
                {
                    "code": "CONSTRAINT_VIOLATION",
                    "detail": "Submitted data violates database integrity constraints.",
                    "errors": {"constraint": constraint_name} if constraint_name else {},
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        logger.warning("Unhandled IntegrityError: %s", exc, exc_info=True)
        return Response(
            {
                "code": "INTEGRITY_ERROR",
                "detail": "Database integrity constraint violated.",
                "errors": {"constraint": constraint_name} if constraint_name else {},
            },
            status=status.HTTP_409_CONFLICT,
        )

    response = drf_exception_handler(exc, context)
    if response is None:
        return None

    if isinstance(exc, ValidationError):
        response.data = {
            "code": "VALIDATION_ERROR",
            "detail": _extract_first_detail(response.data, "Validation failed."),
            "errors": response.data,
        }
        return response

    raw_codes = exc.get_codes() if isinstance(exc, APIException) else None
    code = _normalize_code(raw_codes, f"HTTP_{response.status_code}")
    detail = _extract_first_detail(response.data, "Request failed.")
    errors = getattr(exc, "errors", {}) if isinstance(exc, APIException) else {}

    response.data = {
        "code": code,
        "detail": detail,
        "errors": errors,
    }
    return response
