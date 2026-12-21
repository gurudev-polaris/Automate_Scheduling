from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from .models import User


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    list_display = ("username", "email", "role", "student_section", "is_active", "is_staff")
    list_filter = ("role", "is_active", "is_staff")
    fieldsets = BaseUserAdmin.fieldsets + (
        ("Academic RBAC", {"fields": ("role", "student_section")}),
    )
    add_fieldsets = BaseUserAdmin.add_fieldsets + (
        ("Academic RBAC", {"fields": ("role", "student_section")}),
    )
