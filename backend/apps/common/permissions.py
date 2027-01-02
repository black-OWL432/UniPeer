"""Capability-based DRF permissions aligned with UniPeer RBAC matrix."""

from __future__ import annotations

from django.conf import settings
from rest_framework.permissions import BasePermission


class IsDebugOrAuthenticated(BasePermission):
    """Allow OpenAPI schema/docs in DEBUG mode or for authenticated users."""

    def has_permission(self, request, view) -> bool:
        if settings.DEBUG:
            return True
        user = request.user
        return bool(user and user.is_authenticated and user.is_active)


class IsStudentCapability(BasePermission):
    """Requires an active STUDENT user."""

    def has_permission(self, request, view) -> bool:
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and user.is_active
            and getattr(user, "base_role", None) == "STUDENT"
        )


class IsApprovedTutorCapability(BasePermission):
    """Requires an active STUDENT user with APPROVED tutor capability."""

    def has_permission(self, request, view) -> bool:
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and user.is_active
            and getattr(user, "base_role", None) == "STUDENT"
            and getattr(user, "tutor_status", None) == "APPROVED"
        )


class IsCoordinatorCapability(BasePermission):
    """Requires an active Academic Coordinator."""

    def has_permission(self, request, view) -> bool:
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and user.is_active
            and getattr(user, "base_role", None) == "COORDINATOR"
        )


class IsSystemAdmin(BasePermission):
    """Requires an active System Administrator."""

    def has_permission(self, request, view) -> bool:
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and user.is_active
            and getattr(user, "base_role", None) == "ADMIN"
        )


class IsOwnerOrAdmin(BasePermission):
    """Allows access to the owning user or an active System Admin."""

    def has_permission(self, request, view) -> bool:
        user = request.user
        return bool(user and user.is_authenticated and user.is_active)

    def has_object_permission(self, request, view, obj) -> bool:
        user = request.user
        if getattr(user, "base_role", None) == "ADMIN":
            return True
        if obj == user:
            return True
        if hasattr(obj, "user_id"):
            return obj.user_id == user.pk
        if hasattr(obj, "student_id"):
            return obj.student_id == user.pk
        if hasattr(obj, "tutor_id"):
            return obj.tutor_id == user.pk
        return False


class IsParticipantOrCoordinator(BasePermission):
    """Allows access to a session/request participant (student or tutor) or a Coordinator."""

    def has_permission(self, request, view) -> bool:
        user = request.user
        return bool(user and user.is_authenticated and user.is_active)

    def has_object_permission(self, request, view, obj) -> bool:
        user = request.user
        if getattr(user, "base_role", None) == "COORDINATOR":
            return True
        return (
            getattr(obj, "student_id", None) == user.pk
            or getattr(obj, "tutor_id", None) == user.pk
        )
