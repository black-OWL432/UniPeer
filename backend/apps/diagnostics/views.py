"""DRF views for coordinator quiz authoring, student quiz runner, weak topics, and matching."""

from __future__ import annotations

from django.db.models import Count, OuterRef, Prefetch, Subquery
from django.http import Http404
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.common.permissions import IsCoordinatorCapability, IsStudentCapability
from apps.diagnostics.filters import (
    CoordinatorQuizFilter,
    QuizAttemptFilter,
    StudentQuizFilter,
)
from apps.diagnostics.models import (
    DiagnosticQuiz,
    QuizAnswer,
    QuizAttempt,
    QuizOption,
    QuizQuestion,
)
from apps.diagnostics.selectors import get_student_weak_topics, recommend_tutors
from apps.diagnostics.serializers import (
    CoordinatorQuizCreateSerializer,
    CoordinatorQuizDetailSerializer,
    CoordinatorQuizListSerializer,
    CoordinatorQuizUpdateSerializer,
    QuizAttemptDetailSerializer,
    QuizAttemptListSerializer,
    QuizRunnerSerializer,
    QuizSubmissionInputSerializer,
    StudentQuizListSerializer,
    TutorRecommendationQuerySerializer,
    TutorRecommendationSerializer,
    WeakTopicSerializer,
    WeakTopicsQuerySerializer,
)
from apps.diagnostics.services import (
    _raise_quiz_immutable,
    create_draft_quiz,
    create_quiz_revision,
    delete_draft_quiz,
    publish_quiz,
    submit_quiz_attempt,
    update_draft_quiz,
)


@extend_schema_view(
    list=extend_schema(
        tags=["Coordinator Quizzes"],
        summary="List all diagnostic quizzes across lifecycle statuses",
        responses={200: CoordinatorQuizListSerializer(many=True)},
    ),
    create=extend_schema(
        tags=["Coordinator Quizzes"],
        summary="Create a new DRAFT diagnostic quiz with nested questions and options",
        request=CoordinatorQuizCreateSerializer,
        responses={201: CoordinatorQuizDetailSerializer},
    ),
    retrieve=extend_schema(
        tags=["Coordinator Quizzes"],
        summary="Retrieve full quiz authoring details including answer keys",
        responses={200: CoordinatorQuizDetailSerializer},
    ),
    partial_update=extend_schema(
        tags=["Coordinator Quizzes"],
        summary="Update a DRAFT diagnostic quiz (blocks PUBLISHED/ARCHIVED with 409)",
        request=CoordinatorQuizUpdateSerializer,
        responses={200: CoordinatorQuizDetailSerializer},
    ),
    destroy=extend_schema(
        tags=["Coordinator Quizzes"],
        summary="Delete a DRAFT diagnostic quiz (blocks PUBLISHED/ARCHIVED with 409)",
        responses={204: None},
    ),
)
class CoordinatorQuizViewSet(viewsets.ModelViewSet):
    """Coordinator CRUD, immutable revisioning, and atomic publication for diagnostic quizzes."""

    permission_classes = [IsCoordinatorCapability]
    lookup_value_regex = r"\d+"
    filterset_class = CoordinatorQuizFilter
    search_fields = ["title", "subject__code", "subject__title"]
    ordering_fields = ["created_at", "published_at", "version", "title", "id"]
    ordering = ["-created_at", "-id"]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return DiagnosticQuiz.objects.none()

        if self.action in {"partial_update", "destroy", "create_revision", "publish"}:
            return DiagnosticQuiz.objects.all()

        qs = DiagnosticQuiz.objects.select_related(
            "subject",
            "created_by",
            "published_by",
            "supersedes",
        ).annotate(
            question_count=Count("questions", distinct=True),
            attempt_count=Count("attempts", distinct=True),
        )
        if self.action == "retrieve":
            qs = qs.prefetch_related(
                Prefetch(
                    "questions",
                    queryset=QuizQuestion.objects.select_related("topic")
                    .prefetch_related(
                        Prefetch(
                            "options",
                            queryset=QuizOption.objects.order_by("position", "id"),
                        )
                    )
                    .order_by("position", "id"),
                )
            )
        return qs

    def get_serializer_class(self):
        if self.action == "list":
            return CoordinatorQuizListSerializer
        if self.action == "create":
            return CoordinatorQuizCreateSerializer
        if self.action == "partial_update":
            return CoordinatorQuizUpdateSerializer
        return CoordinatorQuizDetailSerializer

    def create(self, request, *args, **kwargs):
        serializer = CoordinatorQuizCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        quiz = create_draft_quiz(
            actor=request.user,
            subject_id=serializer.validated_data["subject_id"],
            title=serializer.validated_data["title"],
            questions=serializer.validated_data.get("questions", []),
        )
        return Response(
            CoordinatorQuizDetailSerializer(quiz).data,
            status=status.HTTP_201_CREATED,
        )

    def partial_update(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.status != DiagnosticQuiz.Status.DRAFT:
            _raise_quiz_immutable(instance)

        serializer = CoordinatorQuizUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data
        quiz = update_draft_quiz(
            quiz_id=instance.pk,
            subject_id=validated["subject_id"] if "subject_id" in validated else None,
            title=validated["title"] if "title" in validated else None,
            questions=validated["questions"] if "questions" in validated else None,
        )
        return Response(
            CoordinatorQuizDetailSerializer(quiz).data,
            status=status.HTTP_200_OK,
        )

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        delete_draft_quiz(quiz_id=instance.pk)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        tags=["Coordinator Quizzes"],
        summary="Deep-clone a PUBLISHED quiz into a new DRAFT revision",
        request=None,
        responses={201: CoordinatorQuizDetailSerializer},
    )
    @action(detail=True, methods=["post"], url_path="create-revision")
    def create_revision(self, request, pk=None):
        instance = self.get_object()
        revision = create_quiz_revision(actor=request.user, quiz_id=instance.pk)
        return Response(
            CoordinatorQuizDetailSerializer(revision).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        tags=["Coordinator Quizzes"],
        summary="Validate and atomically publish a DRAFT diagnostic quiz",
        request=None,
        responses={200: CoordinatorQuizDetailSerializer},
    )
    @action(detail=True, methods=["post"], url_path="publish")
    def publish(self, request, pk=None):
        instance = self.get_object()
        published = publish_quiz(actor=request.user, quiz_id=instance.pk)
        return Response(
            CoordinatorQuizDetailSerializer(published).data,
            status=status.HTTP_200_OK,
        )


@extend_schema_view(
    list=extend_schema(
        tags=["Diagnostics"],
        summary="List published diagnostic quizzes with requesting student's latest attempt",
        responses={200: StudentQuizListSerializer(many=True)},
    ),
    retrieve=extend_schema(
        tags=["Diagnostics"],
        summary="Retrieve quiz runner payload (strictly omits is_correct; ?preview=1 for drafts)",
        parameters=[
            OpenApiParameter(
                name="preview",
                type=bool,
                required=False,
                description="Set to 1/true for Coordinator/Admin preview of a DRAFT quiz.",
            ),
        ],
        responses={200: QuizRunnerSerializer},
    ),
)
class StudentQuizViewSet(viewsets.ReadOnlyModelViewSet):
    """Student-facing published quiz catalog, non-leaking quiz runner, and submission."""

    permission_classes = [IsAuthenticated]
    lookup_value_regex = r"\d+"
    filterset_class = StudentQuizFilter
    search_fields = ["title", "subject__code", "subject__title"]
    ordering_fields = ["published_at", "title", "id"]
    ordering = ["subject__code", "-published_at", "-id"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return DiagnosticQuiz.objects.none()

        user = self.request.user
        if self.action == "retrieve":
            preview_param = self.request.query_params.get("preview", "").strip().lower()
            allow_draft_preview = preview_param in {"1", "true"} and getattr(
                user, "base_role", None
            ) in {User.BaseRole.COORDINATOR, User.BaseRole.ADMIN}
            allowed_statuses = (
                [DiagnosticQuiz.Status.PUBLISHED, DiagnosticQuiz.Status.DRAFT]
                if allow_draft_preview
                else [DiagnosticQuiz.Status.PUBLISHED]
            )
            return (
                DiagnosticQuiz.objects.filter(status__in=allowed_statuses)
                .select_related("subject")
                .annotate(question_count=Count("questions", distinct=True))
                .prefetch_related(
                    Prefetch(
                        "questions",
                        queryset=QuizQuestion.objects.select_related("topic")
                        .prefetch_related(
                            Prefetch(
                                "options",
                                queryset=QuizOption.objects.order_by("position", "id"),
                            )
                        )
                        .order_by("position", "id"),
                    )
                )
            )

        latest_user_attempts = QuizAttempt.objects.filter(
            quiz_id=OuterRef("pk"),
            student_id=user.pk,
        ).order_by("-attempted_at", "-id")

        return (
            DiagnosticQuiz.objects.filter(status=DiagnosticQuiz.Status.PUBLISHED)
            .select_related("subject")
            .annotate(
                question_count=Count("questions", distinct=True),
                latest_attempt_id=Subquery(latest_user_attempts.values("id")[:1]),
                latest_attempt_score=Subquery(latest_user_attempts.values("score")[:1]),
                latest_attempted_at=Subquery(latest_user_attempts.values("attempted_at")[:1]),
            )
        )

    def get_serializer_class(self):
        if self.action == "retrieve":
            return QuizRunnerSerializer
        if self.action == "submit":
            return QuizSubmissionInputSerializer
        return StudentQuizListSerializer

    @extend_schema(
        tags=["Diagnostics"],
        summary="Submit answers for a published diagnostic quiz and receive graded breakdown",
        request=QuizSubmissionInputSerializer,
        responses={201: QuizAttemptDetailSerializer},
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="submit",
        permission_classes=[IsStudentCapability],
    )
    def submit(self, request, pk=None):
        try:
            quiz_id = int(pk)
        except (TypeError, ValueError) as exc:
            raise Http404("Diagnostic quiz not found.") from exc

        serializer = QuizSubmissionInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        attempt = submit_quiz_attempt(
            student=request.user,
            quiz_id=quiz_id,
            answers=serializer.validated_data["answers"],
        )
        return Response(
            QuizAttemptDetailSerializer(attempt).data,
            status=status.HTTP_201_CREATED,
        )


@extend_schema_view(
    list=extend_schema(
        tags=["Diagnostics"],
        summary="List requesting student's own diagnostic quiz attempts",
        responses={200: QuizAttemptListSerializer(many=True)},
    ),
    retrieve=extend_schema(
        tags=["Diagnostics"],
        summary="Retrieve detailed topic breakdown and graded answers for own quiz attempt",
        responses={200: QuizAttemptDetailSerializer},
    ),
)
class QuizAttemptViewSet(viewsets.ReadOnlyModelViewSet):
    """Owner-scoped student diagnostic attempt history and detailed results."""

    permission_classes = [IsStudentCapability]
    lookup_value_regex = r"\d+"
    filterset_class = QuizAttemptFilter
    ordering_fields = ["attempted_at", "score", "id"]
    ordering = ["-attempted_at", "-id"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return QuizAttempt.objects.none()

        return (
            QuizAttempt.objects.filter(student=self.request.user)
            .select_related("quiz", "quiz__subject")
            .prefetch_related(
                Prefetch(
                    "answers",
                    queryset=QuizAnswer.objects.select_related(
                        "question",
                        "question__topic",
                        "option",
                    ).order_by("question__position", "id"),
                )
            )
            .order_by("-attempted_at", "-id")
        )

    def get_serializer_class(self):
        if self.action == "retrieve":
            return QuizAttemptDetailSerializer
        return QuizAttemptListSerializer


class WeakTopicsView(APIView):
    """Return aggregated topic mastery from the student's latest quiz attempts."""

    permission_classes = [IsStudentCapability]

    @extend_schema(
        tags=["Diagnostics"],
        summary="Get student's aggregated topic accuracy and weak-topic classifications",
        parameters=[WeakTopicsQuerySerializer],
        responses={200: WeakTopicSerializer(many=True)},
    )
    def get(self, request):
        query_serializer = WeakTopicsQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)
        subject_id = query_serializer.validated_data.get("subject_id")

        items = get_student_weak_topics(request.user.id, subject_id=subject_id)
        return Response(
            WeakTopicSerializer(items, many=True).data,
            status=status.HTTP_200_OK,
        )


class TutorRecommendationsView(APIView):
    """Deterministic 5-factor peer tutor recommendation ranking for a subject (Plan §5.4)."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Tutor Matching"],
        summary="Recommend ranked approved peer tutors for a subject and date window",
        parameters=[TutorRecommendationQuerySerializer],
        responses={200: TutorRecommendationSerializer(many=True)},
    )
    def get(self, request):
        query_serializer = TutorRecommendationQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)
        validated = query_serializer.validated_data

        recommendations = recommend_tutors(
            student=request.user,
            subject_id=validated["subject_id"],
            topic_id=validated.get("topic_id"),
            date_from=validated.get("date_from"),
            date_to=validated.get("date_to"),
        )
        return Response(
            TutorRecommendationSerializer(recommendations, many=True).data,
            status=status.HTTP_200_OK,
        )
