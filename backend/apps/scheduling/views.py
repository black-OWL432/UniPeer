"""Views for timetables, tutor availability, slot engine, tutoring requests, and sessions."""

from __future__ import annotations

from datetime import date
from typing import Any

from django.shortcuts import get_object_or_404
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import generics, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.catalog.models import TutorProfile
from apps.common.exceptions import DomainValidationError
from apps.common.permissions import (
    IsApprovedTutorCapability,
    IsOwnerOrAdmin,
    IsParticipantOrCoordinator,
    IsStudentCapability,
    IsSystemAdmin,
)
from apps.diagnostics import selectors as diagnostics_selectors
from apps.scheduling.filters import TutoringRequestFilter, TutoringSessionFilter
from apps.scheduling.models import (
    TutorAvailability,
    TutoringRequest,
    TutoringSession,
    WeeklyClassBlock,
)
from apps.scheduling.selectors import KL_TIMEZONE_NAME, compute_available_slots
from apps.scheduling.serializers import (
    AcceptRequestResponseSerializer,
    AvailableSlotsResponseSerializer,
    RequestReasonSerializer,
    SessionCancelSerializer,
    SlotQuerySerializer,
    TutorAvailabilitySerializer,
    TutoringRequestCreateSerializer,
    TutoringRequestSerializer,
    TutoringRequestTargetSerializer,
    TutoringSessionSerializer,
    WeeklyClassBlockSerializer,
)
from apps.scheduling.services import (
    accept_tutoring_request,
    cancel_tutoring_request,
    cancel_tutoring_session,
    create_class_block,
    create_tutor_availability,
    create_tutoring_request,
    decline_tutoring_request,
    delete_class_block,
    delete_tutor_availability,
    target_tutoring_request,
    update_class_block,
    update_tutor_availability,
)

VALID_VIEW_MODES = ("student", "tutor", "coordinator")


def _resolve_view_mode(user: User, raw_mode: str | None) -> str:
    """Resolve and authorize the student|tutor|coordinator listing mode."""
    if not raw_mode:
        if user.is_coordinator or user.is_system_admin:
            return "coordinator"
        return "student"

    mode = raw_mode.strip().lower()
    if mode not in VALID_VIEW_MODES:
        raise DomainValidationError(
            detail="mode must be one of 'student', 'tutor', or 'coordinator'.",
            errors={"mode": ["Must be one of: student, tutor, coordinator."]},
        )

    if mode == "tutor" and not user.is_approved_tutor:
        raise PermissionDenied("Approved peer tutor capability is required for tutor mode.")
    if mode == "coordinator" and not (user.is_coordinator or user.is_system_admin):
        raise PermissionDenied("Coordinator or Admin role is required for coordinator mode.")
    return mode


def _build_weak_topics_map(pairs: set[tuple[int, int]]) -> dict[tuple[int, int], list[dict]]:
    """Fetch diagnostic weak topics once per unique (student_id, subject_id) pair on a page."""
    return {
        (student_id, subject_id): diagnostics_selectors.get_student_weak_topics(
            student_id,
            subject_id,
        )
        for student_id, subject_id in pairs
    }


def _validate_date_range_params(query_params: Any) -> None:
    """Reject inverted date_from > date_to query parameters with 400."""
    raw_from = query_params.get("date_from")
    raw_to = query_params.get("date_to")
    if raw_from and raw_to:
        try:
            d_from = date.fromisoformat(raw_from)
            d_to = date.fromisoformat(raw_to)
        except ValueError:
            return
        if d_from > d_to:
            raise DomainValidationError(
                detail="date_from must be on or before date_to.",
                errors={"date_from": ["date_from must be on or before date_to."]},
            )


# ---------------------------------------------------------------------------
# Phase 1: Timetables, Tutor Availability & Slot Engine
# ---------------------------------------------------------------------------


class WeeklyClassBlockListCreateView(generics.ListCreateAPIView):
    """List and create recurring weekly class blocks for the authenticated user."""

    serializer_class = WeeklyClassBlockSerializer
    permission_classes = [IsAuthenticated]
    filter_backends = []

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return WeeklyClassBlock.objects.none()
        return WeeklyClassBlock.objects.filter(user=self.request.user).order_by(
            "day_of_week",
            "start_time",
        )

    @extend_schema(
        tags=["Timetable"],
        summary="List own weekly class blocks",
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        tags=["Timetable"],
        summary="Create a weekly class block",
    )
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        block = create_class_block(
            user=request.user,
            day_of_week=serializer.validated_data["day_of_week"],
            start_time=serializer.validated_data["start_time"],
            end_time=serializer.validated_data["end_time"],
            label=serializer.validated_data["label"],
        )
        return Response(self.get_serializer(block).data, status=status.HTTP_201_CREATED)


class WeeklyClassBlockDetailView(generics.RetrieveUpdateDestroyAPIView):
    """Retrieve, update, or delete a weekly class block (owner or System Admin)."""

    serializer_class = WeeklyClassBlockSerializer
    permission_classes = [IsOwnerOrAdmin]
    http_method_names = ["get", "patch", "delete", "head", "options"]
    queryset = WeeklyClassBlock.objects.select_related("user")

    @extend_schema(
        tags=["Timetable"],
        summary="Retrieve a weekly class block",
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        tags=["Timetable"],
        summary="Update a weekly class block",
    )
    def patch(self, request, *args, **kwargs):
        block = self.get_object()
        serializer = self.get_serializer(block, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        updated = update_class_block(
            block=block,
            day_of_week=serializer.validated_data.get("day_of_week"),
            start_time=serializer.validated_data.get("start_time"),
            end_time=serializer.validated_data.get("end_time"),
            label=serializer.validated_data.get("label"),
        )
        return Response(self.get_serializer(updated).data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Timetable"],
        summary="Delete a weekly class block",
    )
    def delete(self, request, *args, **kwargs):
        block = self.get_object()
        delete_class_block(block=block)
        return Response(status=status.HTTP_204_NO_CONTENT)


class TutorAvailabilityListCreateView(generics.ListCreateAPIView):
    """List and create recurring tutoring availability windows for the authenticated tutor."""

    serializer_class = TutorAvailabilitySerializer
    permission_classes = [IsApprovedTutorCapability]
    filter_backends = []

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return TutorAvailability.objects.none()
        return TutorAvailability.objects.filter(tutor_id=self.request.user.pk).order_by(
            "day_of_week",
            "start_time",
        )

    @extend_schema(
        tags=["Tutor Availability"],
        summary="List own tutoring availability windows",
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        tags=["Tutor Availability"],
        summary="Create a tutoring availability window",
    )
    def post(self, request, *args, **kwargs):
        tutor = get_object_or_404(TutorProfile, pk=request.user.pk)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        availability = create_tutor_availability(
            tutor=tutor,
            day_of_week=serializer.validated_data["day_of_week"],
            start_time=serializer.validated_data["start_time"],
            end_time=serializer.validated_data["end_time"],
            is_active=serializer.validated_data.get("is_active", True),
        )
        return Response(self.get_serializer(availability).data, status=status.HTTP_201_CREATED)


class TutorAvailabilityDetailView(generics.RetrieveUpdateDestroyAPIView):
    """Retrieve, update/pause/resume, or delete an owned tutor availability window."""

    serializer_class = TutorAvailabilitySerializer
    permission_classes = [IsApprovedTutorCapability]
    http_method_names = ["get", "patch", "delete", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return TutorAvailability.objects.none()
        return TutorAvailability.objects.filter(tutor_id=self.request.user.pk).select_related(
            "tutor"
        )

    @extend_schema(
        tags=["Tutor Availability"],
        summary="Retrieve an own tutoring availability window",
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        tags=["Tutor Availability"],
        summary="Update or pause/resume an own tutoring availability window",
    )
    def patch(self, request, *args, **kwargs):
        availability = self.get_object()
        serializer = self.get_serializer(availability, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        updated = update_tutor_availability(
            availability=availability,
            day_of_week=serializer.validated_data.get("day_of_week"),
            start_time=serializer.validated_data.get("start_time"),
            end_time=serializer.validated_data.get("end_time"),
            is_active=serializer.validated_data.get("is_active"),
        )
        return Response(self.get_serializer(updated).data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Tutor Availability"],
        summary="Delete an own tutoring availability window",
    )
    def delete(self, request, *args, **kwargs):
        availability = self.get_object()
        delete_tutor_availability(availability=availability)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AvailableSlotsView(APIView):
    """Compute conflict-free and capacity-checked candidate tutoring slots."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Scheduling"],
        summary="List conflict-free candidate slots for a tutor",
        parameters=[SlotQuerySerializer],
        responses={200: AvailableSlotsResponseSerializer},
    )
    def get(self, request):
        query_serializer = SlotQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)
        params = query_serializer.validated_data

        slots = compute_available_slots(
            tutor_id=params["tutor_id"],
            student_id=request.user.pk,
            date_from=params["date_from"],
            date_to=params["date_to"],
            duration_minutes=params["duration_minutes"],
        )
        response_serializer = AvailableSlotsResponseSerializer(
            {
                "tutor_id": params["tutor_id"],
                "timezone": KL_TIMEZONE_NAME,
                "duration_minutes": params["duration_minutes"],
                "slots": slots,
            }
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# Phase 2: Tutoring Requests, GiST-Locked Sessions & Coordinator Override
# ---------------------------------------------------------------------------


class TutoringRequestListCreateView(generics.ListCreateAPIView):
    """List tutoring requests by role mode and submit OPEN or targeted PENDING requests."""

    serializer_class = TutoringRequestSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_class = TutoringRequestFilter

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsStudentCapability()]
        return [IsAuthenticated()]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return TutoringRequest.objects.none()

        mode = _resolve_view_mode(self.request.user, self.request.query_params.get("mode"))
        self._resolved_mode = mode

        base_qs = TutoringRequest.objects.select_related(
            "student",
            "tutor__user",
            "subject",
            "topic",
            "session",
        )
        if mode == "student":
            return base_qs.filter(student=self.request.user)
        if mode == "tutor":
            return base_qs.filter(tutor_id=self.request.user.pk)
        return base_qs

    @extend_schema(
        tags=["Tutoring Requests"],
        summary="List tutoring requests filtered by mode, status, and subject",
        parameters=[
            OpenApiParameter(
                name="mode",
                type=OpenApiTypes.STR,
                enum=list(VALID_VIEW_MODES),
                required=False,
                description="View perspective: student, tutor, or coordinator.",
            ),
        ],
        responses={200: TutoringRequestSerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        include_weak_topics = getattr(self, "_resolved_mode", "student") == "tutor"

        page = self.paginate_queryset(queryset)
        items = list(page) if page is not None else list(queryset)

        weak_topics_map: dict[tuple[int, int], list[dict]] = {}
        if include_weak_topics and items:
            pairs = {(req.student_id, req.subject_id) for req in items}
            weak_topics_map = _build_weak_topics_map(pairs)

        context = self.get_serializer_context()
        context["include_weak_topics"] = include_weak_topics
        context["weak_topics_map"] = weak_topics_map
        serializer = self.get_serializer(items, many=True, context=context)

        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Tutoring Requests"],
        summary="Create an OPEN support request (UC-06) or targeted PENDING booking (UC-11)",
        request=TutoringRequestCreateSerializer,
        responses={201: TutoringRequestSerializer},
    )
    def post(self, request, *args, **kwargs):
        input_serializer = TutoringRequestCreateSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        data = input_serializer.validated_data

        req = create_tutoring_request(
            student=request.user,
            subject_id=data["subject_id"],
            topic_id=data.get("topic_id"),
            learning_need=data["learning_need"],
            tutor_id=data.get("tutor_id"),
            requested_start_at=data.get("requested_start_at"),
            requested_end_at=data.get("requested_end_at"),
        )
        return Response(
            TutoringRequestSerializer(req, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


class TutoringRequestTargetView(APIView):
    """Upgrade an OPEN tutoring request in-place to a targeted PENDING booking."""

    permission_classes = [IsStudentCapability]

    @extend_schema(
        tags=["Tutoring Requests"],
        summary="Target an OPEN request to a specific tutor and time slot",
        request=TutoringRequestTargetSerializer,
        responses={200: TutoringRequestSerializer},
    )
    def patch(self, request, pk: int):
        input_serializer = TutoringRequestTargetSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        data = input_serializer.validated_data

        updated = target_tutoring_request(
            request_id=pk,
            student=request.user,
            tutor_id=data["tutor_id"],
            requested_start_at=data["requested_start_at"],
            requested_end_at=data["requested_end_at"],
        )
        return Response(
            TutoringRequestSerializer(updated, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


class TutoringRequestAcceptView(APIView):
    """Accept an incoming PENDING request and atomically create a GiST-locked session."""

    permission_classes = [IsApprovedTutorCapability]

    @extend_schema(
        tags=["Tutoring Requests"],
        summary="Accept a PENDING tutoring request and create a confirmed session",
        request=None,
        responses={200: AcceptRequestResponseSerializer},
    )
    def post(self, request, pk: int):
        req, session, expired_count = accept_tutoring_request(
            request_id=pk,
            tutor_user=request.user,
        )
        weak_topics_map = _build_weak_topics_map({(req.student_id, req.subject_id)})
        serializer_ctx = {
            "request": request,
            "include_weak_topics": True,
            "weak_topics_map": weak_topics_map,
        }
        return Response(
            {
                "request": TutoringRequestSerializer(req, context=serializer_ctx).data,
                "session": TutoringSessionSerializer(session, context=serializer_ctx).data,
                "expired_request_count": expired_count,
            },
            status=status.HTTP_200_OK,
        )


class TutoringRequestDeclineView(APIView):
    """Decline an incoming PENDING tutoring request with an optional reason."""

    permission_classes = [IsApprovedTutorCapability]

    @extend_schema(
        tags=["Tutoring Requests"],
        summary="Decline a PENDING tutoring request",
        request=RequestReasonSerializer,
        responses={200: TutoringRequestSerializer},
    )
    def post(self, request, pk: int):
        input_serializer = RequestReasonSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)

        declined = decline_tutoring_request(
            request_id=pk,
            tutor_user=request.user,
            reason=input_serializer.validated_data.get("reason", ""),
        )
        return Response(
            TutoringRequestSerializer(declined, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


class TutoringRequestCancelView(APIView):
    """Cancel an OPEN or PENDING tutoring request owned by the student."""

    permission_classes = [IsStudentCapability]

    @extend_schema(
        tags=["Tutoring Requests"],
        summary="Cancel an OPEN or PENDING tutoring request",
        request=RequestReasonSerializer,
        responses={200: TutoringRequestSerializer},
    )
    def post(self, request, pk: int):
        input_serializer = RequestReasonSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)

        cancelled = cancel_tutoring_request(
            request_id=pk,
            student=request.user,
            reason=input_serializer.validated_data.get("reason", ""),
        )
        return Response(
            TutoringRequestSerializer(cancelled, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


class TutoringSessionListView(generics.ListAPIView):
    """List tutoring sessions filtered by mode, status, subject, and date range."""

    serializer_class = TutoringSessionSerializer
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend]
    filterset_class = TutoringSessionFilter

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return TutoringSession.objects.none()

        _validate_date_range_params(self.request.query_params)
        mode = _resolve_view_mode(self.request.user, self.request.query_params.get("mode"))
        self._resolved_mode = mode

        base_qs = TutoringSession.objects.select_related(
            "request__subject",
            "request__topic",
            "student",
            "tutor__user",
            "cancelled_by",
            "attendance",
            "evaluation",
        )
        if mode == "student":
            return base_qs.filter(student=self.request.user)
        if mode == "tutor":
            return base_qs.filter(tutor_id=self.request.user.pk)
        return base_qs

    @extend_schema(
        tags=["Sessions"],
        summary="List tutoring sessions filtered by mode, status, subject, and date range",
        parameters=[
            OpenApiParameter(
                name="mode",
                type=OpenApiTypes.STR,
                enum=list(VALID_VIEW_MODES),
                required=False,
                description="View perspective: student, tutor, or coordinator.",
            ),
        ],
        responses={200: TutoringSessionSerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        include_weak_topics = getattr(self, "_resolved_mode", "student") == "tutor"

        page = self.paginate_queryset(queryset)
        items = list(page) if page is not None else list(queryset)

        weak_topics_map: dict[tuple[int, int], list[dict]] = {}
        if include_weak_topics and items:
            pairs = {(sess.student_id, sess.request.subject_id) for sess in items}
            weak_topics_map = _build_weak_topics_map(pairs)

        context = self.get_serializer_context()
        context["include_weak_topics"] = include_weak_topics
        context["weak_topics_map"] = weak_topics_map
        serializer = self.get_serializer(items, many=True, context=context)

        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data, status=status.HTTP_200_OK)


class TutoringSessionDetailView(generics.RetrieveAPIView):
    """Retrieve a single tutoring session for a participant, Coordinator, or Admin."""

    serializer_class = TutoringSessionSerializer
    permission_classes = [IsParticipantOrCoordinator | IsSystemAdmin]
    queryset = TutoringSession.objects.select_related(
        "request__subject",
        "request__topic",
        "student",
        "tutor__user",
        "cancelled_by",
        "attendance",
        "evaluation",
    )

    @extend_schema(
        tags=["Sessions"],
        summary="Retrieve tutoring session details",
        responses={200: TutoringSessionSerializer},
    )
    def get(self, request, *args, **kwargs):
        session = self.get_object()
        include_weak_topics = request.user.pk == session.tutor_id
        weak_topics_map = (
            _build_weak_topics_map({(session.student_id, session.request.subject_id)})
            if include_weak_topics
            else {}
        )
        context = self.get_serializer_context()
        context["include_weak_topics"] = include_weak_topics
        context["weak_topics_map"] = weak_topics_map
        return Response(
            self.get_serializer(session, context=context).data,
            status=status.HTTP_200_OK,
        )


class TutoringSessionCancelView(APIView):
    """Cancel an upcoming SCHEDULED session as participant or via Coordinator/Admin override."""

    permission_classes = [IsParticipantOrCoordinator | IsSystemAdmin]

    @extend_schema(
        tags=["Sessions"],
        summary="Cancel an upcoming session (participant cancel or audited Coordinator override)",
        request=SessionCancelSerializer,
        responses={200: TutoringSessionSerializer},
    )
    def post(self, request, pk: int):
        session = get_object_or_404(TutoringSession, pk=pk)
        self.check_object_permissions(request, session)

        input_serializer = SessionCancelSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)

        cancelled = cancel_tutoring_session(
            session_id=pk,
            actor=request.user,
            reason=input_serializer.get_effective_reason(),
            override=input_serializer.validated_data.get("override", False),
        )
        return Response(
            TutoringSessionSerializer(cancelled, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )
