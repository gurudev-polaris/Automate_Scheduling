from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import models
from django.db.models import Q

from core.models import TimeStampedModel


class MentorLeave(TimeStampedModel):
    class ResolutionMode(models.TextChoices):
        PENDING = "PENDING", "Pending Resolution"
        SWAP = "SWAP", "Swapped to Secondary"
        MERGE = "MERGE", "Merged with Parallel Section"
        AUTO_MERGED = "AUTO_MERGED", "Auto-Merged Fallback"

    mentor = models.ForeignKey("academics.Mentor", on_delete=models.CASCADE, related_name="leaves")
    start_date = models.DateField(db_index=True)
    end_date = models.DateField(db_index=True)
    start_minute = models.PositiveSmallIntegerField(null=True, blank=True)
    end_minute = models.PositiveSmallIntegerField(null=True, blank=True)
    reason = models.TextField(blank=True)
    resolution_mode = models.CharField(
        max_length=20,
        choices=ResolutionMode.choices,
        default=ResolutionMode.PENDING,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_leaves",
    )

    class Meta:
        ordering = ["-start_date", "-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=Q(end_date__gte=models.F("start_date")),
                name="leave_end_gte_start_date",
            ),
            models.CheckConstraint(
                condition=(
                    (Q(start_minute__isnull=True) & Q(end_minute__isnull=True))
                    | (
                        Q(start_minute__isnull=False)
                        & Q(end_minute__isnull=False)
                        & Q(start_minute__gte=0)
                        & Q(end_minute__lte=1440)
                        & Q(end_minute__gt=models.F("start_minute"))
                    )
                ),
                name="leave_minute_window_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.mentor.full_name}: {self.start_date} to {self.end_date} [{self.resolution_mode}]"


class EventOverride(TimeStampedModel):
    class EventType(models.TextChoices):
        INDUSTRY_SESSION = "INDUSTRY_SESSION", "Industry Session"
        GUEST_LECTURE = "GUEST_LECTURE", "Guest Lecture"
        COLLEGE_EVENT = "COLLEGE_EVENT", "College Event"
        REGULAR_CLASS = "REGULAR_CLASS", "Regular Class"

    class Status(models.TextChoices):
        PREVIEW = "PREVIEW", "Preview"
        APPLIED = "APPLIED", "Applied"
        CANCELLED = "CANCELLED", "Cancelled"

    semester = models.ForeignKey("academics.Semester", on_delete=models.CASCADE, related_name="event_overrides")
    title = models.CharField(max_length=160)
    event_type = models.CharField(
        max_length=25,
        choices=EventType.choices,
        default=EventType.INDUSTRY_SESSION,
    )
    date = models.DateField(db_index=True)
    end_date = models.DateField(null=True, blank=True)
    start_minute = models.PositiveSmallIntegerField()
    end_minute = models.PositiveSmallIntegerField()
    affected_sections = models.ManyToManyField("academics.Section", related_name="event_overrides")
    speaker_name = models.CharField(max_length=120, blank=True)
    speaker_mentor = models.ForeignKey(
        "academics.Mentor",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="event_sessions",
    )
    room = models.ForeignKey(
        "academics.Room",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="event_overrides",
    )
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.APPLIED)
    is_same_day_auto = models.BooleanField(default=True)
    impact_summary = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_events",
    )

    class Meta:
        ordering = ["-date", "start_minute"]
        constraints = [
            models.CheckConstraint(
                condition=Q(start_minute__gte=0) & Q(end_minute__lte=1440) & Q(end_minute__gt=models.F("start_minute")),
                name="event_valid_minute_bounds",
            ),
            models.CheckConstraint(
                condition=Q(end_date__isnull=True) | Q(end_date__gte=models.F("date")),
                name="event_end_date_gte_date",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.date} - {self.title} [{self.status}]"


class CoPrimaryWeeklyPlan(TimeStampedModel):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        CONFIRMED = "CONFIRMED", "Confirmed"
        LOCKED = "LOCKED", "Locked"

    faculty_mapping = models.ForeignKey(
        "scheduling.FacultyMapping",
        on_delete=models.CASCADE,
        related_name="weekly_plans",
    )
    week_start_date = models.DateField(db_index=True)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.DRAFT)
    notes = models.TextField(blank=True)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="confirmed_coprimary_plans",
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-week_start_date"]
        constraints = [
            models.UniqueConstraint(
                fields=["faculty_mapping", "week_start_date"],
                name="uniq_coprimary_plan_mapping_week",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.faculty_mapping} wk {self.week_start_date} [{self.status}]"


class PendingReprojection(models.Model):
    class TriggerType(models.TextChoices):
        HOLIDAY = "HOLIDAY", "Holiday Added"
        EXTENDED_LEAVE = "EXTENDED_LEAVE", "Extended Leave"
        MULTI_DAY_EVENT = "MULTI_DAY_EVENT", "Multi-day Event"
        BULK_EDIT = "BULK_EDIT", "Bulk Edit"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending Confirmation"
        COMMITTED = "COMMITTED", "Committed"
        EXPIRED = "EXPIRED", "Expired"
        STALE = "STALE", "Stale (Version Conflict)"

    semester = models.ForeignKey("academics.Semester", on_delete=models.CASCADE, related_name="pending_reprojections")
    trigger_type = models.CharField(max_length=25, choices=TriggerType.choices)
    base_semester_version = models.PositiveIntegerField()
    change_spec = models.JSONField(default=dict)
    diff_preview = models.JSONField(default=dict)
    overflow_count = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.PENDING)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pending_reprojections",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    expires_at = models.DateTimeField()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.semester.label} {self.trigger_type} v{self.base_semester_version} [{self.status}]"


class AuditLogQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise PermissionDenied("AuditLog records are immutable and cannot be updated.")

    def delete(self, allow_purge: bool = False):
        if not allow_purge:
            raise PermissionDenied("AuditLog records cannot be deleted directly; use purge_old_history.")
        return super().delete()


class AuditLog(models.Model):
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    actor_label = models.CharField(max_length=150, blank=True)
    role = models.CharField(max_length=25, blank=True)
    action = models.CharField(max_length=60, db_index=True)
    entity_type = models.CharField(max_length=60, db_index=True)
    entity_id = models.CharField(max_length=120, blank=True)
    old_value = models.JSONField(default=dict, blank=True)
    new_value = models.JSONField(default=dict, blank=True)
    reason = models.TextField(blank=True)
    ip_address = models.CharField(max_length=64, blank=True)

    objects = AuditLogQuerySet.as_manager()

    class Meta:
        ordering = ["-timestamp"]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise PermissionDenied("AuditLog records are immutable and cannot be modified.")
        super().save(*args, **kwargs)

    def delete(self, *args, allow_purge: bool = False, **kwargs):
        if not allow_purge:
            raise PermissionDenied("AuditLog records cannot be deleted directly; use purge_old_history.")
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"[{self.timestamp:%Y-%m-%d %H:%M}] {self.actor_label or 'system'} {self.action} {self.entity_type}"


class DeliveryLog(models.Model):
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    schedule_slot = models.ForeignKey(
        "scheduling.ScheduleSlot",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="delivery_logs",
    )
    section_code = models.CharField(max_length=30)
    subject_code = models.CharField(max_length=30)
    assigned_mentor_id = models.PositiveBigIntegerField(null=True, blank=True)
    mentor_type = models.CharField(max_length=15, blank=True)
    weight_delivered = models.DecimalField(max_digits=4, decimal_places=2)
    marked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="delivery_logs",
    )

    class Meta:
        ordering = ["-timestamp"]

    def __str__(self) -> str:
        return f"{self.section_code} {self.subject_code} +{self.weight_delivered}"


class WebhookEndpoint(TimeStampedModel):
    name = models.CharField(max_length=100)
    target_url = models.URLField(max_length=500)
    secret = models.CharField(max_length=128)
    event_types = models.JSONField(default=list)
    is_active = models.BooleanField(default=True)

    def __str__(self) -> str:
        return f"{self.name} ({self.target_url})"


class WebhookDelivery(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"

    endpoint = models.ForeignKey(WebhookEndpoint, on_delete=models.CASCADE, related_name="deliveries")
    event_type = models.CharField(max_length=50, db_index=True)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
