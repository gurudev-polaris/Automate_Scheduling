from django.contrib.auth.models import Group
from django.db.models.signals import post_migrate
from django.dispatch import receiver

from .models import User


@receiver(post_migrate)
def ensure_rbac_groups(sender, **kwargs):
    if sender.name != "accounts":
        return
    for group_name in User.ROLE_GROUP_NAMES.values():
        Group.objects.get_or_create(name=group_name)
