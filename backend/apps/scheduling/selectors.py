"""Scheduling selectors for weekly booked hours, interval math, and conflict-free slots."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import TutorProfile
from apps.common.exceptions import DomainValidationError
from apps.scheduling.models import (
    TutorAvailability,
    TutoringRequest,
    TutoringSession,
    WeeklyClassBlock,
)

KL_TIMEZONE_NAME = "Asia/Kuala_Lumpur"
KL_TZ = ZoneInfo(KL_TIMEZONE_NAME)
ALLOWED_SLOT_DURATIONS: tuple[int, ...] = (30, 60, 90, 120)
MAX_SLOT_DATE_RANGE_DAYS = 14


def to_local_date(value: date | datetime) -> date:
    """Convert a date or timezone-aware datetime to a calendar date in Asia/Kuala_Lumpur."""
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            return value.date()
        return value.astimezone(KL_TZ).date()
    return value


def iso_week_bounds(reference_date: date | datetime) -> tuple[date, datetime, datetime]:
    """Return (monday_date, week_start_dt, week_end_dt) for the ISO week in Asia/Kuala_Lumpur."""
    ref_date = to_local_date(reference_date)
    week_start_date = ref_date - timedelta(days=ref_date.weekday())
    week_start = datetime.combine(week_start_date, time.min, tzinfo=KL_TZ)
    week_end = week_start + timedelta(days=7)
    return week_start_date, week_start, week_end


def time_to_seconds(value: time) -> int:
    """Convert a time-of-day to integer seconds since midnight."""
    return value.hour * 3600 + value.minute * 60 + value.second


def merge_intervals[T: (int, datetime)](intervals: list[tuple[T, T]]) -> list[tuple[T, T]]:
    """Merge overlapping or adjacent half-open intervals [start, end)."""
    valid = [(start, end) for start, end in intervals if start < end]
    if not valid:
        return []
    valid.sort(key=lambda pair: (pair[0], pair[1]))
    merged: list[tuple[T, T]] = [valid[0]]
    for start, end in valid[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            if end > prev_end:
                merged[-1] = (prev_start, end)
        else:
            merged.append((start, end))
    return merged


def subtract_intervals[T: (int, datetime)](
    base: list[tuple[T, T]],
    blockers: list[tuple[T, T]],
) -> list[tuple[T, T]]:
    """Subtract half-open blocker intervals from base intervals."""
    merged_base = merge_intervals(base)
    if not merged_base:
        return []
    merged_blockers = merge_intervals(blockers)
    if not merged_blockers:
        return merged_base

    result: list[tuple[T, T]] = []
    for base_start, base_end in merged_base:
        cursor = base_start
        for block_start, block_end in merged_blockers:
            if block_end <= cursor:
                continue
            if block_start >= base_end:
                break
            if block_start > cursor:
                result.append((cursor, block_start))
            cursor = block_end if block_end > cursor else cursor
            if cursor >= base_end:
                break
        if cursor < base_end:
            result.append((cursor, base_end))
    return result


def interval_is_covered[T: (int, datetime)](
    target: tuple[T, T],
    containers: list[tuple[T, T]],
) -> bool:
    """Return True if half-open interval target is 100% covered by containers."""
    if target[0] >= target[1]:
        return True
    return len(subtract_intervals([target], containers)) == 0


def split_interval_by_local_dates(
    start_at: datetime,
    end_at: datetime,
) -> list[tuple[date, datetime, datetime]]:
    """Split a timezone-aware [start_at, end_at) interval into per-day segments in KL time."""
    start_kl = start_at.astimezone(KL_TZ)
    end_kl = end_at.astimezone(KL_TZ)
    segments: list[tuple[date, datetime, datetime]] = []
    cursor = start_kl
    while cursor < end_kl:
        cur_date = cursor.date()
        next_midnight = datetime.combine(cur_date + timedelta(days=1), time.min, tzinfo=KL_TZ)
        seg_end = min(end_kl, next_midnight)
        segments.append((cur_date, cursor, seg_end))
        cursor = seg_end
    return segments


def get_tutor_weekly_booked_seconds_map(
    tutor_id: int,
    week_start_dates: set[date],
) -> dict[date, int]:
    """Batch-compute SCHEDULED + COMPLETED booked seconds per ISO week Monday in KL time."""
    if not week_start_dates:
        return {}

    min_monday = min(week_start_dates)
    max_monday = max(week_start_dates)
    overall_start = datetime.combine(min_monday, time.min, tzinfo=KL_TZ)
    overall_end = datetime.combine(max_monday + timedelta(days=7), time.min, tzinfo=KL_TZ)

    sessions = list(
        TutoringSession.objects.filter(
            tutor_id=tutor_id,
            status__in=[TutoringSession.Status.SCHEDULED, TutoringSession.Status.COMPLETED],
            start_at__lt=overall_end,
            end_at__gt=overall_start,
        ).values_list("start_at", "end_at")
    )

    totals: dict[date, int] = {monday: 0 for monday in week_start_dates}
    week_ranges = [
        (
            monday,
            datetime.combine(monday, time.min, tzinfo=KL_TZ),
            datetime.combine(monday + timedelta(days=7), time.min, tzinfo=KL_TZ),
        )
        for monday in week_start_dates
    ]

    for sess_start, sess_end in sessions:
        for monday, week_start, week_end in week_ranges:
            overlap_start = max(sess_start, week_start)
            overlap_end = min(sess_end, week_end)
            if overlap_start < overlap_end:
                totals[monday] += int((overlap_end - overlap_start).total_seconds())

    return totals


def get_tutor_weekly_booked_hours(tutor_id: int, reference_date: date) -> float:
    """Return total SCHEDULED + COMPLETED hours booked for a tutor in the ISO week."""
    week_start_date, _, _ = iso_week_bounds(reference_date)
    booked_seconds = get_tutor_weekly_booked_seconds_map(tutor_id, {week_start_date})[
        week_start_date
    ]
    return round(booked_seconds / 3600.0, 4)


def compute_available_slots(
    tutor_id: int,
    student_id: int,
    date_from: date,
    date_to: date,
    duration_minutes: int = 60,
) -> list[dict[str, Any]]:
    """Return conflict-free candidate slots for a tutor-student pair in Asia/Kuala_Lumpur.

    Each returned item has shape:
    {
        "start_at": datetime (tz-aware in Asia/Kuala_Lumpur),
        "end_at": datetime (tz-aware in Asia/Kuala_Lumpur),
        "date": str (ISO YYYY-MM-DD in Asia/Kuala_Lumpur),
    }
    """
    start_date = to_local_date(date_from)
    end_date = to_local_date(date_to)

    if start_date > end_date:
        raise DomainValidationError(
            detail="date_from must be on or before date_to.",
            errors={"date_from": ["date_from must be on or before date_to."]},
        )

    day_count = (end_date - start_date).days + 1
    if day_count > MAX_SLOT_DATE_RANGE_DAYS:
        raise DomainValidationError(
            detail=f"Date range cannot exceed {MAX_SLOT_DATE_RANGE_DAYS} days.",
            errors={"date_to": [f"Date range cannot exceed {MAX_SLOT_DATE_RANGE_DAYS} days."]},
        )

    if duration_minutes not in ALLOWED_SLOT_DURATIONS:
        raise DomainValidationError(
            detail="duration_minutes must be one of 30, 60, 90, or 120.",
            errors={"duration_minutes": ["Must be one of 30, 60, 90, or 120."]},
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
            errors={"tutor_id": ["Selected tutor must be an active, approved peer tutor."]},
        )

    dates = [start_date + timedelta(days=offset) for offset in range(day_count)]
    week_mondays = {d - timedelta(days=d.weekday()) for d in dates}

    booked_seconds_by_week = get_tutor_weekly_booked_seconds_map(tutor.pk, week_mondays)
    duration_seconds = duration_minutes * 60
    max_weekly_seconds = tutor.max_weekly_hours * 3600

    eligible_weeks = {
        monday
        for monday, booked_sec in booked_seconds_by_week.items()
        if booked_sec + duration_seconds <= max_weekly_seconds
    }
    if not eligible_weeks:
        return []

    eligible_dates = [d for d in dates if (d - timedelta(days=d.weekday())) in eligible_weeks]
    if not eligible_dates:
        return []

    avail_by_day: dict[int, list[tuple[time, time]]] = defaultdict(list)
    for dow, avail_start, avail_end in TutorAvailability.objects.filter(
        tutor_id=tutor.pk,
        is_active=True,
    ).values_list("day_of_week", "start_time", "end_time"):
        avail_by_day[dow].append((avail_start, avail_end))

    if not avail_by_day:
        return []

    participant_ids = {tutor.pk, student_id}
    blocks_by_day: dict[int, list[tuple[time, time]]] = defaultdict(list)
    for dow, block_start, block_end in WeeklyClassBlock.objects.filter(
        user_id__in=participant_ids,
    ).values_list("day_of_week", "start_time", "end_time"):
        blocks_by_day[dow].append((block_start, block_end))

    range_start = datetime.combine(eligible_dates[0], time.min, tzinfo=KL_TZ)
    range_end = datetime.combine(eligible_dates[-1] + timedelta(days=1), time.min, tzinfo=KL_TZ)

    scheduled_blockers: list[tuple[datetime, datetime]] = [
        (sess_start.astimezone(KL_TZ), sess_end.astimezone(KL_TZ))
        for sess_start, sess_end in TutoringSession.objects.filter(
            Q(tutor_id__in=participant_ids) | Q(student_id__in=participant_ids),
            status=TutoringSession.Status.SCHEDULED,
            start_at__lt=range_end,
            end_at__gt=range_start,
        ).values_list("start_at", "end_at")
    ]

    pending_blockers: list[tuple[datetime, datetime]] = [
        (req_start.astimezone(KL_TZ), req_end.astimezone(KL_TZ))
        for req_start, req_end in TutoringRequest.objects.filter(
            student_id=student_id,
            status=TutoringRequest.Status.PENDING,
            requested_start_at__lt=range_end,
            requested_end_at__gt=range_start,
        ).values_list("requested_start_at", "requested_end_at")
    ]

    fixed_blockers = merge_intervals(scheduled_blockers + pending_blockers)
    now_kl = timezone.now().astimezone(KL_TZ)
    step = timedelta(minutes=duration_minutes)

    slots: list[dict[str, Any]] = []
    for current_date in eligible_dates:
        dow = current_date.weekday()
        day_windows = avail_by_day.get(dow)
        if not day_windows:
            continue

        day_start = datetime.combine(current_date, time.min, tzinfo=KL_TZ)
        day_end = day_start + timedelta(days=1)
        if day_end <= now_kl:
            continue

        base_intervals = [
            (
                datetime.combine(current_date, w_start, tzinfo=KL_TZ),
                datetime.combine(current_date, w_end, tzinfo=KL_TZ),
            )
            for w_start, w_end in day_windows
        ]

        day_blockers: list[tuple[datetime, datetime]] = [
            (
                datetime.combine(current_date, b_start, tzinfo=KL_TZ),
                datetime.combine(current_date, b_end, tzinfo=KL_TZ),
            )
            for b_start, b_end in blocks_by_day.get(dow, [])
        ]
        for blk_start, blk_end in fixed_blockers:
            if blk_end <= day_start:
                continue
            if blk_start >= day_end:
                break
            day_blockers.append((max(blk_start, day_start), min(blk_end, day_end)))

        free_intervals = subtract_intervals(base_intervals, day_blockers)
        date_iso = current_date.isoformat()
        for free_start, free_end in free_intervals:
            cursor = free_start
            while cursor + step <= free_end:
                if cursor > now_kl:
                    slots.append(
                        {
                            "start_at": cursor,
                            "end_at": cursor + step,
                            "date": date_iso,
                        }
                    )
                cursor += step

    return slots
