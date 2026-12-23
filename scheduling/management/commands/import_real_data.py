from __future__ import annotations

import csv
import json
from collections import defaultdict
from datetime import date, time
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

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
from curriculum.models import Subject, SyllabusImportBatch, SyllabusNode
from curriculum.services.ingestion import ingest_syllabus
from operations.models import (
    CoPrimaryWeeklyPlan,
    DeliveryLog,
    EventOverride,
    MentorLeave,
    PendingReprojection,
)
from scheduling.models import (
    FacultyMapping,
    FacultyMappingPrimary,
    FacultyMappingSecondary,
    ScheduleSlot,
    ScheduleSnapshot,
    SemesterSubject,
    SlotTopicAllocation,
)
from scheduling.services import generate_baseline_schedule


def _parse_bool(val: str) -> bool:
    return (val or "").strip().lower() in {"1", "true", "yes", "y"}


def _parse_time(val: str) -> time:
    hh, mm = val.strip().split(":")[:2]
    return time(int(hh), int(mm))


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return [
            {k.strip(): (v or "").strip() for k, v in row.items() if k is not None}
            for row in csv.DictReader(fh)
            if any((v or "").strip() for v in row.values())
        ]


class Command(BaseCommand):
    help = "Import real_data/ CSVs into SQLite and generate baseline schedules for all semesters."

    def add_arguments(self, parser):
        parser.add_argument(
            "--data-dir",
            default=str(Path(settings.BASE_DIR) / "real_data"),
            help="Directory containing the real_data CSV files.",
        )
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Wipe existing academic/curriculum/scheduling data before importing (keeps user accounts).",
        )
        parser.add_argument(
            "--skip-baseline",
            action="store_true",
            help="Import master data & syllabi without running baseline schedule generation.",
        )

    def _reset_domain_data(self):
        self.stdout.write("Clearing existing domain data (preserving user logins)...")
        User.objects.update(student_section=None)
        Mentor.objects.update(user=None)
        with transaction.atomic():
            DeliveryLog.objects.all().delete()
            SlotTopicAllocation.objects.all().delete()
            ScheduleSnapshot.objects.all().delete()
            ScheduleSlot.objects.filter(merged_into_slot__isnull=False).delete()
            ScheduleSlot.objects.all().delete()
            CoPrimaryWeeklyPlan.objects.all().delete()
            MentorLeave.objects.all().delete()
            EventOverride.objects.all().delete()
            PendingReprojection.objects.all().delete()
            FacultyMappingSecondary.objects.all().delete()
            FacultyMapping.objects.all().delete()
            SemesterSubject.objects.all().delete()
            SyllabusNode.objects.all().delete()
            SyllabusImportBatch.objects.all().delete()
            Subject.objects.all().delete()
            Section.objects.all().delete()
            Holiday.objects.all().delete()
            BellSlot.objects.all().delete()
            AcademicCalendar.objects.all().delete()
            Semester.objects.all().delete()
            Room.objects.all().delete()
            Mentor.objects.all().delete()
            Batch.objects.all().delete()
            Campus.objects.all().delete()

    def handle(self, *args, **options):
        data_dir = Path(options["data_dir"])
        if not data_dir.exists():
            raise FileNotFoundError(f"Data directory not found: {data_dir}")

        if options["reset"]:
            self._reset_domain_data()

        # Ensure standard RBAC accounts exist
        def _ensure_user(username, password, role, email):
            user, created = User.objects.get_or_create(
                username=username,
                defaults={"email": email, "role": role},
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
        mentor_user = _ensure_user("mentor", "mentor123", User.Role.MENTOR, "chennaveer@btech.edu")
        student_user = _ensure_user("student", "student123", User.Role.STUDENT, "student@btech.edu")

        # 1. Single campus default
        campus, _ = Campus.objects.get_or_create(
            code="MAIN",
            defaults={"name": "Main Campus", "city": "Bengaluru"},
        )

        # 2. Batches
        batches: dict[str, Batch] = {}
        for row in _read_csv(data_dir / "batches.csv"):
            batch, _ = Batch.objects.update_or_create(
                code=row["code"],
                defaults={
                    "start_year": int(row["start_year"]),
                    "end_year": int(row["end_year"]),
                },
            )
            batches[batch.code] = batch

        # 3. Semesters
        semesters: dict[str, Semester] = {}
        for row in _read_csv(data_dir / "semesters.csv"):
            sem, _ = Semester.objects.update_or_create(
                batch=batches[row["batch_code"]],
                campus=campus,
                number=int(row["number"]),
                defaults={"label": row["label"], "is_active": True},
            )
            semesters[sem.label] = sem

        # 4. Academic calendars
        calendars: dict[str, AcademicCalendar] = {}
        for row in _read_csv(data_dir / "academic_calendar.csv"):
            sem = semesters[row["semester_label"]]
            weekdays = json.loads(row["working_weekdays"])
            cal, _ = AcademicCalendar.objects.update_or_create(
                semester=sem,
                defaults={
                    "start_date": date.fromisoformat(row["start_date"]),
                    "end_date": date.fromisoformat(row["end_date"]),
                    "working_weekdays": weekdays,
                },
            )
            calendars[sem.label] = cal

        # 5. Bell slots
        for row in _read_csv(data_dir / "bell_slots.csv"):
            cal = calendars[row["semester_label"]]
            BellSlot.objects.update_or_create(
                calendar=cal,
                slot_index=int(row["slot_index"]),
                defaults={
                    "label": row["label"],
                    "start_time": _parse_time(row["start_time"]),
                    "end_time": _parse_time(row["end_time"]),
                    "slot_type": row["slot_type"],
                    "slot_weight": Decimal(row["slot_weight"]),
                },
            )

        # 6. Holidays
        for row in _read_csv(data_dir / "holidays.csv"):
            cal = calendars[row["semester_label"]]
            Holiday.objects.update_or_create(
                calendar=cal,
                date=date.fromisoformat(row["date"]),
                defaults={
                    "name": row["name"],
                    "holiday_type": row["holiday_type"],
                },
            )

        # 7. Rooms
        rooms: dict[str, Room] = {}
        for row in _read_csv(data_dir / "rooms.csv"):
            is_lab = _parse_bool(row.get("is_lab", ""))
            code = row["code"]
            if code.upper() == "RC":
                rtype = Room.RoomType.AUDITORIUM
            elif is_lab:
                rtype = Room.RoomType.LAB
            else:
                rtype = Room.RoomType.CLASSROOM
            room, _ = Room.objects.update_or_create(
                campus=campus,
                code=code,
                defaults={
                    "capacity": int(row["capacity"]),
                    "room_type": rtype,
                    "is_active": _parse_bool(row.get("is_active", "true")),
                },
            )
            rooms[room.code] = room

        # 8. Sections (MAIN vs OJT)
        sections: dict[tuple[str, str], Section] = {}
        for row in _read_csv(data_dir / "sections.csv"):
            sem = semesters[row["semester_label"]]
            room = rooms.get(row.get("default_room_code", ""))
            sec_type = (row.get("section_type") or Section.SectionType.MAIN).upper()
            sec, _ = Section.objects.update_or_create(
                semester=sem,
                code=row["code"],
                defaults={
                    "section_type": sec_type,
                    "strength": int(row["strength"]),
                    "default_room": room,
                    "is_active": True,
                },
            )
            sections[(sem.label, sec.code)] = sec

        # 9. Mentors
        mentors: dict[str, Mentor] = {}
        for row in _read_csv(data_dir / "mentors.csv"):
            m, _ = Mentor.objects.update_or_create(
                employee_code=row["employee_code"],
                defaults={
                    "full_name": row["full_name"],
                    "email": row.get("email", ""),
                    "mentor_type": row["mentor_type"],
                    "max_daily_slots": int(row.get("max_daily_slots") or 4),
                    "is_active": True,
                },
            )
            mentors[m.employee_code] = m

        # Link demo login accounts to real records so every RBAC tab works out of the box
        if "M-CHENNAVEER" in mentors:
            mentors["M-CHENNAVEER"].user = mentor_user
            mentors["M-CHENNAVEER"].save(update_fields=["user"])
        if ("SEM 3", "A") in sections:
            student_user.student_section = sections[("SEM 3", "A")]
            student_user.save(update_fields=["student_section"])

        # 10. Subjects
        subjects: dict[str, Subject] = {}
        for row in _read_csv(data_dir / "subjects.csv"):
            subj, _ = Subject.objects.update_or_create(
                code=row["code"],
                defaults={
                    "name": row["name"],
                    "syllabus_version": row.get("syllabus_version", "v2026"),
                    "default_slot_weight": Decimal(row.get("default_slot_weight") or "1.00"),
                    "requires_lab": _parse_bool(row.get("requires_lab", "")),
                },
            )
            subjects[subj.code] = subj

        # 11. Syllabi (via production ingestion service)
        syllabi_dir = data_dir / "syllabi"
        for code, subj in sorted(subjects.items()):
            csv_path = syllabi_dir / f"{code}.csv"
            if not csv_path.exists():
                self.stdout.write(self.style.WARNING(f"Missing syllabus file for {code}: {csv_path}"))
                continue
            res = ingest_syllabus(
                subject=subj,
                raw_content=csv_path.read_text(encoding="utf-8"),
                source_format=SyllabusImportBatch.SourceFormat.CSV,
                uploaded_by=admin_user,
                replace_existing=True,
                source_filename=csv_path.name,
            )
            if not res.ok:
                raise ValueError(f"Syllabus import failed for {code}: {res.errors}")
            self.stdout.write(
                f"  Syllabus {code:6s}: {res.created_modules:2d} modules, {res.created_sub_modules:2d} sub-modules"
            )

        # 12. SemesterSubject offerings
        sem_subjects: dict[tuple[str, str], SemesterSubject] = {}
        for row in _read_csv(data_dir / "semester_subjects.csv"):
            sem = semesters[row["semester_label"]]
            subj = subjects[row["subject_code"]]
            ss, _ = SemesterSubject.objects.update_or_create(
                semester=sem,
                subject=subj,
                defaults={
                    "is_synchronized": _parse_bool(row["is_synchronized"]),
                    "sync_group_key": row.get("sync_group_key", ""),
                    "weekly_slot_quota": int(row["weekly_slot_quota"]),
                    "preferred_block_size": Decimal(row.get("preferred_block_size") or "1.00"),
                },
            )
            sem_subjects[(sem.label, subj.code)] = ss

        # 13. Faculty mappings
        for row in _read_csv(data_dir / "faculty_mappings.csv"):
            sec = sections[(row["semester_label"], row["section_code"])]
            subj = subjects[row["subject_code"]]
            mode = row["mapping_mode"]

            # Support optional comma-separated primary_mentor_codes for unlimited primary mentors
            prim_list: list = []
            prim_raw = (row.get("primary_mentor_codes") or "").strip()
            if prim_raw:
                for mcode in (x.strip() for x in prim_raw.split(",") if x.strip()):
                    m_obj = mentors[mcode]
                    if m_obj not in prim_list:
                        prim_list.append(m_obj)

            legacy_primary = mentors[row["primary_mentor_code"]] if row.get("primary_mentor_code") else None
            legacy_int = mentors[row["co_primary_internal_code"]] if row.get("co_primary_internal_code") else None
            legacy_ext = mentors[row["co_primary_external_code"]] if row.get("co_primary_external_code") else None

            if mode == FacultyMapping.MappingMode.SINGLE_PRIMARY:
                if legacy_primary is None and prim_list:
                    legacy_primary = prim_list[0]
            elif mode == FacultyMapping.MappingMode.CO_PRIMARY:
                if legacy_int is None:
                    legacy_int = next((m for m in prim_list if m.mentor_type == Mentor.MentorType.INTERNAL), None)
                if legacy_ext is None:
                    legacy_ext = next((m for m in prim_list if m.mentor_type == Mentor.MentorType.EXTERNAL), None)

            defaults = {
                "mapping_mode": mode,
                "allow_secondary": _parse_bool(row.get("allow_secondary", "true")),
                "primary_mentor": legacy_primary,
                "co_primary_internal": legacy_int,
                "co_primary_external": legacy_ext,
            }
            fm, _ = FacultyMapping.objects.update_or_create(section=sec, subject=subj, defaults=defaults)

            # Sync all primary mentors into FacultyMappingPrimary (legacy first, then extras)
            all_primaries: list = []
            for m_obj in (legacy_primary, legacy_int, legacy_ext, *prim_list):
                if m_obj is not None and m_obj not in all_primaries:
                    all_primaries.append(m_obj)
            fm.primary_links.all().delete()
            if all_primaries:
                FacultyMappingPrimary.objects.bulk_create(
                    [
                        FacultyMappingPrimary(faculty_mapping=fm, mentor=m_obj, priority_order=idx)
                        for idx, m_obj in enumerate(all_primaries, start=1)
                    ]
                )

            fm.secondary_links.all().delete()
            sec_raw = (row.get("secondary_mentor_codes") or "").strip()
            if sec_raw:
                for priority, mcode in enumerate(x.strip() for x in sec_raw.split(",") if x.strip()):
                    FacultyMappingSecondary.objects.create(
                        faculty_mapping=fm,
                        mentor=mentors[mcode],
                        priority_order=priority + 1,
                    )

        # Auto-relax is_synchronized if the same mentor teaches parallel sections of that subject
        for (sem_label, subj_code), ss in sem_subjects.items():
            if not ss.is_synchronized:
                continue
            fms = list(
                FacultyMapping.objects.filter(
                    section__semester=ss.semester,
                    subject=ss.subject,
                ).select_related("primary_mentor", "section")
            )
            seen_mentors = defaultdict(list)
            for fm in fms:
                if fm.primary_mentor_id:
                    seen_mentors[fm.primary_mentor_id].append(fm.section.code)
            clashes = {m_id: secs for m_id, secs in seen_mentors.items() if len(secs) > 1}
            if clashes:
                ss.is_synchronized = False
                ss.sync_group_key = ""
                ss.save(update_fields=["is_synchronized", "sync_group_key"])
                self.stdout.write(
                    self.style.WARNING(
                        f"  Note: relaxed is_synchronized for {sem_label} / {subj_code} "
                        f"(shared primary mentor across sections: {list(clashes.values())})."
                    )
                )

        # 14. Generate baseline schedules for all semesters (MAIN) + fixed Mon-Fri OJT slots (16:00-18:00, A1-A5)
        if not options["skip_baseline"]:
            for label, sem in semesters.items():
                res = generate_baseline_schedule(sem, actor=admin_user)
                self.stdout.write(
                    self.style.SUCCESS(
                        f"  Baseline {label:18s}: {res.created_slots:4d} slots, "
                        f"{res.created_allocations:4d} topic allocations in {res.duration_ms:.1f} ms"
                    )
                )

            ojt_weekday_tracks = {
                0: "OJT-DSA",
                1: "OJT-SD",
                2: "OJT-CF",
                3: "OJT-PROJ",
                4: "OJT-COMM",
            }
            for label, sem in semesters.items():
                ojt_secs = list(
                    Section.objects.filter(semester=sem, section_type=Section.SectionType.OJT, is_active=True)
                    .select_related("default_room")
                    .order_by("code")
                )
                if not ojt_secs:
                    continue
                cal = sem.calendar
                ojt_bell = BellSlot.objects.filter(calendar=cal, label__icontains="OJT").first()
                if ojt_bell is None:
                    continue
                holidays = set(Holiday.objects.filter(calendar=cal).values_list("date", flat=True))
                working = set(cal.working_weekdays or [0, 1, 2, 3, 4])
                fms = {
                    (fm.section_id, fm.subject.code): fm
                    for fm in FacultyMapping.objects.filter(
                        section__in=ojt_secs,
                        subject__code__in=ojt_weekday_tracks.values(),
                    ).select_related("subject", "primary_mentor")
                }
                to_create = []
                cur = cal.start_date
                from datetime import timedelta
                while cur <= cal.end_date:
                    if cur.weekday() in working and cur not in holidays:
                        track_code = ojt_weekday_tracks.get(cur.weekday())
                        for sec in ojt_secs:
                            fm = fms.get((sec.pk, track_code))
                            if fm is None:
                                continue
                            to_create.append(
                                ScheduleSlot(
                                    date=cur,
                                    bell_slot=ojt_bell,
                                    slot_index=ojt_bell.slot_index,
                                    start_time=ojt_bell.start_time,
                                    end_time=ojt_bell.end_time,
                                    start_minute=ojt_bell.start_minute,
                                    end_minute=ojt_bell.end_minute,
                                    duration_weight=ojt_bell.slot_weight,
                                    semester=sem,
                                    section=sec,
                                    subject=fm.subject,
                                    faculty_mapping=fm,
                                    assigned_mentor=fm.primary_mentor,
                                    mentor_assignment_role=ScheduleSlot.AssignmentRole.PRIMARY,
                                    room=sec.default_room,
                                    status=ScheduleSlot.Status.PLANNED,
                                    notes=f"OJT — {fm.subject.name}",
                                )
                            )
                    cur += timedelta(days=1)
                if to_create:
                    ScheduleSlot.objects.bulk_create(to_create, batch_size=500)
                self.stdout.write(
                    self.style.SUCCESS(
                        f"  OJT      {label:18s}: {len(to_create):4d} slots ({len(ojt_secs)} sections A1–A5, 16:00–18:00)"
                    )
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"Done! Live DB now has {Semester.objects.count()} semesters, "
                f"{Section.objects.count()} sections, {Subject.objects.count()} subjects, "
                f"{Mentor.objects.count()} mentors, {ScheduleSlot.objects.count()} schedule slots."
            )
        )
