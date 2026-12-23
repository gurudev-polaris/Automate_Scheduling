from __future__ import annotations

from django import forms

from academics.models import AcademicCalendar, BellSlot, Batch, Campus, Holiday, Mentor, Room, Section, Semester
from curriculum.models import Subject, SyllabusNode
from scheduling.models import FacultyMapping, FacultyMappingSecondary, SemesterSubject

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


class FacultyMappingForm(forms.ModelForm):
    secondary_mentors = forms.ModelMultipleChoiceField(
        queryset=Mentor.objects.filter(is_active=True).order_by("full_name"),
        required=False,
        label="Secondary Mentors (substitute pool)",
        help_text="Hold Cmd/Ctrl to select multiple.",
    )

    class Meta:
        model = FacultyMapping
        fields = [
            "section",
            "subject",
            "mapping_mode",
            "primary_mentor",
            "co_primary_internal",
            "co_primary_external",
            "allow_secondary",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.initial["secondary_mentors"] = list(
                self.instance.secondary_links.order_by("priority_order").values_list("mentor_id", flat=True)
            )
        _style_form(self)

    def save(self, commit=True):
        obj = super().save(commit=commit)
        if commit:
            selected = list(self.cleaned_data.get("secondary_mentors") or [])
            FacultyMappingSecondary.objects.filter(faculty_mapping=obj).delete()
            FacultyMappingSecondary.objects.bulk_create(
                [
                    FacultyMappingSecondary(faculty_mapping=obj, mentor=m, priority_order=idx)
                    for idx, m in enumerate(selected, start=1)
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
