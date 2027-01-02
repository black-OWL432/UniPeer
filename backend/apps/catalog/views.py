"""REST views for academic catalog, tutor self-service onboarding, and coordinator reviews."""

from __future__ import annotations

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import generics, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.catalog.filters import (
    CoordinatorTutorFilter,
    SubjectFilter,
    TopicFilter,
    TutorOfferingFilter,
)
from apps.catalog.models import Subject, Topic, TutorSubjectOffering
from apps.catalog.serializers import (
    CoordinatorOfferingReviewSerializer,
    CoordinatorTutorReviewSerializer,
    CoordinatorTutorSerializer,
    SubjectCreateSerializer,
    SubjectSerializer,
    SubjectUpdateSerializer,
    TopicCreateSerializer,
    TopicSerializer,
    TopicUpdateSerializer,
    TutorApplySerializer,
    TutorMeSerializer,
    TutorMeUpdateSerializer,
    TutorOfferingCreateSerializer,
    TutorSubjectOfferingSerializer,
)
from apps.catalog.services import (
    apply_as_tutor,
    create_subject,
    create_topic,
    create_tutor_offering,
    delete_subject,
    delete_topic,
    delete_tutor_offering,
    review_offering,
    review_tutor,
    update_subject,
    update_topic,
    update_tutor_profile,
)
from apps.common.permissions import (
    IsApprovedTutorCapability,
    IsCoordinatorCapability,
    IsStudentCapability,
)


def _serialize_tutor_me(user: User) -> dict:
    try:
        tutor_profile = user.tutor_profile
    except ObjectDoesNotExist:
        tutor_profile = None
    offerings = list(tutor_profile.subject_offerings.all()) if tutor_profile is not None else []
    return TutorMeSerializer(
        {
            "tutor_status": user.tutor_status,
            "tutor_profile": tutor_profile,
            "offerings": offerings,
        }
    ).data


# ---------------------------------------------------------------------------
# Academic Catalog CRUD Views
# ---------------------------------------------------------------------------


class SubjectListCreateView(generics.ListCreateAPIView):
    """List academic subjects with prefetched topics (authenticated) or create one (coordinator)."""

    queryset = Subject.objects.prefetch_related("topics").order_by("code")
    serializer_class = SubjectSerializer
    filterset_class = SubjectFilter
    search_fields = ["code", "title"]
    ordering_fields = ["code", "title", "department", "is_active", "created_at"]
    ordering = ["code"]

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsCoordinatorCapability()]
        return [IsAuthenticated()]

    @extend_schema(
        tags=["Catalog"],
        summary="List academic subjects with nested topics",
        responses={200: SubjectSerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        tags=["Catalog"],
        summary="Create a new academic subject",
        request=SubjectCreateSerializer,
        responses={201: SubjectSerializer},
    )
    def post(self, request, *args, **kwargs):
        serializer = SubjectCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        subject = create_subject(
            actor=request.user,
            code=serializer.validated_data["code"],
            title=serializer.validated_data["title"],
            department=serializer.validated_data["department"],
            is_active=serializer.validated_data.get("is_active", True),
        )
        subject = Subject.objects.prefetch_related("topics").get(pk=subject.pk)
        return Response(SubjectSerializer(subject).data, status=status.HTTP_201_CREATED)


class SubjectDetailView(generics.RetrieveUpdateDestroyAPIView):
    """Retrieve (authenticated) or update/delete (coordinator) an academic subject."""

    queryset = Subject.objects.prefetch_related("topics")
    serializer_class = SubjectSerializer
    http_method_names = ["get", "patch", "delete", "head", "options"]

    def get_permissions(self):
        if self.request.method in ("PATCH", "DELETE"):
            return [IsCoordinatorCapability()]
        return [IsAuthenticated()]

    @extend_schema(
        tags=["Catalog"],
        summary="Retrieve an academic subject with its topics",
        responses={200: SubjectSerializer},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        tags=["Catalog"],
        summary="Update an academic subject",
        request=SubjectUpdateSerializer,
        responses={200: SubjectSerializer},
    )
    def patch(self, request, *args, **kwargs):
        subject = self.get_object()
        serializer = SubjectUpdateSerializer(
            data=request.data,
            context={"subject": subject},
        )
        serializer.is_valid(raise_exception=True)
        updated = update_subject(
            actor=request.user,
            subject=subject,
            data=serializer.validated_data,
        )
        updated = Subject.objects.prefetch_related("topics").get(pk=updated.pk)
        return Response(SubjectSerializer(updated).data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Catalog"],
        summary="Delete an unreferenced academic subject",
        responses={204: None},
    )
    def delete(self, request, *args, **kwargs):
        subject = self.get_object()
        delete_subject(actor=request.user, subject=subject)
        return Response(status=status.HTTP_204_NO_CONTENT)


class SubjectTopicListCreateView(generics.ListCreateAPIView):
    """List topics for a subject (authenticated) or create a topic under it (coordinator)."""

    serializer_class = TopicSerializer
    filterset_class = TopicFilter
    search_fields = ["name"]
    ordering_fields = ["name", "difficulty", "id"]
    ordering = ["name", "id"]

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsCoordinatorCapability()]
        return [IsAuthenticated()]

    def _get_subject(self) -> Subject:
        return get_object_or_404(Subject, pk=self.kwargs["subject_id"])

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Topic.objects.none()
        subject = self._get_subject()
        return Topic.objects.filter(subject=subject).order_by("name", "id")

    @extend_schema(
        tags=["Catalog"],
        summary="List topics for a subject",
        responses={200: TopicSerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        tags=["Catalog"],
        summary="Create a topic under a subject",
        request=TopicCreateSerializer,
        responses={201: TopicSerializer},
    )
    def post(self, request, *args, **kwargs):
        subject = self._get_subject()
        serializer = TopicCreateSerializer(data=request.data, context={"subject": subject})
        serializer.is_valid(raise_exception=True)
        topic = create_topic(
            actor=request.user,
            subject=subject,
            name=serializer.validated_data["name"],
            difficulty=serializer.validated_data.get("difficulty", Topic.Difficulty.MEDIUM),
        )
        return Response(TopicSerializer(topic).data, status=status.HTTP_201_CREATED)


class TopicDetailView(generics.RetrieveUpdateDestroyAPIView):
    """Retrieve (authenticated) or update/delete (coordinator) a topic."""

    queryset = Topic.objects.select_related("subject")
    serializer_class = TopicSerializer
    http_method_names = ["get", "patch", "delete", "head", "options"]

    def get_permissions(self):
        if self.request.method in ("PATCH", "DELETE"):
            return [IsCoordinatorCapability()]
        return [IsAuthenticated()]

    @extend_schema(
        tags=["Catalog"],
        summary="Retrieve a topic",
        responses={200: TopicSerializer},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        tags=["Catalog"],
        summary="Update a topic",
        request=TopicUpdateSerializer,
        responses={200: TopicSerializer},
    )
    def patch(self, request, *args, **kwargs):
        topic = self.get_object()
        serializer = TopicUpdateSerializer(data=request.data, context={"topic": topic})
        serializer.is_valid(raise_exception=True)
        updated = update_topic(
            actor=request.user,
            topic=topic,
            data=serializer.validated_data,
        )
        return Response(TopicSerializer(updated).data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Catalog"],
        summary="Delete an unreferenced topic",
        responses={204: None},
    )
    def delete(self, request, *args, **kwargs):
        topic = self.get_object()
        delete_topic(actor=request.user, topic=topic)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Tutor Self-Service Onboarding & Offerings Views
# ---------------------------------------------------------------------------


class TutorApplyView(APIView):
    """Submit or revise a student's peer tutor application (UC-05)."""

    permission_classes = [IsStudentCapability]

    @extend_schema(
        tags=["Tutors"],
        summary="Submit or revise a peer tutor application",
        request=TutorApplySerializer,
        responses={201: TutorMeSerializer},
    )
    def post(self, request):
        serializer = TutorApplySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        updated_user = apply_as_tutor(
            user=request.user,
            bio=serializer.validated_data["bio"],
            statement=serializer.validated_data["statement"],
            max_weekly_hours=serializer.validated_data["max_weekly_hours"],
            offerings=serializer.validated_data["offerings"],
        )
        return Response(_serialize_tutor_me(updated_user), status=status.HTTP_201_CREATED)


class TutorMeView(APIView):
    """Read current user's tutor status/profile/offerings or update approved tutor profile."""

    http_method_names = ["get", "patch", "head", "options"]

    def get_permissions(self):
        if self.request.method == "PATCH":
            return [IsApprovedTutorCapability()]
        return [IsAuthenticated()]

    @extend_schema(
        tags=["Tutors"],
        summary="Get current user's tutor status, profile, and subject offerings",
        responses={200: TutorMeSerializer},
    )
    def get(self, request):
        user = (
            User.objects.select_related("tutor_profile")
            .prefetch_related(
                Prefetch(
                    "tutor_profile__subject_offerings",
                    queryset=TutorSubjectOffering.objects.select_related("subject").order_by(
                        "subject__code", "id"
                    ),
                )
            )
            .get(pk=request.user.pk)
        )
        return Response(_serialize_tutor_me(user), status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Tutors"],
        summary="Update approved peer tutor profile",
        request=TutorMeUpdateSerializer,
        responses={200: TutorMeSerializer},
    )
    def patch(self, request):
        serializer = TutorMeUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        updated_user = update_tutor_profile(
            user=request.user,
            data=serializer.validated_data,
        )
        return Response(_serialize_tutor_me(updated_user), status=status.HTTP_200_OK)


class TutorMyOfferingListCreateView(generics.ListCreateAPIView):
    """List own subject offerings or request a new subject offering as an approved tutor."""

    permission_classes = [IsApprovedTutorCapability]
    serializer_class = TutorSubjectOfferingSerializer
    filterset_class = TutorOfferingFilter
    search_fields = ["subject__code", "subject__title"]
    ordering_fields = ["id", "approval_status", "subject__code"]
    ordering = ["subject__code", "id"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return TutorSubjectOffering.objects.none()
        return (
            TutorSubjectOffering.objects.filter(tutor_id=self.request.user.pk)
            .select_related("subject")
            .order_by("subject__code", "id")
        )

    @extend_schema(
        tags=["Tutors"],
        summary="List current tutor's subject offerings",
        responses={200: TutorSubjectOfferingSerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        tags=["Tutors"],
        summary="Submit a new pending subject offering",
        request=TutorOfferingCreateSerializer,
        responses={201: TutorSubjectOfferingSerializer},
    )
    def post(self, request, *args, **kwargs):
        serializer = TutorOfferingCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        offering = create_tutor_offering(
            user=request.user,
            subject_id=serializer.validated_data["subject_id"],
            achieved_grade=serializer.validated_data["achieved_grade"],
        )
        return Response(
            TutorSubjectOfferingSerializer(offering).data,
            status=status.HTTP_201_CREATED,
        )


class TutorMyOfferingDeleteView(APIView):
    """Delete an approved tutor's own subject offering when no active scheduled sessions exist."""

    permission_classes = [IsApprovedTutorCapability]

    @extend_schema(
        tags=["Tutors"],
        summary="Delete own subject offering",
        responses={204: None},
    )
    def delete(self, request, pk: int):
        delete_tutor_offering(user=request.user, offering_id=pk)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Coordinator Tutor & Offering Review Views
# ---------------------------------------------------------------------------


class CoordinatorTutorListView(generics.ListAPIView):
    """List and filter tutor applicants and approved/suspended tutors for coordinators."""

    permission_classes = [IsCoordinatorCapability]
    serializer_class = CoordinatorTutorSerializer
    filterset_class = CoordinatorTutorFilter
    search_fields = ["full_name", "email", "academic_profile__student_id_no"]
    ordering_fields = ["created_at", "full_name", "email", "tutor_status"]
    ordering = ["-created_at", "id"]

    def get_queryset(self):
        return (
            User.objects.filter(base_role=User.BaseRole.STUDENT)
            .filter(Q(tutor_profile__isnull=False) | ~Q(tutor_status=User.TutorStatus.NONE))
            .select_related("academic_profile", "tutor_profile")
            .prefetch_related(
                Prefetch(
                    "tutor_profile__subject_offerings",
                    queryset=TutorSubjectOffering.objects.select_related("subject").order_by(
                        "subject__code", "id"
                    ),
                )
            )
            .order_by("-created_at", "id")
        )

    @extend_schema(
        tags=["Coordinator"],
        summary="List and filter tutor applicants and tutors",
        responses={200: CoordinatorTutorSerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class CoordinatorTutorReviewView(APIView):
    """Approve, reject, suspend, or reactivate a peer tutor atomically (UC-15, UC-16)."""

    permission_classes = [IsCoordinatorCapability]
    http_method_names = ["patch", "head", "options"]

    @extend_schema(
        tags=["Coordinator"],
        summary="Review a peer tutor application or tutor lifecycle status",
        request=CoordinatorTutorReviewSerializer,
        responses={200: CoordinatorTutorSerializer},
    )
    def patch(self, request, user_id: int):
        serializer = CoordinatorTutorReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        updated_user = review_tutor(
            actor=request.user,
            user_id=user_id,
            action=serializer.validated_data["action"],
            reason=serializer.validated_data.get("reason", ""),
            approve_all_pending_offerings=serializer.validated_data.get(
                "approve_all_pending_offerings", False
            ),
            approved_offering_ids=serializer.validated_data.get("approved_offering_ids", []),
            rejected_offerings=serializer.validated_data.get("rejected_offerings", []),
        )
        return Response(
            CoordinatorTutorSerializer(updated_user).data,
            status=status.HTTP_200_OK,
        )


class CoordinatorOfferingReviewView(APIView):
    """Approve or reject a pending tutor subject offering atomically (UC-16)."""

    permission_classes = [IsCoordinatorCapability]
    http_method_names = ["patch", "head", "options"]

    @extend_schema(
        tags=["Coordinator"],
        summary="Approve or reject a pending tutor subject offering",
        request=CoordinatorOfferingReviewSerializer,
        responses={200: TutorSubjectOfferingSerializer},
    )
    def patch(self, request, pk: int):
        serializer = CoordinatorOfferingReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        offering = review_offering(
            actor=request.user,
            offering_id=pk,
            approval_status=serializer.validated_data["approval_status"],
            reason=serializer.validated_data.get("reason", ""),
        )
        return Response(
            TutorSubjectOfferingSerializer(offering).data,
            status=status.HTTP_200_OK,
        )
