"""Role-scoped access to semesters, sections, and schedule slots."""

from datetime import date, timedelta

from django.db.models import Q

from academics.models import Section, Semester
from accounts.models import User
from core.time_utils import ist_today, week_start_monday
from scheduling.models import ScheduleSlot


def parse_week(value: str | None) -> date:
    if value:
        try:
            return week_start_monday(date.fromisoformat(value))
        except ValueError:
            pass
    return week_start_monday(ist_today())


def week_days(week_start: date) -> list[date]:
    return [week_start + timedelta(days=offset) for offset in range(6)]


def accessible_semesters(user):
    qs = Semester.objects.select_related("campus", "batch").order_by("-is_active", "label")
    if not user.is_authenticated:
        return qs.none()
    if user.is_ops_or_admin:
        return qs
    if user.role == User.Role.STUDENT:
        if user.student_section_id:
            return qs.filter(pk=user.student_section.semester_id)
        return qs.none()
    if user.role == User.Role.MENTOR:
        mentor = getattr(user, "mentor_profile", None)
        if mentor is None:
            return qs.none()
        return qs.filter(
            Q(schedule_slots__assigned_mentor=mentor)
            | Q(sections__faculty_mappings__primary_mentor=mentor)
            | Q(sections__faculty_mappings__co_primary_internal=mentor)
            | Q(sections__faculty_mappings__co_primary_external=mentor)
            | Q(sections__faculty_mappings__secondary_links__mentor=mentor)
        ).distinct()
    return qs.none()


def resolve_semester(user, semester_id):
    qs = accessible_semesters(user)
    if semester_id:
        try:
            pk = int(semester_id)
        except (TypeError, ValueError):
            pk = None
        if pk is not None:
            match = qs.filter(pk=pk).first()
            if match is not None:
                return match
    return qs.filter(is_active=True).first() or qs.first()


def resolve_section(user, semester, section_id, *, default_first: bool):
    if semester is None:
        return None
    if user.role == User.Role.STUDENT:
        section = user.student_section
        if section is not None and section.semester_id == semester.pk:
            return section
        return None
    sections = Section.objects.filter(semester=semester, is_active=True).order_by("code")
    if section_id:
        try:
            pk = int(section_id)
        except (TypeError, ValueError):
            pk = None
        if pk is not None:
            match = sections.filter(pk=pk).first()
            if match is not None:
                return match
    if default_first:
        return sections.filter(section_type=Section.SectionType.MAIN).first() or sections.first()
    return None


def scope_slots(user, queryset):
    if not user.is_authenticated:
        return queryset.none()
    if user.is_ops_or_admin:
        return queryset
    if user.role == User.Role.STUDENT:
        if user.student_section_id:
            return queryset.filter(section_id=user.student_section_id)
        return queryset.none()
    if user.role == User.Role.MENTOR:
        mentor = getattr(user, "mentor_profile", None)
        if mentor is None:
            return queryset.none()
        return queryset.filter(
            Q(assigned_mentor=mentor)
            | Q(faculty_mapping__primary_mentor=mentor)
            | Q(faculty_mapping__co_primary_internal=mentor)
            | Q(faculty_mapping__co_primary_external=mentor)
            | Q(faculty_mapping__secondary_links__mentor=mentor)
        ).distinct()
    return queryset.none()


def base_slot_queryset():
    return ScheduleSlot.objects.select_related(
        "section",
        "subject",
        "assigned_mentor",
        "room",
        "bell_slot",
        "faculty_mapping",
        "merged_into_slot__section",
    ).prefetch_related("allocations__syllabus_node")
