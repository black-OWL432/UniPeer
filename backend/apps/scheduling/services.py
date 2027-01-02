"""Atomic business services for timetables, tutor availability, requests, and sessions."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied

from apps.accounts import services as accounts_services
from apps.accounts.models import User
from apps.catalog.models import Subject, Topic, TutorProfile, TutorSubjectOffering
from apps.common.exceptions import (
    ConflictError,
    DomainValidationError,
    SchedulingConflictError,
)
from apps.scheduling.models import (
    TutorAvailability,
    TutoringRequest,
    TutoringSession,
    WeeklyClassBlock,
)
from apps.scheduling.selectors import (
    KL_TZ,
    get_tutor_weekly_booked_seconds_map,
    interval_is_covered,
    split_interval_by_local_dates,
    time_to_seconds,
)


def _check_class_block_session_conflicts(
    *,
    owner: User,
    day_of_week: int,
    start_time: time,
    end_time: time,
) -> None:
    """Reject class blocks that collide with any future SCHEDULED session for the owner."""
    now = timezone.now()
    future_sessions = TutoringSession.objects.filter(
        Q(student=owner) | Q(tutor_id=owner.pk),
        status=TutoringSession.Status.SCHEDULED,
        start_at__gt=now,
    ).values_list("id", "start_at", "end_at")

    conflicting_ids: list[int] = []
    for session_id, sess_start, sess_end in future_sessions:
        for seg_date, seg_start, seg_end in split_interval_by_local_dates(sess_start, sess_end):
            if seg_date.weekday() != day_of_week:
                continue
            block_start = datetime.combine(seg_date, start_time, tzinfo=KL_TZ)
            block_end = datetime.combine(seg_date, end_time, tzinfo=KL_TZ)
            if seg_start < block_end and seg_end > block_start:
                conflicting_ids.append(session_id)
                break

    if conflicting_ids:
        raise SchedulingConflictError(
            detail=(
                "This class block conflicts with an upcoming scheduled tutoring session. "
                "Please cancel the conflicting session first."
            ),
            errors={"conflicting_session_ids": conflicting_ids},
        )


def _check_availability_not_fully_shadowed(
    *,
    tutor: TutorProfile,
    day_of_week: int,
    start_time: time,
    end_time: time,
) -> None:
    """Reject an active availability window 100% shadowed by the tutor's WeeklyClassBlocks."""
    class_blocks = [
        (time_to_seconds(b_start), time_to_seconds(b_end))
        for b_start, b_end in WeeklyClassBlock.objects.filter(
            user_id=tutor.pk,
            day_of_week=day_of_week,
        ).values_list("start_time", "end_time")
    ]
    if not class_blocks:
        return

    target = (time_to_seconds(start_time), time_to_seconds(end_time))
    if interval_is_covered(target, class_blocks):
        raise SchedulingConflictError(
            detail=(
                "This active availability window is completely covered by your existing "
                "weekly class blocks on that day."
            ),
            errors={"non_field_errors": ["Availability window is 100% shadowed by class blocks."]},
        )


def _verify_slot_inside_tutor_availability(
    *,
    tutor: TutorProfile,
    start_at: datetime,
    end_at: datetime,
) -> None:
    """Ensure [start_at, end_at) is 100% covered by the tutor's active TutorAvailability."""
    segments = split_interval_by_local_dates(start_at, end_at)
    touched_days = {seg_date.weekday() for seg_date, _, _ in segments}

    avail_by_day: dict[int, list[tuple[time, time]]] = defaultdict(list)
    for dow, w_start, w_end in TutorAvailability.objects.filter(
        tutor_id=tutor.pk,
        is_active=True,
        day_of_week__in=touched_days,
    ).values_list("day_of_week", "start_time", "end_time"):
        avail_by_day[dow].append((w_start, w_end))

    for seg_date, seg_start, seg_end in segments:
        windows = [
            (
                datetime.combine(seg_date, w_start, tzinfo=KL_TZ),
                datetime.combine(seg_date, w_end, tzinfo=KL_TZ),
            )
            for w_start, w_end in avail_by_day.get(seg_date.weekday(), [])
        ]
        if not interval_is_covered((seg_start, seg_end), windows):
            raise SchedulingConflictError(
                detail="The requested time slot falls outside the tutor's active availability.",
                errors={"requested_start_at": ["Slot is outside active tutor availability."]},
            )


def _verify_no_class_block_overlap(
    *,
    student_id: int,
    tutor_id: int,
    start_at: datetime,
    end_at: datetime,
) -> None:
    """Ensure neither the student nor the tutor has an overlapping WeeklyClassBlock."""
    segments = split_interval_by_local_dates(start_at, end_at)
    touched_days = {seg_date.weekday() for seg_date, _, _ in segments}

    blocks_by_day: dict[int, list[tuple[int, time, time]]] = defaultdict(list)
    for owner_id, dow, b_start, b_end in WeeklyClassBlock.objects.filter(
        user_id__in={student_id, tutor_id},
        day_of_week__in=touched_days,
    ).values_list("user_id", "day_of_week", "start_time", "end_time"):
        blocks_by_day[dow].append((owner_id, b_start, b_end))

    for seg_date, seg_start, seg_end in segments:
        for owner_id, b_start, b_end in blocks_by_day.get(seg_date.weekday(), []):
            block_start = datetime.combine(seg_date, b_start, tzinfo=KL_TZ)
            block_end = datetime.combine(seg_date, b_end, tzinfo=KL_TZ)
            if seg_start < block_end and seg_end > block_start:
                who = "your" if owner_id == student_id else "the tutor's"
                raise SchedulingConflictError(
                    detail=f"The requested time slot overlaps with {who} weekly class timetable.",
                    errors={"requested_start_at": ["Overlaps with weekly class block."]},
                )


def _verify_tutor_weekly_capacity(
    *,
    tutor: TutorProfile,
    start_at: datetime,
    end_at: datetime,
) -> None:
    """Ensure adding [start_at, end_at) does not exceed tutor.max_weekly_hours in any ISO week."""
    segments = split_interval_by_local_dates(start_at, end_at)
    added_by_week: dict[date, int] = defaultdict(int)
    for seg_date, seg_start, seg_end in segments:
        monday = seg_date - timedelta(days=seg_date.weekday())
        added_by_week[monday] += int((seg_end - seg_start).total_seconds())

    booked_by_week = get_tutor_weekly_booked_seconds_map(tutor.pk, set(added_by_week.keys()))
    max_weekly_seconds = tutor.max_weekly_hours * 3600

    for monday, added_seconds in added_by_week.items():
        if booked_by_week[monday] + added_seconds > max_weekly_seconds:
            raise SchedulingConflictError(
                detail="This slot would exceed the tutor's maximum weekly tutoring hours.",
                errors={"tutor_id": ["Tutor weekly capacity limit exceeded."]},
            )


def _validate_targeted_booking(
    *,
    student: User,
    subject: Subject,
    tutor_id: int,
    requested_start_at: datetime,
    requested_end_at: datetime,
    exclude_request_id: int | None = None,
) -> TutorProfile:
    """Validate all business & scheduling rules for a student's targeted PENDING booking."""
    if student.pk == tutor_id:
        raise DomainValidationError(
            detail="You cannot submit a tutoring request to yourself.",
            errors={"tutor_id": ["Student and tutor must be different users."]},
        )

    if requested_start_at >= requested_end_at:
        raise DomainValidationError(
            detail="requested_start_at must be earlier than requested_end_at.",
            errors={"requested_end_at": ["End time must be after start time."]},
        )

    if requested_start_at <= timezone.now():
        raise DomainValidationError(
            detail="Requested slot must start in the future.",
            errors={"requested_start_at": ["Requested start time must be in the future."]},
        )

    tutor = TutorProfile.objects.select_related("user").filter(pk=tutor_id).first()
    if (
        tutor is None
        or not tutor.user.is_active
        or tutor.user.tutor_status != User.TutorStatus.APPROVED
    ):
        raise DomainValidationError(
            detail="Selected tutor must be an active, approved peer tutor.",
            code="TUTOR_UNAVAILABLE",
            errors={"tutor_id": ["Selected tutor is not currently active and approved."]},
        )

    has_approved_offering = TutorSubjectOffering.objects.filter(
        tutor=tutor,
        subject=subject,
        approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
    ).exists()
    if not has_approved_offering:
        raise DomainValidationError(
            detail="Selected tutor is not approved to teach this subject.",
            code="TUTOR_SUBJECT_NOT_APPROVED",
            errors={"tutor_id": ["Tutor does not have an approved offering for this subject."]},
        )

    _verify_slot_inside_tutor_availability(
        tutor=tutor,
        start_at=requested_start_at,
        end_at=requested_end_at,
    )
    _verify_no_class_block_overlap(
        student_id=student.pk,
        tutor_id=tutor.pk,
        start_at=requested_start_at,
        end_at=requested_end_at,
    )

    participant_ids = {student.pk, tutor.pk}
    has_session_overlap = TutoringSession.objects.filter(
        Q(tutor_id__in=participant_ids) | Q(student_id__in=participant_ids),
        status=TutoringSession.Status.SCHEDULED,
        start_at__lt=requested_end_at,
        end_at__gt=requested_start_at,
    ).exists()
    if has_session_overlap:
        raise SchedulingConflictError(
            detail="The requested time slot conflicts with an existing scheduled session.",
            errors={"requested_start_at": ["Overlaps with an existing scheduled session."]},
        )

    pending_qs = TutoringRequest.objects.filter(
        student=student,
        status=TutoringRequest.Status.PENDING,
        requested_start_at__lt=requested_end_at,
        requested_end_at__gt=requested_start_at,
    )
    if exclude_request_id is not None:
        pending_qs = pending_qs.exclude(pk=exclude_request_id)
    if pending_qs.exists():
        raise SchedulingConflictError(
            detail="You already have a pending tutoring request overlapping this time slot.",
            errors={"requested_start_at": ["Overlaps with an existing pending request."]},
        )

    _verify_tutor_weekly_capacity(
        tutor=tutor,
        start_at=requested_start_at,
        end_at=requested_end_at,
    )

    return tutor


# ---------------------------------------------------------------------------
# Phase 1: Timetable & Tutor Availability Services
# ---------------------------------------------------------------------------


@transaction.atomic
def create_class_block(
    *,
    user: User,
    day_of_week: int,
    start_time: time,
    end_time: time,
    label: str,
) -> WeeklyClassBlock:
    """Create a recurring weekly class block with future-session and GiST overlap checks."""
    cleaned_label = label.strip()
    if not cleaned_label:
        raise DomainValidationError(
            detail="Class block label cannot be blank.",
            errors={"label": ["This field may not be blank."]},
        )
    if start_time >= end_time:
        raise DomainValidationError(
            detail="start_time must be earlier than end_time.",
            errors={"end_time": ["End time must be after start time."]},
        )

    _check_class_block_session_conflicts(
        owner=user,
        day_of_week=day_of_week,
        start_time=start_time,
        end_time=end_time,
    )

    return WeeklyClassBlock.objects.create(
        user=user,
        day_of_week=day_of_week,
        start_time=start_time,
        end_time=end_time,
        label=cleaned_label,
    )


@transaction.atomic
def update_class_block(
    *,
    block: WeeklyClassBlock,
    day_of_week: int | None = None,
    start_time: time | None = None,
    end_time: time | None = None,
    label: str | None = None,
) -> WeeklyClassBlock:
    """Update an existing weekly class block while guarding future scheduled sessions."""
    locked = (
        WeeklyClassBlock.objects.select_for_update(of=("self",))
        .select_related("user")
        .get(pk=block.pk)
    )
    new_day = locked.day_of_week if day_of_week is None else day_of_week
    new_start = locked.start_time if start_time is None else start_time
    new_end = locked.end_time if end_time is None else end_time
    new_label = locked.label if label is None else label.strip()

    if not new_label:
        raise DomainValidationError(
            detail="Class block label cannot be blank.",
            errors={"label": ["This field may not be blank."]},
        )
    if new_start >= new_end:
        raise DomainValidationError(
            detail="start_time must be earlier than end_time.",
            errors={"end_time": ["End time must be after start time."]},
        )

    schedule_changed = (
        new_day != locked.day_of_week
        or new_start != locked.start_time
        or new_end != locked.end_time
    )
    if schedule_changed:
        _check_class_block_session_conflicts(
            owner=locked.user,
            day_of_week=new_day,
            start_time=new_start,
            end_time=new_end,
        )

    locked.day_of_week = new_day
    locked.start_time = new_start
    locked.end_time = new_end
    locked.label = new_label
    locked.save(update_fields=["day_of_week", "start_time", "end_time", "label"])
    return locked


@transaction.atomic
def delete_class_block(*, block: WeeklyClassBlock) -> None:
    """Delete a recurring weekly class block."""
    block.delete()


@transaction.atomic
def create_tutor_availability(
    *,
    tutor: TutorProfile,
    day_of_week: int,
    start_time: time,
    end_time: time,
    is_active: bool = True,
) -> TutorAvailability:
    """Create a recurring tutor availability window with shadowing and GiST overlap checks."""
    if start_time >= end_time:
        raise DomainValidationError(
            detail="start_time must be earlier than end_time.",
            errors={"end_time": ["End time must be after start time."]},
        )

    if is_active:
        _check_availability_not_fully_shadowed(
            tutor=tutor,
            day_of_week=day_of_week,
            start_time=start_time,
            end_time=end_time,
        )

    return TutorAvailability.objects.create(
        tutor=tutor,
        day_of_week=day_of_week,
        start_time=start_time,
        end_time=end_time,
        is_active=is_active,
    )


@transaction.atomic
def update_tutor_availability(
    *,
    availability: TutorAvailability,
    day_of_week: int | None = None,
    start_time: time | None = None,
    end_time: time | None = None,
    is_active: bool | None = None,
) -> TutorAvailability:
    """Update or pause/resume a tutor availability window."""
    locked = (
        TutorAvailability.objects.select_for_update(of=("self",))
        .select_related("tutor")
        .get(pk=availability.pk)
    )
    new_day = locked.day_of_week if day_of_week is None else day_of_week
    new_start = locked.start_time if start_time is None else start_time
    new_end = locked.end_time if end_time is None else end_time
    new_active = locked.is_active if is_active is None else is_active

    if new_start >= new_end:
        raise DomainValidationError(
            detail="start_time must be earlier than end_time.",
            errors={"end_time": ["End time must be after start time."]},
        )

    if new_active:
        _check_availability_not_fully_shadowed(
            tutor=locked.tutor,
            day_of_week=new_day,
            start_time=new_start,
            end_time=new_end,
        )

    locked.day_of_week = new_day
    locked.start_time = new_start
    locked.end_time = new_end
    locked.is_active = new_active
    locked.save(update_fields=["day_of_week", "start_time", "end_time", "is_active"])
    return locked


@transaction.atomic
def delete_tutor_availability(*, availability: TutorAvailability) -> None:
    """Delete a tutor availability window (leaves confirmed SCHEDULED sessions untouched)."""
    availability.delete()


# ---------------------------------------------------------------------------
# Phase 2: Tutoring Requests, GiST-Locked Sessions & Coordinator Override
# ---------------------------------------------------------------------------


@transaction.atomic
def create_tutoring_request(
    *,
    student: User,
    subject_id: int,
    learning_need: str,
    topic_id: int | None = None,
    tutor_id: int | None = None,
    requested_start_at: datetime | None = None,
    requested_end_at: datetime | None = None,
) -> TutoringRequest:
    """Create either an OPEN support request (UC-06) or a targeted PENDING booking (UC-11)."""
    cleaned_need = learning_need.strip()
    if not cleaned_need:
        raise DomainValidationError(
            detail="Learning need description cannot be blank.",
            errors={"learning_need": ["This field may not be blank."]},
        )

    subject = Subject.objects.filter(pk=subject_id, is_active=True).first()
    if subject is None:
        raise DomainValidationError(
            detail="Selected subject does not exist or is inactive.",
            errors={"subject_id": ["Valid active subject is required."]},
        )

    topic: Topic | None = None
    if topic_id is not None:
        topic = Topic.objects.filter(pk=topic_id).first()
        if topic is None or topic.subject_id != subject.pk:
            raise DomainValidationError(
                detail="Selected topic does not belong to the chosen subject.",
                errors={"topic_id": ["Topic must belong to the selected subject."]},
            )

    targeting_fields = (tutor_id, requested_start_at, requested_end_at)
    has_any_targeting = any(field is not None for field in targeting_fields)
    has_all_targeting = all(field is not None for field in targeting_fields)

    if has_any_targeting and not has_all_targeting:
        raise DomainValidationError(
            detail=(
                "tutor_id, requested_start_at, and requested_end_at must all be provided "
                "together for a targeted booking request."
            ),
            errors={
                "non_field_errors": [
                    "Provide all of tutor_id, requested_start_at, and requested_end_at, "
                    "or omit all three for an OPEN request."
                ]
            },
        )

    if not has_all_targeting:
        req = TutoringRequest.objects.create(
            student=student,
            tutor=None,
            subject=subject,
            topic=topic,
            learning_need=cleaned_need,
            requested_start_at=None,
            requested_end_at=None,
            status=TutoringRequest.Status.OPEN,
        )
    else:
        assert tutor_id is not None
        assert requested_start_at is not None
        assert requested_end_at is not None
        tutor = _validate_targeted_booking(
            student=student,
            subject=subject,
            tutor_id=tutor_id,
            requested_start_at=requested_start_at,
            requested_end_at=requested_end_at,
        )
        req = TutoringRequest.objects.create(
            student=student,
            tutor=tutor,
            subject=subject,
            topic=topic,
            learning_need=cleaned_need,
            requested_start_at=requested_start_at,
            requested_end_at=requested_end_at,
            status=TutoringRequest.Status.PENDING,
        )

    return TutoringRequest.objects.select_related(
        "student",
        "tutor__user",
        "subject",
        "topic",
        "session",
    ).get(pk=req.pk)


@transaction.atomic
def target_tutoring_request(
    *,
    request_id: int,
    student: User,
    tutor_id: int,
    requested_start_at: datetime,
    requested_end_at: datetime,
) -> TutoringRequest:
    """Upgrade an OPEN tutoring request in-place to a targeted PENDING booking."""
    req = (
        TutoringRequest.objects.select_for_update(of=("self",))
        .select_related("student", "subject", "topic")
        .filter(pk=request_id)
        .first()
    )
    if req is None:
        raise NotFound("Tutoring request not found.")
    if req.student_id != student.pk:
        raise PermissionDenied("You can only target your own tutoring requests.")
    if req.status != TutoringRequest.Status.OPEN:
        raise ConflictError(
            detail="Only OPEN requests can be assigned a tutor and time slot.",
            code="INVALID_STATE_TRANSITION",
        )
    if not req.subject.is_active:
        raise DomainValidationError(
            detail="Cannot target a request for an inactive subject.",
            errors={"subject_id": ["Subject is no longer active."]},
        )

    tutor = _validate_targeted_booking(
        student=student,
        subject=req.subject,
        tutor_id=tutor_id,
        requested_start_at=requested_start_at,
        requested_end_at=requested_end_at,
        exclude_request_id=req.pk,
    )

    req.tutor = tutor
    req.requested_start_at = requested_start_at
    req.requested_end_at = requested_end_at
    req.status = TutoringRequest.Status.PENDING
    req.save(
        update_fields=[
            "tutor",
            "requested_start_at",
            "requested_end_at",
            "status",
            "updated_at",
        ]
    )

    return TutoringRequest.objects.select_related(
        "student",
        "tutor__user",
        "subject",
        "topic",
        "session",
    ).get(pk=req.pk)


@transaction.atomic
def accept_tutoring_request(
    *,
    request_id: int,
    tutor_user: User,
) -> tuple[TutoringRequest, TutoringSession, int]:
    """Atomically accept a PENDING request, create a GiST-locked session, and expire overlaps."""
    tutor = (
        TutorProfile.objects.select_for_update(of=("self",))
        .select_related("user")
        .filter(pk=tutor_user.pk)
        .first()
    )
    if tutor is None:
        raise PermissionDenied("Approved tutor profile is required.")

    req = (
        TutoringRequest.objects.select_for_update(of=("self",))
        .select_related("student", "tutor__user", "subject", "topic")
        .filter(pk=request_id)
        .first()
    )
    if req is None:
        raise NotFound("Tutoring request not found.")
    if req.tutor_id != tutor.pk:
        raise PermissionDenied("Only the assigned peer tutor can accept this request.")

    if req.status != TutoringRequest.Status.PENDING:
        raise ConflictError(
            detail="Only PENDING tutoring requests can be accepted.",
            code="INVALID_STATE_TRANSITION",
        )

    if req.requested_start_at is None or req.requested_end_at is None:
        raise ConflictError(
            detail="Tutoring request does not have a requested time slot.",
            code="INVALID_STATE_TRANSITION",
        )

    now = timezone.now()
    if req.requested_start_at <= now:
        raise ConflictError(
            detail="Cannot accept a tutoring request whose requested time slot has already passed.",
            code="SLOT_EXPIRED",
        )

    if not tutor.user.is_active or tutor.user.tutor_status != User.TutorStatus.APPROVED:
        raise PermissionDenied("Only active, approved peer tutors can accept requests.")

    if not req.subject.is_active:
        raise ConflictError(
            detail="Cannot accept a request for an inactive subject.",
            code="SUBJECT_INACTIVE",
        )

    has_approved_offering = TutorSubjectOffering.objects.filter(
        tutor=tutor,
        subject=req.subject,
        approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
    ).exists()
    if not has_approved_offering:
        raise ConflictError(
            detail="You no longer have an approved offering for this subject.",
            code="TUTOR_SUBJECT_NOT_APPROVED",
        )

    _verify_slot_inside_tutor_availability(
        tutor=tutor,
        start_at=req.requested_start_at,
        end_at=req.requested_end_at,
    )
    _verify_no_class_block_overlap(
        student_id=req.student_id,
        tutor_id=tutor.pk,
        start_at=req.requested_start_at,
        end_at=req.requested_end_at,
    )
    _verify_tutor_weekly_capacity(
        tutor=tutor,
        start_at=req.requested_start_at,
        end_at=req.requested_end_at,
    )

    # Guard dual-capability cross-role overlaps (same-role overlaps are enforced by PG 19 GiST)
    has_cross_role_overlap = TutoringSession.objects.filter(
        Q(student_id=tutor.pk) | Q(tutor_id=req.student_id),
        status=TutoringSession.Status.SCHEDULED,
        start_at__lt=req.requested_end_at,
        end_at__gt=req.requested_start_at,
    ).exists()
    if has_cross_role_overlap:
        raise SchedulingConflictError(
            detail="The requested time slot conflicts with an existing scheduled session.",
            errors={"requested_start_at": ["Overlaps with a scheduled session in another role."]},
        )

    req.status = TutoringRequest.Status.ACCEPTED
    req.save(update_fields=["status", "updated_at"])

    # PG 19 btree_gist constraints (excl_tutor_scheduled_overlap / excl_student_scheduled_overlap)
    # enforce zero double-booking races and map ExclusionViolation -> HTTP 409 SCHEDULING_CONFLICT.
    session = TutoringSession.objects.create(
        request=req,
        student=req.student,
        tutor=tutor,
        start_at=req.requested_start_at,
        end_at=req.requested_end_at,
        status=TutoringSession.Status.SCHEDULED,
    )

    participant_ids = {tutor.pk, req.student_id}
    expired_count = (
        TutoringRequest.objects.filter(
            Q(tutor_id__in=participant_ids) | Q(student_id__in=participant_ids),
            status=TutoringRequest.Status.PENDING,
            requested_start_at__lt=session.end_at,
            requested_end_at__gt=session.start_at,
        )
        .exclude(pk=req.pk)
        .update(
            status=TutoringRequest.Status.EXPIRED,
            decision_reason="Overlapping time slot was confirmed.",
            updated_at=timezone.now(),
        )
    )

    hydrated_request = TutoringRequest.objects.select_related(
        "student",
        "tutor__user",
        "subject",
        "topic",
        "session",
    ).get(pk=req.pk)
    hydrated_session = TutoringSession.objects.select_related(
        "request__subject",
        "request__topic",
        "student",
        "tutor__user",
        "cancelled_by",
        "attendance",
        "evaluation",
    ).get(pk=session.pk)

    return hydrated_request, hydrated_session, expired_count


@transaction.atomic
def decline_tutoring_request(
    *,
    request_id: int,
    tutor_user: User,
    reason: str = "",
) -> TutoringRequest:
    """Decline a PENDING incoming request assigned to the tutor."""
    req = (
        TutoringRequest.objects.select_for_update(of=("self",))
        .select_related("student", "tutor__user", "subject", "topic", "session")
        .filter(pk=request_id)
        .first()
    )
    if req is None:
        raise NotFound("Tutoring request not found.")
    if req.tutor_id != tutor_user.pk:
        raise PermissionDenied("Only the assigned peer tutor can decline this request.")
    if req.status != TutoringRequest.Status.PENDING:
        raise ConflictError(
            detail="Only PENDING tutoring requests can be declined.",
            code="INVALID_STATE_TRANSITION",
        )

    req.status = TutoringRequest.Status.DECLINED
    req.decision_reason = reason.strip()
    req.save(update_fields=["status", "decision_reason", "updated_at"])
    return req


@transaction.atomic
def cancel_tutoring_request(
    *,
    request_id: int,
    student: User,
    reason: str = "",
) -> TutoringRequest:
    """Cancel an OPEN or PENDING request owned by the student."""
    req = (
        TutoringRequest.objects.select_for_update(of=("self",))
        .select_related("student", "tutor__user", "subject", "topic", "session")
        .filter(pk=request_id)
        .first()
    )
    if req is None:
        raise NotFound("Tutoring request not found.")
    if req.student_id != student.pk:
        raise PermissionDenied("You can only cancel your own tutoring requests.")
    if req.status not in (TutoringRequest.Status.OPEN, TutoringRequest.Status.PENDING):
        raise ConflictError(
            detail="Only OPEN or PENDING tutoring requests can be cancelled.",
            code="INVALID_STATE_TRANSITION",
        )

    req.status = TutoringRequest.Status.CANCELLED
    cleaned_reason = reason.strip()
    if cleaned_reason:
        req.decision_reason = cleaned_reason
    req.save(update_fields=["status", "decision_reason", "updated_at"])
    return req


@transaction.atomic
def cancel_tutoring_session(
    *,
    session_id: int,
    actor: User,
    reason: str = "",
    override: bool = False,
) -> TutoringSession:
    """Cancel an upcoming SCHEDULED session as participant or via audited Coordinator override."""
    session = (
        TutoringSession.objects.select_for_update(of=("self",))
        .select_related(
            "request__subject",
            "request__topic",
            "student",
            "tutor__user",
            "cancelled_by",
            "attendance",
            "evaluation",
        )
        .filter(pk=session_id)
        .first()
    )
    if session is None:
        raise NotFound("Tutoring session not found.")

    is_participant = actor.pk in (session.student_id, session.tutor_id)
    is_coordinator_or_admin = actor.is_coordinator or actor.is_system_admin

    if not is_participant and not is_coordinator_or_admin:
        raise PermissionDenied("You are not authorized to cancel this session.")
    if override and not is_coordinator_or_admin:
        raise PermissionDenied("Only Coordinators or System Admins can perform a session override.")

    if session.status != TutoringSession.Status.SCHEDULED:
        raise ConflictError(
            detail="Only SCHEDULED sessions can be cancelled.",
            code="INVALID_STATE_TRANSITION",
        )

    if session.start_at <= timezone.now():
        raise ConflictError(
            detail=(
                "Cannot cancel a session that has already started or passed. "
                "Tutors should record attendance (UC-21) instead."
            ),
            code="SESSION_ALREADY_STARTED",
        )

    cleaned_reason = reason.strip()
    is_override = (not is_participant) or (override and is_coordinator_or_admin)

    if is_override:
        if not cleaned_reason:
            raise DomainValidationError(
                detail="A non-blank reason is required for a coordinator session override.",
                code="OVERRIDE_REASON_REQUIRED",
                errors={"reason": ["This field may not be blank."]},
            )

        before_snapshot = {
            "status": session.status,
            "cancel_reason": session.cancel_reason,
            "cancelled_by_id": session.cancelled_by_id,
            "start_at": session.start_at.isoformat(),
            "end_at": session.end_at.isoformat(),
            "student_id": session.student_id,
            "tutor_id": session.tutor_id,
        }

        session.status = TutoringSession.Status.CANCELLED
        session.cancel_reason = cleaned_reason
        session.cancelled_by = actor
        session.save(update_fields=["status", "cancel_reason", "cancelled_by", "updated_at"])

        after_snapshot = {
            "status": session.status,
            "cancel_reason": session.cancel_reason,
            "cancelled_by_id": session.cancelled_by_id,
            "start_at": session.start_at.isoformat(),
            "end_at": session.end_at.isoformat(),
            "student_id": session.student_id,
            "tutor_id": session.tutor_id,
        }

        accounts_services.record_audit_log(
            user=actor,
            action="SESSION_OVERRIDDEN",
            entity_name="TutoringSession",
            entity_id=session.pk,
            summary=f"Session #{session.pk} overridden and cancelled by {actor.email}",
            metadata={
                "before": before_snapshot,
                "after": after_snapshot,
                "reason": cleaned_reason,
            },
        )
    else:
        session.status = TutoringSession.Status.CANCELLED
        session.cancel_reason = cleaned_reason
        session.cancelled_by = actor
        session.save(update_fields=["status", "cancel_reason", "cancelled_by", "updated_at"])

    return session
