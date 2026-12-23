from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from django.db import transaction
from django.db.models import Q

from academics.models import Mentor
from accounts.models import User
from accounts.permissions import require_service_role
from core.db import lock_rows
from operations.audit import record_audit_log
from operations.models import MentorLeave
from scheduling.models import FacultyMapping, FacultyMappingSecondary, ScheduleSlot, SlotTopicAllocation
from scheduling.services.conflicts import (
    MentorAvailabilityIndex,
    mapping_reserved_mentor_ids,
)
from scheduling.services.packing import (
    SlotCapacity,
    extract_demands_from_allocations,
    pack_topics_into_slots,
)

from .guards import (
    ConflictError,
    ScheduleOperationError,
    assert_slot_mutable,
    enqueue_webhook,
    serialize_slot_state,
)


@dataclass
class LeaveResolutionResult:
    slot_id: int
    mode_applied: str
    assigned_mentor_id: int | None = None
    merged_into_slot_id: int | None = None
    warnings: list[str] = field(default_factory=list)
    overflow: list[dict] = field(default_factory=list)


def _topic_codes_for_slot(slot: ScheduleSlot) -> list[str]:
    return list(
        slot.allocations.select_related("syllabus_node")
        .order_by("sequence_in_slot")
        .values_list("syllabus_node__code", flat=True)
    )


def _build_availability_for_date(
    target_date: date,
    mentor_ids: set[int],
    exclude_slot_ids: set[int],
) -> MentorAvailabilityIndex:
    mentors = Mentor.objects.filter(id__in=mentor_ids).only("id", "max_daily_slots")
    idx = MentorAvailabilityIndex(max_daily_by_mentor={m.pk: m.max_daily_slots for m in mentors})
    idx.load_existing_slots(
        start_date=target_date,
        end_date=target_date,
        exclude_slot_ids=exclude_slot_ids,
    )
    idx.load_leaves(
        start_date=target_date,
        end_date=target_date,
        mentor_ids=mentor_ids,
    )
    return idx


def get_resolution_options(slot: ScheduleSlot, *, now: datetime | None = None) -> dict:
    """Return available Secondary mentors and compatible parallel sections for FR-06 modal."""
    assert_slot_mutable(slot, now=now)
    available_secondaries: list[dict] = []
    is_primary_only = (
        slot.section.section_type == "OJT"
        or (slot.faculty_mapping_id is not None and not slot.faculty_mapping.allow_secondary)
    )
    if slot.faculty_mapping_id and not is_primary_only:
        sec_links = list(
            FacultyMappingSecondary.objects.filter(faculty_mapping_id=slot.faculty_mapping_id)
            .select_related("mentor")
            .order_by("priority_order", "mentor__full_name")
        )
        sec_mentor_ids = {link.mentor_id for link in sec_links if link.mentor.is_active}
        if sec_mentor_ids:
            avail = _build_availability_for_date(slot.date, sec_mentor_ids, {slot.pk})
            for link in sec_links:
                if not link.mentor.is_active:
                    continue
                if avail.can_book(link.mentor_id, slot.date, slot.start_minute, slot.end_minute):
                    available_secondaries.append(
                        {
                            "mentor_id": link.mentor_id,
                            "full_name": link.mentor.full_name,
                            "mentor_type": link.mentor.mentor_type,
                            "priority_order": link.priority_order,
                        }
                    )

    guest_topics = _topic_codes_for_slot(slot)
    compatible_hosts: list[dict] = []
    if slot.subject_id:
        host_candidates = (
            ScheduleSlot.objects.filter(
                semester_id=slot.semester_id,
                subject_id=slot.subject_id,
                date=slot.date,
                start_minute__lt=slot.end_minute,
                end_minute__gt=slot.start_minute,
                merged_into_slot__isnull=True,
                status__in=[ScheduleSlot.Status.PLANNED, ScheduleSlot.Status.PENDING_SPLIT],
            )
            .exclude(pk=slot.pk)
            .select_related("section", "assigned_mentor", "room")
            .prefetch_related("allocations__syllabus_node")
        )
        for host in host_candidates:
            host_topics = [a.syllabus_node.code for a in host.allocations.all()]
            combined_strength = host.section.strength + slot.section.strength
            room_cap = host.room.capacity if host.room_id else None
            compatible_hosts.append(
                {
                    "host_slot_id": host.pk,
                    "section_code": host.section.code,
                    "mentor_name": host.assigned_mentor.full_name if host.assigned_mentor_id else "Pending Split",
                    "room_code": host.room.code if host.room_id else None,
                    "room_capacity": room_cap,
                    "combined_strength": combined_strength,
                    "capacity_ok": room_cap is None or room_cap >= combined_strength,
                    "host_topics": host_topics,
                    "topic_mismatch": host_topics != guest_topics,
                }
            )
        compatible_hosts.sort(
            key=lambda h: (h["topic_mismatch"], not h["capacity_ok"], h["combined_strength"], h["section_code"])
        )

    return {
        "slot_id": slot.pk,
        "available_secondaries": available_secondaries,
        "compatible_merge_hosts": compatible_hosts,
    }


class LeaveResolutionService:
    """Handles FR-06 (Swap vs. Merge) and FR-07 (automatic merge fallback)."""

    def _shift_displaced_guest_topics(
        self,
        guest_slot: ScheduleSlot,
        displaced_allocs: list[SlotTopicAllocation],
    ) -> list[dict]:
        """Push displaced guest sub-modules into the guest section's future un-taught slots."""
        if not displaced_allocs or not guest_slot.subject_id:
            return []
        future_slots = list(
            ScheduleSlot.objects.filter(
                section_id=guest_slot.section_id,
                subject_id=guest_slot.subject_id,
                merged_into_slot__isnull=True,
                status__in=[ScheduleSlot.Status.PLANNED, ScheduleSlot.Status.PENDING_SPLIT],
            )
            .filter(
                Q(date__gt=guest_slot.date)
                | (Q(date=guest_slot.date) & Q(start_minute__gt=guest_slot.start_minute))
            )
            .order_by("date", "start_minute", "pk")
        )
        existing_future_allocs = list(
            SlotTopicAllocation.objects.filter(schedule_slot__in=future_slots)
            .select_related("syllabus_node", "schedule_slot")
            .order_by("schedule_slot__date", "schedule_slot__start_minute", "sequence_in_slot")
        )
        combined = displaced_allocs + existing_future_allocs
        demands = extract_demands_from_allocations(combined)
        caps = [SlotCapacity(slot_idx=i, duration_weight=s.duration_weight) for i, s in enumerate(future_slots)]
        packing = pack_topics_into_slots(demands, caps)

        SlotTopicAllocation.objects.filter(schedule_slot__in=future_slots).delete()
        new_allocs: list[SlotTopicAllocation] = []
        for pa in packing.all_allocations:
            new_allocs.append(
                SlotTopicAllocation(
                    schedule_slot=future_slots[pa.slot_idx],
                    syllabus_node=pa.syllabus_node,
                    allocated_weight=pa.allocated_weight,
                    sequence_in_slot=pa.sequence_in_slot,
                    part_index=pa.part_index,
                    part_total=pa.part_total,
                    is_delivered=False,
                )
            )
        if new_allocs:
            SlotTopicAllocation.objects.bulk_create(new_allocs, batch_size=500)

        return [
            {
                "section": guest_slot.section.code,
                "subject": guest_slot.subject.code,
                "syllabus_node": ov.syllabus_node.code,
                "remaining_weight": str(ov.remaining_weight),
            }
            for ov in packing.overflow
        ]

    def resolve_slot(
        self,
        slot: ScheduleSlot,
        *,
        actor,
        mode: str = "SWAP",
        secondary_mentor: Mentor | None = None,
        host_slot: ScheduleSlot | None = None,
        reason: str = "",
        adopt_host_topics: bool = True,
        now: datetime | None = None,
    ) -> LeaveResolutionResult:
        if actor is not None:
            require_service_role(
                actor,
                (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
                entity_type="ScheduleSlot",
                entity_id=str(slot.pk),
            )
        mode_upper = mode.upper()
        if mode_upper not in {"SWAP", "MERGE", "AUTO"}:
            raise ScheduleOperationError(f"Unsupported leave resolution mode '{mode}'.")

        with transaction.atomic():
            slot = (
                lock_rows(
                    ScheduleSlot.objects.select_related(
                        "section", "subject", "faculty_mapping", "assigned_mentor", "room"
                    ).filter(pk=slot.pk)
                )
                .get()
            )
            assert_slot_mutable(slot, now=now)
            old_state = serialize_slot_state(slot)
            warnings: list[str] = []
            overflow: list[dict] = []

            if mode_upper == "SWAP":
                if slot.section.section_type == "OJT" or (
                    slot.faculty_mapping_id and not slot.faculty_mapping.allow_secondary
                ):
                    raise ScheduleOperationError(
                        "OJT sessions are primary-mentor only — secondary mentor swap is disabled. "
                        "Please merge into another OJT section or mark this slot Free."
                    )
                if secondary_mentor is None:
                    raise ScheduleOperationError("secondary_mentor is required when mode='SWAP'.")
                if slot.faculty_mapping_id and not FacultyMappingSecondary.objects.filter(
                    faculty_mapping_id=slot.faculty_mapping_id, mentor=secondary_mentor
                ).exists():
                    raise ScheduleOperationError(
                        f"{secondary_mentor.full_name} is not mapped as a Secondary mentor for this subject/section."
                    )
                avail = _build_availability_for_date(slot.date, {secondary_mentor.pk}, {slot.pk})
                if not avail.can_book(secondary_mentor.pk, slot.date, slot.start_minute, slot.end_minute):
                    raise ConflictError(
                        f"Secondary mentor {secondary_mentor.full_name} is unavailable for {slot.date} "
                        f"{slot.start_time:%H:%M}-{slot.end_time:%H:%M} IST."
                    )
                slot.assigned_mentor = secondary_mentor
                slot.mentor_assignment_role = ScheduleSlot.AssignmentRole.SECONDARY
                slot.status = ScheduleSlot.Status.PLANNED
                slot.version += 1
                slot.notes = reason or slot.notes
                slot.save()

                record_audit_log(
                    actor=actor,
                    action="LEAVE_SWAPPED",
                    entity_type="ScheduleSlot",
                    entity_id=str(slot.pk),
                    old_value=old_state,
                    new_value=serialize_slot_state(slot),
                    reason=reason or f"Swapped to secondary mentor {secondary_mentor.full_name}",
                )
                enqueue_webhook(
                    "leave.resolved",
                    {"slot_id": slot.pk, "mode": "SWAP", "secondary_mentor_id": secondary_mentor.pk},
                )
                return LeaveResolutionResult(
                    slot_id=slot.pk,
                    mode_applied="SWAP",
                    assigned_mentor_id=secondary_mentor.pk,
                )

            if mode_upper == "AUTO":
                options = get_resolution_options(slot, now=now)
                if options["available_secondaries"]:
                    chosen_id = options["available_secondaries"][0]["mentor_id"]
                    chosen = Mentor.objects.get(pk=chosen_id)
                    return self.resolve_slot(
                        slot,
                        actor=actor,
                        mode="SWAP",
                        secondary_mentor=chosen,
                        reason=reason or f"Auto-swapped to available secondary {chosen.full_name}",
                        now=now,
                    )
                if not options["compatible_merge_hosts"]:
                    raise ConflictError(
                        f"No available secondary mentor or compatible parallel section to cover slot #{slot.pk}."
                    )
                host_slot = ScheduleSlot.objects.select_related("section", "assigned_mentor", "room").get(
                    pk=options["compatible_merge_hosts"][0]["host_slot_id"]
                )
                applied_mode = "AUTO_MERGED"
            else:
                if host_slot is None:
                    raise ScheduleOperationError("host_slot is required when mode='MERGE'.")
                host_slot = (
                    lock_rows(
                        ScheduleSlot.objects.select_related("section", "assigned_mentor", "room").filter(pk=host_slot.pk)
                    ).get()
                )
                applied_mode = "MERGE"

            # Validate merge compatibility.
            if host_slot.pk == slot.pk:
                raise ScheduleOperationError("Cannot merge a slot into itself.")
            if host_slot.semester_id != slot.semester_id or host_slot.subject_id != slot.subject_id:
                raise ScheduleOperationError("Merged sections must belong to the same semester and subject.")
            if host_slot.merged_into_slot_id is not None or host_slot.status not in {
                ScheduleSlot.Status.PLANNED,
                ScheduleSlot.Status.PENDING_SPLIT,
            }:
                raise ScheduleOperationError(f"Host slot #{host_slot.pk} is not eligible for merging ({host_slot.status}).")
            if host_slot.date != slot.date or not (
                host_slot.start_minute < slot.end_minute and host_slot.end_minute > slot.start_minute
            ):
                raise ScheduleOperationError("Host slot does not overlap the guest slot time window.")

            guest_allocs = list(slot.allocations.select_related("syllabus_node").order_by("sequence_in_slot"))
            host_allocs = list(host_slot.allocations.select_related("syllabus_node").order_by("sequence_in_slot"))
            guest_codes = [a.syllabus_node.code for a in guest_allocs]
            host_codes = [a.syllabus_node.code for a in host_allocs]
            if guest_codes != host_codes:
                warnings.append(
                    f"Topic mismatch between guest Sec {slot.section.code} ({guest_codes}) and "
                    f"host Sec {host_slot.section.code} ({host_codes})."
                )
            if host_slot.room_id and host_slot.room.capacity < (host_slot.section.strength + slot.section.strength):
                warnings.append(
                    f"Room {host_slot.room.code} capacity ({host_slot.room.capacity}) is below combined "
                    f"strength ({host_slot.section.strength + slot.section.strength})."
                )

            if host_slot.mentor_assignment_role == ScheduleSlot.AssignmentRole.PRIMARY:
                host_slot.mentor_assignment_role = ScheduleSlot.AssignmentRole.MERGED_HOST
                host_slot.version += 1
                host_slot.save(update_fields=["mentor_assignment_role", "version", "updated_at"])

            slot.status = ScheduleSlot.Status.MERGED
            slot.merged_into_slot = host_slot
            slot.assigned_mentor = host_slot.assigned_mentor
            slot.room = host_slot.room
            slot.version += 1
            slot.notes = reason or slot.notes
            slot.save()

            # Edge Case #3: adopt host topics on guest slot and push any differing guest topics forward.
            if adopt_host_topics and guest_codes != host_codes:
                SlotTopicAllocation.objects.filter(schedule_slot=slot).delete()
                if host_allocs:
                    SlotTopicAllocation.objects.bulk_create(
                        [
                            SlotTopicAllocation(
                                schedule_slot=slot,
                                syllabus_node=ha.syllabus_node,
                                allocated_weight=ha.allocated_weight,
                                sequence_in_slot=ha.sequence_in_slot,
                                part_index=ha.part_index,
                                part_total=ha.part_total,
                                is_delivered=False,
                            )
                            for ha in host_allocs
                        ]
                    )
                overflow = self._shift_displaced_guest_topics(slot, guest_allocs)

            action_name = "LEAVE_AUTO_MERGED" if applied_mode == "AUTO_MERGED" else "LEAVE_MERGED"
            record_audit_log(
                actor=actor,
                action=action_name,
                entity_type="ScheduleSlot",
                entity_id=str(slot.pk),
                old_value=old_state,
                new_value={
                    **serialize_slot_state(slot),
                    "host_section": host_slot.section.code,
                    "warnings": warnings,
                    "overflow": overflow,
                },
                reason=reason or f"Merged Sec {slot.section.code} into Sec {host_slot.section.code}",
            )
            enqueue_webhook(
                "slot.merged",
                {
                    "guest_slot_id": slot.pk,
                    "host_slot_id": host_slot.pk,
                    "mode": applied_mode,
                    "warnings": warnings,
                },
            )
            if overflow:
                enqueue_webhook("syllabus.overflow", {"slot_id": slot.pk, "overflow": overflow})

            return LeaveResolutionResult(
                slot_id=slot.pk,
                mode_applied=applied_mode,
                assigned_mentor_id=host_slot.assigned_mentor_id,
                merged_into_slot_id=host_slot.pk,
                warnings=warnings,
                overflow=overflow,
            )

    def apply_leave(
        self,
        *,
        mentor: Mentor,
        start_date: date,
        end_date: date,
        actor,
        start_minute: int | None = None,
        end_minute: int | None = None,
        reason: str = "",
        preferred_mode: str = "AUTO",
        secondary_mentor: Mentor | None = None,
        now: datetime | None = None,
    ) -> tuple[MentorLeave, list[LeaveResolutionResult], list[int]]:
        """Create MentorLeave and resolve all impacted future slots (with FR-07 auto-merge fallback)."""
        if actor is not None:
            require_service_role(
                actor,
                (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
                entity_type="Mentor",
                entity_id=str(mentor.pk),
            )
        s_min = start_minute if start_minute is not None else 0
        e_min = end_minute if end_minute is not None else 1440

        with transaction.atomic():
            leave = MentorLeave.objects.create(
                mentor=mentor,
                start_date=start_date,
                end_date=end_date,
                start_minute=start_minute,
                end_minute=end_minute,
                reason=reason,
                created_by=actor if getattr(actor, "is_authenticated", False) else None,
            )
            impacted_slots = list(
                ScheduleSlot.objects.filter(
                    date__gte=start_date,
                    date__lte=end_date,
                    start_minute__lt=e_min,
                    end_minute__gt=s_min,
                    merged_into_slot__isnull=True,
                    status__in=[ScheduleSlot.Status.PLANNED, ScheduleSlot.Status.PENDING_SPLIT],
                )
                .filter(
                    Q(assigned_mentor=mentor)
                    | Q(
                        status=ScheduleSlot.Status.PENDING_SPLIT,
                        faculty_mapping__co_primary_internal=mentor,
                    )
                    | Q(
                        status=ScheduleSlot.Status.PENDING_SPLIT,
                        faculty_mapping__co_primary_external=mentor,
                    )
                )
                .select_related("section", "subject", "faculty_mapping")
                .order_by("date", "start_minute", "pk")
            )

            results: list[LeaveResolutionResult] = []
            unresolved_ids: list[int] = []
            for slot in impacted_slots:
                try:
                    assert_slot_mutable(slot, now=now)
                except ScheduleOperationError:
                    continue
                try:
                    if preferred_mode.upper() == "SWAP" and secondary_mentor is not None:
                        try:
                            res = self.resolve_slot(
                                slot,
                                actor=actor,
                                mode="SWAP",
                                secondary_mentor=secondary_mentor,
                                reason=reason,
                                now=now,
                            )
                        except ConflictError:
                            res = self.resolve_slot(slot, actor=actor, mode="AUTO", reason=reason, now=now)
                    else:
                        res = self.resolve_slot(slot, actor=actor, mode=preferred_mode, reason=reason, now=now)
                    results.append(res)
                except ConflictError:
                    unresolved_ids.append(slot.pk)

            modes = {r.mode_applied for r in results}
            if unresolved_ids:
                leave.resolution_mode = MentorLeave.ResolutionMode.PENDING
            elif "AUTO_MERGED" in modes:
                leave.resolution_mode = MentorLeave.ResolutionMode.AUTO_MERGED
            elif modes == {"MERGE"}:
                leave.resolution_mode = MentorLeave.ResolutionMode.MERGE
            elif modes == {"SWAP"}:
                leave.resolution_mode = MentorLeave.ResolutionMode.SWAP
            leave.save(update_fields=["resolution_mode", "updated_at"])

            return leave, results, unresolved_ids


def resolve_slot_leave(slot: ScheduleSlot, **kwargs) -> LeaveResolutionResult:
    return LeaveResolutionService().resolve_slot(slot, **kwargs)


def apply_leave_with_fallback(**kwargs):
    return LeaveResolutionService().apply_leave(**kwargs)
