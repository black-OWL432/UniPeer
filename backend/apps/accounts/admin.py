"""Django Admin registrations for accounts models."""

from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from apps.accounts.models import AcademicProfile, AuditLog, User


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    list_display = ("email", "full_name", "base_role", "tutor_status", "is_active", "is_staff")
    list_filter = ("base_role", "tutor_status", "is_active", "is_staff")
    search_fields = ("email", "full_name")
    ordering = ("email",)
    readonly_fields = ("created_at", "updated_at", "last_login")

    fieldsets = (
        (None, {"fields": ("email", "password")}),
        ("Personal Info", {"fields": ("full_name",)}),
        (
            "Role & Capability",
            {
                "fields": (
                    "base_role",
                    "tutor_status",
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        ("Timestamps", {"fields": ("last_login", "created_at", "updated_at")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("email", "full_name", "base_role", "password1", "password2"),
            },
        ),
    )


@admin.register(AcademicProfile)
class AcademicProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "student_id_no", "program", "year_of_study", "cgpa", "updated_at")
    search_fields = ("student_id_no", "program", "user__email", "user__full_name")


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "action", "entity_name", "entity_id", "user", "summary")
    list_filter = ("action", "entity_name")
    search_fields = ("summary", "entity_id", "user__email")
    readonly_fields = (
        "user",
        "action",
        "entity_name",
        "entity_id",
        "summary",
        "metadata",
        "created_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
