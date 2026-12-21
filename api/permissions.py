from __future__ import annotations

from rest_framework.permissions import BasePermission

from accounts.models import User
from accounts.permissions import get_client_ip


def _log_api_denied(request, view, reason: str) -> None:
    from operations.audit import record_audit_log

    user = request.user if getattr(request, "user", None) and request.user.is_authenticated else None
    record_audit_log(
        actor=user,
        action="ACCESS_DENIED",
        entity_type="API_ENDPOINT",
        entity_id=request.path,
        old_value={},
        new_value={"method": request.method, "path": request.path, "view": view.__class__.__name__},
        reason=reason,
        ip_address=get_client_ip(request),
    )


class RolePermission(BasePermission):
    allowed_roles: tuple[str, ...] = ()

    def has_permission(self, request, view) -> bool:
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        if not self.allowed_roles or user.role in self.allowed_roles:
            return True
        _log_api_denied(
            request,
            view,
            reason=f"API role {user.role} denied; requires one of {list(self.allowed_roles)}",
        )
        return False


class IsAdminRole(RolePermission):
    allowed_roles = (User.Role.ADMIN,)


class IsOpsOrAdmin(RolePermission):
    allowed_roles = (User.Role.ADMIN, User.Role.ACADEMIC_OPS)


class IsStaffAcademic(RolePermission):
    allowed_roles = (User.Role.ADMIN, User.Role.ACADEMIC_OPS, User.Role.MENTOR)
