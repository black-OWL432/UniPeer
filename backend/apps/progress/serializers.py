"""Request and response serializers for attendance, learning progress, and evaluations."""

from __future__ import annotations

from rest_framework import serializers

from apps.progress.models import Attendance, LearningProgress, TutorEvaluation


class InlineProgressEntryInputSerializer(serializers.Serializer):
    """Inline topic mastery progress payload accepted alongside attendance marking."""

    topic_id = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    progress_score = serializers.IntegerField(min_value=0, max_value=100)
    notes = serializers.CharField(allow_blank=False, trim_whitespace=True)

    def validate_notes(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Notes cannot be blank.")
        return cleaned


class AttendanceRecordInputSerializer(serializers.Serializer):
    """Payload for POST /api/sessions/{session_id}/attendance/."""

    attendance_status = serializers.ChoiceField(choices=Attendance.AttendanceStatus.choices)
    tutor_present = serializers.BooleanField(required=False, default=True)
    actual_duration_minutes = serializers.IntegerField(required=False, allow_null=True)
    progress_entries = InlineProgressEntryInputSerializer(
        many=True,
        required=False,
        default=list,
    )

    def validate(self, attrs: dict) -> dict:
        att_status = attrs["attendance_status"]
        duration = attrs.get("actual_duration_minutes")
        progress_entries = attrs.get("progress_entries") or []

        if att_status in (
            Attendance.AttendanceStatus.PRESENT,
            Attendance.AttendanceStatus.LATE,
        ):
            if duration is None:
                raise serializers.ValidationError(
                    {
                        "actual_duration_minutes": [
                            "actual_duration_minutes is required when attendance "
                            "is PRESENT or LATE."
                        ]
                    }
                )
            if not (1 <= duration <= 480):
                raise serializers.ValidationError(
                    {
                        "actual_duration_minutes": [
                            "actual_duration_minutes must be between 1 and 480."
                        ]
                    }
                )
        elif att_status == Attendance.AttendanceStatus.ABSENT:
            if progress_entries:
                raise serializers.ValidationError(
                    {
                        "progress_entries": [
                            "Learning progress entries cannot be recorded when "
                            "the student is ABSENT."
                        ]
                    }
                )
            attrs["actual_duration_minutes"] = None

        return attrs


class AttendanceItemSerializer(serializers.ModelSerializer):
    """Serialized Attendance record."""

    class Meta:
        model = Attendance
        fields = [
            "id",
            "session_id",
            "attendance_status",
            "tutor_present",
            "actual_duration_minutes",
            "marked_by_id",
            "marked_at",
        ]
        read_only_fields = fields


class LearningProgressItemSerializer(serializers.ModelSerializer):
    """Serialized LearningProgress entry."""

    topic_name = serializers.CharField(source="topic.name", read_only=True, allow_null=True)

    class Meta:
        model = LearningProgress
        fields = [
            "id",
            "session_id",
            "topic_id",
            "topic_name",
            "progress_score",
            "notes",
            "created_at",
        ]
        read_only_fields = fields


class AttendanceRecordResponseSerializer(serializers.Serializer):
    """Response for POST /api/sessions/{session_id}/attendance/."""

    session_id = serializers.IntegerField()
    session_status = serializers.CharField()
    attendance = AttendanceItemSerializer()
    progress_entries = LearningProgressItemSerializer(many=True)


class LearningProgressCreateSerializer(serializers.Serializer):
    """Payload for POST /api/sessions/{session_id}/progress/."""

    topic_id = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    progress_score = serializers.IntegerField(min_value=0, max_value=100)
    notes = serializers.CharField(allow_blank=False, trim_whitespace=True)

    def validate_notes(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Notes cannot be blank.")
        return cleaned


class SubjectTrendSerializer(serializers.Serializer):
    """Aggregated subject-level mastery trend in GET /api/progress/summary/."""

    subject_id = serializers.IntegerField()
    subject_code = serializers.CharField()
    subject_title = serializers.CharField()
    entry_count = serializers.IntegerField()
    avg_progress_score = serializers.FloatField()
    latest_progress_score = serializers.IntegerField()
    avg_progress_delta = serializers.FloatField(allow_null=True)


class ProgressTimelineItemSerializer(serializers.Serializer):
    """Chronological LearningProgress entry with dynamically computed mastery delta."""

    id = serializers.IntegerField()
    session_id = serializers.IntegerField()
    session_start_at = serializers.DateTimeField()
    subject_id = serializers.IntegerField()
    subject_code = serializers.CharField()
    subject_title = serializers.CharField()
    topic_id = serializers.IntegerField(allow_null=True)
    topic_name = serializers.CharField(allow_null=True)
    progress_score = serializers.IntegerField()
    progress_delta = serializers.FloatField(allow_null=True)
    notes = serializers.CharField()
    created_at = serializers.DateTimeField()


class ProgressSummaryResponseSerializer(serializers.Serializer):
    """Response for GET /api/progress/summary/."""

    student_id = serializers.IntegerField()
    total_sessions = serializers.IntegerField()
    attended_sessions = serializers.IntegerField()
    attendance_rate = serializers.FloatField(allow_null=True)
    total_tutoring_hours = serializers.FloatField()
    avg_progress_score = serializers.FloatField(allow_null=True)
    subject_trends = SubjectTrendSerializer(many=True)
    timeline = ProgressTimelineItemSerializer(many=True)


class TutorEvaluationCreateSerializer(serializers.Serializer):
    """Payload for POST /api/sessions/{session_id}/evaluate/."""

    rating = serializers.IntegerField(min_value=1, max_value=5)
    clarity_rating = serializers.IntegerField(min_value=1, max_value=5)
    feedback = serializers.CharField(required=False, allow_blank=True, default="")

    def validate_feedback(self, value: str) -> str:
        return value.strip()


class TutorEvaluationItemSerializer(serializers.ModelSerializer):
    """Serialized TutorEvaluation record."""

    tutor_id = serializers.IntegerField(source="session.tutor_id", read_only=True)

    class Meta:
        model = TutorEvaluation
        fields = [
            "id",
            "session_id",
            "tutor_id",
            "rating",
            "clarity_rating",
            "feedback",
            "created_at",
        ]
        read_only_fields = fields


class TutorRatingSummarySerializer(serializers.Serializer):
    """Updated tutor aggregate rating metrics returned after evaluation submission."""

    tutor_id = serializers.IntegerField()
    avg_rating = serializers.FloatField(allow_null=True)
    avg_clarity_rating = serializers.FloatField(allow_null=True)
    review_count = serializers.IntegerField()


class TutorEvaluationResponseSerializer(serializers.Serializer):
    """Response for POST /api/sessions/{session_id}/evaluate/."""

    evaluation = TutorEvaluationItemSerializer()
    tutor_summary = TutorRatingSummarySerializer()


class AnalyticsKpisSerializer(serializers.Serializer):
    """Top-level KPI summary block for GET /api/analytics/overview/."""

    total_sessions = serializers.IntegerField()
    completed_sessions = serializers.IntegerField()
    attendance_rate = serializers.FloatField(allow_null=True)
    attendance_sample_size = serializers.IntegerField()
    avg_rating = serializers.FloatField(allow_null=True)
    avg_clarity_rating = serializers.FloatField(allow_null=True)
    rating_sample_size = serializers.IntegerField()
    avg_mastery_score = serializers.FloatField(allow_null=True)
    avg_mastery_delta = serializers.FloatField(allow_null=True)


class AnalyticsWeeklySeriesItemSerializer(serializers.Serializer):
    """ISO weekly session completion & attendance series item."""

    week_start = serializers.DateField()
    completed_count = serializers.IntegerField()
    attended_count = serializers.IntegerField()


class AnalyticsWeakTopicItemSerializer(serializers.Serializer):
    """Topic ranked by percentage of assessed students scoring below 70%."""

    topic_id = serializers.IntegerField()
    topic_name = serializers.CharField()
    subject_code = serializers.CharField()
    flagged_percent = serializers.FloatField()
    student_count = serializers.IntegerField()


class AnalyticsTutorLeaderboardItemSerializer(serializers.Serializer):
    """Active/approved peer tutor performance and weekly capacity row."""

    tutor_id = serializers.IntegerField()
    tutor_name = serializers.CharField()
    approved_subjects = serializers.ListField(child=serializers.CharField())
    completed_sessions = serializers.IntegerField()
    attendance_rate = serializers.FloatField(allow_null=True)
    avg_rating = serializers.FloatField(allow_null=True)
    avg_clarity_rating = serializers.FloatField(allow_null=True)
    review_count = serializers.IntegerField()
    weekly_booked_hours = serializers.FloatField()
    max_weekly_hours = serializers.IntegerField()


class AnalyticsOverviewResponseSerializer(serializers.Serializer):
    """Response for GET /api/analytics/overview/."""

    kpis = AnalyticsKpisSerializer()
    weekly_series = AnalyticsWeeklySeriesItemSerializer(many=True)
    top_weak_topics = AnalyticsWeakTopicItemSerializer(many=True)
    tutor_leaderboard = AnalyticsTutorLeaderboardItemSerializer(many=True)

