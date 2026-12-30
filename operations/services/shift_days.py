"""Ripple-shift future schedule days forward to free up single or multiple dates (e.g. exams/holidays)."""

from datetime import date, timedelta

from django.db import transaction

from academics.models import AcademicCalendar, Holiday, Semester
from operations.models import AuditLog, EventOverride
from operations.services.guards import ScheduleOperationError
from operations.services.rollback import capture_undo_snapshot
from scheduling.models import ScheduleSlot

MOVABLE_STATUSES = (
    ScheduleSlot.Status.PLANNED,
    ScheduleSlot.Status.PENDING_SPLIT,
    ScheduleSlot.Status.EVENT,
    ScheduleSlot.Status.MERGED,
)


def _working_weekdays(calendar: AcademicCalendar) -> set[int]:
    """Return Python weekday ints (0=Mon..6=Sun) configured on the calendar."""
    raw = calendar.working_weekdays or [0, 1, 2, 3, 4]
    out = set()
    for item in raw:
        try:
            out.add(int(item))
        except (TypeError, ValueError):
            continue
    return out or {0, 1, 2, 3, 4}


def _next_working_days(start: date, count: int, working: set[int], holiday_dates: set[date]) -> list[date]:
    """Return `count` working non-holiday dates starting at or after `start`."""
    out = []
    cur = start
    while len(out) < count:
        if cur.weekday() in working and cur not in holiday_dates:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def shift_days_forward(
    *,
    semester: Semester,
    start_date: date,
    end_date: date,
    label: str = "",
    mark_as_holiday: bool = False,
    holiday_type: str = Holiday.HolidayType.EXAM,
    actor=None,
) -> dict:
    """Free every working day in [start_date, end_date] and ripple-shift all slots >= start_date forward.

    Each scheduled working day `w_i` (starting from the first working day >= start_date)
    moves to `w_{i + N}`, where `N` is the number of working non-holiday days in [start_date, end_date].
    Both main and OJT slots in the semester move together so schedules stay synchronized.
    """
    if end_date < start_date:
        raise ScheduleOperationError("End date cannot be before start date.")

    calendar = AcademicCalendar.objects.filter(semester=semester).first()
    if calendar is None:
        raise ScheduleOperationError(f"No academic calendar configured for {semester.label}.")

    working = _working_weekdays(calendar)
    existing_holidays = set(
        Holiday.objects.filter(calendar=calendar).values_list("date", flat=True)
    )

    # Collect working non-holiday dates inside [start_date, end_date], plus any date in the
    # range that actually has movable slots (e.g. an EVENT scheduled on a holiday/weekend).
    range_slot_dates = set(
        ScheduleSlot.objects.filter(
            semester=semester,
            date__range=(start_date, end_date),
            status__in=MOVABLE_STATUSES,
        ).values_list("date", flat=True)
    )
    blocked_working: list[date] = []
    cur = start_date
    while cur <= end_date:
        if (cur.weekday() in working and cur not in existing_holidays) or cur in range_slot_dates:
            blocked_working.append(cur)
        cur += timedelta(days=1)

    if not blocked_working:
        raise ScheduleOperationError(
            "No working days found in the selected date range (all selected dates are weekends or existing holidays)."
        )

    shift_count = len(blocked_working)

    # Find every distinct scheduled date >= start_date that has movable slots.
    movable_qs = ScheduleSlot.objects.filter(
        semester=semester,
        date__gte=start_date,
        status__in=MOVABLE_STATUSES,
    )
    total_slots = movable_qs.count()

    # Capture an undo snapshot before mutating anything.
    desc = f"Shift days {start_date.strftime('%d %b')}–{end_date.strftime('%d %b')} ({shift_count} working day(s))"
    if label:
        desc = f"{label}: {desc}"
    capture_undo_snapshot(semester, actor=actor, label=f"Before {desc}")

    # Build the continuous working-day sequence from start_date onward long enough
    # to cover every existing slot date shifted by `shift_count` working days.
    all_old_dates = sorted(set(movable_qs.values_list("date", flat=True)))
    date_map: dict[date, date] = {}
    if all_old_dates:
        max_old = all_old_dates[-1]
        # Count working days up to max_old to size the sequence.
        seq: list[date] = []
        cursor = start_date
        while cursor <= max_old:
            if cursor.weekday() in working and cursor not in existing_holidays:
                seq.append(cursor)
            cursor += timedelta(days=1)
        # Ensure any movable slots sitting on a non-working date are still mapped safely.
        extra_needed = shift_count + len([d for d in all_old_dates if d not in seq]) + 2
        seq.extend(_next_working_days(cursor, extra_needed, working, existing_holidays))

        idx_by_date = {d: i for i, d in enumerate(seq)}
        next_extra_idx = len([d for d in seq if d <= max_old])
        for old_d in all_old_dates:
            if old_d in idx_by_date:
                date_map[old_d] = seq[idx_by_date[old_d] + shift_count]
            else:
                date_map[old_d] = seq[next_extra_idx + shift_count]
                next_extra_idx += 1

    moved_count = 0
    extended_to = None
    holidays_created = 0

    with transaction.atomic():
        # Move dates strictly from latest -> earliest so active unique constraints
        # and overlap triggers never collide mid-shift.
        for old_d in sorted(date_map.keys(), reverse=True):
            new_d = date_map[old_d]
            if new_d == old_d:
                continue
            # Clear any empty FREE placeholder on target (section, start_minute) where a real class is landing.
            from django.db.models import Q

            moving_keys = list(
                ScheduleSlot.objects.filter(
                    semester=semester,
                    date=old_d,
                    status__in=MOVABLE_STATUSES,
                ).values_list("section_id", "start_minute")
            )
            if moving_keys:
                key_q = Q()
                for sec_id, s_min in moving_keys:
                    key_q |= Q(section_id=sec_id, start_minute=s_min)
                ScheduleSlot.objects.filter(
                    key_q,
                    semester=semester,
                    date=new_d,
                    status=ScheduleSlot.Status.FREE,
                ).delete()
            # Track any EventOverride records on old_d so their dates move in sync.
            moved_event_ids = list(
                ScheduleSlot.objects.filter(
                    semester=semester,
                    date=old_d,
                    status=ScheduleSlot.Status.EVENT,
                    event_override__isnull=False,
                ).values_list("event_override_id", flat=True).distinct()
            )
            updated = (
                ScheduleSlot.objects.filter(
                    semester=semester,
                    date=old_d,
                    status__in=MOVABLE_STATUSES,
                ).update(date=new_d)
            )
            if moved_event_ids:
                EventOverride.objects.filter(pk__in=moved_event_ids, date=old_d).update(
                    date=new_d,
                    end_date=new_d,
                )
            moved_count += updated

        # Extend calendar end_date automatically if shifted classes pass the old end_date.
        if date_map:
            new_max = max(date_map.values())
            if new_max > calendar.end_date:
                calendar.end_date = new_max
                calendar.save(update_fields=["end_date", "updated_at"])
                extended_to = new_max

        # Optionally mark the blocked range as Holiday / Exam records.
        if mark_as_holiday:
            clean_label = (label or "Blocked Day").strip() or "Blocked Day"
            valid_types = {c[0] for c in Holiday.HolidayType.choices}
            h_type = holiday_type if holiday_type in valid_types else Holiday.HolidayType.EXAM
            cur = start_date
            while cur <= end_date:
                _, created = Holiday.objects.get_or_create(
                    calendar=calendar,
                    date=cur,
                    defaults={"name": clean_label, "holiday_type": h_type},
                )
                if created:
                    holidays_created += 1
                cur += timedelta(days=1)

        actor_label = (
            getattr(actor, "full_name", "") or getattr(actor, "email", "") or "System"
        )
        AuditLog.objects.create(
            actor=actor if getattr(actor, "is_authenticated", False) else None,
            actor_label=actor_label,
            role=getattr(actor, "role", ""),
            action="SHIFT_DAYS",
            entity_type="Semester",
            entity_id=str(semester.pk),
            old_value={
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "working_days_blocked": shift_count,
            },
            new_value={
                "label": label or "Free / Blocked Days",
                "moved_slots": moved_count,
                "mark_as_holiday": mark_as_holiday,
                "holidays_created": holidays_created,
                "extended_to": extended_to.isoformat() if extended_to else None,
                "sample_moves": [
                    {"from": k.isoformat(), "to": v.isoformat()}
                    for k, v in sorted(date_map.items())[:10]
                ],
            },
        )

    return {
        "start_date": start_date,
        "end_date": end_date,
        "working_days_blocked": shift_count,
        "moved_slots": moved_count,
        "total_slots_seen": total_slots,
        "holidays_created": holidays_created,
        "extended_to": extended_to,
        "sample_moves": sorted(date_map.items())[:5],
    }
