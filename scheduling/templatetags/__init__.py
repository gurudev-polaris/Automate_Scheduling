from django import template

from scheduling.presenters import STATUS_BADGE

register = template.Library()


@register.filter
def badge(status):
    return STATUS_BADGE.get(status, "bg-white ring-slate-200")


@register.filter
def dict_get(mapping, key):
    if not mapping:
        return ""
    return mapping.get(key, "")
