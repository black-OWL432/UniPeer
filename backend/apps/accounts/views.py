"""Authentication views for CSRF, student registration, session login/logout, and /me."""

from __future__ import annotations

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Q
from django.middleware.csrf import get_token
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.accounts.serializers import (
    AcademicProfileSummarySerializer,
    AuthResponseSerializer,
    CsrfTokenSerializer,
    LoginSerializer,
    MeResponseSerializer,
    RegisterSerializer,
    TutorProfileSummarySerializer,
    UserSummarySerializer,
)
from apps.accounts.services import authenticate_and_login, logout_user, register_student
from apps.catalog.models import TutorSubjectOffering
from apps.scheduling.models import TutoringRequest, TutoringSession


@method_decorator(ensure_csrf_cookie, name="dispatch")
class CsrfView(APIView):
    """Issue a CSRF cookie and return the token for SPA state-changing requests."""

    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(
        tags=["Auth"],
        summary="Obtain CSRF cookie and token",
        responses={200: CsrfTokenSerializer},
    )
    def get(self, request):
        return Response({"csrfToken": get_token(request)}, status=status.HTTP_200_OK)


@method_decorator(csrf_protect, name="dispatch")
class RegisterView(APIView):
    """Register a new STUDENT account with optional academic profile."""

    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(
        tags=["Auth"],
        summary="Register student account",
        request=RegisterSerializer,
        responses={201: AuthResponseSerializer},
    )
    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = register_student(
            email=serializer.validated_data["email"],
            password=serializer.validated_data["password"],
            full_name=serializer.validated_data["full_name"],
            academic_profile=serializer.validated_data.get("academic_profile"),
        )
        return Response(
            {
                "user": UserSummarySerializer(user).data,
                "capabilities": user.capabilities,
            },
            status=status.HTTP_201_CREATED,
        )


@method_decorator(csrf_protect, name="dispatch")
class LoginView(APIView):
    """Authenticate an active user and issue a 1-hour HttpOnly session cookie."""

    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(
        tags=["Auth"],
        summary="Login with email and password",
        request=LoginSerializer,
        responses={200: AuthResponseSerializer},
    )
    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user, tab_token = authenticate_and_login(
            request,
            email=serializer.validated_data["email"],
            password=serializer.validated_data["password"],
        )
        payload = {
            "user": UserSummarySerializer(user).data,
            "capabilities": user.capabilities,
        }
        if tab_token is not None:
            payload["tab_token"] = tab_token
        return Response(payload, status=status.HTTP_200_OK)


class LogoutView(APIView):
    """Log out the current authenticated user and flush their session."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Auth"],
        summary="Logout current session",
        request=None,
        responses={204: None},
    )
    def post(self, request):
        logout_user(request)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MeView(APIView):
    """Return the authenticated user, profiles, capabilities, and sidebar badge counts."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Auth"],
        summary="Current authenticated user profile and capabilities",
        responses={200: MeResponseSerializer},
    )
    def get(self, request):
        user = User.objects.select_related("academic_profile", "tutor_profile").get(
            pk=request.user.pk
        )

        try:
            academic_profile_data = AcademicProfileSummarySerializer(user.academic_profile).data
        except ObjectDoesNotExist:
            academic_profile_data = None

        try:
            tutor_profile_data = TutorProfileSummarySerializer(user.tutor_profile).data
        except ObjectDoesNotExist:
            tutor_profile_data = None

        now = timezone.now()
        pending_incoming_requests = 0
        upcoming_sessions = 0
        pending_tutor_applications = 0
        pending_offering_reviews = 0

        if user.is_student:
            upcoming_sessions = TutoringSession.objects.filter(
                Q(student=user) | Q(tutor_id=user.pk),
                status=TutoringSession.Status.SCHEDULED,
                start_at__gt=now,
            ).count()
        if user.is_approved_tutor:
            pending_incoming_requests = TutoringRequest.objects.filter(
                tutor_id=user.pk,
                status=TutoringRequest.Status.PENDING,
            ).count()
        if user.is_coordinator:
            pending_tutor_applications = User.objects.filter(
                base_role=User.BaseRole.STUDENT,
                tutor_status=User.TutorStatus.PENDING,
            ).count()
            pending_offering_reviews = TutorSubjectOffering.objects.filter(
                approval_status=TutorSubjectOffering.ApprovalStatus.PENDING,
            ).count()
            upcoming_sessions = TutoringSession.objects.filter(
                status=TutoringSession.Status.SCHEDULED,
                start_at__gt=now,
            ).count()

        return Response(
            {
                "user": UserSummarySerializer(user).data,
                "academic_profile": academic_profile_data,
                "tutor_profile": tutor_profile_data,
                "capabilities": user.capabilities,
                "badges": {
                    "pending_incoming_requests": pending_incoming_requests,
                    "upcoming_sessions": upcoming_sessions,
                    "pending_tutor_applications": pending_tutor_applications,
                    "pending_offering_reviews": pending_offering_reviews,
                },
            },
            status=status.HTTP_200_OK,
        )
