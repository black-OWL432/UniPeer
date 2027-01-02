"""Diagnostic quiz authoring, immutable versioning, and student attempt models."""

from __future__ import annotations

from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import CheckConstraint, Q, UniqueConstraint


class DiagnosticQuiz(models.Model):
    """Subject-scoped diagnostic quiz supporting immutable version revisions."""

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        PUBLISHED = "PUBLISHED", "Published"
        ARCHIVED = "ARCHIVED", "Archived"

    subject = models.ForeignKey(
        "catalog.Subject",
        on_delete=models.PROTECT,
        related_name="diagnostic_quizzes",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_quizzes",
    )
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="published_quizzes",
    )
    supersedes = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="revisions",
    )
    version = models.PositiveSmallIntegerField(default=1)
    title = models.CharField(max_length=180)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    published_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "diagnostic_quiz"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["subject", "status"], name="idx_diagnostic_quiz_subj_stat"),
        ]
        constraints = [
            CheckConstraint(
                condition=Q(status__in=["DRAFT", "PUBLISHED", "ARCHIVED"]),
                name="chk_diagnostic_quiz_status",
            ),
            CheckConstraint(
                condition=Q(version__gte=1),
                name="chk_diagnostic_quiz_version_positive",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.title} v{self.version} ({self.status})"


class QuizQuestion(models.Model):
    """Topic-mapped question belonging to a DiagnosticQuiz."""

    class Difficulty(models.TextChoices):
        EASY = "EASY", "Easy"
        MEDIUM = "MEDIUM", "Medium"
        HARD = "HARD", "Hard"

    quiz = models.ForeignKey(
        DiagnosticQuiz,
        on_delete=models.CASCADE,
        related_name="questions",
    )
    topic = models.ForeignKey(
        "catalog.Topic",
        on_delete=models.PROTECT,
        related_name="quiz_questions",
    )
    difficulty = models.CharField(
        max_length=10,
        choices=Difficulty.choices,
        default=Difficulty.MEDIUM,
    )
    position = models.PositiveSmallIntegerField(default=1)
    question_text = models.TextField()

    class Meta:
        db_table = "quiz_question"
        ordering = ["quiz_id", "position"]
        constraints = [
            UniqueConstraint(
                fields=["quiz", "position"],
                name="uniq_quiz_question_position",
            ),
            CheckConstraint(
                condition=Q(difficulty__in=["EASY", "MEDIUM", "HARD"]),
                name="chk_quiz_question_difficulty",
            ),
            CheckConstraint(
                condition=Q(position__gte=1),
                name="chk_quiz_question_position_pos",
            ),
        ]

    def __str__(self) -> str:
        return f"Q{self.position} (Quiz#{self.quiz_id})"


class QuizOption(models.Model):
    """Answer choice for a QuizQuestion; DB guarantees at most one correct option."""

    question = models.ForeignKey(
        QuizQuestion,
        on_delete=models.CASCADE,
        related_name="options",
    )
    position = models.PositiveSmallIntegerField(default=1)
    option_text = models.CharField(max_length=500)
    is_correct = models.BooleanField(default=False)

    class Meta:
        db_table = "quiz_option"
        ordering = ["question_id", "position"]
        constraints = [
            UniqueConstraint(
                fields=["question"],
                condition=Q(is_correct=True),
                name="uniq_quiz_option_single_correct",
            ),
            UniqueConstraint(
                fields=["question", "position"],
                name="uniq_quiz_option_position",
            ),
            CheckConstraint(
                condition=Q(position__gte=1),
                name="chk_quiz_option_position_pos",
            ),
        ]

    def __str__(self) -> str:
        return f"Opt{self.position} (Q#{self.question_id})"


class QuizAttempt(models.Model):
    """Recorded graded diagnostic quiz attempt by a student."""

    quiz = models.ForeignKey(
        DiagnosticQuiz,
        on_delete=models.PROTECT,
        related_name="attempts",
    )
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="quiz_attempts",
    )
    score = models.DecimalField(max_digits=5, decimal_places=2)
    attempted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "quiz_attempt"
        ordering = ["-attempted_at", "-id"]
        indexes = [
            models.Index(
                fields=["student", "-attempted_at"],
                name="idx_quiz_attempt_student_time",
            ),
        ]
        constraints = [
            CheckConstraint(
                condition=Q(score__gte=Decimal("0.00"), score__lte=Decimal("100.00")),
                name="chk_quiz_attempt_score_range",
            ),
        ]

    def __str__(self) -> str:
        return f"Attempt#{self.pk} Student#{self.student_id} ({self.score}%)"


class QuizAnswer(models.Model):
    """Individual question response inside a QuizAttempt."""

    attempt = models.ForeignKey(
        QuizAttempt,
        on_delete=models.CASCADE,
        related_name="answers",
    )
    question = models.ForeignKey(
        QuizQuestion,
        on_delete=models.PROTECT,
        related_name="answers",
    )
    option = models.ForeignKey(
        QuizOption,
        on_delete=models.PROTECT,
        related_name="answers",
    )
    is_correct = models.BooleanField()

    class Meta:
        db_table = "quiz_answer"
        indexes = [
            models.Index(
                fields=["attempt", "question", "is_correct"],
                name="idx_quiz_answer_covering",
            ),
        ]
        constraints = [
            UniqueConstraint(
                fields=["attempt", "question"],
                name="uniq_quiz_answer_attempt_question",
            ),
        ]

    def __str__(self) -> str:
        return f"Answer#{self.pk} Attempt#{self.attempt_id} Q#{self.question_id}"
