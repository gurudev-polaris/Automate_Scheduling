from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework.routers import DefaultRouter

from .views import (
    CoPrimaryConfirmAPIView,
    EventOverrideViewSet,
    ProgressReportAPIView,
    ReprojectionConfirmAPIView,
    ReprojectionPreviewAPIView,
    ScheduleSlotViewSet,
    SemesterViewSet,
    WebhookEndpointViewSet,
)

app_name = "api"

router = DefaultRouter()
router.register("semesters", SemesterViewSet, basename="semester")
router.register("slots", ScheduleSlotViewSet, basename="slot")
router.register("events", EventOverrideViewSet, basename="event")
router.register("webhooks", WebhookEndpointViewSet, basename="webhook")

urlpatterns = [
    path("schema/", SpectacularAPIView.as_view(), name="schema"),
    path("docs/", SpectacularSwaggerView.as_view(url_name="api:schema"), name="swagger-ui"),
    path("reprojections/preview/", ReprojectionPreviewAPIView.as_view(), name="reprojection-preview"),
    path("reprojections/<int:pk>/confirm/", ReprojectionConfirmAPIView.as_view(), name="reprojection-confirm"),
    path("coprimary/<int:mapping_id>/confirm/", CoPrimaryConfirmAPIView.as_view(), name="coprimary-confirm"),
    path("progress/<int:semester_id>/", ProgressReportAPIView.as_view(), name="progress"),
    path("", include(router.urls)),
]
