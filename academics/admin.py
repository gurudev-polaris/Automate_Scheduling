from django.contrib import admin

from .models import (
    AcademicCalendar,
    Batch,
    BellSlot,
    Campus,
    Holiday,
    Mentor,
    Room,
    Section,
    Semester,
)


class BellSlotInline(admin.TabularInline):
    model = BellSlot
    extra = 0


class HolidayInline(admin.TabularInline):
    model = Holiday
    extra = 0


@admin.register(Campus)
class CampusAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "city", "is_active")
    list_filter = ("is_active",)


@admin.register(Batch)
class BatchAdmin(admin.ModelAdmin):
    list_display = ("code", "start_year", "end_year")


@admin.register(Room)
class RoomAdmin(admin.ModelAdmin):
    list_display = ("campus", "code", "capacity", "room_type", "is_active")
    list_filter = ("campus", "room_type", "is_active")


@admin.register(Semester)
class SemesterAdmin(admin.ModelAdmin):
    list_display = ("label", "campus", "batch", "number", "is_active", "schedule_version")
    list_filter = ("campus", "batch", "is_active")


@admin.register(AcademicCalendar)
class AcademicCalendarAdmin(admin.ModelAdmin):
    list_display = ("semester", "start_date", "end_date", "timezone")
    inlines = [BellSlotInline, HolidayInline]


@admin.register(BellSlot)
class BellSlotAdmin(admin.ModelAdmin):
    list_display = ("calendar", "slot_index", "label", "start_time", "end_time", "slot_type", "slot_weight")
    list_filter = ("calendar", "slot_type")


@admin.register(Holiday)
class HolidayAdmin(admin.ModelAdmin):
    list_display = ("calendar", "date", "name", "holiday_type")
    list_filter = ("calendar", "holiday_type")


@admin.register(Section)
class SectionAdmin(admin.ModelAdmin):
    list_display = ("semester", "code", "strength", "default_room", "is_active")
    list_filter = ("semester", "is_active")


@admin.register(Mentor)
class MentorAdmin(admin.ModelAdmin):
    list_display = ("employee_code", "full_name", "mentor_type", "max_daily_slots", "is_active")
    list_filter = ("mentor_type", "is_active")
    search_fields = ("employee_code", "full_name", "email")
