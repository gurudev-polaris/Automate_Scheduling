from __future__ import annotations

from datetime import date, datetime, timedelta

from django.core.exceptions import PermissionDenied
from django.db import transaction

from academics.models import Mentor
from accounts.models import User
from accounts.permissions import require_service_role
from core.db import lock_rows
from core.time_utils import ist_now, week_start_monday
from operations.audit import record_audit_log
from operations.models import CoPrimaryWeeklyPlan
from scheduling.models import FacultyMapping, ScheduleSlot
from scheduling.services.conflicts import MentorAvailabilityIndex

from .guards import (
    ConflictError,
    ScheduleOperationError,
    assert_slot_mutable,
    enqueue_webhook,
)


def _check_coprimary_actor(actor, faculty_mapping: FacultyMapping) -> None:
    if actor is None:
        return
    if actor.is_authenticated and actor.role in {User.Role.ADMIN, User.Role.ACADEMIC_OPS}:
        return
    if actor.is_authenticated and actor.role == User.Role.MENTOR:
        mentor_user_ids = {
            faculty_mapping.co_primary_internal.user_id,
            faculty_mapping.co_primary_external.user_id,
        }
        if actor.pk in mentor_user_ids:
            return
    require_service_role(
        actor,
        (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
        entity_type="FacultyMapping",
        entity_id=str(faculty_mapping.pk),
    )


def get_weekly_pending_plan(faculty_mapping: FacultyMapping, target_date: date) -> dict:
    if faculty_mapping.mapping_mode != FacultyMapping.MappingMode.CO_PRIMARY:
        raise ScheduleOperationError("FacultyMapping is not in CO_PRIMARY mode.")
    wk_start = week_start_monday(target_date)
    wk_end = wk_start + timedelta(days=6)
    plan = CoPrimaryWeeklyPlan.objects.filter(
        faculty_mapping=faculty_mapping, week_start_date=wk_start
    ).first()
    slots = list(
        ScheduleSlot.objects.filter(
            faculty_mapping=faculty_mapping,
            date__gte=wk_start,
            date__lte=wk_end,
        )
        .exclude(status=ScheduleSlot.Status.CANCELLED_BY_EVENT)
        .select_related("assigned_mentor", "section", "subject")
        .prefetch_related("allocations__syllabus_node")
        .order_by("date", "start_minute")
    )
    return {
        "week_start_date": wk_start,
        "week_end_date": wk_end,
        "plan": plan,
        "slots": slots,
        "internal_mentor": faculty_mapping.co_primary_internal,
        "external_mentor": faculty_mapping.co_primary_external,
    }


class CoPrimarySplitService:
    """FR-13: Weekly bifurcation of CO_PRIMARY slots between INTERNAL and EXTERNAL mentors."""

    def confirm_weekly_split(
        self,
        faculty_mapping: FacultyMapping,
        week_date: date,
        assignments: dict[int, str],
        *,
        actor,
        notes: str = "",
        now: datetime | None = None,
    ) -> CoPrimaryWeeklyPlan:
        if faculty_mapping.mapping_mode != FacultyMapping.MappingMode.CO_PRIMARY:
            raise ScheduleOperationError("FacultyMapping is not in CO_PRIMARY mode.")
        _check_coprimary_actor(actor, faculty_mapping)

        if not assignments:
            raise ScheduleOperationError("No slot assignments provided.")

        wk_start = week_start_monday(week_date)
        wk_end = wk_start + timedelta(days=6)
        internal_mentor = faculty_mapping.co_primary_internal
        external_mentor = faculty_mapping.co_primary_external

        with transaction.atomic():
            list(
                lock_rows(
                    Mentor.objects.filter(id__in=[internal_mentor.pk, external_mentor.pk]),
                    order_by=("pk",),
                )
            )
            slot_ids = sorted(assignments.keys())
            slots = list(
                lock_rows(
                    ScheduleSlot.objects.filter(
                        id__in=slot_ids,
                        faculty_mapping=faculty_mapping,
                        date__gte=wk_start,
                        date__lte=wk_end,
                    ).select_related("section", "subject"),
                    order_by=("date", "start_minute", "pk"),
                )
            )
            if len(slots) != len(slot_ids):
                found = {s.pk for s in slots}
                missing = sorted(set(slot_ids) - found)
                raise ScheduleOperationError(
                    f"Slot(s) {missing} do not belong to mapping #{faculty_mapping.pk} in week {wk_start}."
                )

            # Build availability index excluding the slots being bifurcated so soft-locks release cleanly.
            avail = MentorAvailabilityIndex(
                max_daily_by_mentor={
                    internal_mentor.pk: internal_mentor.max_daily_slots,
                    external_mentor.pk: external_mentor.max_daily_slots,
                }
            )
            avail.load_existing_slots(
                start_date=wk_start,
                end_date=wk_end,
                exclude_slot_ids=set(slot_ids),
            )
            avail.load_leaves(
                start_date=wk_start,
                end_date=wk_end,
                mentor_ids={internal_mentor.pk, external_mentor.pk},
            )

            changes: list[dict] = []
            for slot in slots:
                assert_slot_mutable(slot, now=now)
                if slot.status not in {ScheduleSlot.Status.PENDING_SPLIT, ScheduleSlot.Status.PLANNED}:
                    raise ScheduleOperationError(
                        f"Slot #{slot.pk} in status '{slot.status}' cannot be bifurcated."
                    )
                role_choice = str(assignments[slot.pk]).upper()
                if role_choice not in {"INTERNAL", "EXTERNAL"}:
                    raise ScheduleOperationError(
                        f"Invalid co-primary role '{role_choice}' for slot #{slot.pk}; expected INTERNAL or EXTERNAL."
                    )
                chosen = internal_mentor if role_choice == "INTERNAL" else external_mentor
                if not avail.can_book(chosen.pk, slot.date, slot.start_minute, slot.end_minute):
                    raise ConflictError(
                        f"{chosen.full_name} ({role_choice}) is unavailable for {slot.date} "
                        f"{slot.start_time:%H:%M}-{slot.end_time:%H:%M} IST."
                    )
                avail.book(chosen.pk, slot.date, slot.start_minute, slot.end_minute, tag=f"split:{slot.pk}")

                old_mentor_id = slot.assigned_mentor_id
                old_status = slot.status
                slot.assigned_mentor = chosen
                slot.mentor_assignment_role = role_choice
                slot.status = ScheduleSlot.Status.PLANNED
                slot.version += 1
                slot.save()
                changes.append(
                    {
                        "slot_id": slot.pk,
                        "date": slot.date.isoformat(),
                        "slot_index": slot.slot_index,
                        "old_status": old_status,
                        "old_mentor_id": old_mentor_id,
                        "new_mentor_id": chosen.pk,
                        "mentor_type": role_choice,
                    }
                )

            plan, _ = CoPrimaryWeeklyPlan.objects.update_or_create(
                faculty_mapping=faculty_mapping,
                week_start_date=wk_start,
                defaults={
                    "status": CoPrimaryWeeklyPlan.Status.CONFIRMED,
                    "notes": notes,
                    "confirmed_by": actor if getattr(actor, "is_authenticated", False) else None,
                    "confirmed_at": ist_now(),
                },
            )
            record_audit_log(
                actor=actor,
                action="COPRIMARY_SPLIT_CONFIRMED",
                entity_type="CoPrimaryWeeklyPlan",
                entity_id=str(plan.pk),
                old_value={},
                new_value={"week_start": wk_start.isoformat(), "assignments": changes},
                reason=notes or f"Confirmed co-primary split for week {wk_start}",
            )
            enqueue_webhook(
                "coprimary.confirmed",
                {
                    "plan_id": plan.pk,
                    "faculty_mapping_id": faculty_mapping.pk,
                    "week_start": wk_start.isoformat(),
                    "assignments": changes,
                },
            )
            return plan


def confirm_weekly_split(
    faculty_mapping: FacultyMapping,
    week_date: date,
    assignments: dict[int, str],
    *,
    actor,
    notes: str = "",
    now: datetime | None = None,
) -> CoPrimaryWeeklyPlan:
    return CoPrimarySplitService().confirm_weekly_split(
        faculty_mapping,
        week_date,
        assignments,
        actor=actor,
        notes=notes,
        now=now,
    )
