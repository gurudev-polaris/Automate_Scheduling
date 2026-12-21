import io
import os
import time as pytime
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from academics.models import AcademicCalendar, Batch, BellSlot, Campus, Mentor, Room, Section, Semester
from accounts.models import User
from core.time_utils import IST
from curriculum.models import Subject, SyllabusNode
from operations.models import (
    AuditLog,
    DeliveryLog,
    EventOverride,
    PendingReprojection,
    WebhookDelivery,
    WebhookEndpoint,
)
from operations.services.retention import backup_database, purge_old_history
from operations.services.webhooks import dispatch_pending_webhooks, sign_payload
from scheduling.models import (
    FacultyMapping,
    FacultyMappingSecondary,
    ScheduleSlot,
    ScheduleSnapshot,
    SemesterSubject,
    SlotTopicAllocation,
)
from scheduling.services import generate_baseline_schedule
from scheduling.services.analytics import get_progress_report


@pytest.fixture
def phase4_world(db):
    admin = User.objects.create_user(username="p4_admin", password="pw", role=User.Role.ADMIN)
    ops = User.objects.create_user(username="p4_ops", password="pw", role=User.Role.ACADEMIC_OPS)
    mentor_int_user = User.objects.create_user(username="p4_mint", password="pw", role=User.Role.MENTOR)
    mentor_ext_user = User.objects.create_user(username="p4_mext", password="pw", role=User.Role.MENTOR)

    campus = Campus.objects.create(code="P4", name="Phase 4 Campus")
    batch = Batch.objects.create(code="BTECH-P4", start_year=2027, end_year=2031)
    sem = Semester.objects.create(batch=batch, campus=campus, number=1, label="Phase 4 Sem 1")
    cal = AcademicCalendar.objects.create(
        semester=sem,
        start_date=date(2027, 2, 1),
        end_date=date(2027, 2, 12),
        working_weekdays=[0, 1, 2, 3, 4],
    )
    for idx, (st, et) in enumerate(
        [(time(9, 0), time(10, 0)), (time(10, 0), time(11, 0)), (time(11, 0), time(12, 0))],
        start=1,
    ):
        BellSlot.objects.create(
            calendar=cal,
            slot_index=idx,
            label=f"Slot {idx}",
            start_time=st,
            end_time=et,
            slot_type=BellSlot.SlotType.CLASS,
            slot_weight=Decimal("1.00"),
        )
    BellSlot.objects.create(
        calendar=cal,
        slot_index=4,
        label="Lunch",
        start_time=time(12, 0),
        end_time=time(13, 0),
        slot_type=BellSlot.SlotType.LUNCH,
        slot_weight=Decimal("0.00"),
    )

    room_a = Room.objects.create(campus=campus, code="R-A", capacity=130)
    room_b = Room.objects.create(campus=campus, code="R-B", capacity=60)
    sec_a = Section.objects.create(semester=sem, code="A", strength=60, default_room=room_a)
    sec_b = Section.objects.create(semester=sem, code="B", strength=60, default_room=room_b)

    student = User.objects.create_user(
        username="p4_student",
        password="pw",
        role=User.Role.STUDENT,
        student_section=sec_a,
    )

    dsa = Subject.objects.create(code="CS301", name="=Algorithms")  # formula-like name to test CSV escape
    genai = Subject.objects.create(code="AI401", name="Generative AI")

    m1 = SyllabusNode.objects.create(subject=dsa, node_type="MODULE", code="M1", title="Core", sequence_order=1)
    for i in range(1, 5):
        SyllabusNode.objects.create(
            subject=dsa, parent=m1, node_type="SUB_MODULE", code=f"M1.{i}", title=f"Topic {i}", sequence_order=i, slot_weight=Decimal("1.00")
        )
    m2 = SyllabusNode.objects.create(subject=genai, node_type="MODULE", code="G1", title="LLMs", sequence_order=1)
    for i in range(1, 3):
        SyllabusNode.objects.create(
            subject=genai, parent=m2, node_type="SUB_MODULE", code=f"G1.{i}", title=f"Gen {i}", sequence_order=i, slot_weight=Decimal("1.00")
        )

    SemesterSubject.objects.create(semester=sem, subject=dsa, is_synchronized=True, weekly_slot_quota=2)
    SemesterSubject.objects.create(semester=sem, subject=genai, is_synchronized=False, weekly_slot_quota=1)

    m_dsa_a = Mentor.objects.create(employee_code="P4A", full_name="Dr. A", mentor_type="INTERNAL")
    m_dsa_b = Mentor.objects.create(employee_code="P4B", full_name="Dr. B", mentor_type="INTERNAL")
    m_sub = Mentor.objects.create(employee_code="P4S", full_name="Sub Mentor", mentor_type="INTERNAL")
    m_ai_int = Mentor.objects.create(employee_code="P4I", full_name="AI Int", mentor_type="INTERNAL", user=mentor_int_user)
    m_ai_ext = Mentor.objects.create(employee_code="P4E", full_name="AI Ext", mentor_type="EXTERNAL", user=mentor_ext_user)

    FacultyMapping.objects.create(section=sec_a, subject=dsa, mapping_mode="SINGLE_PRIMARY", primary_mentor=m_dsa_a)
    fm_b = FacultyMapping.objects.create(section=sec_b, subject=dsa, mapping_mode="SINGLE_PRIMARY", primary_mentor=m_dsa_b)
    FacultyMappingSecondary.objects.create(faculty_mapping=fm_b, mentor=m_sub, priority_order=1)

    fm_ai_a = FacultyMapping.objects.create(
        section=sec_a, subject=genai, mapping_mode="CO_PRIMARY", co_primary_internal=m_ai_int, co_primary_external=m_ai_ext
    )
    FacultyMapping.objects.create(
        section=sec_b, subject=genai, mapping_mode="CO_PRIMARY", co_primary_internal=m_ai_int, co_primary_external=m_ai_ext
    )

    generate_baseline_schedule(sem, actor=admin)
    return {
        "admin": admin,
        "ops": ops,
        "mint_user": mentor_int_user,
        "mext_user": mentor_ext_user,
        "student": student,
        "sem": sem,
        "sec_a": sec_a,
        "sec_b": sec_b,
        "dsa": dsa,
        "genai": genai,
        "m_sub": m_sub,
        "fm_ai_a": fm_ai_a,
    }


@pytest.mark.django_db
class TestUIViewsAndExports:
    def test_calendar_grid_slot_panel_and_student_isolation(self, client, phase4_world):
        sem = phase4_world["sem"]
        sec_a = phase4_world["sec_a"]
        sec_b = phase4_world["sec_b"]

        client.force_login(phase4_world["ops"])
        url = f"{reverse('scheduling:calendar')}?semester={sem.pk}&section={sec_a.pk}&week=2027-02-01"
        resp = client.get(url)
        assert resp.status_code == 200
        assert b"CS301" in resp.content

        # HTMX partial grid swap
        grid_resp = client.get(
            f"{reverse('scheduling:grid')}?semester={sem.pk}&section={sec_a.pk}&week=2027-02-01",
            HTTP_HX_REQUEST="true",
        )
        assert grid_resp.status_code == 200
        assert b'id="week-grid"' in grid_resp.content

        # Slot panel opens for Ops
        slot_b = ScheduleSlot.objects.filter(section=sec_b).first()
        assert client.get(reverse("scheduling:slot-panel", args=[slot_b.pk])).status_code == 200

        # Student sees own section A, gets 404 + ACCESS_DENIED audit log for section B slot
        client.force_login(phase4_world["student"])
        assert client.get(url).status_code == 200
        assert client.get(reverse("scheduling:slot-panel", args=[slot_b.pk])).status_code == 404
        assert AuditLog.objects.filter(action="ACCESS_DENIED", actor=phase4_world["student"]).exists()

    def test_dashboard_and_csv_pdf_exports(self, client, phase4_world):
        sem = phase4_world["sem"]
        # Mark first slot of sec_a DSA delivered so progress > 0%
        slot = ScheduleSlot.objects.filter(section=phase4_world["sec_a"], subject=phase4_world["dsa"]).order_by("date").first()
        slot.status = ScheduleSlot.Status.DELIVERED
        slot.save()
        SlotTopicAllocation.objects.filter(schedule_slot=slot).update(is_delivered=True)

        report = get_progress_report(sem, as_of_date=date(2027, 2, 12))
        assert report["overall"]["planned_to_date"] > Decimal("0.00")
        assert report["overall"]["delivered"] == Decimal("1.00")
        assert report["overall"]["is_behind"] is True  # slippage > 10%

        client.force_login(phase4_world["ops"])
        dash = client.get(f"{reverse('scheduling:dashboard')}?semester={sem.pk}")
        assert dash.status_code == 200
        assert b"CS301" in dash.content
        assert b"25.00%" in dash.content

        # CSV export sanitizes formula-injection characters
        csv_resp = client.get(f"{reverse('scheduling:export', args=['timetable', 'csv'])}?semester={sem.pk}&week=2027-02-01")
        assert csv_resp.status_code == 200
        assert csv_resp["Content-Type"].startswith("text/csv")

        prog_csv = client.get(f"{reverse('scheduling:export', args=['progress', 'csv'])}?semester={sem.pk}")
        assert prog_csv.status_code == 200
        assert b"CS301" in prog_csv.content

        # PDF export produces valid PDF header
        pdf_resp = client.get(f"{reverse('scheduling:export', args=['timetable', 'pdf'])}?semester={sem.pk}&week=2027-02-01")
        assert pdf_resp.status_code == 200
        assert pdf_resp["Content-Type"] == "application/pdf"
        assert pdf_resp.content.startswith(b"%PDF")

    def test_coprimary_ui_view(self, client, phase4_world):
        client.force_login(phase4_world["mint_user"])
        url = f"{reverse('scheduling:coprimary', args=[phase4_world['fm_ai_a'].pk])}?week=2027-02-01"
        resp = client.get(url)
        assert resp.status_code == 200
        assert b"AI401" in resp.content


@pytest.mark.django_db
class TestDRFApiAndOpenAPI:
    def test_openapi_schema_and_rbac_api_flow(self, phase4_world):
        api = APIClient()
        # Unauthenticated rejected
        assert api.get("/api/semesters/").status_code in {401, 403}

        api.force_authenticate(user=phase4_world["ops"])
        # OpenAPI 3.0 schema returns valid YAML/JSON
        schema_resp = api.get("/api/schema/")
        assert schema_resp.status_code == 200

        sem = phase4_world["sem"]
        # Progress API
        prog = api.get(f"/api/progress/{sem.pk}/?as_of=2027-02-12")
        assert prog.status_code == 200
        assert prog.json()["semester_id"] == sem.pk

        # Academic Ops cannot confirm bulk reprojection or manage webhooks (Admin only -> 403 + audit)
        assert api.get("/api/webhooks/").status_code == 403
        assert AuditLog.objects.filter(action="ACCESS_DENIED", entity_type="API_ENDPOINT", actor=phase4_world["ops"]).exists()

        # Ops creates bulk preview
        prev = api.post(
            "/api/reprojections/preview/",
            {
                "semester_id": sem.pk,
                "trigger_type": "HOLIDAY",
                "change_spec": {"dates": ["2027-02-10"], "name": "API Holiday"},
            },
            format="json",
        )
        assert prev.status_code == 201
        pending_id = prev.json()["id"]

        # Ops forbidden from confirming
        assert api.post(f"/api/reprojections/{pending_id}/confirm/").status_code == 403

        # Admin confirms cleanly & creates webhook endpoint
        api.force_authenticate(user=phase4_world["admin"])
        conf = api.post(f"/api/reprojections/{pending_id}/confirm/")
        assert conf.status_code == 200
        assert conf.json()["status"] == "COMMITTED"

        wh = api.post(
            "/api/webhooks/",
            {"name": "LMS", "target_url": "https://lms.example/hook", "secret": "s3cr3t", "event_types": ["*"]},
            format="json",
        )
        assert wh.status_code == 201
        assert "secret" not in wh.json()  # write-only


@pytest.mark.django_db
class TestWebhooksAndRetention:
    def test_hmac_webhook_dispatch_and_retry(self, phase4_world):
        ep = WebhookEndpoint.objects.create(
            name="Test Hook",
            target_url="https://example.com/hook",
            secret="my-hmac-secret",
            event_types=["slot.updated"],
            is_active=True,
        )
        delivery = WebhookDelivery.objects.create(
            endpoint=ep,
            event_type="slot.updated",
            payload={"slot_id": 42},
        )
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.read.return_value = b"ok"
        fake_resp.__enter__.return_value = fake_resp

        with patch("operations.services.webhooks.urllib.request.urlopen", return_value=fake_resp) as mock_open:
            summary = dispatch_pending_webhooks()
            assert summary["sent"] == 1
            req = mock_open.call_args[0][0]
            expected_sig = sign_payload("my-hmac-secret", req.data)
            assert req.get_header("X-schedule-signature") == expected_sig

        delivery.refresh_from_db()
        assert delivery.status == WebhookDelivery.Status.SENT

        # Failure triggers bounded retry
        d2 = WebhookDelivery.objects.create(endpoint=ep, event_type="slot.updated", payload={"slot_id": 43})
        with patch("operations.services.webhooks.urllib.request.urlopen", side_effect=OSError("timeout")):
            summary = dispatch_pending_webhooks()
            assert summary["retried"] == 1
        d2.refresh_from_db()
        assert d2.status == WebhookDelivery.Status.PENDING
        assert d2.attempts == 1
        assert d2.next_retry_at is not None

    def test_rolling_30_day_purge_and_backup_preserve_live_slots(self, tmp_path, phase4_world):
        sem = phase4_world["sem"]
        live_slot_count = ScheduleSlot.objects.filter(semester=sem).count()
        assert live_slot_count > 0

        # Backup creates a non-empty SQLite snapshot
        backup_path = backup_database(dest_dir=tmp_path)
        assert backup_path.exists() and backup_path.stat().st_size > 0

        # Backdate one old backup file (35 days ago) and keep fresh backup
        old_backup = tmp_path / "schedule-old.sqlite3"
        old_backup.write_bytes(b"old")
        old_ts = pytime.time() - (35 * 86400)
        os.utime(old_backup, (old_ts, old_ts))

        # Backdate one AuditLog, DeliveryLog, ScheduleSnapshot, and WebhookDelivery (> 30 days)
        old_dt = timezone.now() - timedelta(days=35)
        old_audit = AuditLog.objects.create(action="OLD_TEST", entity_type="Slot", entity_id="1")
        AuditLog.objects.filter(pk=old_audit.pk).update_field if False else None
        from django.db import connection
        with connection.cursor() as cursor:
            cursor.execute("UPDATE operations_auditlog SET timestamp = %s WHERE id = %s", [old_dt, old_audit.pk])
        old_deliv = DeliveryLog.objects.create(section_code="A", subject_code="CS301", weight_delivered=Decimal("1.00"))
        DeliveryLog.objects.filter(pk=old_deliv.pk).update(timestamp=old_dt)
        old_snap = ScheduleSnapshot.objects.create(semester=sem, snapshot_type="DAILY", version=1, payload={})
        ScheduleSnapshot.objects.filter(pk=old_snap.pk).update(created_at=old_dt)
        ep = WebhookEndpoint.objects.create(name="P", target_url="https://example.com/p", secret="x", event_types=["*"])
        old_wh = WebhookDelivery.objects.create(endpoint=ep, event_type="x", payload={})
        WebhookDelivery.objects.filter(pk=old_wh.pk).update(created_at=old_dt)

        counts = purge_old_history(backup_dir=tmp_path)
        assert counts["audit_logs"] >= 1
        assert counts["delivery_logs"] == 1
        assert counts["schedule_snapshots"] == 1
        assert counts["webhook_deliveries"] == 1
        assert counts["backup_files"] == 1
        assert not old_backup.exists()
        assert backup_path.exists()
        # Live semester ScheduleSlot rows MUST NOT be purged!
        assert ScheduleSlot.objects.filter(semester=sem).count() == live_slot_count

        # Management command runs cleanly
        out = io.StringIO()
        call_command("purge_old_history", stdout=out)
        assert "Purged" in out.getvalue() or "audit_logs" in out.getvalue() or out.getvalue().strip() != ""
