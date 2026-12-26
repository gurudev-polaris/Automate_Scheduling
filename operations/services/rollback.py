from __future__ import annotations

import uuid
from datetime import date, time
from decimal import Decimal

from django.db import transaction

from academics.models import AcademicCalendar, Holiday, Semester
from accounts.models import User
from accounts.permissions import require_service_role
from operations.services.guards import ScheduleOperationError
from operations.audit import record_audit_log
from scheduling.models import ScheduleSlot, ScheduleSnapshot, SlotTopicAllocation

MAX_SNAPSHOTS_PER_SEMESTER = 15


def _slot_to_dict(s: ScheduleSlot) -> dict:
    return {
        "old_id": s.pk,
        "date": s.date.isoformat(),
        "bell_slot_id": s.bell_slot_id,
        "slot_index": s.slot_index,
        "start_time": s.start_time.strftime("%H:%M:%S"),
        "end_time": s.end_time.strftime("%H:%M:%S"),
        "start_minute": s.start_minute,
        "end_minute": s.end_minute,
        "duration_weight": str(s.duration_weight),
        "section_id": s.section_id,
        "subject_id": s.subject_id,
        "faculty_mapping_id": s.faculty_mapping_id,
        "assigned_mentor_id": s.assigned_mentor_id,
        "mentor_assignment_role": s.mentor_assignment_role,
        "room_id": s.room_id,
        "status": s.status,
        "event_override_id": s.event_override_id,
        "cancelled_by_event_id": s.cancelled_by_event_id,
        "merged_into_old_id": s.merged_into_slot_id,
        "sync_batch_id": str(s.sync_batch_id) if s.sync_batch_id else None,
        "notes": s.notes or "",
    }


def _parse_time(val: str) -> time:
    parts = [int(p) for p in val.split(":")]
    return time(parts[0], parts[1], parts[2] if len(parts) > 2 else 0)


def capture_undo_snapshot(
    semester: Semester,
    *,
    actor=None,
    label: str = "Manual change",
    snapshot_type: str = ScheduleSnapshot.SnapshotType.PRE_EVENT,
    kind: str = "UNDO_FULL",
    clear_redo: bool = True,
) -> ScheduleSnapshot:
    """Capture a full restorable snapshot of all slots & allocations for a semester."""
    if kind == "UNDO_FULL" and clear_redo:
        ScheduleSnapshot.objects.filter(semester=semester, payload__kind="REDO_FULL").delete()

    slots_qs = (
        ScheduleSlot.objects.filter(semester=semester)
        .order_by("id")
        .values(
            "id",
            "date",
            "bell_slot_id",
            "slot_index",
            "start_time",
            "end_time",
            "start_minute",
            "end_minute",
            "duration_weight",
            "section_id",
            "subject_id",
            "faculty_mapping_id",
            "assigned_mentor_id",
            "mentor_assignment_role",
            "room_id",
            "status",
            "event_override_id",
            "cancelled_by_event_id",
            "merged_into_slot_id",
            "sync_batch_id",
            "notes",
        )
    )
    slots_payload = [
        {
            "old_id": s["id"],
            "date": s["date"].isoformat(),
            "bell_slot_id": s["bell_slot_id"],
            "slot_index": s["slot_index"],
            "start_time": s["start_time"].strftime("%H:%M:%S"),
            "end_time": s["end_time"].strftime("%H:%M:%S"),
            "start_minute": s["start_minute"],
            "end_minute": s["end_minute"],
            "duration_weight": str(s["duration_weight"]),
            "section_id": s["section_id"],
            "subject_id": s["subject_id"],
            "faculty_mapping_id": s["faculty_mapping_id"],
            "assigned_mentor_id": s["assigned_mentor_id"],
            "mentor_assignment_role": s["mentor_assignment_role"],
            "room_id": s["room_id"],
            "status": s["status"],
            "event_override_id": s["event_override_id"],
            "cancelled_by_event_id": s["cancelled_by_event_id"],
            "merged_into_old_id": s["merged_into_slot_id"],
            "sync_batch_id": str(s["sync_batch_id"]) if s["sync_batch_id"] else None,
            "notes": s["notes"] or "",
        }
        for s in slots_qs
    ]
    allocs = list(
        SlotTopicAllocation.objects.filter(schedule_slot__semester=semester).values(
            "schedule_slot_id",
            "syllabus_node_id",
            "allocated_weight",
            "sequence_in_slot",
            "part_index",
            "part_total",
            "is_delivered",
        )
    )
    cal = AcademicCalendar.objects.filter(semester=semester).only("id", "end_date").first()
    holidays_payload = (
        [
            {
                "date": h["date"].isoformat(),
                "name": h["name"],
                "holiday_type": h["holiday_type"],
            }
            for h in Holiday.objects.filter(calendar=cal).values("date", "name", "holiday_type")
        ]
        if cal
        else None
    )
    payload = {
        "kind": kind,
        "label": label,
        "calendar_end_date": cal.end_date.isoformat() if cal else None,
        "holidays": holidays_payload,
        "slots": slots_payload,
        "allocations": [
            {
                "old_slot_id": a["schedule_slot_id"],
                "syllabus_node_id": a["syllabus_node_id"],
                "allocated_weight": str(a["allocated_weight"]),
                "sequence_in_slot": a["sequence_in_slot"],
                "part_index": a["part_index"],
                "part_total": a["part_total"],
                "is_delivered": a["is_delivered"],
            }
            for a in allocs
        ],
    }
    snap = ScheduleSnapshot.objects.create(
        semester=semester,
        snapshot_type=snapshot_type,
        version=semester.schedule_version,
        created_by=actor if getattr(actor, "is_authenticated", False) else None,
        payload=payload,
    )

    # Keep only the latest MAX_SNAPSHOTS_PER_SEMESTER snapshots of this kind per semester.
    old_ids = list(
        ScheduleSnapshot.objects.filter(semester=semester, payload__kind=kind)
        .order_by("-created_at", "-id")
        .values_list("id", flat=True)[MAX_SNAPSHOTS_PER_SEMESTER:]
    )
    if old_ids:
        ScheduleSnapshot.objects.filter(id__in=old_ids).delete()
    return snap


def _apply_snapshot_payload(semester: Semester, data: dict) -> tuple[int, int]:
    saved_slots = data.get("slots", [])
    saved_allocs = data.get("allocations", [])

    # Delete merged guest slots first to respect merged_into_slot=PROTECT
    ScheduleSlot.objects.filter(semester=semester, merged_into_slot__isnull=False).delete()
    ScheduleSlot.objects.filter(semester=semester).delete()

    # Pass 1: recreate non-merged host/normal slots
    old_to_new: dict[int, int] = {}
    host_rows = [s for s in saved_slots if not s.get("merged_into_old_id")]
    guest_rows = [s for s in saved_slots if s.get("merged_into_old_id")]

    for s in host_rows:
        obj = ScheduleSlot.objects.create(
            semester=semester,
            date=date.fromisoformat(s["date"]),
            bell_slot_id=s["bell_slot_id"],
            slot_index=s["slot_index"],
            start_time=_parse_time(s["start_time"]),
            end_time=_parse_time(s["end_time"]),
            start_minute=s["start_minute"],
            end_minute=s["end_minute"],
            duration_weight=Decimal(s["duration_weight"]),
            section_id=s["section_id"],
            subject_id=s["subject_id"],
            faculty_mapping_id=s["faculty_mapping_id"],
            assigned_mentor_id=s["assigned_mentor_id"],
            mentor_assignment_role=s["mentor_assignment_role"],
            room_id=s["room_id"],
            status=s["status"],
            event_override_id=s.get("event_override_id"),
            cancelled_by_event_id=s.get("cancelled_by_event_id"),
            sync_batch_id=uuid.UUID(s["sync_batch_id"]) if s.get("sync_batch_id") else None,
            notes=s.get("notes") or "",
        )
        old_to_new[s["old_id"]] = obj.pk

    # Pass 2: recreate merged guest slots pointing to restored host IDs
    for s in guest_rows:
        new_host_id = old_to_new.get(s["merged_into_old_id"])
        obj = ScheduleSlot.objects.create(
            semester=semester,
            date=date.fromisoformat(s["date"]),
            bell_slot_id=s["bell_slot_id"],
            slot_index=s["slot_index"],
            start_time=_parse_time(s["start_time"]),
            end_time=_parse_time(s["end_time"]),
            start_minute=s["start_minute"],
            end_minute=s["end_minute"],
            duration_weight=Decimal(s["duration_weight"]),
            section_id=s["section_id"],
            subject_id=s["subject_id"],
            faculty_mapping_id=s["faculty_mapping_id"],
            assigned_mentor_id=s["assigned_mentor_id"],
            mentor_assignment_role=s["mentor_assignment_role"],
            room_id=s["room_id"],
            status=s["status"],
            event_override_id=s.get("event_override_id"),
            cancelled_by_event_id=s.get("cancelled_by_event_id"),
            merged_into_slot_id=new_host_id,
            sync_batch_id=uuid.UUID(s["sync_batch_id"]) if s.get("sync_batch_id") else None,
            notes=s.get("notes") or "",
        )
        old_to_new[s["old_id"]] = obj.pk

    # Restore topic allocations
    alloc_objs = [
        SlotTopicAllocation(
            schedule_slot_id=old_to_new[a["old_slot_id"]],
            syllabus_node_id=a["syllabus_node_id"],
            allocated_weight=Decimal(a["allocated_weight"]),
            sequence_in_slot=a["sequence_in_slot"],
            part_index=a["part_index"],
            part_total=a["part_total"],
            is_delivered=a.get("is_delivered", False),
        )
        for a in saved_allocs
        if a["old_slot_id"] in old_to_new
    ]
    if alloc_objs:
        SlotTopicAllocation.objects.bulk_create(alloc_objs, batch_size=500)

    # Restore calendar end_date and holidays if saved in this snapshot
    cal = AcademicCalendar.objects.filter(semester=semester).first()
    if cal:
        saved_end = data.get("calendar_end_date")
        if saved_end and cal.end_date.isoformat() != saved_end:
            cal.end_date = date.fromisoformat(saved_end)
            cal.save(update_fields=["end_date"])
        if data.get("holidays") is not None:
            Holiday.objects.filter(calendar=cal).delete()
            Holiday.objects.bulk_create(
                [
                    Holiday(
                        calendar=cal,
                        date=date.fromisoformat(h["date"]),
                        name=h["name"],
                        holiday_type=h["holiday_type"],
                    )
                    for h in data["holidays"]
                ]
            )

    return len(old_to_new), len(alloc_objs)


def rollback_semester_to_snapshot(
    *,
    semester: Semester,
    actor,
    snapshot_id: int | None = None,
) -> dict:
    """Undo: restore a semester's timetable back to a saved UNDO_FULL snapshot and push current state to REDO_FULL."""
    if actor is not None:
        require_service_role(
            actor,
            (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
            entity_type="Semester",
            entity_id=str(semester.pk),
        )

    qs = ScheduleSnapshot.objects.filter(semester=semester, payload__kind="UNDO_FULL")
    snap = qs.filter(pk=snapshot_id).first() if snapshot_id is not None else qs.order_by("-created_at", "-id").first()
    if snap is None:
        raise ScheduleOperationError(
            f"No previous snapshot available to undo for {semester.label}."
        )

    data = snap.payload
    label = data.get("label") or snap.snapshot_type

    with transaction.atomic():
        # Save current state onto the REDO stack before rolling back
        capture_undo_snapshot(
            semester,
            actor=actor,
            label=label,
            kind="REDO_FULL",
            clear_redo=False,
        )
        restored_slots, restored_allocs = _apply_snapshot_payload(semester, data)

        # Remove this snapshot (and any newer ones if jumping back multiple steps)
        ScheduleSnapshot.objects.filter(
            semester=semester,
            payload__kind="UNDO_FULL",
            created_at__gte=snap.created_at,
        ).delete()

        record_audit_log(
            actor=actor,
            action="ROLLBACK_SNAPSHOT",
            entity_type="Semester",
            entity_id=str(semester.pk),
            old_value={"snapshot_id": snap.pk, "label": label},
            new_value={"restored_slots": restored_slots, "restored_allocations": restored_allocs},
            reason=f"Undid change / rolled back timetable to state before: {label}",
        )

    return {
        "label": label,
        "restored_slots": restored_slots,
        "restored_allocations": restored_allocs,
    }


def redo_semester_snapshot(
    *,
    semester: Semester,
    actor,
) -> dict:
    """Redo: re-apply the most recently undone REDO_FULL snapshot and push current state back onto UNDO_FULL."""
    if actor is not None:
        require_service_role(
            actor,
            (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
            entity_type="Semester",
            entity_id=str(semester.pk),
        )

    snap = (
        ScheduleSnapshot.objects.filter(semester=semester, payload__kind="REDO_FULL")
        .order_by("-created_at", "-id")
        .first()
    )
    if snap is None:
        raise ScheduleOperationError(
            f"Nothing to redo for {semester.label}."
        )

    data = snap.payload
    label = data.get("label") or snap.snapshot_type

    with transaction.atomic():
        # Push current state back onto UNDO stack without wiping remaining REDO stack
        capture_undo_snapshot(
            semester,
            actor=actor,
            label=label,
            kind="UNDO_FULL",
            clear_redo=False,
        )
        restored_slots, restored_allocs = _apply_snapshot_payload(semester, data)
        snap.delete()

        record_audit_log(
            actor=actor,
            action="REDO_SNAPSHOT",
            entity_type="Semester",
            entity_id=str(semester.pk),
            old_value={"snapshot_id": snap.pk, "label": label},
            new_value={"restored_slots": restored_slots, "restored_allocations": restored_allocs},
            reason=f"Redid change: {label}",
        )

    return {
        "label": label,
        "restored_slots": restored_slots,
        "restored_allocations": restored_allocs,
    }
