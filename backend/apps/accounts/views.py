"""Authentication, self-service profile, and system admin views."""

from __future__ import annotations

from django.core.exceptions import ObjectDoesNotExist
from django.middleware.csrf import get_token
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema
from rest_framework import generics, status
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.filters import AdminUserFilter, AuditLogFilter
from apps.accounts.models import AuditLog, User
from apps.accounts.serializers import (
    AcademicProfileSummarySerializer,
    AdminUserCreateSerializer,
    AdminUserSerializer,
    AdminUserUpdateSerializer,
    AuditLogSerializer,
    AuthResponseSerializer,
    CsrfTokenSerializer,
    LoginSerializer,
    MeResponseSerializer,
    ProfileResponseSerializer,
    ProfileUpdateSerializer,
    RegisterSerializer,
    TutorProfileSummarySerializer,
    UserSummarySerializer,
)
from apps.accounts.services import (
    admin_create_user,
    admin_update_user,
    authenticate_and_login,
    get_auth_me_badges,
    logout_user,
    register_student,
    update_own_profile,
)
from apps.common.pagination import StandardPageNumberPagination
from apps.common.permissions import IsSystemAdmin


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
    """Return the authenticated user, profiles, capabilities, and live dashboard badges."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Auth"],
        summary="Current authenticated user profile, capabilities, and dashboard badges",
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

        sidebar_badges, dashboard_badges = get_auth_me_badges(user)

        return Response(
            {
                "user": UserSummarySerializer(user).data,
                "academic_profile": academic_profile_data,
                "tutor_profile": tutor_profile_data,
                "capabilities": user.capabilities,
                "badges": sidebar_badges,
                "dashboard_badges": dashboard_badges,
            },
            status=status.HTTP_200_OK,
        )


class ProfileView(APIView):
    """Read or update the authenticated user's profile and AcademicProfile."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Profile"],
        summary="Get current authenticated user profile",
        responses={200: ProfileResponseSerializer},
    )
    def get(self, request):
        user = User.objects.select_related("academic_profile").get(pk=request.user.pk)
        return Response(ProfileResponseSerializer(user).data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Profile"],
        summary="Update current user full name and/or upsert academic profile",
        request=ProfileUpdateSerializer,
        responses={200: ProfileResponseSerializer},
    )
    def patch(self, request):
        user = User.objects.select_related("academic_profile").get(pk=request.user.pk)
        try:
            existing_academic_profile = user.academic_profile
        except ObjectDoesNotExist:
            existing_academic_profile = None

        serializer = ProfileUpdateSerializer(
            data=request.data,
            context={
                "user": user,
                "has_academic_profile": existing_academic_profile is not None,
            },
        )
        serializer.is_valid(raise_exception=True)
        updated_user = update_own_profile(
            user=user,
            full_name=serializer.validated_data.get("full_name"),
            academic_profile=serializer.validated_data.get("academic_profile"),
        )
        return Response(ProfileResponseSerializer(updated_user).data, status=status.HTTP_200_OK)


class AdminUserListCreateView(generics.ListCreateAPIView):
    """System Admin user directory listing/filtering and account creation (UC-23)."""

    permission_classes = [IsSystemAdmin]
    serializer_class = AdminUserSerializer
    pagination_class = StandardPageNumberPagination
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_class = AdminUserFilter
    search_fields = ["full_name", "email", "academic_profile__student_id_no"]
    ordering_fields = [
        "created_at",
        "updated_at",
        "full_name",
        "email",
        "base_role",
        "tutor_status",
        "is_active",
    ]
    ordering = ["-created_at", "id"]

    def get_queryset(self):
        return User.objects.select_related("academic_profile", "tutor_profile").order_by(
            "-created_at", "id"
        )

    @extend_schema(
        tags=["System Admin"],
        summary="List users in the system directory",
        responses={200: AdminUserSerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        tags=["System Admin"],
        summary="Create a new user account as System Admin",
        request=AdminUserCreateSerializer,
        responses={201: AdminUserSerializer},
    )
    def post(self, request, *args, **kwargs):
        serializer = AdminUserCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = admin_create_user(
            actor=request.user,
            email=serializer.validated_data["email"],
            password=serializer.validated_data["password"],
            full_name=serializer.validated_data["full_name"],
            base_role=serializer.validated_data["base_role"],
            tutor_status=serializer.validated_data["tutor_status"],
            is_active=serializer.validated_data.get("is_active", True),
        )
        return Response(AdminUserSerializer(user).data, status=status.HTTP_201_CREATED)


class AdminUserDetailView(generics.GenericAPIView):
    """System Admin user retrieval and atomic role/status/active management (UC-23)."""

    permission_classes = [IsSystemAdmin]
    serializer_class = AdminUserSerializer

    def get_queryset(self):
        return User.objects.select_related("academic_profile", "tutor_profile")

    @extend_schema(
        tags=["System Admin"],
        summary="Retrieve a user account by ID",
        responses={200: AdminUserSerializer},
    )
    def get(self, request, pk: int):
        user = self.get_object()
        return Response(AdminUserSerializer(user).data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["System Admin"],
        summary="Update user full name, role, tutor status, or active state",
        request=AdminUserUpdateSerializer,
        responses={200: AdminUserSerializer},
    )
    def patch(self, request, pk: int):
        serializer = AdminUserUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        updated_user = admin_update_user(
            actor=request.user,
            user_id=pk,
            full_name=serializer.validated_data.get("full_name"),
            base_role=serializer.validated_data.get("base_role"),
            tutor_status=serializer.validated_data.get("tutor_status"),
            is_active=serializer.validated_data.get("is_active"),
        )
        return Response(AdminUserSerializer(updated_user).data, status=status.HTTP_200_OK)


class AdminAuditLogListView(generics.ListAPIView):
    """Read-only paginated feed of append-only system audit logs (UC-24, NFR-08)."""

    permission_classes = [IsSystemAdmin]
    serializer_class = AuditLogSerializer
    pagination_class = StandardPageNumberPagination
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_class = AuditLogFilter
    search_fields = ["summary", "entity_id", "user__email"]
    ordering_fields = ["created_at", "action", "entity_name"]
    ordering = ["-created_at", "-id"]

    def get_queryset(self):
        return AuditLog.objects.select_related("user").order_by("-created_at", "-id")

    @extend_schema(
        tags=["System Admin"],
        summary="List append-only system audit logs",
        responses={200: AuditLogSerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)
