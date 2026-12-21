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


def preview_bulk_reprojection(**kwargs) -> PendingReprojection:
    return ReprojectionService().preview_bulk_reprojection(**kwargs)


def confirm_bulk_reprojection(pending: PendingReprojection, **kwargs) -> PendingReprojection:
    return ReprojectionService().confirm_bulk_reprojection(pending, **kwargs)
