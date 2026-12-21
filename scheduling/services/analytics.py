from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce

from academics.models import AcademicCalendar, Section, Semester
from core.time_utils import ist_today, week_start_monday
from curriculum.models import SyllabusNode
from scheduling.models import ScheduleSlot, SemesterSubject, SlotTopicAllocation

ZERO = Decimal("0.00")
ACTIVE_TRACKED_STATUSES = [
    ScheduleSlot.Status.PLANNED,
    ScheduleSlot.Status.PENDING_SPLIT,
    ScheduleSlot.Status.DELIVERED,
    ScheduleSlot.Status.MERGED,
]


def _pct(part: Decimal, total: Decimal) -> Decimal:
    if total <= ZERO:
        return ZERO
    return ((part / total) * Decimal("100")).quantize(Decimal("0.01"))


def get_progress_report(
    semester: Semester,
    *,
    as_of_date: date | None = None,
    section_id: int | None = None,
    subject_id: int | None = None,
) -> dict:
    """FR-10: Real-time Planned vs. Delivered completion % via aggregated ORM queries."""
    cutoff = as_of_date or ist_today()
    warning_threshold = Decimal(str(getattr(settings, "SLIPPAGE_WARNING_PERCENT", Decimal("10.00"))))

    sections_qs = Section.objects.filter(semester=semester, is_active=True).order_by("code")
    if section_id:
        sections_qs = sections_qs.filter(pk=section_id)
    sections = list(sections_qs)

    offerings_qs = SemesterSubject.objects.filter(semester=semester).select_related("subject").order_by("subject__code")
    if subject_id:
        offerings_qs = offerings_qs.filter(subject_id=subject_id)
    offerings = list(offerings_qs)
    subj_ids = [o.subject_id for o in offerings]
    sec_ids = [s.pk for s in sections]

    # Total authoritative syllabus weight per subject & per module (from SyllabusNode leaves).
    subject_total_map: dict[int, Decimal] = {}
    module_totals_rows = (
        SyllabusNode.objects.filter(
            subject_id__in=subj_ids,
            node_type=SyllabusNode.NodeType.SUB_MODULE,
        )
        .values("subject_id", "parent_id", "parent__code", "parent__title", "parent__sequence_order")
        .annotate(total_weight=Coalesce(Sum("slot_weight"), ZERO))
        .order_by("subject_id", "parent__sequence_order")
    )
    module_meta_by_subject: dict[int, list[dict]] = defaultdict(list)
    for row in module_totals_rows:
        sid = row["subject_id"]
        subject_total_map[sid] = subject_total_map.get(sid, ZERO) + row["total_weight"]
        module_meta_by_subject[sid].append(row)

    # Single ORM aggregation across SlotTopicAllocation for (section, subject).
    alloc_base = SlotTopicAllocation.objects.filter(
        schedule_slot__semester=semester,
        schedule_slot__section_id__in=sec_ids,
        schedule_slot__subject_id__in=subj_ids,
        schedule_slot__status__in=ACTIVE_TRACKED_STATUSES,
    )

    pair_agg_rows = alloc_base.values(
        "schedule_slot__section_id",
        "schedule_slot__subject_id",
    ).annotate(
        planned_to_date=Coalesce(
            Sum("allocated_weight", filter=Q(schedule_slot__date__lte=cutoff)),
            ZERO,
        ),
        scheduled_total=Coalesce(Sum("allocated_weight"), ZERO),
        delivered=Coalesce(
            Sum("allocated_weight", filter=Q(is_delivered=True)),
            ZERO,
        ),
    )
    pair_agg = {
        (r["schedule_slot__section_id"], r["schedule_slot__subject_id"]): r for r in pair_agg_rows
    }

    # Single ORM aggregation for module-level breakdown.
    mod_agg_rows = alloc_base.values(
        "schedule_slot__section_id",
        "schedule_slot__subject_id",
        "syllabus_node__parent_id",
    ).annotate(
        planned_to_date=Coalesce(
            Sum("allocated_weight", filter=Q(schedule_slot__date__lte=cutoff)),
            ZERO,
        ),
        delivered=Coalesce(
            Sum("allocated_weight", filter=Q(is_delivered=True)),
            ZERO,
        ),
    )
    mod_agg = {
        (r["schedule_slot__section_id"], r["schedule_slot__subject_id"], r["syllabus_node__parent_id"]): r
        for r in mod_agg_rows
    }

    by_subject_rows: list[dict] = []
    by_module_rows: list[dict] = []
    sec_totals: dict[int, dict[str, Decimal]] = {
        s.pk: {"total": ZERO, "planned": ZERO, "delivered": ZERO, "scheduled": ZERO} for s in sections
    }

    for sec in sections:
        for off in offerings:
            subj = off.subject
            total_w = subject_total_map.get(subj.pk, ZERO)
            agg = pair_agg.get((sec.pk, subj.pk), {})
            planned_w = agg.get("planned_to_date", ZERO)
            delivered_w = agg.get("delivered", ZERO)
            scheduled_w = agg.get("scheduled_total", ZERO)

            planned_pct = _pct(planned_w, total_w)
            delivered_pct = _pct(delivered_w, total_w)
            slippage_pct = (planned_pct - delivered_pct).quantize(Decimal("0.01"))
            is_behind = slippage_pct > warning_threshold

            by_subject_rows.append(
                {
                    "section_id": sec.pk,
                    "section_code": sec.code,
                    "subject_id": subj.pk,
                    "subject_code": subj.code,
                    "subject_name": subj.name,
                    "total_weight": total_w,
                    "scheduled_weight": scheduled_w,
                    "unscheduled_deficit": max(ZERO, total_w - scheduled_w),
                    "planned_to_date": planned_w,
                    "delivered": delivered_w,
                    "planned_pct": planned_pct,
                    "delivered_pct": delivered_pct,
                    "slippage_pct": slippage_pct,
                    "is_behind": is_behind,
                }
            )
            st = sec_totals[sec.pk]
            st["total"] += total_w
            st["planned"] += planned_w
            st["delivered"] += delivered_w
            st["scheduled"] += scheduled_w

            for m_meta in module_meta_by_subject.get(subj.pk, []):
                m_total = m_meta["total_weight"]
                m_agg = mod_agg.get((sec.pk, subj.pk, m_meta["parent_id"]), {})
                m_planned = m_agg.get("planned_to_date", ZERO)
                m_deliv = m_agg.get("delivered", ZERO)
                m_pp = _pct(m_planned, m_total)
                m_dp = _pct(m_deliv, m_total)
                m_slip = (m_pp - m_dp).quantize(Decimal("0.01"))
                by_module_rows.append(
                    {
                        "section_code": sec.code,
                        "subject_code": subj.code,
                        "module_code": m_meta["parent__code"],
                        "module_title": m_meta["parent__title"],
                        "total_weight": m_total,
                        "planned_to_date": m_planned,
                        "delivered": m_deliv,
                        "planned_pct": m_pp,
                        "delivered_pct": m_dp,
                        "slippage_pct": m_slip,
                        "is_behind": m_slip > warning_threshold,
                    }
                )

    by_section_rows: list[dict] = []
    overall_total = ZERO
    overall_planned = ZERO
    overall_delivered = ZERO
    for sec in sections:
        st = sec_totals[sec.pk]
        pp = _pct(st["planned"], st["total"])
        dp = _pct(st["delivered"], st["total"])
        slip = (pp - dp).quantize(Decimal("0.01"))
        by_section_rows.append(
            {
                "section_id": sec.pk,
                "section_code": sec.code,
                "total_weight": st["total"],
                "scheduled_weight": st["scheduled"],
                "planned_to_date": st["planned"],
                "delivered": st["delivered"],
                "planned_pct": pp,
                "delivered_pct": dp,
                "slippage_pct": slip,
                "is_behind": slip > warning_threshold,
            }
        )
        overall_total += st["total"]
        overall_planned += st["planned"]
        overall_delivered += st["delivered"]

    # Subject-level summary aggregated across all included sections.
    subject_totals: dict[int, dict] = {}
    for row in by_subject_rows:
        sid = row["subject_id"]
        if sid not in subject_totals:
            subject_totals[sid] = {
                "subject_id": sid,
                "subject_code": row["subject_code"],
                "subject_name": row["subject_name"],
                "section_count": 0,
                "total_weight": ZERO,
                "scheduled_weight": ZERO,
                "planned_to_date": ZERO,
                "delivered": ZERO,
            }
        st_sub = subject_totals[sid]
        st_sub["section_count"] += 1
        st_sub["total_weight"] += row["total_weight"]
        st_sub["scheduled_weight"] += row["scheduled_weight"]
        st_sub["planned_to_date"] += row["planned_to_date"]
        st_sub["delivered"] += row["delivered"]

    by_subject_summary: list[dict] = []
    for st_sub in subject_totals.values():
        pp = _pct(st_sub["planned_to_date"], st_sub["total_weight"])
        dp = _pct(st_sub["delivered"], st_sub["total_weight"])
        slip = (pp - dp).quantize(Decimal("0.01"))
        by_subject_summary.append(
            {
                **st_sub,
                "planned_pct": pp,
                "delivered_pct": dp,
                "slippage_pct": slip,
                "is_behind": slip > warning_threshold,
            }
        )

    # Weekly Planned vs Delivered progress (grouped by Monday week_start).
    week_weight_map: dict[date, dict] = defaultdict(
        lambda: {"planned_weight": ZERO, "delivered_weight": ZERO, "total_slots": 0, "delivered_slots": 0}
    )
    for row in alloc_base.values("schedule_slot__date").annotate(
        planned_w=Coalesce(Sum("allocated_weight"), ZERO),
        deliv_w=Coalesce(Sum("allocated_weight", filter=Q(is_delivered=True)), ZERO),
    ):
        ws = week_start_monday(row["schedule_slot__date"])
        week_weight_map[ws]["planned_weight"] += row["planned_w"]
        week_weight_map[ws]["delivered_weight"] += row["deliv_w"]

    slot_base = ScheduleSlot.objects.filter(
        semester=semester,
        section_id__in=sec_ids,
        subject_id__in=subj_ids,
        status__in=ACTIVE_TRACKED_STATUSES,
    )
    for row in slot_base.values("date").annotate(
        total_s=Count("id"),
        deliv_s=Count("id", filter=Q(status=ScheduleSlot.Status.DELIVERED)),
    ):
        ws = week_start_monday(row["date"])
        week_weight_map[ws]["total_slots"] += row["total_s"]
        week_weight_map[ws]["delivered_slots"] += row["deliv_s"]

    cal = AcademicCalendar.objects.filter(semester=semester).first()
    if cal is not None:
        first_ws = week_start_monday(cal.start_date)
        last_ws = week_start_monday(cal.end_date)
    elif week_weight_map:
        first_ws = min(week_weight_map.keys())
        last_ws = max(week_weight_map.keys())
    else:
        first_ws = last_ws = None

    by_week_rows: list[dict] = []
    if first_ws is not None and last_ws is not None:
        cur = first_ws
        w_num = 1
        cum_planned = ZERO
        cum_delivered = ZERO
        while cur <= last_ws:
            wdata = week_weight_map.get(cur, {"planned_weight": ZERO, "delivered_weight": ZERO, "total_slots": 0, "delivered_slots": 0})
            pw = wdata["planned_weight"]
            dw = wdata["delivered_weight"]
            cum_planned += pw
            cum_delivered += dw
            w_pct = _pct(dw, pw)
            cum_pp = _pct(cum_planned, overall_total)
            cum_dp = _pct(cum_delivered, overall_total)
            slip = (cum_pp - cum_dp).quantize(Decimal("0.01")) if cur <= cutoff else ZERO
            by_week_rows.append(
                {
                    "week_number": w_num,
                    "week_start": cur,
                    "week_end": cur + timedelta(days=4),
                    "total_slots": wdata["total_slots"],
                    "delivered_slots": wdata["delivered_slots"],
                    "planned_weight": pw,
                    "delivered_weight": dw,
                    "week_pct": w_pct,
                    "cum_planned": cum_planned,
                    "cum_delivered": cum_delivered,
                    "cum_planned_pct": cum_pp,
                    "cum_delivered_pct": cum_dp,
                    "slippage_pct": slip,
                    "is_past": cur <= cutoff,
                    "is_behind": cur <= cutoff and slip > warning_threshold,
                }
            )
            cur += timedelta(days=7)
            w_num += 1

    # FR-13 co-primary INTERNAL vs EXTERNAL delivery attribution.
    coprimary_qs = ScheduleSlot.objects.filter(
        semester=semester,
        section_id__in=sec_ids,
        subject_id__in=subj_ids,
        mentor_assignment_role__in=[
            ScheduleSlot.AssignmentRole.INTERNAL,
            ScheduleSlot.AssignmentRole.EXTERNAL,
        ],
    ).exclude(status=ScheduleSlot.Status.CANCELLED_BY_EVENT)
    coprimary_attribution = list(
        coprimary_qs.values("mentor_assignment_role", "assigned_mentor__full_name", "subject__code")
        .annotate(
            total_slots=Count("id"),
            delivered_slots=Count("id", filter=Q(status=ScheduleSlot.Status.DELIVERED)),
            delivered_weight=Coalesce(
                Sum("allocations__allocated_weight", filter=Q(allocations__is_delivered=True)),
                ZERO,
            ),
        )
        .order_by("subject__code", "mentor_assignment_role", "assigned_mentor__full_name")
    )

    overall_pp = _pct(overall_planned, overall_total)
    overall_dp = _pct(overall_delivered, overall_total)
    overall_slip = (overall_pp - overall_dp).quantize(Decimal("0.01"))

    return {
        "semester": semester,
        "as_of_date": cutoff,
        "warning_threshold_pct": warning_threshold,
        "overall": {
            "total_weight": overall_total,
            "planned_to_date": overall_planned,
            "delivered": overall_delivered,
            "planned_pct": overall_pp,
            "delivered_pct": overall_dp,
            "slippage_pct": overall_slip,
            "is_behind": overall_slip > warning_threshold,
        },
        "by_section": by_section_rows,
        "by_subject": by_subject_rows,
        "by_subject_summary": by_subject_summary,
        "by_week": by_week_rows,
        "by_module": by_module_rows,
        "coprimary_attribution": coprimary_attribution,
    }
