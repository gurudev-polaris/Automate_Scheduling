"""Deliver queued webhook outbox rows with HMAC signatures and bounded retries."""

from __future__ import annotations

import hashlib
import hmac
import json
import urllib.error
import urllib.request
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from operations.models import WebhookDelivery

MAX_ATTEMPTS = 5
TIMEOUT_SECONDS = 5


def sign_payload(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def dispatch_pending_webhooks(*, now=None, limit: int = 50) -> dict:
    current = now or timezone.now()
    due = list(
        WebhookDelivery.objects.filter(status=WebhookDelivery.Status.PENDING)
        .filter(models_q_due(current))
        .select_related("endpoint")
        .order_by("created_at")[:limit]
    )
    sent = 0
    failed = 0
    retried = 0
    for delivery in due:
        outcome = _deliver_one(delivery, current)
        if outcome == "sent":
            sent += 1
        elif outcome == "failed":
            failed += 1
        else:
            retried += 1
    return {"sent": sent, "failed": failed, "retried": retried, "considered": len(due)}


def models_q_due(current):
    from django.db.models import Q

    return Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=current)


def _deliver_one(delivery: WebhookDelivery, current) -> str:
    endpoint = delivery.endpoint
    if not endpoint.is_active:
        delivery.status = WebhookDelivery.Status.FAILED
        delivery.last_error = "Endpoint is inactive."
        delivery.save(update_fields=["status", "last_error"])
        return "failed"

    body = json.dumps(delivery.payload, default=str, separators=(",", ":")).encode("utf-8")
    signature = sign_payload(endpoint.secret, body)
    request = urllib.request.Request(
        endpoint.target_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "schedule-engine/0.1",
            "X-Schedule-Event": delivery.event_type,
            "X-Schedule-Signature": signature,
        },
        method="POST",
    )
    error_text = ""
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            status_code = getattr(response, "status", 200)
            response.read()
        if 200 <= status_code < 300:
            with transaction.atomic():
                delivery.status = WebhookDelivery.Status.SENT
                delivery.attempts += 1
                delivery.last_error = ""
                delivery.next_retry_at = None
                delivery.save(update_fields=["status", "attempts", "last_error", "next_retry_at"])
            return "sent"
        error_text = f"HTTP {status_code}"
    except urllib.error.HTTPError as exc:
        error_text = f"HTTP {exc.code}: {exc.read()[:300]!r}"
    except Exception as exc:  # network, timeout, DNS
        error_text = str(exc)[:500]

    delivery.attempts += 1
    delivery.last_error = error_text
    if delivery.attempts >= MAX_ATTEMPTS:
        delivery.status = WebhookDelivery.Status.FAILED
        delivery.next_retry_at = None
        outcome = "failed"
    else:
        delivery.next_retry_at = current + timedelta(minutes=2**delivery.attempts)
        outcome = "retried"
    delivery.save(update_fields=["status", "attempts", "last_error", "next_retry_at"])
    return outcome
