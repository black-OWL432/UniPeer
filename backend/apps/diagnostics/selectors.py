"""Read-only selectors for diagnostic weak-topic mastery and tutor recommendations."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Any

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Avg, Count, Q
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import Subject, Topic, TutorSubjectOffering
from apps.common.exceptions import DomainValidationError
from apps.diagnostics.models import QuizAnswer, QuizAttempt
from apps.progress.models import LearningProgress, TutorEvaluation
from apps.scheduling import selectors as scheduling_selectors
from apps.scheduling.models import TutoringSession

WEAK_TOPIC_THRESHOLD = 70.0
STRONG_TOPIC_THRESHOLD = 85.0
MAX_RECOMMENDATION_RANGE_DAYS = 14

_CLASSIFICATION_ORDER = {
    "WEAK": 0,
    "MODERATE": 1,
    "STRONG": 2,
}

GRADE_SCORE_MAP: dict[str, float] = {
    TutorSubjectOffering.AchievedGrade.A_PLUS: 100.0,
    TutorSubjectOffering.AchievedGrade.A: 95.0,
    TutorSubjectOffering.AchievedGrade.A_MINUS: 88.0,
    TutorSubjectOffering.AchievedGrade.B_PLUS: 78.0,
    TutorSubjectOffering.AchievedGrade.B: 70.0,
}


def classify_topic_accuracy(accuracy: float) -> str:
    """Classify a topic accuracy percentage into WEAK, MODERATE, or STRONG."""
    if accuracy < WEAK_TOPIC_THRESHOLD:
        return "WEAK"
    if accuracy < STRONG_TOPIC_THRESHOLD:
        return "MODERATE"
    return "STRONG"


def build_attempt_topic_breakdown(answers: Iterable[QuizAnswer]) -> list[dict[str, Any]]:
    """Compute per-topic accuracy and status breakdown from prefetched QuizAnswer rows."""
    buckets: dict[int, dict[str, Any]] = {}
    for ans in answers:
        topic = ans.question.topic
        bucket = buckets.get(topic.id)
        if bucket is None:
            bucket = {
                "topic_id": topic.id,
                "topic_name": topic.name,
                "correct": 0,
                "total": 0,
            }
            buckets[topic.id] = bucket
        bucket["total"] += 1
        if ans.is_correct:
            bucket["correct"] += 1

    breakdown: list[dict[str, Any]] = []
    for item in buckets.values():
        total = item["total"]
        correct = item["correct"]
        accuracy = round((correct / total) * 100.0, 2) if total else 0.0
        breakdown.append(
            {
                "topic_id": item["topic_id"],
                "topic_name": item["topic_name"],
                "correct": correct,
                "total": total,
                "accuracy": accuracy,
                "status": classify_topic_accuracy(accuracy),
            }
        )

    breakdown.sort(
        key=lambda row: (
            _CLASSIFICATION_ORDER[row["status"]],
            row["accuracy"],
            row["topic_name"],
            row["topic_id"],
        )
    )
    return breakdown


def _build_weak_topic_item(row: dict[str, Any]) -> dict[str, Any]:
    """Convert an aggregated QuizAnswer values row into the weak-topic payload dict."""
    total = int(row["total"])
    correct = int(row["correct"])
    accuracy = round((correct / total) * 100.0, 2) if total else 0.0
    classification = classify_topic_accuracy(accuracy)
    return {
        "topic_id": row["question__topic_id"],
        "topic_name": row["question__topic__name"],
        "subject_id": row["question__topic__subject_id"],
        "subject_code": row["question__topic__subject__code"],
        "correct": correct,
        "total": total,
        "accuracy": accuracy,
        "classification": classification,
    }


def _sort_weak_topics(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort weak-topic items with WEAK topics and lowest accuracy first."""
    items.sort(
        key=lambda item: (
            _CLASSIFICATION_ORDER[item["classification"]],
            item["accuracy"],
            item["subject_code"],
            item["topic_name"],
            item["topic_id"],
        )
    )
    return items


def get_students_weak_topics_batch(
    pairs: Iterable[tuple[int, int]],
    *,
    only_weak: bool = False,
) -> dict[tuple[int, int], list[dict[str, Any]]]:
    """Batch-fetch latest diagnostic topic mastery for (student_id, subject_id) pairs.

    Executes at most 2 SQL queries (1 PostgreSQL DISTINCT ON latest-attempts query +
    1 grouped QuizAnswer aggregation) regardless of the number of requested pairs.
    """
    unique_pairs = set(pairs)
    if not unique_pairs:
        return {}

    results: dict[tuple[int, int], list[dict[str, Any]]] = {pair: [] for pair in unique_pairs}

    by_subject: dict[int, list[int]] = defaultdict(list)
    by_student: dict[int, list[int]] = defaultdict(list)
    for student_id, subject_id in unique_pairs:
        by_subject[subject_id].append(student_id)
        by_student[student_id].append(subject_id)

    pair_filter = Q()
    if len(by_subject) <= len(by_student):
        for subject_id, student_ids in by_subject.items():
            pair_filter |= Q(quiz__subject_id=subject_id, student_id__in=student_ids)
    else:
        for student_id, subject_ids in by_student.items():
            pair_filter |= Q(student_id=student_id, quiz__subject_id__in=subject_ids)

    latest_attempt_ids = list(
        QuizAttempt.objects.filter(pair_filter)
        .order_by("student_id", "quiz_id", "-attempted_at", "-id")
        .distinct("student_id", "quiz_id")
        .values_list("id", flat=True)
    )
    if not latest_attempt_ids:
        return results

    aggregated_rows = (
        QuizAnswer.objects.filter(attempt_id__in=latest_attempt_ids)
        .values(
            "attempt__student_id",
            "attempt__quiz__subject_id",
            "question__topic_id",
            "question__topic__name",
            "question__topic__subject_id",
            "question__topic__subject__code",
        )
        .annotate(
            total=Count("id"),
            correct=Count("id", filter=Q(is_correct=True)),
        )
    )

    for row in aggregated_rows:
        item = _build_weak_topic_item(row)
        if only_weak and item["classification"] != "WEAK":
            continue
        key = (row["attempt__student_id"], row["attempt__quiz__subject_id"])
        if key in results:
            results[key].append(item)

    for items in results.values():
        _sort_weak_topics(items)

    return results


def get_student_weak_topics(
    student_id: int,
    subject_id: int | None = None,
    *,
    only_weak: bool = False,
) -> list[dict[str, Any]]:
    """Return latest diagnostic topic accuracy & classifications for a student.

    Aggregates across the student's latest attempt per quiz (optionally filtered by
    subject_id) and orders weak topics first.

    Item shape:
    {
        "topic_id": int,
        "topic_name": str,
        "subject_id": int,
        "subject_code": str,
        "correct": int,
        "total": int,
        "accuracy": float,
        "classification": "WEAK" | "MODERATE" | "STRONG",
    }
    """
    if subject_id is not None:
        return get_students_weak_topics_batch(
            [(student_id, subject_id)],
            only_weak=only_weak,
        )[(student_id, subject_id)]

    latest_attempt_ids = list(
        QuizAttempt.objects.filter(student_id=student_id)
        .order_by("quiz_id", "-attempted_at", "-id")
        .distinct("quiz_id")
        .values_list("id", flat=True)
    )
    if not latest_attempt_ids:
        return []

    aggregated_rows = (
        QuizAnswer.objects.filter(attempt_id__in=latest_attempt_ids)
        .values(
            "question__topic_id",
            "question__topic__name",
            "question__topic__subject_id",
            "question__topic__subject__code",
        )
        .annotate(
            total=Count("id"),
            correct=Count("id", filter=Q(is_correct=True)),
        )
    )

    results: list[dict[str, Any]] = []
    for row in aggregated_rows:
        item = _build_weak_topic_item(row)
        if only_weak and item["classification"] != "WEAK":
            continue
        results.append(item)

    return _sort_weak_topics(results)


def _parse_slot_start(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def _pick_next_slot(slots: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not slots:
        return None
    earliest = min(slots, key=lambda slot: _parse_slot_start(slot["start_at"]))
    return {
        "start_at": earliest["start_at"],
        "end_at": earliest["end_at"],
    }


def recommend_tutors(
    *,
    student: User,
    subject_id: int,
    topic_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[dict[str, Any]]:
    """Rank eligible approved tutors for a subject using the 5-factor match score (Plan §5.4)."""
    if not Subject.objects.filter(pk=subject_id).exists():
        raise DomainValidationError(
            detail="Subject does not exist.",
            code="VALIDATION_ERROR",
            errors={"subject_id": ["Subject does not exist."]},
        )

    if topic_id is not None:
        topic_subject_id = (
            Topic.objects.filter(pk=topic_id).values_list("subject_id", flat=True).first()
        )
        if topic_subject_id is None:
            raise DomainValidationError(
                detail="Topic does not exist.",
                code="VALIDATION_ERROR",
                errors={"topic_id": ["Topic does not exist."]},
            )
        if topic_subject_id != subject_id:
            raise DomainValidationError(
                detail="Topic does not belong to the requested subject.",
                code="VALIDATION_ERROR",
                errors={"topic_id": ["Topic does not belong to the requested subject."]},
            )

    effective_from = date_from or timezone.localdate()
    effective_to = date_to or (effective_from + timedelta(days=6))

    if effective_from > effective_to:
        raise DomainValidationError(
            detail="date_from cannot be after date_to.",
            code="VALIDATION_ERROR",
            errors={"date_from": ["date_from must be on or before date_to."]},
        )
    if (effective_to - effective_from).days + 1 > MAX_RECOMMENDATION_RANGE_DAYS:
        raise DomainValidationError(
            detail=f"Date range cannot exceed {MAX_RECOMMENDATION_RANGE_DAYS} days.",
            code="VALIDATION_ERROR",
            errors={
                "date_to": [
                    f"Date range cannot exceed {MAX_RECOMMENDATION_RANGE_DAYS} days."
                ]
            },
        )

    offerings = list(
        TutorSubjectOffering.objects.filter(
            subject_id=subject_id,
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
            tutor__user__is_active=True,
            tutor__user__base_role=User.BaseRole.STUDENT,
            tutor__user__tutor_status=User.TutorStatus.APPROVED,
        )
        .exclude(tutor__user_id=student.id)
        .select_related(
            "tutor",
            "tutor__user",
            "tutor__user__academic_profile",
        )
        .order_by("tutor_id")
    )
    if not offerings:
        return []

    tutor_ids = [offering.tutor_id for offering in offerings]

    eval_stats_by_tutor: dict[int, dict[str, Any]] = {
        row["session__tutor_id"]: row
        for row in TutorEvaluation.objects.filter(session__tutor_id__in=tutor_ids)
        .values("session__tutor_id")
        .annotate(
            review_count=Count("id"),
            avg_rating=Avg("rating"),
            avg_clarity_rating=Avg("clarity_rating"),
        )
    }

    target_topic_ids: set[int]
    if topic_id is not None:
        target_topic_ids = {topic_id}
    else:
        weak_topics = get_student_weak_topics(
            student.id,
            subject_id=subject_id,
            only_weak=True,
        )
        target_topic_ids = {item["topic_id"] for item in weak_topics}

    topic_matched_tutor_ids: set[int] = set()
    if target_topic_ids:
        topic_matched_tutor_ids = set(
            LearningProgress.objects.filter(
                session__tutor_id__in=tutor_ids,
                session__status=TutoringSession.Status.COMPLETED,
                topic_id__in=target_topic_ids,
                progress_score__gte=70,
            )
            .values_list("session__tutor_id", flat=True)
            .distinct()
        )

    slots_by_tutor = scheduling_selectors.compute_available_slots_batch(
        tutor_ids=tutor_ids,
        student_id=student.id,
        date_from=effective_from,
        date_to=effective_to,
        duration_minutes=60,
    )
    booked_hours_by_tutor = scheduling_selectors.get_tutors_weekly_booked_hours_batch(
        tutor_ids=tutor_ids,
        reference_date=effective_from,
    )

    recommendations: list[dict[str, Any]] = []
    for offering in offerings:
        tutor_profile = offering.tutor
        tutor_user = tutor_profile.user
        tutor_id = tutor_profile.pk

        slots = slots_by_tutor.get(tutor_id, [])
        raw_booked_hours = booked_hours_by_tutor.get(tutor_id, 0.0)

        available_slot_count = len(slots)
        booked_hours = max(0.0, float(raw_booked_hours))
        max_weekly_hours = tutor_profile.max_weekly_hours

        s_grade = GRADE_SCORE_MAP[offering.achieved_grade]
        s_availability = float(min(100, available_slot_count * 20))

        eval_row = eval_stats_by_tutor.get(tutor_id)
        if eval_row and eval_row["review_count"]:
            review_count = int(eval_row["review_count"])
            avg_rating = float(eval_row["avg_rating"])
            avg_clarity_rating = float(eval_row["avg_clarity_rating"])
            avg_blended = (avg_rating + avg_clarity_rating) / 2.0
            s_rating = ((review_count * avg_blended + 3.0 * 4.2) / (review_count + 3.0)) * 20.0
        else:
            review_count = 0
            avg_rating = None
            avg_clarity_rating = None
            s_rating = ((3.0 * 4.2) / 3.0) * 20.0

        remaining_hours = max(0.0, float(max_weekly_hours) - booked_hours)
        s_capacity = (
            (remaining_hours / float(max_weekly_hours)) * 100.0
            if max_weekly_hours > 0
            else 0.0
        )
        s_topic = 100.0 if tutor_id in topic_matched_tutor_ids else 50.0

        match_score = round(
            0.30 * s_grade
            + 0.25 * s_availability
            + 0.20 * s_rating
            + 0.15 * s_capacity
            + 0.10 * s_topic,
            2,
        )

        try:
            program = tutor_user.academic_profile.program
        except ObjectDoesNotExist:
            program = ""

        recommendations.append(
            {
                "tutor_id": tutor_id,
                "full_name": tutor_user.full_name,
                "bio": tutor_profile.bio,
                "program": program,
                "achieved_grade": offering.achieved_grade,
                "match_score": match_score,
                "score_breakdown": {
                    "grade": round(s_grade, 2),
                    "availability": round(s_availability, 2),
                    "rating": round(s_rating, 2),
                    "capacity": round(s_capacity, 2),
                    "topic": round(s_topic, 2),
                },
                "avg_rating": round(avg_rating, 2) if avg_rating is not None else None,
                "avg_clarity_rating": (
                    round(avg_clarity_rating, 2) if avg_clarity_rating is not None else None
                ),
                "review_count": review_count,
                "booked_hours": round(booked_hours, 2),
                "max_weekly_hours": max_weekly_hours,
                "available_slot_count": available_slot_count,
                "next_available_slot": _pick_next_slot(slots),
            }
        )

    recommendations.sort(
        key=lambda item: (
            -item["match_score"],
            -item["available_slot_count"],
            -(item["avg_rating"] or 0.0),
            item["tutor_id"],
        )
    )
    return recommendations
