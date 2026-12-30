from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from academics.models import AcademicCalendar, BellSlot, Batch, Holiday, Mentor, Room, Section, Semester
from accounts.models import User
from accounts.permissions import RoleRequiredMixin
from curriculum.models import Subject, SyllabusNode
from scheduling.models import FacultyMapping, SemesterSubject
from scheduling.services import BaselineGenerationError, generate_baseline_schedule

from .setup_forms import (
    AcademicCalendarForm,
    BatchForm,
    BellSlotForm,
    FacultyMappingForm,
    HolidayForm,
    MentorForm,
    RoomForm,
    SectionForm,
    SemesterForm,
    SemesterSubjectForm,
    SubjectForm,
    SyllabusNodeForm,
)

OPS_ROLES = (User.Role.ADMIN, User.Role.ACADEMIC_OPS)

WEEKDAY_LABELS = {0: "Mon", 1: "Tue", 2: "Wed", 3: "Thu", 4: "Fri", 5: "Sat", 6: "Sun"}


@dataclass(frozen=True)
class SetupTab:
    key: str
    step: int
    label: str
    csv_name: str
    description: str
    model: Any
    form_class: Any
    columns: tuple[str, ...]

    def get_queryset(self):
        qs = self.model.objects.all()
        if self.key == "semesters":
            return qs.select_related("batch", "campus")
        if self.key == "calendars":
            return qs.select_related("semester", "semester__batch")
        if self.key == "bell_slots":
            return qs.select_related("calendar", "calendar__semester").order_by(
                "calendar__semester__label", "start_minute", "slot_index"
            )
        if self.key == "holidays":
            return qs.select_related("calendar", "calendar__semester").order_by(
                "date", "calendar__semester__label"
            )
        if self.key == "sections":
            return qs.select_related("semester", "default_room").order_by(
                "semester__label", "section_type", "code"
            )
        if self.key == "semester_subjects":
            return qs.select_related("semester", "subject").order_by(
                "semester__label", "subject__code"
            )
        if self.key == "faculty_mappings":
            return qs.select_related(
                "section",
                "section__semester",
                "subject",
                "primary_mentor",
                "co_primary_internal",
                "co_primary_external",
            ).prefetch_related("primary_links__mentor", "secondary_links__mentor")
        if self.key == "syllabi":
            return qs.select_related("subject", "parent").order_by(
                "subject__code", "node_type", "sequence_order"
            )
        return qs

    def row_cells(self, obj) -> list[str]:
        if self.key == "batches":
            return [obj.code, str(obj.start_year), str(obj.end_year)]
        if self.key == "semesters":
            return [obj.batch.code, str(obj.number), obj.label, "Active" if obj.is_active else "Inactive"]
        if self.key == "calendars":
            days = ", ".join(WEEKDAY_LABELS.get(d, str(d)) for d in (obj.working_weekdays or []))
            return [obj.semester.label, str(obj.start_date), str(obj.end_date), days]
        if self.key == "bell_slots":
            return [
                obj.calendar.semester.label,
                f"#{obj.slot_index}",
                obj.label,
                f"{obj.start_time:%H:%M} – {obj.end_time:%H:%M}",
                obj.slot_type,
                f"{obj.slot_weight}",
            ]
        if self.key == "holidays":
            return [obj.calendar.semester.label, str(obj.date), obj.name, obj.holiday_type]
        if self.key == "rooms":
            return [obj.code, str(obj.capacity), obj.room_type, "Active" if obj.is_active else "Inactive"]
        if self.key == "sections":
            return [
                obj.semester.label,
                obj.code,
                obj.section_type,
                str(obj.strength),
                obj.default_room.code if obj.default_room_id else "—",
            ]
        if self.key == "mentors":
            return [
                obj.employee_code,
                obj.full_name,
                obj.email or "—",
                obj.mentor_type,
                str(obj.max_daily_slots),
            ]
        if self.key == "subjects":
            return [
                obj.code,
                obj.name,
                obj.syllabus_version,
                f"{obj.default_slot_weight}",
                "Yes" if obj.requires_lab else "No",
            ]
        if self.key == "semester_subjects":
            return [
                obj.semester.label,
                obj.subject.code,
                f"{obj.weekly_slot_quota}/wk",
                f"{obj.preferred_block_size}",
                f"Yes ({obj.sync_group_key})" if obj.is_synchronized else "No",
            ]
        if self.key == "faculty_mappings":
            p_names: list[str] = []
            for pl in obj.primary_links.all():
                tag = f"{pl.mentor.full_name} ({pl.mentor.mentor_type[:3]})"
                if tag not in p_names:
                    p_names.append(tag)
            for fallback in (obj.primary_mentor, obj.co_primary_internal, obj.co_primary_external):
                if fallback is not None:
                    tag = f"{fallback.full_name} ({fallback.mentor_type[:3]})"
                    if tag not in p_names:
                        p_names.append(tag)
            primary = ", ".join(p_names) or "—"
            secs = ", ".join(link.mentor.full_name for link in obj.secondary_links.all()) or "—"
            return [
                obj.section.semester.label,
                f"{obj.section.code} ({obj.section.section_type})",
                obj.subject.code,
                obj.mapping_mode,
                primary,
                secs if obj.allow_secondary else "Disabled (Primary-only)",
            ]
        if self.key == "syllabi":
            return [
                obj.subject.code,
                obj.node_type,
                obj.parent.code if obj.parent_id else "—",
                obj.code,
                obj.title,
                f"#{obj.sequence_order}",
                f"{obj.slot_weight}" if obj.slot_weight is not None else "—",
            ]
        return [str(obj)]


SETUP_TABS: list[SetupTab] = [
    SetupTab(
        key="batches",
        step=1,
        label="Batches",
        csv_name="batches.csv",
        description="Student cohorts/batches. For branches inside a batch, use codes like BTECH-2026-AIML.",
        model=Batch,
        form_class=BatchForm,
        columns=("Code", "Start Year", "End Year"),
    ),
    SetupTab(
        key="semesters",
        step=2,
        label="Semesters",
        csv_name="semesters.csv",
        description="Active semesters linked to each batch. Each unique label becomes a schedule scope.",
        model=Semester,
        form_class=SemesterForm,
        columns=("Batch", "Number", "Label", "Status"),
    ),
    SetupTab(
        key="calendars",
        step=3,
        label="Calendars",
        csv_name="academic_calendar.csv",
        description="Start/end dates and working weekdays for each semester.",
        model=AcademicCalendar,
        form_class=AcademicCalendarForm,
        columns=("Semester", "Start Date", "End Date", "Working Days"),
    ),
    SetupTab(
        key="bell_slots",
        step=4,
        label="Bell Slots",
        csv_name="bell_slots.csv",
        description="Daily periods, breaks, lunch, and OJT (16:00–18:00) windows in IST.",
        model=BellSlot,
        form_class=BellSlotForm,
        columns=("Semester", "Idx", "Label", "Time (IST)", "Type", "Weight"),
    ),
    SetupTab(
        key="holidays",
        step=5,
        label="Holidays",
        csv_name="holidays.csv",
        description="Gazetted holidays, college closures, and exam days excluded from scheduling.",
        model=Holiday,
        form_class=HolidayForm,
        columns=("Semester", "Date", "Name", "Type"),
    ),
    SetupTab(
        key="rooms",
        step=6,
        label="Rooms",
        csv_name="rooms.csv",
        description="Physical classrooms, labs, OJT pods, and auditoriums.",
        model=Room,
        form_class=RoomForm,
        columns=("Code", "Capacity", "Type", "Status"),
    ),
    SetupTab(
        key="sections",
        step=7,
        label="Sections",
        csv_name="sections.csv",
        description="MAIN sections (e.g. A, B) and OJT pods (e.g. A1–A5) per semester.",
        model=Section,
        form_class=SectionForm,
        columns=("Semester", "Code", "Type", "Strength", "Default Room"),
    ),
    SetupTab(
        key="mentors",
        step=8,
        label="Mentors",
        csv_name="mentors.csv",
        description="Internal and external faculty with daily teaching load caps.",
        model=Mentor,
        form_class=MentorForm,
        columns=("Code", "Full Name", "Email", "Type", "Max/Day"),
    ),
    SetupTab(
        key="subjects",
        step=9,
        label="Subjects",
        csv_name="subjects.csv",
        description="Global catalog of subjects across all batches and branches.",
        model=Subject,
        form_class=SubjectForm,
        columns=("Code", "Name", "Version", "Default Weight", "Lab?"),
    ),
    SetupTab(
        key="semester_subjects",
        step=10,
        label="Semester Subjects",
        csv_name="semester_subjects.csv",
        description="Assign subjects and weekly slot quotas to each semester (or branch).",
        model=SemesterSubject,
        form_class=SemesterSubjectForm,
        columns=("Semester", "Subject", "Quota", "Block Size", "Sync"),
    ),
    SetupTab(
        key="faculty_mappings",
        step=11,
        label="Faculty Mappings",
        csv_name="faculty_mappings.csv",
        description="Link every (Section, Subject) pair to its primary/co-primary and secondary mentors.",
        model=FacultyMapping,
        form_class=FacultyMappingForm,
        columns=("Semester", "Section", "Subject", "Mode", "Primary / Co-Primary", "Secondaries"),
    ),
    SetupTab(
        key="syllabi",
        step=12,
        label="Syllabi",
        csv_name="syllabi/*.csv",
        description="Modules and sub-modules packed into scheduled slots. You can also bulk-upload CSVs.",
        model=SyllabusNode,
        form_class=SyllabusNodeForm,
        columns=("Subject", "Type", "Parent", "Code", "Title", "Order", "Weight"),
    ),
]

TAB_BY_KEY = {t.key: t for t in SETUP_TABS}


def _render_setup(request, tab: SetupTab, form=None, editing_obj=None, status=200):
    nav_items = [
        {"tab": t, "count": t.model.objects.count()}
        for t in SETUP_TABS
    ]
    rows_qs = tab.get_queryset()
    total_rows = rows_qs.count()
    display_limit = 2000
    rows = [{"pk": obj.pk, "cells": tab.row_cells(obj)} for obj in rows_qs[:display_limit]]

    if form is None:
        form = tab.form_class(instance=editing_obj)

    semesters = Semester.objects.select_related("batch").order_by("label")
    all_mentors = Mentor.objects.filter(is_active=True).order_by("full_name") if tab.key == "mentors" else []
    return render(
        request,
        "scheduling/setup.html",
        {
            "nav_items": nav_items,
            "active_tab": tab,
            "form": form,
            "editing_obj": editing_obj,
            "rows": rows,
            "total_rows": total_rows,
            "truncated": total_rows > display_limit,
            "semesters": semesters,
            "all_mentors": all_mentors,
        },
        status=status,
    )


class SetupView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def get(self, request):
        tab_key = request.GET.get("tab", "batches")
        tab = TAB_BY_KEY.get(tab_key, SETUP_TABS[0])
        editing_obj = None
        edit_id = request.GET.get("edit")
        if edit_id:
            try:
                editing_obj = tab.model.objects.get(pk=int(edit_id))
            except (ValueError, tab.model.DoesNotExist):
                messages.warning(request, f"Record #{edit_id} not found in {tab.label}.")
        return _render_setup(request, tab, editing_obj=editing_obj)


class SetupSaveView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request, tab_key: str):
        tab = TAB_BY_KEY.get(tab_key)
        if tab is None:
            return redirect(f"{reverse('scheduling:setup')}?tab=batches")

        editing_obj = None
        edit_id = request.POST.get("edit_id")
        if edit_id:
            try:
                editing_obj = tab.model.objects.get(pk=int(edit_id))
            except (ValueError, tab.model.DoesNotExist):
                messages.error(request, f"Record #{edit_id} no longer exists.")
                return redirect(f"{reverse('scheduling:setup')}?tab={tab.key}")

        form = tab.form_class(request.POST, instance=editing_obj)
        if form.is_valid():
            try:
                obj = form.save()
                action = "Updated" if editing_obj else "Added"
                messages.success(request, f"{action} {tab.label[:-1] if tab.label.endswith('s') else tab.label}: {obj}")
                return redirect(f"{reverse('scheduling:setup')}?tab={tab.key}")
            except (ValidationError, IntegrityError) as exc:
                form.add_error(None, str(exc))

        messages.error(request, "Please fix the validation errors below.")
        return _render_setup(request, tab, form=form, editing_obj=editing_obj, status=400)


class SetupMentorReplaceView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request, pk: int):
        from zoneinfo import ZoneInfo
        from django.db import transaction
        from django.utils import timezone
        from operations.models import EventOverride
        from scheduling.models import (
            FacultyMapping,
            FacultyMappingPrimary,
            FacultyMappingSecondary,
            ScheduleSlot,
        )

        old_mentor = get_object_or_404(Mentor, pk=pk)
        new_id = (request.POST.get("replacement_mentor_id") or "").strip()
        delete_old = request.POST.get("delete_old") == "on"

        if not new_id.isdigit():
            messages.error(request, "Please select a replacement mentor.")
            return redirect(f"{reverse('scheduling:setup')}?tab=mentors")
        if int(new_id) == old_mentor.pk:
            messages.error(request, "Replacement mentor must be different from the mentor being replaced.")
            return redirect(f"{reverse('scheduling:setup')}?tab=mentors")

        new_mentor = get_object_or_404(Mentor, pk=int(new_id))
        today_ist = timezone.now().astimezone(ZoneInfo("Asia/Kolkata")).date()
        future_statuses = (
            ScheduleSlot.Status.PLANNED,
            ScheduleSlot.Status.PENDING_SPLIT,
            ScheduleSlot.Status.MERGED,
        )

        mappings_updated = 0
        slots_updated = 0
        events_updated = 0
        old_outcome = ""

        try:
            with transaction.atomic():
                # 1. FacultyMapping scalar FKs
                mappings_updated += FacultyMapping.objects.filter(primary_mentor=old_mentor).update(
                    primary_mentor=new_mentor
                )
                mappings_updated += FacultyMapping.objects.filter(co_primary_internal=old_mentor).update(
                    co_primary_internal=new_mentor
                )
                mappings_updated += FacultyMapping.objects.filter(co_primary_external=old_mentor).update(
                    co_primary_external=new_mentor
                )

                # 2. Additional primary mentors (preload existing to avoid N+1 exists() queries)
                existing_primary_fms = set(
                    FacultyMappingPrimary.objects.filter(mentor=new_mentor).values_list("faculty_mapping_id", flat=True)
                )
                for row in FacultyMappingPrimary.objects.filter(mentor=old_mentor):
                    if row.faculty_mapping_id in existing_primary_fms:
                        row.delete()
                    else:
                        row.mentor = new_mentor
                        row.save(update_fields=["mentor"])
                        existing_primary_fms.add(row.faculty_mapping_id)
                    mappings_updated += 1

                # 3. Secondary mentors (preload existing to avoid N+1 exists() queries)
                existing_secondary_fms = set(
                    FacultyMappingSecondary.objects.filter(mentor=new_mentor).values_list("faculty_mapping_id", flat=True)
                )
                for row in FacultyMappingSecondary.objects.filter(mentor=old_mentor):
                    if row.faculty_mapping_id in existing_secondary_fms:
                        row.delete()
                    else:
                        row.mentor = new_mentor
                        row.save(update_fields=["mentor"])
                        existing_secondary_fms.add(row.faculty_mapping_id)
                    mappings_updated += 1

                # 4. Future scheduled slots
                slots_updated = ScheduleSlot.objects.filter(
                    assigned_mentor=old_mentor,
                    date__gte=today_ist,
                    status__in=future_statuses,
                ).update(assigned_mentor=new_mentor)

                # 5. Future event overrides
                events_updated = EventOverride.objects.filter(
                    speaker_mentor=old_mentor,
                    date__gte=today_ist,
                ).update(speaker_mentor=new_mentor)

                if delete_old:
                    try:
                        with transaction.atomic():
                            old_mentor.delete()
                        old_outcome = f"Deleted {old_mentor.full_name}."
                    except ProtectedError:
                        old_mentor.is_active = False
                        old_mentor.save(update_fields=["is_active"])
                        old_outcome = (
                            f"Deactivated {old_mentor.full_name} (past/delivered slots still reference them)."
                        )
        except IntegrityError as exc:
            messages.error(
                request,
                f"Could not replace {old_mentor.full_name} with {new_mentor.full_name}: conflicting slot or room overlap ({exc}).",
            )
            return redirect(f"{reverse('scheduling:setup')}?tab=mentors")

        msg = (
            f"Replaced {old_mentor.full_name} with {new_mentor.full_name}: "
            f"updated {mappings_updated} mapping(s), {slots_updated} future slot(s)"
        )
        if events_updated:
            msg += f", {events_updated} future event(s)"
        msg += "."
        if old_outcome:
            msg += f" {old_outcome}"
        messages.success(request, msg)
        return redirect(f"{reverse('scheduling:setup')}?tab=mentors")


class SetupDeleteView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request, tab_key: str, pk: int):
        tab = TAB_BY_KEY.get(tab_key)
        if tab is None:
            return redirect(f"{reverse('scheduling:setup')}?tab=batches")

        obj = get_object_or_404(tab.model, pk=pk)
        label = str(obj)
        try:
            obj.delete()
            messages.success(request, f"Deleted: {label}")
        except ProtectedError:
            messages.error(
                request,
                f"Cannot delete '{label}' because other records depend on it. Delete dependent records first.",
            )
        return redirect(f"{reverse('scheduling:setup')}?tab={tab.key}")


class SetupBulkDeleteView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request, tab_key: str):
        tab = TAB_BY_KEY.get(tab_key)
        if tab is None:
            return redirect(f"{reverse('scheduling:setup')}?tab=batches")

        raw_ids = request.POST.getlist("selected_ids")
        pks = []
        for raw in raw_ids:
            try:
                pks.append(int(raw))
            except (TypeError, ValueError):
                continue

        if not pks:
            messages.warning(request, f"No {tab.label.lower()} selected to delete.")
            return redirect(f"{reverse('scheduling:setup')}?tab={tab.key}")

        deleted = 0
        blocked = []
        for obj in tab.model.objects.filter(pk__in=pks):
            label = str(obj)
            try:
                obj.delete()
                deleted += 1
            except ProtectedError:
                blocked.append(label)

        if deleted:
            messages.success(request, f"Deleted {deleted} record(s) from {tab.label}.")
        if blocked:
            preview = ", ".join(blocked[:5])
            suffix = f" (+{len(blocked) - 5} more)" if len(blocked) > 5 else ""
            messages.error(
                request,
                f"Could not delete {len(blocked)} record(s) because other records depend on them: {preview}{suffix}.",
            )
        return redirect(f"{reverse('scheduling:setup')}?tab={tab.key}")


class SetupGenerateBaselineView(RoleRequiredMixin, View):
    allowed_roles = OPS_ROLES

    def post(self, request):
        sem_id = request.POST.get("semester_id")
        replace_existing = request.POST.get("replace_existing") == "on"
        return_tab = request.POST.get("return_tab") or "batches"
        if not sem_id:
            messages.error(request, "Select a semester to generate its timetable.")
            return redirect(f"{reverse('scheduling:setup')}?tab={return_tab}")

        semester = get_object_or_404(Semester, pk=sem_id)
        try:
            from operations.services.rollback import capture_undo_snapshot
            if replace_existing:
                capture_undo_snapshot(semester, actor=request.user, label="Before Generate Baseline (replace future)")
        except Exception:
            pass
        try:
            res = generate_baseline_schedule(
                semester,
                actor=request.user,
                replace_existing=replace_existing,
            )
            msg = (
                f"Generated timetable for {semester.label}: "
                f"{res.created_slots} slot(s), {res.created_allocations} topic allocation(s) "
                f"in {res.duration_ms:.0f} ms."
            )
            if res.unmet_quotas:
                msg += f" ({len(res.unmet_quotas)} unmet quota warning(s).)"
            if res.syllabus_overflow:
                msg += f" ({len(res.syllabus_overflow)} topic(s) overflowed past end date.)"
            messages.success(request, msg)
        except BaselineGenerationError as exc:
            messages.error(request, f"Could not generate schedule: {exc}")
        except Exception as exc:
            messages.error(request, f"Schedule generation failed: {exc}")
        return redirect(f"{reverse('scheduling:setup')}?tab={return_tab}")
