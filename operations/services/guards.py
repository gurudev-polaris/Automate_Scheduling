from __future__ import annotations

from datetime import date, datetime, timedelta

from django.conf import settings

from core.time_utils import IST, ist_now, minutes_to_time
from operations.models import WebhookDelivery, WebhookEndpoint
from scheduling.models import ScheduleSlot


class ScheduleOperationError(Exception):
    """Base error for scheduling/operations domain failures."""


class ImmutableSlotError(ScheduleOperationError):
    """Raised when attempting to mutate a past, in-progress, or delivered slot."""


class ConflictError(ScheduleOperationError):
    """Raised when a mentor, room, or section time conflict blocks an edit."""


class StalePreviewError(ScheduleOperationError):
    """Raised when a bulk re-projection preview is stale or expired."""


def _now_ist(now: datetime | None = None) -> datetime:
    if now is None:
        return ist_now()
    if now.tzinfo is None:
        return now.replace(tzinfo=IST)
    return now.astimezone(IST)


def assert_slot_mutable(slot: ScheduleSlot, *, now: datetime | None = None) -> None:
    """Enforce Invariant #3: past, in-progress, and delivered slots are immutable."""
    if slot.status == ScheduleSlot.Status.DELIVERED:
        raise ImmutableSlotError(f"Slot #{slot.pk} ({slot.date}) is already DELIVERED and cannot be modified.")
    current = _now_ist(now)
    today = current.date()
    now_minute = current.hour * 60 + current.minute

    if slot.date < today:
        raise ImmutableSlotError(f"Slot #{slot.pk} ({slot.date}) is in the past and cannot be modified.")
    if slot.date == today and slot.start_minute <= now_minute:
        raise ImmutableSlotError(
            f"Slot #{slot.pk} ({slot.date} {slot.start_time:%H:%M}) has already started or ended and is immutable."
        )


def assert_window_in_future(target_date: date, start_minute: int, *, now: datetime | None = None) -> None:
    """Ensure an override/event window starts strictly in the future (IST)."""
    current = _now_ist(now)
    today = current.date()
    now_minute = current.hour * 60 + current.minute

    if target_date < today:
        raise ImmutableSlotError(f"Cannot apply override on past date {target_date}.")
    if target_date == today and start_minute <= now_minute:
        raise ImmutableSlotError(
            f"Cannot apply override starting at {start_minute // 60:02d}:{start_minute % 60:02d} IST "
            "because that window has already started or passed."
        )


def assert_slot_deliverable(slot: ScheduleSlot, *, now: datetime | None = None) -> None:
    """Allow delivery marking for started slots within DELIVERY_GRACE_HOURS (default 48h)."""
    if slot.status not in {ScheduleSlot.Status.PLANNED, ScheduleSlot.Status.MERGED}:
        raise ImmutableSlotError(f"Only PLANNED or MERGED slots can be marked DELIVERED (got {slot.status}).")
    current = _now_ist(now)
    slot_start_dt = datetime.combine(slot.date, minutes_to_time(slot.start_minute), tzinfo=IST)
    slot_end_dt = datetime.combine(slot.date, minutes_to_time(slot.end_minute), tzinfo=IST)
    if slot.end_minute == 1440:
        slot_end_dt = datetime.combine(slot.date + timedelta(days=1), minutes_to_time(0), tzinfo=IST)

    if current < slot_start_dt:
        raise ImmutableSlotError(f"Cannot mark future slot #{slot.pk} ({slot.date}) as DELIVERED before it starts.")

    grace_hours = getattr(settings, "DELIVERY_GRACE_HOURS", 48)
    if current > slot_end_dt + timedelta(hours=grace_hours):
        raise ImmutableSlotError(
            f"Delivery grace window ({grace_hours}h) expired for slot #{slot.pk} ({slot.date})."
        )


def enqueue_webhook(event_type: str, payload: dict) -> int:
    """Outbox pattern: persist WebhookDelivery rows atomically for subscribed endpoints."""
    endpoints = WebhookEndpoint.objects.filter(is_active=True)
    to_create: list[WebhookDelivery] = []
    for ep in endpoints:
        subscribed = ep.event_types or []
        if "*" in subscribed or event_type in subscribed:
            to_create.append(
                WebhookDelivery(
                    endpoint=ep,
                    event_type=event_type,
                    payload=payload,
                    status=WebhookDelivery.Status.PENDING,
                )
            )
    if to_create:
        WebhookDelivery.objects.bulk_create(to_create)
    return len(to_create)


def serialize_slot_state(slot: ScheduleSlot) -> dict:
    return {
        "id": slot.pk,
        "date": slot.date.isoformat(),
        "slot_index": slot.slot_index,
        "start_minute": slot.start_minute,
        "end_minute": slot.end_minute,
        "section": slot.section.code,
        "subject": slot.subject.code if slot.subject_id else None,
        "assigned_mentor_id": slot.assigned_mentor_id,
        "mentor_assignment_role": slot.mentor_assignment_role,
        "room_id": slot.room_id,
        "status": slot.status,
        "merged_into_slot_id": slot.merged_into_slot_id,
        "version": slot.version,
    }
