"""Serializers for timetables, availability, slots, tutoring requests, and sessions."""

from __future__ import annotations

from django.core.exceptions import ObjectDoesNotExist
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.progress.models import Attendance, TutorEvaluation
from apps.scheduling.models import (
    DayOfWeek,
    TutorAvailability,
    TutoringRequest,
    TutoringSession,
    WeeklyClassBlock,
)
from apps.scheduling.selectors import ALLOWED_SLOT_DURATIONS, MAX_SLOT_DATE_RANGE_DAYS

# ---------------------------------------------------------------------------
# Phase 1: Timetables, Tutor Availability & Slot Engine
# ---------------------------------------------------------------------------


class WeeklyClassBlockSerializer(serializers.ModelSerializer):
    """Serializer for recurring weekly university timetable blocks."""

    user_id = serializers.IntegerField(read_only=True)
    day_of_week = serializers.ChoiceField(choices=DayOfWeek.choices)

    class Meta:
        model = WeeklyClassBlock
        fields = [
            "id",
            "user_id",
            "day_of_week",
            "start_time",
            "end_time",
            "label",
        ]
        read_only_fields = ["id", "user_id"]

    def validate_label(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Label cannot be blank.")
        return cleaned

    def validate(self, attrs: dict) -> dict:
        start_time = attrs.get("start_time", getattr(self.instance, "start_time", None))
        end_time = attrs.get("end_time", getattr(self.instance, "end_time", None))
        if start_time is not None and end_time is not None and start_time >= end_time:
            raise serializers.ValidationError(
                {"end_time": ["End time must be after start time."]}
            )
        return attrs


class TutorAvailabilitySerializer(serializers.ModelSerializer):
    """Serializer for recurring weekly tutor availability windows."""

    tutor_id = serializers.IntegerField(read_only=True)
    day_of_week = serializers.ChoiceField(choices=DayOfWeek.choices)

    class Meta:
        model = TutorAvailability
        fields = [
            "id",
            "tutor_id",
            "day_of_week",
            "start_time",
            "end_time",
            "is_active",
        ]
        read_only_fields = ["id", "tutor_id"]

    def validate(self, attrs: dict) -> dict:
        start_time = attrs.get("start_time", getattr(self.instance, "start_time", None))
        end_time = attrs.get("end_time", getattr(self.instance, "end_time", None))
        if start_time is not None and end_time is not None and start_time >= end_time:
            raise serializers.ValidationError(
                {"end_time": ["End time must be after start time."]}
            )
        return attrs


class SlotQuerySerializer(serializers.Serializer):
    """Query parameter serializer for GET /api/scheduling/slots/."""

    tutor_id = serializers.IntegerField(min_value=1)
    date_from = serializers.DateField()
    date_to = serializers.DateField()
    duration_minutes = serializers.ChoiceField(
        choices=[(d, f"{d} minutes") for d in ALLOWED_SLOT_DURATIONS],
        default=60,
        required=False,
    )

    def validate(self, attrs: dict) -> dict:
        date_from = attrs["date_from"]
        date_to = attrs["date_to"]
        if date_from > date_to:
            raise serializers.ValidationError(
                {"date_from": ["date_from must be on or before date_to."]}
            )
        if (date_to - date_from).days + 1 > MAX_SLOT_DATE_RANGE_DAYS:
            raise serializers.ValidationError(
                {"date_to": [f"Date range cannot exceed {MAX_SLOT_DATE_RANGE_DAYS} days."]}
            )
        return attrs


class AvailableSlotItemSerializer(serializers.Serializer):
    """Single bookable time slot in Asia/Kuala_Lumpur."""

    start_at = serializers.DateTimeField()
    end_at = serializers.DateTimeField()
    date = serializers.DateField()


class AvailableSlotsResponseSerializer(serializers.Serializer):
    """Response envelope for GET /api/scheduling/slots/."""

    tutor_id = serializers.IntegerField()
    timezone = serializers.CharField()
    duration_minutes = serializers.IntegerField()
    slots = AvailableSlotItemSerializer(many=True)


# ---------------------------------------------------------------------------
# Phase 2: Tutoring Requests & Sessions
# ---------------------------------------------------------------------------


class WeakTopicSummarySerializer(serializers.Serializer):
    """Diagnostic weak-topic entry surfaced to tutors on incoming requests/sessions (FR-19)."""

    topic_id = serializers.IntegerField()
    topic_name = serializers.CharField()
    subject_id = serializers.IntegerField()
    subject_code = serializers.CharField()
    accuracy = serializers.FloatField()
    classification = serializers.CharField()


class TutoringRequestCreateSerializer(serializers.Serializer):
    """Input serializer for creating an OPEN (UC-06) or targeted PENDING (UC-11) request."""

    subject_id = serializers.IntegerField(min_value=1)
    topic_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    learning_need = serializers.CharField()
    tutor_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    requested_start_at = serializers.DateTimeField(required=False, allow_null=True)
    requested_end_at = serializers.DateTimeField(required=False, allow_null=True)

    def validate_learning_need(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Learning need cannot be blank.")
        return cleaned

    def validate(self, attrs: dict) -> dict:
        tutor_id = attrs.get("tutor_id")
        start_at = attrs.get("requested_start_at")
        end_at = attrs.get("requested_end_at")
        provided = [v is not None for v in (tutor_id, start_at, end_at)]
        if any(provided) and not all(provided):
            raise serializers.ValidationError(
                "tutor_id, requested_start_at, and requested_end_at must all be provided "
                "together for a targeted booking request."
            )
        if start_at is not None and end_at is not None and start_at >= end_at:
            raise serializers.ValidationError(
                {"requested_end_at": ["requested_end_at must be after requested_start_at."]}
            )
        return attrs


class TutoringRequestTargetSerializer(serializers.Serializer):
    """Input serializer for upgrading an OPEN request to a targeted PENDING booking."""

    tutor_id = serializers.IntegerField(min_value=1)
    requested_start_at = serializers.DateTimeField()
    requested_end_at = serializers.DateTimeField()

    def validate(self, attrs: dict) -> dict:
        if attrs["requested_start_at"] >= attrs["requested_end_at"]:
            raise serializers.ValidationError(
                {"requested_end_at": ["requested_end_at must be after requested_start_at."]}
            )
        return attrs


class RequestReasonSerializer(serializers.Serializer):
    """Optional reason payload for declining or cancelling a tutoring request."""

    reason = serializers.CharField(required=False, allow_blank=True, default="")


class TutoringRequestSerializer(serializers.ModelSerializer):
    """Read serializer for tutoring requests with optional tutor-view weak-topic enrichment."""

    student_id = serializers.IntegerField(read_only=True)
    student_name = serializers.CharField(source="student.full_name", read_only=True)
    student_email = serializers.EmailField(source="student.email", read_only=True)
    tutor_id = serializers.IntegerField(read_only=True, allow_null=True)
    tutor_name = serializers.SerializerMethodField()
    subject_id = serializers.IntegerField(read_only=True)
    subject_code = serializers.CharField(source="subject.code", read_only=True)
    subject_title = serializers.CharField(source="subject.title", read_only=True)
    topic_id = serializers.IntegerField(read_only=True, allow_null=True)
    topic_name = serializers.SerializerMethodField()
    session_id = serializers.SerializerMethodField()
    student_weak_topics = serializers.SerializerMethodField()

    class Meta:
        model = TutoringRequest
        fields = [
            "id",
            "student_id",
            "student_name",
            "student_email",
            "tutor_id",
            "tutor_name",
            "subject_id",
            "subject_code",
            "subject_title",
            "topic_id",
            "topic_name",
            "learning_need",
            "requested_start_at",
            "requested_end_at",
            "status",
            "decision_reason",
            "session_id",
            "student_weak_topics",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_tutor_name(self, obj: TutoringRequest) -> str | None:
        if obj.tutor is None:
            return None
        return obj.tutor.user.full_name

    def get_topic_name(self, obj: TutoringRequest) -> str | None:
        if obj.topic is None:
            return None
        return obj.topic.name

    def get_session_id(self, obj: TutoringRequest) -> int | None:
        try:
            return obj.session.pk
        except ObjectDoesNotExist:
            return None

    @extend_schema_field(WeakTopicSummarySerializer(many=True, allow_null=True))
    def get_student_weak_topics(self, obj: TutoringRequest) -> list[dict] | None:
        if not self.context.get("include_weak_topics", False):
            return None
        weak_topics_map = self.context.get("weak_topics_map", {})
        return weak_topics_map.get((obj.student_id, obj.subject_id), [])


class SessionAttendanceSummarySerializer(serializers.ModelSerializer):
    """Inline attendance summary attached to a TutoringSession response."""

    class Meta:
        model = Attendance
        fields = [
            "id",
            "attendance_status",
            "tutor_present",
            "actual_duration_minutes",
            "marked_at",
        ]
        read_only_fields = fields


class SessionEvaluationSummarySerializer(serializers.ModelSerializer):
    """Inline evaluation summary attached to a TutoringSession response."""

    class Meta:
        model = TutorEvaluation
        fields = [
            "id",
            "rating",
            "clarity_rating",
            "feedback",
            "created_at",
        ]
        read_only_fields = fields


class TutoringSessionSerializer(serializers.ModelSerializer):
    """Read serializer for tutoring sessions with attendance, evaluation, and weak topics."""

    request_id = serializers.IntegerField(read_only=True)
    subject_id = serializers.IntegerField(source="request.subject_id", read_only=True)
    subject_code = serializers.CharField(source="request.subject.code", read_only=True)
    subject_title = serializers.CharField(source="request.subject.title", read_only=True)
    topic_id = serializers.IntegerField(
        source="request.topic_id",
        read_only=True,
        allow_null=True,
    )
    topic_name = serializers.SerializerMethodField()
    learning_need = serializers.CharField(source="request.learning_need", read_only=True)
    student_id = serializers.IntegerField(read_only=True)
    student_name = serializers.CharField(source="student.full_name", read_only=True)
    student_email = serializers.EmailField(source="student.email", read_only=True)
    tutor_id = serializers.IntegerField(read_only=True)
    tutor_name = serializers.CharField(source="tutor.user.full_name", read_only=True)
    tutor_email = serializers.EmailField(source="tutor.user.email", read_only=True)
    cancelled_by_id = serializers.IntegerField(read_only=True, allow_null=True)
    cancelled_by_name = serializers.SerializerMethodField()
    attendance = serializers.SerializerMethodField()
    evaluation = serializers.SerializerMethodField()
    student_weak_topics = serializers.SerializerMethodField()

    class Meta:
        model = TutoringSession
        fields = [
            "id",
            "request_id",
            "subject_id",
            "subject_code",
            "subject_title",
            "topic_id",
            "topic_name",
            "learning_need",
            "student_id",
            "student_name",
            "student_email",
            "tutor_id",
            "tutor_name",
            "tutor_email",
            "start_at",
            "end_at",
            "status",
            "cancel_reason",
            "cancelled_by_id",
            "cancelled_by_name",
            "attendance",
            "evaluation",
            "student_weak_topics",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_topic_name(self, obj: TutoringSession) -> str | None:
        if obj.request.topic is None:
            return None
        return obj.request.topic.name

    def get_cancelled_by_name(self, obj: TutoringSession) -> str | None:
        if obj.cancelled_by is None:
            return None
        return obj.cancelled_by.full_name

    @extend_schema_field(SessionAttendanceSummarySerializer(allow_null=True))
    def get_attendance(self, obj: TutoringSession) -> dict | None:
        try:
            att = obj.attendance
        except ObjectDoesNotExist:
            return None
        return SessionAttendanceSummarySerializer(att).data

    @extend_schema_field(SessionEvaluationSummarySerializer(allow_null=True))
    def get_evaluation(self, obj: TutoringSession) -> dict | None:
        try:
            ev = obj.evaluation
        except ObjectDoesNotExist:
            return None
        return SessionEvaluationSummarySerializer(ev).data

    @extend_schema_field(WeakTopicSummarySerializer(many=True, allow_null=True))
    def get_student_weak_topics(self, obj: TutoringSession) -> list[dict] | None:
        if not self.context.get("include_weak_topics", False):
            return None
        weak_topics_map = self.context.get("weak_topics_map", {})
        return weak_topics_map.get((obj.student_id, obj.request.subject_id), [])


class AcceptRequestResponseSerializer(serializers.Serializer):
    """Response payload for POST /api/tutoring/requests/{id}/accept/."""

    request = TutoringRequestSerializer()
    session = TutoringSessionSerializer()
    expired_request_count = serializers.IntegerField()


class SessionCancelSerializer(serializers.Serializer):
    """Input payload for POST /api/sessions/{id}/cancel/."""

    reason = serializers.CharField(required=False, allow_blank=True, default="")
    cancel_reason = serializers.CharField(required=False, allow_blank=True, default="")
    override = serializers.BooleanField(required=False, default=False)

    def get_effective_reason(self) -> str:
        reason = str(self.validated_data.get("reason", "")).strip()
        cancel_reason = str(self.validated_data.get("cancel_reason", "")).strip()
        return reason or cancel_reason
