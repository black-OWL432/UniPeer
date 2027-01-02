"""Serializers for authentication, profile self-service, and system administration endpoints."""

from __future__ import annotations

from decimal import Decimal

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from apps.accounts.models import AcademicProfile, AuditLog, User
from apps.catalog.models import TutorProfile


class CsrfTokenSerializer(serializers.Serializer):
    csrfToken = serializers.CharField()


class CapabilitiesSerializer(serializers.Serializer):
    is_student = serializers.BooleanField()
    is_approved_tutor = serializers.BooleanField()
    is_coordinator = serializers.BooleanField()
    is_system_admin = serializers.BooleanField()
    can_apply_tutor = serializers.BooleanField()


class SidebarBadgesSerializer(serializers.Serializer):
    pending_incoming_requests = serializers.IntegerField()
    upcoming_sessions = serializers.IntegerField()
    pending_tutor_applications = serializers.IntegerField()
    pending_offering_reviews = serializers.IntegerField()


class DashboardBadgesSerializer(serializers.Serializer):
    upcoming_sessions = serializers.IntegerField()
    pending_requests = serializers.IntegerField()
    unrated_completed_sessions = serializers.IntegerField()
    weak_topics = serializers.IntegerField()
    incoming_requests = serializers.IntegerField()
    tutor_upcoming_sessions = serializers.IntegerField()
    pending_tutor_applications = serializers.IntegerField()
    pending_subject_offerings = serializers.IntegerField()


class UserSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = [
            "id",
            "email",
            "full_name",
            "base_role",
            "tutor_status",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class AcademicProfileSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = AcademicProfile
        fields = [
            "student_id_no",
            "program",
            "year_of_study",
            "cgpa",
            "updated_at",
        ]
        read_only_fields = fields


class TutorProfileSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = TutorProfile
        fields = [
            "bio",
            "statement",
            "max_weekly_hours",
            "approved_by_id",
            "approved_at",
            "review_reason",
            "updated_at",
        ]
        read_only_fields = fields


class AcademicProfileInputSerializer(serializers.Serializer):
    student_id_no = serializers.CharField(max_length=32)
    program = serializers.CharField(max_length=150)
    year_of_study = serializers.IntegerField(min_value=1, max_value=6)
    cgpa = serializers.DecimalField(
        max_digits=3,
        decimal_places=2,
        min_value=Decimal("0.00"),
        max_value=Decimal("4.00"),
    )

    def validate_student_id_no(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Student ID number is required.")
        if AcademicProfile.objects.filter(student_id_no=cleaned).exists():
            raise serializers.ValidationError("This student ID number is already registered.")
        return cleaned

    def validate_program(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Program name is required.")
        return cleaned


class RegisterSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(
        write_only=True,
        min_length=8,
        style={"input_type": "password"},
    )
    full_name = serializers.CharField(max_length=150)
    academic_profile = AcademicProfileInputSerializer(required=False, allow_null=True)

    def validate_email(self, value: str) -> str:
        normalized = User.objects.normalize_email(value)
        if User.objects.filter(email__iexact=normalized).exists():
            raise serializers.ValidationError("An account with this email address already exists.")
        return normalized

    def validate_full_name(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Full name cannot be blank.")
        return cleaned

    def validate_password(self, value: str) -> str:
        validate_password(value)
        return value


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, style={"input_type": "password"})


class AuthResponseSerializer(serializers.Serializer):
    user = UserSummarySerializer()
    capabilities = CapabilitiesSerializer()
    tab_token = serializers.CharField(required=False, allow_null=True)


class MeResponseSerializer(serializers.Serializer):
    user = UserSummarySerializer()
    academic_profile = AcademicProfileSummarySerializer(allow_null=True)
    tutor_profile = TutorProfileSummarySerializer(allow_null=True)
    capabilities = CapabilitiesSerializer()
    badges = SidebarBadgesSerializer()
    dashboard_badges = DashboardBadgesSerializer()


class AcademicProfilePatchSerializer(serializers.Serializer):
    student_id_no = serializers.CharField(max_length=32, required=False)
    program = serializers.CharField(max_length=150, required=False)
    year_of_study = serializers.IntegerField(min_value=1, max_value=6, required=False)
    cgpa = serializers.DecimalField(
        max_digits=3,
        decimal_places=2,
        min_value=Decimal("0.00"),
        max_value=Decimal("4.00"),
        required=False,
    )

    def validate_student_id_no(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Student ID number is required.")
        queryset = AcademicProfile.objects.filter(student_id_no=cleaned)
        user = self.context.get("user")
        if user is not None:
            queryset = queryset.exclude(user_id=user.pk)
        if queryset.exists():
            raise serializers.ValidationError("This student ID number is already registered.")
        return cleaned

    def validate_program(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Program name is required.")
        return cleaned

    def validate(self, attrs: dict) -> dict:
        if not self.context.get("has_academic_profile", False):
            required_fields = ("student_id_no", "program", "year_of_study", "cgpa")
            missing = [field for field in required_fields if field not in attrs]
            if missing:
                raise serializers.ValidationError(
                    {
                        field: ["This field is required when creating an academic profile."]
                        for field in missing
                    }
                )
        return attrs


class ProfileUpdateSerializer(serializers.Serializer):
    full_name = serializers.CharField(max_length=150, required=False)
    academic_profile = AcademicProfilePatchSerializer(required=False)

    def validate_full_name(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Full name cannot be blank.")
        return cleaned


class ProfileResponseSerializer(serializers.ModelSerializer):
    academic_profile = AcademicProfileSummarySerializer(allow_null=True, read_only=True)

    class Meta:
        model = User
        fields = [
            "id",
            "email",
            "full_name",
            "base_role",
            "tutor_status",
            "is_active",
            "created_at",
            "updated_at",
            "academic_profile",
        ]
        read_only_fields = fields


class AdminUserSerializer(serializers.ModelSerializer):
    academic_profile = AcademicProfileSummarySerializer(allow_null=True, read_only=True)
    tutor_profile = TutorProfileSummarySerializer(allow_null=True, read_only=True)

    class Meta:
        model = User
        fields = [
            "id",
            "email",
            "full_name",
            "base_role",
            "tutor_status",
            "is_active",
            "created_at",
            "updated_at",
            "academic_profile",
            "tutor_profile",
        ]
        read_only_fields = fields


class AdminUserCreateSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(
        write_only=True,
        min_length=8,
        style={"input_type": "password"},
    )
    full_name = serializers.CharField(max_length=150)
    base_role = serializers.ChoiceField(
        choices=User.BaseRole.choices,
        default=User.BaseRole.STUDENT,
    )
    tutor_status = serializers.ChoiceField(
        choices=User.TutorStatus.choices,
        default=User.TutorStatus.NONE,
    )
    is_active = serializers.BooleanField(default=True, required=False)

    def validate_email(self, value: str) -> str:
        normalized = User.objects.normalize_email(value)
        if User.objects.filter(email__iexact=normalized).exists():
            raise serializers.ValidationError("An account with this email address already exists.")
        return normalized

    def validate_full_name(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Full name cannot be blank.")
        return cleaned

    def validate(self, attrs: dict) -> dict:
        candidate = User(
            email=attrs.get("email", ""),
            full_name=attrs.get("full_name", ""),
        )
        try:
            validate_password(attrs["password"], user=candidate)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": list(exc.messages)}) from exc

        base_role = attrs.get("base_role", User.BaseRole.STUDENT)
        tutor_status = attrs.get("tutor_status", User.TutorStatus.NONE)
        if base_role != User.BaseRole.STUDENT and tutor_status != User.TutorStatus.NONE:
            raise serializers.ValidationError(
                {"tutor_status": ["Only STUDENT accounts can have a non-NONE tutor status."]}
            )
        return attrs


class AdminUserUpdateSerializer(serializers.Serializer):
    full_name = serializers.CharField(max_length=150, required=False)
    base_role = serializers.ChoiceField(choices=User.BaseRole.choices, required=False)
    tutor_status = serializers.ChoiceField(choices=User.TutorStatus.choices, required=False)
    is_active = serializers.BooleanField(required=False)

    def validate_full_name(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Full name cannot be blank.")
        return cleaned


class AuditLogActorSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "email", "full_name", "base_role"]
        read_only_fields = fields


class AuditLogSerializer(serializers.ModelSerializer):
    user = AuditLogActorSerializer(allow_null=True, read_only=True)
    user_id = serializers.IntegerField(allow_null=True, read_only=True)

    class Meta:
        model = AuditLog
        fields = [
            "id",
            "user_id",
            "user",
            "action",
            "entity_name",
            "entity_id",
            "summary",
            "metadata",
            "created_at",
        ]
        read_only_fields = fields
