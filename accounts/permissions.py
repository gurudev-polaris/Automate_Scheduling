from functools import wraps

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseForbidden

from .models import User


def get_client_ip(request) -> str:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "")


def log_access_denied(request, reason: str = "Insufficient role permissions"):
    from operations.audit import record_audit_log

    user = request.user if getattr(request, "user", None) and request.user.is_authenticated else None
    record_audit_log(
        actor=user,
        action="ACCESS_DENIED",
        entity_type="HTTP_ENDPOINT",
        entity_id=request.path,
        old_value={},
        new_value={"method": request.method, "path": request.path},
        reason=reason,
        ip_address=get_client_ip(request),
    )


def user_has_any_role(user, allowed_roles) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    if user.role in allowed_roles:
        return True
    allowed_groups = {User.ROLE_GROUP_NAMES[r] for r in allowed_roles if r in User.ROLE_GROUP_NAMES}
    return user.groups.filter(name__in=allowed_groups).exists()


class RoleRequiredMixin(LoginRequiredMixin):
    allowed_roles: tuple[str, ...] = ()

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if self.allowed_roles and not user_has_any_role(request.user, self.allowed_roles):
            log_access_denied(
                request,
                reason=f"Role {request.user.role} denied; requires one of {list(self.allowed_roles)}",
            )
            return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
        return super().dispatch(request, *args, **kwargs)


def role_required(*allowed_roles):
    def decorator(view_func):
        @wraps(view_func)
        def wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                from django.contrib.auth.views import redirect_to_login

                return redirect_to_login(request.get_full_path())
            if allowed_roles and not user_has_any_role(request.user, allowed_roles):
                log_access_denied(
                    request,
                    reason=f"Role {request.user.role} denied; requires one of {list(allowed_roles)}",
                )
                return HttpResponseForbidden("403 Forbidden: insufficient permissions.")
            return view_func(request, *args, **kwargs)

        return wrapped

    return decorator


def require_service_role(actor, allowed_roles, entity_type: str, entity_id: str):
    """Service-layer RBAC guard raising PermissionDenied (and logging audit event)."""
    if not user_has_any_role(actor, allowed_roles):
        from operations.audit import record_audit_log

        record_audit_log(
            actor=actor if getattr(actor, "is_authenticated", False) else None,
            action="ACCESS_DENIED",
            entity_type=entity_type,
            entity_id=entity_id,
            old_value={},
            new_value={"required_roles": list(allowed_roles)},
            reason=f"Service access denied for role {getattr(actor, 'role', 'ANONYMOUS')}",
        )
        raise PermissionDenied("Insufficient role permissions.")
