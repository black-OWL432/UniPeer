"""Atomic business services for accounts, authentication, and append-only audit logging."""

from __future__ import annotations

from typing import Any

from django.contrib.auth import authenticate, login, logout
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone
from psycopg.errors import UniqueViolation
from rest_framework.exceptions import NotFound

from apps.accounts.models import AcademicProfile, AuditLog, User
from apps.catalog.models import TutorProfile, TutorSubjectOffering
from apps.common.authentication import issue_tab_token
from apps.common.exceptions import (
    ConflictError,
    DomainValidationError,
    InvalidCredentialsError,
)
from apps.diagnostics import selectors as diagnostics_selectors
from apps.scheduling.models import TutoringRequest, TutoringSession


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


def get_auth_me_badges(user: User) -> tuple[dict[str, int], dict[str, int]]:
    """Compute legacy sidebar badges and live role-aware dashboard badges without N+1 queries."""
    now = timezone.now()

    student_upcoming_sessions = 0
    student_pending_requests = 0
    unrated_completed_sessions = 0
    weak_topics = 0

    tutor_incoming_requests = 0
    tutor_upcoming_sessions = 0

    pending_tutor_applications = 0
    pending_subject_offerings = 0
    coordinator_upcoming_sessions = 0

    if user.is_student:
        if user.is_approved_tutor:
            session_counts = TutoringSession.objects.filter(
                Q(student_id=user.pk) | Q(tutor_id=user.pk)
            ).aggregate(
                student_upcoming=Count(
                    "id",
                    filter=Q(
                        student_id=user.pk,
                        status=TutoringSession.Status.SCHEDULED,
                        start_at__gt=now,
                    ),
                ),
                tutor_upcoming=Count(
                    "id",
                    filter=Q(
                        tutor_id=user.pk,
                        status=TutoringSession.Status.SCHEDULED,
                        start_at__gt=now,
                    ),
                ),
                unrated_completed=Count(
                    "id",
                    filter=Q(
                        student_id=user.pk,
                        status=TutoringSession.Status.COMPLETED,
                        evaluation__isnull=True,
                    ),
                ),
            )
            student_upcoming_sessions = session_counts["student_upcoming"]
            tutor_upcoming_sessions = session_counts["tutor_upcoming"]
            unrated_completed_sessions = session_counts["unrated_completed"]

            request_counts = TutoringRequest.objects.filter(
                Q(student_id=user.pk) | Q(tutor_id=user.pk),
                status=TutoringRequest.Status.PENDING,
            ).aggregate(
                student_pending=Count("id", filter=Q(student_id=user.pk)),
                tutor_incoming=Count("id", filter=Q(tutor_id=user.pk)),
            )
            student_pending_requests = request_counts["student_pending"]
            tutor_incoming_requests = request_counts["tutor_incoming"]
        else:
            session_counts = TutoringSession.objects.filter(student_id=user.pk).aggregate(
                student_upcoming=Count(
                    "id",
                    filter=Q(
                        status=TutoringSession.Status.SCHEDULED,
                        start_at__gt=now,
                    ),
                ),
                unrated_completed=Count(
                    "id",
                    filter=Q(
                        status=TutoringSession.Status.COMPLETED,
                        evaluation__isnull=True,
                    ),
                ),
            )
            student_upcoming_sessions = session_counts["student_upcoming"]
            unrated_completed_sessions = session_counts["unrated_completed"]
            student_pending_requests = TutoringRequest.objects.filter(
                student_id=user.pk,
                status=TutoringRequest.Status.PENDING,
            ).count()

        weak_topic_items = diagnostics_selectors.get_student_weak_topics(user.pk)
        weak_topics = sum(
            1 for item in weak_topic_items if item.get("classification", "WEAK") == "WEAK"
        )

    if user.is_coordinator or user.is_system_admin:
        pending_tutor_applications = User.objects.filter(
            base_role=User.BaseRole.STUDENT,
            tutor_status=User.TutorStatus.PENDING,
        ).count()
        pending_subject_offerings = TutorSubjectOffering.objects.filter(
            approval_status=TutorSubjectOffering.ApprovalStatus.PENDING,
        ).count()
        if user.is_coordinator:
            coordinator_upcoming_sessions = TutoringSession.objects.filter(
                status=TutoringSession.Status.SCHEDULED,
                start_at__gt=now,
            ).count()

    legacy_upcoming = (
        student_upcoming_sessions + tutor_upcoming_sessions
        if user.is_student
        else coordinator_upcoming_sessions
    )
    sidebar_badges = {
        "pending_incoming_requests": tutor_incoming_requests,
        "upcoming_sessions": legacy_upcoming,
        "pending_tutor_applications": pending_tutor_applications,
        "pending_offering_reviews": pending_subject_offerings,
    }
    dashboard_badges = {
        "upcoming_sessions": student_upcoming_sessions,
        "pending_requests": student_pending_requests,
        "unrated_completed_sessions": unrated_completed_sessions,
        "weak_topics": weak_topics,
        "incoming_requests": tutor_incoming_requests,
        "tutor_upcoming_sessions": tutor_upcoming_sessions,
        "pending_tutor_applications": pending_tutor_applications,
        "pending_subject_offerings": pending_subject_offerings,
    }
    return sidebar_badges, dashboard_badges


@transaction.atomic
def update_own_profile(
    *,
    user: User,
    full_name: str | None = None,
    academic_profile: dict[str, Any] | None = None,
) -> User:
    """Update the authenticated user's full_name and/or upsert their AcademicProfile."""
    locked_user = User.objects.select_for_update().get(pk=user.pk)

    if full_name is not None:
        cleaned_name = full_name.strip()
        if not cleaned_name:
            raise DomainValidationError(
                detail="Full name cannot be blank.",
                code="VALIDATION_ERROR",
                errors={"full_name": ["Full name cannot be blank."]},
            )
        if locked_user.full_name != cleaned_name:
            locked_user.full_name = cleaned_name
            locked_user.save(update_fields=["full_name", "updated_at"])

    if academic_profile is not None:
        existing_profile = (
            AcademicProfile.objects.select_for_update().filter(user=locked_user).first()
        )
        profile_data = dict(academic_profile)

        if "student_id_no" in profile_data:
            student_id_no = profile_data["student_id_no"].strip()
            if not student_id_no:
                raise DomainValidationError(
                    detail="Student ID number is required.",
                    code="VALIDATION_ERROR",
                    errors={
                        "academic_profile": {"student_id_no": ["Student ID number is required."]}
                    },
                )
            if (
                AcademicProfile.objects.filter(student_id_no=student_id_no)
                .exclude(user_id=locked_user.pk)
                .exists()
            ):
                raise DomainValidationError(
                    detail="This student ID number is already registered.",
                    code="VALIDATION_ERROR",
                    errors={
                        "academic_profile": {
                            "student_id_no": ["This student ID number is already registered."]
                        }
                    },
                )
            profile_data["student_id_no"] = student_id_no

        if "program" in profile_data:
            program = profile_data["program"].strip()
            if not program:
                raise DomainValidationError(
                    detail="Program name is required.",
                    code="VALIDATION_ERROR",
                    errors={"academic_profile": {"program": ["Program name is required."]}},
                )
            profile_data["program"] = program

        if existing_profile is None:
            required_fields = ("student_id_no", "program", "year_of_study", "cgpa")
            missing = [field for field in required_fields if field not in profile_data]
            if missing:
                raise DomainValidationError(
                    detail="All academic profile fields are required when creating a profile.",
                    code="VALIDATION_ERROR",
                    errors={
                        "academic_profile": {
                            field: ["This field is required when creating an academic profile."]
                            for field in missing
                        }
                    },
                )
            try:
                AcademicProfile.objects.create(
                    user=locked_user,
                    student_id_no=profile_data["student_id_no"],
                    program=profile_data["program"],
                    year_of_study=profile_data["year_of_study"],
                    cgpa=profile_data["cgpa"],
                )
            except IntegrityError as exc:
                cause = getattr(exc, "__cause__", None)
                if isinstance(cause, UniqueViolation):
                    raise DomainValidationError(
                        detail="This student ID number is already registered.",
                        code="VALIDATION_ERROR",
                        errors={
                            "academic_profile": {
                                "student_id_no": ["This student ID number is already registered."]
                            }
                        },
                    ) from exc
                raise
        else:
            updated_fields: list[str] = []
            for field in ("student_id_no", "program", "year_of_study", "cgpa"):
                if field in profile_data:
                    new_value = profile_data[field]
                    if getattr(existing_profile, field) != new_value:
                        setattr(existing_profile, field, new_value)
                        updated_fields.append(field)
            if updated_fields:
                updated_fields.append("updated_at")
                try:
                    existing_profile.save(update_fields=updated_fields)
                except IntegrityError as exc:
                    cause = getattr(exc, "__cause__", None)
                    if isinstance(cause, UniqueViolation):
                        raise DomainValidationError(
                            detail="This student ID number is already registered.",
                            code="VALIDATION_ERROR",
                            errors={
                                "academic_profile": {
                                    "student_id_no": [
                                        "This student ID number is already registered."
                                    ]
                                }
                            },
                        ) from exc
                    raise

    return User.objects.select_related("academic_profile").get(pk=locked_user.pk)


def _user_audit_snapshot(user: User) -> dict[str, Any]:
    """Capture structured before/after user fields for append-only audit logs."""
    return {
        "email": user.email,
        "full_name": user.full_name,
        "base_role": user.base_role,
        "tutor_status": user.tutor_status,
        "is_active": user.is_active,
    }


@transaction.atomic
def admin_create_user(
    *,
    actor: User,
    email: str,
    password: str,
    full_name: str,
    base_role: str = User.BaseRole.STUDENT,
    tutor_status: str = User.TutorStatus.NONE,
    is_active: bool = True,
) -> User:
    """Create a user account as System Admin with invariant checks and atomic audit logging."""
    normalized_email = User.objects.normalize_email(email)
    if User.objects.filter(email__iexact=normalized_email).exists():
        raise ConflictError(
            detail="An account with this email address already exists.",
            code="EMAIL_ALREADY_EXISTS",
            errors={"email": ["An account with this email address already exists."]},
        )

    cleaned_name = full_name.strip()
    if not cleaned_name:
        raise DomainValidationError(
            detail="Full name cannot be blank.",
            code="VALIDATION_ERROR",
            errors={"full_name": ["Full name cannot be blank."]},
        )

    if base_role != User.BaseRole.STUDENT and tutor_status != User.TutorStatus.NONE:
        raise DomainValidationError(
            detail="Only STUDENT accounts can have a non-NONE tutor status.",
            code="INVALID_ROLE_TUTOR_STATUS",
            errors={"tutor_status": ["Only STUDENT accounts can have a non-NONE tutor status."]},
        )

    try:
        user = User.objects.create_user(
            email=normalized_email,
            password=password,
            full_name=cleaned_name,
            base_role=base_role,
            tutor_status=tutor_status,
            is_active=is_active,
        )
    except IntegrityError as exc:
        cause = getattr(exc, "__cause__", None)
        if isinstance(cause, UniqueViolation):
            raise ConflictError(
                detail="An account with this email address already exists.",
                code="EMAIL_ALREADY_EXISTS",
                errors={"email": ["An account with this email address already exists."]},
            ) from exc
        raise

    auto_provisioned_tutor_profile = False
    if tutor_status == User.TutorStatus.APPROVED:
        TutorProfile.objects.create(
            user=user,
            max_weekly_hours=4,
            approved_by=actor,
            approved_at=timezone.now(),
        )
        auto_provisioned_tutor_profile = True

    record_audit_log(
        user=actor,
        action="USER_CREATED",
        entity_name="User",
        entity_id=user.pk,
        summary=f"Created user {user.email} ({user.base_role}/{user.tutor_status})",
        metadata={
            "before": None,
            "after": _user_audit_snapshot(user),
            "auto_provisioned_tutor_profile": auto_provisioned_tutor_profile,
        },
    )
    return User.objects.select_related("academic_profile", "tutor_profile").get(pk=user.pk)


@transaction.atomic
def admin_update_user(
    *,
    actor: User,
    user_id: int,
    full_name: str | None = None,
    base_role: str | None = None,
    tutor_status: str | None = None,
    is_active: bool | None = None,
) -> User:
    """Update a user's profile/role/tutor_status/active state with row locks and guardrails."""
    # Lock target and all active admins in deterministic PK order to prevent deadlocks
    # and race conditions on the last-active-admin invariant.
    locked_users = list(
        User.objects.select_for_update()
        .filter(Q(pk=user_id) | Q(base_role=User.BaseRole.ADMIN, is_active=True))
        .order_by("pk")
    )
    target = next((u for u in locked_users if u.pk == user_id), None)
    if target is None:
        raise NotFound("User not found.")

    before_snapshot = _user_audit_snapshot(target)
    before_base_role = target.base_role
    before_tutor_status = target.tutor_status
    before_is_active = target.is_active

    if full_name is not None:
        new_full_name = full_name.strip()
        if not new_full_name:
            raise DomainValidationError(
                detail="Full name cannot be blank.",
                code="VALIDATION_ERROR",
                errors={"full_name": ["Full name cannot be blank."]},
            )
    else:
        new_full_name = target.full_name

    new_base_role = base_role if base_role is not None else target.base_role
    new_is_active = is_active if is_active is not None else target.is_active

    if tutor_status is not None:
        new_tutor_status = tutor_status
    elif new_base_role != User.BaseRole.STUDENT:
        # Changing base_role away from STUDENT automatically clears tutor_status to NONE.
        new_tutor_status = User.TutorStatus.NONE
    else:
        new_tutor_status = target.tutor_status

    if new_base_role != User.BaseRole.STUDENT and new_tutor_status != User.TutorStatus.NONE:
        raise DomainValidationError(
            detail="Only STUDENT accounts can have a non-NONE tutor status.",
            code="INVALID_ROLE_TUTOR_STATUS",
            errors={"tutor_status": ["Only STUDENT accounts can have a non-NONE tutor status."]},
        )

    if target.pk == actor.pk and not new_is_active:
        raise DomainValidationError(
            detail="You cannot deactivate your own account.",
            code="SELF_DEACTIVATION_FORBIDDEN",
            errors={"is_active": ["You cannot deactivate your own account."]},
        )

    if (
        target.pk == actor.pk
        and before_base_role == User.BaseRole.ADMIN
        and new_base_role != User.BaseRole.ADMIN
    ):
        raise DomainValidationError(
            detail="You cannot demote your own System Admin role.",
            code="SELF_DEMOTION_FORBIDDEN",
            errors={"base_role": ["You cannot demote your own System Admin role."]},
        )

    leaving_active_admin = (
        before_base_role == User.BaseRole.ADMIN
        and before_is_active
        and (new_base_role != User.BaseRole.ADMIN or not new_is_active)
    )
    if leaving_active_admin:
        other_active_admins = sum(
            1
            for u in locked_users
            if u.pk != target.pk and u.base_role == User.BaseRole.ADMIN and u.is_active
        )
        if other_active_admins == 0:
            raise DomainValidationError(
                detail="Cannot demote or deactivate the last active System Admin.",
                code="LAST_ACTIVE_ADMIN_FORBIDDEN",
                errors={"base_role": ["At least one active System Admin must remain active."]},
            )

    now = timezone.now()
    updated_fields: list[str] = []
    if target.full_name != new_full_name:
        target.full_name = new_full_name
        updated_fields.append("full_name")
    if target.base_role != new_base_role:
        target.base_role = new_base_role
        updated_fields.append("base_role")
    if target.tutor_status != new_tutor_status:
        target.tutor_status = new_tutor_status
        updated_fields.append("tutor_status")
    if target.is_active != new_is_active:
        target.is_active = new_is_active
        updated_fields.append("is_active")

    if updated_fields:
        updated_fields.append("updated_at")
        target.save(update_fields=updated_fields)

    auto_provisioned_tutor_profile = False
    if (
        before_tutor_status != User.TutorStatus.APPROVED
        and new_tutor_status == User.TutorStatus.APPROVED
    ):
        tutor_profile, created = TutorProfile.objects.get_or_create(
            user=target,
            defaults={
                "max_weekly_hours": 4,
                "approved_by": actor,
                "approved_at": now,
            },
        )
        auto_provisioned_tutor_profile = created
        if not created and tutor_profile.approved_at is None:
            tutor_profile.approved_by = actor
            tutor_profile.approved_at = now
            tutor_profile.save(update_fields=["approved_by", "approved_at", "updated_at"])

    auto_declined_requests = 0
    if (
        before_tutor_status != User.TutorStatus.SUSPENDED
        and new_tutor_status == User.TutorStatus.SUSPENDED
    ):
        auto_declined_requests = TutoringRequest.objects.filter(
            tutor_id=target.pk,
            status=TutoringRequest.Status.PENDING,
        ).update(
            status=TutoringRequest.Status.DECLINED,
            decision_reason="Tutor suspended by administrator.",
            updated_at=now,
        )

    if updated_fields:
        if before_is_active and not new_is_active:
            action = "USER_DEACTIVATED"
            summary = f"Deactivated user account {target.email}"
        elif not before_is_active and new_is_active:
            action = "USER_REACTIVATED"
            summary = f"Reactivated user account {target.email}"
        elif (
            before_tutor_status != User.TutorStatus.SUSPENDED
            and new_tutor_status == User.TutorStatus.SUSPENDED
        ):
            action = "TUTOR_SUSPENDED"
            summary = f"Suspended peer tutor {target.email}"
        elif before_base_role != new_base_role or before_tutor_status != new_tutor_status:
            action = "ROLE_CHANGED"
            summary = (
                f"Updated role/tutor status for {target.email}: "
                f"{before_base_role}/{before_tutor_status} -> "
                f"{new_base_role}/{new_tutor_status}"
            )
        else:
            action = "USER_UPDATED"
            summary = f"Updated user account {target.email}"

        metadata: dict[str, Any] = {
            "before": before_snapshot,
            "after": _user_audit_snapshot(target),
        }
        if auto_provisioned_tutor_profile:
            metadata["auto_provisioned_tutor_profile"] = True
        if auto_declined_requests:
            metadata["auto_declined_pending_requests"] = auto_declined_requests

        record_audit_log(
            user=actor,
            action=action,
            entity_name="User",
            entity_id=target.pk,
            summary=summary,
            metadata=metadata,
        )

    return User.objects.select_related("academic_profile", "tutor_profile").get(pk=target.pk)
