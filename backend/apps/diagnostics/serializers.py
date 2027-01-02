"""Serializers for coordinator authoring, student quiz runner, attempts, and recommendations."""

from __future__ import annotations

from typing import Any

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.diagnostics.models import (
    DiagnosticQuiz,
    QuizAnswer,
    QuizAttempt,
    QuizOption,
    QuizQuestion,
)
from apps.diagnostics.selectors import build_attempt_topic_breakdown


@extend_schema_field(
    {
        "type": "string",
        "description": "Topic mastery status: WEAK (<70%), MODERATE (70-84.9%), or STRONG (>=85%).",
    }
)
class TopicMasteryStatusField(serializers.ChoiceField):
    """Choice field for attempt topic breakdown status without colliding with Quiz StatusEnum."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(choices=["WEAK", "MODERATE", "STRONG"], **kwargs)

# ---------------------------------------------------------------------------
# Coordinator Authoring Serializers
# ---------------------------------------------------------------------------


class CoordinatorQuizOptionSerializer(serializers.ModelSerializer):
    """Coordinator-facing quiz option including answer key flag."""

    class Meta:
        model = QuizOption
        fields = ["id", "position", "option_text", "is_correct"]
        read_only_fields = fields


class CoordinatorQuizQuestionSerializer(serializers.ModelSerializer):
    """Coordinator-facing quiz question with topic metadata and answer options."""

    topic_id = serializers.IntegerField(read_only=True)
    topic_name = serializers.CharField(source="topic.name", read_only=True)
    options = CoordinatorQuizOptionSerializer(many=True, read_only=True)

    class Meta:
        model = QuizQuestion
        fields = [
            "id",
            "topic_id",
            "topic_name",
            "difficulty",
            "position",
            "question_text",
            "options",
        ]
        read_only_fields = fields


class CoordinatorQuizListSerializer(serializers.ModelSerializer):
    """Summary serializer for coordinator quiz listing with annotated counts."""

    subject_id = serializers.IntegerField(read_only=True)
    subject_code = serializers.CharField(source="subject.code", read_only=True)
    subject_title = serializers.CharField(source="subject.title", read_only=True)
    created_by_id = serializers.IntegerField(read_only=True)
    created_by_name = serializers.CharField(source="created_by.full_name", read_only=True)
    published_by_id = serializers.IntegerField(read_only=True, allow_null=True)
    published_by_name = serializers.SerializerMethodField()
    supersedes_id = serializers.IntegerField(read_only=True, allow_null=True)
    question_count = serializers.IntegerField(read_only=True)
    attempt_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = DiagnosticQuiz
        fields = [
            "id",
            "subject_id",
            "subject_code",
            "subject_title",
            "title",
            "version",
            "status",
            "supersedes_id",
            "created_by_id",
            "created_by_name",
            "published_by_id",
            "published_by_name",
            "published_at",
            "created_at",
            "question_count",
            "attempt_count",
        ]
        read_only_fields = fields

    def get_published_by_name(self, obj: DiagnosticQuiz) -> str | None:
        return obj.published_by.full_name if obj.published_by else None


class CoordinatorQuizDetailSerializer(CoordinatorQuizListSerializer):
    """Full coordinator quiz representation including nested questions and answer keys."""

    questions = CoordinatorQuizQuestionSerializer(many=True, read_only=True)

    class Meta(CoordinatorQuizListSerializer.Meta):
        fields = [*CoordinatorQuizListSerializer.Meta.fields, "questions"]
        read_only_fields = fields


class CoordinatorQuizOptionInputSerializer(serializers.Serializer):
    """Nested option payload when authoring a DRAFT quiz."""

    position = serializers.IntegerField(min_value=1, required=False)
    option_text = serializers.CharField(max_length=500, allow_blank=False)
    is_correct = serializers.BooleanField(default=False)


class CoordinatorQuizQuestionInputSerializer(serializers.Serializer):
    """Nested question payload when authoring a DRAFT quiz."""

    topic_id = serializers.IntegerField(min_value=1)
    difficulty = serializers.ChoiceField(
        choices=QuizQuestion.Difficulty.choices,
        default=QuizQuestion.Difficulty.MEDIUM,
    )
    position = serializers.IntegerField(min_value=1, required=False)
    question_text = serializers.CharField(allow_blank=False)
    options = CoordinatorQuizOptionInputSerializer(many=True, required=False, default=list)


class CoordinatorQuizCreateSerializer(serializers.Serializer):
    """Request payload for creating a DRAFT diagnostic quiz."""

    subject_id = serializers.IntegerField(min_value=1)
    title = serializers.CharField(max_length=180, allow_blank=False)
    questions = CoordinatorQuizQuestionInputSerializer(many=True, required=False, default=list)


class CoordinatorQuizUpdateSerializer(serializers.Serializer):
    """Request payload for patching a DRAFT diagnostic quiz."""

    subject_id = serializers.IntegerField(min_value=1, required=False)
    title = serializers.CharField(max_length=180, allow_blank=False, required=False)
    questions = CoordinatorQuizQuestionInputSerializer(many=True, required=False)


# ---------------------------------------------------------------------------
# Student Quiz Runner & Submission Serializers (UC-07 / UC-08)
# ---------------------------------------------------------------------------


class LatestAttemptSummarySerializer(serializers.Serializer):
    """Latest attempt summary for a student on a published quiz."""

    attempt_id = serializers.IntegerField()
    score = serializers.DecimalField(max_digits=5, decimal_places=2)
    attempted_at = serializers.DateTimeField()


class StudentQuizListSerializer(serializers.ModelSerializer):
    """Published diagnostic quiz card with requesting student's latest attempt summary."""

    subject_id = serializers.IntegerField(read_only=True)
    subject_code = serializers.CharField(source="subject.code", read_only=True)
    subject_title = serializers.CharField(source="subject.title", read_only=True)
    question_count = serializers.IntegerField(read_only=True)
    latest_attempt = serializers.SerializerMethodField()

    class Meta:
        model = DiagnosticQuiz
        fields = [
            "id",
            "subject_id",
            "subject_code",
            "subject_title",
            "title",
            "version",
            "published_at",
            "question_count",
            "latest_attempt",
        ]
        read_only_fields = fields

    @extend_schema_field(LatestAttemptSummarySerializer(allow_null=True))
    def get_latest_attempt(self, obj: DiagnosticQuiz) -> dict[str, Any] | None:
        attempt_id = getattr(obj, "latest_attempt_id", None)
        if attempt_id is None:
            return None
        return LatestAttemptSummarySerializer(
            {
                "attempt_id": attempt_id,
                "score": obj.latest_attempt_score,
                "attempted_at": obj.latest_attempted_at,
            }
        ).data


class QuizRunnerOptionSerializer(serializers.ModelSerializer):
    """Quiz option for student runner/preview; strictly omits is_correct (UC-07)."""

    class Meta:
        model = QuizOption
        fields = ["id", "position", "option_text"]
        read_only_fields = fields


class QuizRunnerQuestionSerializer(serializers.ModelSerializer):
    """Quiz question for student runner/preview with non-leaking options."""

    topic_id = serializers.IntegerField(read_only=True)
    topic_name = serializers.CharField(source="topic.name", read_only=True)
    options = QuizRunnerOptionSerializer(many=True, read_only=True)

    class Meta:
        model = QuizQuestion
        fields = [
            "id",
            "topic_id",
            "topic_name",
            "difficulty",
            "position",
            "question_text",
            "options",
        ]
        read_only_fields = fields


class QuizRunnerSerializer(serializers.ModelSerializer):
    """Ordered diagnostic quiz payload for taking or previewing a quiz (never leaks keys)."""

    subject_id = serializers.IntegerField(read_only=True)
    subject_code = serializers.CharField(source="subject.code", read_only=True)
    subject_title = serializers.CharField(source="subject.title", read_only=True)
    question_count = serializers.IntegerField(read_only=True)
    questions = QuizRunnerQuestionSerializer(many=True, read_only=True)

    class Meta:
        model = DiagnosticQuiz
        fields = [
            "id",
            "subject_id",
            "subject_code",
            "subject_title",
            "title",
            "version",
            "status",
            "published_at",
            "question_count",
            "questions",
        ]
        read_only_fields = fields


class QuizAnswerInputSerializer(serializers.Serializer):
    """Single question-option selection submitted by a student."""

    question_id = serializers.IntegerField(min_value=1)
    option_id = serializers.IntegerField(min_value=1)


class QuizSubmissionInputSerializer(serializers.Serializer):
    """Submission payload for grading a published diagnostic quiz."""

    answers = QuizAnswerInputSerializer(many=True, allow_empty=False)


class AttemptTopicBreakdownSerializer(serializers.Serializer):
    """Per-topic accuracy and mastery status inside a graded quiz attempt."""

    topic_id = serializers.IntegerField()
    topic_name = serializers.CharField()
    correct = serializers.IntegerField()
    total = serializers.IntegerField()
    accuracy = serializers.FloatField()
    status = TopicMasteryStatusField()


class AttemptAnswerResultSerializer(serializers.ModelSerializer):
    """Graded answer entry for an individual quiz question."""

    question_id = serializers.IntegerField(read_only=True)
    position = serializers.IntegerField(source="question.position", read_only=True)
    question_text = serializers.CharField(source="question.question_text", read_only=True)
    topic_id = serializers.IntegerField(source="question.topic_id", read_only=True)
    topic_name = serializers.CharField(source="question.topic.name", read_only=True)
    selected_option_id = serializers.IntegerField(source="option_id", read_only=True)
    selected_option_text = serializers.CharField(source="option.option_text", read_only=True)

    class Meta:
        model = QuizAnswer
        fields = [
            "question_id",
            "position",
            "question_text",
            "topic_id",
            "topic_name",
            "selected_option_id",
            "selected_option_text",
            "is_correct",
        ]
        read_only_fields = fields


class QuizAttemptListSerializer(serializers.ModelSerializer):
    """Student attempt history item with score and per-topic breakdown."""

    quiz_id = serializers.IntegerField(read_only=True)
    quiz_title = serializers.CharField(source="quiz.title", read_only=True)
    quiz_version = serializers.IntegerField(source="quiz.version", read_only=True)
    subject_id = serializers.IntegerField(source="quiz.subject_id", read_only=True)
    subject_code = serializers.CharField(source="quiz.subject.code", read_only=True)
    subject_title = serializers.CharField(source="quiz.subject.title", read_only=True)
    correct_count = serializers.SerializerMethodField()
    total_questions = serializers.SerializerMethodField()
    topic_breakdown = serializers.SerializerMethodField()

    class Meta:
        model = QuizAttempt
        fields = [
            "id",
            "quiz_id",
            "quiz_title",
            "quiz_version",
            "subject_id",
            "subject_code",
            "subject_title",
            "score",
            "correct_count",
            "total_questions",
            "attempted_at",
            "topic_breakdown",
        ]
        read_only_fields = fields

    def get_correct_count(self, obj: QuizAttempt) -> int:
        return sum(1 for ans in obj.answers.all() if ans.is_correct)

    def get_total_questions(self, obj: QuizAttempt) -> int:
        return len(obj.answers.all())

    @extend_schema_field(AttemptTopicBreakdownSerializer(many=True))
    def get_topic_breakdown(self, obj: QuizAttempt) -> list[dict[str, Any]]:
        return build_attempt_topic_breakdown(obj.answers.all())


class QuizAttemptDetailSerializer(QuizAttemptListSerializer):
    """Full graded quiz attempt including per-question graded answers and topic breakdown."""

    answers = AttemptAnswerResultSerializer(many=True, read_only=True)

    class Meta(QuizAttemptListSerializer.Meta):
        fields = [*QuizAttemptListSerializer.Meta.fields, "answers"]
        read_only_fields = fields


# ---------------------------------------------------------------------------
# Weak Topics & Tutor Recommendation Serializers
# ---------------------------------------------------------------------------


class WeakTopicsQuerySerializer(serializers.Serializer):
    """Optional query filters for weak-topics endpoint."""

    subject_id = serializers.IntegerField(min_value=1, required=False)


class WeakTopicSerializer(serializers.Serializer):
    """Aggregated topic accuracy classification across student's latest quiz attempts."""

    topic_id = serializers.IntegerField()
    topic_name = serializers.CharField()
    subject_id = serializers.IntegerField()
    subject_code = serializers.CharField()
    correct = serializers.IntegerField()
    total = serializers.IntegerField()
    accuracy = serializers.FloatField()
    classification = serializers.ChoiceField(choices=["WEAK", "MODERATE", "STRONG"])


class TutorRecommendationQuerySerializer(serializers.Serializer):
    """Query parameters for ranked tutor recommendations."""

    subject_id = serializers.IntegerField(min_value=1, required=True)
    topic_id = serializers.IntegerField(min_value=1, required=False)
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)


class ScoreBreakdownSerializer(serializers.Serializer):
    """Component breakdown of the 5-factor tutor match score."""

    grade = serializers.FloatField()
    availability = serializers.FloatField()
    rating = serializers.FloatField()
    capacity = serializers.FloatField()
    topic = serializers.FloatField()


class AvailableSlotSummarySerializer(serializers.Serializer):
    """Next selectable conflict-free slot summary."""

    start_at = serializers.DateTimeField()
    end_at = serializers.DateTimeField()


class TutorRecommendationSerializer(serializers.Serializer):
    """Ranked peer tutor recommendation item (Plan §5.4)."""

    tutor_id = serializers.IntegerField()
    full_name = serializers.CharField()
    bio = serializers.CharField()
    program = serializers.CharField()
    achieved_grade = serializers.CharField()
    match_score = serializers.FloatField()
    score_breakdown = ScoreBreakdownSerializer()
    avg_rating = serializers.FloatField(allow_null=True)
    avg_clarity_rating = serializers.FloatField(allow_null=True)
    review_count = serializers.IntegerField()
    booked_hours = serializers.FloatField()
    max_weekly_hours = serializers.IntegerField()
    available_slot_count = serializers.IntegerField()
    next_available_slot = AvailableSlotSummarySerializer(allow_null=True)
