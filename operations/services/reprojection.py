from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q

from academics.models import AcademicCalendar, BellSlot, Holiday, Mentor, Room, Section, Semester
from accounts.models import User
from accounts.permissions import require_service_role
from core.db import lock_rows
from core.time_utils import ist_now, minutes_to_time
from operations.audit import record_audit_log
from operations.models import EventOverride, PendingReprojection
from scheduling.models import ScheduleSlot, ScheduleSnapshot, SlotTopicAllocation
from scheduling.services.conflicts import MentorAvailabilityIndex, RoomAvailabilityIndex
from scheduling.services.packing import (
    SlotCapacity,
    extract_demands_from_allocations,
    pack_topics_into_slots,
)

from .guards import (
    ConflictError,
    ScheduleOperationError,
    StalePreviewError,
    assert_slot_mutable,
    assert_window_in_future,
    enqueue_webhook,
)


@dataclass
class EventOverrideResult:
    event: EventOverride
    cancelled_slot_ids: list[int] = field(default_factory=list)
    event_slot_ids: list[int] = field(default_factory=list)
    shifted_topics: list[dict] = field(default_factory=list)
    overflow: list[dict] = field(default_factory=list)
    sync_break_warnings: list[str] = field(default_factory=list)
    extended_from: date | None = None
    extended_to: date | None = None
    created_extension_slot_ids: list[int] = field(default_factory=list)
    alert_message: str = ""
    recurrence_dates: list[str] = field(default_factory=list)
    displacement_strategy: str = "SHIFT_FORWARD"
    movements: list[dict] = field(default_factory=list)


def _compute_reprojection_plan(
    *,
    semester: Semester,
    slots_to_cancel: list[ScheduleSlot],
) -> tuple[dict[tuple[int, int], list[ScheduleSlot]], dict[tuple[int, int], list], list[dict], list[dict]]:
    """Pure computation returning future target slots, new packed allocations, diffs, and overflow."""
    cancel_ids = {s.pk for s in slots_to_cancel}
    impacted_pairs = sorted(
        {(s.section_id, s.subject_id) for s in slots_to_cancel if s.subject_id is not None}
    )
    if not impacted_pairs:
        return {}, {}, [], []

    earliest_by_pair: dict[tuple[int, int], tuple[date, int]] = {}
    for s in slots_to_cancel:
        if s.subject_id is None:
            continue
        pair = (s.section_id, s.subject_id)
        key = (s.date, s.start_minute)
        if pair not in earliest_by_pair or key < earliest_by_pair[pair]:
            earliest_by_pair[pair] = key

    earliest_cancel_date = min(s.date for s in slots_to_cancel)
    sec_ids = {p[0] for p in impacted_pairs}
    subj_ids = {p[1] for p in impacted_pairs}

    # Fetch non-cancelled future slots strictly AFTER each pair's earliest cancelled slot
    # so earlier same-day (possibly already-taught/in-progress) slots are never rewritten.
    candidate_future_slots = list(
        ScheduleSlot.objects.filter(
            semester=semester,
            section_id__in=sec_ids,
            subject_id__in=subj_ids,
            date__gte=earliest_cancel_date,
            merged_into_slot__isnull=True,
            status__in=[ScheduleSlot.Status.PLANNED, ScheduleSlot.Status.PENDING_SPLIT],
        )
        .exclude(id__in=cancel_ids)
        .select_related("section", "subject")
        .order_by("date", "start_minute", "pk")
    )

    all_future_slots: list[ScheduleSlot] = []
    future_by_pair: dict[tuple[int, int], list[ScheduleSlot]] = defaultdict(list)
    for slot in candidate_future_slots:
        pair = (slot.section_id, slot.subject_id)
        if pair in earliest_by_pair and (slot.date, slot.start_minute) > earliest_by_pair[pair]:
            all_future_slots.append(slot)
            future_by_pair[pair].append(slot)

    # Fetch allocations from cancelled slots + future target slots.
    relevant_slot_ids = cancel_ids | {s.pk for s in all_future_slots}
    all_allocs = list(
        SlotTopicAllocation.objects.filter(schedule_slot_id__in=relevant_slot_ids, is_delivered=False)
        .select_related("syllabus_node", "schedule_slot")
        .order_by("schedule_slot__date", "schedule_slot__start_minute", "sequence_in_slot")
    )

    allocs_by_pair: dict[tuple[int, int], list[SlotTopicAllocation]] = defaultdict(list)
    old_topic_map: dict[int, list[str]] = defaultdict(list)
    for alloc in all_allocs:
        s = alloc.schedule_slot
        if s.subject_id is None:
            continue
        allocs_by_pair[(s.section_id, s.subject_id)].append(alloc)
        old_topic_map[s.pk].append(f"{alloc.syllabus_node.code}({alloc.allocated_weight})")

    # Keep only slots strictly after each cancelled slot's earliest timestamp? Actually we
    # collect ALL remaining future un-taught slots in chronological order so displaced topics
    # shift cleanly in strict FIFO order without skipping earlier un-taught slots.
    target_slots_by_pair: dict[tuple[int, int], list[ScheduleSlot]] = {}
    packed_by_pair: dict[tuple[int, int], list] = {}
    shifted_diff: list[dict] = []
    overflow_list: list[dict] = []

    for pair in impacted_pairs:
        sec_id, subj_id = pair
        targets = future_by_pair.get(pair, [])
        pair_allocs = allocs_by_pair.get(pair, [])
        demands = extract_demands_from_allocations(pair_allocs)
        caps = [SlotCapacity(slot_idx=i, duration_weight=s.duration_weight) for i, s in enumerate(targets)]
        packing = pack_topics_into_slots(demands, caps)

        target_slots_by_pair[pair] = targets
        packed_by_pair[pair] = packing.all_allocations

        new_topic_map: dict[int, list[str]] = defaultdict(list)
        for pa in packing.all_allocations:
            slot_obj = targets[pa.slot_idx]
            new_topic_map[slot_obj.pk].append(f"{pa.syllabus_node.code}({pa.allocated_weight})")

        for slot_obj in targets:
            old_t = old_topic_map.get(slot_obj.pk, [])
            new_t = new_topic_map.get(slot_obj.pk, [])
            if old_t != new_t:
                shifted_diff.append(
                    {
                        "slot_id": slot_obj.pk,
                        "date": slot_obj.date.isoformat(),
                        "slot_index": slot_obj.slot_index,
                        "section": slot_obj.section.code,
                        "subject": slot_obj.subject.code,
                        "old_topics": old_t,
                        "new_topics": new_t,
                    }
                )

        if targets:
            sec_code = targets[0].section.code
            subj_code = targets[0].subject.code
        else:
            sample = next((s for s in slots_to_cancel if (s.section_id, s.subject_id) == pair), None)
            sec_code = sample.section.code if sample else str(sec_id)
            subj_code = sample.subject.code if sample and sample.subject_id else str(subj_id)

        for ov in packing.overflow:
            overflow_list.append(
                {
                    "section": sec_code,
                    "subject": subj_code,
                    "syllabus_node": ov.syllabus_node.code,
                    "remaining_weight": str(ov.remaining_weight),
                }
            )

    return target_slots_by_pair, packed_by_pair, shifted_diff, overflow_list


def _detect_sync_break_warnings(
    slots_to_cancel: list[ScheduleSlot],
    affected_section_ids: set[int],
) -> list[str]:
    batch_ids = {s.sync_batch_id for s in slots_to_cancel if s.sync_batch_id is not None}
    if not batch_ids:
        return []
    warnings: list[str] = []
    batch_slots = (
        ScheduleSlot.objects.filter(sync_batch_id__in=batch_ids)
        .exclude(status=ScheduleSlot.Status.CANCELLED_BY_EVENT)
        .select_related("section", "subject")
    )
    by_batch: dict = defaultdict(list)
    for bs in batch_slots:
        by_batch[bs.sync_batch_id].append(bs)
    for bid, group in by_batch.items():
        all_secs = {bs.section_id for bs in group}
        if not all_secs.issubset(affected_section_ids):
            untouched = sorted(bs.section.code for bs in group if bs.section_id not in affected_section_ids)
            sample = group[0]
            warnings.append(
                f"Synchronized slot {sample.date} S{sample.slot_index} ({sample.subject.code}) "
                f"is partially overridden; Sec {', '.join(untouched)} will continue running {sample.subject.code}."
            )
    return warnings


def _overlapping_bell_slots(calendar: AcademicCalendar, start_minute: int, end_minute: int) -> list[BellSlot]:
    return list(
        BellSlot.objects.filter(
            calendar=calendar,
            slot_type=BellSlot.SlotType.CLASS,
            start_minute__lt=end_minute,
            end_minute__gt=start_minute,
        ).order_by("start_minute", "slot_index")
    )


def _apply_topic_repack(
    target_slots_by_pair: dict[tuple[int, int], list[ScheduleSlot]],
    packed_by_pair: dict[tuple[int, int], list],
) -> None:
    all_target_ids = [s.pk for targets in target_slots_by_pair.values() for s in targets]
    if all_target_ids:
        SlotTopicAllocation.objects.filter(schedule_slot_id__in=all_target_ids, is_delivered=False).delete()
    to_create: list[SlotTopicAllocation] = []
    for pair, targets in target_slots_by_pair.items():
        for pa in packed_by_pair.get(pair, []):
            to_create.append(
                SlotTopicAllocation(
                    schedule_slot=targets[pa.slot_idx],
                    syllabus_node=pa.syllabus_node,
                    allocated_weight=pa.allocated_weight,
                    sequence_in_slot=pa.sequence_in_slot,
                    part_index=pa.part_index,
                    part_total=pa.part_total,
                    is_delivered=False,
                )
            )
    if to_create:
        SlotTopicAllocation.objects.bulk_create(to_create, batch_size=1000)


class ReprojectionService:
    """Handles FR-08 same-day auto-cancel/reschedule and FR-09 bulk dry-run diff preview."""

    def insert_event_override(
        self,
        *,
        semester: Semester,
        title: str,
        event_type: str,
        target_date: date,
        start_minute: int,
        end_minute: int,
        affected_sections: list[Section],
        actor,
        speaker_name: str = "",
        speaker_mentor: Mentor | None = None,
        room: Room | None = None,
        allow_partial_sync: bool = True,
        now: datetime | None = None,
    ) -> EventOverrideResult:
        if actor is not None:
            require_service_role(
                actor,
                (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
                entity_type="Semester",
                entity_id=str(semester.pk),
            )
        if end_minute <= start_minute or start_minute < 0 or end_minute > 1440:
            raise ScheduleOperationError("Invalid event time window.")
        if not affected_sections:
            raise ScheduleOperationError("At least one affected section is required.")
        assert_window_in_future(target_date, start_minute, now=now)

        section_ids = {s.pk for s in affected_sections}
        calendar = semester.calendar
        bell_slots = _overlapping_bell_slots(calendar, start_minute, end_minute)
        if not bell_slots:
            raise ScheduleOperationError(
                f"No CLASS bell slots overlap {start_minute // 60:02d}:{start_minute % 60:02d}"
                f"-{end_minute // 60:02d}:{end_minute % 60:02d} IST."
            )

        with transaction.atomic():
            semester = lock_rows(Semester.objects.filter(pk=semester.pk)).get()
            overlapping_slots = list(
                lock_rows(
                    ScheduleSlot.objects.filter(
                        semester=semester,
                        section_id__in=section_ids,
                        date=target_date,
                        start_minute__lt=end_minute,
                        end_minute__gt=start_minute,
                    )
                    .exclude(status=ScheduleSlot.Status.CANCELLED_BY_EVENT)
                    .select_related("section", "subject", "bell_slot"),
                    order_by=("date", "start_minute", "pk"),
                )
            )
            for s in overlapping_slots:
                assert_slot_mutable(s, now=now)

            sync_warnings = _detect_sync_break_warnings(overlapping_slots, section_ids)
            if sync_warnings and not allow_partial_sync:
                raise ScheduleOperationError(" ".join(sync_warnings))

            cancel_ids = {s.pk for s in overlapping_slots}
            # Validate speaker_mentor and room availability excluding cancelled slots.
            if speaker_mentor is not None:
                m_avail = MentorAvailabilityIndex()
                m_avail.load_existing_slots(
                    start_date=target_date, end_date=target_date, exclude_slot_ids=cancel_ids
                )
                m_avail.load_leaves(
                    start_date=target_date, end_date=target_date, mentor_ids={speaker_mentor.pk}
                )
                for bs in bell_slots:
                    ev_start = max(bs.start_minute, start_minute)
                    ev_end = min(bs.end_minute, end_minute)
                    if not m_avail.can_book(speaker_mentor.pk, target_date, ev_start, ev_end, respect_daily_cap=False):
                        raise ConflictError(
                            f"Event speaker {speaker_mentor.full_name} is unavailable on {target_date}."
                        )

            if room is not None:
                r_avail = RoomAvailabilityIndex()
                r_avail.load_existing_slots(
                    start_date=target_date, end_date=target_date, exclude_slot_ids=cancel_ids
                )
                for bs in bell_slots:
                    ev_start = max(bs.start_minute, start_minute)
                    ev_end = min(bs.end_minute, end_minute)
                    if not r_avail.can_book(room.pk, target_date, ev_start, ev_end):
                        raise ConflictError(f"Room {room.code} is already booked during {target_date}.")

            # Pre-event snapshot (30-day rolling retention)
            ScheduleSnapshot.objects.create(
                semester=semester,
                snapshot_type=ScheduleSnapshot.SnapshotType.PRE_EVENT,
                version=semester.schedule_version,
                created_by=actor if getattr(actor, "is_authenticated", False) else None,
                payload={
                    "event_title": title,
                    "date": target_date.isoformat(),
                    "cancelled_slot_ids": sorted(cancel_ids),
                },
            )

            event = EventOverride.objects.create(
                semester=semester,
                title=title,
                event_type=event_type,
                date=target_date,
                start_minute=start_minute,
                end_minute=end_minute,
                speaker_name=speaker_name,
                speaker_mentor=speaker_mentor,
                room=room,
                status=EventOverride.Status.APPLIED,
                is_same_day_auto=True,
                created_by=actor if getattr(actor, "is_authenticated", False) else None,
            )
            event.affected_sections.set(affected_sections)

            # Compute topic shifts BEFORE marking slots CANCELLED_BY_EVENT.
            target_slots_by_pair, packed_by_pair, shifted_topics, overflow = _compute_reprojection_plan(
                semester=semester,
                slots_to_cancel=overlapping_slots,
            )

            # Cancel overlapping regular slots (retain their records & allocations for audit history).
            for slot in overlapping_slots:
                slot.status = ScheduleSlot.Status.CANCELLED_BY_EVENT
                slot.cancelled_by_event = event
                slot.version += 1
            if overlapping_slots:
                ScheduleSlot.objects.bulk_update(
                    overlapping_slots, ["status", "cancelled_by_event", "version", "updated_at"]
                )

            # Insert EVENT replacement slot(s) per covered bell slot per affected section.
            event_slots_to_create: list[ScheduleSlot] = []
            for sec in affected_sections:
                for bs in bell_slots:
                    ev_start = max(bs.start_minute, start_minute)
                    ev_end = min(bs.end_minute, end_minute)
                    event_slots_to_create.append(
                        ScheduleSlot(
                            date=target_date,
                            bell_slot=bs,
                            slot_index=bs.slot_index,
                            start_time=minutes_to_time(ev_start),
                            end_time=minutes_to_time(ev_end),
                            start_minute=ev_start,
                            end_minute=ev_end,
                            duration_weight=bs.slot_weight,
                            semester=semester,
                            section=sec,
                            subject=None,
                            assigned_mentor=speaker_mentor,
                            mentor_assignment_role=(
                                ScheduleSlot.AssignmentRole.EVENT_SPEAKER
                                if speaker_mentor is not None
                                else ScheduleSlot.AssignmentRole.NONE
                            ),
                            room=room,
                            status=ScheduleSlot.Status.EVENT,
                            event_override=event,
                            notes=title,
                        )
                    )
            created_event_slots = ScheduleSlot.objects.bulk_create(event_slots_to_create, batch_size=500)

            # Re-pack displaced + remaining future syllabus allocations in strict FIFO order.
            _apply_topic_repack(target_slots_by_pair, packed_by_pair)

            semester.schedule_version += 1
            semester.save(update_fields=["schedule_version", "updated_at"])

            impact = {
                "cancelled_slot_ids": sorted(cancel_ids),
                "event_slot_ids": [s.pk for s in created_event_slots],
                "shifted_topics_count": len(shifted_topics),
                "shifted_topics": shifted_topics,
                "overflow": overflow,
                "sync_break_warnings": sync_warnings,
            }
            event.impact_summary = impact
            event.save(update_fields=["impact_summary", "updated_at"])

            record_audit_log(
                actor=actor,
                action="EVENT_OVERRIDE_APPLIED",
                entity_type="EventOverride",
                entity_id=str(event.pk),
                old_value={"cancelled_slot_ids": sorted(cancel_ids)},
                new_value={
                    "title": title,
                    "event_slot_ids": [s.pk for s in created_event_slots],
                    "shifted_topics_count": len(shifted_topics),
                    "overflow_count": len(overflow),
                    "sync_break_warnings": sync_warnings,
                },
                reason=f"FR-08 event override '{title}' on {target_date}",
            )
            enqueue_webhook(
                "event.inserted",
                {
                    "event_id": event.pk,
                    "title": title,
                    "date": target_date.isoformat(),
                    "cancelled_count": len(cancel_ids),
                    "shifted_count": len(shifted_topics),
                },
            )
            if overflow:
                enqueue_webhook("syllabus.overflow", {"event_id": event.pk, "overflow": overflow})

            return EventOverrideResult(
                event=event,
                cancelled_slot_ids=sorted(cancel_ids),
                event_slot_ids=[s.pk for s in created_event_slots],
                shifted_topics=shifted_topics,
                overflow=overflow,
                sync_break_warnings=sync_warnings,
            )

    def preview_bulk_reprojection(
        self,
        *,
        semester: Semester,
        trigger_type: str,
        change_spec: dict,
        actor,
        now: datetime | None = None,
    ) -> PendingReprojection:
        """FR-09: Pure dry-run generating a persisted diff preview without mutating schedule rows."""
        if actor is not None:
            require_service_role(
                actor,
                (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
                entity_type="Semester",
                entity_id=str(semester.pk),
            )

        slots_to_cancel, warnings = self._identify_bulk_cancelled_slots(semester, trigger_type, change_spec, now=now)
        _, _, shifted_topics, overflow = _compute_reprojection_plan(
            semester=semester,
            slots_to_cancel=slots_to_cancel,
        )

        diff_preview = {
            "trigger_type": trigger_type,
            "cancelled_slots": [
                {
                    "slot_id": s.pk,
                    "date": s.date.isoformat(),
                    "slot_index": s.slot_index,
                    "section": s.section.code,
                    "subject": s.subject.code if s.subject_id else None,
                }
                for s in slots_to_cancel
            ],
            "shifted_topics": shifted_topics,
            "overflow": overflow,
            "warnings": warnings,
        }
        return PendingReprojection.objects.create(
            semester=semester,
            trigger_type=trigger_type,
            base_semester_version=semester.schedule_version,
            change_spec=change_spec,
            diff_preview=diff_preview,
            overflow_count=len(overflow),
            status=PendingReprojection.Status.PENDING,
            created_by=actor if getattr(actor, "is_authenticated", False) else None,
            expires_at=ist_now() + timedelta(hours=24),
        )

    def _identify_bulk_cancelled_slots(
        self,
        semester: Semester,
        trigger_type: str,
        change_spec: dict,
        *,
        now: datetime | None = None,
    ) -> tuple[list[ScheduleSlot], list[str]]:
        warnings: list[str] = []
        if trigger_type == PendingReprojection.TriggerType.HOLIDAY:
            dates = [date.fromisoformat(d) for d in change_spec.get("dates", [])]
            if not dates:
                raise ScheduleOperationError("HOLIDAY change_spec requires non-empty 'dates' ISO list.")
            for d in dates:
                assert_window_in_future(d, 0, now=now)
            slots = list(
                ScheduleSlot.objects.filter(
                    semester=semester,
                    date__in=dates,
                )
                .exclude(status__in=[ScheduleSlot.Status.CANCELLED_BY_EVENT, ScheduleSlot.Status.DELIVERED])
                .select_related("section", "subject")
                .order_by("date", "start_minute", "pk")
            )
            for s in slots:
                assert_slot_mutable(s, now=now)
            return slots, warnings

        if trigger_type == PendingReprojection.TriggerType.MULTI_DAY_EVENT:
            start_d = date.fromisoformat(change_spec["start_date"])
            end_d = date.fromisoformat(change_spec["end_date"])
            s_min = int(change_spec.get("start_minute", 0))
            e_min = int(change_spec.get("end_minute", 1440))
            sec_ids = set(change_spec.get("section_ids", []))
            if not sec_ids:
                sec_ids = set(semester.sections.filter(is_active=True).values_list("id", flat=True))
            assert_window_in_future(start_d, s_min, now=now)
            slots = list(
                ScheduleSlot.objects.filter(
                    semester=semester,
                    section_id__in=sec_ids,
                    date__gte=start_d,
                    date__lte=end_d,
                    start_minute__lt=e_min,
                    end_minute__gt=s_min,
                )
                .exclude(status__in=[ScheduleSlot.Status.CANCELLED_BY_EVENT, ScheduleSlot.Status.DELIVERED])
                .select_related("section", "subject")
                .order_by("date", "start_minute", "pk")
            )
            for s in slots:
                assert_slot_mutable(s, now=now)
            warnings = _detect_sync_break_warnings(slots, sec_ids)
            return slots, warnings

        raise ScheduleOperationError(f"Unsupported bulk re-projection trigger_type '{trigger_type}'.")

    def confirm_bulk_reprojection(
        self,
        pending: PendingReprojection,
        *,
        actor,
        now: datetime | None = None,
    ) -> PendingReprojection:
        """FR-09: Admin-only confirmation with optimistic version check."""
        require_service_role(
            actor,
            (User.Role.ADMIN,),
            entity_type="PendingReprojection",
            entity_id=str(pending.pk),
        )
        stale_reason: str | None = None
        new_status: str | None = None
        with transaction.atomic():
            pending = lock_rows(PendingReprojection.objects.filter(pk=pending.pk)).get()
            if pending.status != PendingReprojection.Status.PENDING:
                raise StalePreviewError(f"Preview #{pending.pk} is already {pending.status}.")
            if ist_now() > pending.expires_at:
                new_status = PendingReprojection.Status.EXPIRED
                stale_reason = f"Preview #{pending.pk} has expired; generate a fresh preview."
            else:
                semester = lock_rows(Semester.objects.filter(pk=pending.semester_id)).get()
                if semester.schedule_version != pending.base_semester_version:
                    new_status = PendingReprojection.Status.STALE
                    stale_reason = (
                        f"Schedule drifted (preview v{pending.base_semester_version} vs current v{semester.schedule_version}). "
                        "Generate a fresh diff preview before confirming."
                    )

            if stale_reason is None:
                slots_to_cancel, _ = self._identify_bulk_cancelled_slots(
                    semester, pending.trigger_type, pending.change_spec, now=now
                )
                ScheduleSnapshot.objects.create(
                    semester=semester,
                    snapshot_type=ScheduleSnapshot.SnapshotType.PRE_BULK_REPROJECT,
                    version=semester.schedule_version,
                    created_by=actor if getattr(actor, "is_authenticated", False) else None,
                    payload={"pending_id": pending.pk, "trigger_type": pending.trigger_type},
                )

                target_slots_by_pair, packed_by_pair, shifted_topics, overflow = _compute_reprojection_plan(
                    semester=semester,
                    slots_to_cancel=slots_to_cancel,
                )

                if pending.trigger_type == PendingReprojection.TriggerType.HOLIDAY:
                    cal = semester.calendar
                    holiday_name = pending.change_spec.get("name", "Bulk Holiday")
                    holiday_type = pending.change_spec.get("holiday_type", Holiday.HolidayType.COLLEGE)
                    dates = [date.fromisoformat(d) for d in pending.change_spec["dates"]]
                    for d in dates:
                        Holiday.objects.get_or_create(
                            calendar=cal,
                            date=d,
                            defaults={"name": holiday_name, "holiday_type": holiday_type},
                        )
                    event = EventOverride.objects.create(
                        semester=semester,
                        title=holiday_name,
                        event_type=EventOverride.EventType.COLLEGE_EVENT,
                        date=min(dates),
                        end_date=max(dates),
                        start_minute=0,
                        end_minute=1440,
                        status=EventOverride.Status.APPLIED,
                        is_same_day_auto=False,
                        impact_summary={"shifted_topics_count": len(shifted_topics), "overflow": overflow},
                        created_by=actor if getattr(actor, "is_authenticated", False) else None,
                    )
                else:
                    start_d = date.fromisoformat(pending.change_spec["start_date"])
                    end_d = date.fromisoformat(pending.change_spec["end_date"])
                    event = EventOverride.objects.create(
                        semester=semester,
                        title=pending.change_spec.get("title", "Multi-day Event"),
                        event_type=pending.change_spec.get("event_type", EventOverride.EventType.COLLEGE_EVENT),
                        date=start_d,
                        end_date=end_d,
                        start_minute=int(pending.change_spec.get("start_minute", 0)),
                        end_minute=int(pending.change_spec.get("end_minute", 1440)),
                        status=EventOverride.Status.APPLIED,
                        is_same_day_auto=False,
                        impact_summary={"shifted_topics_count": len(shifted_topics), "overflow": overflow},
                        created_by=actor if getattr(actor, "is_authenticated", False) else None,
                    )

                for slot in slots_to_cancel:
                    slot.status = ScheduleSlot.Status.CANCELLED_BY_EVENT
                    slot.cancelled_by_event = event
                    slot.version += 1
                if slots_to_cancel:
                    ScheduleSlot.objects.bulk_update(
                        slots_to_cancel, ["status", "cancelled_by_event", "version", "updated_at"]
                    )

                _apply_topic_repack(target_slots_by_pair, packed_by_pair)

                semester.schedule_version += 1
                semester.save(update_fields=["schedule_version", "updated_at"])

                pending.status = PendingReprojection.Status.COMMITTED
                pending.save(update_fields=["status"])

                record_audit_log(
                    actor=actor,
                    action="BULK_REPROJECTION_COMMITTED",
                    entity_type="PendingReprojection",
                    entity_id=str(pending.pk),
                    old_value={"base_version": pending.base_semester_version},
                    new_value={
                        "new_version": semester.schedule_version,
                        "cancelled_count": len(slots_to_cancel),
                        "shifted_count": len(shifted_topics),
                        "overflow_count": len(overflow),
                    },
                    reason=f"Committed bulk re-projection ({pending.trigger_type})",
                )
                enqueue_webhook(
                    "reprojection.committed",
                    {
                        "pending_id": pending.pk,
                        "semester_id": semester.pk,
                        "cancelled_count": len(slots_to_cancel),
                        "shifted_count": len(shifted_topics),
                    },
                )
                if overflow:
                    enqueue_webhook("syllabus.overflow", {"pending_id": pending.pk, "overflow": overflow})
            else:
                pending.status = new_status
                pending.save(update_fields=["status"])

        if stale_reason is not None:
            raise StalePreviewError(stale_reason)
        return pending


def insert_event_override(**kwargs) -> EventOverrideResult:
    return ReprojectionService().insert_event_override(**kwargs)


def insert_recurring_event_override(
    *,
    semester: Semester,
    title: str,
    event_type: str,
    target_date: date,
    start_minute: int,
    end_minute: int,
    affected_sections: list[Section],
    actor,
    speaker_name: str = "",
    speaker_mentor: Mentor | None = None,
    room: Room | None = None,
    recurrence_mode: str = "NONE",
    recurrence_count: int = 1,
    displacement_strategy: str = "SHIFT_FORWARD",
    move_to_date: date | None = None,
    move_to_dates: list[date] | None = None,
    move_to_start_minute: int | None = None,
    allow_partial_sync: bool = True,
    now: datetime | None = None,
) -> EventOverrideResult:
    """Insert a single or recurring guest lecture/event with displacement handling."""
    from .slot_ops import extend_calendar_for_overflow

    mode = (recurrence_mode or "NONE").upper()
    count = max(1, min(int(recurrence_count or 1), 20))
    strategy = (displacement_strategy or "SHIFT_FORWARD").upper()
    step_days = 1 if mode == "DAILY" else (7 if mode == "WEEKLY" else 0)
    if step_days == 0:
        count = 1

    if strategy == "AUTO_FIRST_OPEN":
        return _insert_event_auto_first_open(
            semester=semester,
            title=title,
            event_type=event_type,
            target_date=target_date,
            start_minute=start_minute,
            end_minute=end_minute,
            affected_sections=affected_sections,
            actor=actor,
            speaker_name=speaker_name,
            speaker_mentor=speaker_mentor,
            room=room,
            now=now,
        )

    if strategy == "SHIFT_TO_DATE":
        if not move_to_dates and move_to_date is None:
            raise ScheduleOperationError(
                f"Please pick {count} target calendar date(s) where the displaced session(s) should move."
            )

        calendar = semester.calendar
        working = set(calendar.working_weekdays or [0, 1, 2, 3, 4])
        holiday_dates = set(Holiday.objects.filter(calendar=calendar).values_list("date", flat=True))

        def _next_dates(start_d: date, n: int) -> list[date]:
            out: list[date] = []
            c = start_d
            s_cnt = 0
            while len(out) < n and s_cnt < 180:
                s_cnt += 1
                if c.weekday() in working and c not in holiday_dates:
                    out.append(c)
                elif step_days == 0:
                    out.append(c)
                if step_days == 0:
                    break
                c += timedelta(days=step_days if mode == "WEEKLY" else 1)
            return out

        ev_dates = _next_dates(target_date, count)
        if move_to_dates:
            if len(move_to_dates) < len(ev_dates):
                raise ScheduleOperationError(
                    f"You selected {len(ev_dates)} recurring session(s), so please provide "
                    f"{len(ev_dates)} destination dates (got {len(move_to_dates)})."
                )
            dest_dates = list(move_to_dates[: len(ev_dates)])
        else:
            dest_dates = _next_dates(move_to_date, len(ev_dates))

        combined_move: EventOverrideResult | None = None
        for idx, (ev_d, dest_d) in enumerate(zip(ev_dates, dest_dates)):
            res = _insert_event_moving_to_date(
                semester=semester,
                title=title if len(ev_dates) == 1 else f"{title} ({idx + 1}/{len(ev_dates)})",
                event_type=event_type,
                target_date=ev_d,
                start_minute=start_minute,
                end_minute=end_minute,
                affected_sections=affected_sections,
                actor=actor,
                speaker_name=speaker_name,
                speaker_mentor=speaker_mentor,
                room=room,
                move_to_date=dest_d,
                move_to_start_minute=move_to_start_minute,
                now=now,
            )
            if combined_move is None:
                combined_move = res
                combined_move.recurrence_dates = [ev_d.isoformat()]
            else:
                combined_move.cancelled_slot_ids.extend(res.cancelled_slot_ids)
                combined_move.event_slot_ids.extend(res.event_slot_ids)
                combined_move.shifted_topics.extend(res.shifted_topics)
                combined_move.movements.extend(res.movements)
                combined_move.recurrence_dates.append(ev_d.isoformat())
                if res.extended_to and (
                    combined_move.extended_to is None or res.extended_to > combined_move.extended_to
                ):
                    combined_move.extended_to = res.extended_to
                    combined_move.extended_from = combined_move.extended_from or res.extended_from
                    combined_move.alert_message = res.alert_message
        assert combined_move is not None
        return combined_move

    calendar = semester.calendar
    working = set(calendar.working_weekdays or [0, 1, 2, 3, 4])
    holiday_dates = set(Holiday.objects.filter(calendar=calendar).values_list("date", flat=True))

    target_dates: list[date] = []
    cur = target_date
    safety = 0
    while len(target_dates) < count and safety < 180:
        safety += 1
        if mode == "DAILY" and (cur.weekday() not in working or cur in holiday_dates):
            cur += timedelta(days=1)
            continue
        if cur <= calendar.end_date or strategy == "EXTEND_CALENDAR":
            target_dates.append(cur)
        if step_days == 0:
            break
        cur += timedelta(days=step_days)

    if not target_dates:
        raise ScheduleOperationError("No valid target dates found for the selected recurrence.")

    svc = ReprojectionService()
    combined: EventOverrideResult | None = None
    sample_slots: dict[tuple[int, int], ScheduleSlot] = {}
    overflow_pairs: dict[tuple[int, int], list[dict]] = defaultdict(list)

    for idx, d in enumerate(target_dates):
        # Capture sample slots before cancellation (for optional calendar extension)
        if strategy == "EXTEND_CALENDAR":
            for s in ScheduleSlot.objects.filter(
                semester=semester,
                section__in=affected_sections,
                date=d,
                start_minute__lt=end_minute,
                end_minute__gt=start_minute,
                subject__isnull=False,
            ).exclude(status=ScheduleSlot.Status.CANCELLED_BY_EVENT):
                sample_slots[(s.section_id, s.subject_id)] = s

        res = svc.insert_event_override(
            semester=semester,
            title=title if count == 1 else f"{title} ({idx + 1}/{count})",
            event_type=event_type,
            target_date=d,
            start_minute=start_minute,
            end_minute=end_minute,
            affected_sections=affected_sections,
            actor=actor,
            speaker_name=speaker_name,
            speaker_mentor=speaker_mentor,
            room=room,
            allow_partial_sync=allow_partial_sync,
            now=now,
        )
        if combined is None:
            combined = res
            combined.recurrence_dates = [d.isoformat()]
            combined.displacement_strategy = strategy
        else:
            combined.cancelled_slot_ids.extend(res.cancelled_slot_ids)
            combined.event_slot_ids.extend(res.event_slot_ids)
            combined.shifted_topics.extend(res.shifted_topics)
            combined.overflow.extend(res.overflow)
            combined.sync_break_warnings.extend(res.sync_break_warnings)
            combined.recurrence_dates.append(d.isoformat())

    assert combined is not None

    # If user picked FREE_SLOT strategy, note available free slots or auto-fill future FREE slots
    if strategy == "FREE_SLOT" and combined.cancelled_slot_ids:
        free_count = ScheduleSlot.objects.filter(
            semester=semester,
            section__in=affected_sections,
            status=ScheduleSlot.Status.FREE,
            date__gte=target_date,
        ).count()
        if free_count:
            combined.alert_message = (
                f"Displaced classes checked against {free_count} available free slot(s). "
                f"Remaining topics shifted forward."
            )
        else:
            combined.alert_message = (
                "No free slots were available — displaced classes were shifted forward to the next class."
            )

    # If user picked EXTEND_CALENDAR and there is overflow, extend AcademicCalendar.end_date with an alert!
    if strategy == "EXTEND_CALENDAR" and combined.cancelled_slot_ids:
        for ov in combined.overflow:
            for (sec_id, subj_id), s in sample_slots.items():
                if s.section.code == ov["section"] and s.subject.code == ov["subject"]:
                    overflow_pairs[(sec_id, subj_id)].append(ov)
                    break
        ext_info = extend_calendar_for_overflow(
            semester=semester,
            overflow_pairs=overflow_pairs,
            sample_slots=sample_slots,
        )
        if ext_info is not None:
            combined.extended_from = ext_info.extended_from
            combined.extended_to = ext_info.extended_to
            combined.created_extension_slot_ids = ext_info.created_slot_ids
            combined.alert_message = (
                f"ALERT: Curriculum end date automatically extended from "
                f"{ext_info.extended_from.strftime('%d %b %Y')} to "
                f"{ext_info.extended_to.strftime('%d %b %Y')} "
                f"(added {len(ext_info.created_slot_ids)} makeup slot(s))."
            )
        else:
            combined.alert_message = (
                "Auto-adjust completed: all displaced topics fit inside the existing semester dates — "
                "no end-date extension was needed."
            )

    # Build human-readable "Where did the cancelled lecture go?" movements list.
    cancelled_qs = (
        ScheduleSlot.objects.filter(pk__in=combined.cancelled_slot_ids)
        .select_related("section", "subject")
        .order_by("date", "start_minute", "section__code")
    )
    shifted_by_pair: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for st in combined.shifted_topics:
        shifted_by_pair[(st["section"], st["subject"])].append(st)

    movements: list[dict] = []
    for cs in cancelled_qs:
        if not cs.subject_id:
            continue
        pair_shifts = shifted_by_pair.get((cs.section.code, cs.subject.code), [])
        if pair_shifts:
            dest = pair_shifts[0]
            dest_label = f"{dest['date']} (P{dest['slot_index']})"
            if len(pair_shifts) > 1:
                dest_label += f" +{len(pair_shifts) - 1} more slot(s)"
            topics_label = ", ".join(dest["new_topics"][:3])
        elif combined.extended_to:
            dest_label = f"Extended end date → {combined.extended_to.strftime('%d %b %Y')}"
            topics_label = "Auto-created makeup slot"
        else:
            dest_label = "Overflow (no future slot remaining)"
            topics_label = "Needs extra slot"
        movements.append(
            {
                "section": cs.section.code,
                "subject": cs.subject.code,
                "from_date": cs.date.strftime("%a %d %b"),
                "from_time": f"{cs.start_time.strftime('%H:%M')}–{cs.end_time.strftime('%H:%M')}",
                "to_label": dest_label,
                "topics": topics_label,
            }
        )
    combined.movements = movements

    return combined


def _insert_event_moving_to_date(
    *,
    semester: Semester,
    title: str,
    event_type: str,
    target_date: date,
    start_minute: int,
    end_minute: int,
    affected_sections: list[Section],
    actor,
    speaker_name: str,
    speaker_mentor: Mentor | None,
    room: Room | None,
    move_to_date: date,
    move_to_start_minute: int | None,
    now: datetime | None,
) -> EventOverrideResult:
    """Insert an event and move each displaced class to move_to_date (only if target slot is FREE or empty)."""
    if actor is not None:
        require_service_role(
            actor,
            (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
            entity_type="Semester",
            entity_id=str(semester.pk),
        )
    if end_minute <= start_minute or start_minute < 0 or end_minute > 1440:
        raise ScheduleOperationError("Invalid event time window.")
    if not affected_sections:
        raise ScheduleOperationError("At least one affected section is required.")
    assert_window_in_future(target_date, start_minute, now=now)

    calendar = semester.calendar
    bell_slots = _overlapping_bell_slots(calendar, start_minute, end_minute)
    if not bell_slots:
        raise ScheduleOperationError(
            f"No CLASS bell slots overlap {start_minute // 60:02d}:{start_minute % 60:02d}"
            f"-{end_minute // 60:02d}:{end_minute % 60:02d} IST."
        )

    all_class_bells = list(
        BellSlot.objects.filter(calendar=calendar, slot_type=BellSlot.SlotType.CLASS).order_by(
            "start_minute", "slot_index"
        )
    )
    if not all_class_bells:
        raise ScheduleOperationError("No CLASS bell slots configured for this semester.")

    with transaction.atomic():
        semester = lock_rows(Semester.objects.filter(pk=semester.pk)).get()
        section_ids = {s.pk for s in affected_sections}
        overlapping_slots = list(
            lock_rows(
                ScheduleSlot.objects.filter(
                    semester=semester,
                    section_id__in=section_ids,
                    date=target_date,
                    start_minute__lt=end_minute,
                    end_minute__gt=start_minute,
                )
                .exclude(status=ScheduleSlot.Status.CANCELLED_BY_EVENT)
                .select_related("section", "subject", "assigned_mentor", "room", "bell_slot"),
                order_by=("date", "start_minute", "pk"),
            )
        )
        for s in overlapping_slots:
            assert_slot_mutable(s, now=now)

        # Pre-check every destination slot on move_to_date BEFORE making any changes!
        plan_moves: list[tuple[ScheduleSlot, BellSlot, ScheduleSlot | None]] = []
        used_target_bells: set[tuple[int, int]] = set()
        for src in overlapping_slots:
            if src.status == ScheduleSlot.Status.FREE:
                continue
            if not src.subject_id and src.status != ScheduleSlot.Status.EVENT:
                continue
            desired_start = move_to_start_minute if move_to_start_minute is not None else src.start_minute
            # Pick the bell matching desired_start (or next unused bell on move_to_date if multiple classes displaced)
            candidate_bell = next(
                (
                    b
                    for b in all_class_bells
                    if b.start_minute >= desired_start and (src.section_id, b.pk) not in used_target_bells
                ),
                None,
            ) or next(
                (b for b in all_class_bells if (src.section_id, b.pk) not in used_target_bells),
                None,
            )
            if candidate_bell is None:
                raise ScheduleOperationError(
                    f"No available bell slot left on {move_to_date.strftime('%d %b %Y')} for Sec {src.section.code}."
                )
            used_target_bells.add((src.section_id, candidate_bell.pk))

            existing = (
                ScheduleSlot.objects.filter(
                    semester=semester,
                    section_id=src.section_id,
                    date=move_to_date,
                    start_minute__lt=candidate_bell.end_minute,
                    end_minute__gt=candidate_bell.start_minute,
                )
                .exclude(status=ScheduleSlot.Status.CANCELLED_BY_EVENT)
                .select_related("subject", "section")
                .first()
            )
            if existing is not None and existing.status != ScheduleSlot.Status.FREE:
                label = existing.subject.code if existing.subject_id else (existing.notes or existing.status)
                raise ConflictError(
                    f"A session is already scheduled on {move_to_date.strftime('%d %b %Y')} "
                    f"({candidate_bell.start_time.strftime('%H:%M')}–{candidate_bell.end_time.strftime('%H:%M')}) "
                    f"for Sec {src.section.code}: {label}. "
                    f"Please mark that session as Free first, then try moving this class again."
                )
            plan_moves.append((src, candidate_bell, existing))

        # All checks passed! Create event override & snapshot.
        event = EventOverride.objects.create(
            semester=semester,
            title=title,
            event_type=event_type,
            date=target_date,
            start_minute=start_minute,
            end_minute=end_minute,
            speaker_name=speaker_name,
            speaker_mentor=speaker_mentor,
            room=room,
            status=EventOverride.Status.APPLIED,
            is_same_day_auto=True,
            created_by=actor if getattr(actor, "is_authenticated", False) else None,
        )
        event.affected_sections.set(affected_sections)

        movements: list[dict] = []
        shifted_topics: list[dict] = []
        for src, tgt_bell, existing_free in plan_moves:
            allocs = list(src.allocations.filter(is_delivered=False))
            subj_code = src.subject.code
            sec_code = src.section.code
            from_date_str = src.date.strftime("%a %d %b")
            from_time_str = f"{src.start_time.strftime('%H:%M')}–{src.end_time.strftime('%H:%M')}"

            # Free up src first so mentor/room triggers don't conflict on same-day moves
            src_payload = {
                "subject_id": src.subject_id,
                "faculty_mapping_id": src.faculty_mapping_id,
                "assigned_mentor_id": src.assigned_mentor_id,
                "mentor_assignment_role": src.mentor_assignment_role,
                "room_id": src.room_id,
                "notes": src.notes,
            }
            src.status = ScheduleSlot.Status.CANCELLED_BY_EVENT
            src.cancelled_by_event = event
            src.assigned_mentor_id = None
            src.room_id = None
            src.version += 1
            src.save()

            orig_notes = src.notes or ""
            orig_mentor = src.assigned_mentor.full_name if src.assigned_mentor_id else ""
            if existing_free is not None:
                dest_slot = existing_free
                for fname, val in src_payload.items():
                    setattr(dest_slot, fname, val)
                dest_slot.status = ScheduleSlot.Status.PLANNED
                dest_slot.notes = orig_notes
                dest_slot.version += 1
                dest_slot.save()
            else:
                dest_slot = ScheduleSlot.objects.create(
                    date=move_to_date,
                    bell_slot=tgt_bell,
                    slot_index=tgt_bell.slot_index,
                    start_time=tgt_bell.start_time,
                    end_time=tgt_bell.end_time,
                    start_minute=tgt_bell.start_minute,
                    end_minute=tgt_bell.end_minute,
                    duration_weight=tgt_bell.slot_weight,
                    semester=semester,
                    section_id=src.section_id,
                    status=ScheduleSlot.Status.PLANNED,
                    **{**src_payload, "notes": orig_notes},
                )

            if allocs:
                SlotTopicAllocation.objects.filter(pk__in=[a.pk for a in allocs]).update(schedule_slot=dest_slot)

            to_time_str = f"{tgt_bell.start_time.strftime('%H:%M')}–{tgt_bell.end_time.strftime('%H:%M')}"
            to_label = f"{move_to_date.strftime('%a %d %b %Y')} (P{tgt_bell.slot_index}, {to_time_str})"
            movements.append(
                {
                    "section": sec_code,
                    "subject": subj_code,
                    "from_date": from_date_str,
                    "from_time": from_time_str,
                    "to_label": to_label,
                    "topics": "",
                }
            )
            shifted_topics.append(
                {
                    "slot_id": dest_slot.pk,
                    "from_date": from_date_str,
                    "from_time": from_time_str,
                    "date": move_to_date.isoformat(),
                    "to_date_label": move_to_date.strftime("%a %d %b"),
                    "to_time": to_time_str,
                    "slot_index": tgt_bell.slot_index,
                    "section": sec_code,
                    "subject": subj_code,
                    "mentor": orig_mentor,
                    "old_topics": [],
                    "new_topics": [],
                }
            )

        # Cancel any remaining non-subject overlapping slots (e.g. FREE)
        moved_ids = {m[0].pk for m in plan_moves}
        for s in overlapping_slots:
            if s.pk not in moved_ids:
                s.status = ScheduleSlot.Status.CANCELLED_BY_EVENT
                s.cancelled_by_event = event
                s.version += 1
                s.save(update_fields=["status", "cancelled_by_event", "version", "updated_at"])

        # Create EVENT slot(s)
        event_slots_to_create = []
        for sec in affected_sections:
            for bs in bell_slots:
                ev_start = max(bs.start_minute, start_minute)
                ev_end = min(bs.end_minute, end_minute)
                event_slots_to_create.append(
                    ScheduleSlot(
                        date=target_date,
                        bell_slot=bs,
                        slot_index=bs.slot_index,
                        start_time=minutes_to_time(ev_start),
                        end_time=minutes_to_time(ev_end),
                        start_minute=ev_start,
                        end_minute=ev_end,
                        duration_weight=bs.slot_weight,
                        semester=semester,
                        section=sec,
                        subject=None,
                        assigned_mentor=speaker_mentor,
                        mentor_assignment_role=(
                            ScheduleSlot.AssignmentRole.EVENT_SPEAKER
                            if speaker_mentor is not None
                            else ScheduleSlot.AssignmentRole.NONE
                        ),
                        room=room,
                        status=ScheduleSlot.Status.EVENT,
                        event_override=event,
                        notes=title,
                    )
                )
        created_event_slots = ScheduleSlot.objects.bulk_create(event_slots_to_create, batch_size=500)

        event.impact_summary = {
            "cancelled_slot_ids": [s.pk for s in overlapping_slots],
            "event_slot_ids": [s.pk for s in created_event_slots],
            "shifted_topics": shifted_topics,
        }
        event.save(update_fields=["impact_summary", "updated_at"])

        # If the event date or move_to_date is beyond the semester end date, extend the calendar
        # so EVERY scheduled event and moved session appears in the timetable!
        extended_from = None
        extended_to = None
        alert_message = ""
        furthest_date = max(target_date, move_to_date) if movements else target_date
        if furthest_date > calendar.end_date:
            extended_from = calendar.end_date
            extended_to = furthest_date
            calendar.end_date = furthest_date
            calendar.save(update_fields=["end_date"])
            alert_message = (
                f"ALERT: Scheduled session(s) extend past the semester end date "
                f"({extended_from.strftime('%d %b %Y')}). Calendar automatically extended to "
                f"{furthest_date.strftime('%d %b %Y')} so all sessions appear in the timetable."
            )

        record_audit_log(
            actor=actor,
            action="EVENT_OVERRIDE_MOVE_TO_DATE",
            entity_type="EventOverride",
            entity_id=str(event.pk),
            old_value={"cancelled_slot_ids": [s.pk for s in overlapping_slots]},
            new_value={
                "move_to_date": move_to_date.isoformat(),
                "movements": movements,
                "extended_calendar_to": extended_to.isoformat() if extended_to else None,
            },
            reason=f"Moved displaced classes to {move_to_date} for event '{title}'.",
        )

    return EventOverrideResult(
        event=event,
        cancelled_slot_ids=[s.pk for s in overlapping_slots],
        event_slot_ids=[s.pk for s in created_event_slots],
        shifted_topics=shifted_topics,
        movements=movements,
        recurrence_dates=[target_date.isoformat()],
        displacement_strategy="SHIFT_TO_DATE",
        extended_from=extended_from,
        extended_to=extended_to,
        alert_message=alert_message,
    )


def _insert_event_auto_first_open(
    *,
    semester: Semester,
    title: str,
    event_type: str,
    target_date: date,
    start_minute: int,
    end_minute: int,
    affected_sections: list[Section],
    actor,
    speaker_name: str,
    speaker_mentor: Mentor | None,
    room: Room | None,
    now: datetime | None,
) -> EventOverrideResult:
    """Insert a 1-day event and auto-move each displaced class to the very first FREE/open slot in future."""
    if actor is not None:
        require_service_role(
            actor,
            (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
            entity_type="Semester",
            entity_id=str(semester.pk),
        )
    if end_minute <= start_minute or start_minute < 0 or end_minute > 1440:
        raise ScheduleOperationError("Invalid event time window.")
    if not affected_sections:
        raise ScheduleOperationError("At least one affected section is required.")
    assert_window_in_future(target_date, start_minute, now=now)

    calendar = semester.calendar
    bell_slots = _overlapping_bell_slots(calendar, start_minute, end_minute)
    if not bell_slots:
        raise ScheduleOperationError(
            f"No CLASS bell slots overlap {start_minute // 60:02d}:{start_minute % 60:02d}"
            f"-{end_minute // 60:02d}:{end_minute % 60:02d} IST."
        )

    all_class_bells = list(
        BellSlot.objects.filter(calendar=calendar, slot_type=BellSlot.SlotType.CLASS).order_by(
            "start_minute", "slot_index"
        )
    )
    working = set(calendar.working_weekdays or [0, 1, 2, 3, 4])
    holiday_dates = set(Holiday.objects.filter(calendar=calendar).values_list("date", flat=True))

    with transaction.atomic():
        semester = lock_rows(Semester.objects.filter(pk=semester.pk)).get()
        section_ids = {s.pk for s in affected_sections}
        overlapping_slots = list(
            lock_rows(
                ScheduleSlot.objects.filter(
                    semester=semester,
                    section_id__in=section_ids,
                    date=target_date,
                    start_minute__lt=end_minute,
                    end_minute__gt=start_minute,
                )
                .exclude(status=ScheduleSlot.Status.CANCELLED_BY_EVENT)
                .select_related("section", "subject", "assigned_mentor", "room", "bell_slot"),
                order_by=("date", "start_minute", "pk"),
            )
        )
        for s in overlapping_slots:
            assert_slot_mutable(s, now=now)

        event = EventOverride.objects.create(
            semester=semester,
            title=title,
            event_type=event_type,
            date=target_date,
            start_minute=start_minute,
            end_minute=end_minute,
            speaker_name=speaker_name,
            speaker_mentor=speaker_mentor,
            room=room,
            status=EventOverride.Status.APPLIED,
            is_same_day_auto=True,
            created_by=actor if getattr(actor, "is_authenticated", False) else None,
        )
        event.affected_sections.set(affected_sections)

        movements: list[dict] = []
        shifted_topics: list[dict] = []
        reserved_keys: set[tuple[int, date, int]] = set()
        furthest_date = target_date
        moved_ids: set[int] = set()

        def _find_first_open_slot(src: ScheduleSlot) -> tuple[date, BellSlot, ScheduleSlot | None]:
            # Only consider bell slots matching the exact duration/weight of the displaced session
            # so a 1.50 session never gets shrunk into a 1.00 slot; if none exist before end_date,
            # scanning continues past end_date and auto-extends the semester with an ALERT warning.
            matching_bells = [
                b for b in all_class_bells if b.slot_weight == src.duration_weight
            ] or all_class_bells
            # Scan future slots starting from target_date (strictly after src window) up to 120 working days ahead
            cur_d = target_date
            checked_days = 0
            while checked_days < 120:
                if cur_d.weekday() in working and cur_d not in holiday_dates:
                    checked_days += 1
                    for bell in matching_bells:
                        if cur_d == target_date and bell.start_minute < end_minute:
                            continue
                        if (src.section_id, cur_d, bell.pk) in reserved_keys:
                            continue
                        existing = (
                            ScheduleSlot.objects.filter(
                                semester=semester,
                                section_id=src.section_id,
                                date=cur_d,
                                start_minute__lt=bell.end_minute,
                                end_minute__gt=bell.start_minute,
                            )
                            .exclude(status=ScheduleSlot.Status.CANCELLED_BY_EVENT)
                            .first()
                        )
                        if existing is not None and existing.status != ScheduleSlot.Status.FREE:
                            continue
                        # Check mentor & room are free at (cur_d, bell)
                        if src.assigned_mentor_id:
                            m_clash = ScheduleSlot.objects.filter(
                                assigned_mentor_id=src.assigned_mentor_id,
                                date=cur_d,
                                merged_into_slot__isnull=True,
                                status__in=["PLANNED", "DELIVERED", "EVENT"],
                                start_minute__lt=bell.end_minute,
                                end_minute__gt=bell.start_minute,
                            ).exclude(pk=src.pk).exists()
                            if m_clash:
                                continue
                        if src.room_id:
                            r_clash = ScheduleSlot.objects.filter(
                                room_id=src.room_id,
                                date=cur_d,
                                merged_into_slot__isnull=True,
                                status__in=["PLANNED", "DELIVERED", "EVENT"],
                                start_minute__lt=bell.end_minute,
                                end_minute__gt=bell.start_minute,
                            ).exclude(pk=src.pk).exists()
                            if r_clash:
                                continue
                        return cur_d, bell, existing
                cur_d += timedelta(days=1)
            raise ScheduleOperationError(
                f"No free/open slot found in the next 120 working days for Sec {src.section.code}."
            )

        for src in overlapping_slots:
            if src.status == ScheduleSlot.Status.FREE:
                continue
            if not src.subject_id and src.status != ScheduleSlot.Status.EVENT:
                continue
            dest_date, dest_bell, existing_free = _find_first_open_slot(src)
            reserved_keys.add((src.section_id, dest_date, dest_bell.pk))
            if dest_date > furthest_date:
                furthest_date = dest_date

            allocs = list(src.allocations.filter(is_delivered=False))
            subj_code = src.subject.code if src.subject_id else (src.notes or "EVENT")
            sec_code = src.section.code
            from_date_str = src.date.strftime("%a %d %b")
            from_time_str = f"{src.start_time.strftime('%H:%M')}–{src.end_time.strftime('%H:%M')}"

            src_payload = {
                "subject_id": src.subject_id,
                "event_override_id": src.event_override_id,
                "faculty_mapping_id": src.faculty_mapping_id,
                "assigned_mentor_id": src.assigned_mentor_id,
                "mentor_assignment_role": src.mentor_assignment_role,
                "room_id": src.room_id,
            }
            orig_status = src.status
            src.status = ScheduleSlot.Status.CANCELLED_BY_EVENT
            src.cancelled_by_event = event
            src.assigned_mentor_id = None
            src.room_id = None
            src.version += 1
            src.save()
            moved_ids.add(src.pk)

            dest_status = ScheduleSlot.Status.EVENT if orig_status == ScheduleSlot.Status.EVENT else ScheduleSlot.Status.PLANNED
            preserved_notes = (
                (src.event_override.title if src.event_override_id else (src.notes or ""))
                if orig_status == ScheduleSlot.Status.EVENT
                else (src.notes or "")
            )
            orig_mentor = src.assigned_mentor.full_name if src.assigned_mentor_id else ""
            if existing_free is not None:
                dest_slot = existing_free
                for fname, val in src_payload.items():
                    setattr(dest_slot, fname, val)
                dest_slot.status = dest_status
                dest_slot.notes = preserved_notes
                dest_slot.version += 1
                dest_slot.save()
            else:
                dest_slot = ScheduleSlot.objects.create(
                    date=dest_date,
                    bell_slot=dest_bell,
                    slot_index=dest_bell.slot_index,
                    start_time=dest_bell.start_time,
                    end_time=dest_bell.end_time,
                    start_minute=dest_bell.start_minute,
                    end_minute=dest_bell.end_minute,
                    duration_weight=dest_bell.slot_weight,
                    semester=semester,
                    section_id=src.section_id,
                    status=dest_status,
                    notes=preserved_notes,
                    **src_payload,
                )

            if allocs:
                SlotTopicAllocation.objects.filter(pk__in=[a.pk for a in allocs]).update(schedule_slot=dest_slot)

            to_time_str = f"{dest_bell.start_time.strftime('%H:%M')}–{dest_bell.end_time.strftime('%H:%M')}"
            to_label = f"{dest_date.strftime('%a %d %b %Y')} (P{dest_bell.slot_index}, {to_time_str})"
            movements.append(
                {
                    "section": sec_code,
                    "subject": subj_code,
                    "from_date": from_date_str,
                    "from_time": from_time_str,
                    "to_label": to_label,
                    "topics": "",
                }
            )
            shifted_topics.append(
                {
                    "slot_id": dest_slot.pk,
                    "from_date": from_date_str,
                    "from_time": from_time_str,
                    "date": dest_date.isoformat(),
                    "to_date_label": dest_date.strftime("%a %d %b"),
                    "to_time": to_time_str,
                    "slot_index": dest_bell.slot_index,
                    "section": sec_code,
                    "subject": subj_code,
                    "mentor": orig_mentor,
                    "old_topics": [],
                    "new_topics": [],
                }
            )

        for s in overlapping_slots:
            if s.pk not in moved_ids:
                s.status = ScheduleSlot.Status.CANCELLED_BY_EVENT
                s.cancelled_by_event = event
                s.version += 1
                s.save(update_fields=["status", "cancelled_by_event", "version", "updated_at"])

        event_slots_to_create = []
        for sec in affected_sections:
            for bs in bell_slots:
                ev_start = max(bs.start_minute, start_minute)
                ev_end = min(bs.end_minute, end_minute)
                event_slots_to_create.append(
                    ScheduleSlot(
                        date=target_date,
                        bell_slot=bs,
                        slot_index=bs.slot_index,
                        start_time=minutes_to_time(ev_start),
                        end_time=minutes_to_time(ev_end),
                        start_minute=ev_start,
                        end_minute=ev_end,
                        duration_weight=bs.slot_weight,
                        semester=semester,
                        section=sec,
                        subject=None,
                        assigned_mentor=speaker_mentor,
                        mentor_assignment_role=(
                            ScheduleSlot.AssignmentRole.EVENT_SPEAKER
                            if speaker_mentor is not None
                            else ScheduleSlot.AssignmentRole.NONE
                        ),
                        room=room,
                        status=ScheduleSlot.Status.EVENT,
                        event_override=event,
                        notes=title,
                    )
                )
        created_event_slots = ScheduleSlot.objects.bulk_create(event_slots_to_create, batch_size=500)

        event.impact_summary = {
            "cancelled_slot_ids": [s.pk for s in overlapping_slots],
            "event_slot_ids": [s.pk for s in created_event_slots],
            "shifted_topics": shifted_topics,
        }
        event.save(update_fields=["impact_summary", "updated_at"])

        extended_from = None
        extended_to = None
        alert_message = ""
        if furthest_date > calendar.end_date:
            extended_from = calendar.end_date
            extended_to = furthest_date
            calendar.end_date = furthest_date
            calendar.save(update_fields=["end_date"])
            alert_message = (
                f"ALERT: Moved session(s) to the first open slot past semester end date "
                f"({extended_from.strftime('%d %b %Y')}). Calendar automatically extended to "
                f"{furthest_date.strftime('%d %b %Y')}."
            )

        record_audit_log(
            actor=actor,
            action="EVENT_OVERRIDE_AUTO_FIRST_OPEN",
            entity_type="EventOverride",
            entity_id=str(event.pk),
            old_value={"cancelled_slot_ids": [s.pk for s in overlapping_slots]},
            new_value={
                "movements": movements,
                "extended_calendar_to": extended_to.isoformat() if extended_to else None,
            },
            reason=f"Auto-moved displaced classes to first open slot in future for '{title}'.",
        )

    return EventOverrideResult(
        event=event,
        cancelled_slot_ids=[s.pk for s in overlapping_slots],
        event_slot_ids=[s.pk for s in created_event_slots],
        shifted_topics=shifted_topics,
        movements=movements,
        recurrence_dates=[target_date.isoformat()],
        displacement_strategy="AUTO_FIRST_OPEN",
        extended_from=extended_from,
        extended_to=extended_to,
        alert_message=alert_message,
    )


def preview_bulk_reprojection(**kwargs) -> PendingReprojection:
    return ReprojectionService().preview_bulk_reprojection(**kwargs)


def confirm_bulk_reprojection(pending: PendingReprojection, **kwargs) -> PendingReprojection:
    return ReprojectionService().confirm_bulk_reprojection(pending, **kwargs)
