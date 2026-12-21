from django.contrib import admin

from .models import (
    FacultyMapping,
    FacultyMappingSecondary,
    ScheduleSlot,
    ScheduleSnapshot,
    SemesterSubject,
    SlotTopicAllocation,
)


class FacultyMappingSecondaryInline(admin.TabularInline):
    model = FacultyMappingSecondary
    extra = 0


class SlotTopicAllocationInline(admin.TabularInline):
    model = SlotTopicAllocation
    extra = 0


@admin.register(SemesterSubject)
class SemesterSubjectAdmin(admin.ModelAdmin):
    list_display = ("semester", "subject", "is_synchronized", "weekly_slot_quota", "preferred_block_size")
    list_filter = ("semester", "is_synchronized")


@admin.register(FacultyMapping)
class FacultyMappingAdmin(admin.ModelAdmin):
    list_display = ("section", "subject", "mapping_mode", "primary_mentor", "co_primary_internal", "co_primary_external")
    list_filter = ("mapping_mode", "section__semester")
    inlines = [FacultyMappingSecondaryInline]


@admin.register(ScheduleSlot)
class ScheduleSlotAdmin(admin.ModelAdmin):
    list_display = ("date", "slot_index", "section", "subject", "assigned_mentor", "mentor_assignment_role", "status")
    list_filter = ("status", "semester", "section", "date")
    search_fields = ("subject__code", "assigned_mentor__full_name")
    inlines = [SlotTopicAllocationInline]


@admin.register(ScheduleSnapshot)
class ScheduleSnapshotAdmin(admin.ModelAdmin):
    list_display = ("semester", "snapshot_type", "version", "created_by", "created_at")
    list_filter = ("snapshot_type", "semester")
    readonly_fields = ("created_at",)
