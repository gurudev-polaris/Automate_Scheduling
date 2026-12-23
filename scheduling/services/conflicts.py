from __future__ import annotations

from collections import defaultdict
from datetime import date

from django.db.models import Q

from operations.models import MentorLeave
from scheduling.models import FacultyMapping, ScheduleSlot


def ranges_overlap(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    return start_a < end_b and end_a > start_b


def mapping_reserved_mentor_ids(mapping: FacultyMapping) -> list[int]:
    """Return all mentor IDs reserved by a FacultyMapping.

    For CO_PRIMARY mappings, both Internal and External mentors are soft-blocked
    while slots remain PENDING_SPLIT so confirming the weekly split cannot trigger
    an unexpected double-booking (confirmed Edge Case #1).
    Also includes any additional primary mentors stored in FacultyMappingPrimary.
    """
    ids: list[int] = []
    if mapping.mapping_mode == FacultyMapping.MappingMode.SINGLE_PRIMARY:
        if mapping.primary_mentor_id:
            ids.append(mapping.primary_mentor_id)
    else:
        if mapping.co_primary_internal_id:
            ids.append(mapping.co_primary_internal_id)
        if mapping.co_primary_external_id:
            ids.append(mapping.co_primary_external_id)
    if mapping.pk:
        for mid in mapping.primary_links.order_by("priority_order").values_list("mentor_id", flat=True):
            if mid not in ids:
                ids.append(mid)
    return ids


class MentorAvailabilityIndex:
    """In-memory interval + daily-load index for fast O(k) conflict checking."""

    def __init__(self, max_daily_by_mentor: dict[int, int] | None = None):
        # (mentor_id, date) -> list[(start_minute, end_minute, tag)]
        self._bookings: dict[tuple[int, date], list[tuple[int, int, str | None]]] = defaultdict(list)
        # (mentor_id, date) -> count of scheduled class slots (excludes leaves)
        self._daily_counts: dict[tuple[int, date], int] = defaultdict(int)
        # mentor_id -> list[(start_date, end_date, start_min, end_min)]
        self._leaves: dict[int, list[tuple[date, date, int, int]]] = defaultdict(list)
        self.max_daily_by_mentor: dict[int, int] = dict(max_daily_by_mentor or {})

    def load_existing_slots(
        self,
        *,
        start_date: date,
        end_date: date,
        exclude_semester_id: int | None = None,
        exclude_slot_ids: set[int] | None = None,
    ) -> None:
        qs = (
            ScheduleSlot.objects.filter(
                date__gte=start_date,
                date__lte=end_date,
                merged_into_slot__isnull=True,
                status__in=[
                    ScheduleSlot.Status.PLANNED,
                    ScheduleSlot.Status.DELIVERED,
                    ScheduleSlot.Status.EVENT,
                    ScheduleSlot.Status.PENDING_SPLIT,
                ],
            )
            .select_related("faculty_mapping")
            .only(
                "id",
                "date",
                "start_minute",
                "end_minute",
                "status",
                "assigned_mentor_id",
                "semester_id",
                "faculty_mapping__mapping_mode",
                "faculty_mapping__primary_mentor_id",
                "faculty_mapping__co_primary_internal_id",
                "faculty_mapping__co_primary_external_id",
            )
        )
        if exclude_semester_id is not None:
            qs = qs.exclude(semester_id=exclude_semester_id)
        if exclude_slot_ids:
            qs = qs.exclude(id__in=exclude_slot_ids)

        for slot in qs:
            if slot.assigned_mentor_id:
                self.book(slot.assigned_mentor_id, slot.date, slot.start_minute, slot.end_minute, tag=f"db:{slot.id}")
            elif slot.status == ScheduleSlot.Status.PENDING_SPLIT and slot.faculty_mapping_id:
                for mid in mapping_reserved_mentor_ids(slot.faculty_mapping):
                    self.book(mid, slot.date, slot.start_minute, slot.end_minute, tag=f"db_split:{slot.id}")

    def load_leaves(self, *, start_date: date, end_date: date, mentor_ids: set[int] | None = None) -> None:
        qs = MentorLeave.objects.filter(
            Q(start_date__lte=end_date) & Q(end_date__gte=start_date)
        )
        if mentor_ids is not None:
            qs = qs.filter(mentor_id__in=mentor_ids)
        for leave in qs:
            s_min = leave.start_minute if leave.start_minute is not None else 0
            e_min = leave.end_minute if leave.end_minute is not None else 1440
            self._leaves[leave.mentor_id].append((leave.start_date, leave.end_date, s_min, e_min))

    def is_on_leave(self, mentor_id: int, d: date, start_minute: int, end_minute: int) -> bool:
        for l_start, l_end, ls_min, le_min in self._leaves.get(mentor_id, ()):
            if l_start <= d <= l_end and ranges_overlap(start_minute, end_minute, ls_min, le_min):
                return True
        return False

    def has_booking_conflict(self, mentor_id: int, d: date, start_minute: int, end_minute: int) -> bool:
        for b_start, b_end, _ in self._bookings.get((mentor_id, d), ()):
            if ranges_overlap(start_minute, end_minute, b_start, b_end):
                return True
        return False

    def daily_count(self, mentor_id: int, d: date) -> int:
        return self._daily_counts.get((mentor_id, d), 0)

    def can_book(
        self,
        mentor_id: int,
        d: date,
        start_minute: int,
        end_minute: int,
        *,
        respect_daily_cap: bool = True,
    ) -> bool:
        if self.is_on_leave(mentor_id, d, start_minute, end_minute):
            return False
        if self.has_booking_conflict(mentor_id, d, start_minute, end_minute):
            return False
        if respect_daily_cap:
            cap = self.max_daily_by_mentor.get(mentor_id)
            if cap is not None and self._daily_counts[(mentor_id, d)] >= cap:
                return False
        return True

    def can_book_all(
        self,
        mentor_ids: list[int],
        d: date,
        start_minute: int,
        end_minute: int,
        *,
        respect_daily_cap: bool = True,
    ) -> bool:
        return all(
            self.can_book(mid, d, start_minute, end_minute, respect_daily_cap=respect_daily_cap)
            for mid in mentor_ids
        )

    def book(self, mentor_id: int, d: date, start_minute: int, end_minute: int, tag: str | None = None) -> None:
        self._bookings[(mentor_id, d)].append((start_minute, end_minute, tag))
        self._daily_counts[(mentor_id, d)] += 1

    def unbook(self, mentor_id: int, d: date, start_minute: int, end_minute: int, tag: str | None = None) -> None:
        entries = self._bookings.get((mentor_id, d))
        if not entries:
            return
        for idx, (b_start, b_end, b_tag) in enumerate(entries):
            if b_start == start_minute and b_end == end_minute and (tag is None or b_tag == tag):
                entries.pop(idx)
                self._daily_counts[(mentor_id, d)] = max(0, self._daily_counts[(mentor_id, d)] - 1)
                return


class RoomAvailabilityIndex:
    """In-memory interval index preventing room double-booking across semesters."""

    def __init__(self):
        self._bookings: dict[tuple[int, date], list[tuple[int, int, str | None]]] = defaultdict(list)

    def load_existing_slots(
        self,
        *,
        start_date: date,
        end_date: date,
        exclude_semester_id: int | None = None,
        exclude_slot_ids: set[int] | None = None,
    ) -> None:
        qs = ScheduleSlot.objects.filter(
            date__gte=start_date,
            date__lte=end_date,
            room__isnull=False,
            merged_into_slot__isnull=True,
            status__in=[
                ScheduleSlot.Status.PLANNED,
                ScheduleSlot.Status.DELIVERED,
                ScheduleSlot.Status.EVENT,
                ScheduleSlot.Status.PENDING_SPLIT,
            ],
        ).only("id", "room_id", "date", "start_minute", "end_minute", "semester_id")
        if exclude_semester_id is not None:
            qs = qs.exclude(semester_id=exclude_semester_id)
        if exclude_slot_ids:
            qs = qs.exclude(id__in=exclude_slot_ids)
        for slot in qs:
            self.book(slot.room_id, slot.date, slot.start_minute, slot.end_minute, tag=f"db:{slot.id}")

    def can_book(self, room_id: int | None, d: date, start_minute: int, end_minute: int) -> bool:
        if room_id is None:
            return True
        for b_start, b_end, _ in self._bookings.get((room_id, d), ()):
            if ranges_overlap(start_minute, end_minute, b_start, b_end):
                return False
        return True

    def book(self, room_id: int | None, d: date, start_minute: int, end_minute: int, tag: str | None = None) -> None:
        if room_id is None:
            return
        self._bookings[(room_id, d)].append((start_minute, end_minute, tag))

    def unbook(self, room_id: int | None, d: date, start_minute: int, end_minute: int, tag: str | None = None) -> None:
        if room_id is None:
            return
        entries = self._bookings.get((room_id, d))
        if not entries:
            return
        for idx, (b_start, b_end, b_tag) in enumerate(entries):
            if b_start == start_minute and b_end == end_minute and (tag is None or b_tag == tag):
                entries.pop(idx)
                return
