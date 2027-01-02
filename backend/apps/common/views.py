"""Common system views including the database readiness healthcheck."""

from __future__ import annotations

from django.db import DatabaseError, connection
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView


class HealthCheckResponseSerializer(serializers.Serializer):
    status = serializers.CharField()
    database = serializers.CharField()


class HealthCheckView(APIView):
    """Lightweight readiness probe checking PostgreSQL connectivity."""

    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(
        tags=["System"],
        summary="Health check",
        responses={
            200: HealthCheckResponseSerializer,
            503: OpenApiResponse(
                response=HealthCheckResponseSerializer,
                description="Database unavailable",
            ),
        },
    )
    def get(self, request):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
        except DatabaseError:
            return Response(
                {"status": "error", "database": "unavailable"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response({"status": "ok", "database": "ok"}, status=status.HTTP_200_OK)
