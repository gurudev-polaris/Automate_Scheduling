import json
from datetime import date, time
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.urls import reverse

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
from core.csv_utils import sanitize_csv_cell
from core.time_utils import format_minutes, ist_now, week_start_monday
from curriculum.models import Subject, SyllabusImportBatch, SyllabusNode
from curriculum.services.ingestion import ingest_syllabus
from operations.models import AuditLog, EventOverride
from scheduling.models import (
    FacultyMapping,
    FacultyMappingSecondary,
    ScheduleSlot,
    SlotTopicAllocation,
)


@pytest.fixture
def base_world(db):
    campus = Campus.objects.create(code="MAIN", name="Main Campus", city="Bengaluru")
    campus2 = Campus.objects.create(code="WEST", name="West Campus", city="Bengaluru")
    batch = Batch.objects.create(code="BTECH-2026", start_year=2026, end_year=2030)

    sem1 = Semester.objects.create(batch=batch, campus=campus, number=1, label="Sem 1")
    sem2 = Semester.objects.create(batch=batch, campus=campus2, number=1, label="Sem 1 West")

    cal1 = AcademicCalendar.objects.create(
        semester=sem1,
        start_date=date(2026, 1, 5),
        end_date=date(2026, 5, 1),
        working_weekdays=[0, 1, 2, 3, 4],
    )
    cal2 = AcademicCalendar.objects.create(
        semester=sem2,
        start_date=date(2026, 1, 5),
        end_date=date(2026, 5, 1),
        working_weekdays=[0, 1, 2, 3, 4],
    )

    slot1 = BellSlot.objects.create(
        calendar=cal1,
        slot_index=1,
        label="Slot 1",
        start_time=time(9, 0),
        end_time=time(10, 0),
        slot_type=BellSlot.SlotType.CLASS,
        slot_weight=Decimal("1.00"),
    )
    slot2 = BellSlot.objects.create(
        calendar=cal1,
        slot_index=2,
        label="Slot 2",
        start_time=time(10, 0),
        end_time=time(11, 0),
        slot_type=BellSlot.SlotType.CLASS,
        slot_weight=Decimal("1.00"),
    )
    # Offset bell slot on campus 2 (09:30 - 10:30) to verify partial-overlap triggers!
    slot_offset = BellSlot.objects.create(
        calendar=cal2,
        slot_index=1,
        label="Offset Slot",
        start_time=time(9, 30),
        end_time=time(10, 30),
        slot_type=BellSlot.SlotType.CLASS,
        slot_weight=Decimal("1.00"),
    )
    # Non-overlapping slot on campus 2 sharing slot_index=1 (11:00 - 12:00)
    slot_later = BellSlot.objects.create(
        calendar=cal2,
        slot_index=2,
        label="Later Slot",
        start_time=time(11, 0),
        end_time=time(12, 0),
        slot_type=BellSlot.SlotType.CLASS,
        slot_weight=Decimal("1.00"),
    )

    room_a = Room.objects.create(campus=campus, code="R101", capacity=60)
    room_b = Room.objects.create(campus=campus, code="R102", capacity=60)
    room_w = Room.objects.create(campus=campus2, code="W101", capacity=60)

    sec_a = Section.objects.create(semester=sem1, code="A", strength=60, default_room=room_a)
    sec_b = Section.objects.create(semester=sem1, code="B", strength=60, default_room=room_b)
    sec_w = Section.objects.create(semester=sem2, code="A", strength=55, default_room=room_w)

    internal_m1 = Mentor.objects.create(
        employee_code="INT001", full_name="Dr. Asha Rao", mentor_type=Mentor.MentorType.INTERNAL
    )
    internal_m2 = Mentor.objects.create(
        employee_code="INT002", full_name="Prof. Vikram Nair", mentor_type=Mentor.MentorType.INTERNAL
    )
    external_m1 = Mentor.objects.create(
        employee_code="EXT001", full_name="Meera Krishnan", mentor_type=Mentor.MentorType.EXTERNAL
    )

    subj_dsa = Subject.objects.create(code="CS201", name="Data Structures & Algorithms", syllabus_version="v1")
    subj_genai = Subject.objects.create(code="AI301", name="Generative AI", syllabus_version="v1")

    return {
        "campus": campus,
        "campus2": campus2,
        "sem1": sem1,
        "sem2": sem2,
        "cal1": cal1,
        "cal2": cal2,
        "slot1": slot1,
        "slot2": slot2,
        "slot_offset": slot_offset,
        "slot_later": slot_later,
        "room_a": room_a,
        "room_b": room_b,
        "room_w": room_w,
        "sec_a": sec_a,
        "sec_b": sec_b,
        "sec_w": sec_w,
        "int1": internal_m1,
        "int2": internal_m2,
        "ext1": external_m1,
        "dsa": subj_dsa,
        "genai": subj_genai,
    }


def _make_slot(section, bell_slot, **kwargs):
    return ScheduleSlot(
        date=kwargs.pop("date", date(2026, 1, 5)),
        bell_slot=bell_slot,
        slot_index=bell_slot.slot_index,
        start_time=bell_slot.start_time,
        end_time=bell_slot.end_time,
        start_minute=bell_slot.start_minute,
        end_minute=bell_slot.end_minute,
        duration_weight=bell_slot.slot_weight,
        semester=section.semester,
        section=section,
        **kwargs,
    )


@pytest.mark.django_db
class TestCoreAndRBAC:
    def test_sqlite_foreign_keys_enabled(self):
        with connection.cursor() as cursor:
            assert cursor.execute("PRAGMA foreign_keys;").fetchone() == (1,)

    def test_ist_time_and_csv_utils(self):
        now = ist_now()
        assert now.tzinfo is not None and str(now.tzinfo) == "Asia/Kolkata"
        assert format_minutes(570) == "09:30"
        assert format_minutes(1440) == "24:00"
        assert week_start_monday(date(2026, 1, 7)) == date(2026, 1, 5)
        assert sanitize_csv_cell("=SUM(A1:A2)") == "'=SUM(A1:A2)"
        assert sanitize_csv_cell("Normal") == "Normal"

    def test_rbac_groups_created_and_synced(self):
        expected = {"Admin", "Academic Ops", "Mentor", "Student"}
        assert expected.issubset(set(Group.objects.values_list("name", flat=True)))

        user = User.objects.create_user(username="ops1", password="pw", role=User.Role.ACADEMIC_OPS)
        assert list(user.groups.values_list("name", flat=True)) == ["Academic Ops"]

        user.role = User.Role.MENTOR
        user.save()
        assert list(user.groups.values_list("name", flat=True)) == ["Mentor"]

    def test_audit_log_is_immutable(self):
        log = AuditLog.objects.create(action="TEST", entity_type="Slot", entity_id="1")
        log.reason = "tampered"
        with pytest.raises(PermissionDenied):
            log.save()
        with pytest.raises(PermissionDenied):
            AuditLog.objects.filter(pk=log.pk).update(reason="tampered")
        with pytest.raises(PermissionDenied):
            log.delete()
        with pytest.raises(PermissionDenied):
            AuditLog.objects.filter(pk=log.pk).delete()
        # Only purge flag permits deletion
        AuditLog.objects.filter(pk=log.pk).delete(allow_purge=True)
        assert not AuditLog.objects.filter(pk=log.pk).exists()


@pytest.mark.django_db
class TestAcademicAndCurriculumConstraints:
    def test_calendar_rejects_bad_weekdays_and_dates(self, base_world):
        with pytest.raises(ValidationError):
            base_world["cal1"].working_weekdays = [0, 0, 1]
            base_world["cal1"].save()

        sem = Semester.objects.create(
            batch=base_world["sem1"].batch,
            campus=base_world["campus"],
            number=2,
            label="Sem 2",
        )
        with pytest.raises(ValidationError):
            AcademicCalendar.objects.create(
                semester=sem,
                start_date=date(2026, 6, 10),
                end_date=date(2026, 6, 1),
            )

    def test_bellslot_overlap_trigger_and_lunch_weight_check(self, base_world):
        cal1 = base_world["cal1"]
        # Partial overlap (09:30 - 10:30 overlaps Slot 1 and Slot 2)
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                BellSlot.objects.create(
                    calendar=cal1,
                    slot_index=9,
                    label="Bad Overlap",
                    start_time=time(9, 30),
                    end_time=time(10, 30),
                    slot_type=BellSlot.SlotType.CLASS,
                    slot_weight=Decimal("1.00"),
                )

        # Lunch must have 0.00 weight
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                BellSlot.objects.create(
                    calendar=cal1,
                    slot_index=10,
                    label="Bad Lunch",
                    start_time=time(12, 0),
                    end_time=time(13, 0),
                    slot_type=BellSlot.SlotType.LUNCH,
                    slot_weight=Decimal("1.00"),
                )

        # Valid lunch passes
        lunch = BellSlot.objects.create(
            calendar=cal1,
            slot_index=3,
            label="Lunch",
            start_time=time(12, 0),
            end_time=time(13, 0),
            slot_type=BellSlot.SlotType.LUNCH,
            slot_weight=Decimal("0.00"),
        )
        assert lunch.start_minute == 720 and lunch.end_minute == 780

        # Holiday unique per calendar/date
        Holiday.objects.create(calendar=cal1, date=date(2026, 1, 26), name="Republic Day")
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                Holiday.objects.create(calendar=cal1, date=date(2026, 1, 26), name="Dup")

    def test_syllabus_node_hierarchy_and_fractional_weights(self, base_world):
        dsa = base_world["dsa"]
        mod = SyllabusNode.objects.create(
            subject=dsa,
            node_type=SyllabusNode.NodeType.MODULE,
            code="M1",
            title="Arrays & Lists",
            sequence_order=1,
        )
        sub1 = SyllabusNode.objects.create(
            subject=dsa,
            parent=mod,
            node_type=SyllabusNode.NodeType.SUB_MODULE,
            code="M1.1",
            title="Dynamic Arrays",
            sequence_order=1,
            slot_weight=Decimal("0.50"),
        )
        assert sub1.slot_weight == Decimal("0.50")

        # Sub-module cannot parent another sub-module
        with pytest.raises(ValidationError):
            SyllabusNode.objects.create(
                subject=dsa,
                parent=sub1,
                node_type=SyllabusNode.NodeType.SUB_MODULE,
                code="M1.1.1",
                title="Too Deep",
                sequence_order=1,
                slot_weight=Decimal("0.50"),
            )

        # Module cannot carry slot_weight
        with pytest.raises(ValidationError):
            SyllabusNode.objects.create(
                subject=dsa,
                node_type=SyllabusNode.NodeType.MODULE,
                code="M2",
                title="Bad Module",
                sequence_order=2,
                slot_weight=Decimal("1.00"),
            )


@pytest.mark.django_db
class TestSchedulingConstraintsAndTriggers:
    def test_faculty_mapping_modes_and_trigger(self, base_world):
        fm_single = FacultyMapping.objects.create(
            section=base_world["sec_a"],
            subject=base_world["dsa"],
            mapping_mode=FacultyMapping.MappingMode.SINGLE_PRIMARY,
            primary_mentor=base_world["int1"],
        )
        FacultyMappingSecondary.objects.create(
            faculty_mapping=fm_single,
            mentor=base_world["int2"],
            priority_order=1,
        )

        fm_co = FacultyMapping.objects.create(
            section=base_world["sec_a"],
            subject=base_world["genai"],
            mapping_mode=FacultyMapping.MappingMode.CO_PRIMARY,
            co_primary_internal=base_world["int1"],
            co_primary_external=base_world["ext1"],
        )
        assert fm_co.mapping_mode == FacultyMapping.MappingMode.CO_PRIMARY

        # Swapped internal/external rejected by clean()
        with pytest.raises(ValidationError):
            FacultyMapping.objects.create(
                section=base_world["sec_b"],
                subject=base_world["genai"],
                mapping_mode=FacultyMapping.MappingMode.CO_PRIMARY,
                co_primary_internal=base_world["ext1"],
                co_primary_external=base_world["int1"],
            )

        # Even bulk_create (bypassing clean()) is rejected by SQLite trigger!
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                FacultyMapping.objects.bulk_create(
                    [
                        FacultyMapping(
                            section=base_world["sec_b"],
                            subject=base_world["genai"],
                            mapping_mode=FacultyMapping.MappingMode.CO_PRIMARY,
                            co_primary_internal=base_world["int1"],
                            co_primary_external=base_world["int2"],
                        )
                    ]
                )

    def test_mentor_room_section_overlap_and_bulk_create(self, base_world):
        s1 = _make_slot(
            base_world["sec_a"],
            base_world["slot1"],
            subject=base_world["dsa"],
            assigned_mentor=base_world["int1"],
            mentor_assignment_role=ScheduleSlot.AssignmentRole.PRIMARY,
            room=base_world["room_a"],
        )
        s1.save()

        # Partial cross-campus mentor overlap (09:30-10:30 vs 09:00-10:00) blocked by trigger!
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                _make_slot(
                    base_world["sec_w"],
                    base_world["slot_offset"],
                    subject=base_world["dsa"],
                    assigned_mentor=base_world["int1"],
                    room=base_world["room_w"],
                ).save()

        # Same mentor at non-overlapping slot on campus 2 succeeds even if slot_index differs
        _make_slot(
            base_world["sec_w"],
            base_world["slot_later"],
            subject=base_world["dsa"],
            assigned_mentor=base_world["int1"],
            room=base_world["room_w"],
        ).save()

        # Room double-booking blocked
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                _make_slot(
                    base_world["sec_b"],
                    base_world["slot1"],
                    subject=base_world["dsa"],
                    assigned_mentor=base_world["int2"],
                    room=base_world["room_a"],
                ).save()

        # bulk_create mentor overlap blocked by trigger
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                ScheduleSlot.objects.bulk_create(
                    [
                        _make_slot(
                            base_world["sec_b"],
                            base_world["slot1"],
                            subject=base_world["dsa"],
                            assigned_mentor=base_world["int1"],
                            room=base_world["room_b"],
                        )
                    ]
                )

    def test_merged_and_cancelled_event_coexistence_and_fractional_allocs(self, base_world):
        host = _make_slot(
            base_world["sec_a"],
            base_world["slot1"],
            subject=base_world["dsa"],
            assigned_mentor=base_world["int1"],
            mentor_assignment_role=ScheduleSlot.AssignmentRole.MERGED_HOST,
            room=base_world["room_a"],
        )
        host.save()

        # Merged guest slot referencing host mentor does NOT trigger double-booking
        guest = _make_slot(
            base_world["sec_b"],
            base_world["slot1"],
            subject=base_world["dsa"],
            assigned_mentor=base_world["int1"],
            room=base_world["room_a"],
            status=ScheduleSlot.Status.MERGED,
            merged_into_slot=host,
        )
        guest.save()

        # PENDING_SPLIT cannot have assigned_mentor
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                _make_slot(
                    base_world["sec_a"],
                    base_world["slot2"],
                    subject=base_world["genai"],
                    assigned_mentor=base_world["int1"],
                    status=ScheduleSlot.Status.PENDING_SPLIT,
                ).save()

        # Valid PENDING_SPLIT succeeds
        pending = _make_slot(
            base_world["sec_a"],
            base_world["slot2"],
            subject=base_world["genai"],
            assigned_mentor=None,
            status=ScheduleSlot.Status.PENDING_SPLIT,
        )
        pending.save()

        # CANCELLED_BY_EVENT coexists with replacement EVENT row on the same section/time
        event = EventOverride.objects.create(
            semester=base_world["sem1"],
            title="Industry AI Talk",
            date=date(2026, 1, 5),
            start_minute=540,
            end_minute=600,
        )
        event.affected_sections.add(base_world["sec_a"])
        host.status = ScheduleSlot.Status.CANCELLED_BY_EVENT
        host.cancelled_by_event = event
        host.save()

        event_slot = _make_slot(
            base_world["sec_a"],
            base_world["slot1"],
            subject=None,
            assigned_mentor=None,
            room=base_world["room_a"],
            status=ScheduleSlot.Status.EVENT,
            event_override=event,
        )
        event_slot.save()

        # Fractional SlotTopicAllocation (two 0.50 sub-modules in one 1.00 slot)
        mod = SyllabusNode.objects.create(
            subject=base_world["genai"],
            node_type=SyllabusNode.NodeType.MODULE,
            code="G1",
            title="Foundations",
            sequence_order=1,
        )
        sub1 = SyllabusNode.objects.create(
            subject=base_world["genai"],
            parent=mod,
            node_type=SyllabusNode.NodeType.SUB_MODULE,
            code="G1.1",
            title="Embeddings",
            sequence_order=1,
            slot_weight=Decimal("0.50"),
        )
        sub2 = SyllabusNode.objects.create(
            subject=base_world["genai"],
            parent=mod,
            node_type=SyllabusNode.NodeType.SUB_MODULE,
            code="G1.2",
            title="Attention",
            sequence_order=2,
            slot_weight=Decimal("0.50"),
        )
        SlotTopicAllocation.objects.create(
            schedule_slot=pending, syllabus_node=sub1, allocated_weight=Decimal("0.50"), sequence_in_slot=1
        )
        SlotTopicAllocation.objects.create(
            schedule_slot=pending, syllabus_node=sub2, allocated_weight=Decimal("0.50"), sequence_in_slot=2
        )
        assert pending.allocations.count() == 2


@pytest.mark.django_db
class TestSyllabusIngestionAndViewRBAC:
    def test_valid_csv_ingestion_preserves_order_and_fractions(self, base_world):
        csv_data = "\n".join(
            [
                "module_code,module_title,module_order,sub_module_code,sub_module_title,sub_module_order,slot_weight,is_co_primary_splittable",
                "M1,Basics,1,M1.2,Linked Lists,2,1.5,true",
                "M1,Basics,1,M1.1,Arrays,1,0.5,false",
                "M2,Trees,2,M2.1,Binary Trees,1,2,true",
            ]
        )
        ops = User.objects.create_user(username="ops_csv", password="pw", role=User.Role.ACADEMIC_OPS)
        result = ingest_syllabus(
            subject=base_world["dsa"],
            raw_content=csv_data,
            source_format="CSV",
            source_filename="dsa.csv",
            uploaded_by=ops,
            commit=True,
        )
        assert result.ok is True
        assert result.created_modules == 2
        assert result.created_sub_modules == 3
        assert result.batch.status == SyllabusImportBatch.Status.COMMITTED

        subs = list(
            SyllabusNode.objects.filter(subject=base_world["dsa"], node_type=SyllabusNode.NodeType.SUB_MODULE)
            .select_related("parent")
            .order_by("parent__sequence_order", "sequence_order")
        )
        assert [(s.code, s.slot_weight, s.is_co_primary_splittable) for s in subs] == [
            ("M1.1", Decimal("0.50"), False),
            ("M1.2", Decimal("1.50"), True),
            ("M2.1", Decimal("2.00"), True),
        ]
        assert AuditLog.objects.filter(action="SYLLABUS_IMPORTED", entity_id=str(base_world["dsa"].pk)).exists()

    def test_valid_json_ingestion_and_invalid_rollback(self, base_world):
        payload = {
            "modules": [
                {
                    "code": "M1",
                    "title": "Prompting",
                    "sequence_order": 1,
                    "sub_modules": [
                        {"code": "M1.1", "title": "Zero-shot", "sequence_order": 1, "slot_weight": "0.5"},
                        {"code": "M1.2", "title": "RAG", "sequence_order": 2, "slot_weight": 2},
                    ],
                }
            ]
        }
        dry = ingest_syllabus(
            subject=base_world["genai"],
            raw_content=json.dumps(payload),
            source_format="JSON",
            commit=False,
        )
        assert dry.ok is True
        assert dry.batch.status == SyllabusImportBatch.Status.VALIDATED
        assert not base_world["genai"].syllabus_nodes.exists()

        bad_payload = {
            "modules": [
                {
                    "code": "M1",
                    "title": "Broken",
                    "sequence_order": 1,
                    "sub_modules": [
                        {"code": "M1.1", "title": "Bad weight", "sequence_order": 1, "slot_weight": -1},
                        {"code": "M1.1", "title": "Zero weight", "sequence_order": 1, "slot_weight": 0},
                    ],
                }
            ]
        }
        bad = ingest_syllabus(
            subject=base_world["genai"],
            raw_content=json.dumps(bad_payload),
            source_format="JSON",
            commit=True,
        )
        assert bad.ok is False
        assert bad.batch.status == SyllabusImportBatch.Status.FAILED
        assert not base_world["genai"].syllabus_nodes.exists()

    def test_syllabus_import_view_enforces_rbac_and_logs_403(self, client, base_world):
        url = reverse("curriculum:syllabus-import")
        student = User.objects.create_user(username="stud1", password="pw", role=User.Role.STUDENT)
        ops = User.objects.create_user(username="ops2", password="pw", role=User.Role.ACADEMIC_OPS)

        # Unauthenticated redirects to login
        assert client.get(url).status_code == 302

        # Student gets 403 and writes ACCESS_DENIED audit log
        client.force_login(student)
        resp = client.get(url)
        assert resp.status_code == 403
        assert AuditLog.objects.filter(action="ACCESS_DENIED", actor=student).exists()

        # Academic Ops succeeds
        client.force_login(ops)
        assert client.get(url).status_code == 200
        csv_bytes = (
            "module_code,module_title,module_order,sub_module_code,sub_module_title,sub_module_order,slot_weight\n"
            "M1,Intro,1,M1.1,Overview,1,0.5\n"
        ).encode("utf-8")
        post_resp = client.post(
            url,
            {
                "subject": base_world["dsa"].pk,
                "source_format": "CSV",
                "syllabus_file": SimpleUploadedFile("dsa.csv", csv_bytes, content_type="text/csv"),
            },
        )
        assert post_resp.status_code == 200
        assert base_world["dsa"].syllabus_nodes.filter(node_type=SyllabusNode.NodeType.SUB_MODULE).count() == 1
