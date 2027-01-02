"""Django Admin registrations for scheduling models."""

from django.contrib import admin

from apps.scheduling.models import (
    TutorAvailability,
    TutoringRequest,
    TutoringSession,
    WeeklyClassBlock,
)


@admin.register(WeeklyClassBlock)
class WeeklyClassBlockAdmin(admin.ModelAdmin):
    list_display = ("user", "day_of_week", "start_time", "end_time", "label")
    list_filter = ("day_of_week",)
    search_fields = ("user__email", "label")


@admin.register(TutorAvailability)
class TutorAvailabilityAdmin(admin.ModelAdmin):
    list_display = ("tutor", "day_of_week", "start_time", "end_time", "is_active")
    list_filter = ("day_of_week", "is_active")
    search_fields = ("tutor__user__email",)


@admin.register(TutoringRequest)
class TutoringRequestAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "student",
        "tutor",
        "subject",
        "status",
        "requested_start_at",
        "created_at",
    )
    list_filter = ("status", "subject")
    search_fields = ("student__email", "tutor__user__email", "subject__code")


@admin.register(TutoringSession)
class TutoringSessionAdmin(admin.ModelAdmin):
    list_display = ("id", "student", "tutor", "start_at", "end_at", "status")
    list_filter = ("status",)
    search_fields = ("student__email", "tutor__user__email")
