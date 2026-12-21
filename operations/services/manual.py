from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from django.db import transaction

from academics.models import Mentor, Room
from accounts.models import User
from accounts.permissions import require_service_role
from core.db import lock_rows
from core.time_utils import ist_now
from operations.audit import record_audit_log
from operations.models import DeliveryLog
from scheduling.models import ScheduleSlot, SlotTopicAllocation
from scheduling.services.conflicts import MentorAvailabilityIndex, RoomAvailabilityIndex

from .guards import (
    ConflictError,
    ScheduleOperationError,
    assert_slot_deliverable,
    assert_slot_mutable,
    enqueue_webhook,
    serialize_slot_state,
)

_UNSET = object()


def edit_slot_manually(
    slot: ScheduleSlot,
    *,
    actor,
    reason: str,
    assigned_mentor=_UNSET,
    room=_UNSET,
    notes=_UNSET,
    status=_UNSET,
    now: datetime | None = None,
) -> ScheduleSlot:
    """FR-11: Manual slot edit requiring a non-empty audit reason."""
    require_service_role(
        actor,
        (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
        entity_type="ScheduleSlot",
        entity_id=str(slot.pk),
    )
    if not (reason or "").strip():
        raise ScheduleOperationError("A non-empty reason is required for manual slot edits.")

    with transaction.atomic():
        slot = lock_rows(
            ScheduleSlot.objects.select_related(
                "section", "subject", "semester", "room", "faculty_mapping"
            ).filter(pk=slot.pk)
        ).get()
        assert_slot_mutable(slot, now=now)
        old_state = serialize_slot_state(slot)

        if assigned_mentor is not _UNSET and assigned_mentor is not None:
            if not isinstance(assigned_mentor, Mentor):
                assigned_mentor = Mentor.objects.get(pk=assigned_mentor)
            avail = MentorAvailabilityIndex(max_daily_by_mentor={assigned_mentor.pk: assigned_mentor.max_daily_slots})
            avail.load_existing_slots(start_date=slot.date, end_date=slot.date, exclude_slot_ids={slot.pk})
            avail.load_leaves(start_date=slot.date, end_date=slot.date, mentor_ids={assigned_mentor.pk})
            if not avail.can_book(
                assigned_mentor.pk, slot.date, slot.start_minute, slot.end_minute, respect_daily_cap=False
            ):
                raise ConflictError(f"Mentor {assigned_mentor.full_name} is unavailable for this slot window.")
            slot.assigned_mentor = assigned_mentor
            slot.mentor_assignment_role = (
                assigned_mentor.mentor_type
                if slot.faculty_mapping_id and slot.faculty_mapping.mapping_mode == "CO_PRIMARY"
                else ScheduleSlot.AssignmentRole.PRIMARY
            )
            if status is _UNSET and slot.status == ScheduleSlot.Status.PENDING_SPLIT:
                slot.status = ScheduleSlot.Status.PLANNED
        elif assigned_mentor is None:
            slot.assigned_mentor = None
            slot.mentor_assignment_role = ScheduleSlot.AssignmentRole.NONE

        if room is not _UNSET:
            if room is not None and not isinstance(room, Room):
                room = Room.objects.get(pk=room)
            if room is not None:
                r_avail = RoomAvailabilityIndex()
                r_avail.load_existing_slots(start_date=slot.date, end_date=slot.date, exclude_slot_ids={slot.pk})
                if not r_avail.can_book(room.pk, slot.date, slot.start_minute, slot.end_minute):
                    raise ConflictError(f"Room {room.code} is already occupied during this slot window.")
            slot.room = room

        if status is not _UNSET:
            if status in {ScheduleSlot.Status.CANCELLED_BY_EVENT, ScheduleSlot.Status.EVENT, ScheduleSlot.Status.MERGED}:
                raise ScheduleOperationError(
                    f"Use the dedicated EventOverride/Merge service to transition a slot to {status}."
                )
            slot.status = status

        if notes is not _UNSET:
            slot.notes = notes

        slot.version += 1
        slot.save()

        sem = slot.semester
        sem.schedule_version += 1
        sem.save(update_fields=["schedule_version", "updated_at"])

        record_audit_log(
            actor=actor,
            action="SLOT_MANUAL_EDIT",
            entity_type="ScheduleSlot",
            entity_id=str(slot.pk),
            old_value=old_state,
            new_value=serialize_slot_state(slot),
            reason=reason.strip(),
        )
        enqueue_webhook("slot.updated", {"slot_id": slot.pk, "reason": reason.strip()})
        return slot


def mark_slot_delivered(
    slot: ScheduleSlot,
    *,
    actor,
    delivered_topic_ids: list[int] | None = None,
    now: datetime | None = None,
) -> ScheduleSlot:
    """Mark a slot (and optional subset of fractional topics) DELIVERED with DeliveryLog attribution."""
    if actor is not None:
        if actor.is_authenticated and actor.role == User.Role.MENTOR:
            allowed_mentor_user = slot.assigned_mentor.user_id if slot.assigned_mentor_id else None
            if actor.pk != allowed_mentor_user:
                require_service_role(
                    actor,
                    (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
                    entity_type="ScheduleSlot",
                    entity_id=str(slot.pk),
                )
        else:
            require_service_role(
                actor,
                (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
                entity_type="ScheduleSlot",
                entity_id=str(slot.pk),
            )

    with transaction.atomic():
        slot = lock_rows(
            ScheduleSlot.objects.select_related("section", "subject", "assigned_mentor").filter(pk=slot.pk)
        ).get()
        assert_slot_deliverable(slot, now=now)
        old_state = serialize_slot_state(slot)
        delivered_ts = now or ist_now()
        auth_actor = actor if getattr(actor, "is_authenticated", False) else None

        slot.status = ScheduleSlot.Status.DELIVERED
        slot.delivered_at = delivered_ts
        slot.delivered_by = auth_actor
        slot.version += 1
        slot.save()

        allocs = list(slot.allocations.all())
        weight_delivered = Decimal("0.00")
        for alloc in allocs:
            mark = True if delivered_topic_ids is None else (alloc.syllabus_node_id in delivered_topic_ids)
            if mark:
                alloc.is_delivered = True
                weight_delivered += alloc.allocated_weight
        if allocs:
            SlotTopicAllocation.objects.bulk_update(allocs, ["is_delivered"])

        DeliveryLog.objects.create(
            schedule_slot=slot,
            section_code=slot.section.code,
            subject_code=slot.subject.code if slot.subject_id else "EVENT",
            assigned_mentor_id=slot.assigned_mentor_id,
            mentor_type=slot.mentor_assignment_role or (
                slot.assigned_mentor.mentor_type if slot.assigned_mentor_id else ""
            ),
            weight_delivered=weight_delivered,
            marked_by=auth_actor,
        )

        # Also propagate delivery attribution to any MERGED guest slots hosted here.
        guests = list(slot.merged_guest_slots.select_related("section", "subject"))
        for guest in guests:
            guest.delivered_at = delivered_ts
            guest.delivered_by = auth_actor
            guest.version += 1
            guest.save(update_fields=["delivered_at", "delivered_by", "version", "updated_at"])
            g_allocs = list(guest.allocations.all())
            g_weight = Decimal("0.00")
            for ga in g_allocs:
                if delivered_topic_ids is None or ga.syllabus_node_id in delivered_topic_ids:
                    ga.is_delivered = True
                    g_weight += ga.allocated_weight
            if g_allocs:
                SlotTopicAllocation.objects.bulk_update(g_allocs, ["is_delivered"])
            DeliveryLog.objects.create(
                schedule_slot=guest,
                section_code=guest.section.code,
                subject_code=guest.subject.code if guest.subject_id else "EVENT",
                assigned_mentor_id=slot.assigned_mentor_id,
                mentor_type=slot.mentor_assignment_role,
                weight_delivered=g_weight,
                marked_by=auth_actor,
            )

        record_audit_log(
            actor=actor,
            action="SLOT_DELIVERED",
            entity_type="ScheduleSlot",
            entity_id=str(slot.pk),
            old_value=old_state,
            new_value={
                **serialize_slot_state(slot),
                "weight_delivered": str(weight_delivered),
                "merged_guests_updated": [g.pk for g in guests],
            },
            reason="Marked slot delivered",
        )
        enqueue_webhook(
            "slot.delivered",
            {"slot_id": slot.pk, "weight_delivered": str(weight_delivered)},
        )
        return slot
