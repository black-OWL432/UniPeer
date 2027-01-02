"""Attendance, topic learning progress, and tutor evaluation models."""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.db.models import CheckConstraint, Q


class Attendance(models.Model):
    """Session attendance record marked by the tutor (UC-21)."""

    class AttendanceStatus(models.TextChoices):
        PRESENT = "PRESENT", "Present"
        LATE = "LATE", "Late"
        ABSENT = "ABSENT", "Absent"

    session = models.OneToOneField(
        "scheduling.TutoringSession",
        on_delete=models.CASCADE,
        related_name="attendance",
    )
    attendance_status = models.CharField(
        max_length=16,
        choices=AttendanceStatus.choices,
    )
    tutor_present = models.BooleanField(default=True)
    actual_duration_minutes = models.SmallIntegerField(null=True, blank=True)
    marked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="marked_attendances",
    )
    marked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "attendance"
        ordering = ["-marked_at", "-id"]
        constraints = [
            CheckConstraint(
                condition=Q(attendance_status__in=["PRESENT", "LATE", "ABSENT"]),
                name="chk_attendance_status",
            ),
            CheckConstraint(
                condition=(
                    Q(attendance_status="ABSENT", actual_duration_minutes__isnull=True)
                    | Q(
                        attendance_status="ABSENT",
                        actual_duration_minutes__isnull=False,
                        actual_duration_minutes__gte=0,
                        actual_duration_minutes__lte=480,
                    )
                    | Q(
                        attendance_status__in=["PRESENT", "LATE"],
                        actual_duration_minutes__isnull=False,
                        actual_duration_minutes__gte=1,
                        actual_duration_minutes__lte=480,
                    )
                ),
                name="chk_attendance_duration_when_present",
            ),
        ]

    def __str__(self) -> str:
        return f"Attendance<Session#{self.session_id} {self.attendance_status}>"


class LearningProgress(models.Model):
    """Absolute topic mastery progress entry recorded for a tutoring session (0-100)."""

    session = models.ForeignKey(
        "scheduling.TutoringSession",
        on_delete=models.CASCADE,
        related_name="learning_progress_entries",
    )
    topic = models.ForeignKey(
        "catalog.Topic",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="learning_progress_entries",
    )
    notes = models.TextField()
    progress_score = models.SmallIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "learning_progress"
        ordering = ["-created_at", "-id"]
        constraints = [
            CheckConstraint(
                condition=Q(progress_score__gte=0, progress_score__lte=100),
                name="chk_learning_progress_score_range",
            ),
        ]

    def __str__(self) -> str:
        return f"Progress<Session#{self.session_id} score={self.progress_score}>"


class TutorEvaluation(models.Model):
    """Student's dual-score evaluation submitted once per completed session (UC-14)."""

    session = models.OneToOneField(
        "scheduling.TutoringSession",
        on_delete=models.CASCADE,
        related_name="evaluation",
    )
    rating = models.SmallIntegerField()
    clarity_rating = models.SmallIntegerField()
    feedback = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "tutor_evaluation"
        ordering = ["-created_at", "-id"]
        constraints = [
            CheckConstraint(
                condition=Q(rating__gte=1, rating__lte=5),
                name="chk_tutor_evaluation_rating_range",
            ),
            CheckConstraint(
                condition=Q(clarity_rating__gte=1, clarity_rating__lte=5),
                name="chk_tutor_evaluation_clarity_range",
            ),
        ]

    def __str__(self) -> str:
        return f"Evaluation<Session#{self.session_id} {self.rating}/5>"
