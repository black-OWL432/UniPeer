"""Declarative django-filter FilterSets for tutoring requests and sessions."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import django_filters

from apps.scheduling.models import TutoringRequest, TutoringSession
from apps.scheduling.selectors import KL_TZ


class TutoringRequestFilter(django_filters.FilterSet):
    """Filter tutoring requests by status and subject_id."""

    status = django_filters.ChoiceFilter(choices=TutoringRequest.Status.choices)
    subject_id = django_filters.NumberFilter(field_name="subject_id")

    class Meta:
        model = TutoringRequest
        fields = ["status", "subject_id"]


class TutoringSessionFilter(django_filters.FilterSet):
    """Filter tutoring sessions by status, subject_id, and KL date range."""

    status = django_filters.ChoiceFilter(choices=TutoringSession.Status.choices)
    subject_id = django_filters.NumberFilter(field_name="request__subject_id")
    date_from = django_filters.DateFilter(method="filter_date_from")
    date_to = django_filters.DateFilter(method="filter_date_to")

    class Meta:
        model = TutoringSession
        fields = ["status", "subject_id", "date_from", "date_to"]

    def filter_date_from(self, queryset, name: str, value: date):
        start_dt = datetime.combine(value, time.min, tzinfo=KL_TZ)
        return queryset.filter(start_at__gte=start_dt)

    def filter_date_to(self, queryset, name: str, value: date):
        end_exclusive = datetime.combine(value + timedelta(days=1), time.min, tzinfo=KL_TZ)
        return queryset.filter(start_at__lt=end_exclusive)
