"""Atomic domain services for attendance, learning progress, and tutor evaluations."""

from __future__ import annotations

import csv
import io
from datetime import date
from typing import Any

from django.db import transaction
from django.db.models import Avg, Count
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied

from apps.accounts.models import User
from apps.accounts.services import record_audit_log
from apps.catalog.models import Topic
from apps.common.exceptions import ConflictError, DomainValidationError
from apps.progress.models import Attendance, LearningProgress, TutorEvaluation
from apps.progress.selectors import (
    _build_coordinator_analytics,
    get_topic_progress_export_rows,
)
from apps.scheduling.models import TutoringSession


def _resolve_session_topics(
    *,
    subject_id: int,
    topic_ids: list[int | None],
    field_name: str,
) -> dict[int, Topic]:
    """Batch-fetch and validate that every provided topic belongs to the session's subject."""
    requested_ids = {tid for tid in topic_ids if tid is not None}
    if not requested_ids:
        return {}

    topics_by_id = Topic.objects.filter(pk__in=requested_ids).in_bulk()
    missing_ids = sorted(requested_ids - set(topics_by_id.keys()))
    if missing_ids:
        raise DomainValidationError(
            detail="One or more specified topics do not exist.",
            code="INVALID_TOPIC",
            errors={field_name: [f"Unknown topic_id(s): {missing_ids}."]},
        )

    mismatched_ids = sorted(
        tid for tid, topic in topics_by_id.items() if topic.subject_id != subject_id
    )
    if mismatched_ids:
        raise DomainValidationError(
            detail="Every topic must belong to the session's subject.",
            code="TOPIC_SUBJECT_MISMATCH",
            errors={
                field_name: [
                    f"Topic(s) {mismatched_ids} do not belong to session subject #{subject_id}."
                ]
            },
        )
    return topics_by_id


@transaction.atomic
def record_attendance_and_complete(
    *,
    actor: User,
    session_id: int,
    attendance_status: str,
    tutor_present: bool = True,
    actual_duration_minutes: int | None = None,
    progress_entries: list[dict[str, Any]] | None = None,
) -> tuple[TutoringSession, Attendance, list[LearningProgress]]:
    """Record attendance, complete a started SCHEDULED session, and persist inline progress."""
    entries_input = progress_entries or []

    session = (
        TutoringSession.objects.select_for_update(of=("self",))
        .select_related("request", "request__subject")
        .filter(pk=session_id)
        .first()
    )
    if session is None:
        raise NotFound("Tutoring session not found.")

    if session.tutor_id != actor.pk:
        raise PermissionDenied("Only the assigned tutor can record attendance for this session.")

    if Attendance.objects.filter(session_id=session.pk).exists():
        raise ConflictError(
            detail="Attendance has already been recorded for this session.",
            code="ATTENDANCE_ALREADY_RECORDED",
        )

    if session.status != TutoringSession.Status.SCHEDULED:
        raise ConflictError(
            detail=f"Cannot record attendance for a session with status '{session.status}'.",
            code="INVALID_SESSION_STATUS",
        )

    if session.start_at > timezone.now():
        raise DomainValidationError(
            detail="Attendance cannot be recorded before the session has started.",
            code="SESSION_NOT_STARTED",
        )

    if attendance_status in (
        Attendance.AttendanceStatus.PRESENT,
        Attendance.AttendanceStatus.LATE,
    ):
        if actual_duration_minutes is None or not (1 <= actual_duration_minutes <= 480):
            raise DomainValidationError(
                detail="actual_duration_minutes must be between 1 and 480 for PRESENT or LATE.",
                code="VALIDATION_ERROR",
                errors={
                    "actual_duration_minutes": [
                        "Must be an integer between 1 and 480 for PRESENT or LATE attendance."
                    ]
                },
            )
        normalized_duration: int | None = actual_duration_minutes
    elif attendance_status == Attendance.AttendanceStatus.ABSENT:
        if entries_input:
            raise DomainValidationError(
                detail="Learning progress entries cannot be recorded when the student is ABSENT.",
                code="VALIDATION_ERROR",
                errors={
                    "progress_entries": [
                        "Progress entries are not allowed when attendance_status is ABSENT."
                    ]
                },
            )
        normalized_duration = None
    else:
        raise DomainValidationError(
            detail="Invalid attendance_status value.",
            code="VALIDATION_ERROR",
            errors={"attendance_status": ["Must be one of PRESENT, LATE, or ABSENT."]},
        )

    topics_by_id = _resolve_session_topics(
        subject_id=session.request.subject_id,
        topic_ids=[entry.get("topic_id") for entry in entries_input],
        field_name="progress_entries",
    )

    attendance = Attendance.objects.create(
        session=session,
        attendance_status=attendance_status,
        tutor_present=tutor_present,
        actual_duration_minutes=normalized_duration,
        marked_by=actor,
    )

    session.status = TutoringSession.Status.COMPLETED
    session.save(update_fields=["status", "updated_at"])

    created_progress: list[LearningProgress] = []
    if entries_input:
        progress_objects = []
        for entry in entries_input:
            notes = (entry.get("notes") or "").strip()
            if not notes:
                raise DomainValidationError(
                    detail="Learning progress notes cannot be blank.",
                    code="VALIDATION_ERROR",
                    errors={"progress_entries": ["Notes cannot be blank."]},
                )
            score = entry["progress_score"]
            if not (0 <= score <= 100):
                raise DomainValidationError(
                    detail="progress_score must be between 0 and 100.",
                    code="VALIDATION_ERROR",
                    errors={"progress_entries": ["progress_score must be between 0 and 100."]},
                )
            topic_id = entry.get("topic_id")
            progress_objects.append(
                LearningProgress(
                    session=session,
                    topic=topics_by_id[topic_id] if topic_id is not None else None,
                    progress_score=score,
                    notes=notes,
                )
            )
        created_progress = LearningProgress.objects.bulk_create(progress_objects)
        # Attach prefetched topic instances cleanly for serialization without extra queries.
        for obj in created_progress:
            if obj.topic_id is not None:
                obj.topic = topics_by_id[obj.topic_id]

    return session, attendance, created_progress


@transaction.atomic
def add_learning_progress(
    *,
    actor: User,
    session_id: int,
    progress_score: int,
    notes: str,
    topic_id: int | None = None,
) -> LearningProgress:
    """Append a topic mastery progress entry to a tutor's attended session (UC-22)."""
    session = (
        TutoringSession.objects.select_for_update(of=("self",))
        .select_related("request", "request__subject")
        .filter(pk=session_id)
        .first()
    )
    if session is None:
        raise NotFound("Tutoring session not found.")

    if session.tutor_id != actor.pk:
        raise PermissionDenied("Only the assigned tutor can record progress for this session.")

    attendance = Attendance.objects.filter(session_id=session.pk).first()
    if attendance is None:
        raise ConflictError(
            detail="Attendance must be recorded before adding learning progress.",
            code="ATTENDANCE_REQUIRED",
        )

    if attendance.attendance_status not in (
        Attendance.AttendanceStatus.PRESENT,
        Attendance.AttendanceStatus.LATE,
    ):
        raise ConflictError(
            detail="Cannot record learning progress when the student was marked ABSENT.",
            code="STUDENT_ABSENT",
        )

    cleaned_notes = (notes or "").strip()
    if not cleaned_notes:
        raise DomainValidationError(
            detail="Notes cannot be blank.",
            code="VALIDATION_ERROR",
            errors={"notes": ["Notes cannot be blank."]},
        )

    if not (0 <= progress_score <= 100):
        raise DomainValidationError(
            detail="progress_score must be between 0 and 100.",
            code="VALIDATION_ERROR",
            errors={"progress_score": ["progress_score must be between 0 and 100."]},
        )

    topics_by_id = _resolve_session_topics(
        subject_id=session.request.subject_id,
        topic_ids=[topic_id],
        field_name="topic_id",
    )
    topic = topics_by_id[topic_id] if topic_id is not None else None

    entry = LearningProgress.objects.create(
        session=session,
        topic=topic,
        progress_score=progress_score,
        notes=cleaned_notes,
    )
    if topic is not None:
        entry.topic = topic
    return entry


@transaction.atomic
def submit_evaluation(
    *,
    actor: User,
    session_id: int,
    rating: int,
    clarity_rating: int,
    feedback: str = "",
) -> tuple[TutorEvaluation, dict[str, Any]]:
    """Submit a student's one-time dual-score tutor evaluation for a completed session (UC-14)."""
    session = (
        TutoringSession.objects.select_for_update(of=("self",))
        .filter(pk=session_id)
        .first()
    )
    if session is None:
        raise NotFound("Tutoring session not found.")

    if session.student_id != actor.pk:
        raise PermissionDenied("Only the session's student can evaluate this tutoring session.")

    if TutorEvaluation.objects.filter(session_id=session.pk).exists():
        raise ConflictError(
            detail="An evaluation has already been submitted for this session.",
            code="EVALUATION_ALREADY_EXISTS",
        )

    if session.status != TutoringSession.Status.COMPLETED:
        raise ConflictError(
            detail="Evaluations can only be submitted for completed sessions.",
            code="SESSION_NOT_COMPLETED",
        )

    if not (1 <= rating <= 5):
        raise DomainValidationError(
            detail="rating must be between 1 and 5.",
            code="VALIDATION_ERROR",
            errors={"rating": ["Must be an integer between 1 and 5."]},
        )
    if not (1 <= clarity_rating <= 5):
        raise DomainValidationError(
            detail="clarity_rating must be between 1 and 5.",
            code="VALIDATION_ERROR",
            errors={"clarity_rating": ["Must be an integer between 1 and 5."]},
        )

    evaluation = TutorEvaluation.objects.create(
        session=session,
        rating=rating,
        clarity_rating=clarity_rating,
        feedback=(feedback or "").strip(),
    )
    evaluation.session = session

    agg = TutorEvaluation.objects.filter(session__tutor_id=session.tutor_id).aggregate(
        avg_rating=Avg("rating"),
        avg_clarity_rating=Avg("clarity_rating"),
        review_count=Count("id"),
    )
    review_count = agg["review_count"] or 0
    tutor_summary = {
        "tutor_id": session.tutor_id,
        "avg_rating": round(float(agg["avg_rating"]), 2) if agg["avg_rating"] is not None else None,
        "avg_clarity_rating": (
            round(float(agg["avg_clarity_rating"]), 2)
            if agg["avg_clarity_rating"] is not None
            else None
        ),
        "review_count": review_count,
    }
    return evaluation, tutor_summary


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe_csv_text(value: str) -> str:
    """Neutralize spreadsheet formula injection on string cells."""
    if value and value[0] in _CSV_FORMULA_PREFIXES:
        return f"'{value}"
    return value


def _format_csv_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return _safe_csv_text(value)
    return str(value)


@transaction.atomic
def export_analytics_csv(
    *,
    actor: User,
    department: str | None = None,
    subject_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> tuple[str, int]:
    """Generate a de-identified analytics CSV and record an atomic AuditLog entry (UC-17)."""
    overview, topic_assessment_stats = _build_coordinator_analytics(
        department=department,
        subject_id=subject_id,
        date_from=date_from,
        date_to=date_to,
    )

    kpis = overview["kpis"]
    if kpis["total_sessions"] == 0:
        raise DomainValidationError(
            detail="No analytics session data matches the selected filters to export.",
            code="NO_DATA_TO_EXPORT",
        )

    topic_rows = get_topic_progress_export_rows(
        department=department,
        subject_id=subject_id,
        date_from=date_from,
        date_to=date_to,
        topic_assessment_stats=topic_assessment_stats,
    )

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    row_count = 0

    # Section 1: Filtered KPI summary
    writer.writerow(["SECTION", "KPI_SUMMARY"])
    writer.writerow(["metric", "value"])
    kpi_items = [
        ("total_sessions", kpis["total_sessions"]),
        ("completed_sessions", kpis["completed_sessions"]),
        ("attendance_rate", kpis["attendance_rate"]),
        ("attendance_sample_size", kpis["attendance_sample_size"]),
        ("avg_rating", kpis["avg_rating"]),
        ("avg_clarity_rating", kpis["avg_clarity_rating"]),
        ("rating_sample_size", kpis["rating_sample_size"]),
        ("avg_mastery_score", kpis["avg_mastery_score"]),
        ("avg_mastery_delta", kpis["avg_mastery_delta"]),
    ]
    for metric, val in kpi_items:
        writer.writerow([metric, _format_csv_value(val)])
        row_count += 1

    # Section 2: De-identified topic progress totals & sample sizes
    writer.writerow([])
    writer.writerow(["SECTION", "TOPIC_PROGRESS_SUMMARY"])
    writer.writerow(
        [
            "topic_id",
            "subject_code",
            "topic_name",
            "progress_entry_count",
            "avg_mastery_score",
            "assessed_student_count",
            "flagged_weak_percent",
        ]
    )
    for topic in topic_rows:
        writer.writerow(
            [
                topic["topic_id"],
                _format_csv_value(topic["subject_code"]),
                _format_csv_value(topic["topic_name"]),
                topic["progress_entry_count"],
                _format_csv_value(topic["avg_mastery_score"]),
                topic["assessed_student_count"],
                _format_csv_value(topic["flagged_weak_percent"]),
            ]
        )
        row_count += 1

    # Section 3: Tutor performance leaderboard (no emails, no student PII, no notes)
    writer.writerow([])
    writer.writerow(["SECTION", "TUTOR_PERFORMANCE_LEADERBOARD"])
    writer.writerow(
        [
            "tutor_id",
            "tutor_name",
            "approved_subjects",
            "completed_sessions",
            "attendance_rate",
            "avg_rating",
            "avg_clarity_rating",
            "review_count",
            "weekly_booked_hours",
            "max_weekly_hours",
        ]
    )
    for tutor in overview["tutor_leaderboard"]:
        writer.writerow(
            [
                tutor["tutor_id"],
                _format_csv_value(tutor["tutor_name"]),
                _format_csv_value("; ".join(tutor["approved_subjects"])),
                tutor["completed_sessions"],
                _format_csv_value(tutor["attendance_rate"]),
                _format_csv_value(tutor["avg_rating"]),
                _format_csv_value(tutor["avg_clarity_rating"]),
                tutor["review_count"],
                _format_csv_value(tutor["weekly_booked_hours"]),
                tutor["max_weekly_hours"],
            ]
        )
        row_count += 1

    serialized_filters = {
        "department": department,
        "subject_id": subject_id,
        "date_from": date_from.isoformat() if date_from is not None else None,
        "date_to": date_to.isoformat() if date_to is not None else None,
    }
    record_audit_log(
        user=actor,
        action="ANALYTICS_EXPORTED",
        entity_name="AnalyticsReport",
        entity_id="overview_csv",
        summary=f"Exported de-identified coordinator analytics CSV ({row_count} rows).",
        metadata={
            "filters": serialized_filters,
            "row_count": row_count,
        },
    )

    return buffer.getvalue(), row_count

