from collections import defaultdict
from datetime import date, time, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied

from academics.models import (
    AcademicCalendar,
    Batch,
    BellSlot,
    Campus,
    Holiday,
    Mentor,
    Room,
    Section,
    Semester,
)
from accounts.models import User
from core.time_utils import ist_today
from curriculum.models import Subject, SyllabusNode
from operations.models import AuditLog, MentorLeave
from scheduling.models import (
    FacultyMapping,
    ScheduleSlot,
    ScheduleSnapshot,
    SemesterSubject,
    SlotTopicAllocation,
)
from scheduling.services import (
    BaselineGenerationError,
    SlotCapacity,
    TopicDemand,
    generate_baseline_schedule,
    pack_topics_into_slots,
)


def _create_standard_bell_slots(calendar, count=6):
    """Create morning/afternoon CLASS slots with a LUNCH window between slot 3 and slot 4."""
    times = [
        (time(9, 0), time(10, 0), BellSlot.SlotType.CLASS, Decimal("1.00"), 1, "Period 1"),
        (time(10, 0), time(11, 0), BellSlot.SlotType.CLASS, Decimal("1.00"), 2, "Period 2"),
        (time(11, 0), time(12, 0), BellSlot.SlotType.CLASS, Decimal("1.00"), 3, "Period 3"),
        (time(12, 0), time(13, 0), BellSlot.SlotType.LUNCH, Decimal("0.00"), 4, "Lunch Break"),
        (time(13, 0), time(14, 0), BellSlot.SlotType.CLASS, Decimal("1.00"), 5, "Period 4"),
        (time(14, 0), time(15, 0), BellSlot.SlotType.CLASS, Decimal("1.00"), 6, "Period 5"),
        (time(15, 0), time(16, 0), BellSlot.SlotType.CLASS, Decimal("1.00"), 7, "Period 6"),
        (time(16, 0), time(17, 0), BellSlot.SlotType.BUFFER, Decimal("1.00"), 8, "Buffer"),
    ]
    created = []
    class_seen = 0
    for st, et, stype, wt, idx, label in times:
        if stype == BellSlot.SlotType.CLASS:
            if class_seen >= count:
                continue
            class_seen += 1
        created.append(
            BellSlot.objects.create(
                calendar=calendar,
                slot_index=idx,
                label=label,
                start_time=st,
                end_time=et,
                slot_type=stype,
                slot_weight=wt,
            )
        )
    return created


def _seed_syllabus(subject, weights: list[tuple[str, str]]):
    mod = SyllabusNode.objects.create(
        subject=subject,
        node_type=SyllabusNode.NodeType.MODULE,
        code=f"{subject.code}-M1",
        title="Module 1",
        sequence_order=1,
    )
    nodes = []
    for idx, (code, wt) in enumerate(weights, start=1):
        nodes.append(
            SyllabusNode.objects.create(
                subject=subject,
                parent=mod,
                node_type=SyllabusNode.NodeType.SUB_MODULE,
                code=f"{subject.code}-{code}",
                title=f"Topic {code}",
                sequence_order=idx,
                slot_weight=Decimal(wt),
            )
        )
    return nodes


@pytest.fixture
def baseline_world(db):
    campus = Campus.objects.create(code="HQ", name="HQ Campus")
    batch = Batch.objects.create(code="BTECH-27", start_year=2027, end_year=2031)
    sem = Semester.objects.create(batch=batch, campus=campus, number=1, label="Sem 1 2027")
    # 3 working weeks starting Monday 2027-01-04
    cal = AcademicCalendar.objects.create(
        semester=sem,
        start_date=date(2027, 1, 4),
        end_date=date(2027, 1, 22),
        working_weekdays=[0, 1, 2, 3, 4],
    )
    _create_standard_bell_slots(cal, count=4)
    # Holiday on Republic-like weekday (Wednesday 2027-01-13)
    Holiday.objects.create(calendar=cal, date=date(2027, 1, 13), name="Foundation Day")

    sections = []
    for code in ("A", "B", "C"):
        room = Room.objects.create(campus=campus, code=f"CR-{code}", capacity=60)
        sections.append(Section.objects.create(semester=sem, code=code, strength=60, default_room=room))

    dsa = Subject.objects.create(code="DSA", name="Data Structures")
    os_subj = Subject.objects.create(code="OS", name="Operating Systems")
    genai = Subject.objects.create(code="GENAI", name="Generative AI")

    # DSA has fractional + multi-slot weights: 0.5 + 0.5 + 2.0 + 1.5 = 4.5 slots
    dsa_nodes = _seed_syllabus(dsa, [("1.1", "0.5"), ("1.2", "0.5"), ("1.3", "2.0"), ("1.4", "1.5")])
    os_nodes = _seed_syllabus(os_subj, [("1.1", "1.0"), ("1.2", "1.0"), ("1.3", "1.0")])
    genai_nodes = _seed_syllabus(genai, [("1.1", "1.0"), ("1.2", "1.0"), ("1.3", "1.0")])

    SemesterSubject.objects.create(semester=sem, subject=dsa, is_synchronized=True, weekly_slot_quota=2)
    SemesterSubject.objects.create(semester=sem, subject=os_subj, is_synchronized=False, weekly_slot_quota=2)
    SemesterSubject.objects.create(semester=sem, subject=genai, is_synchronized=False, weekly_slot_quota=1)

    # Distinct mentors for synchronized DSA across A/B/C
    m_dsa = [
        Mentor.objects.create(employee_code=f"DSA-{i}", full_name=f"DSA Mentor {i}", mentor_type="INTERNAL")
        for i in range(3)
    ]
    # Shared internal mentor for OS (runs non-sync across A/B/C)
    m_os = Mentor.objects.create(employee_code="OS-1", full_name="Prof. OS", mentor_type="INTERNAL", max_daily_slots=4)
    # Co-primary mentors for GenAI
    m_ai_int = Mentor.objects.create(employee_code="AI-INT", full_name="Dr. AI Internal", mentor_type="INTERNAL")
    m_ai_ext = Mentor.objects.create(employee_code="AI-EXT", full_name="Ms. AI External", mentor_type="EXTERNAL")

    for idx, sec in enumerate(sections):
        FacultyMapping.objects.create(
            section=sec,
            subject=dsa,
            mapping_mode=FacultyMapping.MappingMode.SINGLE_PRIMARY,
            primary_mentor=m_dsa[idx],
        )
        FacultyMapping.objects.create(
            section=sec,
            subject=os_subj,
            mapping_mode=FacultyMapping.MappingMode.SINGLE_PRIMARY,
            primary_mentor=m_os,
        )
        FacultyMapping.objects.create(
            section=sec,
            subject=genai,
            mapping_mode=FacultyMapping.MappingMode.CO_PRIMARY,
            co_primary_internal=m_ai_int,
            co_primary_external=m_ai_ext,
        )

    return {
        "campus": campus,
        "batch": batch,
        "sem": sem,
        "cal": cal,
        "sections": sections,
        "dsa": dsa,
        "os": os_subj,
        "genai": genai,
        "dsa_nodes": dsa_nodes,
        "m_dsa": m_dsa,
        "m_os": m_os,
        "m_ai_int": m_ai_int,
        "m_ai_ext": m_ai_ext,
    }


@pytest.mark.django_db
class TestFractionalPacking:
    def test_pack_mixed_fractional_and_multislot_weights(self, baseline_world):
        nodes = baseline_world["dsa_nodes"]  # 0.5, 0.5, 2.0, 1.5
        demands = [TopicDemand(n, n.slot_weight) for n in nodes]
        capacities = [SlotCapacity(i, Decimal("1.00")) for i in range(4)]

        res = pack_topics_into_slots(demands, capacities)
        # Slot 0: 0.5 + 0.5
        assert [(a.syllabus_node.code, a.allocated_weight, a.part_index, a.part_total) for a in res.allocations_by_slot[0]] == [
            ("DSA-1.1", Decimal("0.50"), 1, 1),
            ("DSA-1.2", Decimal("0.50"), 1, 1),
        ]
        # Slot 1 & 2: 2.0 split across 2 slots (1/2, 2/2)
        assert [(a.syllabus_node.code, a.allocated_weight, a.part_index, a.part_total) for a in res.allocations_by_slot[1]] == [
            ("DSA-1.3", Decimal("1.00"), 1, 2),
        ]
        assert [(a.syllabus_node.code, a.allocated_weight, a.part_index, a.part_total) for a in res.allocations_by_slot[2]] == [
            ("DSA-1.3", Decimal("1.00"), 2, 2),
        ]
        # Slot 3: 1.0 of 1.5, leaving 0.50 overflow!
        assert [(a.syllabus_node.code, a.allocated_weight, a.part_index, a.part_total) for a in res.allocations_by_slot[3]] == [
            ("DSA-1.4", Decimal("1.00"), 1, 1),
        ]
        assert len(res.overflow) == 1
        assert res.overflow[0].syllabus_node.code == "DSA-1.4"
        assert res.overflow[0].remaining_weight == Decimal("0.50")


@pytest.mark.django_db
class TestBaselineGenerator:
    def test_generates_sync_coprimary_fractional_and_skips_holidays_lunch(self, baseline_world):
        ops = User.objects.create_user(username="ops_gen", password="pw", role=User.Role.ACADEMIC_OPS)
        result = generate_baseline_schedule(baseline_world["sem"], actor=ops)

        assert result.unmet_quotas == []
        assert result.syllabus_overflow == []
        # Capped to total syllabus weight per subject per section: 33 slots (zero extra empty slots)
        assert result.created_slots == 33
        assert result.snapshot is not None
        assert result.snapshot.snapshot_type == ScheduleSnapshot.SnapshotType.BASELINE
        assert AuditLog.objects.filter(action="BASELINE_GENERATED", actor=ops).exists()

        slots = list(ScheduleSlot.objects.filter(semester=baseline_world["sem"]).select_related("subject", "bell_slot"))
        # FR-01: zero classes on weekends, holidays, lunch, or buffer slots
        for s in slots:
            assert s.date.weekday() in {0, 1, 2, 3, 4}
            assert s.date != date(2027, 1, 13)
            assert s.bell_slot.slot_type == BellSlot.SlotType.CLASS

        # FR-03: synchronized DSA runs at exact same (date, slot_index) across A, B, C
        dsa_by_batch = defaultdict(set)
        for s in slots:
            if s.subject_id == baseline_world["dsa"].pk:
                assert s.sync_batch_id is not None
                dsa_by_batch[(s.sync_batch_id, s.date, s.slot_index)].add(s.section.code)
        assert len(dsa_by_batch) == 5  # Capped to DSA syllabus weight (5.00)
        assert all(codes == {"A", "B", "C"} for codes in dsa_by_batch.values())

        # FR-13: all CO_PRIMARY GenAI slots start as PENDING_SPLIT with assigned_mentor=None
        genai_slots = [s for s in slots if s.subject_id == baseline_world["genai"].pk]
        assert len(genai_slots) == 9
        assert all(s.status == ScheduleSlot.Status.PENDING_SPLIT and s.assigned_mentor_id is None for s in genai_slots)

        # Edge Case #1: Co-primary internal/external mentors have NO conflicting slot with PENDING_SPLIT GenAI
        ai_ids = {baseline_world["m_ai_int"].pk, baseline_world["m_ai_ext"].pk}
        for gs in genai_slots:
            conflicts = [
                s
                for s in slots
                if s.date == gs.date
                and s.start_minute < gs.end_minute
                and s.end_minute > gs.start_minute
                and s.assigned_mentor_id in ai_ids
            ]
            assert conflicts == []

        # FR-02: Section A DSA first slot holds two 0.50 sub-modules, next two hold 2.00 (1/2, 2/2)
        sec_a = baseline_world["sections"][0]
        sec_a_dsa = sorted(
            [s for s in slots if s.section_id == sec_a.pk and s.subject_id == baseline_world["dsa"].pk],
            key=lambda s: (s.date, s.start_minute),
        )
        first_allocs = list(sec_a_dsa[0].allocations.select_related("syllabus_node").order_by("sequence_in_slot"))
        assert [(a.syllabus_node.code, a.allocated_weight) for a in first_allocs] == [
            ("DSA-1.1", Decimal("0.50")),
            ("DSA-1.2", Decimal("0.50")),
        ]
        second_alloc = sec_a_dsa[1].allocations.select_related("syllabus_node").get()
        third_alloc = sec_a_dsa[2].allocations.select_related("syllabus_node").get()
        assert (second_alloc.syllabus_node.code, second_alloc.part_index, second_alloc.part_total) == ("DSA-1.3", 1, 2)
        assert (third_alloc.syllabus_node.code, third_alloc.part_index, third_alloc.part_total) == ("DSA-1.3", 2, 2)

    def test_respects_preexisting_mentor_leave_and_other_semester_bookings(self, baseline_world):
        # Put Prof. OS on leave Mon-Wed of Week 1; baseline should schedule OS on Thu/Fri!
        MentorLeave.objects.create(
            mentor=baseline_world["m_os"],
            start_date=date(2027, 1, 4),
            end_date=date(2027, 1, 6),
            reason="Conference",
        )
        res = generate_baseline_schedule(baseline_world["sem"])
        assert res.unmet_quotas == []
        os_wk1 = ScheduleSlot.objects.filter(
            semester=baseline_world["sem"],
            subject=baseline_world["os"],
            date__lte=date(2027, 1, 8),
        )
        assert all(s.date >= date(2027, 1, 7) for s in os_wk1)

    def test_validation_guards_and_rbac(self, baseline_world):
        student = User.objects.create_user(username="stud_gen", password="pw", role=User.Role.STUDENT)
        with pytest.raises(PermissionDenied):
            generate_baseline_schedule(baseline_world["sem"], actor=student)

        # Duplicate mentor across sections on a synchronized subject fails clearly
        fm_b = FacultyMapping.objects.get(section=baseline_world["sections"][1], subject=baseline_world["dsa"])
        fm_b.primary_mentor = baseline_world["m_dsa"][0]
        fm_b.save()
        with pytest.raises(BaselineGenerationError, match="distinct mentors"):
            generate_baseline_schedule(baseline_world["sem"])

    def test_replace_existing_preserves_delivered_and_past_slots(self, baseline_world):
        sem = baseline_world["sem"]
        generate_baseline_schedule(sem)

        sec_a = baseline_world["sections"][0]
        # Mark Section A's first DSA slot (DSA-1.1 + DSA-1.2) as DELIVERED (immutable)
        first_dsa = (
            ScheduleSlot.objects.filter(semester=sem, section=sec_a, subject=baseline_world["dsa"])
            .order_by("date", "start_minute")
            .first()
        )
        first_dsa.status = ScheduleSlot.Status.DELIVERED
        first_dsa.save()
        delivered_id = first_dsa.pk

        # Also add a past-date (yesterday) PLANNED slot simulating past history
        bell = BellSlot.objects.filter(calendar=baseline_world["cal"], slot_type=BellSlot.SlotType.CLASS).first()
        yesterday = ist_today() - timedelta(days=1)
        past_slot = ScheduleSlot.objects.create(
            date=yesterday,
            bell_slot=bell,
            slot_index=bell.slot_index,
            start_time=bell.start_time,
            end_time=bell.end_time,
            start_minute=bell.start_minute,
            end_minute=bell.end_minute,
            duration_weight=bell.slot_weight,
            semester=sem,
            section=sec_a,
            subject=baseline_world["os"],
            assigned_mentor=baseline_world["m_os"],
            mentor_assignment_role=ScheduleSlot.AssignmentRole.PRIMARY,
            status=ScheduleSlot.Status.PLANNED,
        )

        res = generate_baseline_schedule(sem, replace_existing=True)
        assert ScheduleSlot.objects.filter(pk=delivered_id, status=ScheduleSlot.Status.DELIVERED).exists()
        assert ScheduleSlot.objects.filter(pk=past_slot.pk).exists()
        assert res.created_slots > 0

        # Regenerated Section A future DSA slots must NOT duplicate already-delivered DSA-1.1/1.2!
        future_sec_a_dsa = ScheduleSlot.objects.filter(
            semester=sem, section=sec_a, subject=baseline_world["dsa"]
        ).exclude(pk=delivered_id)
        future_topic_codes = set(
            SlotTopicAllocation.objects.filter(schedule_slot__in=future_sec_a_dsa).values_list(
                "syllabus_node__code", flat=True
            )
        )
        assert "DSA-1.1" not in future_topic_codes
        assert "DSA-1.2" not in future_topic_codes
        assert "DSA-1.3" in future_topic_codes

    def test_nfr01_benchmark_10_sections_8_subjects_16_weeks(self, db):
        campus = Campus.objects.create(code="PERF", name="Perf Campus")
        batch = Batch.objects.create(code="PERF-27", start_year=2027, end_year=2031)
        sem = Semester.objects.create(batch=batch, campus=campus, number=1, label="Perf Sem")
        # 16 weeks * 5 days * 6 class slots/day = 480 slots/section capacity
        cal = AcademicCalendar.objects.create(
            semester=sem,
            start_date=date(2027, 1, 4),
            end_date=date(2027, 4, 23),
            working_weekdays=[0, 1, 2, 3, 4],
        )
        _create_standard_bell_slots(cal, count=6)

        sections = [
            Section.objects.create(
                semester=sem,
                code=f"S{i:02d}",
                strength=60,
                default_room=Room.objects.create(campus=campus, code=f"R{i:02d}", capacity=60),
            )
            for i in range(1, 11)
        ]
        subjects = [Subject.objects.create(code=f"SUB{i}", name=f"Subject {i}") for i in range(1, 9)]
        for subj in subjects:
            _seed_syllabus(subj, [(f"T{j}", "1.0") for j in range(1, 21)])
            SemesterSubject.objects.create(
                semester=sem,
                subject=subj,
                is_synchronized=(subj.code == "SUB1"),
                weekly_slot_quota=3,
            )

        # Create 20 mentors (plenty for 10 distinct mentors on sync SUB1 and 240 total slots/wk)
        mentors = [
            Mentor.objects.create(
                employee_code=f"PM{i:02d}",
                full_name=f"Mentor {i}",
                mentor_type="INTERNAL",
                max_daily_slots=6,
            )
            for i in range(20)
        ]
        for s_idx, sec in enumerate(sections):
            for subj_idx, subj in enumerate(subjects):
                mentor = mentors[s_idx] if subj.code == "SUB1" else mentors[(s_idx + subj_idx * 3) % 20]
                FacultyMapping.objects.create(
                    section=sec,
                    subject=subj,
                    mapping_mode=FacultyMapping.MappingMode.SINGLE_PRIMARY,
                    primary_mentor=mentor,
                )

        res = generate_baseline_schedule(sem)
        assert res.unmet_quotas == []
        # Capped to total syllabus weight: 10 sections * 8 subjects * 20 topics (weight 1.00) = 1,600 slots
        assert res.created_slots == 1600
        assert res.created_allocations == 1600  # 10 * 8 * 20 topics
        assert res.duration_ms < 5000, f"NFR-01 failed: baseline took {res.duration_ms:.1f}ms (>= 5000ms)"
