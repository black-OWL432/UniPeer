"""Thin REST views for session attendance, learning progress, evaluations, and analytics."""

from __future__ import annotations

from django.http import HttpResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import BaseRenderer, JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.common.permissions import (
    IsApprovedTutorCapability,
    IsCoordinatorCapability,
    IsStudentCapability,
)
from apps.progress.filters import AnalyticsQuerySerializer, ProgressSummaryQuerySerializer
from apps.progress.selectors import (
    get_coordinator_analytics_overview,
    get_student_progress_summary,
)
from apps.progress.serializers import (
    AnalyticsOverviewResponseSerializer,
    AttendanceItemSerializer,
    AttendanceRecordInputSerializer,
    AttendanceRecordResponseSerializer,
    LearningProgressCreateSerializer,
    LearningProgressItemSerializer,
    ProgressSummaryResponseSerializer,
    TutorEvaluationCreateSerializer,
    TutorEvaluationItemSerializer,
    TutorEvaluationResponseSerializer,
)
from apps.progress.services import (
    add_learning_progress,
    export_analytics_csv,
    record_attendance_and_complete,
    submit_evaluation,
)


class CSVPassthroughRenderer(BaseRenderer):
    """Allow text/csv content negotiation while preserving JSON error rendering."""

    media_type = "text/csv"
    format = "csv"
    charset = "utf-8"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if isinstance(data, (bytes, bytearray)):
            return data
        if isinstance(data, str):
            return data.encode(self.charset)
        return JSONRenderer().render(data, accepted_media_type, renderer_context)


class SessionAttendanceView(APIView):
    """Record attendance, complete a tutoring session, and optionally create progress entries."""

    permission_classes = [IsApprovedTutorCapability]

    @extend_schema(
        tags=["Progress"],
        summary="Record session attendance and mark session completed",
        request=AttendanceRecordInputSerializer,
        responses={201: AttendanceRecordResponseSerializer},
    )
    def post(self, request, session_id: int):
        serializer = AttendanceRecordInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        session, attendance, progress_entries = record_attendance_and_complete(
            actor=request.user,
            session_id=session_id,
            attendance_status=serializer.validated_data["attendance_status"],
            tutor_present=serializer.validated_data["tutor_present"],
            actual_duration_minutes=serializer.validated_data.get("actual_duration_minutes"),
            progress_entries=serializer.validated_data.get("progress_entries"),
        )
        return Response(
            {
                "session_id": session.pk,
                "session_status": session.status,
                "attendance": AttendanceItemSerializer(attendance).data,
                "progress_entries": LearningProgressItemSerializer(
                    progress_entries,
                    many=True,
                ).data,
            },
            status=status.HTTP_201_CREATED,
        )


class SessionProgressView(APIView):
    """Append an additional topic mastery progress entry to an attended session."""

    permission_classes = [IsApprovedTutorCapability]

    @extend_schema(
        tags=["Progress"],
        summary="Add learning progress entry for an attended session",
        request=LearningProgressCreateSerializer,
        responses={201: LearningProgressItemSerializer},
    )
    def post(self, request, session_id: int):
        serializer = LearningProgressCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        entry = add_learning_progress(
            actor=request.user,
            session_id=session_id,
            topic_id=serializer.validated_data.get("topic_id"),
            progress_score=serializer.validated_data["progress_score"],
            notes=serializer.validated_data["notes"],
        )
        return Response(
            LearningProgressItemSerializer(entry).data,
            status=status.HTTP_201_CREATED,
        )


class ProgressSummaryView(APIView):
    """Return student attendance rate, tutoring hours, subject trends, and mastery timeline."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Progress"],
        summary="Get student progress summary and mastery delta timeline",
        parameters=[ProgressSummaryQuerySerializer],
        responses={200: ProgressSummaryResponseSerializer},
    )
    def get(self, request):
        query_serializer = ProgressSummaryQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)
        params = query_serializer.validated_data

        requested_student_id = params.get("student_id")
        user = request.user
        if user.is_coordinator or user.is_system_admin:
            if requested_student_id is not None:
                if not User.objects.filter(pk=requested_student_id).exists():
                    raise NotFound("Student not found.")
                target_student_id = requested_student_id
            else:
                target_student_id = user.pk
        else:
            if requested_student_id is not None and requested_student_id != user.pk:
                raise PermissionDenied("Students may only view their own progress summary.")
            target_student_id = user.pk

        summary = get_student_progress_summary(
            student_id=target_student_id,
            subject_id=params.get("subject_id"),
            date_from=params.get("date_from"),
            date_to=params.get("date_to"),
        )
        return Response(
            ProgressSummaryResponseSerializer(summary).data,
            status=status.HTTP_200_OK,
        )


class SessionEvaluateView(APIView):
    """Submit a student's one-time dual-score evaluation for a completed tutoring session."""

    permission_classes = [IsStudentCapability]

    @extend_schema(
        tags=["Progress"],
        summary="Submit dual-score tutor evaluation for a completed session",
        request=TutorEvaluationCreateSerializer,
        responses={201: TutorEvaluationResponseSerializer},
    )
    def post(self, request, session_id: int):
        serializer = TutorEvaluationCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        evaluation, tutor_summary = submit_evaluation(
            actor=request.user,
            session_id=session_id,
            rating=serializer.validated_data["rating"],
            clarity_rating=serializer.validated_data["clarity_rating"],
            feedback=serializer.validated_data["feedback"],
        )
        return Response(
            {
                "evaluation": TutorEvaluationItemSerializer(evaluation).data,
                "tutor_summary": tutor_summary,
            },
            status=status.HTTP_201_CREATED,
        )


class AnalyticsOverviewView(APIView):
    """Return coordinator analytics KPIs, weekly series, weak topics, and tutor leaderboard."""

    permission_classes = [IsCoordinatorCapability]

    @extend_schema(
        tags=["Analytics"],
        summary="Coordinator analytics overview",
        parameters=[AnalyticsQuerySerializer],
        responses={200: AnalyticsOverviewResponseSerializer},
    )
    def get(self, request):
        query_serializer = AnalyticsQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)
        params = query_serializer.validated_data

        overview = get_coordinator_analytics_overview(
            department=params.get("department"),
            subject_id=params.get("subject_id"),
            date_from=params.get("date_from"),
            date_to=params.get("date_to"),
        )
        return Response(
            AnalyticsOverviewResponseSerializer(overview).data,
            status=status.HTTP_200_OK,
        )


class AnalyticsExportCsvView(APIView):
    """Export de-identified coordinator analytics report as UTF-8 CSV with audit logging."""

    permission_classes = [IsCoordinatorCapability]
    renderer_classes = [JSONRenderer, CSVPassthroughRenderer]

    @extend_schema(
        tags=["Analytics"],
        summary="Export de-identified coordinator analytics CSV",
        parameters=[AnalyticsQuerySerializer],
        responses={(200, "text/csv"): OpenApiTypes.STR},
    )
    def get(self, request):
        query_serializer = AnalyticsQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)
        params = query_serializer.validated_data

        csv_content, _ = export_analytics_csv(
            actor=request.user,
            department=params.get("department"),
            subject_id=params.get("subject_id"),
            date_from=params.get("date_from"),
            date_to=params.get("date_to"),
        )
        response = HttpResponse(csv_content, content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="unipeer-analytics.csv"'
        return response
