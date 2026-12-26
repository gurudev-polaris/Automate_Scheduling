"""Build week-grid and progress contexts for templates and the API."""

from collections import defaultdict
from datetime import timedelta

from django.db.models import Count

from academics.models import AcademicCalendar, Holiday, Section
from accounts.models import User
from core.time_utils import week_start_monday
from scheduling.models import ScheduleSlot
from scheduling.services.analytics import get_progress_report

from .access import base_slot_queryset, scope_slots, week_days

STATUS_BADGE = {
    ScheduleSlot.Status.PLANNED: "bg-slate-100 text-slate-800 ring-slate-200",
    ScheduleSlot.Status.PENDING_SPLIT: "bg-amber-100 text-amber-950 ring-amber-200",
    ScheduleSlot.Status.DELIVERED: "bg-emerald-100 text-emerald-950 ring-emerald-200",
    ScheduleSlot.Status.MERGED: "bg-violet-100 text-violet-950 ring-violet-200",
    ScheduleSlot.Status.CANCELLED_BY_EVENT: "bg-rose-50 text-rose-800 ring-rose-200 line-through",
    ScheduleSlot.Status.EVENT: "bg-sky-100 text-sky-950 ring-sky-200",
}


def week_grid_context(*, user, semester, section, week_start, view_mode: str | None = None) -> dict:
    days = week_days(week_start)
    week_end = days[-1]
    calendar = AcademicCalendar.objects.filter(semester=semester).first()
    bells = list(calendar.bell_slots.exclude(label__icontains="OJT")) if calendar is not None else []
    working = set(calendar.working_weekdays) if calendar is not None else set(range(5))
    holiday_map = {}
    if calendar is not None:
        holiday_map = {
            row.date: row.name
            for row in Holiday.objects.filter(calendar=calendar, date__gte=days[0], date__lte=week_end)
        }

    if user.role == User.Role.STUDENT:
        mode = "week"
        sections = [section] if section is not None else []
    else:
        sections = list(
            Section.objects.filter(semester=semester, is_active=True, section_type=Section.SectionType.MAIN)
            .select_related("default_room")
            .order_by("code")
        )
        mode = view_mode if view_mode in {"matrix", "week"} else ("matrix" if user.is_ops_or_admin else "week")

    slot_qs = scope_slots(
        user,
        base_slot_queryset().filter(
            semester=semester,
            date__gte=days[0],
            date__lte=week_end,
            section__section_type=Section.SectionType.MAIN,
        ),
    )
    if mode == "week" and section is not None:
        slot_qs = slot_qs.filter(section=section)
    slots = list(slot_qs.order_by("date", "start_minute", "section__code"))
    _sem_mentor_ids = sorted({s.assigned_mentor_id for s in slots if s.assigned_mentor_id})
    _mentor_color_map = {mid: idx for idx, mid in enumerate(_sem_mentor_ids)}

    by_cell: dict[tuple, list] = defaultdict(list)
    by_matrix_cell: dict[tuple, list] = defaultdict(list)
    active_days: set = set()
    for slot in slots:
        if slot.assigned_mentor_id:
            slot.mentor_color_idx = _mentor_color_map[slot.assigned_mentor_id]
        if slot.status == ScheduleSlot.Status.CANCELLED_BY_EVENT:
            continue
        by_cell[(slot.date, slot.bell_slot_id)].append(slot)
        by_matrix_cell[(slot.date, slot.section_id, slot.bell_slot_id)].append(slot)
        if slot.status != ScheduleSlot.Status.FREE:
            active_days.add(slot.date)

    rows = []
    for bell in bells:
        cells = []
        for day in days:
            cells.append(
                {
                    "day": day,
                    "closed": day.weekday() not in working or day in holiday_map,
                    "holiday_name": holiday_map.get(day, ""),
                    "slots": by_cell.get((day, bell.pk), []),
                }
            )
        matrix_cells = []
        for day in days:
            closed = day.weekday() not in working or day in holiday_map
            holiday_name = holiday_map.get(day, "")
            for s_idx, sec in enumerate(sections):
                matrix_cells.append(
                    {
                        "day": day,
                        "section": sec,
                        "day_start": s_idx == 0,
                        "closed": closed,
                        "holiday_name": holiday_name,
                        "slots": by_matrix_cell.get((day, sec.pk, bell.pk), []),
                    }
                )
        rows.append({"bell": bell, "cells": cells, "matrix_cells": matrix_cells})

    # Build distinct mentor legend for the rendered week.
    legend_map: dict[int, dict] = {}
    for s in slots:
        if s.assigned_mentor_id and s.assigned_mentor_id not in legend_map:
            legend_map[s.assigned_mentor_id] = {
                "code": s.assigned_mentor.full_name,
                "name": s.subject.code if s.subject_id else "",
                "sample": s,
            }

    return {
        "semester": semester,
        "section": section,
        "sections": sections,
        "view_mode": mode,
        "week_start": week_start,
        "week_end": week_end,
        "prev_week": days[0].fromordinal(days[0].toordinal() - 7),
        "next_week": days[0].fromordinal(days[0].toordinal() + 7),
        "days": days,
        "holiday_map": holiday_map,
        "free_days": {
            d for d in days
            if d.weekday() in working and d not in holiday_map and d not in active_days
        },
        "rows": rows,
        "matrix_colspan": max(1, len(days) * max(1, len(sections))),
        "subject_legend": sorted(legend_map.values(), key=lambda x: x["code"]),
        "slot_count": len(slots),
        "status_badge": STATUS_BADGE,
        "can_operate": user.is_ops_or_admin,
    }


def all_weeks_context(*, user, semester, section=None, start_week=None, num_weeks: int | None = None) -> dict:
    """Build all weeks (or a window of consecutive weeks) across a semester's AcademicCalendar in 2 DB queries."""
    calendar = AcademicCalendar.objects.filter(semester=semester).first()
    bells = list(calendar.bell_slots.exclude(label__icontains="OJT")) if calendar is not None else []
    working = set(calendar.working_weekdays) if calendar is not None else set(range(5))

    if user.role == User.Role.STUDENT:
        sections = [section] if section is not None else []
    else:
        sections = list(
            Section.objects.filter(semester=semester, is_active=True, section_type=Section.SectionType.MAIN)
            .select_related("default_room")
            .order_by("code")
        )

    if calendar is not None:
        first_monday = week_start_monday(calendar.start_date)
        last_monday = week_start_monday(calendar.end_date)
        max_slot_date = (
            ScheduleSlot.objects.filter(semester=semester)
            .order_by("-date")
            .values_list("date", flat=True)
            .first()
        )
        effective_end = max(calendar.end_date, max_slot_date) if max_slot_date else calendar.end_date
        if max_slot_date and week_start_monday(max_slot_date) > last_monday:
            last_monday = week_start_monday(max_slot_date)
        if num_weeks and start_week is not None:
            center_week = week_start_monday(start_week)
            window_start = center_week - timedelta(days=7) if num_weeks == 3 else center_week
            window_end = window_start + timedelta(days=7 * (num_weeks - 1))
            first_monday = window_start
            last_monday = window_end
            effective_end = max(effective_end, window_end + timedelta(days=4))
        holiday_map = {
            row.date: row.name
            for row in Holiday.objects.filter(
                calendar=calendar,
                date__gte=first_monday,
                date__lte=effective_end,
            )
        }
    else:
        first_monday = last_monday = effective_end = None
        holiday_map = {}

    slot_qs = scope_slots(
        user,
        base_slot_queryset().filter(semester=semester, section__section_type=Section.SectionType.MAIN),
    )
    if num_weeks and first_monday is not None and last_monday is not None:
        slot_qs = slot_qs.filter(date__gte=first_monday, date__lte=last_monday + timedelta(days=4))
    if user.role == User.Role.STUDENT and section is not None:
        slot_qs = slot_qs.filter(section=section)
    slots = list(slot_qs.order_by("date", "start_minute", "section__code"))
    _sem_mentor_ids = sorted({s.assigned_mentor_id for s in slots if s.assigned_mentor_id})
    _mentor_color_map = {mid: idx for idx, mid in enumerate(_sem_mentor_ids)}

    by_matrix_cell: dict[tuple, list] = defaultdict(list)
    week_slot_counts: dict = defaultdict(int)
    week_active_counts: dict = defaultdict(int)
    week_active_days: dict = defaultdict(set)
    legend_map: dict[str, dict] = {}
    for slot in slots:
        if slot.assigned_mentor_id:
            slot.mentor_color_idx = _mentor_color_map[slot.assigned_mentor_id]
        if slot.status == ScheduleSlot.Status.CANCELLED_BY_EVENT:
            continue
        by_matrix_cell[(slot.date, slot.section_id, slot.bell_slot_id)].append(slot)
        wk = week_start_monday(slot.date)
        week_slot_counts[wk] += 1
        if slot.status != ScheduleSlot.Status.FREE:
            week_active_counts[wk] += 1
            week_active_days[wk].add(slot.date)
        if slot.assigned_mentor_id and slot.assigned_mentor_id not in legend_map:
            legend_map[slot.assigned_mentor_id] = {
                "code": slot.assigned_mentor.full_name,
                "name": slot.subject.code if slot.subject_id else "",
                "sample": slot,
            }

    weeks = []
    if first_monday is not None and last_monday is not None:
        cur = first_monday
        w_num = 1
        while cur <= last_monday:
            days = week_days(cur)
            week_end = days[-1]
            rows = []
            w_holidays = {}
            for day in days:
                if day in holiday_map:
                    w_holidays[day] = holiday_map[day]
            for bell in bells:
                matrix_cells = []
                for day in days:
                    closed = (
                        day.weekday() not in working
                        or day in holiday_map
                        or (
                            calendar is not None
                            and (day < calendar.start_date or day > effective_end)
                            and not by_matrix_cell.get((day, sections[0].pk, bell.pk)) if sections else False
                        )
                    )
                    hname = holiday_map.get(day, "")
                    for s_idx, sec in enumerate(sections):
                        matrix_cells.append(
                            {
                                "day": day,
                                "section": sec,
                                "day_start": s_idx == 0,
                                "closed": closed,
                                "holiday_name": hname,
                                "slots": by_matrix_cell.get((day, sec.pk, bell.pk), []),
                            }
                        )
                rows.append({"bell": bell, "matrix_cells": matrix_cells})
            w_count = week_slot_counts.get(cur, 0)
            w_active = week_active_counts.get(cur, 0)
            is_hol_week = w_count == 0 and bool(days) and all(
                (d.weekday() not in working or d in w_holidays) for d in days
            )
            unique_holidays = list(dict.fromkeys(w_holidays.values()))
            weeks.append(
                {
                    "week_number": w_num,
                    "week_start": cur,
                    "week_end": week_end,
                    "days": days,
                    "holiday_map": w_holidays,
                    "free_days": {
                        d for d in days
                        if d.weekday() in working and d not in w_holidays and d not in week_active_days[cur]
                    },
                    "rows": rows,
                    "slot_count": w_count,
                    "active_count": w_active,
                    "is_holiday_week": is_hol_week,
                    "is_all_free_week": (not is_hol_week) and w_active == 0,
                    "holiday_summary": ", ".join(unique_holidays),
                }
            )
            cur += timedelta(days=7)
            w_num += 1

    return {
        "semester": semester,
        "section": section,
        "sections": sections,
        "view_mode": "3weeks" if num_weeks == 3 else "all",
        "week_start": first_monday,
        "week_end": weeks[-1]["week_end"] if weeks else last_monday,
        "prev_week": (week_start_monday(start_week) - timedelta(days=7)) if (num_weeks == 3 and start_week) else None,
        "next_week": (week_start_monday(start_week) + timedelta(days=7)) if (num_weeks == 3 and start_week) else None,
        "weeks": weeks,
        "matrix_colspan": max(1, 5 * max(1, len(sections))),
        "subject_legend": sorted(legend_map.values(), key=lambda x: x["code"]),
        "slot_count": len(slots),
        "status_badge": STATUS_BADGE,
        "can_operate": user.is_ops_or_admin,
    }


def slots_for_export(*, user, semester, section, week_start, scope: str):
    qs = scope_slots(user, base_slot_queryset().filter(semester=semester))
    if section is not None:
        qs = qs.filter(section=section)
    if scope == "semester":
        calendar = AcademicCalendar.objects.filter(semester=semester).first()
        if calendar is not None:
            qs = qs.filter(date__gte=calendar.start_date, date__lte=calendar.end_date)
    else:
        days = week_days(week_start)
        qs = qs.filter(date__gte=days[0], date__lte=days[-1])
    return qs.order_by("date", "start_minute", "section__code")


def progress_for_user(user, semester, *, section=None, subject_id=None) -> dict:
    section_id = section.pk if section is not None else None
    if user.role == User.Role.STUDENT and user.student_section_id:
        section_id = user.student_section_id
    report = get_progress_report(semester, section_id=section_id, subject_id=subject_id)
    if user.role != User.Role.MENTOR:
        return report

    mentor = getattr(user, "mentor_profile", None)
    if mentor is None:
        report["by_section"] = []
        report["by_subject"] = []
        report["by_module"] = []
        report["coprimary_attribution"] = []
        return report

    allowed_sections = set(
        scope_slots(user, ScheduleSlot.objects.filter(semester=semester)).values_list("section_id", flat=True)
    )
    allowed_subjects = set(
        scope_slots(user, ScheduleSlot.objects.filter(semester=semester)).values_list("subject_id", flat=True)
    )
    report["by_section"] = [row for row in report["by_section"] if row["section_id"] in allowed_sections]
    report["by_subject"] = [
        row
        for row in report["by_subject"]
        if row["section_id"] in allowed_sections and row["subject_id"] in allowed_subjects
    ]
    subject_codes = {row["subject_code"] for row in report["by_subject"]}
    section_codes = {row["section_code"] for row in report["by_section"]}
    report["by_module"] = [
        row
        for row in report["by_module"]
        if row["section_code"] in section_codes and row["subject_code"] in subject_codes
    ]
    report["coprimary_attribution"] = [
        row for row in report["coprimary_attribution"] if row["subject__code"] in subject_codes
    ]
    return report


def semester_week_options(semester) -> list[dict]:
    """Return ordered week choices (Week 1..N) for a semester dropdown."""
    calendar = AcademicCalendar.objects.filter(semester=semester).first()
    if calendar is None:
        return []
    first_monday = week_start_monday(calendar.start_date)
    last_monday = week_start_monday(calendar.end_date)
    slot_weeks = set(
        week_start_monday(d)
        for d in ScheduleSlot.objects.filter(semester=semester).values_list("date", flat=True).distinct()
    )
    if slot_weeks:
        last_monday = max(last_monday, max(slot_weeks))
    options = []
    cur = first_monday
    w_num = 1
    while cur <= last_monday:
        end = cur + timedelta(days=4)
        options.append(
            {
                "number": w_num,
                "start": cur,
                "end": end,
                "iso": cur.isoformat(),
                "has_slots": cur in slot_weeks,
            }
        )
        cur += timedelta(days=7)
        w_num += 1
    return options


def ojt_grid_context(*, user, semester, start_week=None, view_mode: str = "3weeks") -> dict:
    """Build dedicated OJT (4:00–6:00 PM, A1–A5) schedule context."""
    calendar = AcademicCalendar.objects.filter(semester=semester).first()
    ojt_sections = list(
        Section.objects.filter(semester=semester, is_active=True, section_type=Section.SectionType.OJT)
        .select_related("default_room")
        .order_by("code")
    )
    ojt_bells = list(
        calendar.bell_slots.filter(start_minute__gte=16 * 60).order_by("start_minute")
    ) if calendar is not None else []
    working = set(calendar.working_weekdays) if calendar is not None else set(range(5))

    if calendar is not None:
        cal_first = week_start_monday(calendar.start_date)
        cal_last = week_start_monday(calendar.end_date)
        if view_mode == "all":
            first_monday, last_monday = cal_first, cal_last
        elif view_mode == "matrix" and start_week is not None:
            first_monday = last_monday = week_start_monday(start_week)
        else:
            center = week_start_monday(start_week or calendar.start_date)
            first_monday = center - timedelta(days=7)
            last_monday = center + timedelta(days=7)
        holiday_map = {
            row.date: row.name
            for row in Holiday.objects.filter(
                calendar=calendar,
                date__gte=first_monday,
                date__lte=last_monday + timedelta(days=4),
            )
        }
    else:
        first_monday = last_monday = None
        holiday_map = {}

    slots = list(
        scope_slots(
            user,
            base_slot_queryset().filter(
                semester=semester,
                section__section_type=Section.SectionType.OJT,
                date__gte=first_monday,
                date__lte=last_monday + timedelta(days=4),
            ),
        ).order_by("date", "start_minute", "section__code")
    ) if (first_monday and last_monday) else []

    OJT_TRACK_LABELS = {
        0: "DSA",
        1: "System Design",
        2: "Computer Fundamentals",
        3: "Project Evaluation",
        4: "Communication Session",
    }

    by_cell: dict[tuple, list] = defaultdict(list)
    legend_map: dict[int, dict] = {}
    _ojt_mentor_ids = sorted({s.assigned_mentor_id for s in slots if s.assigned_mentor_id})
    _ojt_color_map = {mid: idx for idx, mid in enumerate(_ojt_mentor_ids)}
    for slot in slots:
        if slot.assigned_mentor_id:
            slot.mentor_color_idx = _ojt_color_map[slot.assigned_mentor_id]
        if slot.status == ScheduleSlot.Status.CANCELLED_BY_EVENT:
            continue
        by_cell[(slot.date, slot.section_id, slot.bell_slot_id)].append(slot)
        if slot.assigned_mentor_id and slot.assigned_mentor_id not in legend_map:
            legend_map[slot.assigned_mentor_id] = {
                "code": slot.assigned_mentor.full_name,
                "name": slot.subject.code if slot.subject_id else "",
                "sample": slot,
            }

    weeks = []
    if first_monday and last_monday:
        cur = first_monday
        w_num = 1
        while cur <= last_monday:
            days = week_days(cur)
            day_headers = [
                {
                    "day": d,
                    "track": OJT_TRACK_LABELS.get(d.weekday(), ""),
                    "holiday_name": holiday_map.get(d, ""),
                }
                for d in days
            ]
            rows = []
            for bell in ojt_bells:
                matrix_cells = []
                for d in days:
                    closed = d.weekday() not in working or d in holiday_map
                    hname = holiday_map.get(d, "")
                    for s_idx, sec in enumerate(ojt_sections):
                        matrix_cells.append(
                            {
                                "day": d,
                                "section": sec,
                                "day_start": s_idx == 0,
                                "closed": closed,
                                "holiday_name": hname,
                                "slots": by_cell.get((d, sec.pk, bell.pk), []),
                            }
                        )
                rows.append({"bell": bell, "matrix_cells": matrix_cells})
            w_count = sum(1 for s in slots if cur <= s.date <= cur + timedelta(days=4))
            weeks.append(
                {
                    "week_number": w_num,
                    "week_start": cur,
                    "week_end": cur + timedelta(days=4),
                    "days": days,
                    "day_headers": day_headers,
                    "rows": rows,
                    "slot_count": w_count,
                }
            )
            cur += timedelta(days=7)
            w_num += 1

    center_base = week_start_monday(start_week) if start_week else first_monday
    return {
        "semester": semester,
        "sections": ojt_sections,
        "view_mode": view_mode,
        "week_start": first_monday,
        "week_end": last_monday + timedelta(days=4) if last_monday else None,
        "prev_week": (center_base - timedelta(days=7)) if center_base else None,
        "next_week": (center_base + timedelta(days=7)) if center_base else None,
        "weeks": weeks,
        "matrix_colspan": max(1, 5 * max(1, len(ojt_sections))),
        "subject_legend": sorted(legend_map.values(), key=lambda x: x["code"]),
        "slot_count": len(slots),
        "can_operate": user.is_ops_or_admin,
        "track_labels": OJT_TRACK_LABELS,
    }


def semester_slot_counts(semester) -> dict:
    rows = (
        ScheduleSlot.objects.filter(semester=semester)
        .values("status")
        .annotate(total=Count("id"))
        .order_by("status")
    )
    return {row["status"]: row["total"] for row in rows}
