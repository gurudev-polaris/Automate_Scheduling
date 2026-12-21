import time as pytime
from datetime import date, datetime, time, timedelta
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
from core.time_utils import IST, week_start_monday
from curriculum.models import Subject, SyllabusNode
from operations.models import (
    AuditLog,
    CoPrimaryWeeklyPlan,
    DeliveryLog,
    EventOverride,
    MentorLeave,
    PendingReprojection,
    WebhookDelivery,
    WebhookEndpoint,
)
from operations.services import (
    ConflictError,
    ImmutableSlotError,
    ScheduleOperationError,
    StalePreviewError,
    apply_leave_with_fallback,
    confirm_bulk_reprojection,
    confirm_weekly_split,
    edit_slot_manually,
    get_resolution_options,
    insert_event_override,
    mark_slot_delivered,
    preview_bulk_reprojection,
    resolve_slot_leave,
)
from scheduling.models import (
    FacultyMapping,
    FacultyMappingSecondary,
    ScheduleSlot,
    SemesterSubject,
    SlotTopicAllocation,
)
from scheduling.services import generate_baseline_schedule


def _seed_syllabus(subject, items: list[tuple[str, str]]):
    mod = SyllabusNode.objects.create(
        subject=subject,
        node_type=SyllabusNode.NodeType.MODULE,
        code=f"{subject.code}-M1",
        title="Module 1",
        sequence_order=1,
    )
    return [
        SyllabusNode.objects.create(
            subject=subject,
            parent=mod,
            node_type=SyllabusNode.NodeType.SUB_MODULE,
            code=f"{subject.code}-{code}",
            title=f"Topic {code}",
            sequence_order=idx,
            slot_weight=Decimal(wt),
        )
        for idx, (code, wt) in enumerate(items, start=1)
    ]


@pytest.fixture
def ops_world(db):
    admin = User.objects.create_user(username="admin_op", password="pw", role=User.Role.ADMIN)
    ops = User.objects.create_user(username="ops_op", password="pw", role=User.Role.ACADEMIC_OPS)
    mentor_int_user = User.objects.create_user(username="mint", password="pw", role=User.Role.MENTOR)
    mentor_ext_user = User.objects.create_user(username="mext", password="pw", role=User.Role.MENTOR)
    other_mentor_user = User.objects.create_user(username="mother", password="pw", role=User.Role.MENTOR)

    WebhookEndpoint.objects.create(
        name="Ops Slack Hook",
        target_url="https://example.com/webhook",
        secret="test-secret",
        event_types=["*"],
        is_active=True,
    )

    campus = Campus.objects.create(code="OPS", name="Ops Campus")
    batch = Batch.objects.create(code="BTECH-OPS", start_year=2027, end_year=2031)
    sem = Semester.objects.create(batch=batch, campus=campus, number=1, label="Ops Sem 1")
    cal = AcademicCalendar.objects.create(
        semester=sem,
        start_date=date(2027, 1, 4),
        end_date=date(2027, 1, 15),  # 2 working weeks
        working_weekdays=[0, 1, 2, 3, 4],
    )
    for idx, (st, et) in enumerate(
        [(time(9, 0), time(10, 0)), (time(10, 0), time(11, 0)), (time(11, 0), time(12, 0)), (time(13, 0), time(14, 0))],
        start=1,
    ):
        BellSlot.objects.create(
            calendar=cal,
            slot_index=idx,
            label=f"P{idx}",
            start_time=st,
            end_time=et,
            slot_type=BellSlot.SlotType.CLASS,
            slot_weight=Decimal("1.00"),
        )

    room_a = Room.objects.create(campus=campus, code="A101", capacity=130)  # fits merged A+B
    room_b = Room.objects.create(campus=campus, code="B101", capacity=60)
    sec_a = Section.objects.create(semester=sem, code="A", strength=60, default_room=room_a)
    sec_b = Section.objects.create(semester=sem, code="B", strength=60, default_room=room_b)

    dsa = Subject.objects.create(code="DSA", name="Data Structures")
    genai = Subject.objects.create(code="GENAI", name="Generative AI")

    # 0.5 + 0.5 + 2.0 + 1.0 + 1.0 + 1.0 = 6.0 slots (exact 2 weeks @ 3/wk)
    _seed_syllabus(dsa, [("1", "0.5"), ("2", "0.5"), ("3", "2.0"), ("4", "1.0"), ("5", "1.0"), ("6", "1.0")])
    _seed_syllabus(genai, [("1", "1.0"), ("2", "1.0"), ("3", "1.0"), ("4", "1.0")])

    SemesterSubject.objects.create(semester=sem, subject=dsa, is_synchronized=True, weekly_slot_quota=3)
    SemesterSubject.objects.create(semester=sem, subject=genai, is_synchronized=False, weekly_slot_quota=2)

    m_dsa_a = Mentor.objects.create(employee_code="DA", full_name="DSA A", mentor_type="INTERNAL", user=other_mentor_user)
    m_dsa_b = Mentor.objects.create(employee_code="DB", full_name="DSA B", mentor_type="INTERNAL")
    m_sub = Mentor.objects.create(employee_code="SUB", full_name="Secondary Sub", mentor_type="INTERNAL")
    m_ai_int = Mentor.objects.create(employee_code="AII", full_name="AI Internal", mentor_type="INTERNAL", user=mentor_int_user)
    m_ai_ext = Mentor.objects.create(employee_code="AIE", full_name="AI External", mentor_type="EXTERNAL", user=mentor_ext_user)

    fm_dsa_a = FacultyMapping.objects.create(
        section=sec_a, subject=dsa, mapping_mode="SINGLE_PRIMARY", primary_mentor=m_dsa_a
    )
    fm_dsa_b = FacultyMapping.objects.create(
        section=sec_b, subject=dsa, mapping_mode="SINGLE_PRIMARY", primary_mentor=m_dsa_b
    )
    FacultyMappingSecondary.objects.create(faculty_mapping=fm_dsa_b, mentor=m_sub, priority_order=1)

    fm_ai_a = FacultyMapping.objects.create(
        section=sec_a, subject=genai, mapping_mode="CO_PRIMARY", co_primary_internal=m_ai_int, co_primary_external=m_ai_ext
    )
    fm_ai_b = FacultyMapping.objects.create(
        section=sec_b, subject=genai, mapping_mode="CO_PRIMARY", co_primary_internal=m_ai_int, co_primary_external=m_ai_ext
    )

    generate_baseline_schedule(sem, actor=admin)

    return {
        "admin": admin,
        "ops": ops,
        "mint_user": mentor_int_user,
        "mext_user": mentor_ext_user,
        "other_mentor_user": other_mentor_user,
        "sem": sem,
        "cal": cal,
        "sec_a": sec_a,
        "sec_b": sec_b,
        "room_a": room_a,
        "room_b": room_b,
        "dsa": dsa,
        "genai": genai,
        "m_dsa_a": m_dsa_a,
        "m_dsa_b": m_dsa_b,
        "m_sub": m_sub,
        "m_ai_int": m_ai_int,
        "m_ai_ext": m_ai_ext,
        "fm_ai_a": fm_ai_a,
        "fm_ai_b": fm_ai_b,
        "now": datetime(2027, 1, 4, 8, 0, tzinfo=IST),
    }


@pytest.mark.django_db
class TestLeaveResolutionAndFallback:
    def test_fr06_swap_to_secondary_mentor(self, ops_world):
        slot_b = (
            ScheduleSlot.objects.filter(section=ops_world["sec_b"], subject=ops_world["dsa"])
            .order_by("date", "start_minute")
            .first()
        )
        options = get_resolution_options(slot_b, now=ops_world["now"])
        assert [s["mentor_id"] for s in options["available_secondaries"]] == [ops_world["m_sub"].pk]
        assert len(options["compatible_merge_hosts"]) == 1

        res = resolve_slot_leave(
            slot_b,
            actor=ops_world["ops"],
            mode="SWAP",
            secondary_mentor=ops_world["m_sub"],
            reason="Sick leave",
            now=ops_world["now"],
        )
        slot_b.refresh_from_db()
        assert res.mode_applied == "SWAP"
        assert slot_b.assigned_mentor_id == ops_world["m_sub"].pk
        assert slot_b.mentor_assignment_role == ScheduleSlot.AssignmentRole.SECONDARY
        assert AuditLog.objects.filter(action="LEAVE_SWAPPED", entity_id=str(slot_b.pk)).exists()
        assert WebhookDelivery.objects.filter(event_type="leave.resolved").exists()

    def test_fr07_auto_merge_fallback_when_primary_and_secondary_unavailable(self, ops_world):
        slot_b = (
            ScheduleSlot.objects.filter(section=ops_world["sec_b"], subject=ops_world["dsa"])
            .order_by("date", "start_minute")
            .first()
        )
        # Put secondary mentor on leave across slot_b's window!
        MentorLeave.objects.create(
            mentor=ops_world["m_sub"],
            start_date=slot_b.date,
            end_date=slot_b.date,
            reason="Also away",
        )
        leave, results, unresolved = apply_leave_with_fallback(
            mentor=ops_world["m_dsa_b"],
            start_date=slot_b.date,
            end_date=slot_b.date,
            actor=ops_world["ops"],
            preferred_mode="AUTO",
            reason="Dual absence test",
            now=ops_world["now"],
        )
        assert unresolved == []
        assert len(results) == 1
        assert results[0].mode_applied == "AUTO_MERGED"
        assert leave.resolution_mode == MentorLeave.ResolutionMode.AUTO_MERGED

        slot_b.refresh_from_db()
        assert slot_b.status == ScheduleSlot.Status.MERGED
        assert slot_b.merged_into_slot_id is not None
        assert slot_b.merged_into_slot.section_id == ops_world["sec_a"].pk
        assert AuditLog.objects.filter(action="LEAVE_AUTO_MERGED", entity_id=str(slot_b.pk)).exists()
        assert WebhookDelivery.objects.filter(event_type="slot.merged").exists()

    def test_merge_with_topic_mismatch_warns_and_shifts_guest_topics(self, ops_world):
        # Advance Section B's topic pointer by inserting a small event on B's first slot first!
        b_slots = list(
            ScheduleSlot.objects.filter(section=ops_world["sec_b"], subject=ops_world["dsa"]).order_by(
                "date", "start_minute"
            )
        )
        a_slots = list(
            ScheduleSlot.objects.filter(section=ops_world["sec_a"], subject=ops_world["dsa"]).order_by(
                "date", "start_minute"
            )
        )
        # Alter second slot of B to simulate divergence (swap its topic code vs A)
        SlotTopicAllocation.objects.filter(schedule_slot=b_slots[1]).delete()
        extra_node = SyllabusNode.objects.get(code="DSA-6")
        SlotTopicAllocation.objects.create(
            schedule_slot=b_slots[1], syllabus_node=extra_node, allocated_weight=Decimal("1.00"), sequence_in_slot=1
        )

        res = resolve_slot_leave(
            b_slots[1],
            actor=ops_world["ops"],
            mode="MERGE",
            host_slot=a_slots[1],
            adopt_host_topics=True,
            now=ops_world["now"],
        )
        assert any("Topic mismatch" in w for w in res.warnings)
        # Guest slot adopted host's topics (DSA-3)
        adopted = list(b_slots[1].allocations.values_list("syllabus_node__code", flat=True))
        assert adopted == ["DSA-3"]
        # Displaced DSA-6 was shifted forward into B's future slot (not dropped!)
        later_codes = set(
            SlotTopicAllocation.objects.filter(schedule_slot__in=b_slots[2:]).values_list(
                "syllabus_node__code", flat=True
            )
        )
        assert "DSA-6" in later_codes


@pytest.mark.django_db
class TestCoPrimarySplit:
    def test_fr13_weekly_bifurcation_attribution_and_rbac(self, ops_world):
        wk_start = week_start_monday(date(2027, 1, 4))
        slots = list(
            ScheduleSlot.objects.filter(
                faculty_mapping=ops_world["fm_ai_a"],
                date__gte=wk_start,
                date__lte=wk_start + timedelta(days=6),
            ).order_by("date", "start_minute")
        )
        assert len(slots) == 2
        assert all(s.status == ScheduleSlot.Status.PENDING_SPLIT for s in slots)

        assignments = {
            slots[0].pk: "INTERNAL",
            slots[1].pk: "EXTERNAL",
        }

        # Unauthorized mentor cannot confirm another subject's co-primary split!
        with pytest.raises(PermissionDenied):
            confirm_weekly_split(
                ops_world["fm_ai_a"], wk_start, assignments, actor=ops_world["other_mentor_user"], now=ops_world["now"]
            )
        assert AuditLog.objects.filter(action="ACCESS_DENIED", actor=ops_world["other_mentor_user"]).exists()

        # Assigned co-primary mentor succeeds!
        plan = confirm_weekly_split(
            ops_world["fm_ai_a"],
            wk_start,
            assignments,
            actor=ops_world["mint_user"],
            notes="Week 1 split confirmed",
            now=ops_world["now"],
        )
        assert plan.status == CoPrimaryWeeklyPlan.Status.CONFIRMED
        slots[0].refresh_from_db()
        slots[1].refresh_from_db()
        assert slots[0].status == ScheduleSlot.Status.PLANNED
        assert slots[0].assigned_mentor_id == ops_world["m_ai_int"].pk
        assert slots[0].mentor_assignment_role == ScheduleSlot.AssignmentRole.INTERNAL
        assert slots[1].assigned_mentor_id == ops_world["m_ai_ext"].pk
        assert slots[1].mentor_assignment_role == ScheduleSlot.AssignmentRole.EXTERNAL
        assert WebhookDelivery.objects.filter(event_type="coprimary.confirmed").exists()


@pytest.mark.django_db
class TestAutoCancelAndBulkReprojection:
    def test_fr08_same_day_two_hour_event_cancels_shifts_and_warns_sync_break(self, ops_world):
        sec_a = ops_world["sec_a"]
        first_dsa = (
            ScheduleSlot.objects.filter(section=sec_a, subject=ops_world["dsa"])
            .order_by("date", "start_minute")
            .first()
        )
        # Span 2 hours starting at first_dsa (same-day morning event, now=08:00 IST)
        ev_start = first_dsa.start_minute
        ev_end = min(1440, ev_start + 120)
        now = datetime.combine(first_dsa.date, time(8, 0), tzinfo=IST)

        # Capture original remaining DSA weights before event
        orig_dsa_slots = list(
            ScheduleSlot.objects.filter(section=sec_a, subject=ops_world["dsa"]).order_by("date", "start_minute")
        )
        first_codes = list(
            orig_dsa_slots[0].allocations.order_by("sequence_in_slot").values_list("syllabus_node__code", flat=True)
        )
        assert first_codes == ["DSA-1", "DSA-2"]

        t0 = pytime.perf_counter()
        result = insert_event_override(
            semester=ops_world["sem"],
            title="Industry GenAI Workshop",
            event_type=EventOverride.EventType.INDUSTRY_SESSION,
            target_date=first_dsa.date,
            start_minute=ev_start,
            end_minute=ev_end,
            affected_sections=[sec_a],
            actor=ops_world["ops"],
            speaker_name="CTO Guest",
            now=now,
        )
        elapsed_ms = (pytime.perf_counter() - t0) * 1000
        assert elapsed_ms < 1000, f"FR-08 override exceeded 1s SLA: {elapsed_ms:.1f}ms"

        assert first_dsa.pk in result.cancelled_slot_ids
        assert len(result.event_slot_ids) >= 1
        # Partial-section override on synchronized DSA emits explicit sync-break warning (Edge Case #4)
        assert any("partially overridden" in w for w in result.sync_break_warnings)

        first_dsa.refresh_from_db()
        assert first_dsa.status == ScheduleSlot.Status.CANCELLED_BY_EVENT
        assert ScheduleSlot.objects.filter(id__in=result.event_slot_ids, status=ScheduleSlot.Status.EVENT).exists()

        # Displaced fractional topics (DSA-1 + DSA-2) shifted into next available DSA slot!
        remaining_dsa = list(
            ScheduleSlot.objects.filter(
                section=sec_a, subject=ops_world["dsa"], status__in=[ScheduleSlot.Status.PLANNED]
            ).order_by("date", "start_minute")
        )
        next_codes = list(
            remaining_dsa[0].allocations.order_by("sequence_in_slot").values_list("syllabus_node__code", flat=True)
        )
        assert next_codes == ["DSA-1", "DSA-2"]
        # Since 1 full DSA slot was cancelled on a tight 6-slot syllabus, overflow must be flagged (never dropped!)
        assert len(result.overflow) >= 1
        assert WebhookDelivery.objects.filter(event_type="event.inserted").exists()
        assert WebhookDelivery.objects.filter(event_type="syllabus.overflow").exists()

    def test_fr08_rejects_in_progress_and_past_windows(self, ops_world):
        first_slot = ScheduleSlot.objects.filter(section=ops_world["sec_a"]).order_by("date", "start_minute").first()
        # Simulate now = 15 minutes AFTER slot start (in-progress!)
        in_progress_now = datetime.combine(first_slot.date, first_slot.start_time, tzinfo=IST) + timedelta(minutes=15)
        with pytest.raises(ImmutableSlotError):
            insert_event_override(
                semester=ops_world["sem"],
                title="Too Late Event",
                event_type=EventOverride.EventType.GUEST_LECTURE,
                target_date=first_slot.date,
                start_minute=first_slot.start_minute,
                end_minute=first_slot.end_minute,
                affected_sections=[ops_world["sec_a"]],
                actor=ops_world["ops"],
                now=in_progress_now,
            )

    def test_fr09_bulk_diff_preview_optimistic_lock_and_admin_only_confirm(self, ops_world):
        target_day = date(2027, 1, 11)
        preview = preview_bulk_reprojection(
            semester=ops_world["sem"],
            trigger_type=PendingReprojection.TriggerType.HOLIDAY,
            change_spec={"dates": [target_day.isoformat()], "name": "Unplanned Holiday"},
            actor=ops_world["ops"],
            now=ops_world["now"],
        )
        assert preview.status == PendingReprojection.Status.PENDING
        assert len(preview.diff_preview["cancelled_slots"]) > 0
        # Dry-run made zero DB changes!
        assert not Holiday.objects.filter(calendar=ops_world["cal"], date=target_day).exists()

        # Academic Ops cannot confirm bulk re-projections (Admin only, NFR-05!)
        with pytest.raises(PermissionDenied):
            confirm_bulk_reprojection(preview, actor=ops_world["ops"], now=ops_world["now"])

        # Admin confirms cleanly
        committed = confirm_bulk_reprojection(preview, actor=ops_world["admin"], now=ops_world["now"])
        assert committed.status == PendingReprojection.Status.COMMITTED
        assert Holiday.objects.filter(calendar=ops_world["cal"], date=target_day).exists()

        # Stale preview check: create a second preview, mutate schedule_version, confirm must raise StalePreviewError
        preview2 = preview_bulk_reprojection(
            semester=ops_world["sem"],
            trigger_type=PendingReprojection.TriggerType.HOLIDAY,
            change_spec={"dates": ["2027-01-12"], "name": "Another Holiday"},
            actor=ops_world["admin"],
            now=ops_world["now"],
        )
        sem = ops_world["sem"]
        sem.refresh_from_db()
        sem.schedule_version += 1
        sem.save(update_fields=["schedule_version"])

        with pytest.raises(StalePreviewError):
            confirm_bulk_reprojection(preview2, actor=ops_world["admin"], now=ops_world["now"])
        preview2.refresh_from_db()
        assert preview2.status == PendingReprojection.Status.STALE


@pytest.mark.django_db
class TestManualEditAndDeliveryGrace:
    def test_fr11_manual_edit_requires_reason_and_delivery_grace_window(self, ops_world):
        dsa_a_slot = (
            ScheduleSlot.objects.filter(section=ops_world["sec_a"], subject=ops_world["dsa"])
            .order_by("date", "start_minute")
            .first()
        )
        dsa_b_slot = (
            ScheduleSlot.objects.filter(section=ops_world["sec_b"], subject=ops_world["dsa"])
            .order_by("date", "start_minute")
            .first()
        )
        # Missing reason rejected
        with pytest.raises(ScheduleOperationError):
            edit_slot_manually(dsa_a_slot, actor=ops_world["ops"], reason="  ", notes="x", now=ops_world["now"])

        # Valid edit writes AuditLog
        edit_slot_manually(
            dsa_a_slot,
            actor=ops_world["ops"],
            reason="Room projector maintenance",
            notes="Move to backup projector",
            now=ops_world["now"],
        )
        assert AuditLog.objects.filter(action="SLOT_MANUAL_EDIT", entity_id=str(dsa_a_slot.pk)).exists()

        # Merge B into A, then mark A delivered within 48h grace window (partial first 0.50 topic!)
        resolve_slot_leave(
            dsa_b_slot, actor=ops_world["ops"], mode="MERGE", host_slot=dsa_a_slot, now=ops_world["now"]
        )
        first_alloc_node = dsa_a_slot.allocations.order_by("sequence_in_slot").first().syllabus_node_id

        # Cannot mark future slot delivered before start
        with pytest.raises(ImmutableSlotError):
            mark_slot_delivered(dsa_a_slot, actor=ops_world["other_mentor_user"], now=ops_world["now"])

        # Within 48h grace window succeeds and propagates DeliveryLog to merged guest B!
        within_grace = datetime.combine(dsa_a_slot.date, dsa_a_slot.end_time, tzinfo=IST) + timedelta(hours=12)
        mark_slot_delivered(
            dsa_a_slot,
            actor=ops_world["other_mentor_user"],
            delivered_topic_ids=[first_alloc_node],
            now=within_grace,
        )
        assert DeliveryLog.objects.filter(schedule_slot=dsa_a_slot, weight_delivered=Decimal("0.50")).exists()
        assert DeliveryLog.objects.filter(schedule_slot=dsa_b_slot, weight_delivered=Decimal("0.50")).exists()

        # Delivered slot is now immutable forever
        with pytest.raises(ImmutableSlotError):
            edit_slot_manually(dsa_a_slot, actor=ops_world["admin"], reason="Try alter delivered", now=within_grace)

        # Past 48h grace window blocks marking another slot delivered
        second_a = (
            ScheduleSlot.objects.filter(section=ops_world["sec_a"], subject=ops_world["dsa"], status="PLANNED")
            .order_by("date", "start_minute")
            .first()
        )
        expired_now = datetime.combine(second_a.date, second_a.end_time, tzinfo=IST) + timedelta(hours=49)
        with pytest.raises(ImmutableSlotError, match="grace window"):
            mark_slot_delivered(second_a, actor=ops_world["admin"], now=expired_now)
