from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from core.models import TimeStampedModel
from core.time_utils import minutes_to_time, time_to_minutes


class SemesterSubject(TimeStampedModel):
    semester = models.ForeignKey("academics.Semester", on_delete=models.CASCADE, related_name="semester_subjects")
    subject = models.ForeignKey("curriculum.Subject", on_delete=models.PROTECT, related_name="semester_offerings")
    is_synchronized = models.BooleanField(default=False)
    sync_group_key = models.CharField(max_length=50, blank=True)
    weekly_slot_quota = models.PositiveSmallIntegerField(default=3)
    preferred_block_size = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("1.00"))
    allow_split_across_days = models.BooleanField(default=True)

    class Meta:
        ordering = ["semester", "subject__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["semester", "subject"],
                name="uniq_semester_subject",
            ),
            models.CheckConstraint(
                condition=Q(weekly_slot_quota__gte=1),
                name="semsubj_weekly_quota_gte_1",
            ),
            models.CheckConstraint(
                condition=Q(preferred_block_size__gt=0),
                name="semsubj_block_size_gt_zero",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.is_synchronized and not self.sync_group_key:
            self.sync_group_key = self.subject.code
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        sync = " [SYNC]" if self.is_synchronized else ""
        return f"{self.semester.label} - {self.subject.code}{sync} ({self.weekly_slot_quota}/wk)"


class FacultyMapping(TimeStampedModel):
    class MappingMode(models.TextChoices):
        SINGLE_PRIMARY = "SINGLE_PRIMARY", "Single Primary"
        CO_PRIMARY = "CO_PRIMARY", "Co-Primary (Internal + External)"

    section = models.ForeignKey("academics.Section", on_delete=models.CASCADE, related_name="faculty_mappings")
    subject = models.ForeignKey("curriculum.Subject", on_delete=models.PROTECT, related_name="faculty_mappings")
    mapping_mode = models.CharField(
        max_length=20,
        choices=MappingMode.choices,
        default=MappingMode.SINGLE_PRIMARY,
    )
    primary_mentor = models.ForeignKey(
        "academics.Mentor",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="primary_mappings",
    )
    co_primary_internal = models.ForeignKey(
        "academics.Mentor",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="co_primary_internal_mappings",
    )
    co_primary_external = models.ForeignKey(
        "academics.Mentor",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="co_primary_external_mappings",
    )
    allow_secondary = models.BooleanField(default=True)
    primary_mentors = models.ManyToManyField(
        "academics.Mentor",
        through="FacultyMappingPrimary",
        related_name="extra_primary_mappings",
        blank=True,
    )
    secondary_mentors = models.ManyToManyField(
        "academics.Mentor",
        through="FacultyMappingSecondary",
        related_name="secondary_mappings",
        blank=True,
    )

    class Meta:
        ordering = ["section", "subject__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["section", "subject"],
                name="uniq_faculty_mapping_section_subject",
            ),
            models.CheckConstraint(
                condition=(
                    (
                        Q(mapping_mode="SINGLE_PRIMARY")
                        & Q(primary_mentor__isnull=False)
                        & Q(co_primary_internal__isnull=True)
                        & Q(co_primary_external__isnull=True)
                    )
                    | (
                        Q(mapping_mode="CO_PRIMARY")
                        & Q(primary_mentor__isnull=True)
                        & Q(co_primary_internal__isnull=False)
                        & Q(co_primary_external__isnull=False)
                        & ~Q(co_primary_internal=models.F("co_primary_external"))
                    )
                ),
                name="faculty_mapping_mode_fields_valid",
            ),
        ]

    def clean(self):
        super().clean()
        if self.mapping_mode == self.MappingMode.SINGLE_PRIMARY:
            if not self.primary_mentor_id:
                raise ValidationError({"primary_mentor": "SINGLE_PRIMARY requires a primary_mentor."})
            if self.co_primary_internal_id or self.co_primary_external_id:
                raise ValidationError("SINGLE_PRIMARY must not set co-primary mentors.")
        elif self.mapping_mode == self.MappingMode.CO_PRIMARY:
            if self.primary_mentor_id:
                raise ValidationError({"primary_mentor": "CO_PRIMARY must not set primary_mentor."})
            if not self.co_primary_internal_id or not self.co_primary_external_id:
                raise ValidationError("CO_PRIMARY requires both internal and external mentors.")
            if self.co_primary_internal_id == self.co_primary_external_id:
                raise ValidationError("Co-primary internal and external mentors must be distinct.")
            if self.co_primary_internal.mentor_type != "INTERNAL":
                raise ValidationError({"co_primary_internal": "Must be a mentor with mentor_type=INTERNAL."})
            if self.co_primary_external.mentor_type != "EXTERNAL":
                raise ValidationError({"co_primary_external": "Must be a mentor with mentor_type=EXTERNAL."})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.section} / {self.subject.code} [{self.mapping_mode}]"


class FacultyMappingPrimary(models.Model):
    faculty_mapping = models.ForeignKey(
        FacultyMapping,
        on_delete=models.CASCADE,
        related_name="primary_links",
    )
    mentor = models.ForeignKey("academics.Mentor", on_delete=models.PROTECT)
    priority_order = models.PositiveSmallIntegerField(default=1)

    class Meta:
        ordering = ["faculty_mapping", "priority_order", "mentor__full_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["faculty_mapping", "mentor"],
                name="uniq_faculty_mapping_primary",
            ),
            models.CheckConstraint(
                condition=Q(priority_order__gte=1),
                name="primary_priority_gte_1",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.faculty_mapping} -> {self.mentor.full_name} (Primary #{self.priority_order})"


class FacultyMappingSecondary(models.Model):
    faculty_mapping = models.ForeignKey(
        FacultyMapping,
        on_delete=models.CASCADE,
        related_name="secondary_links",
    )
    mentor = models.ForeignKey("academics.Mentor", on_delete=models.PROTECT)
    priority_order = models.PositiveSmallIntegerField(default=1)

    class Meta:
        ordering = ["faculty_mapping", "priority_order", "mentor__full_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["faculty_mapping", "mentor"],
                name="uniq_faculty_mapping_secondary",
            ),
            models.CheckConstraint(
                condition=Q(priority_order__gte=1),
                name="secondary_priority_gte_1",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.faculty_mapping} -> {self.mentor.full_name} (P{self.priority_order})"


class ScheduleSlot(TimeStampedModel):
    class Status(models.TextChoices):
        PLANNED = "PLANNED", "Planned"
        PENDING_SPLIT = "PENDING_SPLIT", "Pending Co-Primary Split"
        DELIVERED = "DELIVERED", "Delivered"
        MERGED = "MERGED", "Merged into Parallel Section"
        CANCELLED_BY_EVENT = "CANCELLED_BY_EVENT", "Cancelled by Event"
        EVENT = "EVENT", "Event / Industry Session"
        FREE = "FREE", "Free Slot"

    class AssignmentRole(models.TextChoices):
        NONE = "", "Unassigned"
        PRIMARY = "PRIMARY", "Primary"
        INTERNAL = "INTERNAL", "Co-Primary Internal"
        EXTERNAL = "EXTERNAL", "Co-Primary External"
        SECONDARY = "SECONDARY", "Secondary Substitute"
        MERGED_HOST = "MERGED_HOST", "Merged Host"
        EVENT_SPEAKER = "EVENT_SPEAKER", "Event Speaker"

    date = models.DateField(db_index=True)
    bell_slot = models.ForeignKey("academics.BellSlot", on_delete=models.PROTECT, related_name="schedule_slots")
    slot_index = models.PositiveSmallIntegerField()
    start_time = models.TimeField()
    end_time = models.TimeField()
    start_minute = models.PositiveSmallIntegerField()
    end_minute = models.PositiveSmallIntegerField()
    duration_weight = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("1.00"))

    semester = models.ForeignKey("academics.Semester", on_delete=models.CASCADE, related_name="schedule_slots")
    section = models.ForeignKey("academics.Section", on_delete=models.CASCADE, related_name="schedule_slots")
    subject = models.ForeignKey(
        "curriculum.Subject",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="schedule_slots",
    )
    faculty_mapping = models.ForeignKey(
        FacultyMapping,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="schedule_slots",
    )
    assigned_mentor = models.ForeignKey(
        "academics.Mentor",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="schedule_slots",
    )
    mentor_assignment_role = models.CharField(
        max_length=20,
        choices=AssignmentRole.choices,
        default=AssignmentRole.NONE,
        blank=True,
    )
    room = models.ForeignKey(
        "academics.Room",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="schedule_slots",
    )

    status = models.CharField(max_length=25, choices=Status.choices, default=Status.PLANNED)
    merged_into_slot = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="merged_guest_slots",
    )
    event_override = models.ForeignKey(
        "operations.EventOverride",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="event_slots",
    )
    cancelled_by_event = models.ForeignKey(
        "operations.EventOverride",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cancelled_slots",
    )
    sync_batch_id = models.UUIDField(null=True, blank=True, db_index=True)
    is_baseline_locked = models.BooleanField(default=False)
    notes = models.TextField(blank=True)

    delivered_at = models.DateTimeField(null=True, blank=True)
    delivered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="delivered_slots",
    )
    version = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["date", "start_minute", "section__code"]
        constraints = [
            # Exact-window partial unique constraints (partial overlaps are enforced by SQLite triggers).
            models.UniqueConstraint(
                fields=["assigned_mentor", "date", "start_minute", "end_minute"],
                condition=(
                    Q(assigned_mentor__isnull=False)
                    & Q(merged_into_slot__isnull=True)
                    & Q(status__in=["PLANNED", "DELIVERED", "EVENT"])
                ),
                name="uniq_mentor_exact_active",
            ),
            models.UniqueConstraint(
                fields=["room", "date", "start_minute", "end_minute"],
                condition=(
                    Q(room__isnull=False)
                    & Q(merged_into_slot__isnull=True)
                    & Q(status__in=["PLANNED", "DELIVERED", "EVENT"])
                ),
                name="uniq_room_exact_active",
            ),
            models.UniqueConstraint(
                fields=["section", "date", "start_minute", "end_minute"],
                condition=~Q(status="CANCELLED_BY_EVENT"),
                name="uniq_section_exact_active",
            ),
            models.CheckConstraint(
                condition=Q(start_minute__gte=0) & Q(end_minute__lte=1440) & Q(end_minute__gt=models.F("start_minute")),
                name="schedslot_valid_minute_bounds",
            ),
            models.CheckConstraint(
                condition=Q(duration_weight__gt=0),
                name="schedslot_duration_weight_gt_zero",
            ),
            models.CheckConstraint(
                condition=(
                    (Q(status="MERGED") & Q(merged_into_slot__isnull=False))
                    | (~Q(status="MERGED") & Q(merged_into_slot__isnull=True))
                ),
                name="schedslot_merged_fk_consistency",
            ),
            models.CheckConstraint(
                condition=~Q(status="EVENT") | Q(event_override__isnull=False),
                name="schedslot_event_requires_override",
            ),
            models.CheckConstraint(
                condition=~Q(status="CANCELLED_BY_EVENT") | Q(cancelled_by_event__isnull=False),
                name="schedslot_cancelled_requires_override",
            ),
            models.CheckConstraint(
                condition=~Q(status="PENDING_SPLIT") | Q(assigned_mentor__isnull=True),
                name="schedslot_pending_split_unassigned",
            ),
        ]
        indexes = [
            models.Index(fields=["section", "date", "start_minute"], name="idx_slot_sec_date_start"),
            models.Index(fields=["assigned_mentor", "date", "start_minute"], name="idx_slot_mentor_date_start"),
            models.Index(fields=["semester", "subject", "date", "slot_index"], name="idx_slot_sem_subj_date_idx"),
            models.Index(fields=["status", "date"], name="idx_slot_status_date"),
        ]

    def _sync_from_bell_if_missing(self):
        if self.bell_slot_id:
            if self.slot_index is None:
                self.slot_index = self.bell_slot.slot_index
            if self.start_time is None:
                self.start_time = self.bell_slot.start_time
            if self.end_time is None:
                self.end_time = self.bell_slot.end_time
            if self.start_minute is None:
                self.start_minute = self.bell_slot.start_minute
            if self.end_minute is None:
                self.end_minute = self.bell_slot.end_minute
            if self.duration_weight is None:
                self.duration_weight = self.bell_slot.slot_weight
        if self.start_time is not None and self.start_minute is None:
            self.start_minute = time_to_minutes(self.start_time)
        elif self.start_minute is not None and self.start_time is None:
            self.start_time = minutes_to_time(self.start_minute)
        if self.end_time is not None and self.end_minute is None:
            self.end_minute = time_to_minutes(self.end_time)
        elif self.end_minute is not None and self.end_time is None:
            self.end_time = minutes_to_time(self.end_minute)

    def save(self, *args, **kwargs):
        self._sync_from_bell_if_missing()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        subj = self.subject.code if self.subject_id else "EVENT"
        return f"{self.date} S{self.slot_index} {self.section.code} {subj} [{self.status}]"


class SlotTopicAllocation(models.Model):
    schedule_slot = models.ForeignKey(
        ScheduleSlot,
        on_delete=models.CASCADE,
        related_name="allocations",
    )
    syllabus_node = models.ForeignKey(
        "curriculum.SyllabusNode",
        on_delete=models.PROTECT,
        related_name="slot_allocations",
    )
    allocated_weight = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("1.00"))
    sequence_in_slot = models.PositiveSmallIntegerField(default=1)
    part_index = models.PositiveSmallIntegerField(default=1)
    part_total = models.PositiveSmallIntegerField(default=1)
    is_delivered = models.BooleanField(default=False)

    class Meta:
        ordering = ["schedule_slot", "sequence_in_slot"]
        constraints = [
            models.UniqueConstraint(
                fields=["schedule_slot", "syllabus_node"],
                name="uniq_slot_topic_node",
            ),
            models.UniqueConstraint(
                fields=["schedule_slot", "sequence_in_slot"],
                name="uniq_slot_topic_sequence",
            ),
            models.CheckConstraint(
                condition=Q(allocated_weight__gt=0),
                name="slot_alloc_weight_gt_zero",
            ),
            models.CheckConstraint(
                condition=Q(part_index__gte=1) & Q(part_total__gte=models.F("part_index")),
                name="slot_alloc_part_bounds_valid",
            ),
        ]

    def __str__(self) -> str:
        part = f" ({self.part_index}/{self.part_total})" if self.part_total > 1 else ""
        return f"{self.syllabus_node.code}{part}: {self.allocated_weight}"


class ScheduleSnapshot(models.Model):
    class SnapshotType(models.TextChoices):
        BASELINE = "BASELINE", "Baseline Generation"
        PRE_EVENT = "PRE_EVENT", "Pre-Event Backup"
        PRE_BULK_REPROJECT = "PRE_BULK_REPROJECT", "Pre-Bulk Re-projection"
        DAILY = "DAILY", "Daily Snapshot"

    semester = models.ForeignKey("academics.Semester", on_delete=models.CASCADE, related_name="snapshots")
    snapshot_type = models.CharField(max_length=25, choices=SnapshotType.choices)
    version = models.PositiveIntegerField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="schedule_snapshots",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    payload = models.JSONField(default=dict)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.semester.label} v{self.version} [{self.snapshot_type}]"
