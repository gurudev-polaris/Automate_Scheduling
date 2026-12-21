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
    """Flat print-inspired spreadsheet cell classes matching the manual time chart."""
    if slot.status == "CANCELLED_BY_EVENT":
        return "subj-cancelled"
    if slot.status == "EVENT":
        return "subj-event"
    if slot.status == "MERGED":
        return "subj-merged"
    if not slot.subject_id:
        return "subj-event"

    key = f"{slot.subject.code} {slot.subject.name}".lower()
    if "dsa" in key or "data structure" in key or "algorithm" in key or "cs201" in key:
        return "subj-dsa"
    if "full stack" in key or "fullstack" in key or "web" in key:
        return "subj-fs"
    if "system design" in key or "operating system" in key or "cs202" in key:
        return "subj-sd"
    if "dbms" in key or "database" in key or "cs203" in key:
        return "subj-dbms"
    if "gen" in key or "ai" in key or "ml" in key or "ai301" in key:
        return "subj-ai"
    if "english" in key or "comm" in key or "discrete" in key or "ma201" in key:
        return "subj-white"
    return _SUBJECT_CLASSES[sum(ord(ch) for ch in slot.subject.code) % len(_SUBJECT_CLASSES)]
