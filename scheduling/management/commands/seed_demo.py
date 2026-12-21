from __future__ import annotations

from datetime import date, time, timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand

from academics.models import AcademicCalendar, Batch, BellSlot, Campus, Holiday, Mentor, Room, Section, Semester
from accounts.models import User
from core.time_utils import week_start_monday
from curriculum.models import Subject, SyllabusNode
from scheduling.models import (
    FacultyMapping,
    FacultyMappingSecondary,
    ScheduleSlot,
    SemesterSubject,
)
from scheduling.services import generate_baseline_schedule


def _seed_syllabus(subject: Subject, modules: list[tuple[str, str, list[tuple[str, str, str]]]]):
    if subject.syllabus_nodes.exists():
        return
    for m_order, (m_code, m_title, subs) in enumerate(modules, start=1):
        mod = SyllabusNode.objects.create(
            subject=subject,
            node_type=SyllabusNode.NodeType.MODULE,
            code=f"{subject.code}-{m_code}",
            title=m_title,
            sequence_order=m_order,
        )
        for s_order, (s_code, s_title, weight) in enumerate(subs, start=1):
            SyllabusNode.objects.create(
                subject=subject,
                parent=mod,
                node_type=SyllabusNode.NodeType.SUB_MODULE,
                code=f"{subject.code}-{s_code}",
                title=s_title,
                sequence_order=s_order,
                slot_weight=Decimal(weight),
            )


class Command(BaseCommand):
    help = "Seed an idempotent B.Tech demo dataset (users, calendar, syllabus, sections, baseline schedule)."

    def handle(self, *args, **options):
        campus, _ = Campus.objects.get_or_create(
            code="MAIN",
            defaults={"name": "Main Engineering Campus", "city": "Bengaluru"},
        )
        batch, _ = Batch.objects.get_or_create(
            code="BTECH-2026",
            defaults={"start_year": 2026, "end_year": 2030},
        )
        sem, _ = Semester.objects.get_or_create(
            batch=batch,
            campus=campus,
            number=3,
            defaults={"label": "Sem 3 (2026–27)", "is_active": True},
        )

        # Anchor calendar to the current week's Monday so the live UI opens right onto active classes.
        start_monday = week_start_monday(date(2026, 12, 21))
        end_friday = start_monday + timedelta(weeks=8, days=-3)
        cal, _ = AcademicCalendar.objects.get_or_create(
            semester=sem,
            defaults={
                "start_date": start_monday,
                "end_date": end_friday,
                "working_weekdays": [0, 1, 2, 3, 4],
            },
        )

        if not cal.bell_slots.exists():
            bell_defs = [
                (1, "Period 1", time(9, 0), time(10, 0), BellSlot.SlotType.CLASS, Decimal("1.00")),
                (2, "Period 2", time(10, 0), time(11, 0), BellSlot.SlotType.CLASS, Decimal("1.00")),
                (3, "Period 3", time(11, 0), time(12, 0), BellSlot.SlotType.CLASS, Decimal("1.00")),
                (4, "Lunch", time(12, 0), time(13, 0), BellSlot.SlotType.LUNCH, Decimal("0.00")),
                (5, "Period 4", time(13, 0), time(14, 0), BellSlot.SlotType.CLASS, Decimal("1.00")),
                (6, "Period 5", time(14, 0), time(15, 0), BellSlot.SlotType.CLASS, Decimal("1.00")),
                (7, "Period 6", time(15, 0), time(16, 0), BellSlot.SlotType.CLASS, Decimal("1.00")),
            ]
            for idx, label, st, et, stype, wt in bell_defs:
                BellSlot.objects.create(
                    calendar=cal,
                    slot_index=idx,
                    label=label,
                    start_time=st,
                    end_time=et,
                    slot_type=stype,
                    slot_weight=wt,
                )

        Holiday.objects.get_or_create(
            calendar=cal,
            date=date(2026, 12, 25),
            defaults={"name": "Christmas Day", "holiday_type": Holiday.HolidayType.GAZETTED},
        )
        Holiday.objects.get_or_create(
            calendar=cal,
            date=date(2027, 1, 1),
            defaults={"name": "New Year's Day", "holiday_type": Holiday.HolidayType.COLLEGE},
        )
        Holiday.objects.get_or_create(
            calendar=cal,
            date=date(2027, 1, 26),
            defaults={"name": "Republic Day", "holiday_type": Holiday.HolidayType.GAZETTED},
        )

        sections = []
        for code, room_code, cap in [("A", "LH-101", 130), ("B", "LH-102", 70), ("C", "LH-103", 70)]:
            room, _ = Room.objects.get_or_create(
                campus=campus, code=room_code, defaults={"capacity": cap, "room_type": Room.RoomType.CLASSROOM}
            )
            sec, _ = Section.objects.get_or_create(
                semester=sem, code=code, defaults={"strength": 60, "default_room": room}
            )
            sections.append(sec)

        # RBAC Demo Users
        def _ensure_user(username, password, role, email, **extra):
            user, created = User.objects.get_or_create(
                username=username,
                defaults={"email": email, "role": role, **extra},
            )
            if created:
                user.set_password(password)
                if role == User.Role.ADMIN:
                    user.is_staff = True
                    user.is_superuser = True
                user.save()
            return user

        admin_user = _ensure_user("admin", "admin123", User.Role.ADMIN, "admin@btech.edu")
        _ensure_user("ops", "ops123", User.Role.ACADEMIC_OPS, "ops@btech.edu")
        mentor_user = _ensure_user("mentor", "mentor123", User.Role.MENTOR, "ananya.rao@btech.edu")
        _ensure_user("student", "student123", User.Role.STUDENT, "student.a@btech.edu", student_section=sections[0])

        # Subjects + Syllabi (fractional 0.50 & multi-slot 2.00 weights)
        dsa, _ = Subject.objects.get_or_create(code="CS201", defaults={"name": "Data Structures & Algorithms"})
        genai, _ = Subject.objects.get_or_create(code="AI301", defaults={"name": "Generative AI"})
        os_subj, _ = Subject.objects.get_or_create(code="CS202", defaults={"name": "Operating Systems"})
        dbms, _ = Subject.objects.get_or_create(code="CS203", defaults={"name": "Database Management Systems"})
        dm, _ = Subject.objects.get_or_create(code="MA201", defaults={"name": "Discrete Mathematics"})

        _seed_syllabus(dsa, [
            ("M1", "Linear Structures", [("1.1", "Complexity Analysis", "0.50"), ("1.2", "Dynamic Arrays", "0.50"), ("1.3", "Linked Lists", "2.00"), ("1.4", "Stacks & Queues", "1.50")]),
            ("M2", "Trees & Graphs", [("2.1", "Binary Trees", "2.00"), ("2.2", "Heaps & Priority Queues", "1.00"), ("2.3", "Graph Traversals", "2.00"), ("2.4", "Shortest Paths", "2.00")]),
        ])
        _seed_syllabus(genai, [
            ("M1", "Transformer Foundations", [("1.1", "Embeddings & Vectors", "1.00"), ("1.2", "Self-Attention", "2.00"), ("1.3", "Tokenization", "0.50")]),
            ("M2", "Applied LLM Systems", [("2.1", "Prompt Engineering", "1.00"), ("2.2", "RAG Pipelines", "2.00"), ("2.3", "Evaluation & Safety", "1.50")]),
        ])
        _seed_syllabus(os_subj, [
            ("M1", "Processes & Threads", [("1.1", "OS Architecture", "1.00"), ("1.2", "CPU Scheduling", "2.00"), ("1.3", "Synchronization", "2.00")]),
            ("M2", "Memory Management", [("2.1", "Paging & Segmentation", "2.00"), ("2.2", "Virtual Memory", "1.50")]),
        ])
        _seed_syllabus(dbms, [
            ("M1", "Relational Model", [("1.1", "ER Modeling", "1.00"), ("1.2", "SQL Queries", "2.00"), ("1.3", "Normalization", "1.50")]),
            ("M2", "Transactions", [("2.1", "ACID & Locking", "2.00"), ("2.2", "Indexing (B+ Trees)", "1.50")]),
        ])
        _seed_syllabus(dm, [
            ("M1", "Logic & Proofs", [("1.1", "Propositional Logic", "1.00"), ("1.2", "Predicate Logic", "1.50"), ("1.3", "Induction", "1.00")]),
            ("M2", "Combinatorics", [("2.1", "Recurrence Relations", "2.00"), ("2.2", "Graph Theory Basics", "1.50")]),
        ])

        for subj, is_sync, quota in [
            (dsa, True, 3),
            (genai, False, 2),
            (os_subj, False, 3),
            (dbms, False, 2),
            (dm, False, 2),
        ]:
            SemesterSubject.objects.get_or_create(
                semester=sem,
                subject=subj,
                defaults={"is_synchronized": is_sync, "weekly_slot_quota": quota},
            )

        # Mentors
        def _mentor(code, name, mtype="INTERNAL", user=None, max_daily=5):
            obj, _ = Mentor.objects.get_or_create(
                employee_code=code,
                defaults={"full_name": name, "mentor_type": mtype, "user": user, "max_daily_slots": max_daily},
            )
            return obj

        m_dsa = [
            _mentor("INT-DSA-A", "Dr. Vikram Nair"),
            _mentor("INT-DSA-B", "Prof. Kavya Iyer"),
            _mentor("INT-DSA-C", "Dr. Rohan Kulkarni"),
        ]
        m_sub = _mentor("INT-SUB-1", "Prof. Sneha Menon")
        m_ai_int = _mentor("INT-AI-1", "Dr. Ananya Rao", "INTERNAL", user=mentor_user)
        m_ai_ext = _mentor("EXT-AI-1", "Meera Krishnan (Industry)", "EXTERNAL")
        m_os = _mentor("INT-OS-1", "Prof. Arjun Shetty")
        m_dbms = _mentor("INT-DB-1", "Dr. Priya Deshmukh")
        m_dm = _mentor("INT-DM-1", "Prof. Sanjay Gupta")

        for idx, sec in enumerate(sections):
            fm_dsa, _ = FacultyMapping.objects.get_or_create(
                section=sec,
                subject=dsa,
                defaults={"mapping_mode": "SINGLE_PRIMARY", "primary_mentor": m_dsa[idx]},
            )
            FacultyMappingSecondary.objects.get_or_create(
                faculty_mapping=fm_dsa, mentor=m_sub, defaults={"priority_order": 1}
            )
            FacultyMapping.objects.get_or_create(
                section=sec,
                subject=genai,
                defaults={
                    "mapping_mode": "CO_PRIMARY",
                    "co_primary_internal": m_ai_int,
                    "co_primary_external": m_ai_ext,
                },
            )
            FacultyMapping.objects.get_or_create(
                section=sec,
                subject=os_subj,
                defaults={"mapping_mode": "SINGLE_PRIMARY", "primary_mentor": m_os},
            )
            FacultyMapping.objects.get_or_create(
                section=sec,
                subject=dbms,
                defaults={"mapping_mode": "SINGLE_PRIMARY", "primary_mentor": m_dbms},
            )
            FacultyMapping.objects.get_or_create(
                section=sec,
                subject=dm,
                defaults={"mapping_mode": "SINGLE_PRIMARY", "primary_mentor": m_dm},
            )

        if not ScheduleSlot.objects.filter(semester=sem).exists():
            res = generate_baseline_schedule(sem, actor=admin_user)
            self.stdout.write(
                self.style.SUCCESS(
                    f"Generated baseline schedule: {res.created_slots} slots, "
                    f"{res.created_allocations} topic allocations in {res.duration_ms:.1f} ms."
                )
            )
        else:
            self.stdout.write(self.style.WARNING("Demo schedule already exists; skipping baseline generation."))

        self.stdout.write(self.style.SUCCESS("Demo accounts ready:"))
        self.stdout.write("  admin   / admin123   (Admin)")
        self.stdout.write("  ops     / ops123     (Academic Ops)")
        self.stdout.write("  mentor  / mentor123  (Mentor - AI301 Internal Co-Primary)")
        self.stdout.write("  student / student123 (Student - Section A)")
