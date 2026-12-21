from django.urls import path

from .views import (
    ConfirmCoPrimaryView,
    ConfirmReprojectionView,
    CoPrimaryWeekView,
    DashboardView,
    DeliverSlotView,
    EditSlotView,
    ExportView,
    InsertEventView,
    PreviewReprojectionView,
    ResolveLeaveView,
    SlotPanelView,
    WeekCalendarView,
    WeekGridPartialView,
)

app_name = "scheduling"

urlpatterns = [
    path("", WeekCalendarView.as_view(), name="calendar"),
    path("grid/", WeekGridPartialView.as_view(), name="grid"),
    path("slots/<int:pk>/", SlotPanelView.as_view(), name="slot-panel"),
    path("slots/<int:pk>/resolve-leave/", ResolveLeaveView.as_view(), name="resolve-leave"),
    path("slots/<int:pk>/edit/", EditSlotView.as_view(), name="edit-slot"),
    path("slots/<int:pk>/deliver/", DeliverSlotView.as_view(), name="deliver-slot"),
    path("events/", InsertEventView.as_view(), name="insert-event"),
    path("reproject/preview/", PreviewReprojectionView.as_view(), name="reproject-preview"),
    path("reproject/<int:pk>/confirm/", ConfirmReprojectionView.as_view(), name="reproject-confirm"),
    path("dashboard/", DashboardView.as_view(), name="dashboard"),
    path("coprimary/", CoPrimaryWeekView.as_view(), name="coprimary-list"),
    path("coprimary/<int:mapping_id>/", CoPrimaryWeekView.as_view(), name="coprimary"),
    path("coprimary/<int:mapping_id>/confirm/", ConfirmCoPrimaryView.as_view(), name="coprimary-confirm"),
    path("export/<slug:kind>.<slug:fmt>", ExportView.as_view(), name="export"),
]
