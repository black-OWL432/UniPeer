"""Atomic business services for catalog CRUD, tutor onboarding, offerings, and reviews."""

from __future__ import annotations

from typing import Any

from django.db import transaction
from django.db.models import Prefetch
from django.db.models.deletion import ProtectedError
from django.utils import timezone
from rest_framework.exceptions import NotFound

from apps.accounts.models import AcademicProfile, User
from apps.accounts.services import record_audit_log
from apps.catalog.models import Subject, Topic, TutorProfile, TutorSubjectOffering
from apps.common.exceptions import ConflictError, DomainValidationError, ProtectedResourceError
from apps.scheduling.models import TutoringRequest, TutoringSession


def _subject_snapshot(subject: Subject) -> dict[str, Any]:
    return {
        "id": subject.pk,
        "code": subject.code,
        "title": subject.title,
        "department": subject.department,
        "is_active": subject.is_active,
    }


def _topic_snapshot(topic: Topic) -> dict[str, Any]:
    return {
        "id": topic.pk,
        "subject_id": topic.subject_id,
        "name": topic.name,
        "difficulty": topic.difficulty,
    }


def _offering_snapshot(offering: TutorSubjectOffering) -> dict[str, Any]:
    return {
        "id": offering.pk,
        "tutor_id": offering.tutor_id,
        "subject_id": offering.subject_id,
        "achieved_grade": offering.achieved_grade,
        "approval_status": offering.approval_status,
        "reviewed_by_id": offering.reviewed_by_id,
        "reviewed_at": offering.reviewed_at.isoformat() if offering.reviewed_at else None,
        "review_reason": offering.review_reason,
    }


def _tutor_review_snapshot(
    user: User,
    profile: TutorProfile,
    offerings: list[TutorSubjectOffering],
) -> dict[str, Any]:
    return {
        "user_id": user.pk,
        "tutor_status": user.tutor_status,
        "approved_by_id": profile.approved_by_id,
        "approved_at": profile.approved_at.isoformat() if profile.approved_at else None,
        "review_reason": profile.review_reason,
        "offerings": [
            {
                "id": offering.pk,
                "subject_id": offering.subject_id,
                "approval_status": offering.approval_status,
                "review_reason": offering.review_reason,
            }
            for offering in offerings
        ],
    }


def _fetch_user_with_tutor_details(user_id: int) -> User:
    return (
        User.objects.select_related("academic_profile", "tutor_profile")
        .prefetch_related(
            Prefetch(
                "tutor_profile__subject_offerings",
                queryset=TutorSubjectOffering.objects.select_related("subject").order_by(
                    "subject__code", "id"
                ),
            )
        )
        .get(pk=user_id)
    )


# ---------------------------------------------------------------------------
# Subject & Topic Catalog CRUD
# ---------------------------------------------------------------------------


@transaction.atomic
def create_subject(
    *,
    actor: User,
    code: str,
    title: str,
    department: str,
    is_active: bool = True,
) -> Subject:
    """Create a normalized Subject and append a SUBJECT_CREATED audit log atomically."""
    normalized_code = code.strip().upper()
    cleaned_title = title.strip()
    cleaned_department = department.strip()

    if not normalized_code:
        raise DomainValidationError(
            detail="Subject code cannot be blank.",
            errors={"code": ["Subject code cannot be blank."]},
        )
    if Subject.objects.filter(code__iexact=normalized_code).exists():
        raise DomainValidationError(
            detail="A subject with this code already exists.",
            errors={"code": ["A subject with this code already exists."]},
        )

    subject = Subject.objects.create(
        code=normalized_code,
        title=cleaned_title,
        department=cleaned_department,
        is_active=is_active,
    )

    record_audit_log(
        user=actor,
        action="SUBJECT_CREATED",
        entity_name="Subject",
        entity_id=subject.pk,
        summary=f"Created subject {subject.code} - {subject.title}",
        metadata={
            "before": None,
            "after": _subject_snapshot(subject),
        },
    )
    return subject


@transaction.atomic
def update_subject(
    *,
    actor: User,
    subject: Subject,
    data: dict[str, Any],
) -> Subject:
    """Partially update a Subject and record before/after values in AuditLog atomically."""
    locked = Subject.objects.select_for_update().get(pk=subject.pk)
    before = _subject_snapshot(locked)

    update_fields: list[str] = []

    if "code" in data:
        normalized_code = data["code"].strip().upper()
        if not normalized_code:
            raise DomainValidationError(
                detail="Subject code cannot be blank.",
                errors={"code": ["Subject code cannot be blank."]},
            )
        if Subject.objects.filter(code__iexact=normalized_code).exclude(pk=locked.pk).exists():
            raise DomainValidationError(
                detail="A subject with this code already exists.",
                errors={"code": ["A subject with this code already exists."]},
            )
        locked.code = normalized_code
        update_fields.append("code")

    if "title" in data:
        cleaned_title = data["title"].strip()
        if not cleaned_title:
            raise DomainValidationError(
                detail="Subject title cannot be blank.",
                errors={"title": ["Subject title cannot be blank."]},
            )
        locked.title = cleaned_title
        update_fields.append("title")

    if "department" in data:
        cleaned_department = data["department"].strip()
        if not cleaned_department:
            raise DomainValidationError(
                detail="Department cannot be blank.",
                errors={"department": ["Department cannot be blank."]},
            )
        locked.department = cleaned_department
        update_fields.append("department")

    if "is_active" in data:
        locked.is_active = bool(data["is_active"])
        update_fields.append("is_active")

    if update_fields:
        locked.save(update_fields=update_fields)

    after = _subject_snapshot(locked)
    record_audit_log(
        user=actor,
        action="SUBJECT_UPDATED",
        entity_name="Subject",
        entity_id=locked.pk,
        summary=f"Updated subject {locked.code}",
        metadata={
            "before": before,
            "after": after,
        },
    )
    return locked


@transaction.atomic
def delete_subject(*, actor: User, subject: Subject) -> None:
    """Delete an unreferenced Subject or raise 409 RESOURCE_IN_USE listing blockers (UC-25)."""
    locked = Subject.objects.select_for_update().get(pk=subject.pk)

    blocker_specs = (
        ("topics", "topic", locked.topics.count()),
        ("tutor_offerings", "tutorsubjectoffering", locked.tutor_offerings.count()),
        ("diagnostic_quizzes", "diagnosticquiz", locked.diagnostic_quizzes.count()),
        ("tutoring_requests", "tutoringrequest", locked.tutoring_requests.count()),
    )
    blockers = {key: count for key, _, count in blocker_specs if count > 0}
    referenced_by = sorted(model_name for _, model_name, count in blocker_specs if count > 0)

    if blockers:
        summary_parts = ", ".join(f"{name} ({count})" for name, count in blockers.items())
        raise ProtectedResourceError(
            detail=(
                f"Cannot delete subject '{locked.code}' because it is referenced by "
                f"existing records: {summary_parts}."
            ),
            code="RESOURCE_IN_USE",
            errors={
                "blockers": blockers,
                "referenced_by": referenced_by,
            },
        )

    before = _subject_snapshot(locked)
    subject_id = locked.pk
    subject_code = locked.code

    try:
        locked.delete()
    except ProtectedError as exc:
        protected_models = sorted({obj._meta.model_name for obj in exc.protected_objects})
        raise ProtectedResourceError(
            detail=(
                f"Cannot delete subject '{subject_code}' because it is referenced by "
                "existing records."
            ),
            code="RESOURCE_IN_USE",
            errors={
                "blockers": {model: 1 for model in protected_models},
                "referenced_by": protected_models,
            },
        ) from exc

    record_audit_log(
        user=actor,
        action="SUBJECT_DELETED",
        entity_name="Subject",
        entity_id=subject_id,
        summary=f"Deleted subject {subject_code}",
        metadata={
            "before": before,
            "after": None,
        },
    )


@transaction.atomic
def create_topic(
    *,
    actor: User,
    subject: Subject,
    name: str,
    difficulty: str = Topic.Difficulty.MEDIUM,
) -> Topic:
    """Create a Topic under a Subject and append a TOPIC_CREATED audit log atomically."""
    locked_subject = Subject.objects.select_for_update().get(pk=subject.pk)
    cleaned_name = name.strip()

    if not cleaned_name:
        raise DomainValidationError(
            detail="Topic name cannot be blank.",
            errors={"name": ["Topic name cannot be blank."]},
        )
    if Topic.objects.filter(subject=locked_subject, name__iexact=cleaned_name).exists():
        raise DomainValidationError(
            detail="A topic with this name already exists under this subject.",
            errors={"name": ["A topic with this name already exists under this subject."]},
        )

    topic = Topic.objects.create(
        subject=locked_subject,
        name=cleaned_name,
        difficulty=difficulty,
    )

    record_audit_log(
        user=actor,
        action="TOPIC_CREATED",
        entity_name="Topic",
        entity_id=topic.pk,
        summary=f"Created topic '{topic.name}' under {locked_subject.code}",
        metadata={
            "before": None,
            "after": _topic_snapshot(topic),
        },
    )
    return topic


@transaction.atomic
def update_topic(
    *,
    actor: User,
    topic: Topic,
    data: dict[str, Any],
) -> Topic:
    """Partially update a Topic and record before/after values in AuditLog atomically."""
    locked = (
        Topic.objects.select_for_update(of=("self",)).select_related("subject").get(pk=topic.pk)
    )
    before = _topic_snapshot(locked)

    update_fields: list[str] = []

    if "name" in data:
        cleaned_name = data["name"].strip()
        if not cleaned_name:
            raise DomainValidationError(
                detail="Topic name cannot be blank.",
                errors={"name": ["Topic name cannot be blank."]},
            )
        if (
            Topic.objects.filter(subject_id=locked.subject_id, name__iexact=cleaned_name)
            .exclude(pk=locked.pk)
            .exists()
        ):
            raise DomainValidationError(
                detail="A topic with this name already exists under this subject.",
                errors={"name": ["A topic with this name already exists under this subject."]},
            )
        locked.name = cleaned_name
        update_fields.append("name")

    if "difficulty" in data:
        locked.difficulty = data["difficulty"]
        update_fields.append("difficulty")

    if update_fields:
        locked.save(update_fields=update_fields)

    after = _topic_snapshot(locked)
    record_audit_log(
        user=actor,
        action="TOPIC_UPDATED",
        entity_name="Topic",
        entity_id=locked.pk,
        summary=f"Updated topic '{locked.name}' under {locked.subject.code}",
        metadata={
            "before": before,
            "after": after,
        },
    )
    return locked


@transaction.atomic
def delete_topic(*, actor: User, topic: Topic) -> None:
    """Delete an unreferenced Topic or raise 409 RESOURCE_IN_USE listing blockers (UC-25)."""
    locked = (
        Topic.objects.select_for_update(of=("self",)).select_related("subject").get(pk=topic.pk)
    )

    quiz_questions_count = locked.quiz_questions.count()
    if quiz_questions_count > 0:
        raise ProtectedResourceError(
            detail=(
                f"Cannot delete topic '{locked.name}' because it is referenced by "
                f"existing records: quiz_questions ({quiz_questions_count})."
            ),
            code="RESOURCE_IN_USE",
            errors={
                "blockers": {"quiz_questions": quiz_questions_count},
                "referenced_by": ["quizquestion"],
            },
        )

    before = _topic_snapshot(locked)
    topic_id = locked.pk
    topic_name = locked.name
    subject_code = locked.subject.code

    try:
        locked.delete()
    except ProtectedError as exc:
        protected_models = sorted({obj._meta.model_name for obj in exc.protected_objects})
        raise ProtectedResourceError(
            detail=(
                f"Cannot delete topic '{topic_name}' because it is referenced by existing records."
            ),
            code="RESOURCE_IN_USE",
            errors={
                "blockers": {model: 1 for model in protected_models},
                "referenced_by": protected_models,
            },
        ) from exc

    record_audit_log(
        user=actor,
        action="TOPIC_DELETED",
        entity_name="Topic",
        entity_id=topic_id,
        summary=f"Deleted topic '{topic_name}' under {subject_code}",
        metadata={
            "before": before,
            "after": None,
        },
    )


# ---------------------------------------------------------------------------
# Tutor Self-Service Onboarding & Offerings
# ---------------------------------------------------------------------------


@transaction.atomic
def apply_as_tutor(
    *,
    user: User,
    bio: str,
    statement: str,
    max_weekly_hours: int,
    offerings: list[dict[str, Any]],
) -> User:
    """Submit or revise a student's peer tutor application atomically (UC-05)."""
    locked_user = User.objects.select_for_update().get(pk=user.pk)

    if locked_user.base_role != User.BaseRole.STUDENT:
        raise ConflictError(
            detail="Only student accounts can apply as peer tutors.",
            code="INVALID_ROLE",
        )

    if locked_user.tutor_status == User.TutorStatus.PENDING:
        raise ConflictError(
            detail="You already have a pending tutor application under review.",
            code="TUTOR_APPLICATION_ALREADY_PENDING",
        )
    if locked_user.tutor_status == User.TutorStatus.APPROVED:
        raise ConflictError(
            detail="You are already an approved peer tutor.",
            code="ALREADY_APPROVED_TUTOR",
        )
    if locked_user.tutor_status == User.TutorStatus.SUSPENDED:
        raise ConflictError(
            detail="Suspended tutor accounts cannot submit a new application.",
            code="TUTOR_ACCOUNT_SUSPENDED",
        )

    academic_profile = AcademicProfile.objects.filter(user_id=locked_user.pk).first()
    if (
        academic_profile is None
        or not (academic_profile.student_id_no or "").strip()
        or not (academic_profile.program or "").strip()
        or academic_profile.year_of_study is None
        or academic_profile.cgpa is None
    ):
        raise DomainValidationError(
            detail="A completed academic profile is required before applying as a peer tutor.",
            code="ACADEMIC_PROFILE_REQUIRED",
            errors={"academic_profile": ["Complete your academic profile before applying."]},
        )

    cleaned_bio = bio.strip()
    cleaned_statement = statement.strip()
    if not cleaned_bio:
        raise DomainValidationError(
            detail="Bio cannot be blank.",
            errors={"bio": ["Bio cannot be blank."]},
        )
    if not cleaned_statement:
        raise DomainValidationError(
            detail="Tutoring statement cannot be blank.",
            errors={"statement": ["Tutoring statement cannot be blank."]},
        )
    if not (1 <= max_weekly_hours <= 20):
        raise DomainValidationError(
            detail="max_weekly_hours must be between 1 and 20.",
            errors={"max_weekly_hours": ["Must be between 1 and 20."]},
        )
    if not offerings:
        raise DomainValidationError(
            detail="At least one subject offering is required.",
            errors={"offerings": ["At least one subject offering is required."]},
        )

    subject_ids: list[int] = []
    seen_ids: set[int] = set()
    for item in offerings:
        sid = item["subject_id"]
        if sid in seen_ids:
            raise DomainValidationError(
                detail="Duplicate subjects are not allowed in offerings.",
                errors={"offerings": ["Duplicate subjects are not allowed in offerings."]},
            )
        seen_ids.add(sid)
        subject_ids.append(sid)

    subjects_by_id = Subject.objects.in_bulk(subject_ids)
    missing_ids = [sid for sid in subject_ids if sid not in subjects_by_id]
    if missing_ids:
        raise DomainValidationError(
            detail=f"Unknown subject_id(s): {missing_ids}.",
            errors={"offerings": [f"Unknown subject_id(s): {missing_ids}."]},
        )

    inactive_codes = [
        subjects_by_id[sid].code for sid in subject_ids if not subjects_by_id[sid].is_active
    ]
    if inactive_codes:
        raise DomainValidationError(
            detail=f"Inactive subjects cannot be offered: {', '.join(inactive_codes)}.",
            errors={
                "offerings": [
                    f"Only active subjects can be offered (inactive: {', '.join(inactive_codes)})."
                ]
            },
        )

    previous_status = locked_user.tutor_status
    tutor_profile = TutorProfile.objects.select_for_update().filter(user=locked_user).first()
    if tutor_profile is None:
        tutor_profile = TutorProfile.objects.create(
            user=locked_user,
            bio=cleaned_bio,
            statement=cleaned_statement,
            max_weekly_hours=max_weekly_hours,
        )
    else:
        tutor_profile.bio = cleaned_bio
        tutor_profile.statement = cleaned_statement
        tutor_profile.max_weekly_hours = max_weekly_hours
        tutor_profile.approved_by = None
        tutor_profile.approved_at = None
        tutor_profile.review_reason = ""
        tutor_profile.save(
            update_fields=[
                "bio",
                "statement",
                "max_weekly_hours",
                "approved_by",
                "approved_at",
                "review_reason",
                "updated_at",
            ]
        )

    existing_offerings = {
        offering.subject_id: offering
        for offering in TutorSubjectOffering.objects.select_for_update().filter(tutor=tutor_profile)
    }

    stale_pks = [
        offering.pk
        for sid, offering in existing_offerings.items()
        if sid not in seen_ids
        and offering.approval_status != TutorSubjectOffering.ApprovalStatus.APPROVED
    ]
    if stale_pks:
        TutorSubjectOffering.objects.filter(pk__in=stale_pks).delete()

    for item in offerings:
        sid = item["subject_id"]
        grade = item["achieved_grade"]
        if sid in existing_offerings:
            offering = existing_offerings[sid]
            offering.achieved_grade = grade
            offering.approval_status = TutorSubjectOffering.ApprovalStatus.PENDING
            offering.reviewed_by = None
            offering.reviewed_at = None
            offering.review_reason = ""
            offering.save(
                update_fields=[
                    "achieved_grade",
                    "approval_status",
                    "reviewed_by",
                    "reviewed_at",
                    "review_reason",
                ]
            )
        else:
            TutorSubjectOffering.objects.create(
                tutor=tutor_profile,
                subject=subjects_by_id[sid],
                achieved_grade=grade,
                approval_status=TutorSubjectOffering.ApprovalStatus.PENDING,
            )

    locked_user.tutor_status = User.TutorStatus.PENDING
    locked_user.save(update_fields=["tutor_status", "updated_at"])

    record_audit_log(
        user=locked_user,
        action="TUTOR_APPLICATION_SUBMITTED",
        entity_name="TutorProfile",
        entity_id=locked_user.pk,
        summary=f"Tutor application submitted by {locked_user.email}",
        metadata={
            "previous_status": previous_status,
            "tutor_status": locked_user.tutor_status,
            "subject_ids": subject_ids,
        },
    )

    return _fetch_user_with_tutor_details(locked_user.pk)


@transaction.atomic
def update_tutor_profile(*, user: User, data: dict[str, Any]) -> User:
    """Update an approved tutor's bio, statement, and/or max_weekly_hours."""
    locked_user = User.objects.select_for_update().get(pk=user.pk)
    if not locked_user.is_approved_tutor:
        raise ConflictError(
            detail="Only approved peer tutors can update their tutor profile.",
            code="NOT_APPROVED_TUTOR",
        )

    tutor_profile = TutorProfile.objects.select_for_update().filter(user=locked_user).first()
    if tutor_profile is None:
        tutor_profile = TutorProfile.objects.create(user=locked_user)

    update_fields: list[str] = []

    if "bio" in data:
        cleaned_bio = data["bio"].strip()
        if not cleaned_bio:
            raise DomainValidationError(
                detail="Bio cannot be blank.",
                errors={"bio": ["Bio cannot be blank."]},
            )
        tutor_profile.bio = cleaned_bio
        update_fields.append("bio")

    if "statement" in data:
        cleaned_statement = data["statement"].strip()
        if not cleaned_statement:
            raise DomainValidationError(
                detail="Tutoring statement cannot be blank.",
                errors={"statement": ["Tutoring statement cannot be blank."]},
            )
        tutor_profile.statement = cleaned_statement
        update_fields.append("statement")

    if "max_weekly_hours" in data:
        hours = data["max_weekly_hours"]
        if not (1 <= hours <= 20):
            raise DomainValidationError(
                detail="max_weekly_hours must be between 1 and 20.",
                errors={"max_weekly_hours": ["Must be between 1 and 20."]},
            )
        tutor_profile.max_weekly_hours = hours
        update_fields.append("max_weekly_hours")

    if update_fields:
        update_fields.append("updated_at")
        tutor_profile.save(update_fields=update_fields)

    return _fetch_user_with_tutor_details(locked_user.pk)


@transaction.atomic
def create_tutor_offering(
    *,
    user: User,
    subject_id: int,
    achieved_grade: str,
) -> TutorSubjectOffering:
    """Submit an additional PENDING subject offering for an approved peer tutor."""
    locked_user = User.objects.select_for_update().get(pk=user.pk)
    if not locked_user.is_approved_tutor:
        raise ConflictError(
            detail="Only approved peer tutors can submit additional subject offerings.",
            code="NOT_APPROVED_TUTOR",
        )

    tutor_profile = TutorProfile.objects.select_for_update().filter(user=locked_user).first()
    if tutor_profile is None:
        tutor_profile = TutorProfile.objects.create(user=locked_user)

    subject = Subject.objects.filter(pk=subject_id).first()
    if subject is None:
        raise DomainValidationError(
            detail="Selected subject does not exist.",
            errors={"subject_id": ["Selected subject does not exist."]},
        )
    if not subject.is_active:
        raise DomainValidationError(
            detail=f"Subject '{subject.code}' is inactive and cannot be offered.",
            errors={"subject_id": [f"Subject '{subject.code}' is not active."]},
        )

    if TutorSubjectOffering.objects.filter(tutor=tutor_profile, subject=subject).exists():
        raise ConflictError(
            detail=f"You already have an offering for subject '{subject.code}'.",
            code="OFFERING_ALREADY_EXISTS",
            errors={"subject_id": [f"An offering for subject '{subject.code}' already exists."]},
        )

    offering = TutorSubjectOffering.objects.create(
        tutor=tutor_profile,
        subject=subject,
        achieved_grade=achieved_grade,
        approval_status=TutorSubjectOffering.ApprovalStatus.PENDING,
    )
    return TutorSubjectOffering.objects.select_related("subject").get(pk=offering.pk)


@transaction.atomic
def delete_tutor_offering(*, user: User, offering_id: int) -> None:
    """Delete an approved tutor's own subject offering unless active scheduled sessions exist."""
    offering = (
        TutorSubjectOffering.objects.select_for_update(of=("self",))
        .select_related("subject")
        .filter(pk=offering_id, tutor_id=user.pk)
        .first()
    )
    if offering is None:
        raise NotFound("Tutor subject offering not found.")

    active_sessions_count = TutoringSession.objects.filter(
        tutor_id=offering.tutor_id,
        request__subject_id=offering.subject_id,
        status=TutoringSession.Status.SCHEDULED,
    ).count()
    if active_sessions_count > 0:
        raise ProtectedResourceError(
            detail=(
                f"Cannot delete subject offering '{offering.subject.code}' while "
                f"{active_sessions_count} active scheduled session(s) exist."
            ),
            code="RESOURCE_IN_USE",
            errors={
                "blockers": {"scheduled_sessions": active_sessions_count},
                "referenced_by": ["tutoringsession"],
            },
        )

    offering.delete()


# ---------------------------------------------------------------------------
# Coordinator Tutor & Offering Review Workflows (UC-15, UC-16)
# ---------------------------------------------------------------------------


@transaction.atomic
def review_tutor(
    *,
    actor: User,
    user_id: int,
    action: str,
    reason: str = "",
    approve_all_pending_offerings: bool = False,
    approved_offering_ids: list[int] | None = None,
    rejected_offerings: list[dict[str, Any]] | None = None,
) -> User:
    """Execute an atomic, row-locked tutor review transition (APPROVE/REJECT/SUSPEND/REACTIVATE)."""
    try:
        target_user = User.objects.select_for_update().get(pk=user_id)
    except User.DoesNotExist as exc:
        raise NotFound("Target user not found.") from exc

    if target_user.base_role != User.BaseRole.STUDENT:
        raise ConflictError(
            detail="Only student accounts can undergo tutor review.",
            code="INVALID_TUTOR_TARGET",
        )

    tutor_profile = TutorProfile.objects.select_for_update().filter(user=target_user).first()
    if tutor_profile is None:
        raise ConflictError(
            detail="Target student does not have a tutor profile to review.",
            code="TUTOR_PROFILE_NOT_FOUND",
        )

    locked_offerings = list(
        TutorSubjectOffering.objects.select_for_update(of=("self",))
        .select_related("subject")
        .filter(tutor=tutor_profile)
        .order_by("id")
    )
    before = _tutor_review_snapshot(target_user, tutor_profile, locked_offerings)

    cleaned_reason = (reason or "").strip()
    now = timezone.now()

    if action == "APPROVE":
        if target_user.tutor_status != User.TutorStatus.PENDING:
            raise ConflictError(
                detail=(
                    f"Cannot approve tutor from status '{target_user.tutor_status}'. "
                    "Expected 'PENDING'."
                ),
                code="INVALID_STATUS_TRANSITION",
            )
        if not target_user.is_active:
            raise ConflictError(
                detail="Cannot approve an inactive user account as a peer tutor.",
                code="INACTIVE_USER",
            )

        offerings_by_id = {offering.pk: offering for offering in locked_offerings}
        approved_ids_input = list(approved_offering_ids or [])
        rejected_items_input = list(rejected_offerings or [])

        rejected_map: dict[int, str] = {}
        for item in rejected_items_input:
            oid = item["offering_id"]
            item_reason = (item.get("reason") or "").strip()
            if not item_reason:
                raise DomainValidationError(
                    detail="A non-blank reason is required for each rejected offering.",
                    errors={"rejected_offerings": ["Rejection reason cannot be blank."]},
                )
            if oid in rejected_map:
                raise DomainValidationError(
                    detail=f"Duplicate offering_id {oid} in rejected_offerings.",
                    errors={"rejected_offerings": [f"Duplicate offering_id {oid}."]},
                )
            if oid not in offerings_by_id:
                raise DomainValidationError(
                    detail=f"Offering {oid} does not belong to this tutor.",
                    errors={"rejected_offerings": [f"Offering {oid} does not belong to tutor."]},
                )
            if offerings_by_id[oid].approval_status != TutorSubjectOffering.ApprovalStatus.PENDING:
                raise ConflictError(
                    detail=f"Offering {oid} is not in PENDING status and cannot be rejected.",
                    code="OFFERING_NOT_PENDING",
                )
            rejected_map[oid] = item_reason

        ids_to_approve: set[int] = set()
        for oid in approved_ids_input:
            if oid in rejected_map:
                raise DomainValidationError(
                    detail="An offering cannot be both approved and rejected.",
                    errors={
                        "approved_offering_ids": [
                            f"Offering {oid} appears in both approved and rejected lists."
                        ]
                    },
                )
            if oid not in offerings_by_id:
                raise DomainValidationError(
                    detail=f"Offering {oid} does not belong to this tutor.",
                    errors={"approved_offering_ids": [f"Offering {oid} does not belong to tutor."]},
                )
            offering = offerings_by_id[oid]
            if offering.approval_status == TutorSubjectOffering.ApprovalStatus.REJECTED:
                raise ConflictError(
                    detail=f"Offering {oid} was already rejected and cannot be approved.",
                    code="OFFERING_NOT_PENDING",
                )
            if offering.approval_status == TutorSubjectOffering.ApprovalStatus.PENDING:
                ids_to_approve.add(oid)

        if approve_all_pending_offerings:
            for offering in locked_offerings:
                if (
                    offering.approval_status == TutorSubjectOffering.ApprovalStatus.PENDING
                    and offering.pk not in rejected_map
                ):
                    ids_to_approve.add(offering.pk)

        resulting_approved_ids = {
            offering.pk
            for offering in locked_offerings
            if offering.approval_status == TutorSubjectOffering.ApprovalStatus.APPROVED
            and offering.pk not in rejected_map
        } | ids_to_approve

        if not resulting_approved_ids:
            raise DomainValidationError(
                detail="At least one subject offering must be approved to approve a tutor.",
                code="NO_APPROVED_OFFERINGS",
                errors={
                    "approved_offering_ids": [
                        "Approve at least one subject offering (or set "
                        "approve_all_pending_offerings=true)."
                    ]
                },
            )

        for oid in sorted(ids_to_approve):
            offering = offerings_by_id[oid]
            offering.approval_status = TutorSubjectOffering.ApprovalStatus.APPROVED
            offering.reviewed_by = actor
            offering.reviewed_at = now
            offering.review_reason = cleaned_reason
            offering.save(
                update_fields=["approval_status", "reviewed_by", "reviewed_at", "review_reason"]
            )

        for oid, rej_reason in rejected_map.items():
            offering = offerings_by_id[oid]
            offering.approval_status = TutorSubjectOffering.ApprovalStatus.REJECTED
            offering.reviewed_by = actor
            offering.reviewed_at = now
            offering.review_reason = rej_reason
            offering.save(
                update_fields=["approval_status", "reviewed_by", "reviewed_at", "review_reason"]
            )

        tutor_profile.approved_by = actor
        tutor_profile.approved_at = now
        tutor_profile.review_reason = cleaned_reason
        tutor_profile.save(
            update_fields=["approved_by", "approved_at", "review_reason", "updated_at"]
        )

        target_user.tutor_status = User.TutorStatus.APPROVED
        target_user.save(update_fields=["tutor_status", "updated_at"])

        after = _tutor_review_snapshot(target_user, tutor_profile, locked_offerings)
        record_audit_log(
            user=actor,
            action="TUTOR_APPROVED",
            entity_name="TutorProfile",
            entity_id=target_user.pk,
            summary=f"Approved peer tutor {target_user.email}",
            metadata={
                "before": before,
                "after": after,
                "reason": cleaned_reason,
                "approved_offering_ids": sorted(resulting_approved_ids),
                "rejected_offering_ids": sorted(rejected_map.keys()),
            },
        )

    elif action == "REJECT":
        if target_user.tutor_status != User.TutorStatus.PENDING:
            raise ConflictError(
                detail=(
                    f"Cannot reject tutor from status '{target_user.tutor_status}'. "
                    "Expected 'PENDING'."
                ),
                code="INVALID_STATUS_TRANSITION",
            )
        if not cleaned_reason:
            raise DomainValidationError(
                detail="A non-blank reason is required when rejecting a tutor application.",
                errors={"reason": ["A non-blank reason is required when rejecting."]},
            )

        for offering in locked_offerings:
            if offering.approval_status == TutorSubjectOffering.ApprovalStatus.PENDING:
                offering.approval_status = TutorSubjectOffering.ApprovalStatus.REJECTED
                offering.reviewed_by = actor
                offering.reviewed_at = now
                offering.review_reason = cleaned_reason
                offering.save(
                    update_fields=[
                        "approval_status",
                        "reviewed_by",
                        "reviewed_at",
                        "review_reason",
                    ]
                )

        tutor_profile.approved_by = None
        tutor_profile.approved_at = None
        tutor_profile.review_reason = cleaned_reason
        tutor_profile.save(
            update_fields=["approved_by", "approved_at", "review_reason", "updated_at"]
        )

        target_user.tutor_status = User.TutorStatus.REJECTED
        target_user.save(update_fields=["tutor_status", "updated_at"])

        after = _tutor_review_snapshot(target_user, tutor_profile, locked_offerings)
        record_audit_log(
            user=actor,
            action="TUTOR_REJECTED",
            entity_name="TutorProfile",
            entity_id=target_user.pk,
            summary=f"Rejected tutor application for {target_user.email}",
            metadata={
                "before": before,
                "after": after,
                "reason": cleaned_reason,
            },
        )

    elif action == "SUSPEND":
        if target_user.tutor_status != User.TutorStatus.APPROVED:
            raise ConflictError(
                detail=(
                    f"Cannot suspend tutor from status '{target_user.tutor_status}'. "
                    "Expected 'APPROVED'."
                ),
                code="INVALID_STATUS_TRANSITION",
            )
        if not cleaned_reason:
            raise DomainValidationError(
                detail="A non-blank reason is required when suspending a tutor.",
                errors={"reason": ["A non-blank reason is required when suspending."]},
            )

        auto_declined_count = TutoringRequest.objects.filter(
            tutor=tutor_profile,
            status=TutoringRequest.Status.PENDING,
        ).update(
            status=TutoringRequest.Status.DECLINED,
            decision_reason="Tutor suspended by coordinator.",
            updated_at=now,
        )

        tutor_profile.review_reason = cleaned_reason
        tutor_profile.save(update_fields=["review_reason", "updated_at"])

        target_user.tutor_status = User.TutorStatus.SUSPENDED
        target_user.save(update_fields=["tutor_status", "updated_at"])

        after = _tutor_review_snapshot(target_user, tutor_profile, locked_offerings)
        record_audit_log(
            user=actor,
            action="TUTOR_SUSPENDED",
            entity_name="TutorProfile",
            entity_id=target_user.pk,
            summary=f"Suspended peer tutor {target_user.email}",
            metadata={
                "before": before,
                "after": after,
                "reason": cleaned_reason,
                "auto_declined_requests": auto_declined_count,
            },
        )

    elif action == "REACTIVATE":
        if target_user.tutor_status != User.TutorStatus.SUSPENDED:
            raise ConflictError(
                detail=(
                    f"Cannot reactivate tutor from status '{target_user.tutor_status}'. "
                    "Expected 'SUSPENDED'."
                ),
                code="INVALID_STATUS_TRANSITION",
            )
        if not target_user.is_active:
            raise ConflictError(
                detail="Cannot reactivate tutor capability for an inactive user account.",
                code="INACTIVE_USER",
            )

        tutor_profile.review_reason = cleaned_reason
        tutor_profile.save(update_fields=["review_reason", "updated_at"])

        target_user.tutor_status = User.TutorStatus.APPROVED
        target_user.save(update_fields=["tutor_status", "updated_at"])

        after = _tutor_review_snapshot(target_user, tutor_profile, locked_offerings)
        record_audit_log(
            user=actor,
            action="TUTOR_REACTIVATED",
            entity_name="TutorProfile",
            entity_id=target_user.pk,
            summary=f"Reactivated peer tutor {target_user.email}",
            metadata={
                "before": before,
                "after": after,
                "reason": cleaned_reason,
            },
        )

    else:
        raise DomainValidationError(
            detail=f"Unsupported review action '{action}'.",
            errors={"action": [f"Unsupported review action '{action}'."]},
        )

    return _fetch_user_with_tutor_details(target_user.pk)


@transaction.atomic
def review_offering(
    *,
    actor: User,
    offering_id: int,
    approval_status: str,
    reason: str = "",
) -> TutorSubjectOffering:
    """Approve or reject a PENDING tutor subject offering atomically with row locking (UC-16)."""
    tutor_id = (
        TutorSubjectOffering.objects.filter(pk=offering_id)
        .values_list("tutor_id", flat=True)
        .first()
    )
    if tutor_id is None:
        raise NotFound("Tutor subject offering not found.")

    # Acquire locks in consistent order (User -> TutorProfile -> TutorSubjectOffering)
    tutor_user = User.objects.select_for_update().get(pk=tutor_id)
    TutorProfile.objects.select_for_update().filter(user_id=tutor_id).first()
    offering = (
        TutorSubjectOffering.objects.select_for_update(of=("self",))
        .select_related("subject")
        .filter(pk=offering_id)
        .first()
    )
    if offering is None:
        raise NotFound("Tutor subject offering not found.")

    if tutor_user.tutor_status == User.TutorStatus.SUSPENDED:
        raise ConflictError(
            detail="Cannot review subject offerings for a suspended tutor.",
            code="TUTOR_SUSPENDED",
        )

    if offering.approval_status != TutorSubjectOffering.ApprovalStatus.PENDING:
        raise ConflictError(
            detail=(
                f"Cannot review offering from status '{offering.approval_status}'. "
                "Expected 'PENDING'."
            ),
            code="OFFERING_NOT_PENDING",
        )

    if approval_status not in (
        TutorSubjectOffering.ApprovalStatus.APPROVED,
        TutorSubjectOffering.ApprovalStatus.REJECTED,
    ):
        raise DomainValidationError(
            detail="approval_status must be APPROVED or REJECTED.",
            errors={"approval_status": ["Must be APPROVED or REJECTED."]},
        )

    cleaned_reason = (reason or "").strip()
    if approval_status == TutorSubjectOffering.ApprovalStatus.REJECTED and not cleaned_reason:
        raise DomainValidationError(
            detail="A non-blank reason is required when rejecting a subject offering.",
            errors={"reason": ["A non-blank reason is required when rejecting."]},
        )

    before = _offering_snapshot(offering)
    offering.approval_status = approval_status
    offering.reviewed_by = actor
    offering.reviewed_at = timezone.now()
    offering.review_reason = cleaned_reason
    offering.save(update_fields=["approval_status", "reviewed_by", "reviewed_at", "review_reason"])
    after = _offering_snapshot(offering)

    is_approved = approval_status == TutorSubjectOffering.ApprovalStatus.APPROVED
    action_name = "OFFERING_APPROVED" if is_approved else "OFFERING_REJECTED"
    verb = "Approved" if is_approved else "Rejected"

    record_audit_log(
        user=actor,
        action=action_name,
        entity_name="TutorSubjectOffering",
        entity_id=offering.pk,
        summary=f"{verb} {offering.subject.code} offering for {tutor_user.email}",
        metadata={
            "before": before,
            "after": after,
            "reason": cleaned_reason,
            "tutor_id": tutor_user.pk,
            "subject_id": offering.subject_id,
            "subject_code": offering.subject.code,
        },
    )

    return offering
