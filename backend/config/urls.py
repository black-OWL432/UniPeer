"""URL configuration for UniPeer backend API."""

from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from apps.common.permissions import IsDebugOrAuthenticated
from apps.common.views import HealthCheckView

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/health/", HealthCheckView.as_view(), name="health-check"),
    path(
        "api/schema/",
        SpectacularAPIView.as_view(permission_classes=[IsDebugOrAuthenticated]),
        name="schema",
    ),
    path(
        "api/docs/",
        SpectacularSwaggerView.as_view(
            url_name="schema",
            permission_classes=[IsDebugOrAuthenticated],
        ),
        name="swagger-ui",
    ),
    path("api/", include("apps.accounts.urls")),
    path("api/", include("apps.catalog.urls")),
    path("api/", include("apps.scheduling.urls")),
    path("api/", include("apps.diagnostics.urls")),
    path("api/", include("apps.progress.urls")),
]
