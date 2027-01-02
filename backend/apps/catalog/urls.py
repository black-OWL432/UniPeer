"""Catalog URL patterns for subjects, topics, tutor onboarding, and coordinator reviews."""

from django.urls import path

from apps.catalog.views import (
    CoordinatorOfferingReviewView,
    CoordinatorTutorListView,
    CoordinatorTutorReviewView,
    SubjectDetailView,
    SubjectListCreateView,
    SubjectTopicListCreateView,
    TopicDetailView,
    TutorApplyView,
    TutorMeView,
    TutorMyOfferingDeleteView,
    TutorMyOfferingListCreateView,
)

urlpatterns = [
    # Academic Catalog CRUD
    path("catalog/subjects/", SubjectListCreateView.as_view(), name="catalog-subject-list"),
    path("catalog/subjects/<int:pk>/", SubjectDetailView.as_view(), name="catalog-subject-detail"),
    path(
        "catalog/subjects/<int:subject_id>/topics/",
        SubjectTopicListCreateView.as_view(),
        name="catalog-subject-topic-list",
    ),
    path("catalog/topics/<int:pk>/", TopicDetailView.as_view(), name="catalog-topic-detail"),
    # Tutor Self-Service Onboarding & Offerings
    path("tutors/apply/", TutorApplyView.as_view(), name="tutor-apply"),
    path("tutors/me/", TutorMeView.as_view(), name="tutor-me"),
    path(
        "tutors/me/offerings/",
        TutorMyOfferingListCreateView.as_view(),
        name="tutor-my-offering-list",
    ),
    path(
        "tutors/me/offerings/<int:pk>/",
        TutorMyOfferingDeleteView.as_view(),
        name="tutor-my-offering-detail",
    ),
    # Coordinator Tutor & Offering Review
    path(
        "coordinator/tutors/",
        CoordinatorTutorListView.as_view(),
        name="coordinator-tutor-list",
    ),
    path(
        "coordinator/tutors/<int:user_id>/review/",
        CoordinatorTutorReviewView.as_view(),
        name="coordinator-tutor-review",
    ),
    path(
        "coordinator/offerings/<int:pk>/review/",
        CoordinatorOfferingReviewView.as_view(),
        name="coordinator-offering-review",
    ),
]
