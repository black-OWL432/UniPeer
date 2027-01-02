"""FilterSets for diagnostic quiz and attempt endpoints."""

from __future__ import annotations

import django_filters

from apps.diagnostics.models import DiagnosticQuiz, QuizAttempt


class CoordinatorQuizFilter(django_filters.FilterSet):
    """Filter coordinator quiz listing by subject and lifecycle status."""

    subject_id = django_filters.NumberFilter(field_name="subject_id")
    status = django_filters.ChoiceFilter(choices=DiagnosticQuiz.Status.choices)

    class Meta:
        model = DiagnosticQuiz
        fields = ["subject_id", "status"]


class StudentQuizFilter(django_filters.FilterSet):
    """Filter student-facing published diagnostic quizzes by subject."""

    subject_id = django_filters.NumberFilter(field_name="subject_id")

    class Meta:
        model = DiagnosticQuiz
        fields = ["subject_id"]


class QuizAttemptFilter(django_filters.FilterSet):
    """Filter a student's quiz attempt history by subject or quiz."""

    subject_id = django_filters.NumberFilter(field_name="quiz__subject_id")
    quiz_id = django_filters.NumberFilter(field_name="quiz_id")

    class Meta:
        model = QuizAttempt
        fields = ["subject_id", "quiz_id"]
