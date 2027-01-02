"""Timetable, tutor availability, tutoring request, and GiST-locked session models."""

from __future__ import annotations

from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import (
    DateTimeRangeField,
    IntegerRangeField,
    RangeBoundary,
    RangeOperators,
)
from django.db import models
from django.db.models import CheckConstraint, F, Func, Q


class DayOfWeek(models.IntegerChoices):
    MONDAY = 0, "Monday"
    TUESDAY = 1, "Tuesday"
    WEDNESDAY = 2, "Wednesday"
    THURSDAY = 3, "Thursday"
    FRIDAY = 4, "Friday"
    SATURDAY = 5, "Saturday"
    SUNDAY = 6, "Sunday"


class TimeSecondsSinceMidnight(Func):
    """Immutable PostgreSQL expression converting time without time zone to integer seconds."""

    template = "EXTRACT(EPOCH FROM %(expressions)s)::integer"
    output_field = models.IntegerField()


class Int4Range(Func):
    """PostgreSQL int4range constructor for recurring time-of-day overlap checks."""

    function = "int4range"
    output_field = IntegerRangeField()


class TsTzRange(Func):
    """PostgreSQL tstzrange constructor for absolute timestamp overlap checks."""

    function = "tstzrange"
    output_field = DateTimeRangeField()


class WeeklyClassBlock(models.Model):
    """Authoritative recurring weekly university timetable block for a user."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="weekly_class_blocks",
    )
    day_of_week = models.SmallIntegerField(choices=DayOfWeek.choices)
    start_time = models.TimeField()
    end_time = models.TimeField()
    label = models.CharField(max_length=120)

    class Meta:
        db_table = "weekly_class_block"
        ordering = ["day_of_week", "start_time"]
        constraints = [
            CheckConstraint(
                condition=Q(start_time__lt=F("end_time")),
                name="chk_weekly_class_block_time_order",
            ),
            CheckConstraint(
                condition=Q(day_of_week__gte=0, day_of_week__lte=6),
                name="chk_weekly_class_block_day_of_week",
            ),
            ExclusionConstraint(
                name="excl_weekly_class_block_overlap",
                expressions=[
                    ("user", RangeOperators.EQUAL),
                    ("day_of_week", RangeOperators.EQUAL),
                    (
                        Int4Range(
                            TimeSecondsSinceMidnight("start_time"),
                            TimeSecondsSinceMidnight("end_time"),
                            RangeBoundary(),
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                ],
            ),
        ]

    def __str__(self) -> str:
        return f"ClassBlock<{self.user_id} d={self.day_of_week} {self.start_time}-{self.end_time}>"


class TutorAvailability(models.Model):
    """Recurring weekly open tutoring availability window for an approved tutor."""

    tutor = models.ForeignKey(
        "catalog.TutorProfile",
        on_delete=models.CASCADE,
        related_name="availability_windows",
    )
    day_of_week = models.SmallIntegerField(choices=DayOfWeek.choices)
    start_time = models.TimeField()
    end_time = models.TimeField()
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "tutor_availability"
        ordering = ["day_of_week", "start_time"]
        constraints = [
            CheckConstraint(
                condition=Q(start_time__lt=F("end_time")),
                name="chk_tutor_availability_time_order",
            ),
            CheckConstraint(
                condition=Q(day_of_week__gte=0, day_of_week__lte=6),
                name="chk_tutor_availability_day_of_week",
            ),
            ExclusionConstraint(
                name="excl_tutor_availability_active_overlap",
                expressions=[
                    ("tutor", RangeOperators.EQUAL),
                    ("day_of_week", RangeOperators.EQUAL),
                    (
                        Int4Range(
                            TimeSecondsSinceMidnight("start_time"),
                            TimeSecondsSinceMidnight("end_time"),
                            RangeBoundary(),
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                ],
                condition=Q(is_active=True),
            ),
        ]

    def __str__(self) -> str:
        return (
            f"Availability<{self.tutor_id} d={self.day_of_week} "
            f"{self.start_time}-{self.end_time}>"
        )


class TutoringRequest(models.Model):
    """Open support request (UC-06) or targeted slot booking request (UC-11)."""

    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        PENDING = "PENDING", "Pending"
        ACCEPTED = "ACCEPTED", "Accepted"
        DECLINED = "DECLINED", "Declined"
        CANCELLED = "CANCELLED", "Cancelled"
        EXPIRED = "EXPIRED", "Expired"

    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="tutoring_requests",
    )
    tutor = models.ForeignKey(
        "catalog.TutorProfile",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="incoming_requests",
    )
    subject = models.ForeignKey(
        "catalog.Subject",
        on_delete=models.PROTECT,
        related_name="tutoring_requests",
    )
    topic = models.ForeignKey(
        "catalog.Topic",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tutoring_requests",
    )
    learning_need = models.TextField()
    requested_start_at = models.DateTimeField(null=True, blank=True)
    requested_end_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.OPEN,
    )
    decision_reason = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tutoring_request"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["student", "-created_at"], name="idx_request_student_created"),
            models.Index(
                fields=["tutor", "status", "-created_at"],
                name="idx_request_tutor_status",
            ),
        ]
        constraints = [
            CheckConstraint(
                condition=Q(
                    status__in=["OPEN", "PENDING", "ACCEPTED", "DECLINED", "CANCELLED", "EXPIRED"]
                ),
                name="chk_tutoring_request_status",
            ),
            CheckConstraint(
                condition=Q(tutor__isnull=True) | ~Q(student_id=F("tutor_id")),
                name="chk_tutoring_request_distinct_participants",
            ),
            CheckConstraint(
                condition=(
                    Q(requested_start_at__isnull=True, requested_end_at__isnull=True)
                    | Q(
                        requested_start_at__isnull=False,
                        requested_end_at__isnull=False,
                        requested_start_at__lt=F("requested_end_at"),
                    )
                ),
                name="chk_tutoring_request_time_order",
            ),
            CheckConstraint(
                condition=(
                    ~Q(status="PENDING")
                    | Q(
                        tutor__isnull=False,
                        requested_start_at__isnull=False,
                        requested_end_at__isnull=False,
                    )
                ),
                name="chk_tutoring_request_pending_requires_slot",
            ),
        ]

    def __str__(self) -> str:
        return f"Request#{self.pk} ({self.status})"


class TutoringSession(models.Model):
    """Confirmed tutoring session protected by PostgreSQL btree_gist exclusion constraints."""

    class Status(models.TextChoices):
        SCHEDULED = "SCHEDULED", "Scheduled"
        COMPLETED = "COMPLETED", "Completed"
        CANCELLED = "CANCELLED", "Cancelled"

    request = models.OneToOneField(
        TutoringRequest,
        on_delete=models.PROTECT,
        related_name="session",
    )
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="student_sessions",
    )
    tutor = models.ForeignKey(
        "catalog.TutorProfile",
        on_delete=models.PROTECT,
        related_name="tutor_sessions",
    )
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.SCHEDULED,
    )
    cancel_reason = models.TextField(blank=True, default="")
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cancelled_sessions",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tutoring_session"
        ordering = ["-start_at", "-id"]
        indexes = [
            models.Index(
                fields=["student", "status", "start_at"],
                name="idx_session_student_start",
            ),
            models.Index(fields=["tutor", "status", "start_at"], name="idx_session_tutor_start"),
        ]
        constraints = [
            CheckConstraint(
                condition=Q(start_at__lt=F("end_at")),
                name="chk_tutoring_session_time_order",
            ),
            CheckConstraint(
                condition=~Q(student_id=F("tutor_id")),
                name="chk_tutoring_session_distinct_participants",
            ),
            CheckConstraint(
                condition=Q(status__in=["SCHEDULED", "COMPLETED", "CANCELLED"]),
                name="chk_tutoring_session_status",
            ),
            ExclusionConstraint(
                name="excl_tutor_scheduled_overlap",
                expressions=[
                    ("tutor", RangeOperators.EQUAL),
                    (
                        TsTzRange("start_at", "end_at", RangeBoundary()),
                        RangeOperators.OVERLAPS,
                    ),
                ],
                condition=Q(status="SCHEDULED"),
            ),
            ExclusionConstraint(
                name="excl_student_scheduled_overlap",
                expressions=[
                    ("student", RangeOperators.EQUAL),
                    (
                        TsTzRange("start_at", "end_at", RangeBoundary()),
                        RangeOperators.OVERLAPS,
                    ),
                ],
                condition=Q(status="SCHEDULED"),
            ),
        ]

    def __str__(self) -> str:
        return f"Session#{self.pk} ({self.status} {self.start_at.isoformat()})"
