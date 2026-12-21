from django.contrib import admin

from .models import (
    AuditLog,
    CoPrimaryWeeklyPlan,
    DeliveryLog,
    EventOverride,
    MentorLeave,
    PendingReprojection,
    WebhookDelivery,
    WebhookEndpoint,
)


@admin.register(MentorLeave)
class MentorLeaveAdmin(admin.ModelAdmin):
    list_display = ("mentor", "start_date", "end_date", "resolution_mode", "created_by")
    list_filter = ("resolution_mode",)


@admin.register(EventOverride)
class EventOverrideAdmin(admin.ModelAdmin):
    list_display = ("title", "event_type", "semester", "date", "start_minute", "end_minute", "status")
    list_filter = ("event_type", "status", "semester")


@admin.register(CoPrimaryWeeklyPlan)
class CoPrimaryWeeklyPlanAdmin(admin.ModelAdmin):
    list_display = ("faculty_mapping", "week_start_date", "status", "confirmed_by", "confirmed_at")
    list_filter = ("status",)


@admin.register(PendingReprojection)
class PendingReprojectionAdmin(admin.ModelAdmin):
    list_display = ("semester", "trigger_type", "base_semester_version", "overflow_count", "status", "expires_at")
    list_filter = ("trigger_type", "status")


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("timestamp", "actor_label", "role", "action", "entity_type", "entity_id")
    list_filter = ("action", "entity_type", "role")
    search_fields = ("actor_label", "entity_id", "reason")
    readonly_fields = [f.name for f in AuditLog._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DeliveryLog)
class DeliveryLogAdmin(admin.ModelAdmin):
    list_display = ("timestamp", "section_code", "subject_code", "mentor_type", "weight_delivered", "marked_by")
    list_filter = ("mentor_type", "subject_code")


@admin.register(WebhookEndpoint)
class WebhookEndpointAdmin(admin.ModelAdmin):
    list_display = ("name", "target_url", "is_active")
    list_filter = ("is_active",)


@admin.register(WebhookDelivery)
class WebhookDeliveryAdmin(admin.ModelAdmin):
    list_display = ("endpoint", "event_type", "status", "attempts", "created_at")
    list_filter = ("status", "event_type")
