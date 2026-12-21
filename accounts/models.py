from django.contrib.auth.models import AbstractUser, Group
from django.db import models


class User(AbstractUser):
    class Role(models.TextChoices):
        ADMIN = "ADMIN", "Admin"
        ACADEMIC_OPS = "ACADEMIC_OPS", "Academic Ops"
        MENTOR = "MENTOR", "Mentor"
        STUDENT = "STUDENT", "Student"

    ROLE_GROUP_NAMES = {
        Role.ADMIN: "Admin",
        Role.ACADEMIC_OPS: "Academic Ops",
        Role.MENTOR: "Mentor",
        Role.STUDENT: "Student",
    }

    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        default=Role.STUDENT,
        db_index=True,
    )
    student_section = models.ForeignKey(
        "academics.Section",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="students",
    )

    def sync_role_group(self):
        """Ensure the user belongs exclusively to the Django Group matching `role`."""
        target_name = self.ROLE_GROUP_NAMES[self.role]
        all_role_names = list(self.ROLE_GROUP_NAMES.values())
        self.groups.remove(*self.groups.filter(name__in=all_role_names).exclude(name=target_name))
        group, _ = Group.objects.get_or_create(name=target_name)
        self.groups.add(group)

    def save(self, *args, **kwargs):
        if self.is_superuser and self.role != self.Role.ADMIN:
            self.role = self.Role.ADMIN
        super().save(*args, **kwargs)
        self.sync_role_group()

    @property
    def is_admin_role(self) -> bool:
        return self.is_superuser or self.role == self.Role.ADMIN

    @property
    def is_ops_or_admin(self) -> bool:
        return self.is_superuser or self.role in {self.Role.ADMIN, self.Role.ACADEMIC_OPS}

    def __str__(self) -> str:
        return f"{self.username} ({self.get_role_display()})"
