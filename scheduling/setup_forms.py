from __future__ import annotations

from django import forms

from academics.models import AcademicCalendar, BellSlot, Batch, Campus, Holiday, Mentor, Room, Section, Semester
from curriculum.models import Subject, SyllabusNode
from scheduling.models import FacultyMapping, FacultyMappingPrimary, FacultyMappingSecondary, SemesterSubject

INPUT_CLS = (
    "w-full border-2 border-[#0a0a0a] bg-white px-2.5 py-1.5 text-xs "
    "text-[#0a0a0a] focus:border-[#0a0a0a] focus:outline-none focus:ring-2 focus:ring-[#facc15]"
)
CHECKBOX_CLS = "h-4 w-4 accent-[#0a0a0a]"

WEEKDAY_CHOICES = [
    ("0", "Mon"),
    ("1", "Tue"),
    ("2", "Wed"),
    ("3", "Thu"),
    ("4", "Fri"),
    ("5", "Sat"),
    ("6", "Sun"),
]


def _style_form(form: forms.ModelForm) -> None:
    for field in form.fields.values():
        widget = field.widget
        if isinstance(widget, forms.CheckboxInput):
            widget.attrs.setdefault("class", CHECKBOX_CLS)
        elif isinstance(widget, (forms.CheckboxSelectMultiple,)):
            continue
        elif isinstance(widget, forms.SelectMultiple):
            widget.attrs.setdefault("class", INPUT_CLS + " min-h-[5.5rem]")
        else:
            widget.attrs.setdefault("class", INPUT_CLS)


def _get_default_campus() -> Campus | None:
    return Campus.objects.filter(code="MAIN").first() or Campus.objects.first()


class BatchForm(forms.ModelForm):
    class Meta:
        model = Batch
        fields = ["code", "start_year", "end_year"]
        widgets = {
            "code": forms.TextInput(attrs={"placeholder": "e.g. BTECH-2026-AIML"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style_form(self)


class SemesterForm(forms.ModelForm):
    class Meta:
        model = Semester
        fields = ["batch", "number", "label", "is_active"]
        widgets = {
            "label": forms.TextInput(attrs={"placeholder": "e.g. SEM 1 (AI-ML)"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style_form(self)

    def save(self, commit=True):
        obj = super().save(commit=False)
        if not obj.campus_id:
            campus = _get_default_campus()
            if campus is None:
                campus = Campus.objects.create(code="MAIN", name="Main Campus")
            obj.campus = campus
        if commit:
            obj.save()
        return obj


class AcademicCalendarForm(forms.ModelForm):
    working_weekdays = forms.MultipleChoiceField(
        choices=WEEKDAY_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        initial=["0", "1", "2", "3", "4"],
        label="Working Weekdays",
    )

    class Meta:
        model = AcademicCalendar
        fields = ["semester", "start_date", "end_date", "working_weekdays"]
        widgets = {
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "end_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk and self.instance.working_weekdays:
            self.initial["working_weekdays"] = [str(d) for d in self.instance.working_weekdays]
        _style_form(self)

    def clean_working_weekdays(self):
        vals = sorted({int(v) for v in self.cleaned_data.get("working_weekdays", [])})
        if not vals:
            raise forms.ValidationError("Select at least one working weekday.")
        return vals


class BellSlotForm(forms.ModelForm):
    class Meta:
        model = BellSlot
        fields = ["calendar", "slot_index", "label", "start_time", "end_time", "slot_type", "slot_weight"]
        widgets = {
            "label": forms.TextInput(attrs={"placeholder": "e.g. Period 1 or OJT Session"}),
            "start_time": forms.TimeInput(attrs={"type": "time"}),
            "end_time": forms.TimeInput(attrs={"type": "time"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style_form(self)


class HolidayForm(forms.ModelForm):
    class Meta:
        model = Holiday
        fields = ["calendar", "date", "name", "holiday_type"]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}),
            "name": forms.TextInput(attrs={"placeholder": "e.g. Republic Day"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style_form(self)


class RoomForm(forms.ModelForm):
    class Meta:
        model = Room
        fields = ["code", "capacity", "room_type", "is_active"]
        widgets = {
            "code": forms.TextInput(attrs={"placeholder": "e.g. CR1, LAB-1, OJT-1"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style_form(self)

    def save(self, commit=True):
        obj = super().save(commit=False)
        if not obj.campus_id:
            campus = _get_default_campus()
            if campus is None:
                campus = Campus.objects.create(code="MAIN", name="Main Campus")
            obj.campus = campus
        if commit:
            obj.save()
        return obj


class SectionForm(forms.ModelForm):
    class Meta:
        model = Section
        fields = ["semester", "code", "section_type", "strength", "default_room", "is_active"]
        widgets = {
            "code": forms.TextInput(attrs={"placeholder": "e.g. A, B or A1–A5"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style_form(self)


class MentorForm(forms.ModelForm):
    class Meta:
        model = Mentor
        fields = ["employee_code", "full_name", "email", "mentor_type", "max_daily_slots", "is_active"]
        widgets = {
            "employee_code": forms.TextInput(attrs={"placeholder": "e.g. M-SOUMEN"}),
            "full_name": forms.TextInput(attrs={"placeholder": "Full name"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style_form(self)


class SubjectForm(forms.ModelForm):
    class Meta:
        model = Subject
        fields = ["code", "name", "syllabus_version", "default_slot_weight", "requires_lab", "is_active"]
        widgets = {
            "code": forms.TextInput(attrs={"placeholder": "e.g. ADS, DLGA, DSA"}),
            "syllabus_version": forms.TextInput(attrs={"placeholder": "v2026"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style_form(self)


class SemesterSubjectForm(forms.ModelForm):
    class Meta:
        model = SemesterSubject
        fields = [
            "semester",
            "subject",
            "weekly_slot_quota",
            "preferred_block_size",
            "is_synchronized",
            "sync_group_key",
            "allow_split_across_days",
        ]
        widgets = {
            "sync_group_key": forms.TextInput(attrs={"placeholder": "Optional (auto from subject code)"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style_form(self)


def _build_mentor_assignment_labels(exclude_mapping_id: int | None = None) -> dict[int, str]:
    """Map mentor_id -> compact string of subjects already assigned to that mentor."""
    from collections import defaultdict

    by_mentor: dict[int, list[str]] = defaultdict(list)
    seen: dict[int, set[str]] = defaultdict(set)

    qs = (
        FacultyMapping.objects.select_related("section", "section__semester", "subject")
        .prefetch_related("primary_links", "secondary_links")
        .order_by("subject__code", "section__code")
    )
    if exclude_mapping_id:
        qs = qs.exclude(pk=exclude_mapping_id)

    for fm in qs:
        tag = f"{fm.subject.code} ({fm.section.semester.label} {fm.section.code})"
        primary_ids: set[int] = set()
        if fm.primary_mentor_id:
            primary_ids.add(fm.primary_mentor_id)
        if fm.co_primary_internal_id:
            primary_ids.add(fm.co_primary_internal_id)
        if fm.co_primary_external_id:
            primary_ids.add(fm.co_primary_external_id)
        for pl in fm.primary_links.all():
            primary_ids.add(pl.mentor_id)
        for mid in primary_ids:
            label = f"{tag}"
            if label not in seen[mid]:
                seen[mid].add(label)
                by_mentor[mid].append(label)
        for sl in fm.secondary_links.all():
            label = f"{tag} [Sec]"
            if label not in seen[sl.mentor_id]:
                seen[sl.mentor_id].add(label)
                by_mentor[sl.mentor_id].append(label)

    return {mid: ", ".join(tags) for mid, tags in by_mentor.items()}


class MentorChoiceWithSubjectsField(forms.ModelMultipleChoiceField):
    def __init__(self, *args, **kwargs):
        self.assignment_map: dict[int, str] = kwargs.pop("assignment_map", {})
        super().__init__(*args, **kwargs)

    def label_from_instance(self, obj: Mentor) -> str:
        assigned = self.assignment_map.get(obj.pk)
        base = f"{obj.full_name} [{obj.mentor_type}]"
        if assigned:
            return f"{base} — {assigned}"
        return f"{base} — Unassigned"


class FacultyMappingForm(forms.ModelForm):
    primary_mentors = MentorChoiceWithSubjectsField(
        queryset=Mentor.objects.filter(is_active=True).order_by("full_name"),
        widget=forms.CheckboxSelectMultiple,
        required=True,
        label="Primary Mentors (select 1 or more — no limit)",
        help_text="Shows subjects already assigned next to each mentor. In CO_PRIMARY mode, pick at least 1 INTERNAL and 1 EXTERNAL mentor.",
    )
    secondary_mentors = MentorChoiceWithSubjectsField(
        queryset=Mentor.objects.filter(is_active=True).order_by("full_name"),
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label="Secondary Mentors (select as many as needed)",
        help_text="Substitute pool shown with each mentor's current assignments.",
    )

    class Meta:
        model = FacultyMapping
        fields = [
            "section",
            "subject",
            "mapping_mode",
            "allow_secondary",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        exclude_id = self.instance.pk if (self.instance and self.instance.pk) else None
        assignment_map = _build_mentor_assignment_labels(exclude_mapping_id=exclude_id)
        self.fields["primary_mentors"].assignment_map = assignment_map
        self.fields["secondary_mentors"].assignment_map = assignment_map

        if self.instance and self.instance.pk:
            p_ids = list(
                self.instance.primary_links.order_by("priority_order").values_list("mentor_id", flat=True)
            )
            for fallback_id in (
                self.instance.primary_mentor_id,
                self.instance.co_primary_internal_id,
                self.instance.co_primary_external_id,
            ):
                if fallback_id and fallback_id not in p_ids:
                    p_ids.append(fallback_id)
            self.initial["primary_mentors"] = p_ids
            self.initial["secondary_mentors"] = list(
                self.instance.secondary_links.order_by("priority_order").values_list("mentor_id", flat=True)
            )
        _style_form(self)

    def _post_clean(self):
        # Populate legacy FK columns before model.full_clean() validates mode constraints.
        mode = self.cleaned_data.get("mapping_mode")
        primaries = list(self.cleaned_data.get("primary_mentors") or [])
        if not primaries:
            return
        if mode == FacultyMapping.MappingMode.CO_PRIMARY:
            internals = [m for m in primaries if m.mentor_type == Mentor.MentorType.INTERNAL]
            externals = [m for m in primaries if m.mentor_type == Mentor.MentorType.EXTERNAL]
            self.instance.primary_mentor = None
            self.instance.co_primary_internal = internals[0] if internals else None
            self.instance.co_primary_external = externals[0] if externals else None
        else:
            self.instance.primary_mentor = primaries[0]
            self.instance.co_primary_internal = None
            self.instance.co_primary_external = None
        super()._post_clean()

    def clean(self):
        cleaned = super().clean()
        mode = cleaned.get("mapping_mode")
        primaries = list(cleaned.get("primary_mentors") or [])
        if not primaries:
            self.add_error("primary_mentors", "Select at least one primary mentor.")
            return cleaned

        if mode == FacultyMapping.MappingMode.CO_PRIMARY:
            internals = [m for m in primaries if m.mentor_type == Mentor.MentorType.INTERNAL]
            externals = [m for m in primaries if m.mentor_type == Mentor.MentorType.EXTERNAL]
            if not internals or not externals:
                self.add_error(
                    "primary_mentors",
                    "CO_PRIMARY mode requires at least 1 INTERNAL mentor and 1 EXTERNAL mentor.",
                )
        return cleaned

    def save(self, commit=True):
        obj = super().save(commit=commit)
        if commit:
            primaries = list(self.cleaned_data.get("primary_mentors") or [])
            FacultyMappingPrimary.objects.filter(faculty_mapping=obj).delete()
            FacultyMappingPrimary.objects.bulk_create(
                [
                    FacultyMappingPrimary(faculty_mapping=obj, mentor=m, priority_order=idx)
                    for idx, m in enumerate(primaries, start=1)
                ]
            )
            secondaries = list(self.cleaned_data.get("secondary_mentors") or [])
            FacultyMappingSecondary.objects.filter(faculty_mapping=obj).delete()
            FacultyMappingSecondary.objects.bulk_create(
                [
                    FacultyMappingSecondary(faculty_mapping=obj, mentor=m, priority_order=idx)
                    for idx, m in enumerate(secondaries, start=1)
                ]
            )
        return obj


class SyllabusNodeForm(forms.ModelForm):
    class Meta:
        model = SyllabusNode
        fields = [
            "subject",
            "node_type",
            "parent",
            "code",
            "title",
            "sequence_order",
            "slot_weight",
            "is_co_primary_splittable",
        ]
        widgets = {
            "code": forms.TextInput(attrs={"placeholder": "e.g. M1 or M1.1"}),
            "title": forms.TextInput(attrs={"placeholder": "Module or topic title"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["parent"].queryset = SyllabusNode.objects.filter(
            node_type=SyllabusNode.NodeType.MODULE
        ).select_related("subject").order_by("subject__code", "sequence_order")
        self.fields["parent"].help_text = "Required for SUB_MODULE, leave blank for MODULE."
        self.fields["slot_weight"].help_text = "Required for SUB_MODULE (e.g. 1.00, 0.50), blank for MODULE."
        _style_form(self)
