"""Structured audit events for authentication and privileged actions."""

from __future__ import annotations

import logging
from typing import Any

from filmoteka.infrastructure.logging_config import redact_mapping


def audit_event(
    event_type: str,
    action: str,
    *,
    actor_id: int | None = None,
    target_type: str | None = None,
    target_id: int | None = None,
    result: str = "success",
    ip_address: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Emit one audit log record without secrets."""
    fields: dict[str, Any] = {
        "event_type": event_type,
        "action": action,
        "result": result,
        "actor_id": actor_id,
    }
    if target_type is not None:
        fields["target_type"] = target_type
    if target_id is not None:
        fields["object_id"] = target_id
    if ip_address is not None:
        fields["ip_address"] = ip_address
    if details:
        fields["details"] = redact_mapping(details)
    logger = logging.getLogger("filmoteka.audit")
    # Alembic's fileConfig(disable_existing_loggers=True) may disable loggers
    # created earlier in the same process (tests, dev); audit must stay alive.
    logger.disabled = False
    logger.info(
        "%s %s: %s", event_type, action, result,
        extra={"extra_fields": fields},
    )
