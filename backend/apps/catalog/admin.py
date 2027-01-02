"""Django Admin registrations for catalog models."""

from django.contrib import admin

from apps.catalog.models import Subject, Topic, TutorProfile, TutorSubjectOffering


@admin.register(Subject)
class SubjectAdmin(admin.ModelAdmin):
    list_display = ("code", "title", "department", "is_active", "created_at")
    list_filter = ("department", "is_active")
    search_fields = ("code", "title", "department")


@admin.register(Topic)
class TopicAdmin(admin.ModelAdmin):
    list_display = ("name", "subject", "difficulty")
    list_filter = ("difficulty", "subject")
    search_fields = ("name", "subject__code")


@admin.register(TutorProfile)
class TutorProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "max_weekly_hours", "approved_by", "approved_at", "updated_at")
    search_fields = ("user__email", "user__full_name")


@admin.register(TutorSubjectOffering)
class TutorSubjectOfferingAdmin(admin.ModelAdmin):
    list_display = ("tutor", "subject", "achieved_grade", "approval_status", "reviewed_by")
    list_filter = ("approval_status", "achieved_grade", "subject")
    search_fields = ("tutor__user__email", "subject__code")
