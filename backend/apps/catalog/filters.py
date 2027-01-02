"""Declarative django-filter FilterSets for catalog and tutor onboarding endpoints."""

from __future__ import annotations

import django_filters
from django.db.models import Exists, OuterRef

from apps.accounts.models import User
from apps.catalog.models import Subject, Topic, TutorSubjectOffering


class SubjectFilter(django_filters.FilterSet):
    """Filter academic subjects by department and active status."""

    department = django_filters.CharFilter(field_name="department", lookup_expr="iexact")
    is_active = django_filters.BooleanFilter(field_name="is_active")

    class Meta:
        model = Subject
        fields = ["department", "is_active"]


class TopicFilter(django_filters.FilterSet):
    """Filter subject topics by difficulty level."""

    difficulty = django_filters.ChoiceFilter(
        field_name="difficulty",
        choices=Topic.Difficulty.choices,
    )

    class Meta:
        model = Topic
        fields = ["difficulty"]


class TutorOfferingFilter(django_filters.FilterSet):
    """Filter a tutor's subject offerings by approval status or subject."""

    approval_status = django_filters.ChoiceFilter(
        field_name="approval_status",
        choices=TutorSubjectOffering.ApprovalStatus.choices,
    )
    subject_id = django_filters.NumberFilter(field_name="subject_id")

    class Meta:
        model = TutorSubjectOffering
        fields = ["approval_status", "subject_id"]


class CoordinatorTutorFilter(django_filters.FilterSet):
    """Filter tutor applicants and approved/suspended tutors for coordinators."""

    tutor_status = django_filters.ChoiceFilter(
        field_name="tutor_status",
        choices=User.TutorStatus.choices,
    )
    subject_id = django_filters.NumberFilter(method="filter_subject_id")
    department = django_filters.CharFilter(method="filter_department")

    class Meta:
        model = User
        fields = ["tutor_status", "subject_id", "department"]

    def filter_subject_id(self, queryset, name, value):
        if value is None:
            return queryset
        return queryset.filter(
            Exists(
                TutorSubjectOffering.objects.filter(
                    tutor_id=OuterRef("pk"),
                    subject_id=value,
                )
            )
        )

    def filter_department(self, queryset, name, value):
        cleaned = (value or "").strip()
        if not cleaned:
            return queryset
        return queryset.filter(
            Exists(
                TutorSubjectOffering.objects.filter(
                    tutor_id=OuterRef("pk"),
                    subject__department__iexact=cleaned,
                )
            )
        )
