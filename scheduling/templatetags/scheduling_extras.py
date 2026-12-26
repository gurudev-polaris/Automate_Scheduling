from django import template

from scheduling.presenters import STATUS_BADGE

register = template.Library()

_SUBJECT_CLASSES = [
    "subj-dsa",
    "subj-fs",
    "subj-sd",
    "subj-dbms",
    "subj-ai",
    "subj-white",
    "subj-rose",
    "subj-slate",
]


@register.filter
def badge(status):
    return STATUS_BADGE.get(status, "bg-white ring-zinc-200")


@register.filter
def dict_get(mapping, key):
    if not mapping:
        return ""
    return mapping.get(key, "")


@register.filter
def subject_block_class(slot):
    """Color timetable cells deterministically by assigned mentor (keeping status fills distinct)."""
    if slot.status == "CANCELLED_BY_EVENT":
        return "subj-cancelled"
    if slot.status == "FREE":
        return "subj-free"
    if slot.status == "EVENT":
        return "subj-event"
    if slot.status == "MERGED":
        return "subj-merged"
    if not slot.subject_id:
        return "subj-event"
    if slot.assigned_mentor_id:
        idx = getattr(slot, "mentor_color_idx", None)
        if idx is None:
            idx = slot.assigned_mentor_id
        return f"mentor-c{idx % 16}"
    if slot.status == "PENDING_SPLIT":
        return "mentor-c14"
    return _SUBJECT_CLASSES[sum(ord(ch) for ch in slot.subject.code) % len(_SUBJECT_CLASSES)]
