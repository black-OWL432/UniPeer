"""Query filter serializers and timezone-aware date range helpers for progress & analytics."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from django.utils import timezone
from rest_framework import serializers


def resolve_date_bounds(
    date_from: date | None,
    date_to: date | None,
) -> tuple[datetime | None, datetime | None]:
    """Convert inclusive local dates into half-open [start_dt, end_dt_exclusive) aware datetimes."""
    tz = timezone.get_current_timezone()
    start_dt = (
        datetime.combine(date_from, time.min, tzinfo=tz) if date_from is not None else None
    )
    end_dt_exclusive = (
        datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=tz)
        if date_to is not None
        else None
    )
    return start_dt, end_dt_exclusive


class DateRangeQuerySerializer(serializers.Serializer):
    """Base query serializer enforcing valid inclusive date_from <= date_to windows."""

    date_from = serializers.DateField(required=False, allow_null=True)
    date_to = serializers.DateField(required=False, allow_null=True)

    def validate(self, attrs: dict) -> dict:
        date_from = attrs.get("date_from")
        date_to = attrs.get("date_to")
        if date_from is not None and date_to is not None and date_from > date_to:
            raise serializers.ValidationError(
                {"date_to": ["date_to must be on or after date_from."]}
            )
        return attrs


class ProgressSummaryQuerySerializer(DateRangeQuerySerializer):
    """Query parameters for GET /api/progress/summary/."""

    student_id = serializers.IntegerField(required=False, min_value=1)
    subject_id = serializers.IntegerField(required=False, min_value=1)


class AnalyticsQuerySerializer(DateRangeQuerySerializer):
    """Shared query parameters for GET /api/analytics/overview/ and export.csv."""

    department = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        trim_whitespace=True,
    )
    subject_id = serializers.IntegerField(required=False, min_value=1)

    def validate_department(self, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

