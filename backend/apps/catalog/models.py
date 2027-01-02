"""Academic catalog and peer tutor onboarding models."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import models
from django.db.models import CheckConstraint, Q, UniqueConstraint
from django.db.models.functions import Upper


class Subject(models.Model):
    """Academic subject offered in UniPeer."""

    code = models.CharField(max_length=20, unique=True)
    title = models.CharField(max_length=150)
    department = models.CharField(max_length=120, db_index=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "subject"
        ordering = ["code"]
        constraints = [
            UniqueConstraint(Upper("code"), name="uniq_subject_code_upper"),
        ]

    def __str__(self) -> str:
        return f"{self.code} - {self.title}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.code:
            self.code = self.code.strip().upper()
        super().save(*args, **kwargs)


class Topic(models.Model):
    """Granular topic under a Subject."""

    class Difficulty(models.TextChoices):
        EASY = "EASY", "Easy"
        MEDIUM = "MEDIUM", "Medium"
        HARD = "HARD", "Hard"

    subject = models.ForeignKey(
        Subject,
        on_delete=models.PROTECT,
        related_name="topics",
    )
    name = models.CharField(max_length=150)
    difficulty = models.CharField(
        max_length=10,
        choices=Difficulty.choices,
        default=Difficulty.MEDIUM,
    )

    class Meta:
        db_table = "topic"
        ordering = ["subject_id", "name"]
        constraints = [
            UniqueConstraint(fields=["subject", "name"], name="uniq_topic_subject_name"),
            CheckConstraint(
                condition=Q(difficulty__in=["EASY", "MEDIUM", "HARD"]),
                name="chk_topic_difficulty",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.subject.code}: {self.name}"


class TutorProfile(models.Model):
    """Tutor capability profile attached 1:1 to a Student User."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="tutor_profile",
    )
    bio = models.TextField(blank=True, default="")
    statement = models.TextField(blank=True, default="")
    max_weekly_hours = models.SmallIntegerField(default=10)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_tutor_profiles",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    review_reason = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tutor_profile"
        constraints = [
            CheckConstraint(
                condition=Q(max_weekly_hours__gte=1, max_weekly_hours__lte=20),
                name="chk_tutor_profile_max_weekly_hours",
            ),
        ]

    def __str__(self) -> str:
        return f"TutorProfile<{self.user_id}>"


class TutorSubjectOffering(models.Model):
    """Subject qualification and approval status for a Peer Tutor."""

    class AchievedGrade(models.TextChoices):
        A_PLUS = "A+", "A+"
        A = "A", "A"
        A_MINUS = "A-", "A-"
        B_PLUS = "B+", "B+"
        B = "B", "B"

    class ApprovalStatus(models.TextChoices):
        PENDING = "PENDING", "Pending"
        APPROVED = "APPROVED", "Approved"
        REJECTED = "REJECTED", "Rejected"

    tutor = models.ForeignKey(
        TutorProfile,
        on_delete=models.CASCADE,
        related_name="subject_offerings",
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.PROTECT,
        related_name="tutor_offerings",
    )
    achieved_grade = models.CharField(
        max_length=2,
        choices=AchievedGrade.choices,
    )
    approval_status = models.CharField(
        max_length=16,
        choices=ApprovalStatus.choices,
        default=ApprovalStatus.PENDING,
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_subject_offerings",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_reason = models.TextField(blank=True, default="")

    class Meta:
        db_table = "tutor_subject_offering"
        ordering = ["tutor_id", "subject_id"]
        constraints = [
            UniqueConstraint(
                fields=["tutor", "subject"],
                name="uniq_tutor_subject_offering",
            ),
            CheckConstraint(
                condition=Q(achieved_grade__in=["A+", "A", "A-", "B+", "B"]),
                name="chk_offering_achieved_grade",
            ),
            CheckConstraint(
                condition=Q(approval_status__in=["PENDING", "APPROVED", "REJECTED"]),
                name="chk_offering_approval_status",
            ),
        ]

    def __str__(self) -> str:
        return f"Tutor {self.tutor_id} - {self.subject.code} ({self.approval_status})"
