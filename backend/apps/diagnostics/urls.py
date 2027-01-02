"""Diagnostics and tutor recommendation URL patterns."""

from django.urls import include, path
from rest_framework.routers import SimpleRouter

from apps.diagnostics.views import (
    CoordinatorQuizViewSet,
    QuizAttemptViewSet,
    StudentQuizViewSet,
    TutorRecommendationsView,
    WeakTopicsView,
)

router = SimpleRouter()
router.register(r"coordinator/quizzes", CoordinatorQuizViewSet, basename="coordinator-quiz")
router.register(r"diagnostics/quizzes", StudentQuizViewSet, basename="diagnostic-quiz")
router.register(r"diagnostics/attempts", QuizAttemptViewSet, basename="diagnostic-attempt")

urlpatterns = [
    path("", include(router.urls)),
    path(
        "diagnostics/weak-topics/",
        WeakTopicsView.as_view(),
        name="diagnostic-weak-topics",
    ),
    path(
        "tutors/recommendations/",
        TutorRecommendationsView.as_view(),
        name="tutor-recommendations",
    ),
]
