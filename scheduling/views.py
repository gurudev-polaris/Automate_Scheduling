from datetime import date, time as dt_time

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseForbidden, JsonResponse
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
    insert_recurring_event_override,
    mark_slot_delivered,
    mark_slot_free,
    move_or_swap_slot,
    move_slot_to_window,
    preview_bulk_reprojection,
    pull_next_lecture_into_free_slot,
    resolve_slot_leave,
    update_event_override,
)
from operations.services.rollback import (
    capture_undo_snapshot,
    redo_semester_snapshot,
    rollback_semester_to_snapshot,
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
    ojt_grid_context,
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
    if view_mode == "3weeks":
        return all_weeks_context(
            user=request.user,
            semester=semester,
            section=section,
            start_week=week,
            num_weeks=3,
        )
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
        if not request.GET and request.session.get("tg_main_query"):
            from django.shortcuts import redirect as _redirect
            return _redirect(f"{request.path}?{request.session['tg_main_query']}")
        if request.GET:
            request.session["tg_main_query"] = request.GET.urlencode()
        semester, section, week = _selection(request)
        sems = list(accessible_semesters(request.user))
        sem_groups = [
            {
                "semester": s,
                "sections": list(Section.objects.filter(semester=s, is_active=True).order_by("code")),
            }
            for s in sems
        ]
        # Surface persistent dashboard alert if any session pushed a semester past its original end date.
        from operations.models import AuditLog

        extension_alerts = []
        recent_exts = (
            AuditLog.objects.filter(
                action__in=[
                    "EVENT_OVERRIDE_AUTO_FIRST_OPEN",
                    "EVENT_OVERRIDE_MOVE_TO_DATE",
                ]
            )
            .order_by("-timestamp")[:20]
        )
        seen_ext_dates = set()
        for entry in recent_exts:
            ext_to = (entry.new_value or {}).get("extended_calendar_to")
            if ext_to and ext_to not in seen_ext_dates:
                seen_ext_dates.add(ext_to)
                extension_alerts.append(
                    {
                        "extended_to": ext_to,
                        "reason": entry.reason or "Session moved beyond semester end date.",
                    }
                )
        from scheduling.models import SemesterSubject

        semester_subjects = (
            list(
                SemesterSubject.objects.filter(semester=semester)
                .select_related("subject")
                .order_by("subject__code")
            )
            if semester is not None
            else []
        )
        mentors = list(Mentor.objects.filter(is_active=True).order_by("full_name"))
        return render(
            request,
            self.template_name,
            {
                "semesters": sems,
                "sem_groups": sem_groups,
                "semester_subjects": semester_subjects,
                "mentors": mentors,
                "week_options": semester_week_options(semester) if semester else [],
                "extension_alerts": extension_alerts,
                "grid": _grid(request, semester, section, week),
                "selection": _hidden(request, semester, section, week),
                "can_operate": request.user.is_ops_or_admin,
                "is_admin": request.user.is_admin_role,
            },
        )


class OJTView(RoleRequiredMixin, View):
    allowed_roles = ALL_ROLES
    template_name = "scheduling/ojt.html"

    def get(self, request):
        from academics.models import Semester

        if not request.GET and request.session.get("tg_ojt_query"):
            from django.shortcuts import redirect as _redirect
            return _redirect(f"{request.path}?{request.session['tg_ojt_query']}")
        if request.GET:
            request.session["tg_ojt_query"] = request.GET.urlencode()

        ojt_sems = list(
            Semester.objects.filter(is_active=True).select_related("batch").order_by("number", "label")
        )
        default_sem = next(
            (s for s in ojt_sems if s.sections.filter(section_type=Section.SectionType.OJT, is_active=True).exists()),
            ojt_sems[0] if ojt_sems else None,
        )
        raw_sem = _query_value(request, "semester")
        semester = next((s for s in ojt_sems if str(s.pk) == str(raw_sem)), default_sem)
        week = parse_week(_query_value(request, "week") or None)
        view_mode = _query_value(request, "view") or "3weeks"
        if view_mode not in {"3weeks", "all", "matrix"}:
            view_mode = "3weeks"
        grid = ojt_grid_context(user=request.user, semester=semester, start_week=week, view_mode=view_mode) if semester else None
        ojt_groups = [
            {
                "semester": sem,
                "sections": list(
                    Section.objects.filter(
                        semester=sem,
                        section_type=Section.SectionType.OJT,
                        is_active=True,
                    ).order_by("code")
                ),
            }
            for sem in ojt_sems
        ]
        ojt_groups = [g for g in ojt_groups if g["sections"]]
        from scheduling.models import SemesterSubject

        semester_subjects = (
            list(
                SemesterSubject.objects.filter(semester=semester)
                .select_related("subject")
                .order_by("subject__code")
            )
            if semester is not None
            else []
        )
        mentors = list(Mentor.objects.filter(is_active=True).order_by("full_name"))
        return render(
            request,
            self.template_name,
            {
                "ojt_semesters": ojt_sems,
                "ojt_groups": ojt_groups,
                "semester_subjects": semester_subjects,
                "mentors": mentors,
                "grid": grid,
                "week_options": semester_week_options(semester) if semester else [],
                "selection": {
                    "semester_id": semester.pk if semester else "",
                    "section_id": "",
                    "week": week.isoformat(),
                    "view": view_mode,
                },
                "can_operate": request.user.is_ops_or_admin,
            },
        )


class OJTGridPartialView(RoleRequiredMixin, View):
    allowed_roles = ALL_ROLES

    def get(self, request):
        from academics.models import Semester

        if not request.GET and request.session.get("tg_ojt_query"):
            from django.shortcuts import redirect as _redirect
            return _redirect(f"{request.path}?{request.session['tg_ojt_query']}")
        if request.GET:
            request.session["tg_ojt_query"] = request.GET.urlencode()

        ojt_sems = list(
            Semester.objects.filter(is_active=True).select_related("batch").order_by("number", "label")
        )
        default_sem = next(
            (s for s in ojt_sems if s.sections.filter(section_type=Section.SectionType.OJT, is_active=True).exists()),
            ojt_sems[0] if ojt_sems else None,
        )
        raw_sem = _query_value(request, "semester")
        semester = next((s for s in ojt_sems if str(s.pk) == str(raw_sem)), default_sem)
        week = parse_week(_query_value(request, "week") or None)
        view_mode = _query_value(request, "view") or "3weeks"
        grid = ojt_grid_context(user=request.user, semester=semester, start_week=week, view_mode=view_mode) if semester else None
        return render(
            request,
            "scheduling/_ojt_grid.html",
            {
                "grid": grid,
                "selection": {
                    "semester_id": semester.pk if semester else "",
                    "section_id": "",
                    "week": week.isoformat(),
                    "view": view_mode,
                },
            },
        )


class WeekGridPartialView(RoleRequiredMixin, View):
    allowed_roles = ALL_ROLES

    def get(self, request):
        if not request.GET and request.session.get("tg_main_query"):
            from django.shortcuts import redirect as _redirect
            return _redirect(f"{request.path}?{request.session['tg_main_query']}")
        if request.GET:
            request.session["tg_main_query"] = request.GET.urlencode()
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
    semester_subjects = []
    event_semester_sections = []
    event_selected_section_ids = set()
    session_logs = []
    if request.user.is_ops_or_admin:
        from zoneinfo import ZoneInfo
        from django.db.models import Q
        from operations.models import AuditLog

        ist = ZoneInfo("Asia/Kolkata")
        ev_id = slot.event_override_id or slot.cancelled_by_event_id
        log_q = Q(entity_type="ScheduleSlot", entity_id=str(slot.pk))
        if ev_id:
            log_q |= Q(entity_type="EventOverride", entity_id=str(ev_id))
            cancelled_ids = list(
                ScheduleSlot.objects.filter(cancelled_by_event_id=ev_id)
                .values_list("pk", flat=True)[:30]
            )
            if cancelled_ids:
                log_q |= Q(entity_type="ScheduleSlot", entity_id__in=[str(cid) for cid in cancelled_ids])

        for lg in AuditLog.objects.filter(log_q).select_related("actor").order_by("-timestamp", "-id")[:20]:
            local_dt = lg.timestamp.astimezone(ist)
            session_logs.append(
                {
                    "time": local_dt.strftime("%d %b, %H:%M"),
                    "who": lg.actor.username if lg.actor_id else (lg.actor_label or "system"),
                    "action": lg.action.replace("_", " "),
                    "summary": lg.reason or f"{lg.entity_type} #{lg.entity_id}",
                }
            )
        rooms = list(Room.objects.filter(campus=slot.semester.campus, is_active=True).order_by("code"))
        mentors = list(Mentor.objects.filter(is_active=True).order_by("full_name"))
        semester_subjects = list(
            slot.semester.semester_subjects.select_related("subject").order_by("subject__code")
        )
        if slot.event_override_id:
            event_semester_sections = list(
                Section.objects.filter(semester=slot.event_override.semester, is_active=True).order_by("code")
            )
            event_selected_section_ids = set(
                slot.event_override.affected_sections.values_list("pk", flat=True)
            )
    is_ojt_slot = (
        slot.section.section_type == Section.SectionType.OJT
        or (slot.faculty_mapping_id is not None and not slot.faculty_mapping.allow_secondary)
    )
    return {
        "slot": slot,
        "error": error,
        "notice": notice,
        "options": options,
        "options_error": options_error,
        "can_operate": request.user.is_ops_or_admin,
        "can_deliver": can_deliver,
        "is_ojt_slot": is_ojt_slot,
        "rooms": rooms,
        "mentors": mentors,
        "semester_subjects": semester_subjects,
        "session_logs": session_logs,
        "event_semester_sections": event_semester_sections,
        "event_selected_section_ids": event_selected_section_ids,
        "selection": _hidden(request, semester, section, week),
        "grid": None,
        "status_badge": {
            ScheduleSlot.Status.PLANNED: "bg-slate-100 text-slate-800",
            ScheduleSlot.Status.PENDING_SPLIT: "bg-amber-100 text-amber-950",
            ScheduleSlot.Status.DELIVERED: "bg-emerald-100 text-emerald-950",
            ScheduleSlot.Status.MERGED: "bg-violet-100 text-violet-950",
            ScheduleSlot.Status.CANCELLED_BY_EVENT: "bg-rose-50 text-rose-800",
            ScheduleSlot.Status.EVENT: "bg-sky-100 text-sky-950",
            ScheduleSlot.Status.FREE: "bg-yellow-50 text-zinc-900",
        },
    }


def _is_ojt_request(request, slot=None) -> bool:
    if slot is not None and getattr(slot, "section", None) is not None:
        if slot.section.section_type == Section.SectionType.OJT:
            return True
    if (request.POST.get("target_scope") or "").upper() in {"ALL_OJT", "ALL_OJT_CAMPUS"}:
        return True
    hx_url = request.headers.get("HX-Current-URL") or request.META.get("HTTP_REFERER") or ""
    return "/ojt" in hx_url


def _grid_for_context(request, semester, section, week, *, is_ojt: bool = False):
    if is_ojt:
        view_mode = _query_value(request, "view") or "3weeks"
        if view_mode not in {"3weeks", "all", "matrix"}:
            view_mode = "3weeks"
        return (
            ojt_grid_context(user=request.user, semester=semester, start_week=week, view_mode=view_mode),
            "scheduling/_ojt_grid.html",
        )
    return (_grid(request, semester, section, week), "scheduling/_grid.html")


def _panel(request, slot, *, error="", notice="", refresh=False):
    context = _slot_context(request, slot, error=error, notice=notice)
    if refresh:
        semester, section, week = _selection(request)
        is_ojt = _is_ojt_request(request, slot=slot)
        grid_ctx, grid_tpl = _grid_for_context(request, semester or slot.semester, section, week, is_ojt=is_ojt)
        context["grid"] = grid_ctx
        context["grid_template"] = grid_tpl
    return render(request, "scheduling/_slot_panel.html", context)


class SlotPanelView(RoleRequiredMixin, View):
    allowed_roles = ALL_ROLES

    def get(self, request, pk):
        return _panel(request, _load_slot(request, pk))


class EmptySlotPanelView(RoleRequiredMixin, View):
    allowed_roles = ALL_ROLES

    def get(self, request):
        from academics.models import BellSlot
        from scheduling.models import SemesterSubject

        raw_sec = request.GET.get("section_id") or ""
        raw_date = request.GET.get("date") or ""
        raw_bell = request.GET.get("bell_id") or ""
        if not raw_sec.isdigit() or not raw_date or not raw_bell.isdigit():
            return HttpResponseForbidden("Invalid free slot parameters.")
        sec = get_object_or_404(Section.objects.select_related("semester"), pk=int(raw_sec))
        bell = get_object_or_404(BellSlot, pk=int(raw_bell))
        target_date = date.fromisoformat(raw_date)
        semester_subjects = list(
            SemesterSubject.objects.filter(semester=sec.semester)
            .select_related("subject")
            .order_by("subject__code")
        )
        mentors = list(Mentor.objects.filter(is_active=True).order_by("full_name"))
        return render(
            request,
            "scheduling/_empty_slot_panel.html",
            {
                "section": sec,
                "bell": bell,
                "target_date": target_date,
                "semester_subjects": semester_subjects,
                "mentors": mentors,
                "is_ojt_slot": sec.section_type == Section.SectionType.OJT,
                "can_operate": request.user.is_ops_or_admin,
                "selection": {
                    "semester_id": request.GET.get("semester") or str(sec.semester_id),
                    "section_id": request.GET.get("section") or "",
                    "week": request.GET.get("week") or target_date.isoformat(),
                    "view": request.GET.get("view") or "matrix",
                },
            },
        )


class PullForwardWindowView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request):
        from academics.models import BellSlot

        raw_sec = request.POST.get("section_id") or ""
        raw_date = request.POST.get("date") or ""
        raw_bell = request.POST.get("bell_id") or ""
        raw_subj = request.POST.get("subject_id") or ""
        if not raw_sec.isdigit() or not raw_date or not raw_bell.isdigit():
            return HttpResponseForbidden("Invalid free slot parameters.")
        sec = get_object_or_404(Section.objects.select_related("semester"), pk=int(raw_sec))
        bell = get_object_or_404(BellSlot, pk=int(raw_bell))
        target_date = date.fromisoformat(raw_date)
        subject_id = int(raw_subj) if raw_subj.isdigit() else None

        _safe_snapshot(sec.semester, request.user, f"Pull lecture forward into {target_date}")
        free_slot, _created = ScheduleSlot.objects.get_or_create(
            section=sec,
            date=target_date,
            bell_slot=bell,
            defaults={
                "semester": sec.semester,
                "slot_index": bell.slot_index,
                "start_time": bell.start_time,
                "end_time": bell.end_time,
                "start_minute": bell.start_minute,
                "end_minute": bell.end_minute,
                "duration_weight": bell.slot_weight,
                "status": ScheduleSlot.Status.FREE,
                "notes": "Free slot (open)",
            },
        )
        try:
            _src, tgt = pull_next_lecture_into_free_slot(free_slot, actor=request.user, subject_id=subject_id)
        except PermissionDenied:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        except ScheduleOperationError as exc:
            return _panel(request, _load_slot(request, free_slot.pk), error=str(exc), refresh=True)
        subj_label = tgt.subject.code if tgt.subject_id else "Class"
        return _panel(
            request,
            _load_slot(request, free_slot.pk),
            notice=f"Pulled {subj_label} forward into this slot.",
            refresh=True,
        )


def _safe_snapshot(semester, actor, label: str) -> None:
    if semester is None:
        return
    try:
        capture_undo_snapshot(semester, actor=actor, label=label)
    except Exception:
        pass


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
        _safe_snapshot(slot.semester, request.user, f"Leave resolution ({mode}) on {slot.date}")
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
        _safe_snapshot(slot.semester, request.user, f"Manual edit on {slot.date}")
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


class MarkSlotFreeView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request, pk):
        slot = _load_slot(request, pk)
        _safe_snapshot(slot.semester, request.user, f"Mark free on {slot.date}")
        try:
            mark_slot_free(slot, actor=request.user, reason=request.POST.get("reason", ""))
        except PermissionDenied:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        except ScheduleOperationError as exc:
            return _panel(request, _load_slot(request, pk), error=str(exc))
        return _panel(
            request,
            _load_slot(request, pk),
            notice="Slot marked as Free. You can pull a future lecture forward or add a guest lecture here.",
            refresh=True,
        )


class PullForwardView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request, pk):
        slot = _load_slot(request, pk)
        raw_subj = request.POST.get("subject_id") or ""
        subject_id = int(raw_subj) if raw_subj.isdigit() else None
        _safe_snapshot(slot.semester, request.user, f"Pull lecture forward into {slot.date}")
        try:
            _src, tgt = pull_next_lecture_into_free_slot(slot, actor=request.user, subject_id=subject_id)
        except PermissionDenied:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        except ScheduleOperationError as exc:
            return _panel(request, _load_slot(request, pk), error=str(exc))
        subj_label = tgt.subject.code if tgt.subject_id else "Class"
        return _panel(
            request,
            _load_slot(request, pk),
            notice=f"Pulled {subj_label} forward into this slot.",
            refresh=True,
        )


def _mismatch_confirm_response(
    request,
    src,
    *,
    post_url: str,
    hidden_fields: dict,
    src_w,
    tgt_w,
    src_min: int | None = None,
    tgt_min: int | None = None,
):
    if src_w == tgt_w and src_min is not None and tgt_min is not None and src_min != tgt_min:
        diff_min = abs(int(tgt_min) - int(src_min))
        is_shorter = int(tgt_min) < int(src_min)
        delta_label = f"−{diff_min} min Shorter" if is_shorter else f"+{diff_min} min Longer"
        src_h, src_m = divmod(int(src_min), 60)
        tgt_h, tgt_m = divmod(int(tgt_min), 60)
        src_lbl = f"{src_h}h {src_m:02d}m" if src_m else f"{src_h}h"
        tgt_lbl = f"{tgt_h}h {tgt_m:02d}m" if tgt_m else f"{tgt_h}h"
        msg = (
            f"This session will be {'reduced' if is_shorter else 'increased'} by {diff_min} min "
            f"({src_lbl} → {tgt_lbl}) if you move it here."
        )
        ctx = _slot_context(request, src)
        ctx["confirm_move"] = {
            "message": msg,
            "src_w": src_lbl,
            "tgt_w": tgt_lbl,
            "delta_label": delta_label,
            "is_shorter": is_shorter,
            "post_url": post_url,
            "hidden_fields": hidden_fields,
        }
        return render(request, "scheduling/_slot_panel.html", ctx)
    if tgt_w < src_w:
        diff = src_w - tgt_w
        is_shorter = True
        delta_label = f"−{diff:.2f} Shorter"
        msg = (
            f"This session will be reduced by {diff:.2f} "
            f"({src_w:.2f} → {tgt_w:.2f}) if you move it here."
        )
    else:
        diff = tgt_w - src_w
        is_shorter = False
        delta_label = f"+{diff:.2f} Longer"
        msg = (
            f"This session will be increased by {diff:.2f} "
            f"({src_w:.2f} → {tgt_w:.2f}) if you move it here."
        )
    ctx = _slot_context(request, src)
    ctx["confirm_move"] = {
        "message": msg,
        "src_w": f"{src_w:.2f}",
        "tgt_w": f"{tgt_w:.2f}",
        "delta_label": delta_label,
        "is_shorter": is_shorter,
        "post_url": post_url,
        "hidden_fields": hidden_fields,
    }
    return render(request, "scheduling/_slot_panel.html", ctx)


class MoveSlotView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request, pk):
        src = _load_slot(request, pk)
        target_id = request.POST.get("target_slot_id") or ""
        if not target_id.isdigit():
            return _panel(request, src, error="Invalid drop target slot.")
        tgt = _load_slot(request, int(target_id))
        src_min = src.end_minute - src.start_minute
        tgt_min = tgt.end_minute - tgt.start_minute
        if (
            (src.duration_weight != tgt.duration_weight or src_min != tgt_min)
            and request.POST.get("confirm_mismatch") != "1"
        ):
            return _mismatch_confirm_response(
                request,
                src,
                post_url=request.path,
                hidden_fields={
                    "target_slot_id": str(tgt.pk),
                    "semester": request.POST.get("semester") or "",
                    "section": request.POST.get("section") or "",
                    "week": request.POST.get("week") or "",
                    "view": request.POST.get("view") or "",
                    "confirm_mismatch": "1",
                },
                src_w=src.duration_weight,
                tgt_w=tgt.duration_weight,
                src_min=src_min,
                tgt_min=tgt_min,
            )
        src_label = src.subject.code if src.subject_id else (src.notes or "Session")
        _safe_snapshot(
            src.semester,
            request.user,
            f"Move {src_label} (Sec {src.section.code}): {src.date.strftime('%d %b')} {src.start_time:%H:%M} → {tgt.date.strftime('%d %b')} {tgt.start_time:%H:%M}",
        )
        try:
            _src_after, tgt_after = move_or_swap_slot(src, tgt, actor=request.user, require_free_target=False)
        except PermissionDenied:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        except ConflictError as exc:
            return _panel(request, src, error=str(exc))
        except ScheduleOperationError as exc:
            return _panel(request, src, error=str(exc))
        return _panel(
            request,
            tgt_after,
            notice="Sessions swapped." if tgt.status != ScheduleSlot.Status.FREE else "Schedule adjusted.",
            refresh=True,
        )


class MoveSlotToWindowView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request, pk):
        from academics.models import BellSlot

        src = _load_slot(request, pk)
        raw_sec = request.POST.get("target_section_id") or ""
        raw_date = request.POST.get("target_date") or ""
        raw_bell = request.POST.get("bell_slot_id") or ""
        if not raw_sec.isdigit() or not raw_date or not raw_bell.isdigit():
            return _panel(request, src, error="Invalid drop target slot.")
        bell = get_object_or_404(BellSlot, pk=int(raw_bell))
        src_min = src.end_minute - src.start_minute
        tgt_min = bell.end_minute - bell.start_minute
        if (
            (src.duration_weight != bell.slot_weight or src_min != tgt_min)
            and request.POST.get("confirm_mismatch") != "1"
        ):
            return _mismatch_confirm_response(
                request,
                src,
                post_url=request.path,
                hidden_fields={
                    "target_section_id": raw_sec,
                    "target_date": raw_date,
                    "bell_slot_id": raw_bell,
                    "semester": request.POST.get("semester") or "",
                    "section": request.POST.get("section") or "",
                    "week": request.POST.get("week") or "",
                    "view": request.POST.get("view") or "",
                    "confirm_mismatch": "1",
                },
                src_w=src.duration_weight,
                tgt_w=bell.slot_weight,
                src_min=src_min,
                tgt_min=tgt_min,
            )
        src_label = src.subject.code if src.subject_id else (src.notes or "Session")
        _safe_snapshot(
            src.semester,
            request.user,
            f"Move {src_label} (Sec {src.section.code}): {src.date.strftime('%d %b')} {src.start_time:%H:%M} → {raw_date} {bell.start_time:%H:%M}",
        )
        try:
            _src, tgt = move_slot_to_window(
                src,
                section_id=int(raw_sec),
                target_date=date.fromisoformat(raw_date),
                bell_slot_id=int(raw_bell),
                actor=request.user,
            )
        except PermissionDenied:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        except (ScheduleOperationError, ValueError) as exc:
            return _panel(request, _load_slot(request, pk), error=str(exc))
        return _panel(
            request,
            _load_slot(request, tgt.pk),
            notice=f"Moved to {tgt.date.strftime('%a %d %b')} ({tgt.start_time.strftime('%H:%M')}–{tgt.end_time.strftime('%H:%M')}).",
            refresh=True,
        )


class CheckEventWindowView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def get(self, request):
        semester = resolve_semester(request.user, request.GET.get("semester"))
        raw_date = (request.GET.get("date") or "").strip()
        raw_start = (request.GET.get("start_time") or "").strip()
        raw_end = (request.GET.get("end_time") or "").strip()
        if not raw_date or not raw_start or not raw_end:
            return JsonResponse({"checked": False, "has_conflict": False, "conflicts": []})
        try:
            target = date.fromisoformat(raw_date)
            start_min = _parse_minute(raw_start)
            end_min = _parse_minute(raw_end)
        except ValueError:
            return JsonResponse({"checked": False, "has_conflict": False, "conflicts": []})
        if end_min <= start_min:
            return JsonResponse({"checked": False, "has_conflict": False, "conflicts": []})

        target_scope = (request.GET.get("target_scope") or "ALL_CAMPUS").upper()
        section_ids = [int(v) for v in request.GET.getlist("section_ids") if v.isdigit()]
        if target_scope == "ALL_CAMPUS":
            affected_qs = Section.objects.filter(semester__is_active=True, is_active=True)
        elif target_scope == "ALL_OJT_CAMPUS":
            affected_qs = Section.objects.filter(
                semester__is_active=True, is_active=True, section_type=Section.SectionType.OJT
            )
        elif target_scope == "ALL_OJT" and semester is not None:
            affected_qs = Section.objects.filter(
                semester=semester, is_active=True, section_type=Section.SectionType.OJT
            )
        elif target_scope == "ALL_SEMESTER" and semester is not None:
            affected_qs = Section.objects.filter(semester=semester, is_active=True)
        elif section_ids:
            affected_qs = Section.objects.filter(pk__in=section_ids, is_active=True)
        else:
            affected_qs = Section.objects.none()

        sec_ids = list(affected_qs.values_list("pk", flat=True))
        overlaps = list(
            ScheduleSlot.objects.filter(
                section_id__in=sec_ids,
                date=target,
                start_minute__lt=end_min,
                end_minute__gt=start_min,
            )
            .exclude(status__in=[ScheduleSlot.Status.CANCELLED_BY_EVENT, ScheduleSlot.Status.FREE])
            .select_related("semester", "section", "subject")
            .order_by("semester__number", "section__code", "start_minute")
        )
        conflicts = [
            {
                "semester": s.semester.label,
                "section": s.section.code,
                "subject": s.subject.code if s.subject_id else (s.notes or "EVENT"),
                "time": f"{s.start_time.strftime('%H:%M')}–{s.end_time.strftime('%H:%M')}",
            }
            for s in overlaps
        ]
        return JsonResponse(
            {
                "checked": True,
                "has_conflict": bool(conflicts),
                "conflict_count": len(conflicts),
                "conflicts": conflicts[:8],
            }
        )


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
            recurrence_count = int(request.POST.get("recurrence_count") or 1)
        except (KeyError, ValueError) as exc:
            return _event_error(request, semester, section, week, f"Invalid event window: {exc}")
        target_scope = (request.POST.get("target_scope") or "SELECTED").upper()
        section_ids = [int(value) for value in request.POST.getlist("section_ids") if value.isdigit()]
        if target_scope == "ALL_CAMPUS":
            affected_qs = Section.objects.filter(semester__is_active=True, is_active=True).select_related("semester")
        elif target_scope == "ALL_OJT_CAMPUS":
            affected_qs = Section.objects.filter(
                semester__is_active=True, is_active=True, section_type=Section.SectionType.OJT
            ).select_related("semester")
        elif target_scope == "ALL_OJT":
            affected_qs = Section.objects.filter(
                semester=semester, is_active=True, section_type=Section.SectionType.OJT
            ).select_related("semester")
        elif target_scope == "ALL_SEMESTER":
            affected_qs = Section.objects.filter(semester=semester, is_active=True).select_related("semester")
        elif section_ids:
            affected_qs = Section.objects.filter(pk__in=section_ids, is_active=True).select_related("semester")
        elif section is not None:
            affected_qs = Section.objects.filter(pk=section.pk, is_active=True).select_related("semester")
        else:
            affected_qs = Section.objects.filter(semester=semester, is_active=True).select_related("semester")

        by_sem: dict[int, tuple] = {}
        for sec_obj in affected_qs.order_by("semester_id", "code"):
            if sec_obj.semester_id not in by_sem:
                by_sem[sec_obj.semester_id] = (sec_obj.semester, [])
            by_sem[sec_obj.semester_id][1].append(sec_obj)
        if not by_sem:
            return _event_error(request, semester, section, week, "Please select at least one section.")

        speaker = None
        if request.POST.get("speaker_mentor_id"):
            speaker = get_object_or_404(Mentor, pk=request.POST["speaker_mentor_id"])
        room = None
        if request.POST.get("room_id"):
            room = get_object_or_404(Room, pk=request.POST["room_id"])
        recurrence_mode = request.POST.get("recurrence_mode") or "NONE"
        displacement_strategy = request.POST.get("displacement_strategy") or "SHIFT_FORWARD"
        move_to_date = None
        move_to_dates: list[date] = []
        move_to_start_minute = None
        raw_move_date = (request.POST.get("move_to_date") or "").strip()
        if raw_move_date:
            try:
                move_to_date = date.fromisoformat(raw_move_date)
            except ValueError as exc:
                return _event_error(request, semester, section, week, f"Invalid move-to date: {exc}")
        raw_move_dates = [v.strip() for v in request.POST.getlist("move_to_dates") if v.strip()]
        if raw_move_dates:
            try:
                move_to_dates = [date.fromisoformat(v) for v in raw_move_dates]
            except ValueError as exc:
                return _event_error(request, semester, section, week, f"Invalid move-to date in list: {exc}")
        raw_move_time = (request.POST.get("move_to_start_time") or "").strip()
        if raw_move_time:
            try:
                move_to_start_minute = _parse_minute(raw_move_time)
            except ValueError as exc:
                return _event_error(request, semester, section, week, f"Invalid move-to time: {exc}")
        # If the user chose SHIFT_TO_DATE but left move_to_date blank because the window is already free,
        # auto-switch to AUTO_FIRST_OPEN (which simply inserts the event when no subject slots overlap).
        if displacement_strategy == "SHIFT_TO_DATE" and not move_to_date and not move_to_dates:
            sec_ids = [s.pk for _sem, secs in by_sem.values() for s in secs]
            has_overlap = ScheduleSlot.objects.filter(
                section_id__in=sec_ids,
                date=target,
                start_minute__lt=end_minute,
                end_minute__gt=start_minute,
            ).exclude(status__in=[ScheduleSlot.Status.CANCELLED_BY_EVENT, ScheduleSlot.Status.FREE]).exists()
            if not has_overlap:
                displacement_strategy = "AUTO_FIRST_OPEN"

        # Option: CANCEL_EXISTING — confirm via frosted-blur modal, then cancel overlapping slot(s) and schedule the new session
        if displacement_strategy == "CANCEL_EXISTING":
            sec_ids_cancel = [s.pk for _sem, secs in by_sem.values() for s in secs]
            overlapping_cancel = list(
                ScheduleSlot.objects.filter(
                    section_id__in=sec_ids_cancel,
                    date=target,
                    start_minute__lt=end_minute,
                    end_minute__gt=start_minute,
                )
                .exclude(status__in=[ScheduleSlot.Status.CANCELLED_BY_EVENT, ScheduleSlot.Status.FREE])
                .select_related("subject", "section")
            )
            if overlapping_cancel and request.POST.get("confirm_mismatch") != "1":
                labels = ", ".join(
                    f"{s.subject.code if s.subject_id else (s.notes or 'Event')} (Sec {s.section.code})"
                    for s in overlapping_cancel[:4]
                )
                if len(overlapping_cancel) > 4:
                    labels += f" +{len(overlapping_cancel) - 4} more"
                hidden_pairs = [
                    (k, v)
                    for k in request.POST.keys()
                    if k not in {"csrfmiddlewaretoken", "confirm_mismatch"}
                    for v in request.POST.getlist(k)
                ]
                hidden_pairs.append(("confirm_mismatch", "1"))
                return render(
                    request,
                    "scheduling/_event_result.html",
                    {
                        "confirm_move": {
                            "message": (
                                f"Cancel the current session(s): {labels} on {target.strftime('%a %d %b')} "
                                f"and replace with your new session?"
                            ),
                            "src_w": f"{len(overlapping_cancel)}",
                            "tgt_w": "CANCEL",
                            "delta_label": "Replace",
                            "is_shorter": True,
                            "post_url": request.path,
                            "hidden_pairs": hidden_pairs,
                        },
                        "selection": _hidden(request, semester, section, week),
                    },
                )
            if overlapping_cancel:
                from operations.audit import record_audit_log
                from operations.services.slot_ops import mark_slot_free

                for _sem_id, (sem_obj, _sem_secs) in by_sem.items():
                    _safe_snapshot(sem_obj, request.user, f"Cancel & replace session on {target}")
                for s_cancel in overlapping_cancel:
                    mark_slot_free(s_cancel, actor=request.user, reason=f"Cancelled for replacement on {target}")
                record_audit_log(
                    actor=request.user,
                    action="EVENT_OVERRIDE_CANCEL_EXISTING",
                    entity_type="Semester",
                    entity_id=str(semester.pk),
                    old_value={"cancelled_slot_ids": [s.pk for s in overlapping_cancel]},
                    new_value={"replaced_on": target.isoformat()},
                    reason=f"Cancelled {len(overlapping_cancel)} existing session(s) on {target} and replaced with new session.",
                )
            # Slots are now FREE — proceed cleanly!
            displacement_strategy = "AUTO_FIRST_OPEN"

        # Warn with confirmation modal if SHIFT_TO_DATE moves a displaced session into a different duration slot
        if (
            displacement_strategy == "SHIFT_TO_DATE"
            and move_to_date is not None
            and request.POST.get("confirm_mismatch") != "1"
        ):
            from academics.models import AcademicCalendar, BellSlot

            for _sem_id, (sem_obj, sem_secs) in by_sem.items():
                cal = AcademicCalendar.objects.filter(semester=sem_obj).first()
                if cal is None:
                    continue
                class_bells = list(
                    BellSlot.objects.filter(calendar=cal, slot_type=BellSlot.SlotType.CLASS).order_by(
                        "start_minute", "slot_index"
                    )
                )
                if not class_bells:
                    continue
                tgt_bell = None
                if move_to_start_minute is not None:
                    tgt_bell = next(
                        (b for b in class_bells if b.start_minute <= move_to_start_minute < b.end_minute),
                        None,
                    )
                displaced = list(
                    ScheduleSlot.objects.filter(
                        section__in=sem_secs,
                        date=target,
                        start_minute__lt=end_minute,
                        end_minute__gt=start_minute,
                    )
                    .exclude(status__in=[ScheduleSlot.Status.CANCELLED_BY_EVENT, ScheduleSlot.Status.FREE])
                    .order_by("start_minute", "section__code")
                )
                for ds in displaced:
                    dest_b = tgt_bell or next(
                        (b for b in class_bells if b.start_minute == ds.start_minute),
                        class_bells[0],
                    )
                    if ds.duration_weight != dest_b.slot_weight:
                        src_w, tgt_w = ds.duration_weight, dest_b.slot_weight
                        if tgt_w < src_w:
                            diff = src_w - tgt_w
                            is_shorter = True
                            delta_label = f"−{diff:.2f} Shorter"
                            msg = (
                                f"Displaced session {ds.subject.code if ds.subject_id else 'class'} "
                                f"will be reduced by {diff:.2f} ({src_w:.2f} → {tgt_w:.2f}) "
                                f"when moved to {move_to_date.strftime('%a %d %b')} "
                                f"({dest_b.start_time.strftime('%H:%M')}–{dest_b.end_time.strftime('%H:%M')})."
                            )
                        else:
                            diff = tgt_w - src_w
                            is_shorter = False
                            delta_label = f"+{diff:.2f} Longer"
                            msg = (
                                f"Displaced session {ds.subject.code if ds.subject_id else 'class'} "
                                f"will be increased by {diff:.2f} ({src_w:.2f} → {tgt_w:.2f}) "
                                f"when moved to {move_to_date.strftime('%a %d %b')} "
                                f"({dest_b.start_time.strftime('%H:%M')}–{dest_b.end_time.strftime('%H:%M')})."
                            )
                        hidden_pairs = [
                            (k, v)
                            for k in request.POST.keys()
                            if k not in {"csrfmiddlewaretoken", "confirm_mismatch"}
                            for v in request.POST.getlist(k)
                        ]
                        hidden_pairs.append(("confirm_mismatch", "1"))
                        return render(
                            request,
                            "scheduling/_event_result.html",
                            {
                                "confirm_move": {
                                    "message": msg,
                                    "src_w": f"{src_w:.2f}",
                                    "tgt_w": f"{tgt_w:.2f}",
                                    "delta_label": delta_label,
                                    "is_shorter": is_shorter,
                                    "post_url": request.path,
                                    "hidden_pairs": hidden_pairs,
                                },
                                "selection": _hidden(request, semester, section, week),
                            },
                        )

        # Fast-path: scheduling a Regular Class with a specific subject (+ mentor) onto a free slot.
        # If the target slot is already occupied, fall through to the normal displacement flow below.
        raw_subj_id = (request.POST.get("subject_id") or "").strip()
        regular_subj_title = ""
        if (request.POST.get("event_type") or "") == "REGULAR_CLASS" and raw_subj_id.isdigit():
            from academics.models import BellSlot
            from curriculum.models import Subject
            from operations.audit import record_audit_log

            subj_obj = get_object_or_404(Subject, pk=int(raw_subj_id))
            regular_subj_title = subj_obj.code
            sec_ids_check = [s.pk for _sem, secs in by_sem.values() for s in secs]
            is_occupied_now = ScheduleSlot.objects.filter(
                section_id__in=sec_ids_check,
                date=target,
                start_minute__lt=end_minute,
                end_minute__gt=start_minute,
            ).exclude(status__in=[ScheduleSlot.Status.CANCELLED_BY_EVENT, ScheduleSlot.Status.FREE]).exists()
            if not is_occupied_now and len(sec_ids_check) == 1:
                target_sec = next(iter(by_sem.values()))[1][0]
                cal = target_sec.semester.calendar
                bell = BellSlot.objects.filter(
                    calendar=cal,
                    slot_type=BellSlot.SlotType.CLASS,
                    start_minute__lt=end_minute,
                    end_minute__gt=start_minute,
                ).order_by("start_minute").first()
                if bell is None:
                    return _event_error(request, semester, section, week, "No matching CLASS bell slot for that window.")

                fm = FacultyMapping.objects.filter(section=target_sec, subject=subj_obj).select_related("primary_mentor").first()
                chosen_mentor = speaker or (fm.primary_mentor if fm and fm.primary_mentor_id else None)
                _safe_snapshot(target_sec.semester, request.user, f"Schedule {subj_obj.code} (Sec {target_sec.code}) on {target}")
                try:
                    existing_slot = (
                        ScheduleSlot.objects.filter(section=target_sec, date=target, bell_slot=bell)
                        .exclude(status=ScheduleSlot.Status.CANCELLED_BY_EVENT)
                        .first()
                    )
                    if existing_slot is not None:
                        slot_obj = existing_slot
                        slot_obj.subject = subj_obj
                        slot_obj.faculty_mapping = fm
                        slot_obj.assigned_mentor = chosen_mentor
                        slot_obj.mentor_assignment_role = (
                            ScheduleSlot.AssignmentRole.PRIMARY if chosen_mentor else ScheduleSlot.AssignmentRole.NONE
                        )
                        slot_obj.room = room or target_sec.default_room
                        slot_obj.duration_weight = bell.slot_weight
                        slot_obj.start_time = bell.start_time
                        slot_obj.end_time = bell.end_time
                        slot_obj.start_minute = bell.start_minute
                        slot_obj.end_minute = bell.end_minute
                        slot_obj.event_override = None
                        slot_obj.cancelled_by_event = None
                        slot_obj.status = ScheduleSlot.Status.PLANNED
                        slot_obj.notes = request.POST.get("title", "").strip() or f"Regular class: {subj_obj.code}"
                        slot_obj.version += 1
                        slot_obj.save()
                    else:
                        slot_obj = ScheduleSlot.objects.create(
                            semester=target_sec.semester,
                            section=target_sec,
                            date=target,
                            bell_slot=bell,
                            slot_index=bell.slot_index,
                            start_time=bell.start_time,
                            end_time=bell.end_time,
                            start_minute=bell.start_minute,
                            end_minute=bell.end_minute,
                            duration_weight=bell.slot_weight,
                            subject=subj_obj,
                            faculty_mapping=fm,
                            assigned_mentor=chosen_mentor,
                            mentor_assignment_role=(
                                ScheduleSlot.AssignmentRole.PRIMARY if chosen_mentor else ScheduleSlot.AssignmentRole.NONE
                            ),
                            room=room or target_sec.default_room,
                            status=ScheduleSlot.Status.PLANNED,
                            notes=request.POST.get("title", "").strip() or f"Regular class: {subj_obj.code}",
                        )
                    record_audit_log(
                        actor=request.user,
                        action="SCHEDULE_REGULAR_CLASS",
                        entity_type="ScheduleSlot",
                        entity_id=str(slot_obj.pk),
                        old_value={"status": "FREE"},
                        new_value={
                            "subject": subj_obj.code,
                            "section": target_sec.code,
                            "mentor": chosen_mentor.full_name if chosen_mentor else None,
                            "date": target.isoformat(),
                            "time": f"{bell.start_time:%H:%M}–{bell.end_time:%H:%M}",
                        },
                        reason=(
                            f"Scheduled regular class {subj_obj.code} (Sec {target_sec.code}) "
                            f"with {chosen_mentor.full_name if chosen_mentor else 'TBD'} "
                            f"on {target.strftime('%a %d %b')} {bell.start_time:%H:%M}–{bell.end_time:%H:%M}."
                        ),
                    )
                except Exception as exc:
                    return _event_error(request, semester, section, week, f"Could not schedule regular class: {exc}")

                return _panel(
                    request,
                    _load_slot(request, slot_obj.pk),
                    notice=f"Scheduled {subj_obj.code} ({chosen_mentor.full_name if chosen_mentor else 'no mentor'}) on {target.strftime('%a %d %b')}.",
                    refresh=True,
                )

        try:
            result = None
            alerts: list[str] = []
            ev_title = request.POST.get("title", "").strip() or regular_subj_title
            for _sem_id, (sem_obj, sem_secs) in by_sem.items():
                _safe_snapshot(sem_obj, request.user, f"Insert event '{ev_title}' on {target}")
                res = insert_recurring_event_override(
                    semester=sem_obj,
                    title=ev_title,
                    event_type=request.POST.get("event_type") or EventOverride.EventType.INDUSTRY_SESSION,
                    target_date=target,
                    start_minute=start_minute,
                    end_minute=end_minute,
                    affected_sections=sem_secs,
                    actor=request.user,
                    speaker_name=request.POST.get("speaker_name", ""),
                    speaker_mentor=speaker,
                    room=room,
                    recurrence_mode=recurrence_mode,
                    recurrence_count=recurrence_count,
                    displacement_strategy=displacement_strategy,
                    move_to_date=move_to_date,
                    move_to_dates=move_to_dates or None,
                    move_to_start_minute=move_to_start_minute,
                )
                if result is None:
                    result = res
                else:
                    result.cancelled_slot_ids.extend(res.cancelled_slot_ids)
                    result.event_slot_ids.extend(res.event_slot_ids)
                    result.shifted_topics.extend(res.shifted_topics)
                    result.overflow.extend(res.overflow)
                    result.sync_break_warnings.extend(res.sync_break_warnings)
                    result.movements.extend(res.movements)
                if res.alert_message:
                    alerts.append(f"{sem_obj.label}: {res.alert_message}")
            if result is not None and alerts:
                result.alert_message = " | ".join(alerts)
        except PermissionDenied:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        except ConflictError as exc:
            if request.htmx:
                return render(
                    request,
                    "scheduling/_event_result.html",
                    {
                        "error": str(exc),
                        "popup_error": str(exc),
                        "grid": None,
                        "selection": _hidden(request, semester, section, week),
                    },
                )
            return _event_error(request, semester, section, week, str(exc))
        except ScheduleOperationError as exc:
            return _event_error(request, semester, section, week, str(exc))
        msg = (
            f"Inserted {result.event.title}: cancelled {len(result.cancelled_slot_ids)} class(es), "
            f"shifted {len(result.shifted_topics)} topic slot(s)."
        )
        if result.alert_message:
            msg = f"{msg} {result.alert_message}"
        if not request.htmx:
            messages.success(request, msg)
        if request.htmx:
            is_ojt = _is_ojt_request(request)
            grid_ctx, grid_tpl = _grid_for_context(request, semester, section, week, is_ojt=is_ojt)
            return render(
                request,
                "scheduling/_event_result.html",
                {
                    "result": result,
                    "grid": grid_ctx,
                    "grid_template": grid_tpl,
                    "selection": _hidden(request, semester, section, week),
                },
            )
        return redirect(request.META.get("HTTP_REFERER", "/"))


class UpdateEventView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request, pk):
        event = get_object_or_404(EventOverride, pk=pk)
        room = get_object_or_404(Room, pk=request.POST["room_id"]) if request.POST.get("room_id") else None
        raw_secs = [int(v) for v in request.POST.getlist("section_ids") if v.isdigit()]
        affected_section_ids = raw_secs if "sections_present" in request.POST else None
        new_date = None
        new_start_minute = None
        new_end_minute = None
        try:
            if request.POST.get("date"):
                new_date = date.fromisoformat(request.POST["date"])
            if request.POST.get("start_time"):
                new_start_minute = _parse_minute(request.POST["start_time"])
            if request.POST.get("end_time"):
                new_end_minute = _parse_minute(request.POST["end_time"])
        except ValueError as exc:
            slot_pk = request.POST.get("slot_id")
            if slot_pk and slot_pk.isdigit() and ScheduleSlot.objects.filter(pk=int(slot_pk)).exists():
                return _panel(request, _load_slot(request, int(slot_pk)), error=f"Invalid date/time: {exc}")
            return HttpResponseForbidden(f"Invalid date/time: {exc}")
        _safe_snapshot(event.semester, request.user, f"Update event '{event.title}'")
        try:
            update_event_override(
                event,
                actor=request.user,
                title=request.POST.get("title"),
                event_type=request.POST.get("event_type"),
                speaker_name=request.POST.get("speaker_name"),
                room=room,
                new_date=new_date,
                new_start_minute=new_start_minute,
                new_end_minute=new_end_minute,
                affected_section_ids=affected_section_ids,
                reason=request.POST.get("reason", ""),
            )
        except PermissionDenied:
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        except ScheduleOperationError as exc:
            slot_pk = request.POST.get("slot_id")
            if slot_pk and slot_pk.isdigit() and ScheduleSlot.objects.filter(pk=int(slot_pk)).exists():
                return _panel(request, _load_slot(request, int(slot_pk)), error=str(exc))
            return HttpResponseForbidden(str(exc))

        slot_pk = request.POST.get("slot_id")
        if slot_pk and slot_pk.isdigit() and ScheduleSlot.objects.filter(pk=int(slot_pk)).exists():
            return _panel(
                request,
                _load_slot(request, int(slot_pk)),
                notice="Event updated across all selected sections.",
                refresh=True,
            )
        fallback_slot = ScheduleSlot.objects.filter(event_override=event, status=ScheduleSlot.Status.EVENT).first()
        if fallback_slot is not None:
            return _panel(
                request,
                fallback_slot,
                notice="Event updated — previous window restored cleanly.",
                refresh=True,
            )
        messages.success(request, f"Updated event '{event.title}'.")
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
        _safe_snapshot(pending.semester, request.user, f"Bulk holiday shift ({pending.trigger_type})")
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


class SubjectHoursView(RoleRequiredMixin, View):
    allowed_roles = ALL_ROLES
    template_name = "scheduling/subject_hours.html"

    def get(self, request):
        from scheduling.services.hours import subject_hours_summary

        semester = resolve_semester(request.user, _query_value(request, "semester"))
        raw_section = _query_value(request, "section")
        sections = []
        section = None
        if semester is not None:
            sections = list(
                Section.objects.filter(
                    semester=semester,
                    section_type=Section.SectionType.MAIN,
                    is_active=True,
                ).order_by("code")
            )
            if request.user.role == User.Role.STUDENT and request.user.student_section_id:
                section = request.user.student_section
            elif raw_section == "all":
                section = None
            elif raw_section:
                section = resolve_section(request.user, semester, raw_section, default_first=False)
            elif sections:
                section = sections[0]

        summary = subject_hours_summary(semester, section=section) if semester else None
        return render(
            request,
            self.template_name,
            {
                "semesters": accessible_semesters(request.user),
                "semester": semester,
                "sections": sections,
                "section": section,
                "summary": summary,
            },
        )


class SubjectHoursPanelView(SubjectHoursView):
    template_name = "scheduling/_subject_hours_panel.html"


class MentorHoursPanelView(RoleRequiredMixin, View):
    allowed_roles = ALL_ROLES
    template_name = "scheduling/_mentor_hours_panel.html"

    def get(self, request):
        from scheduling.services.hours import mentor_daily_load

        raw_date = (_query_value(request, "date") or "").strip()
        target_date = None
        if raw_date:
            try:
                target_date = date.fromisoformat(raw_date)
            except ValueError:
                target_date = None
        raw_mentor = (_query_value(request, "mentor") or "").strip()
        mentor_id = int(raw_mentor) if raw_mentor.isdigit() else None
        semester_id = _query_value(request, "semester") or ""
        load = mentor_daily_load(target_date, mentor_id=mentor_id)
        return render(
            request,
            self.template_name,
            {
                "load": load,
                "semester_id": semester_id,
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


class RollbackView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request):
        from django.shortcuts import redirect as _redirect
        from django.urls import reverse as _reverse

        raw_sem = request.POST.get("semester") or ""
        semester = resolve_semester(request.user, raw_sem) if raw_sem else None
        if semester is None:
            messages.error(request, "No semester selected to rollback.")
            return _redirect(request.POST.get("next") or _reverse("scheduling:calendar"))
        raw_snap = request.POST.get("snapshot_id") or ""
        snap_id = int(raw_snap) if raw_snap.isdigit() else None
        try:
            info = rollback_semester_to_snapshot(
                semester=semester,
                actor=request.user,
                snapshot_id=snap_id,
            )
            messages.success(
                request,
                f"↩ Undid: {info['label']} ({semester.label}).",
            )
        except ScheduleOperationError as exc:
            messages.warning(request, str(exc))
        except Exception as exc:
            messages.error(request, f"Rollback failed: {exc}")
        next_url = request.POST.get("next") or request.META.get("HTTP_REFERER") or _reverse("scheduling:calendar")
        return _redirect(next_url)


class RedoView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request):
        from django.shortcuts import redirect as _redirect
        from django.urls import reverse as _reverse

        raw_sem = request.POST.get("semester") or ""
        semester = resolve_semester(request.user, raw_sem) if raw_sem else None
        if semester is None:
            messages.error(request, "No semester selected to redo.")
            return _redirect(request.POST.get("next") or _reverse("scheduling:calendar"))
        try:
            info = redo_semester_snapshot(
                semester=semester,
                actor=request.user,
            )
            messages.success(
                request,
                f"↪ Redid: {info['label']} ({semester.label}).",
            )
        except ScheduleOperationError as exc:
            messages.warning(request, str(exc))
        except Exception as exc:
            messages.error(request, f"Redo failed: {exc}")
        next_url = request.POST.get("next") or request.META.get("HTTP_REFERER") or _reverse("scheduling:calendar")
        return _redirect(next_url)


class SnapshotHistoryView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES
    template_name = "scheduling/history.html"

    def get(self, request):
        from academics.models import Semester
        from scheduling.models import ScheduleSnapshot

        semesters = list(Semester.objects.filter(is_active=True).select_related("batch").order_by("number", "label"))
        semester = resolve_semester(request.user, _query_value(request, "semester")) or (semesters[0] if semesters else None)
        snapshots = (
            list(
                ScheduleSnapshot.objects.filter(semester=semester, payload__kind="UNDO_FULL")
                .select_related("created_by")
                .order_by("-created_at", "-id")[:15]
            )
            if semester is not None
            else []
        )
        return render(
            request,
            self.template_name,
            {
                "semesters": semesters,
                "semester": semester,
                "snapshots": snapshots,
            },
        )


class EditLogsView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES
    template_name = "scheduling/edit_logs.html"

    def get(self, request):
        from collections import OrderedDict
        from zoneinfo import ZoneInfo

        from operations.models import AuditLog

        ist = ZoneInfo("Asia/Kolkata")
        filter_date = (request.GET.get("date") or "").strip()
        filter_action = (request.GET.get("action") or "").strip()

        qs = AuditLog.objects.select_related("actor").order_by("-timestamp", "-id")
        if filter_action:
            qs = qs.filter(action=filter_action)
        action_choices = list(
            AuditLog.objects.values_list("action", flat=True).distinct().order_by("action")
        )

        # Preload EventOverride impact summaries for fast lookup
        event_ids: set[int] = set()
        raw_logs = list(qs[:300])
        for log in raw_logs:
            if log.entity_type == "EventOverride" and str(log.entity_id).isdigit():
                event_ids.add(int(log.entity_id))
        event_map = {
            ev.pk: ev
            for ev in EventOverride.objects.filter(pk__in=event_ids)
        } if event_ids else {}

        badge_map = {
            "EVENT_OVERRIDE": "bg-[#facc15] text-[#0a0a0a]",
            "EVENT_OVERRIDE_AUTO_FIRST_OPEN": "bg-[#facc15] text-[#0a0a0a]",
            "EVENT_OVERRIDE_MOVE_TO_DATE": "bg-[#facc15] text-[#0a0a0a]",
            "EVENT_UPDATE": "bg-[#fef9c3] text-[#0a0a0a]",
            "MARK_SLOT_FREE": "bg-amber-100 text-amber-900",
            "MOVE_SLOT_TO_FREE_WINDOW": "bg-sky-100 text-sky-900",
            "MOVE_OR_SWAP_SLOT": "bg-sky-100 text-sky-900",
            "PULL_NEXT_INTO_FREE_SLOT": "bg-indigo-100 text-indigo-900",
            "LEAVE_SWAP": "bg-purple-100 text-purple-900",
            "LEAVE_MERGE": "bg-purple-100 text-purple-900",
            "ROLLBACK_SNAPSHOT": "bg-[#0a0a0a] text-[#facc15]",
            "BASELINE_GENERATED": "bg-emerald-100 text-emerald-900",
        }

        grouped: OrderedDict = OrderedDict()
        for log in raw_logs:
            local_dt = log.timestamp.astimezone(ist)
            d_key = local_dt.date()
            if filter_date and d_key.isoformat() != filter_date:
                continue

            nv = log.new_value if isinstance(log.new_value, dict) else {}
            ov = log.old_value if isinstance(log.old_value, dict) else {}
            movements: list[str] = []
            extended_to = nv.get("extended_calendar_to") or ""

            # Extract human-readable "where existing sessions went"
            for mv in nv.get("movements") or []:
                if isinstance(mv, dict):
                    movements.append(
                        f"{mv.get('subject', '?')} (Sec {mv.get('section', '?')}) · "
                        f"{mv.get('from_date', '')} {mv.get('from_time', '')} → {mv.get('to_label', '')}"
                    )
            if not movements and log.entity_type == "EventOverride" and str(log.entity_id).isdigit():
                ev = event_map.get(int(log.entity_id))
                if ev and isinstance(ev.impact_summary, dict):
                    for st in ev.impact_summary.get("shifted_topics") or []:
                        if isinstance(st, dict):
                            movements.append(
                                f"{st.get('subject', '?')} (Sec {st.get('section', '?')}) → "
                                f"{st.get('date', '')} (P{st.get('slot_index', '')})"
                            )
            if not movements and log.action == "MOVE_SLOT_TO_FREE_WINDOW":
                subj = ov.get("source_subject") or "Session"
                movements.append(
                    f"{subj}: {ov.get('source_date', '?')} → {nv.get('target_date', '?')} (P{nv.get('bell_slot', '?')})"
                )
            elif not movements and log.action == "MOVE_OR_SWAP_SLOT":
                if nv.get("source_date") and nv.get("target_date"):
                    movements.append(
                        f"{nv.get('subject', 'Session')} (Sec {nv.get('source_section', '?')}): "
                        f"{nv.get('source_date')} {nv.get('source_time', '')} → "
                        f"{nv.get('target_date')} {nv.get('target_time', '')}"
                    )
                elif nv.get("source_status") or nv.get("target_status"):
                    movements.append(
                        f"Source slot #{nv.get('source_slot', '?')} ({nv.get('source_status', '')}) ↔ "
                        f"Target slot #{nv.get('target_slot', '?')} ({nv.get('target_status', '')})"
                    )
            elif not movements and log.action == "MARK_SLOT_FREE":
                old_subj = ov.get("subject") or ov.get("event") or "Session"
                movements.append(f"{old_subj} marked FREE (released mentor & room)")

            summary = log.reason or f"{log.entity_type} #{log.entity_id}"
            who = log.actor.username if log.actor_id else (log.actor_label or "system")
            grouped.setdefault(d_key, []).append(
                {
                    "time_ist": local_dt.strftime("%H:%M:%S"),
                    "who": who,
                    "role": log.role or "",
                    "action_label": log.action.replace("_", " "),
                    "badge_class": badge_map.get(log.action, "bg-zinc-100 text-zinc-900"),
                    "summary": summary,
                    "movements": movements,
                    "extended_to": extended_to,
                }
            )

        grouped_days = [{"date": d, "entries": items} for d, items in grouped.items()]
        return render(
            request,
            self.template_name,
            {
                "grouped_days": grouped_days,
                "action_choices": action_choices,
                "filter_date": filter_date,
                "filter_action": filter_action,
            },
        )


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


class ShiftDaysView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request):
        from operations.services.shift_days import shift_days_forward

        semester_id = request.POST.get("semester")
        next_url = request.POST.get("next") or reverse("scheduling:calendar")
        if not semester_id:
            messages.error(request, "No semester selected.")
            return redirect(next_url)

        semester = resolve_semester(request.user, semester_id)
        if semester is None:
            messages.error(request, "Semester not found or access denied.")
            return redirect(next_url)

        raw_start = (request.POST.get("start_date") or "").strip()
        raw_end = (request.POST.get("end_date") or "").strip() or raw_start
        label = (request.POST.get("label") or "").strip()
        mark_as_holiday = request.POST.get("mark_as_holiday") == "on"
        holiday_type = (request.POST.get("holiday_type") or "EXAM").strip()

        try:
            start_date = date.fromisoformat(raw_start)
            end_date = date.fromisoformat(raw_end)
        except ValueError:
            messages.error(request, "Please select valid start and end dates.")
            return redirect(next_url)

        try:
            res = shift_days_forward(
                semester=semester,
                start_date=start_date,
                end_date=end_date,
                label=label,
                mark_as_holiday=mark_as_holiday,
                holiday_type=holiday_type,
                actor=request.user,
            )
        except ScheduleOperationError as exc:
            messages.error(request, str(exc))
            return redirect(next_url)

        range_txt = (
            start_date.strftime("%d %b %Y")
            if start_date == end_date
            else f"{start_date.strftime('%d %b')} – {end_date.strftime('%d %b %Y')}"
        )
        msg = (
            f"Shifted {res['moved_slots']} class(es) forward by "
            f"{res['working_days_blocked']} working day(s) to free {range_txt}."
        )
        if res["holidays_created"]:
            msg += f" Marked {res['holidays_created']} day(s) as holiday/exam."
        if res["extended_to"]:
            msg += f" Semester end date extended to {res['extended_to'].strftime('%d %b %Y')}."
        messages.success(request, msg)
        return redirect(next_url)


def _event_error(request, semester, section, week, message):
    is_ojt = _is_ojt_request(request)
    grid_ctx, grid_tpl = (
        _grid_for_context(request, semester, section, week, is_ojt=is_ojt)
        if request.htmx
        else (None, "scheduling/_grid.html")
    )
    return render(
        request,
        "scheduling/_event_result.html",
        {
            "error": message,
            "grid": grid_ctx,
            "grid_template": grid_tpl,
            "selection": _hidden(request, semester, section, week),
        },
    )
