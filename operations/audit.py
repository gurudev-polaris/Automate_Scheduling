from .models import AuditLog


def record_audit_log(
    *,
    actor=None,
    action: str,
    entity_type: str,
    entity_id: str = "",
    old_value=None,
    new_value=None,
    reason: str = "",
    ip_address: str = "",
) -> AuditLog:
    is_auth = actor is not None and getattr(actor, "is_authenticated", False)
    return AuditLog.objects.create(
        actor=actor if is_auth else None,
        actor_label=actor.get_username() if is_auth else "system",
        role=getattr(actor, "role", "SYSTEM") if is_auth else "SYSTEM",
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id),
        old_value=old_value if old_value is not None else {},
        new_value=new_value if new_value is not None else {},
        reason=reason,
        ip_address=ip_address,
    )
