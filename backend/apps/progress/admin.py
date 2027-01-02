"""Django Admin registrations for progress models."""

from django.contrib import admin

from apps.progress.models import Attendance, LearningProgress, TutorEvaluation


@admin.register(Attendance)
class AttendanceAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "session",
        "attendance_status",
        "tutor_present",
        "actual_duration_minutes",
        "marked_by",
        "marked_at",
    )
    list_filter = ("attendance_status", "tutor_present")


@admin.register(LearningProgress)
class LearningProgressAdmin(admin.ModelAdmin):
    list_display = ("id", "session", "topic", "progress_score", "created_at")
    list_filter = ("topic",)


@admin.register(TutorEvaluation)
class TutorEvaluationAdmin(admin.ModelAdmin):
    list_display = ("id", "session", "rating", "clarity_rating", "created_at")
    list_filter = ("rating", "clarity_rating")
