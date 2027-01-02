"""Django Admin registrations for diagnostics models."""

from django.contrib import admin

from apps.diagnostics.models import (
    DiagnosticQuiz,
    QuizAnswer,
    QuizAttempt,
    QuizOption,
    QuizQuestion,
)


@admin.register(DiagnosticQuiz)
class DiagnosticQuizAdmin(admin.ModelAdmin):
    list_display = ("id", "title", "subject", "version", "status", "published_at", "created_at")
    list_filter = ("status", "subject")
    search_fields = ("title", "subject__code")


@admin.register(QuizQuestion)
class QuizQuestionAdmin(admin.ModelAdmin):
    list_display = ("id", "quiz", "position", "topic", "difficulty")
    list_filter = ("difficulty", "quiz")
    search_fields = ("question_text", "topic__name")


@admin.register(QuizOption)
class QuizOptionAdmin(admin.ModelAdmin):
    list_display = ("id", "question", "position", "option_text", "is_correct")
    list_filter = ("is_correct",)


@admin.register(QuizAttempt)
class QuizAttemptAdmin(admin.ModelAdmin):
    list_display = ("id", "quiz", "student", "score", "attempted_at")
    list_filter = ("quiz",)
    search_fields = ("student__email",)


@admin.register(QuizAnswer)
class QuizAnswerAdmin(admin.ModelAdmin):
    list_display = ("id", "attempt", "question", "option", "is_correct")
    list_filter = ("is_correct",)
