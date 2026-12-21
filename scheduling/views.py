from datetime import date, time as dt_time

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from academics.models import Mentor, Room, Section
from accounts.models import User
from accounts.permissions import RoleRequiredMixin, log_access_denied
from core.time_utils import time_to_minutes
from operations.models import EventOverride, PendingReprojection
from operations.services import (
    ConflictError,
    ScheduleOperationError,
    StalePreviewError,
    confirm_bulk_reprojection,
    confirm_weekly_split,
    edit_slot_manually,
    get_resolution_options,
    get_weekly_pending_plan,
    insert_event_override,
    mark_slot_delivered,
    preview_bulk_reprojection,
    resolve_slot_leave,
)
from scheduling.models import FacultyMapping, ScheduleSlot
from scheduling.services.exports import build_csv_response, build_pdf_response, progress_rows, timetable_rows

from .access import (
    accessible_semesters,
    base_slot_queryset,
    parse_week,
    resolve_section,
    resolve_semester,
    scope_slots,
)
from .presenters import (
    all_weeks_context,
    progress_for_user,
    semester_week_options,
    slots_for_export,
    week_grid_context,
)

ALL_ROLES = (User.Role.ADMIN, User.Role.ACADEMIC_OPS, User.Role.MENTOR, User.Role.STUDENT)
OPS_ROLES = (User.Role.ADMIN, User.Role.ACADEMIC_OPS)
STAFF_ROLES = (User.Role.ADMIN, User.Role.ACADEMIC_OPS, User.Role.MENTOR)


def _query_value(request, name):
    return request.POST.get(name) or request.GET.get(name) or ""


def _selection(request):
    semester = resolve_semester(request.user, _query_value(request, "semester"))
    raw_week = _query_value(request, "week")
    raw_view = _query_value(request, "view")
    if raw_week == "all":
        week = parse_week(None)
    elif raw_week:
        week = parse_week(raw_week)
    else:
        week = parse_week(None)
        if semester is not None and raw_view != "all":
            opts = semester_week_options(semester)
            if opts:
                has_current = any(o["start"] == week and o["has_slots"] for o in opts)
                if not has_current:
                    first_with_slots = next((o for o in opts if o["has_slots"]), opts[0])
                    week = first_with_slots["start"]
    default_first = request.user.role != User.Role.MENTOR
    section = None
    if semester is not None:
        section = resolve_section(
            request.user,
            semester,
            _query_value(request, "section") or None,
            default_first=default_first,
        )
    return semester, section, week


def _grid(request, semester, section, week):
    if semester is None:
        return None
    raw_week = _query_value(request, "week")
    raw_view = _query_value(request, "view")
    view_mode = "all" if (raw_view == "all" or raw_week == "all") else (raw_view or "matrix")
    if view_mode == "all":
        return all_weeks_context(user=request.user, semester=semester, section=section)
    return week_grid_context(
        user=request.user,
        semester=semester,
        section=section,
        week_start=week,
        view_mode=view_mode,
    )


def _hidden(request, semester, section, week):
    raw_week = _query_value(request, "week")
    raw_view = _query_value(request, "view")
    view_mode = "all" if (raw_view == "all" or raw_week == "all") else (raw_view or "matrix")
    return {
        "semester_id": semester.pk if semester else "",
        "section_id": section.pk if section else "",
        "week": week.isoformat() if week else "",
        "view": view_mode,
    }


class WeekCalendarView(RoleRequiredMixin, View):
    allowed_roles = ALL_ROLES
    template_name = "scheduling/calendar.html"

    def get(self, request):
        semester, section, week = _selection(request)
        return render(
            request,
            self.template_name,
            {
                "semesters": accessible_semesters(request.user),
                "week_options": semester_week_options(semester) if semester else [],
                "grid": _grid(request, semester, section, week),
                "selection": _hidden(request, semester, section, week),
                "can_operate": request.user.is_ops_or_admin,
                "is_admin": request.user.is_admin_role,
            },
        )


class WeekGridPartialView(RoleRequiredMixin, View):
    allowed_roles = ALL_ROLES

    def get(self, request):
        semester, section, week = _selection(request)
        return render(
            request,
            "scheduling/_grid.html",
            {"grid": _grid(request, semester, section, week), "selection": _hidden(request, semester, section, week)},
        )


def _load_slot(request, pk) -> ScheduleSlot:
    slot = get_object_or_404(base_slot_queryset(), pk=pk)
    visible = scope_slots(request.user, ScheduleSlot.objects.filter(pk=slot.pk))
    if not visible.exists():
        log_access_denied(request, reason="Slot is outside the caller's section or mentor scope.")
        raise Http404("Schedule slot not found.")
    return slot


def _slot_context(request, slot, *, error="", notice=""):
    semester, section, week = _selection(request)
    if semester is None:
        semester = slot.semester
    if section is None and request.user.role != User.Role.MENTOR:
        section = slot.section
    options = None
    options_error = ""
    if request.user.is_ops_or_admin and slot.status in {
        ScheduleSlot.Status.PLANNED,
        ScheduleSlot.Status.PENDING_SPLIT,
    }:
        try:
            options = get_resolution_options(slot)
        except ScheduleOperationError as exc:
            options_error = str(exc)
    mentor = getattr(request.user, "mentor_profile", None)
    can_deliver = request.user.is_ops_or_admin or (
        mentor is not None and slot.assigned_mentor_id == mentor.pk
    )
    rooms = []
    mentors = []
    if request.user.is_ops_or_admin:
        rooms = list(Room.objects.filter(campus=slot.semester.campus, is_active=True).order_by("code"))
        mentors = list(Mentor.objects.filter(is_active=True).order_by("full_name"))
    return {
        "slot": slot,
        "error": error,
        "notice": notice,
        "options": options,
        "options_error": options_error,
        "can_operate": request.user.is_ops_or_admin,
        "can_deliver": can_deliver,
        "rooms": rooms,
        "mentors": mentors,
        "selection": _hidden(request, semester, section, week),
        "grid": None,
        "status_badge": {
            ScheduleSlot.Status.PLANNED: "bg-slate-100 text-slate-800",
            ScheduleSlot.Status.PENDING_SPLIT: "bg-amber-100 text-amber-950",
            ScheduleSlot.Status.DELIVERED: "bg-emerald-100 text-emerald-950",
            ScheduleSlot.Status.MERGED: "bg-violet-100 text-violet-950",
            ScheduleSlot.Status.CANCELLED_BY_EVENT: "bg-rose-50 text-rose-800",
            ScheduleSlot.Status.EVENT: "bg-sky-100 text-sky-950",
        },
    }


def _panel(request, slot, *, error="", notice="", refresh=False):
    context = _slot_context(request, slot, error=error, notice=notice)
    if refresh:
        semester, section, week = _selection(request)
        context["grid"] = _grid(request, semester or slot.semester, section, week)
    return render(request, "scheduling/_slot_panel.html", context)


class SlotPanelView(RoleRequiredMixin, View):
    allowed_roles = ALL_ROLES

    def get(self, request, pk):
        return _panel(request, _load_slot(request, pk))


class ResolveLeaveView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request, pk):
        slot = _load_slot(request, pk)
        mode = (request.POST.get("mode") or "AUTO").upper()
        secondary = None
        host = None
        if request.POST.get("secondary_mentor_id"):
            secondary = get_object_or_404(Mentor, pk=request.POST["secondary_mentor_id"])
        if request.POST.get("host_slot_id"):
            host = get_object_or_404(ScheduleSlot, pk=request.POST["host_slot_id"])
        try:
            result = resolve_slot_leave(
                slot,
                actor=request.user,
                mode=mode,
                secondary_mentor=secondary,
                host_slot=host,
                reason=request.POST.get("reason", ""),
            )
        except PermissionDenied:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        except ScheduleOperationError as exc:
            return _panel(request, _load_slot(request, pk), error=str(exc))
        notice = f"Leave resolution applied: {result.mode_applied}."
        if result.warnings:
            notice = f"{notice} {' '.join(result.warnings)}"
        return _panel(request, _load_slot(request, pk), notice=notice, refresh=True)


class EditSlotView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request, pk):
        slot = _load_slot(request, pk)
        mentor = None
        room = None
        if request.POST.get("assigned_mentor_id"):
            mentor = get_object_or_404(Mentor, pk=request.POST["assigned_mentor_id"])
        if request.POST.get("room_id"):
            room = get_object_or_404(Room, pk=request.POST["room_id"])
        try:
            edit_slot_manually(
                slot,
                actor=request.user,
                reason=request.POST.get("reason", ""),
                assigned_mentor=mentor if request.POST.get("assigned_mentor_id") else None,
                room=room if request.POST.get("room_id") else None,
                notes=request.POST.get("notes", ""),
            )
        except PermissionDenied:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        except ScheduleOperationError as exc:
            return _panel(request, _load_slot(request, pk), error=str(exc))
        return _panel(request, _load_slot(request, pk), notice="Slot updated.", refresh=True)


class DeliverSlotView(RoleRequiredMixin, View):
    allowed_roles = STAFF_ROLES

    def post(self, request, pk):
        slot = _load_slot(request, pk)
        raw_ids = [value for value in request.POST.getlist("topic_ids") if value]
        topic_ids = [int(value) for value in raw_ids] or None
        try:
            mark_slot_delivered(slot, actor=request.user, delivered_topic_ids=topic_ids)
        except PermissionDenied:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        except ScheduleOperationError as exc:
            return _panel(request, _load_slot(request, pk), error=str(exc))
        return _panel(request, _load_slot(request, pk), notice="Slot marked delivered.", refresh=True)


class InsertEventView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request):
        semester, section, week = _selection(request)
        if semester is None:
            return HttpResponseForbidden("No semester is available.")
        try:
            start_minute = _parse_minute(request.POST.get("start_time") or request.POST.get("start_minute"))
            end_minute = _parse_minute(request.POST.get("end_time") or request.POST.get("end_minute"))
            target = date.fromisoformat(request.POST["date"])
        except (KeyError, ValueError) as exc:
            return _event_error(request, semester, section, week, f"Invalid event window: {exc}")
        section_ids = [int(value) for value in request.POST.getlist("section_ids") if value]
        if not section_ids and section is not None:
            section_ids = [section.pk]
        affected = list(Section.objects.filter(semester=semester, pk__in=section_ids, is_active=True))
        speaker = None
        if request.POST.get("speaker_mentor_id"):
            speaker = get_object_or_404(Mentor, pk=request.POST["speaker_mentor_id"])
        room = None
        if request.POST.get("room_id"):
            room = get_object_or_404(Room, pk=request.POST["room_id"])
        try:
            result = insert_event_override(
                semester=semester,
                title=request.POST.get("title", "").strip(),
                event_type=request.POST.get("event_type") or EventOverride.EventType.INDUSTRY_SESSION,
                target_date=target,
                start_minute=start_minute,
                end_minute=end_minute,
                affected_sections=affected,
                actor=request.user,
                speaker_name=request.POST.get("speaker_name", ""),
                speaker_mentor=speaker,
                room=room,
            )
        except PermissionDenied:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        except ScheduleOperationError as exc:
            return _event_error(request, semester, section, week, str(exc))
        messages.success(
            request,
            f"Inserted {result.event.title}: cancelled {len(result.cancelled_slot_ids)} class(es), "
            f"shifted {len(result.shifted_topics)} topic allocation(s).",
        )
        if request.htmx:
            return render(
                request,
                "scheduling/_event_result.html",
                {
                    "result": result,
                    "grid": _grid(request, semester, section, week),
                    "selection": _hidden(request, semester, section, week),
                },
            )
        return redirect(request.META.get("HTTP_REFERER", "/"))


class PreviewReprojectionView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request):
        semester, section, week = _selection(request)
        if semester is None:
            raise Http404("Semester not found.")
        dates = [value for value in request.POST.getlist("dates") if value]
        try:
            pending = preview_bulk_reprojection(
                semester=semester,
                trigger_type=PendingReprojection.TriggerType.HOLIDAY,
                change_spec={
                    "dates": dates,
                    "name": request.POST.get("name") or "College Holiday",
                    "holiday_type": "COLLEGE",
                },
                actor=request.user,
            )
        except PermissionDenied:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        except ScheduleOperationError as exc:
            return render(
                request,
                "scheduling/_diff_preview.html",
                {"error": str(exc), "selection": _hidden(request, semester, section, week)},
            )
        return render(
            request,
            "scheduling/_diff_preview.html",
            {
                "pending": pending,
                "is_admin": request.user.is_admin_role,
                "selection": _hidden(request, semester, section, week),
            },
        )


class ConfirmReprojectionView(RoleRequiredMixin, View):
    allowed_roles = (User.Role.ADMIN,)

    def post(self, request, pk):
        pending = get_object_or_404(PendingReprojection, pk=pk)
        if resolve_semester(request.user, pending.semester_id) is None:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        semester, section, week = _selection(request)
        try:
            pending = confirm_bulk_reprojection(pending, actor=request.user)
        except PermissionDenied:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        except (ScheduleOperationError, StalePreviewError) as exc:
            return render(
                request,
                "scheduling/_diff_preview.html",
                {
                    "pending": pending,
                    "error": str(exc),
                    "is_admin": True,
                    "selection": _hidden(request, semester, section, week),
                },
            )
        return render(
            request,
            "scheduling/_diff_preview.html",
            {
                "pending": pending,
                "notice": "Bulk re-projection published.",
                "is_admin": True,
                "grid": _grid(request, semester or pending.semester, section, week),
                "selection": _hidden(request, semester, section, week),
            },
        )


class DashboardView(RoleRequiredMixin, View):
    allowed_roles = ALL_ROLES
    template_name = "scheduling/dashboard.html"

    def get(self, request):
        semester = resolve_semester(request.user, _query_value(request, "semester"))
        week = parse_week(_query_value(request, "week") or None)
        raw_section = _query_value(request, "section")
        raw_subject = _query_value(request, "subject")
        subject_id = int(raw_subject) if raw_subject.isdigit() else None

        section = None
        all_sections = []
        all_subjects = []
        if semester is not None:
            all_sections = list(Section.objects.filter(semester=semester, is_active=True).order_by("code"))
            all_subjects = list(
                semester.semester_subjects.select_related("subject").order_by("subject__code")
            )
            if request.user.role == User.Role.STUDENT and request.user.student_section_id:
                section = request.user.student_section
            elif raw_section:
                section = resolve_section(request.user, semester, raw_section, default_first=False)

        report = (
            progress_for_user(request.user, semester, section=section, subject_id=subject_id)
            if semester
            else None
        )
        return render(
            request,
            self.template_name,
            {
                "semesters": accessible_semesters(request.user),
                "semester": semester,
                "section": section,
                "sections": all_sections,
                "subjects": all_subjects,
                "selected_subject_id": subject_id or "",
                "report": report,
                "selection": _hidden(request, semester, section, week),
            },
        )


class CoPrimaryWeekView(RoleRequiredMixin, View):
    allowed_roles = STAFF_ROLES
    template_name = "scheduling/coprimary.html"

    def get(self, request, mapping_id=None):
        mappings = _coprimary_mappings(request)
        selected = None
        plan = None
        if mapping_id is not None:
            selected = get_object_or_404(mappings, pk=mapping_id)
            week = parse_week(request.GET.get("week"))
            plan = get_weekly_pending_plan(selected, week)
        return render(
            request,
            self.template_name,
            {"mappings": mappings, "selected": selected, "plan": plan},
        )


class ConfirmCoPrimaryView(RoleRequiredMixin, View):
    allowed_roles = STAFF_ROLES

    def post(self, request, mapping_id):
        mapping = get_object_or_404(_coprimary_mappings(request), pk=mapping_id)
        assignments = {}
        for key, value in request.POST.items():
            if key.startswith("slot-") and value:
                assignments[int(key.split("-", 1)[1])] = value
        week = parse_week(request.POST.get("week"))
        try:
            confirm_weekly_split(
                mapping,
                week,
                assignments,
                actor=request.user,
                notes=request.POST.get("notes", ""),
            )
        except PermissionDenied:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        except ScheduleOperationError as exc:
            messages.error(request, str(exc))
            return redirect(f"{reverse('scheduling:coprimary', args=[mapping.pk])}?week={week.isoformat()}")
        messages.success(request, "Weekly co-primary split confirmed.")
        return redirect(f"{reverse('scheduling:coprimary', args=[mapping.pk])}?week={week.isoformat()}")


class ExportView(RoleRequiredMixin, View):
    allowed_roles = ALL_ROLES

    def get(self, request, kind, fmt):
        semester, section, week = _selection(request)
        if semester is None:
            raise Http404("Semester not found.")
        scope = request.GET.get("scope") or "week"
        if kind == "timetable":
            slots = slots_for_export(
                user=request.user,
                semester=semester,
                section=section,
                week_start=week,
                scope=scope,
            )
            headers, rows = timetable_rows(slots)
            title = f"{semester.label} timetable"
            subtitle = f"{section.code if section else 'All visible sections'} · {scope} of {week.isoformat()}"
            stem = f"timetable-{semester.pk}-{week.isoformat()}"
        elif kind == "progress":
            report = progress_for_user(request.user, semester, section=section)
            headers, rows = progress_rows(report)
            title = f"{semester.label} syllabus progress"
            subtitle = f"As of {report['as_of_date'].isoformat()} IST"
            stem = f"progress-{semester.pk}-{report['as_of_date'].isoformat()}"
        else:
            raise Http404("Unknown export.")
        if fmt == "csv":
            return build_csv_response(headers, rows, f"{stem}.csv")
        if fmt == "pdf":
            return build_pdf_response(title=title, subtitle=subtitle, headers=headers, rows=rows, filename=f"{stem}.pdf")
        raise Http404("Unknown export format.")


def _coprimary_mappings(request):
    qs = FacultyMapping.objects.filter(mapping_mode=FacultyMapping.MappingMode.CO_PRIMARY).select_related(
        "section",
        "subject",
        "co_primary_internal",
        "co_primary_external",
        "section__semester",
    )
    if request.user.is_ops_or_admin:
        semester = resolve_semester(request.user, request.GET.get("semester") or request.POST.get("semester"))
        if semester is not None:
            qs = qs.filter(section__semester=semester)
        return qs.order_by("section__code", "subject__code")
    mentor = getattr(request.user, "mentor_profile", None)
    if mentor is None:
        return qs.none()
    return qs.filter(
        models_q_mentor(mentor),
    ).order_by("section__code", "subject__code")


def models_q_mentor(mentor):
    from django.db.models import Q

    return Q(co_primary_internal=mentor) | Q(co_primary_external=mentor)


def _parse_minute(value: str) -> int:
    text = (value or "").strip()
    if ":" in text:
        return time_to_minutes(dt_time.fromisoformat(text[:5]))
    return int(text)


def _event_error(request, semester, section, week, message):
    return render(
        request,
        "scheduling/_event_result.html",
        {
            "error": message,
            "grid": _grid(request, semester, section, week) if request.htmx else None,
            "selection": _hidden(request, semester, section, week),
        },
    )
