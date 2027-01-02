"""Declarative django-filter FilterSets for System Admin directory and audit log endpoints."""

from __future__ import annotations

from datetime import datetime, time, timedelta

import django_filters
from django import forms
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework.exceptions import ValidationError as DRFValidationError

from apps.accounts.models import AuditLog, User


def _parse_date_bound(raw: str, *, is_end: bool) -> tuple[datetime, datetime, bool]:
    """Parse a YYYY-MM-DD date or ISO-8601 datetime into (sql_bound, compare_dt, is_exclusive)."""
    parsed_date = parse_date(raw)
    if parsed_date is not None:
        if is_end:
            exclusive_upper = timezone.make_aware(
                datetime.combine(parsed_date + timedelta(days=1), time.min)
            )
            inclusive_end = timezone.make_aware(datetime.combine(parsed_date, time.max))
            return exclusive_upper, inclusive_end, True
        inclusive_start = timezone.make_aware(datetime.combine(parsed_date, time.min))
        return inclusive_start, inclusive_start, False

    parsed_dt = parse_datetime(raw)
    if parsed_dt is not None:
        if timezone.is_naive(parsed_dt):
            parsed_dt = timezone.make_aware(parsed_dt)
        return parsed_dt, parsed_dt, False

    raise ValueError("Invalid date or datetime format.")


class AdminUserFilter(django_filters.FilterSet):
    """Filter System Admin user directory by role, tutor lifecycle status, and active state."""

    base_role = django_filters.ChoiceFilter(choices=User.BaseRole.choices)
    tutor_status = django_filters.ChoiceFilter(choices=User.TutorStatus.choices)
    is_active = django_filters.BooleanFilter()

    class Meta:
        model = User
        fields = ["base_role", "tutor_status", "is_active"]


class IntegerFilter(django_filters.NumberFilter):
    """Integer-typed filter so invalid decimals return 400 and OpenAPI documents integer."""

    field_class = forms.IntegerField


class AuditLogFilter(django_filters.FilterSet):
    """Filter append-only audit logs by action, entity, actor, and inclusive date range."""

    action = django_filters.CharFilter(
        method="filter_action",
        help_text="Filter by audit action code (case-insensitive).",
    )
    entity_name = django_filters.CharFilter(
        method="filter_entity_name",
        help_text="Filter by target entity name (case-insensitive).",
    )
    user_id = IntegerFilter(
        field_name="user_id",
        help_text="Filter by acting user ID.",
    )
    date_from = django_filters.CharFilter(
        method="filter_noop",
        help_text="Inclusive start date (YYYY-MM-DD or ISO-8601 datetime).",
    )
    date_to = django_filters.CharFilter(
        method="filter_noop",
        help_text="Inclusive end date (YYYY-MM-DD or ISO-8601 datetime).",
    )

    class Meta:
        model = AuditLog
        fields = ["action", "entity_name", "user_id", "date_from", "date_to"]

    def filter_action(self, queryset, name, value):
        cleaned = value.strip().upper()
        if not cleaned:
            return queryset
        return queryset.filter(action=cleaned)

    def filter_entity_name(self, queryset, name, value):
        cleaned = value.strip()
        if not cleaned:
            return queryset
        return queryset.filter(entity_name__iexact=cleaned)

    def filter_noop(self, queryset, name, value):
        return queryset

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)

        raw_from = (self.data.get("date_from") or "").strip()
        raw_to = (self.data.get("date_to") or "").strip()

        from_bound: datetime | None = None
        from_cmp: datetime | None = None
        to_bound: datetime | None = None
        to_cmp: datetime | None = None
        to_exclusive = False
        errors: dict[str, list[str]] = {}

        if raw_from:
            try:
                from_bound, from_cmp, _ = _parse_date_bound(raw_from, is_end=False)
            except ValueError:
                errors["date_from"] = ["Enter a valid date (YYYY-MM-DD) or ISO-8601 datetime."]

        if raw_to:
            try:
                to_bound, to_cmp, to_exclusive = _parse_date_bound(raw_to, is_end=True)
            except ValueError:
                errors["date_to"] = ["Enter a valid date (YYYY-MM-DD) or ISO-8601 datetime."]

        if errors:
            raise DRFValidationError(errors)

        if from_cmp is not None and to_cmp is not None and from_cmp > to_cmp:
            raise DRFValidationError(
                {"date_from": ["date_from must be less than or equal to date_to."]}
            )

        if from_bound is not None:
            queryset = queryset.filter(created_at__gte=from_bound)
        if to_bound is not None:
            if to_exclusive:
                queryset = queryset.filter(created_at__lt=to_bound)
            else:
                queryset = queryset.filter(created_at__lte=to_bound)

        return queryset
