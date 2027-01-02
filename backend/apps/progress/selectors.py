"""Read selectors for student progress summaries and coordinator analytics."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from typing import Any

from django.db.models import (
    Avg,
    Count,
    DurationField,
    ExpressionWrapper,
    F,
    Prefetch,
    Q,
    Sum,
    Window,
)
from django.db.models.functions import Lag, TruncWeek
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import TutorProfile, TutorSubjectOffering
from apps.diagnostics.models import QuizAnswer
from apps.diagnostics.selectors import WEAK_TOPIC_THRESHOLD
from apps.progress.filters import resolve_date_bounds
from apps.progress.models import Attendance, LearningProgress, TutorEvaluation
from apps.scheduling.models import TutoringSession


def _load_quiz_topic_baselines(
    *,
    student_ids: set[int],
    topic_ids: set[int],
) -> dict[tuple[int, int], tuple[list[datetime], list[float]]]:
    """Load chronological diagnostic quiz topic accuracies per (student_id, topic_id) in 1 query."""
    if not student_ids or not topic_ids:
        return {}

    rows = (
        QuizAnswer.objects.filter(
            attempt__student_id__in=student_ids,
            question__topic_id__in=topic_ids,
        )
        .values("attempt__student_id", "attempt_id", "attempt__attempted_at", "question__topic_id")
        .annotate(
            total_questions=Count("id"),
            correct_questions=Count("id", filter=Q(is_correct=True)),
        )
        .order_by("attempt__attempted_at", "attempt_id")
    )

    timestamps_by_key: dict[tuple[int, int], list[datetime]] = defaultdict(list)
    scores_by_key: dict[tuple[int, int], list[float]] = defaultdict(list)
    for row in rows:
        total_q = row["total_questions"]
        if not total_q:
            continue
        key = (row["attempt__student_id"], row["question__topic_id"])
        accuracy = (row["correct_questions"] / total_q) * 100.0
        timestamps_by_key[key].append(row["attempt__attempted_at"])
        scores_by_key[key].append(accuracy)

    return {key: (timestamps_by_key[key], scores_by_key[key]) for key in timestamps_by_key}


def _find_latest_quiz_baseline(
    baselines: dict[tuple[int, int], tuple[list[datetime], list[float]]],
    *,
    student_id: int,
    topic_id: int,
    before_or_at: datetime,
) -> float | None:
    """Return latest diagnostic quiz topic accuracy at or before `before_or_at`, or None."""
    series = baselines.get((student_id, topic_id))
    if not series:
        return None
    timestamps, scores = series
    idx = bisect_right(timestamps, before_or_at) - 1
    if idx < 0:
        return None
    return scores[idx]


def get_student_progress_summary(
    *,
    student_id: int,
    subject_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[str, Any]:
    """Compute attendance stats, tutoring hours, subject trends, and mastery delta timeline."""
    now = timezone.now()
    start_dt, end_dt_exclusive = resolve_date_bounds(date_from, date_to)

    # 1. Past non-cancelled sessions aggregation (1 SQL query)
    sessions_qs = TutoringSession.objects.filter(
        student_id=student_id,
    ).filter(
        Q(status=TutoringSession.Status.COMPLETED)
        | Q(status=TutoringSession.Status.SCHEDULED, start_at__lte=now)
    )
    if subject_id is not None:
        sessions_qs = sessions_qs.filter(request__subject_id=subject_id)
    if start_dt is not None:
        sessions_qs = sessions_qs.filter(start_at__gte=start_dt)
    if end_dt_exclusive is not None:
        sessions_qs = sessions_qs.filter(start_at__lt=end_dt_exclusive)

    session_agg = sessions_qs.aggregate(
        total_sessions=Count("id"),
        attended_sessions=Count(
            "id",
            filter=Q(
                attendance__attendance_status__in=[
                    Attendance.AttendanceStatus.PRESENT,
                    Attendance.AttendanceStatus.LATE,
                ]
            ),
        ),
        total_duration_minutes=Sum(
            "attendance__actual_duration_minutes",
            filter=Q(
                attendance__attendance_status__in=[
                    Attendance.AttendanceStatus.PRESENT,
                    Attendance.AttendanceStatus.LATE,
                ],
                attendance__actual_duration_minutes__isnull=False,
            ),
        ),
    )

    total_sessions = session_agg["total_sessions"] or 0
    attended_sessions = session_agg["attended_sessions"] or 0
    attendance_rate = (
        round((attended_sessions / total_sessions) * 100.0, 2) if total_sessions > 0 else None
    )
    total_minutes = session_agg["total_duration_minutes"] or 0
    total_tutoring_hours = round(total_minutes / 60.0, 2)

    # 2. Load chronological LearningProgress history for accurate baseline deltas (1 SQL query)
    # Keep entries prior to date_from so deltas at the start of the window remain accurate.
    progress_qs = (
        LearningProgress.objects.filter(
            session__student_id=student_id,
        )
        .exclude(session__status=TutoringSession.Status.CANCELLED)
        .select_related("session", "session__request__subject", "topic")
        .order_by("created_at", "id")
    )
    if subject_id is not None:
        progress_qs = progress_qs.filter(session__request__subject_id=subject_id)

    all_entries = list(progress_qs)
    topic_ids = {entry.topic_id for entry in all_entries if entry.topic_id is not None}

    # 3. Load diagnostic quiz topic baselines in 1 SQL query
    quiz_baselines = _load_quiz_topic_baselines(
        student_ids={student_id},
        topic_ids=topic_ids,
    )

    last_score_by_topic: dict[int, int] = {}
    timeline: list[dict[str, Any]] = []
    subject_buckets: dict[int, dict[str, Any]] = {}

    for entry in all_entries:
        delta: float | None = None
        if entry.topic_id is not None:
            if entry.topic_id in last_score_by_topic:
                delta = round(float(entry.progress_score - last_score_by_topic[entry.topic_id]), 2)
            else:
                quiz_baseline = _find_latest_quiz_baseline(
                    quiz_baselines,
                    student_id=student_id,
                    topic_id=entry.topic_id,
                    before_or_at=entry.created_at,
                )
                if quiz_baseline is not None:
                    delta = round(float(entry.progress_score) - quiz_baseline, 2)
            last_score_by_topic[entry.topic_id] = entry.progress_score

        session_start = entry.session.start_at
        if start_dt is not None and session_start < start_dt:
            continue
        if end_dt_exclusive is not None and session_start >= end_dt_exclusive:
            continue

        subject = entry.session.request.subject
        timeline.append(
            {
                "id": entry.pk,
                "session_id": entry.session_id,
                "session_start_at": session_start,
                "subject_id": subject.pk,
                "subject_code": subject.code,
                "subject_title": subject.title,
                "topic_id": entry.topic_id,
                "topic_name": entry.topic.name if entry.topic is not None else None,
                "progress_score": entry.progress_score,
                "progress_delta": delta,
                "notes": entry.notes,
                "created_at": entry.created_at,
            }
        )

        bucket = subject_buckets.get(subject.pk)
        if bucket is None:
            bucket = {
                "subject_id": subject.pk,
                "subject_code": subject.code,
                "subject_title": subject.title,
                "scores": [],
                "deltas": [],
            }
            subject_buckets[subject.pk] = bucket
        bucket["scores"].append(entry.progress_score)
        if delta is not None:
            bucket["deltas"].append(delta)

    avg_progress_score = (
        round(sum(item["progress_score"] for item in timeline) / len(timeline), 2)
        if timeline
        else None
    )

    subject_trends = [
        {
            "subject_id": bucket["subject_id"],
            "subject_code": bucket["subject_code"],
            "subject_title": bucket["subject_title"],
            "entry_count": len(bucket["scores"]),
            "avg_progress_score": round(sum(bucket["scores"]) / len(bucket["scores"]), 2),
            "latest_progress_score": bucket["scores"][-1],
            "avg_progress_delta": (
                round(sum(bucket["deltas"]) / len(bucket["deltas"]), 2)
                if bucket["deltas"]
                else None
            ),
        }
        for bucket in sorted(subject_buckets.values(), key=lambda b: b["subject_code"])
    ]

    return {
        "student_id": student_id,
        "total_sessions": total_sessions,
        "attended_sessions": attended_sessions,
        "attendance_rate": attendance_rate,
        "total_tutoring_hours": total_tutoring_hours,
        "avg_progress_score": avg_progress_score,
        "subject_trends": subject_trends,
        "timeline": timeline,
    }


def _compute_cohort_mastery_kpis(
    *,
    department: str | None,
    subject_id: int | None,
    start_dt: datetime | None,
    end_dt_exclusive: datetime | None,
) -> tuple[float | None, float | None]:
    """Compute filtered avg_mastery_score and avg_mastery_delta in <= 2 SQL queries."""
    progress_qs = LearningProgress.objects.exclude(
        session__status=TutoringSession.Status.CANCELLED
    )
    if department:
        progress_qs = progress_qs.filter(
            session__request__subject__department__iexact=department
        )
    if subject_id is not None:
        progress_qs = progress_qs.filter(session__request__subject_id=subject_id)

    annotated_rows = list(
        progress_qs.annotate(
            prev_topic_score=Window(
                expression=Lag("progress_score"),
                partition_by=[F("session__student_id"), F("topic_id")],
                order_by=[F("created_at").asc(), F("id").asc()],
            )
        ).values(
            "session__student_id",
            "session__start_at",
            "topic_id",
            "progress_score",
            "created_at",
            "prev_topic_score",
        )
    )

    in_window_rows: list[dict[str, Any]] = []
    quiz_lookup_students: set[int] = set()
    quiz_lookup_topics: set[int] = set()

    for row in annotated_rows:
        session_start = row["session__start_at"]
        if start_dt is not None and session_start < start_dt:
            continue
        if end_dt_exclusive is not None and session_start >= end_dt_exclusive:
            continue
        in_window_rows.append(row)
        if row["topic_id"] is not None and row["prev_topic_score"] is None:
            quiz_lookup_students.add(row["session__student_id"])
            quiz_lookup_topics.add(row["topic_id"])

    if not in_window_rows:
        return None, None

    quiz_baselines = _load_quiz_topic_baselines(
        student_ids=quiz_lookup_students,
        topic_ids=quiz_lookup_topics,
    )

    scores: list[int] = []
    deltas: list[float] = []
    for row in in_window_rows:
        score = row["progress_score"]
        scores.append(score)
        topic_id = row["topic_id"]
        if topic_id is None:
            continue
        if row["prev_topic_score"] is not None:
            deltas.append(float(score - row["prev_topic_score"]))
        else:
            baseline = _find_latest_quiz_baseline(
                quiz_baselines,
                student_id=row["session__student_id"],
                topic_id=topic_id,
                before_or_at=row["created_at"],
            )
            if baseline is not None:
                deltas.append(float(score) - baseline)

    avg_mastery_score = round(sum(scores) / len(scores), 2)
    avg_mastery_delta = round(sum(deltas) / len(deltas), 2) if deltas else None
    return avg_mastery_score, avg_mastery_delta


def _compute_topic_assessment_stats(
    *,
    department: str | None,
    subject_id: int | None,
    start_dt: datetime | None,
    end_dt_exclusive: datetime | None,
) -> dict[int, dict[str, Any]]:
    """Compute per-topic latest assessed student counts and weak (<70%) percentages in 1 query."""
    quiz_answers_qs = QuizAnswer.objects.all()
    if department:
        quiz_answers_qs = quiz_answers_qs.filter(
            question__topic__subject__department__iexact=department
        )
    if subject_id is not None:
        quiz_answers_qs = quiz_answers_qs.filter(question__topic__subject_id=subject_id)
    if start_dt is not None:
        quiz_answers_qs = quiz_answers_qs.filter(attempt__attempted_at__gte=start_dt)
    if end_dt_exclusive is not None:
        quiz_answers_qs = quiz_answers_qs.filter(attempt__attempted_at__lt=end_dt_exclusive)

    attempt_topic_rows = (
        quiz_answers_qs.values(
            "attempt__student_id",
            "attempt_id",
            "attempt__attempted_at",
            "question__topic_id",
            "question__topic__name",
            "question__topic__subject__code",
        )
        .annotate(
            total_questions=Count("id"),
            correct_questions=Count("id", filter=Q(is_correct=True)),
        )
        .order_by("attempt__attempted_at", "attempt_id")
    )

    latest_accuracy_by_student_topic: dict[tuple[int, int], float] = {}
    topic_meta: dict[int, tuple[str, str]] = {}

    for row in attempt_topic_rows:
        total_q = row["total_questions"]
        if not total_q:
            continue
        topic_id = row["question__topic_id"]
        student_id = row["attempt__student_id"]
        topic_meta[topic_id] = (
            row["question__topic__name"],
            row["question__topic__subject__code"],
        )
        latest_accuracy_by_student_topic[(student_id, topic_id)] = (
            row["correct_questions"] / total_q
        ) * 100.0

    counts_by_topic: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    for (_, topic_id), accuracy in latest_accuracy_by_student_topic.items():
        counts_by_topic[topic_id][0] += 1
        if accuracy < WEAK_TOPIC_THRESHOLD:
            counts_by_topic[topic_id][1] += 1

    stats: dict[int, dict[str, Any]] = {}
    for topic_id, (student_count, flagged_count) in counts_by_topic.items():
        topic_name, subject_code = topic_meta[topic_id]
        stats[topic_id] = {
            "topic_id": topic_id,
            "topic_name": topic_name,
            "subject_code": subject_code,
            "student_count": student_count,
            "flagged_count": flagged_count,
            "flagged_percent": round((flagged_count / student_count) * 100.0, 2),
        }
    return stats


def _build_coordinator_analytics(
    *,
    department: str | None = None,
    subject_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    """Compute coordinator analytics overview along with full per-topic assessment stats."""
    now = timezone.now()
    local_tz = timezone.get_current_timezone()
    start_dt, end_dt_exclusive = resolve_date_bounds(date_from, date_to)

    # Base queryset of past non-cancelled sessions matching filters
    past_non_cancelled = TutoringSession.objects.filter(
        Q(status=TutoringSession.Status.COMPLETED)
        | Q(status=TutoringSession.Status.SCHEDULED, start_at__lte=now)
    )
    if department:
        past_non_cancelled = past_non_cancelled.filter(
            request__subject__department__iexact=department
        )
    if subject_id is not None:
        past_non_cancelled = past_non_cancelled.filter(request__subject_id=subject_id)
    if start_dt is not None:
        past_non_cancelled = past_non_cancelled.filter(start_at__gte=start_dt)
    if end_dt_exclusive is not None:
        past_non_cancelled = past_non_cancelled.filter(start_at__lt=end_dt_exclusive)

    attended_filter = Q(
        attendance__attendance_status__in=[
            Attendance.AttendanceStatus.PRESENT,
            Attendance.AttendanceStatus.LATE,
        ],
        attendance__tutor_present=True,
    )

    # 1. Session & attendance KPIs (1 SQL query)
    session_agg = past_non_cancelled.aggregate(
        total_sessions=Count("id"),
        completed_sessions=Count("id", filter=Q(status=TutoringSession.Status.COMPLETED)),
        attended_sessions=Count("id", filter=attended_filter),
    )
    total_sessions = session_agg["total_sessions"] or 0
    completed_sessions = session_agg["completed_sessions"] or 0
    attended_sessions = session_agg["attended_sessions"] or 0
    attendance_sample_size = total_sessions
    attendance_rate = (
        round((attended_sessions / total_sessions) * 100.0, 2) if total_sessions > 0 else None
    )

    # 2. Evaluation KPIs (1 SQL query)
    eval_qs = TutorEvaluation.objects.exclude(session__status=TutoringSession.Status.CANCELLED)
    if department:
        eval_qs = eval_qs.filter(session__request__subject__department__iexact=department)
    if subject_id is not None:
        eval_qs = eval_qs.filter(session__request__subject_id=subject_id)
    if start_dt is not None:
        eval_qs = eval_qs.filter(session__start_at__gte=start_dt)
    if end_dt_exclusive is not None:
        eval_qs = eval_qs.filter(session__start_at__lt=end_dt_exclusive)

    eval_agg = eval_qs.aggregate(
        avg_rating=Avg("rating"),
        avg_clarity_rating=Avg("clarity_rating"),
        rating_sample_size=Count("id"),
    )
    rating_sample_size = eval_agg["rating_sample_size"] or 0
    avg_rating = (
        round(float(eval_agg["avg_rating"]), 2) if eval_agg["avg_rating"] is not None else None
    )
    avg_clarity_rating = (
        round(float(eval_agg["avg_clarity_rating"]), 2)
        if eval_agg["avg_clarity_rating"] is not None
        else None
    )

    # 3. Mastery KPIs (<= 2 SQL queries)
    avg_mastery_score, avg_mastery_delta = _compute_cohort_mastery_kpis(
        department=department,
        subject_id=subject_id,
        start_dt=start_dt,
        end_dt_exclusive=end_dt_exclusive,
    )

    # 4. ISO weekly completion & attendance series (1 SQL query)
    weekly_rows = (
        past_non_cancelled.annotate(week_start=TruncWeek("start_at", tzinfo=local_tz))
        .values("week_start")
        .annotate(
            completed_count=Count("id", filter=Q(status=TutoringSession.Status.COMPLETED)),
            attended_count=Count("id", filter=attended_filter),
        )
        .order_by("week_start")
    )
    weekly_series = [
        {
            "week_start": timezone.localtime(row["week_start"], local_tz).date(),
            "completed_count": row["completed_count"],
            "attended_count": row["attended_count"],
        }
        for row in weekly_rows
    ]

    # 5. Top weak topics ranked by % assessed students < 70% (1 SQL query)
    topic_assessment_stats = _compute_topic_assessment_stats(
        department=department,
        subject_id=subject_id,
        start_dt=start_dt,
        end_dt_exclusive=end_dt_exclusive,
    )
    top_weak_topics = [
        {
            "topic_id": item["topic_id"],
            "topic_name": item["topic_name"],
            "subject_code": item["subject_code"],
            "flagged_percent": item["flagged_percent"],
            "student_count": item["student_count"],
        }
        for item in sorted(
            (item for item in topic_assessment_stats.values() if item["flagged_count"] > 0),
            key=lambda x: (
                -x["flagged_percent"],
                -x["student_count"],
                x["subject_code"],
                x["topic_name"],
            ),
        )
    ]

    # 6. Active/approved tutor leaderboard (constant O(1) SQL queries, no N+1)
    tutor_qs = TutorProfile.objects.filter(
        user__is_active=True,
        user__base_role=User.BaseRole.STUDENT,
        user__tutor_status=User.TutorStatus.APPROVED,
    ).select_related("user")

    if department:
        tutor_qs = tutor_qs.filter(
            Q(
                subject_offerings__approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
                subject_offerings__subject__department__iexact=department,
            )
            | Q(tutor_sessions__request__subject__department__iexact=department)
        ).distinct()
    if subject_id is not None:
        tutor_qs = tutor_qs.filter(
            Q(
                subject_offerings__approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
                subject_offerings__subject_id=subject_id,
            )
            | Q(tutor_sessions__request__subject_id=subject_id)
        ).distinct()

    approved_offerings_prefetch = Prefetch(
        "subject_offerings",
        queryset=TutorSubjectOffering.objects.filter(
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
        )
        .select_related("subject")
        .order_by("subject__code"),
        to_attr="approved_offerings_list",
    )
    tutors = list(
        tutor_qs.prefetch_related(approved_offerings_prefetch).order_by("user__full_name", "pk")
    )
    tutor_ids = [tutor.pk for tutor in tutors]

    tutor_session_map: dict[int, dict[str, Any]] = {}
    tutor_eval_map: dict[int, dict[str, Any]] = {}
    tutor_weekly_hours_map: dict[int, float] = {}

    if tutor_ids:
        tutor_session_map = {
            row["tutor_id"]: row
            for row in past_non_cancelled.filter(tutor_id__in=tutor_ids)
            .values("tutor_id")
            .annotate(
                total_sessions=Count("id"),
                completed_sessions=Count("id", filter=Q(status=TutoringSession.Status.COMPLETED)),
                attended_sessions=Count("id", filter=attended_filter),
            )
        }

        tutor_eval_map = {
            row["session__tutor_id"]: row
            for row in eval_qs.filter(session__tutor_id__in=tutor_ids)
            .values("session__tutor_id")
            .annotate(
                avg_rating=Avg("rating"),
                avg_clarity_rating=Avg("clarity_rating"),
                review_count=Count("id"),
            )
        }

        today_local = timezone.localdate(now)
        iso_week_start = today_local - timedelta(days=today_local.weekday())
        week_start_dt = datetime.combine(iso_week_start, time.min, tzinfo=local_tz)
        week_end_dt = datetime.combine(
            iso_week_start + timedelta(days=7),
            time.min,
            tzinfo=local_tz,
        )
        duration_expr = ExpressionWrapper(
            F("end_at") - F("start_at"),
            output_field=DurationField(),
        )
        for row in (
            TutoringSession.objects.filter(
                tutor_id__in=tutor_ids,
                status__in=[
                    TutoringSession.Status.SCHEDULED,
                    TutoringSession.Status.COMPLETED,
                ],
                start_at__gte=week_start_dt,
                start_at__lt=week_end_dt,
            )
            .values("tutor_id")
            .annotate(total_duration=Sum(duration_expr))
        ):
            total_duration = row["total_duration"]
            if total_duration is not None:
                tutor_weekly_hours_map[row["tutor_id"]] = round(
                    total_duration.total_seconds() / 3600.0, 2
                )

    tutor_leaderboard = []
    for tutor in tutors:
        sess_stats = tutor_session_map.get(tutor.pk, {})
        t_total = sess_stats.get("total_sessions", 0) or 0
        t_completed = sess_stats.get("completed_sessions", 0) or 0
        t_attended = sess_stats.get("attended_sessions", 0) or 0
        t_attendance_rate = round((t_attended / t_total) * 100.0, 2) if t_total > 0 else None

        eval_stats = tutor_eval_map.get(tutor.pk, {})
        t_review_count = eval_stats.get("review_count", 0) or 0
        t_avg_rating = (
            round(float(eval_stats["avg_rating"]), 2)
            if eval_stats.get("avg_rating") is not None
            else None
        )
        t_avg_clarity = (
            round(float(eval_stats["avg_clarity_rating"]), 2)
            if eval_stats.get("avg_clarity_rating") is not None
            else None
        )

        tutor_leaderboard.append(
            {
                "tutor_id": tutor.user_id,
                "tutor_name": tutor.user.full_name,
                "approved_subjects": [
                    offering.subject.code for offering in tutor.approved_offerings_list
                ],
                "completed_sessions": t_completed,
                "attendance_rate": t_attendance_rate,
                "avg_rating": t_avg_rating,
                "avg_clarity_rating": t_avg_clarity,
                "review_count": t_review_count,
                "weekly_booked_hours": tutor_weekly_hours_map.get(tutor.pk, 0.0),
                "max_weekly_hours": tutor.max_weekly_hours,
            }
        )

    tutor_leaderboard.sort(
        key=lambda item: (
            -item["completed_sessions"],
            -(item["avg_rating"] if item["avg_rating"] is not None else -1.0),
            -(item["avg_clarity_rating"] if item["avg_clarity_rating"] is not None else -1.0),
            item["tutor_name"],
            item["tutor_id"],
        )
    )

    overview = {
        "kpis": {
            "total_sessions": total_sessions,
            "completed_sessions": completed_sessions,
            "attendance_rate": attendance_rate,
            "attendance_sample_size": attendance_sample_size,
            "avg_rating": avg_rating,
            "avg_clarity_rating": avg_clarity_rating,
            "rating_sample_size": rating_sample_size,
            "avg_mastery_score": avg_mastery_score,
            "avg_mastery_delta": avg_mastery_delta,
        },
        "weekly_series": weekly_series,
        "top_weak_topics": top_weak_topics,
        "tutor_leaderboard": tutor_leaderboard,
    }
    return overview, topic_assessment_stats


def get_coordinator_analytics_overview(
    *,
    department: str | None = None,
    subject_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[str, Any]:
    """Compute coordinator analytics KPIs, weekly series, weak topics, and tutor leaderboard."""
    overview, _ = _build_coordinator_analytics(
        department=department,
        subject_id=subject_id,
        date_from=date_from,
        date_to=date_to,
    )
    return overview


def get_topic_progress_export_rows(
    *,
    department: str | None = None,
    subject_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    topic_assessment_stats: dict[int, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Aggregate de-identified per-topic progress totals and sample sizes for CSV export."""
    start_dt, end_dt_exclusive = resolve_date_bounds(date_from, date_to)

    progress_qs = LearningProgress.objects.filter(topic__isnull=False).exclude(
        session__status=TutoringSession.Status.CANCELLED
    )
    if department:
        progress_qs = progress_qs.filter(
            session__request__subject__department__iexact=department
        )
    if subject_id is not None:
        progress_qs = progress_qs.filter(session__request__subject_id=subject_id)
    if start_dt is not None:
        progress_qs = progress_qs.filter(session__start_at__gte=start_dt)
    if end_dt_exclusive is not None:
        progress_qs = progress_qs.filter(session__start_at__lt=end_dt_exclusive)

    progress_rows = (
        progress_qs.values("topic_id", "topic__name", "topic__subject__code")
        .annotate(
            progress_entry_count=Count("id"),
            avg_mastery_score=Avg("progress_score"),
        )
        .order_by("topic__subject__code", "topic__name")
    )

    topic_map: dict[int, dict[str, Any]] = {}
    for row in progress_rows:
        topic_id = row["topic_id"]
        topic_map[topic_id] = {
            "topic_id": topic_id,
            "subject_code": row["topic__subject__code"],
            "topic_name": row["topic__name"],
            "progress_entry_count": row["progress_entry_count"],
            "avg_mastery_score": (
                round(float(row["avg_mastery_score"]), 2)
                if row["avg_mastery_score"] is not None
                else None
            ),
            "assessed_student_count": 0,
            "flagged_weak_percent": None,
        }

    assessment_stats = (
        topic_assessment_stats
        if topic_assessment_stats is not None
        else _compute_topic_assessment_stats(
            department=department,
            subject_id=subject_id,
            start_dt=start_dt,
            end_dt_exclusive=end_dt_exclusive,
        )
    )
    for topic_id, stat in assessment_stats.items():
        entry = topic_map.get(topic_id)
        if entry is None:
            entry = {
                "topic_id": topic_id,
                "subject_code": stat["subject_code"],
                "topic_name": stat["topic_name"],
                "progress_entry_count": 0,
                "avg_mastery_score": None,
                "assessed_student_count": stat["student_count"],
                "flagged_weak_percent": stat["flagged_percent"],
            }
            topic_map[topic_id] = entry
        else:
            entry["assessed_student_count"] = stat["student_count"]
            entry["flagged_weak_percent"] = stat["flagged_percent"]

    return sorted(
        topic_map.values(),
        key=lambda item: (item["subject_code"], item["topic_name"], item["topic_id"]),
    )
