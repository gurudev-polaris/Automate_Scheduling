"""Live per-subject hours tracking: syllabus target vs allocated hours, difference, and completion %."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import Sum
from django.utils import timezone

from academics.models import Section, Semester
from curriculum.models import SyllabusNode
from scheduling.models import ScheduleSlot

ACTIVE_STATUSES = (
    ScheduleSlot.Status.PLANNED,
    ScheduleSlot.Status.DELIVERED,
    ScheduleSlot.Status.PENDING_SPLIT,
    ScheduleSlot.Status.MERGED,
)


def _today_ist() -> date:
    return timezone.now().astimezone(ZoneInfo("Asia/Kolkata")).date()


def subject_hours_summary(
    semester: Semester,
    *,
    section: Section | None = None,
    as_of: date | None = None,
) -> dict:
    """Compute Total Needed, Allocated, Difference, and Completion % for every subject in `semester`.

    - Total Hours Needed: sum of SUB_MODULE SyllabusNode.slot_weight (fixed from uploaded syllabus).
    - Allocated Hours: live sum of ScheduleSlot.duration_weight across active slots.
    - Difference: Total Hours Needed - Allocated Hours.
    - Allocated Till Today: live sum of active ScheduleSlot.duration_weight with date <= as_of (IST).
    - Completion %: (Allocated Till Today / Total Hours Needed) * 100.
    """
    today = as_of or _today_ist()
    sem_subjects = list(
        semester.semester_subjects.select_related("subject").order_by("subject__code")
    )
    subject_ids = [ss.subject_id for ss in sem_subjects]

    # Fixed target hours from uploaded syllabus (SUB_MODULE leaf weights).
    needed_by_subject: dict[int, Decimal] = defaultdict(lambda: Decimal("0.00"))
    if subject_ids:
        for row in (
            SyllabusNode.objects.filter(
                subject_id__in=subject_ids,
                node_type=SyllabusNode.NodeType.SUB_MODULE,
            )
            .values("subject_id")
            .annotate(total=Sum("slot_weight"))
        ):
            needed_by_subject[row["subject_id"]] = row["total"] or Decimal("0.00")

    sections = (
        [section]
        if section is not None
        else list(
            Section.objects.filter(
                semester=semester,
                section_type=Section.SectionType.MAIN,
                is_active=True,
            ).order_by("code")
        )
    )
    sec_ids = [s.pk for s in sections]

    slot_qs = ScheduleSlot.objects.filter(
        semester=semester,
        section_id__in=sec_ids,
        subject_id__in=subject_ids,
        status__in=ACTIVE_STATUSES,
    )

    alloc_total: dict[tuple[int, int], Decimal] = defaultdict(lambda: Decimal("0.00"))
    alloc_till_today: dict[tuple[int, int], Decimal] = defaultdict(lambda: Decimal("0.00"))
    for row in slot_qs.values("section_id", "subject_id").annotate(total=Sum("duration_weight")):
        alloc_total[(row["section_id"], row["subject_id"])] = row["total"] or Decimal("0.00")
    for row in (
        slot_qs.filter(date__lte=today)
        .values("section_id", "subject_id")
        .annotate(total=Sum("duration_weight"))
    ):
        alloc_till_today[(row["section_id"], row["subject_id"])] = row["total"] or Decimal("0.00")

    rows = []
    sum_needed = Decimal("0.00")
    sum_allocated = Decimal("0.00")
    sum_till_today = Decimal("0.00")

    for sec in sections:
        for ss in sem_subjects:
            sid = ss.subject_id
            needed = needed_by_subject[sid].quantize(Decimal("0.01"))
            allocated = alloc_total[(sec.pk, sid)].quantize(Decimal("0.01"))
            till_today = alloc_till_today[(sec.pk, sid)].quantize(Decimal("0.01"))
            diff = (needed - allocated).quantize(Decimal("0.01"))
            if needed > 0:
                pct = float((till_today / needed) * Decimal("100"))
            else:
                pct = 0.0
            rows.append(
                {
                    "section": sec,
                    "subject": ss.subject,
                    "total_needed": needed,
                    "allocated": allocated,
                    "difference": diff,
                    "diff_sign": "positive" if diff > 0 else ("negative" if diff < 0 else "zero"),
                    "allocated_till_today": till_today,
                    "completion_pct": round(pct, 1),
                    "bar_pct": min(100.0, max(0.0, round(pct, 1))),
                    "has_syllabus": needed > 0,
                }
            )
            sum_needed += needed
            sum_allocated += allocated
            sum_till_today += till_today

    net_diff = (sum_needed - sum_allocated).quantize(Decimal("0.01"))
    overall_pct = round(float((sum_till_today / sum_needed) * Decimal("100")), 1) if sum_needed > 0 else 0.0

    return {
        "as_of_date": today,
        "rows": rows,
        "totals": {
            "total_needed": sum_needed.quantize(Decimal("0.01")),
            "allocated": sum_allocated.quantize(Decimal("0.01")),
            "difference": net_diff,
            "diff_sign": "positive" if net_diff > 0 else ("negative" if net_diff < 0 else "zero"),
            "allocated_till_today": sum_till_today.quantize(Decimal("0.01")),
            "completion_pct": overall_pct,
        },
    }


def mentor_daily_load(
    target_date: date | None = None,
    *,
    mentor_id: int | None = None,
) -> dict:
    """Compute total allocated hours per mentor on a single day across ALL semesters (Main + OJT + Events)."""
    from academics.models import Mentor, Section

    day = target_date or _today_ist()
    statuses = (*ACTIVE_STATUSES, ScheduleSlot.Status.EVENT)
    qs = (
        ScheduleSlot.objects.filter(
            date=day,
            assigned_mentor__isnull=False,
            status__in=statuses,
            merged_into_slot__isnull=True,
        )
        .select_related("assigned_mentor", "section", "semester", "subject", "bell_slot")
        .order_by("assigned_mentor__full_name", "start_minute")
    )
    if mentor_id:
        qs = qs.filter(assigned_mentor_id=mentor_id)

    grouped: dict[int, dict] = {}
    for s in qs:
        m = s.assigned_mentor
        is_ojt = (
            s.section.section_type == Section.SectionType.OJT
            or (s.bell_slot_id and "OJT" in (s.bell_slot.label or "").upper())
        )
        w = (s.duration_weight or Decimal("0.00")).quantize(Decimal("0.01"))
        entry = grouped.setdefault(
            m.pk,
            {
                "mentor": m,
                "total_hours": Decimal("0.00"),
                "main_hours": Decimal("0.00"),
                "ojt_hours": Decimal("0.00"),
                "session_count": 0,
                "sessions": [],
            },
        )
        entry["total_hours"] += w
        if is_ojt:
            entry["ojt_hours"] += w
        else:
            entry["main_hours"] += w
        entry["session_count"] += 1
        entry["sessions"].append(
            {
                "slot": s,
                "is_ojt": is_ojt,
                "label": (
                    s.subject.code if s.subject_id else (s.notes or s.status)
                ),
                "weight": w,
            }
        )

    rows = sorted(
        grouped.values(),
        key=lambda r: (-r["total_hours"], r["mentor"].full_name),
    )
    for r in rows:
        r["total_hours"] = r["total_hours"].quantize(Decimal("0.01"))
        r["main_hours"] = r["main_hours"].quantize(Decimal("0.01"))
        r["ojt_hours"] = r["ojt_hours"].quantize(Decimal("0.01"))

    mentors = list(Mentor.objects.filter(is_active=True).order_by("full_name"))
    return {
        "date": day,
        "rows": rows,
        "mentors": mentors,
        "selected_mentor_id": mentor_id or "",
    }
