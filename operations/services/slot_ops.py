from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction

from academics.models import AcademicCalendar, BellSlot, Holiday, Section, Semester
from accounts.models import User
from accounts.permissions import require_service_role
from core.db import lock_rows
from operations.audit import record_audit_log
from operations.models import EventOverride
from scheduling.models import ScheduleSlot, SlotTopicAllocation

from .guards import (
    ConflictError,
    ScheduleOperationError,
    assert_slot_mutable,
)

ZERO = Decimal("0.00")


@dataclass
class ExtendedCalendarInfo:
    extended_from: date
    extended_to: date
    created_slot_ids: list[int] = field(default_factory=list)


def mark_slot_free(
    slot: ScheduleSlot,
    *,
    actor,
    reason: str = "",
    now: datetime | None = None,
) -> ScheduleSlot:
    """Release a planned/pending-split slot as FREE (e.g. syllabus completed early)."""
    if actor is not None:
        require_service_role(
            actor,
            (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
            entity_type="ScheduleSlot",
            entity_id=str(slot.pk),
        )
    with transaction.atomic():
        slot = lock_rows(
            ScheduleSlot.objects.filter(pk=slot.pk).select_related("section", "subject", "assigned_mentor", "room")
        ).get()
        if slot.status not in {ScheduleSlot.Status.PLANNED, ScheduleSlot.Status.PENDING_SPLIT}:
            raise ScheduleOperationError(f"Only PLANNED or PENDING_SPLIT slots can be marked free (got {slot.status}).")
        assert_slot_mutable(slot, now=now)

        old_value = {
            "status": slot.status,
            "subject": slot.subject.code if slot.subject_id else None,
            "mentor": slot.assigned_mentor.full_name if slot.assigned_mentor_id else None,
            "room": slot.room.code if slot.room_id else None,
            "topics": list(slot.allocations.values_list("syllabus_node__code", flat=True)),
        }

        slot.allocations.filter(is_delivered=False).delete()
        slot.subject = None
        slot.faculty_mapping = None
        slot.assigned_mentor = None
        slot.mentor_assignment_role = ScheduleSlot.AssignmentRole.NONE
        slot.room = None
        slot.status = ScheduleSlot.Status.FREE
        slot.notes = reason.strip() or "Free slot (released)"
        slot.version += 1
        slot.save()

        record_audit_log(
            actor=actor,
            action="MARK_SLOT_FREE",
            entity_type="ScheduleSlot",
            entity_id=str(slot.pk),
            old_value=old_value,
            new_value={"status": slot.status, "notes": slot.notes},
            reason=reason.strip() or "Syllabus completed early / slot released.",
        )
    return slot


def pull_next_lecture_into_free_slot(
    free_slot: ScheduleSlot,
    *,
    actor,
    subject_id: int | None = None,
    now: datetime | None = None,
) -> tuple[ScheduleSlot, ScheduleSlot]:
    """Pull the next future PLANNED/PENDING_SPLIT slot of the same section into a FREE slot."""
    if actor is not None:
        require_service_role(
            actor,
            (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
            entity_type="ScheduleSlot",
            entity_id=str(free_slot.pk),
        )
    with transaction.atomic():
        free_slot = lock_rows(ScheduleSlot.objects.filter(pk=free_slot.pk).select_related("section")).get()
        if free_slot.status != ScheduleSlot.Status.FREE:
            raise ScheduleOperationError("Target slot must be a FREE slot.")
        assert_slot_mutable(free_slot, now=now)

        qs = (
            ScheduleSlot.objects.filter(
                semester=free_slot.semester,
                section=free_slot.section,
                status__in=[ScheduleSlot.Status.PLANNED, ScheduleSlot.Status.PENDING_SPLIT],
                merged_into_slot__isnull=True,
            )
            .exclude(pk=free_slot.pk)
            .select_related("subject", "assigned_mentor", "room")
            .order_by("date", "start_minute", "pk")
        )
        # Prefer slots strictly after free_slot
        after_qs = qs.filter(date__gt=free_slot.date) | qs.filter(
            date=free_slot.date, start_minute__gt=free_slot.start_minute
        )
        if subject_id:
            after_qs = after_qs.filter(subject_id=subject_id)
        source_slot = after_qs.first()
        if source_slot is None:
            raise ScheduleOperationError("No upcoming lecture found to pull forward into this free slot.")

        source_slot = lock_rows(ScheduleSlot.objects.filter(pk=source_slot.pk)).get()
        assert_slot_mutable(source_slot, now=now)

        return move_or_swap_slot(source_slot, free_slot, actor=actor, now=now)


def move_or_swap_slot(
    source_slot: ScheduleSlot,
    target_slot: ScheduleSlot,
    *,
    actor,
    require_free_target: bool = False,
    now: datetime | None = None,
) -> tuple[ScheduleSlot, ScheduleSlot]:
    """Drag-and-drop move (into FREE) or swap (between two PLANNED/PENDING_SPLIT slots) safely."""
    if actor is not None:
        require_service_role(
            actor,
            (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
            entity_type="ScheduleSlot",
            entity_id=str(source_slot.pk),
        )
    if source_slot.pk == target_slot.pk:
        raise ScheduleOperationError("Cannot move a slot onto itself.")

    allowed = {
        ScheduleSlot.Status.PLANNED,
        ScheduleSlot.Status.PENDING_SPLIT,
        ScheduleSlot.Status.FREE,
    }
    with transaction.atomic():
        ids = sorted([source_slot.pk, target_slot.pk])
        locked = {
            s.pk: s
            for s in lock_rows(
                ScheduleSlot.objects.filter(pk__in=ids).select_related("section", "subject", "assigned_mentor", "room")
            )
        }
        src = locked[source_slot.pk]
        tgt = locked[target_slot.pk]

        if src.status not in {ScheduleSlot.Status.PLANNED, ScheduleSlot.Status.PENDING_SPLIT}:
            raise ScheduleOperationError(f"Only PLANNED or PENDING_SPLIT slots can be dragged (got {src.status}).")
        if require_free_target and tgt.status != ScheduleSlot.Status.FREE:
            label = tgt.subject.code if tgt.subject_id else (tgt.notes or tgt.status)
            raise ConflictError(
                f"Cannot drop here — {label} is already scheduled on {tgt.date.strftime('%a %d %b')} "
                f"({tgt.start_time.strftime('%H:%M')}–{tgt.end_time.strftime('%H:%M')}). "
                f"Please mark that slot as Free first."
            )
        if tgt.status not in allowed:
            raise ScheduleOperationError(f"Cannot drop onto a {tgt.status} slot.")
        if src.semester_id != tgt.semester_id:
            raise ScheduleOperationError("Cannot swap slots across different semesters.")
        assert_slot_mutable(src, now=now)
        assert_slot_mutable(tgt, now=now)

        # Snapshot allocations & payload for both slots
        src_allocs = list(src.allocations.filter(is_delivered=False))
        tgt_allocs = list(tgt.allocations.filter(is_delivered=False))

        src_payload = {
            "subject_id": src.subject_id,
            "faculty_mapping_id": src.faculty_mapping_id,
            "assigned_mentor_id": src.assigned_mentor_id,
            "mentor_assignment_role": src.mentor_assignment_role,
            "room_id": src.room_id,
            "status": src.status,
            "notes": src.notes,
        }
        tgt_payload = {
            "subject_id": tgt.subject_id,
            "faculty_mapping_id": tgt.faculty_mapping_id,
            "assigned_mentor_id": tgt.assigned_mentor_id,
            "mentor_assignment_role": tgt.mentor_assignment_role,
            "room_id": tgt.room_id,
            "status": tgt.status,
            "notes": tgt.notes,
        }

        old_summary = {
            "source_slot": src.pk,
            "source_date": src.date.isoformat(),
            "source_subject": src.subject.code if src.subject_id else None,
            "target_slot": tgt.pk,
            "target_date": tgt.date.isoformat(),
            "target_subject": tgt.subject.code if tgt.subject_id else None,
        }

        # Park both slots as FREE first so SQLite mentor/room overlap triggers never false-positive during swap
        src.status = ScheduleSlot.Status.FREE
        src.assigned_mentor_id = None
        src.room_id = None
        src.save(update_fields=["status", "assigned_mentor", "room"])

        tgt.status = ScheduleSlot.Status.FREE
        tgt.assigned_mentor_id = None
        tgt.room_id = None
        tgt.save(update_fields=["status", "assigned_mentor", "room"])

        try:
            for field_name, val in tgt_payload.items():
                setattr(src, field_name, val)
            src.version += 1
            src.save()

            for field_name, val in src_payload.items():
                setattr(tgt, field_name, val)
            tgt.version += 1
            tgt.save()
        except IntegrityError as exc:
            raise ConflictError(f"Move/swap blocked by mentor or room conflict: {exc}") from exc

        # Swap allocations cleanly (delete & bulk_create avoids UNIQUE(slot, sequence_in_slot) collisions)
        alloc_ids = [a.pk for a in src_allocs] + [a.pk for a in tgt_allocs]
        if alloc_ids:
            SlotTopicAllocation.objects.filter(pk__in=alloc_ids).delete()
        new_allocs = [
            SlotTopicAllocation(
                schedule_slot=tgt,
                syllabus_node_id=a.syllabus_node_id,
                allocated_weight=a.allocated_weight,
                sequence_in_slot=a.sequence_in_slot,
                part_index=a.part_index,
                part_total=a.part_total,
                is_delivered=False,
            )
            for a in src_allocs
        ] + [
            SlotTopicAllocation(
                schedule_slot=src,
                syllabus_node_id=a.syllabus_node_id,
                allocated_weight=a.allocated_weight,
                sequence_in_slot=a.sequence_in_slot,
                part_index=a.part_index,
                part_total=a.part_total,
                is_delivered=False,
            )
            for a in tgt_allocs
        ]
        if new_allocs:
            SlotTopicAllocation.objects.bulk_create(new_allocs)

        # Carry any merged guest sections along with their moved host slot!
        moved_guests = _move_merged_guests(host_before=src, host_after=tgt, actor=actor)

        record_audit_log(
            actor=actor,
            action="MOVE_OR_SWAP_SLOT",
            entity_type="ScheduleSlot",
            entity_id=str(tgt.pk),
            old_value=old_summary,
            new_value={
                "source_slot": src.pk,
                "source_status": src.status,
                "target_slot": tgt.pk,
                "target_status": tgt.status,
                "moved_merged_guests": moved_guests,
            },
            reason="Drag-and-drop reschedule / pull forward.",
        )
    return src, tgt


def _move_merged_guests(*, host_before: ScheduleSlot, host_after: ScheduleSlot, actor) -> list[int]:
    """Move all MERGED guest slots attached to host_before to match host_after's date/time."""
    guests = list(
        ScheduleSlot.objects.filter(
            merged_into_slot=host_before,
            status=ScheduleSlot.Status.MERGED,
        ).select_related("section", "subject")
    )
    moved_ids: list[int] = []
    for g in guests:
        existing_at_dest = (
            ScheduleSlot.objects.filter(
                section_id=g.section_id,
                date=host_after.date,
                start_minute__lt=host_after.end_minute,
                end_minute__gt=host_after.start_minute,
            )
            .exclude(pk=g.pk)
            .exclude(status=ScheduleSlot.Status.CANCELLED_BY_EVENT)
            .first()
        )
        if existing_at_dest is not None:
            if existing_at_dest.status != ScheduleSlot.Status.FREE:
                label = existing_at_dest.subject.code if existing_at_dest.subject_id else existing_at_dest.status
                raise ConflictError(
                    f"Merged section {g.section.code} already has {label} scheduled on "
                    f"{host_after.date.strftime('%a %d %b')} ({host_after.start_time.strftime('%H:%M')}–"
                    f"{host_after.end_time.strftime('%H:%M')}). Please mark Sec {g.section.code}'s slot as Free first."
                )
            existing_at_dest.delete()

        old_date = g.date
        g.date = host_after.date
        g.bell_slot_id = host_after.bell_slot_id
        g.slot_index = host_after.slot_index
        g.start_time = host_after.start_time
        g.end_time = host_after.end_time
        g.start_minute = host_after.start_minute
        g.end_minute = host_after.end_minute
        g.duration_weight = host_after.duration_weight
        g.merged_into_slot = host_after
        g.notes = f"Merged into Sec {host_after.section.code} (moved from {old_date.strftime('%a %d %b')})"
        g.version += 1
        g.save()
        moved_ids.append(g.pk)
    return moved_ids


def move_slot_to_window(
    source_slot: ScheduleSlot,
    *,
    section_id: int,
    target_date: date,
    bell_slot_id: int,
    actor,
    now: datetime | None = None,
) -> tuple[ScheduleSlot, ScheduleSlot]:
    """Move a dragged slot onto any target cell (creates the row if empty, or swaps/fills if it exists)."""
    if actor is not None:
        require_service_role(
            actor,
            (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
            entity_type="ScheduleSlot",
            entity_id=str(source_slot.pk),
        )
    bell = BellSlot.objects.get(pk=bell_slot_id)
    existing = (
        ScheduleSlot.objects.filter(
            section_id=section_id,
            date=target_date,
            start_minute__lt=bell.end_minute,
            end_minute__gt=bell.start_minute,
        )
        .exclude(status=ScheduleSlot.Status.CANCELLED_BY_EVENT)
        .first()
    )
    if existing is not None:
        return move_or_swap_slot(source_slot, existing, actor=actor, require_free_target=True, now=now)

    with transaction.atomic():
        src = lock_rows(
            ScheduleSlot.objects.filter(pk=source_slot.pk).select_related("section", "subject", "assigned_mentor", "room")
        ).get()
        if src.status not in {ScheduleSlot.Status.PLANNED, ScheduleSlot.Status.PENDING_SPLIT}:
            raise ScheduleOperationError(f"Only PLANNED or PENDING_SPLIT slots can be dragged (got {src.status}).")
        assert_slot_mutable(src, now=now)

        allocs = list(src.allocations.filter(is_delivered=False))
        old_summary = {
            "source_slot": src.pk,
            "source_date": src.date.isoformat(),
            "source_subject": src.subject.code if src.subject_id else None,
        }
        payload = {
            "subject_id": src.subject_id,
            "faculty_mapping_id": src.faculty_mapping_id,
            "assigned_mentor_id": src.assigned_mentor_id,
            "mentor_assignment_role": src.mentor_assignment_role,
            "room_id": src.room_id,
            "status": src.status,
            "notes": f"Moved from {src.date.strftime('%a %d %b')} ({src.start_time.strftime('%H:%M')})",
        }

        # Free the source slot first so mentor/room triggers don't conflict on same-day moves
        src.subject = None
        src.faculty_mapping = None
        src.assigned_mentor = None
        src.mentor_assignment_role = ScheduleSlot.AssignmentRole.NONE
        src.room = None
        src.status = ScheduleSlot.Status.FREE
        src.notes = f"Freed (moved to {target_date.strftime('%a %d %b')})"
        src.version += 1
        src.save()

        try:
            tgt = ScheduleSlot.objects.create(
                date=target_date,
                bell_slot=bell,
                slot_index=bell.slot_index,
                start_time=bell.start_time,
                end_time=bell.end_time,
                start_minute=bell.start_minute,
                end_minute=bell.end_minute,
                duration_weight=bell.slot_weight,
                semester=src.semester,
                section_id=section_id,
                **payload,
            )
        except IntegrityError as exc:
            raise ConflictError(f"Move blocked by mentor or room conflict: {exc}") from exc

        if allocs:
            SlotTopicAllocation.objects.filter(pk__in=[a.pk for a in allocs]).update(schedule_slot=tgt)

        from decimal import Decimal
        from scheduling.services.packing import (
            SlotCapacity,
            extract_demands_from_allocations,
            pack_topics_into_slots,
        )

        src_weight = Decimal(str(src.duration_weight or "0.00"))
        tgt_weight = Decimal(str(bell.slot_weight or "0.00"))
        duration_mismatch: dict | None = None
        if src_weight != tgt_weight:
            delta = src_weight - tgt_weight
            overflow_info: list[dict] = []
            if tgt_weight < src_weight and allocs:
                demands = extract_demands_from_allocations(allocs)
                packed = pack_topics_into_slots(demands, [SlotCapacity(slot_idx=0, duration_weight=tgt_weight)])
                SlotTopicAllocation.objects.filter(schedule_slot=tgt, is_delivered=False).delete()
                new_allocs = [
                    SlotTopicAllocation(
                        schedule_slot=tgt,
                        syllabus_node=item.syllabus_node,
                        allocated_weight=item.allocated_weight,
                        sequence_in_slot=item.sequence_in_slot,
                        part_index=item.part_index,
                        part_total=item.part_total,
                    )
                    for item in packed.allocations_by_slot.get(0, [])
                ]
                if new_allocs:
                    SlotTopicAllocation.objects.bulk_create(new_allocs)
                overflow_info = [
                    {"code": ov.syllabus_node.code, "remaining_weight": str(ov.remaining_weight)}
                    for ov in packed.overflow
                ]
                note_suffix = f" [⚠ {delta:.2f} shorter — overflow: " + (
                    ", ".join(f"{o['code']} ({o['remaining_weight']})" for o in overflow_info)
                    if overflow_info
                    else f"{delta:.2f} unallocated"
                ) + "]"
            elif tgt_weight < src_weight:
                note_suffix = f" [⚠ {delta:.2f} shorter than original slot ({src_weight:.2f} → {tgt_weight:.2f})]"
            else:
                note_suffix = f" [+{(tgt_weight - src_weight):.2f} extra buffer available]"
            tgt.notes = f"{tgt.notes}{note_suffix}"
            tgt.save(update_fields=["notes"])
            duration_mismatch = {
                "from_weight": str(src_weight),
                "to_weight": str(tgt_weight),
                "delta": str(tgt_weight - src_weight),
                "overflow": overflow_info,
            }

        # Carry any merged guest sections along with their moved host slot!
        moved_guests = _move_merged_guests(host_before=src, host_after=tgt, actor=actor)

        audit_payload = {
            "target_slot": tgt.pk,
            "target_date": target_date.isoformat(),
            "bell_slot": bell.slot_index,
            "moved_merged_guests": moved_guests,
        }
        if duration_mismatch is not None:
            audit_payload["duration_mismatch"] = duration_mismatch

        record_audit_log(
            actor=actor,
            action="MOVE_SLOT_TO_FREE_WINDOW",
            entity_type="ScheduleSlot",
            entity_id=str(tgt.pk),
            old_value=old_summary,
            new_value=audit_payload,
            reason="Drag-and-drop move to empty free slot.",
        )
    return src, tgt


def extend_calendar_for_overflow(
    *,
    semester: Semester,
    overflow_pairs: dict[tuple[int, int], list[dict]],
    sample_slots: dict[tuple[int, int], ScheduleSlot],
) -> ExtendedCalendarInfo | None:
    """Extend AcademicCalendar.end_date to absorb displaced syllabus topics."""
    if not overflow_pairs:
        return None
    calendar = AcademicCalendar.objects.select_for_update().get(semester=semester)
    old_end = calendar.end_date
    working = set(calendar.working_weekdays or [0, 1, 2, 3, 4])
    holiday_dates = set(Holiday.objects.filter(calendar=calendar).values_list("date", flat=True))
    class_bells = list(
        BellSlot.objects.filter(calendar=calendar, slot_type=BellSlot.SlotType.CLASS).order_by(
            "start_minute", "slot_index"
        )
    )
    if not class_bells:
        return None

    created_ids: list[int] = []
    new_end = old_end
    cur_date = old_end + timedelta(days=1)

    for pair, ov_items in overflow_pairs.items():
        sample = sample_slots.get(pair)
        if sample is None:
            continue
        remaining_weight = sum((Decimal(str(x["remaining_weight"])) for x in ov_items), ZERO)
        placed_weight = ZERO
        # Find next working non-holiday date(s) with open bell slots for this section
        safety = 0
        while placed_weight < remaining_weight and safety < 60:
            safety += 1
            while cur_date.weekday() not in working or cur_date in holiday_dates:
                cur_date += timedelta(days=1)
            for bell in class_bells:
                if placed_weight >= remaining_weight:
                    break
                if ScheduleSlot.objects.filter(
                    section_id=sample.section_id,
                    date=cur_date,
                    start_minute__lt=bell.end_minute,
                    end_minute__gt=bell.start_minute,
                ).exclude(status=ScheduleSlot.Status.CANCELLED_BY_EVENT).exists():
                    continue
                try:
                    new_slot = ScheduleSlot.objects.create(
                        date=cur_date,
                        bell_slot=bell,
                        slot_index=bell.slot_index,
                        start_time=bell.start_time,
                        end_time=bell.end_time,
                        start_minute=bell.start_minute,
                        end_minute=bell.end_minute,
                        duration_weight=bell.slot_weight,
                        semester=semester,
                        section_id=sample.section_id,
                        subject_id=sample.subject_id,
                        faculty_mapping_id=sample.faculty_mapping_id,
                        assigned_mentor_id=sample.assigned_mentor_id,
                        mentor_assignment_role=sample.mentor_assignment_role,
                        room_id=sample.room_id,
                        status=sample.status if sample.status == ScheduleSlot.Status.PENDING_SPLIT else ScheduleSlot.Status.PLANNED,
                        notes="Auto-extended slot (curriculum end date extended)",
                    )
                    created_ids.append(new_slot.pk)
                    placed_weight += bell.slot_weight
                    if cur_date > new_end:
                        new_end = cur_date
                except IntegrityError:
                    continue
            if placed_weight < remaining_weight:
                cur_date += timedelta(days=1)

    if new_end > old_end:
        calendar.end_date = new_end
        calendar.save(update_fields=["end_date"])
        return ExtendedCalendarInfo(
            extended_from=old_end,
            extended_to=new_end,
            created_slot_ids=created_ids,
        )
    return None


def update_event_override(
    event: EventOverride,
    *,
    actor,
    title: str | None = None,
    event_type: str | None = None,
    speaker_name: str | None = None,
    room=None,
    new_date: date | None = None,
    new_start_minute: int | None = None,
    new_end_minute: int | None = None,
    affected_section_ids: list[int] | None = None,
    reason: str = "",
) -> EventOverride:
    """Update metadata, date/time window, and attending sections on an existing event."""
    from core.time_utils import minutes_to_time

    if actor is not None:
        require_service_role(
            actor,
            (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
            entity_type="EventOverride",
            entity_id=str(event.pk),
        )
    with transaction.atomic():
        event = lock_rows(EventOverride.objects.filter(pk=event.pk)).get()
        old_section_ids = set(event.affected_sections.values_list("pk", flat=True))
        old_value = {
            "title": event.title,
            "event_type": event.event_type,
            "speaker_name": event.speaker_name,
            "room_id": event.room_id,
            "date": event.date.isoformat(),
            "start_minute": event.start_minute,
            "end_minute": event.end_minute,
            "affected_section_ids": sorted(old_section_ids),
        }

        target_date = new_date if new_date is not None else event.date
        target_start = new_start_minute if new_start_minute is not None else event.start_minute
        target_end = new_end_minute if new_end_minute is not None else event.end_minute
        if target_end <= target_start or target_start < 0 or target_end > 1440:
            raise ScheduleOperationError(
                f"End time ({target_end // 60:02d}:{target_end % 60:02d}) must be after "
                f"start time ({target_start // 60:02d}:{target_start % 60:02d}) IST — check AM/PM."
            )

        window_changed = (
            target_date != event.date
            or target_start != event.start_minute
            or target_end != event.end_minute
        )

        if title is not None and title.strip():
            event.title = title.strip()
        if event_type in dict(EventOverride.EventType.choices):
            event.event_type = event_type
        if speaker_name is not None:
            event.speaker_name = speaker_name.strip()
        if room is not None:
            event.room = room
        event.date = target_date
        event.start_minute = target_start
        event.end_minute = target_end
        event.save(
            update_fields=[
                "title",
                "event_type",
                "speaker_name",
                "room",
                "date",
                "start_minute",
                "end_minute",
                "updated_at",
            ]
        )

        new_section_ids = old_section_ids
        if affected_section_ids is not None:
            new_section_ids = set(
                Section.objects.filter(
                    pk__in=affected_section_ids,
                    semester=event.semester,
                    is_active=True,
                ).values_list("pk", flat=True)
            )
            if not new_section_ids:
                raise ScheduleOperationError("Keep at least one section in this semester for the event.")

        # If date/time changed, restore old window for ALL sections and re-apply at the new window.
        if window_changed:
            bells = list(
                BellSlot.objects.filter(
                    calendar=event.semester.calendar,
                    slot_type=BellSlot.SlotType.CLASS,
                    start_minute__lt=target_end,
                    end_minute__gt=target_start,
                ).order_by("start_minute", "slot_index")
            )
            if not bells:
                raise ScheduleOperationError(
                    f"No CLASS bell slots overlap {target_start // 60:02d}:{target_start % 60:02d}"
                    f"-{target_end // 60:02d}:{target_end % 60:02d} IST."
                )
            sections_to_restore = old_section_ids
            sections_to_apply = new_section_ids
        else:
            sections_to_restore = old_section_ids - new_section_ids
            sections_to_apply = new_section_ids - old_section_ids
            bells = list(
                BellSlot.objects.filter(
                    calendar=event.semester.calendar,
                    slot_type=BellSlot.SlotType.CLASS,
                    start_minute__lt=target_end,
                    end_minute__gt=target_start,
                ).order_by("start_minute", "slot_index")
            ) if sections_to_apply else []

        if sections_to_restore:
            ScheduleSlot.objects.filter(
                event_override=event,
                section_id__in=sections_to_restore,
                status=ScheduleSlot.Status.EVENT,
            ).delete()
            for cancelled in ScheduleSlot.objects.filter(
                cancelled_by_event=event,
                section_id__in=sections_to_restore,
                status=ScheduleSlot.Status.CANCELLED_BY_EVENT,
            ):
                cancelled.status = (
                    ScheduleSlot.Status.PLANNED if cancelled.subject_id else ScheduleSlot.Status.FREE
                )
                cancelled.cancelled_by_event = None
                cancelled.version += 1
                try:
                    cancelled.save(update_fields=["status", "cancelled_by_event", "version", "updated_at"])
                except IntegrityError:
                    pass

        if sections_to_apply:
            for sec_id in sections_to_apply:
                overlapping = list(
                    ScheduleSlot.objects.filter(
                        semester=event.semester,
                        section_id=sec_id,
                        date=target_date,
                        start_minute__lt=target_end,
                        end_minute__gt=target_start,
                    ).exclude(status=ScheduleSlot.Status.CANCELLED_BY_EVENT)
                )
                for ov in overlapping:
                    ov.status = ScheduleSlot.Status.CANCELLED_BY_EVENT
                    ov.cancelled_by_event = event
                    ov.version += 1
                    ov.save(update_fields=["status", "cancelled_by_event", "version", "updated_at"])
                for bs in bells:
                    ev_start = max(bs.start_minute, target_start)
                    ev_end = min(bs.end_minute, target_end)
                    ScheduleSlot.objects.create(
                        date=target_date,
                        bell_slot=bs,
                        slot_index=bs.slot_index,
                        start_time=minutes_to_time(ev_start),
                        end_time=minutes_to_time(ev_end),
                        start_minute=ev_start,
                        end_minute=ev_end,
                        duration_weight=bs.slot_weight,
                        semester=event.semester,
                        section_id=sec_id,
                        subject=None,
                        status=ScheduleSlot.Status.EVENT,
                        event_override=event,
                        notes=event.title,
                    )

        event.affected_sections.set(new_section_ids)

        event_slots_qs = ScheduleSlot.objects.filter(
            event_override=event,
            status=ScheduleSlot.Status.EVENT,
        )
        slot_updates = {"notes": event.title}
        if room is not None and event_slots_qs.count() == 1:
            slot_updates["room"] = room
        try:
            event_slots_qs.update(**slot_updates)
        except IntegrityError as exc:
            raise ConflictError(f"Could not assign room {room.code}: {exc}") from exc

        record_audit_log(
            actor=actor,
            action="EVENT_OVERRIDE_UPDATED",
            entity_type="EventOverride",
            entity_id=str(event.pk),
            old_value=old_value,
            new_value={
                "title": event.title,
                "event_type": event.event_type,
                "speaker_name": event.speaker_name,
                "room_id": event.room_id,
                "date": event.date.isoformat(),
                "start_minute": event.start_minute,
                "end_minute": event.end_minute,
                "affected_section_ids": sorted(new_section_ids),
            },
            reason=reason.strip() or f"Updated event '{event.title}'.",
        )
    return event
