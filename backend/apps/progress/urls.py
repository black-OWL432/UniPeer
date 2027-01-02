"""URL routes for attendance, learning progress, evaluations, and analytics."""

from django.urls import path

from apps.progress.views import (
    AnalyticsExportCsvView,
    AnalyticsOverviewView,
    ProgressSummaryView,
    SessionAttendanceView,
    SessionEvaluateView,
    SessionProgressView,
)

urlpatterns = [
    path(
        "sessions/<int:session_id>/attendance/",
        SessionAttendanceView.as_view(),
        name="session-attendance",
    ),
    path(
        "sessions/<int:session_id>/progress/",
        SessionProgressView.as_view(),
        name="session-progress",
    ),
    path(
        "sessions/<int:session_id>/evaluate/",
        SessionEvaluateView.as_view(),
        name="session-evaluate",
    ),
    path(
        "progress/summary/",
        ProgressSummaryView.as_view(),
        name="progress-summary",
    ),
    path(
        "analytics/overview/",
        AnalyticsOverviewView.as_view(),
        name="analytics-overview",
    ),
    path(
        "analytics/export.csv",
        AnalyticsExportCsvView.as_view(),
        name="analytics-export-csv",
    ),
]
