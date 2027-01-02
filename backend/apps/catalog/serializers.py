"""Serializers for academic catalog, tutor onboarding, offerings, and coordinator reviews."""

from __future__ import annotations

from django.core.exceptions import ObjectDoesNotExist
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.accounts.models import User
from apps.accounts.serializers import AcademicProfileSummarySerializer
from apps.catalog.models import Subject, Topic, TutorProfile, TutorSubjectOffering


class TopicSerializer(serializers.ModelSerializer):
    """Read representation of a catalog topic."""

    subject_id = serializers.IntegerField(read_only=True)

    class Meta:
        model = Topic
        fields = ["id", "subject_id", "name", "difficulty"]
        read_only_fields = fields


class TopicCreateSerializer(serializers.Serializer):
    """Input serializer for creating a topic under a subject."""

    name = serializers.CharField(max_length=150)
    difficulty = serializers.ChoiceField(
        choices=Topic.Difficulty.choices,
        default=Topic.Difficulty.MEDIUM,
        required=False,
    )

    def validate_name(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Topic name cannot be blank.")
        subject = self.context.get("subject")
        if (
            subject is not None
            and Topic.objects.filter(
                subject=subject,
                name__iexact=cleaned,
            ).exists()
        ):
            raise serializers.ValidationError(
                "A topic with this name already exists under this subject."
            )
        return cleaned


class TopicUpdateSerializer(serializers.Serializer):
    """Input serializer for partially updating a topic."""

    name = serializers.CharField(max_length=150, required=False)
    difficulty = serializers.ChoiceField(
        choices=Topic.Difficulty.choices,
        required=False,
    )

    def validate_name(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Topic name cannot be blank.")
        topic: Topic | None = self.context.get("topic")
        if (
            topic is not None
            and Topic.objects.filter(
                subject_id=topic.subject_id,
                name__iexact=cleaned,
            )
            .exclude(pk=topic.pk)
            .exists()
        ):
            raise serializers.ValidationError(
                "A topic with this name already exists under this subject."
            )
        return cleaned


class SubjectSerializer(serializers.ModelSerializer):
    """Read representation of a catalog subject with nested topics."""

    topics = TopicSerializer(many=True, read_only=True)

    class Meta:
        model = Subject
        fields = [
            "id",
            "code",
            "title",
            "department",
            "is_active",
            "created_at",
            "topics",
        ]
        read_only_fields = fields


class SubjectCreateSerializer(serializers.Serializer):
    """Input serializer for creating an academic subject."""

    code = serializers.CharField(max_length=20)
    title = serializers.CharField(max_length=150)
    department = serializers.CharField(max_length=120)
    is_active = serializers.BooleanField(default=True, required=False)

    def validate_code(self, value: str) -> str:
        normalized = value.strip().upper()
        if not normalized:
            raise serializers.ValidationError("Subject code cannot be blank.")
        if Subject.objects.filter(code__iexact=normalized).exists():
            raise serializers.ValidationError("A subject with this code already exists.")
        return normalized

    def validate_title(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Subject title cannot be blank.")
        return cleaned

    def validate_department(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Department cannot be blank.")
        return cleaned


class SubjectUpdateSerializer(serializers.Serializer):
    """Input serializer for partially updating an academic subject."""

    code = serializers.CharField(max_length=20, required=False)
    title = serializers.CharField(max_length=150, required=False)
    department = serializers.CharField(max_length=120, required=False)
    is_active = serializers.BooleanField(required=False)

    def validate_code(self, value: str) -> str:
        normalized = value.strip().upper()
        if not normalized:
            raise serializers.ValidationError("Subject code cannot be blank.")
        subject: Subject | None = self.context.get("subject")
        qs = Subject.objects.filter(code__iexact=normalized)
        if subject is not None:
            qs = qs.exclude(pk=subject.pk)
        if qs.exists():
            raise serializers.ValidationError("A subject with this code already exists.")
        return normalized

    def validate_title(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Subject title cannot be blank.")
        return cleaned

    def validate_department(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Department cannot be blank.")
        return cleaned


class TutorProfileSerializer(serializers.ModelSerializer):
    """Read representation of a peer tutor profile."""

    user_id = serializers.IntegerField(read_only=True)

    class Meta:
        model = TutorProfile
        fields = [
            "user_id",
            "bio",
            "statement",
            "max_weekly_hours",
            "approved_by_id",
            "approved_at",
            "review_reason",
            "updated_at",
        ]
        read_only_fields = fields


class TutorSubjectOfferingSerializer(serializers.ModelSerializer):
    """Read representation of a tutor subject offering."""

    tutor_id = serializers.IntegerField(read_only=True)
    subject_id = serializers.IntegerField(read_only=True)
    subject_code = serializers.CharField(source="subject.code", read_only=True)
    subject_title = serializers.CharField(source="subject.title", read_only=True)
    subject_department = serializers.CharField(source="subject.department", read_only=True)

    class Meta:
        model = TutorSubjectOffering
        fields = [
            "id",
            "tutor_id",
            "subject_id",
            "subject_code",
            "subject_title",
            "subject_department",
            "achieved_grade",
            "approval_status",
            "reviewed_by_id",
            "reviewed_at",
            "review_reason",
        ]
        read_only_fields = fields


class TutorOfferingCreateSerializer(serializers.Serializer):
    """Input serializer for submitting a tutor subject offering."""

    subject_id = serializers.IntegerField(min_value=1)
    achieved_grade = serializers.ChoiceField(choices=TutorSubjectOffering.AchievedGrade.choices)


class TutorApplySerializer(serializers.Serializer):
    """Input serializer for submitting or revising a peer tutor application (UC-05)."""

    bio = serializers.CharField()
    statement = serializers.CharField()
    max_weekly_hours = serializers.IntegerField(min_value=1, max_value=20)
    offerings = TutorOfferingCreateSerializer(many=True, allow_empty=False)

    def validate_bio(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Bio cannot be blank.")
        return cleaned

    def validate_statement(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Tutoring statement cannot be blank.")
        return cleaned

    def validate_offerings(self, value: list[dict]) -> list[dict]:
        seen: set[int] = set()
        for item in value:
            subject_id = item["subject_id"]
            if subject_id in seen:
                raise serializers.ValidationError(
                    "Duplicate subjects are not allowed in offerings."
                )
            seen.add(subject_id)
        return value


class TutorMeUpdateSerializer(serializers.Serializer):
    """Input serializer for updating an approved tutor's self-service profile."""

    bio = serializers.CharField(required=False)
    statement = serializers.CharField(required=False)
    max_weekly_hours = serializers.IntegerField(min_value=1, max_value=20, required=False)

    def validate_bio(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Bio cannot be blank.")
        return cleaned

    def validate_statement(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Tutoring statement cannot be blank.")
        return cleaned


class TutorMeSerializer(serializers.Serializer):
    """Response serializer for /api/tutors/me/ and /api/tutors/apply/."""

    tutor_status = serializers.ChoiceField(choices=User.TutorStatus.choices, read_only=True)
    tutor_profile = TutorProfileSerializer(allow_null=True, read_only=True)
    offerings = TutorSubjectOfferingSerializer(many=True, read_only=True)


class CoordinatorTutorSerializer(serializers.ModelSerializer):
    """Coordinator view of a tutor applicant or tutor with academic profile and offerings."""

    academic_profile = serializers.SerializerMethodField()
    tutor_profile = serializers.SerializerMethodField()
    offerings = serializers.SerializerMethodField()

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
            "academic_profile",
            "tutor_profile",
            "offerings",
        ]
        read_only_fields = fields

    @extend_schema_field(AcademicProfileSummarySerializer(allow_null=True))
    def get_academic_profile(self, obj: User):
        try:
            profile = obj.academic_profile
        except ObjectDoesNotExist:
            return None
        return AcademicProfileSummarySerializer(profile).data

    @extend_schema_field(TutorProfileSerializer(allow_null=True))
    def get_tutor_profile(self, obj: User):
        try:
            profile = obj.tutor_profile
        except ObjectDoesNotExist:
            return None
        return TutorProfileSerializer(profile).data

    @extend_schema_field(TutorSubjectOfferingSerializer(many=True))
    def get_offerings(self, obj: User):
        try:
            profile = obj.tutor_profile
        except ObjectDoesNotExist:
            return []
        return TutorSubjectOfferingSerializer(profile.subject_offerings.all(), many=True).data


class RejectedOfferingInputSerializer(serializers.Serializer):
    """Input entry for rejecting a specific subject offering during tutor approval."""

    offering_id = serializers.IntegerField(min_value=1)
    reason = serializers.CharField()

    def validate_reason(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Rejection reason cannot be blank.")
        return cleaned


class CoordinatorTutorReviewSerializer(serializers.Serializer):
    """Input serializer for coordinator tutor lifecycle review actions (UC-15, UC-16)."""

    ACTION_CHOICES = [
        ("APPROVE", "Approve"),
        ("REJECT", "Reject"),
        ("SUSPEND", "Suspend"),
        ("REACTIVATE", "Reactivate"),
    ]

    action = serializers.ChoiceField(choices=ACTION_CHOICES)
    reason = serializers.CharField(required=False, allow_blank=True, default="")
    approve_all_pending_offerings = serializers.BooleanField(required=False, default=False)
    approved_offering_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        default=list,
    )
    rejected_offerings = RejectedOfferingInputSerializer(
        many=True,
        required=False,
        default=list,
    )

    def validate(self, attrs: dict) -> dict:
        action = attrs["action"]
        reason = (attrs.get("reason") or "").strip()
        attrs["reason"] = reason

        if action in ("REJECT", "SUSPEND") and not reason:
            raise serializers.ValidationError(
                {"reason": [f"A non-blank reason is required for action '{action}'."]}
            )

        approved_ids = attrs.get("approved_offering_ids") or []
        rejected_items = attrs.get("rejected_offerings") or []

        rejected_ids: set[int] = set()
        for item in rejected_items:
            oid = item["offering_id"]
            if oid in rejected_ids:
                raise serializers.ValidationError(
                    {"rejected_offerings": [f"Duplicate offering_id {oid} in rejected_offerings."]}
                )
            rejected_ids.add(oid)

        overlap = set(approved_ids) & rejected_ids
        if overlap:
            raise serializers.ValidationError(
                {
                    "rejected_offerings": [
                        "An offering cannot appear in both approved_offering_ids "
                        "and rejected_offerings."
                    ]
                }
            )

        return attrs


class CoordinatorOfferingReviewSerializer(serializers.Serializer):
    """Input serializer for approving or rejecting an individual pending offering (UC-16)."""

    DECISION_CHOICES = [
        (TutorSubjectOffering.ApprovalStatus.APPROVED, "Approved"),
        (TutorSubjectOffering.ApprovalStatus.REJECTED, "Rejected"),
    ]

    approval_status = serializers.ChoiceField(choices=DECISION_CHOICES)
    reason = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs: dict) -> dict:
        reason = (attrs.get("reason") or "").strip()
        attrs["reason"] = reason
        if attrs["approval_status"] == TutorSubjectOffering.ApprovalStatus.REJECTED and not reason:
            raise serializers.ValidationError(
                {"reason": ["A non-blank reason is required when rejecting a subject offering."]}
            )
        return attrs
