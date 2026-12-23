from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from core.models import TimeStampedModel
from core.time_utils import minutes_to_time, time_to_minutes


class Campus(TimeStampedModel):
    code = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=120)
    city = models.CharField(max_length=80, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["code"]
        verbose_name_plural = "Campuses"

    def __str__(self) -> str:
        return f"{self.code} - {self.name}"


class Batch(TimeStampedModel):
    code = models.CharField(max_length=30, unique=True)
    start_year = models.PositiveSmallIntegerField()
    end_year = models.PositiveSmallIntegerField()

    class Meta:
        ordering = ["-start_year", "code"]
        verbose_name_plural = "Batches"
        constraints = [
            models.CheckConstraint(
                condition=Q(end_year__gte=models.F("start_year")),
                name="batch_end_year_gte_start_year",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.code} ({self.start_year}-{self.end_year})"


class Room(TimeStampedModel):
    class RoomType(models.TextChoices):
        CLASSROOM = "CLASSROOM", "Classroom"
        LAB = "LAB", "Lab"
        AUDITORIUM = "AUDITORIUM", "Auditorium"

    campus = models.ForeignKey(Campus, on_delete=models.CASCADE, related_name="rooms")
    code = models.CharField(max_length=30)
    capacity = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    room_type = models.CharField(
        max_length=20,
        choices=RoomType.choices,
        default=RoomType.CLASSROOM,
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["campus__code", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["campus", "code"],
                name="uniq_room_campus_code",
            ),
            models.CheckConstraint(
                condition=Q(capacity__gt=0),
                name="room_capacity_gt_zero",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.campus.code}/{self.code} ({self.capacity})"


class Semester(TimeStampedModel):
    batch = models.ForeignKey(Batch, on_delete=models.PROTECT, related_name="semesters")
    campus = models.ForeignKey(Campus, on_delete=models.PROTECT, related_name="semesters")
    number = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(12)])
    label = models.CharField(max_length=80)
    is_active = models.BooleanField(default=True)
    schedule_version = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["campus__code", "batch__code", "number"]
        constraints = [
            models.UniqueConstraint(
                fields=["batch", "campus", "number"],
                name="uniq_semester_batch_campus_num",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.label} ({self.campus.code}, {self.batch.code})"


def default_working_weekdays():
    return [0, 1, 2, 3, 4]


class AcademicCalendar(TimeStampedModel):
    semester = models.OneToOneField(Semester, on_delete=models.CASCADE, related_name="calendar")
    start_date = models.DateField()
    end_date = models.DateField()
    working_weekdays = models.JSONField(default=default_working_weekdays)
    timezone = models.CharField(max_length=40, default="Asia/Kolkata")

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(end_date__gte=models.F("start_date")),
                name="calendar_end_gte_start_date",
            ),
        ]

    def clean(self):
        super().clean()
        if not isinstance(self.working_weekdays, list) or not self.working_weekdays:
            raise ValidationError({"working_weekdays": "Provide a non-empty list of weekday integers (0=Mon..6=Sun)."})
        if any(not isinstance(d, int) or isinstance(d, bool) or not (0 <= d <= 6) for d in self.working_weekdays):
            raise ValidationError({"working_weekdays": "Weekday entries must be integers in range 0..6."})
        if len(set(self.working_weekdays)) != len(self.working_weekdays):
            raise ValidationError({"working_weekdays": "Weekday entries must be unique."})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"Calendar: {self.semester.label} ({self.start_date} to {self.end_date})"


class BellSlot(TimeStampedModel):
    class SlotType(models.TextChoices):
        CLASS = "CLASS", "Class"
        LUNCH = "LUNCH", "Lunch Break"
        BREAK = "BREAK", "Short Break"
        BUFFER = "BUFFER", "Buffer / Makeup"

    calendar = models.ForeignKey(AcademicCalendar, on_delete=models.CASCADE, related_name="bell_slots")
    slot_index = models.PositiveSmallIntegerField()
    label = models.CharField(max_length=50)
    start_time = models.TimeField()
    end_time = models.TimeField()
    start_minute = models.PositiveSmallIntegerField(editable=False)
    end_minute = models.PositiveSmallIntegerField(editable=False)
    slot_type = models.CharField(max_length=15, choices=SlotType.choices, default=SlotType.CLASS)
    slot_weight = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("1.00"))

    class Meta:
        ordering = ["calendar", "start_minute", "slot_index"]
        constraints = [
            models.UniqueConstraint(
                fields=["calendar", "slot_index"],
                name="uniq_bellslot_calendar_index",
            ),
            models.CheckConstraint(
                condition=Q(start_minute__gte=0) & Q(end_minute__lte=1440) & Q(end_minute__gt=models.F("start_minute")),
                name="bellslot_valid_minute_bounds",
            ),
            models.CheckConstraint(
                condition=(
                    (Q(slot_type="CLASS") & Q(slot_weight__gt=0))
                    | (Q(slot_type="BUFFER") & Q(slot_weight__gt=0))
                    | (Q(slot_type__in=["LUNCH", "BREAK"]) & Q(slot_weight=0))
                ),
                name="bellslot_weight_matches_type",
            ),
        ]

    def _sync_times(self):
        if self.start_time is not None:
            self.start_minute = time_to_minutes(self.start_time)
        elif self.start_minute is not None:
            self.start_time = minutes_to_time(self.start_minute)
        if self.end_time is not None:
            self.end_minute = time_to_minutes(self.end_time)
        elif self.end_minute is not None:
            self.end_time = minutes_to_time(self.end_minute)

    def clean(self):
        super().clean()
        self._sync_times()
        if self.start_minute is None or self.end_minute is None or self.end_minute <= self.start_minute:
            raise ValidationError("end_time must be after start_time.")
        if self.slot_type in {self.SlotType.LUNCH, self.SlotType.BREAK} and self.slot_weight != Decimal("0.00"):
            raise ValidationError({"slot_weight": "LUNCH/BREAK slots must have slot_weight = 0.00."})
        if self.slot_type in {self.SlotType.CLASS, self.SlotType.BUFFER} and self.slot_weight <= 0:
            raise ValidationError({"slot_weight": "CLASS/BUFFER slots must have slot_weight > 0."})

    def save(self, *args, **kwargs):
        self._sync_times()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.label} ({self.start_time:%H:%M}-{self.end_time:%H:%M} IST)"


class Holiday(TimeStampedModel):
    class HolidayType(models.TextChoices):
        GAZETTED = "GAZETTED", "Gazetted Holiday"
        COLLEGE = "COLLEGE", "College Holiday"
        EXAM = "EXAM", "Exam Day"

    calendar = models.ForeignKey(AcademicCalendar, on_delete=models.CASCADE, related_name="holidays")
    date = models.DateField(db_index=True)
    name = models.CharField(max_length=120)
    holiday_type = models.CharField(
        max_length=20,
        choices=HolidayType.choices,
        default=HolidayType.GAZETTED,
    )

    class Meta:
        ordering = ["date"]
        constraints = [
            models.UniqueConstraint(
                fields=["calendar", "date"],
                name="uniq_holiday_calendar_date",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.date} - {self.name}"


class Section(TimeStampedModel):
    class SectionType(models.TextChoices):
        MAIN = "MAIN", "Main Class"
        OJT = "OJT", "On-Job Training (OJT)"

    semester = models.ForeignKey(Semester, on_delete=models.CASCADE, related_name="sections")
    code = models.CharField(max_length=15)
    section_type = models.CharField(
        max_length=10,
        choices=SectionType.choices,
        default=SectionType.MAIN,
        db_index=True,
    )
    strength = models.PositiveIntegerField(default=60)
    default_room = models.ForeignKey(
        Room,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="default_sections",
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["semester", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["semester", "code"],
                name="uniq_section_semester_code",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.semester.label} - Sec {self.code}"


class Mentor(TimeStampedModel):
    class MentorType(models.TextChoices):
        INTERNAL = "INTERNAL", "Internal Faculty"
        EXTERNAL = "EXTERNAL", "External / Industry Mentor"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mentor_profile",
    )
    employee_code = models.CharField(max_length=30, unique=True)
    full_name = models.CharField(max_length=120)
    email = models.EmailField(blank=True)
    mentor_type = models.CharField(max_length=15, choices=MentorType.choices, default=MentorType.INTERNAL)
    max_daily_slots = models.PositiveSmallIntegerField(default=4, validators=[MinValueValidator(1)])
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["full_name"]
        constraints = [
            models.CheckConstraint(
                condition=Q(max_daily_slots__gte=1),
                name="mentor_max_daily_slots_gte_1",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.full_name} [{self.mentor_type}]"
