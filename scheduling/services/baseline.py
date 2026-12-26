from __future__ import annotations

import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum

from academics.models import AcademicCalendar, BellSlot, Holiday, Mentor, Section, Semester
from accounts.models import User
from accounts.permissions import require_service_role
from core.db import lock_rows
from core.time_utils import ist_current_minute, ist_today, week_start_monday
from curriculum.models import SyllabusNode
from operations.audit import record_audit_log
from scheduling.models import (
    FacultyMapping,
    ScheduleSlot,
    ScheduleSnapshot,
    SemesterSubject,
    SlotTopicAllocation,
)

from .conflicts import (
    MentorAvailabilityIndex,
    RoomAvailabilityIndex,
    mapping_reserved_mentor_ids,
    ranges_overlap,
)
from .packing import (
    SlotCapacity,
    TopicDemand,
    build_topic_demands_for_subject,
    pack_topics_into_slots,
)


class BaselineGenerationError(Exception):
    """Raised when baseline generation prerequisites cannot be satisfied."""


@dataclass
class _DraftSlot:
    date: date
    bell_slot: BellSlot
    section: Section
    sem_subject: SemesterSubject
    mapping: FacultyMapping
    mentor_ids: list[int]
    assigned_mentor_id: int | None
    assignment_role: str
    status: str
    sync_batch_id: uuid.UUID | None = None
    tag: str = ""


@dataclass
class BaselineResult:
    semester: Semester
    created_slots: int
    created_allocations: int
    snapshot: ScheduleSnapshot | None
    duration_ms: float
    unmet_quotas: list[dict] = field(default_factory=list)
    syllabus_overflow: list[dict] = field(default_factory=list)
    draft_slots_count: int = 0


def _is_slot_immutable(slot_date: date, end_minute: int, status: str, today: date, now_minute: int) -> bool:
    if status == ScheduleSlot.Status.DELIVERED:
        return True
    if slot_date < today:
        return True
    if slot_date == today and end_minute <= now_minute:
        return True
    return False


def _collect_working_weeks(calendar: AcademicCalendar, holiday_dates: set[date]) -> list[tuple[date, list[date]]]:
    allowed_weekdays = set(calendar.working_weekdays)
    weeks: dict[date, list[date]] = defaultdict(list)
    cursor = calendar.start_date
    while cursor <= calendar.end_date:
        if cursor.weekday() in allowed_weekdays and cursor not in holiday_dates:
            weeks[week_start_monday(cursor)].append(cursor)
        cursor += timedelta(days=1)
    return sorted(weeks.items(), key=lambda kv: kv[0])


class BaselineGeneratorService:
    """Generates a complete week-by-week baseline semester timetable (FR-01, FR-03, FR-04, FR-05)."""

    def generate(
        self,
        semester: Semester,
        *,
        actor=None,
        replace_existing: bool = False,
        dry_run: bool = False,
    ) -> BaselineResult:
        t0 = time.perf_counter()

        if actor is not None:
            require_service_role(
                actor,
                (User.Role.ADMIN, User.Role.ACADEMIC_OPS),
                entity_type="Semester",
                entity_id=str(semester.pk),
            )

        # Prefetch configuration in bounded queries (NFR-01).
        try:
            calendar = semester.calendar
        except AcademicCalendar.DoesNotExist as exc:
            raise BaselineGenerationError(f"Semester '{semester.label}' has no AcademicCalendar.") from exc

        class_bell_slots = list(
            BellSlot.objects.filter(calendar=calendar, slot_type=BellSlot.SlotType.CLASS).order_by(
                "start_minute", "slot_index"
            )
        )
        if not class_bell_slots:
            raise BaselineGenerationError(f"Calendar for '{semester.label}' has no CLASS bell slots.")
        main_bells = [b for b in class_bell_slots if "ojt" not in b.label.lower()]
        if main_bells:
            class_bell_slots = main_bells

        holiday_dates = set(Holiday.objects.filter(calendar=calendar).values_list("date", flat=True))
        sections = list(
            Section.objects.filter(semester=semester, is_active=True, section_type=Section.SectionType.MAIN)
            .select_related("default_room")
            .order_by("code")
        )
        if not sections:
            raise BaselineGenerationError(f"Semester '{semester.label}' has no active sections.")

        sem_subjects = list(
            SemesterSubject.objects.filter(semester=semester)
            .select_related("subject")
            .order_by("-is_synchronized", "-weekly_slot_quota", "subject__code")
        )
        if not sem_subjects:
            raise BaselineGenerationError(f"Semester '{semester.label}' has no SemesterSubject offerings.")

        subject_ids = [ss.subject_id for ss in sem_subjects]
        section_ids = [s.pk for s in sections]

        mappings_qs = FacultyMapping.objects.filter(
            section_id__in=section_ids,
            subject_id__in=subject_ids,
        ).select_related("primary_mentor", "co_primary_internal", "co_primary_external")
        mapping_by_pair: dict[tuple[int, int], FacultyMapping] = {
            (m.section_id, m.subject_id): m for m in mappings_qs
        }

        missing_pairs = [
            f"Sec {sec.code}/{ss.subject.code}"
            for sec in sections
            for ss in sem_subjects
            if (sec.pk, ss.subject_id) not in mapping_by_pair
        ]
        if missing_pairs:
            raise BaselineGenerationError(
                f"Missing FacultyMapping(s): {', '.join(missing_pairs[:12])}"
                + ("..." if len(missing_pairs) > 12 else "")
            )

        # Validate synchronized subjects don't assign the same mentor across parallel sections.
        for ss in sem_subjects:
            if not ss.is_synchronized:
                continue
            owner_by_mentor: dict[int, str] = {}
            for sec in sections:
                fm = mapping_by_pair[(sec.pk, ss.subject_id)]
                for mid in mapping_reserved_mentor_ids(fm):
                    if mid in owner_by_mentor:
                        raise BaselineGenerationError(
                            f"Synchronized subject '{ss.subject.code}' assigns mentor #{mid} to both "
                            f"Sec {owner_by_mentor[mid]} and Sec {sec.code}; parallel sync requires distinct mentors."
                        )
                    owner_by_mentor[mid] = sec.code

        # Check existing slots & past-date immutability (Invariant #3).
        existing_slots = list(
            ScheduleSlot.objects.filter(semester=semester).select_related("faculty_mapping")
        )
        if existing_slots and not replace_existing:
            raise BaselineGenerationError(
                f"Semester '{semester.label}' already has {len(existing_slots)} scheduled slot(s). "
                "Pass replace_existing=True to regenerate future un-taught slots."
            )

        today = ist_today()
        now_minute = ist_current_minute()
        immutable_slot_ids: set[int] = set()
        mutable_slot_ids: list[int] = []
        immutable_section_bookings: dict[tuple[int, date], list[tuple[int, int]]] = defaultdict(list)

        for slot in existing_slots:
            if _is_slot_immutable(slot.date, slot.end_minute, slot.status, today, now_minute):
                immutable_slot_ids.add(slot.pk)
                if slot.status != ScheduleSlot.Status.CANCELLED_BY_EVENT:
                    immutable_section_bookings[(slot.section_id, slot.date)].append(
                        (slot.start_minute, slot.end_minute)
                    )
            else:
                mutable_slot_ids.append(slot.pk)

        # If regenerating over an active semester with immutable history, only schedule strictly future days/slots.
        restrict_to_future = bool(immutable_slot_ids)

        # Build mentor & room availability indexes across ALL semesters (NFR-03).
        all_mentor_ids: set[int] = set()
        for fm in mapping_by_pair.values():
            all_mentor_ids.update(mapping_reserved_mentor_ids(fm))

        mentors = Mentor.objects.filter(id__in=all_mentor_ids).only("id", "max_daily_slots")
        max_daily_by_mentor = {m.pk: m.max_daily_slots for m in mentors}

        mentor_index = MentorAvailabilityIndex(max_daily_by_mentor=max_daily_by_mentor)
        room_index = RoomAvailabilityIndex()

        # Load bookings from other semesters + immutable slots of this semester.
        mentor_index.load_existing_slots(
            start_date=calendar.start_date,
            end_date=calendar.end_date,
            exclude_semester_id=semester.pk,
        )
        room_index.load_existing_slots(
            start_date=calendar.start_date,
            end_date=calendar.end_date,
            exclude_semester_id=semester.pk,
        )
        if immutable_slot_ids:
            for slot in existing_slots:
                if slot.pk not in immutable_slot_ids:
                    continue
                if slot.status in {
                    ScheduleSlot.Status.PLANNED,
                    ScheduleSlot.Status.DELIVERED,
                    ScheduleSlot.Status.EVENT,
                    ScheduleSlot.Status.PENDING_SPLIT,
                } and slot.merged_into_slot_id is None:
                    if slot.assigned_mentor_id:
                        mentor_index.book(
                            slot.assigned_mentor_id, slot.date, slot.start_minute, slot.end_minute, tag=f"imm:{slot.pk}"
                        )
                    elif slot.status == ScheduleSlot.Status.PENDING_SPLIT and slot.faculty_mapping_id:
                        for mid in mapping_reserved_mentor_ids(slot.faculty_mapping):
                            mentor_index.book(mid, slot.date, slot.start_minute, slot.end_minute, tag=f"imm:{slot.pk}")
                    room_index.book(slot.room_id, slot.date, slot.start_minute, slot.end_minute, tag=f"imm:{slot.pk}")

        mentor_index.load_leaves(
            start_date=calendar.start_date,
            end_date=calendar.end_date,
            mentor_ids=all_mentor_ids,
        )

        # Build working weeks (FR-01).
        working_weeks = _collect_working_weeks(calendar, holiday_dates)
        if not working_weeks:
            raise BaselineGenerationError(f"Calendar for '{semester.label}' has zero working days.")

        # Track section occupancy: (section_id, date, bell_slot_id) -> _DraftSlot
        draft_by_key: dict[tuple[int, date, int], _DraftSlot] = {}
        # Subject-per-section-per-day counter for balanced spreading
        subj_day_count: dict[tuple[int, int, date], int] = defaultdict(int)
        all_drafts: list[_DraftSlot] = []
        unmet_quotas: list[dict] = []

        # Cap total scheduled weight per subject at its syllabus SUB_MODULE weight sum (when uploaded).
        syllabus_cap_by_subject: dict[int, Decimal] = {}
        for row in (
            SyllabusNode.objects.filter(
                subject_id__in=subject_ids,
                node_type=SyllabusNode.NodeType.SUB_MODULE,
            )
            .values("subject_id")
            .annotate(total_weight=Sum("slot_weight"))
        ):
            if row["total_weight"] and row["total_weight"] > Decimal("0.00"):
                syllabus_cap_by_subject[row["subject_id"]] = Decimal(row["total_weight"])

        scheduled_weight: dict[tuple[int, int], Decimal] = defaultdict(lambda: Decimal("0.00"))
        if immutable_slot_ids:
            for slot in existing_slots:
                if slot.pk in immutable_slot_ids and slot.subject_id and slot.status in {
                    ScheduleSlot.Status.PLANNED,
                    ScheduleSlot.Status.DELIVERED,
                    ScheduleSlot.Status.PENDING_SPLIT,
                }:
                    scheduled_weight[(slot.section_id, slot.subject_id)] += Decimal(slot.duration_weight or "0.00")

        # Track each (section, subject)'s home bell slot so the same subject stays at the same time every day.
        preferred_bell_by_sec_subj: dict[tuple[int, int], int] = {}
        if immutable_slot_ids:
            for slot in sorted(existing_slots, key=lambda s: (s.date, s.start_minute)):
                if slot.pk in immutable_slot_ids and slot.subject_id and slot.bell_slot_id:
                    preferred_bell_by_sec_subj.setdefault((slot.section_id, slot.subject_id), slot.bell_slot_id)

        def _time_pref_rank(sec_id: int, subj_id: int, bell_pk: int) -> int:
            pref = preferred_bell_by_sec_subj.get((sec_id, subj_id))
            if pref is not None:
                return 0 if bell_pk == pref else 1
            # First time placing this subject in this section: prefer a bell slot not yet claimed by another subject
            claimed = {
                b_pk for (s_id, _sub_id), b_pk in preferred_bell_by_sec_subj.items() if s_id == sec_id
            }
            return 0 if bell_pk not in claimed else 1

        def subject_cap_reached(sec_id: int, subj_id: int) -> bool:
            cap = syllabus_cap_by_subject.get(subj_id)
            if cap is None:
                return False
            return scheduled_weight[(sec_id, subj_id)] >= cap

        # Weekly mentor demand for MRV ordering of non-synchronized subjects
        mentor_weekly_demand: dict[int, int] = defaultdict(int)
        for ss in sem_subjects:
            if ss.is_synchronized:
                continue
            for sec in sections:
                fm = mapping_by_pair[(sec.pk, ss.subject_id)]
                for mid in mapping_reserved_mentor_ids(fm):
                    mentor_weekly_demand[mid] += ss.weekly_slot_quota

        sync_subjects = [ss for ss in sem_subjects if ss.is_synchronized]
        sync_subjects.sort(
            key=lambda ss: (
                -ss.weekly_slot_quota,
                -sum(len(mapping_reserved_mentor_ids(mapping_by_pair[(s.pk, ss.subject_id)])) for s in sections),
                ss.subject.code,
            )
        )
        non_sync_subjects = [ss for ss in sem_subjects if not ss.is_synchronized]

        # Precompute non-sync unit template interleaved ROUND-ROBIN so every subject gets
        # uniform classes per week (Round 0: 1 slot each, Round 1: 2nd slot each, etc.)
        # instead of greedily filling all slots of the first subject before moving on.
        non_sync_units_with_round: list[tuple[int, Section, SemesterSubject, FacultyMapping, list[int]]] = []
        for ss in non_sync_subjects:
            for sec in sections:
                fm = mapping_by_pair[(sec.pk, ss.subject_id)]
                mids = mapping_reserved_mentor_ids(fm)
                for r_idx in range(ss.weekly_slot_quota):
                    non_sync_units_with_round.append((r_idx, sec, ss, fm, mids))
        non_sync_units_with_round.sort(
            key=lambda item: (
                item[0],  # Round-robin across ALL subjects first!
                -len(item[4]),  # CO_PRIMARY (2 mentors) first within each round
                -max((mentor_weekly_demand[m] / max(1, max_daily_by_mentor[m])) for m in item[4]),
                -item[2].weekly_slot_quota,
                item[1].code,
                item[2].subject.code,
            )
        )
        non_sync_units = [(sec, ss, fm, mids) for _r, sec, ss, fm, mids in non_sync_units_with_round]

        def section_slot_free(sec: Section, d: date, bell: BellSlot) -> bool:
            if restrict_to_future and (d < today or (d == today and bell.start_minute <= now_minute)):
                return False
            if (sec.pk, d, bell.pk) in draft_by_key:
                return False
            for imm_start, imm_end in immutable_section_bookings.get((sec.pk, d), ()):
                if ranges_overlap(bell.start_minute, bell.end_minute, imm_start, imm_end):
                    return False
            return True

        def make_draft(
            sec: Section,
            ss: SemesterSubject,
            fm: FacultyMapping,
            mids: list[int],
            d: date,
            bell: BellSlot,
            sync_batch_id: uuid.UUID | None = None,
        ) -> _DraftSlot:
            if fm.mapping_mode == FacultyMapping.MappingMode.CO_PRIMARY:
                assigned_id = None
                role = ScheduleSlot.AssignmentRole.NONE
                status = ScheduleSlot.Status.PENDING_SPLIT
            else:
                assigned_id = fm.primary_mentor_id
                role = ScheduleSlot.AssignmentRole.PRIMARY
                status = ScheduleSlot.Status.PLANNED
            tag = f"draft:{sec.pk}:{d.isoformat()}:{bell.pk}"
            return _DraftSlot(
                date=d,
                bell_slot=bell,
                section=sec,
                sem_subject=ss,
                mapping=fm,
                mentor_ids=mids,
                assigned_mentor_id=assigned_id,
                assignment_role=role,
                status=status,
                sync_batch_id=sync_batch_id,
                tag=tag,
            )

        def commit_draft(draft: _DraftSlot) -> None:
            key = (draft.section.pk, draft.date, draft.bell_slot.pk)
            draft_by_key[key] = draft
            subj_day_count[(draft.section.pk, draft.sem_subject.subject_id, draft.date)] += 1
            scheduled_weight[(draft.section.pk, draft.sem_subject.subject_id)] += Decimal(draft.bell_slot.slot_weight or "0.00")
            preferred_bell_by_sec_subj.setdefault(
                (draft.section.pk, draft.sem_subject.subject_id), draft.bell_slot.pk
            )
            for mid in draft.mentor_ids:
                mentor_index.book(mid, draft.date, draft.bell_slot.start_minute, draft.bell_slot.end_minute, tag=draft.tag)
            room_index.book(
                draft.section.default_room_id, draft.date, draft.bell_slot.start_minute, draft.bell_slot.end_minute, tag=draft.tag
            )
            all_drafts.append(draft)

        def remove_draft(draft: _DraftSlot) -> None:
            key = (draft.section.pk, draft.date, draft.bell_slot.pk)
            draft_by_key.pop(key, None)
            subj_day_count[(draft.section.pk, draft.sem_subject.subject_id, draft.date)] -= 1
            scheduled_weight[(draft.section.pk, draft.sem_subject.subject_id)] -= Decimal(draft.bell_slot.slot_weight or "0.00")
            for mid in draft.mentor_ids:
                mentor_index.unbook(mid, draft.date, draft.bell_slot.start_minute, draft.bell_slot.end_minute, tag=draft.tag)
            room_index.unbook(
                draft.section.default_room_id, draft.date, draft.bell_slot.start_minute, draft.bell_slot.end_minute, tag=draft.tag
            )

        # Schedule week by week (FR-05).
        for week_start, week_days in working_weeks:
            week_candidates = [(d, bell) for d in week_days for bell in class_bell_slots]
            day_load_sec: dict[tuple[int, date], int] = defaultdict(int)
            day_load_global: dict[date, int] = defaultdict(int)

            # Stage 1: Synchronized subjects across ALL active sections (FR-03).
            for ss in sync_subjects:
                for _q in range(ss.weekly_slot_quota):
                    if all(subject_cap_reached(sec.pk, ss.subject_id) for sec in sections):
                        break
                    best: tuple | None = None
                    best_score: tuple | None = None
                    for d, bell in week_candidates:
                        # Every active section must be free, along with its room and mentors.
                        if not all(section_slot_free(sec, d, bell) for sec in sections):
                            continue
                        feasible = True
                        for sec in sections:
                            fm = mapping_by_pair[(sec.pk, ss.subject_id)]
                            mids = mapping_reserved_mentor_ids(fm)
                            if not mentor_index.can_book_all(mids, d, bell.start_minute, bell.end_minute):
                                feasible = False
                                break
                            if not room_index.can_book(sec.default_room_id, d, bell.start_minute, bell.end_minute):
                                feasible = False
                                break
                        if not feasible:
                            continue

                        max_same_day = max(subj_day_count[(sec.pk, ss.subject_id, d)] for sec in sections)
                        max_time_mismatch = max(_time_pref_rank(sec.pk, ss.subject_id, bell.pk) for sec in sections)
                        size_diff = abs(Decimal(bell.slot_weight or "0.00") - Decimal(ss.preferred_block_size or "0.00"))
                        exact_mismatch = 0 if size_diff == Decimal("0.00") else 1
                        score = (exact_mismatch, size_diff, max_same_day, max_time_mismatch, day_load_global[d], d, bell.start_minute)
                        if best_score is None or score < best_score:
                            best_score = score
                            best = (d, bell)

                    if best is None:
                        unmet_quotas.append(
                            {
                                "week_start": week_start.isoformat(),
                                "subject": ss.subject.code,
                                "section": "ALL_SYNC",
                                "reason": "No synchronized slot available honoring mentor/room/daily caps.",
                            }
                        )
                        continue

                    d, bell = best
                    batch_id = uuid.uuid4()
                    for sec in sections:
                        fm = mapping_by_pair[(sec.pk, ss.subject_id)]
                        mids = mapping_reserved_mentor_ids(fm)
                        commit_draft(make_draft(sec, ss, fm, mids, d, bell, sync_batch_id=batch_id))
                        day_load_sec[(sec.pk, d)] += 1
                    day_load_global[d] += len(sections)

            # Stage 2: Non-synchronized subjects with greedy scoring + 1-step augmenting swap repair.
            for sec, ss, fm, mids in non_sync_units:
                if subject_cap_reached(sec.pk, ss.subject_id):
                    continue
                best = None
                best_score = None
                for d, bell in week_candidates:
                    if not section_slot_free(sec, d, bell):
                        continue
                    if not mentor_index.can_book_all(mids, d, bell.start_minute, bell.end_minute):
                        continue
                    if not room_index.can_book(sec.default_room_id, d, bell.start_minute, bell.end_minute):
                        continue
                    same_day = subj_day_count[(sec.pk, ss.subject_id, d)]
                    time_mismatch = _time_pref_rank(sec.pk, ss.subject_id, bell.pk)
                    mentor_day = max(mentor_index.daily_count(m, d) for m in mids)
                    size_diff = abs(Decimal(bell.slot_weight or "0.00") - Decimal(ss.preferred_block_size or "0.00"))
                    exact_mismatch = 0 if size_diff == Decimal("0.00") else 1
                    score = (exact_mismatch, size_diff, same_day, time_mismatch, day_load_sec[(sec.pk, d)], mentor_day, d, bell.start_minute)
                    if best_score is None or score < best_score:
                        best_score = score
                        best = (d, bell)

                if best is not None:
                    d, bell = best
                    commit_draft(make_draft(sec, ss, fm, mids, d, bell))
                    day_load_sec[(sec.pk, d)] += 1
                    day_load_global[d] += 1
                    continue

                # 1-step swap repair: displace a non-synchronized draft in `sec` to a free slot of `sec`.
                repaired = False
                free_for_sec = [(d, bell) for d, bell in week_candidates if section_slot_free(sec, d, bell)]
                for d1, bell1 in week_candidates:
                    blocker = draft_by_key.get((sec.pk, d1, bell1.pk))
                    if blocker is None or blocker.sync_batch_id is not None:
                        continue
                    # Tentatively remove blocker and check if our unit fits at (d1, bell1).
                    remove_draft(blocker)
                    if mentor_index.can_book_all(mids, d1, bell1.start_minute, bell1.end_minute) and room_index.can_book(
                        sec.default_room_id, d1, bell1.start_minute, bell1.end_minute
                    ):
                        # Try moving blocker to any free slot (d2, bell2) of `sec`.
                        moved = False
                        for d2, bell2 in free_for_sec:
                            if not section_slot_free(sec, d2, bell2):
                                continue
                            if mentor_index.can_book_all(
                                blocker.mentor_ids, d2, bell2.start_minute, bell2.end_minute
                            ) and room_index.can_book(
                                sec.default_room_id, d2, bell2.start_minute, bell2.end_minute
                            ):
                                blocker.date = d2
                                blocker.bell_slot = bell2
                                blocker.tag = f"draft:{sec.pk}:{d2.isoformat()}:{bell2.pk}"
                                commit_draft(blocker)
                                day_load_sec[(sec.pk, d1)] -= 1
                                day_load_sec[(sec.pk, d2)] += 1

                                commit_draft(make_draft(sec, ss, fm, mids, d1, bell1))
                                day_load_sec[(sec.pk, d1)] += 1
                                day_load_global[d2] += 1
                                moved = True
                                break
                        if moved:
                            repaired = True
                            break
                    # Rollback blocker removal if swap failed.
                    commit_draft(blocker)

                if not repaired:
                    unmet_quotas.append(
                        {
                            "week_start": week_start.isoformat(),
                            "subject": ss.subject.code,
                            "section": sec.code,
                            "reason": "No feasible slot found honoring mentor/room/daily caps.",
                        }
                    )

        # Sort drafts chronologically for deterministic topic packing.
        # Filter out drafts replaced during swap repair by reading draft_by_key.values().
        active_drafts = sorted(
            draft_by_key.values(),
            key=lambda dr: (dr.date, dr.bell_slot.start_minute, dr.section.code),
        )

        # Pack syllabus sub-modules per (section, subject) using exact Decimal weights (FR-02, FR-05).
        demands_by_subject = {
            ss.subject_id: build_topic_demands_for_subject(ss.subject) for ss in sem_subjects
        }
        drafts_by_pair: dict[tuple[int, int], list[_DraftSlot]] = defaultdict(list)
        for dr in active_drafts:
            drafts_by_pair[(dr.section.pk, dr.sem_subject.subject_id)].append(dr)

        syllabus_overflow: list[dict] = []
        packed_by_pair: dict[tuple[int, int], tuple[list[_DraftSlot], list]] = {}

        # Subtract syllabus weights already allocated on immutable slots so mid-term
        # regeneration never re-schedules already-taught or past topics.
        already_covered: dict[tuple[int, int, int], Decimal] = defaultdict(lambda: Decimal("0.00"))
        if immutable_slot_ids:
            existing_allocs = SlotTopicAllocation.objects.filter(
                schedule_slot_id__in=immutable_slot_ids
            ).select_related("schedule_slot")
            for alloc in existing_allocs:
                if alloc.schedule_slot.status != ScheduleSlot.Status.CANCELLED_BY_EVENT:
                    key = (
                        alloc.schedule_slot.section_id,
                        alloc.schedule_slot.subject_id,
                        alloc.syllabus_node_id,
                    )
                    already_covered[key] += alloc.allocated_weight

        for sec in sections:
            for ss in sem_subjects:
                pair_drafts = drafts_by_pair.get((sec.pk, ss.subject_id), [])
                capacities = [
                    SlotCapacity(slot_idx=idx, duration_weight=dr.bell_slot.slot_weight)
                    for idx, dr in enumerate(pair_drafts)
                ]
                raw_demands = demands_by_subject[ss.subject_id]
                if immutable_slot_ids:
                    demands = []
                    for d in raw_demands:
                        used = already_covered.get((sec.pk, ss.subject_id, d.syllabus_node.pk), Decimal("0.00"))
                        rem = d.remaining_weight - used
                        if rem > Decimal("0.00"):
                            demands.append(TopicDemand(syllabus_node=d.syllabus_node, remaining_weight=rem))
                else:
                    demands = raw_demands
                packing = pack_topics_into_slots(demands, capacities)
                packed_by_pair[(sec.pk, ss.subject_id)] = (pair_drafts, packing.all_allocations)
                for ov in packing.overflow:
                    syllabus_overflow.append(
                        {
                            "section": sec.code,
                            "subject": ss.subject.code,
                            "syllabus_node": ov.syllabus_node.code,
                            "remaining_weight": str(ov.remaining_weight),
                        }
                    )

        if dry_run:
            elapsed_ms = (time.perf_counter() - t0) * 1000
            total_allocs = sum(len(v[1]) for v in packed_by_pair.values())
            return BaselineResult(
                semester=semester,
                created_slots=0,
                created_allocations=total_allocs,
                snapshot=None,
                duration_ms=elapsed_ms,
                unmet_quotas=unmet_quotas,
                syllabus_overflow=syllabus_overflow,
                draft_slots_count=len(active_drafts),
            )

        # Persist atomically with bulk_create (NFR-01 / NFR-02).
        with transaction.atomic():
            list(lock_rows(Mentor.objects.filter(id__in=all_mentor_ids), order_by=("pk",)))
            if replace_existing and mutable_slot_ids:
                # Delete merged guest slots before host slots to honor merged_into_slot=PROTECT.
                ScheduleSlot.objects.filter(id__in=mutable_slot_ids, merged_into_slot__isnull=False).delete()
                ScheduleSlot.objects.filter(id__in=mutable_slot_ids).delete()

            slot_models: list[ScheduleSlot] = []
            draft_to_model_idx: dict[tuple[int, date, int], int] = {}
            for idx, dr in enumerate(active_drafts):
                slot_models.append(
                    ScheduleSlot(
                        date=dr.date,
                        bell_slot=dr.bell_slot,
                        slot_index=dr.bell_slot.slot_index,
                        start_time=dr.bell_slot.start_time,
                        end_time=dr.bell_slot.end_time,
                        start_minute=dr.bell_slot.start_minute,
                        end_minute=dr.bell_slot.end_minute,
                        duration_weight=dr.bell_slot.slot_weight,
                        semester=semester,
                        section=dr.section,
                        subject=dr.sem_subject.subject,
                        faculty_mapping=dr.mapping,
                        assigned_mentor_id=dr.assigned_mentor_id,
                        mentor_assignment_role=dr.assignment_role,
                        room=dr.section.default_room,
                        status=dr.status,
                        sync_batch_id=dr.sync_batch_id,
                        is_baseline_locked=True,
                    )
                )
                draft_to_model_idx[(dr.section.pk, dr.date, dr.bell_slot.pk)] = idx

            created_slots = ScheduleSlot.objects.bulk_create(slot_models, batch_size=1000)

            alloc_models: list[SlotTopicAllocation] = []
            for (sec_id, subj_id), (pair_drafts, packed_allocs) in packed_by_pair.items():
                for pa in packed_allocs:
                    dr = pair_drafts[pa.slot_idx]
                    slot_obj = created_slots[draft_to_model_idx[(dr.section.pk, dr.date, dr.bell_slot.pk)]]
                    alloc_models.append(
                        SlotTopicAllocation(
                            schedule_slot=slot_obj,
                            syllabus_node=pa.syllabus_node,
                            allocated_weight=pa.allocated_weight,
                            sequence_in_slot=pa.sequence_in_slot,
                            part_index=pa.part_index,
                            part_total=pa.part_total,
                            is_delivered=False,
                        )
                    )
            created_allocs = SlotTopicAllocation.objects.bulk_create(alloc_models, batch_size=1000)

            semester.schedule_version += 1
            semester.save(update_fields=["schedule_version", "updated_at"])

            snapshot = ScheduleSnapshot.objects.create(
                semester=semester,
                snapshot_type=ScheduleSnapshot.SnapshotType.BASELINE,
                version=semester.schedule_version,
                created_by=actor if getattr(actor, "is_authenticated", False) else None,
                payload={
                    "slots_created": len(created_slots),
                    "allocations_created": len(created_allocs),
                    "unmet_quotas": unmet_quotas,
                    "syllabus_overflow": syllabus_overflow,
                    "preserved_immutable_slots": len(immutable_slot_ids),
                    "slot_summary": [
                        {
                            "id": s.pk,
                            "date": s.date.isoformat(),
                            "slot_index": s.slot_index,
                            "section": s.section.code,
                            "subject": s.subject.code if s.subject_id else None,
                            "mentor_id": s.assigned_mentor_id,
                            "status": s.status,
                        }
                        for s in created_slots[:500]
                    ],
                },
            )

            record_audit_log(
                actor=actor,
                action="BASELINE_GENERATED",
                entity_type="Semester",
                entity_id=str(semester.pk),
                old_value={"replaced_future_slots": len(mutable_slot_ids)},
                new_value={
                    "version": semester.schedule_version,
                    "created_slots": len(created_slots),
                    "created_allocations": len(created_allocs),
                    "unmet_quotas_count": len(unmet_quotas),
                    "syllabus_overflow_count": len(syllabus_overflow),
                },
                reason=f"Baseline schedule generated (replace_existing={replace_existing})",
            )

        elapsed_ms = (time.perf_counter() - t0) * 1000
        return BaselineResult(
            semester=semester,
            created_slots=len(created_slots),
            created_allocations=len(created_allocs),
            snapshot=snapshot,
            duration_ms=elapsed_ms,
            unmet_quotas=unmet_quotas,
            syllabus_overflow=syllabus_overflow,
            draft_slots_count=len(active_drafts),
        )


def generate_baseline_schedule(
    semester: Semester,
    *,
    actor=None,
    replace_existing: bool = False,
    dry_run: bool = False,
) -> BaselineResult:
    return BaselineGeneratorService().generate(
        semester,
        actor=actor,
        replace_existing=replace_existing,
        dry_run=dry_run,
    )
