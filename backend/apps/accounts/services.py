"""Atomic business services for accounts, authentication, and append-only audit logging."""

from __future__ import annotations

from typing import Any

from django.contrib.auth import authenticate, login, logout
from django.db import transaction

from apps.accounts.models import AcademicProfile, AuditLog, User
from apps.common.authentication import issue_tab_token
from apps.common.exceptions import ConflictError, InvalidCredentialsError


def record_audit_log(
    *,
    user: User | None,
    action: str,
    entity_name: str,
    entity_id: Any,
    summary: str,
    metadata: dict[str, Any] | None = None,
) -> AuditLog:
    """Append an immutable audit log record inside the caller's transaction."""
    actor = user if (user is not None and getattr(user, "is_authenticated", False)) else None
    return AuditLog.objects.create(
        user=actor,
        action=action[:64],
        entity_name=entity_name[:64],
        entity_id=str(entity_id)[:64],
        summary=summary[:255],
        metadata=metadata if metadata is not None else {},
    )


@transaction.atomic
def register_student(
    *,
    email: str,
    password: str,
    full_name: str,
    academic_profile: dict[str, Any] | None = None,
) -> User:
    """Register a new STUDENT account with an optional AcademicProfile."""
    normalized_email = User.objects.normalize_email(email)
    if User.objects.filter(email__iexact=normalized_email).exists():
        raise ConflictError(
            detail="An account with this email address already exists.",
            code="EMAIL_ALREADY_EXISTS",
            errors={"email": ["An account with this email address already exists."]},
        )

    user = User.objects.create_user(
        email=normalized_email,
        password=password,
        full_name=full_name.strip(),
        base_role=User.BaseRole.STUDENT,
        tutor_status=User.TutorStatus.NONE,
        is_active=True,
    )

    if academic_profile:
        student_id_no = academic_profile["student_id_no"].strip()
        if AcademicProfile.objects.filter(student_id_no=student_id_no).exists():
            raise ConflictError(
                detail="This student ID number is already registered.",
                code="STUDENT_ID_ALREADY_EXISTS",
                errors={"academic_profile": {"student_id_no": ["Already registered."]}},
            )
        AcademicProfile.objects.create(
            user=user,
            student_id_no=student_id_no,
            program=academic_profile["program"].strip(),
            year_of_study=academic_profile["year_of_study"],
            cgpa=academic_profile["cgpa"],
        )

    record_audit_log(
        user=user,
        action="USER_REGISTERED",
        entity_name="User",
        entity_id=user.pk,
        summary=f"Student registered: {user.email}",
        metadata={
            "base_role": user.base_role,
            "has_academic_profile": bool(academic_profile),
        },
    )
    return user


def authenticate_and_login(
    request,
    *,
    email: str,
    password: str,
) -> tuple[User, str | None]:
    """Authenticate an active user and establish a Django session."""
    normalized_email = User.objects.normalize_email(email)
    user = authenticate(request=request, username=normalized_email, password=password)
    if user is None or not user.is_active:
        raise InvalidCredentialsError("Invalid email or password.")

    login(request, user)
    tab_token = issue_tab_token(request)
    return user, tab_token


def logout_user(request) -> None:
    """Flush the authenticated user's session."""
    logout(request)
