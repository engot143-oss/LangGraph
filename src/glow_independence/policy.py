from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

from .models import TaskSpec


@dataclass(frozen=True)
class VerifiedAuthorization:
    status: str
    source: str
    evidence_id: str
    action_digest: str
    expires_at: str


class PolicyGate(Protocol):
    def authorize(self, task: TaskSpec, action_digest: str) -> VerifiedAuthorization: ...


class DenyAllPolicyGate:
    """Default production behavior until a verified AVA adapter is connected."""

    def authorize(self, task: TaskSpec, action_digest: str) -> VerifiedAuthorization:
        raise PermissionError("no verified AVA policy adapter is configured; execution denied")


def authorization_is_current(authorization: VerifiedAuthorization, expected_digest: str) -> bool:
    if authorization.status != "AUTHORIZED" or not authorization.source or not authorization.evidence_id:
        return False
    if authorization.action_digest != expected_digest:
        return False
    try:
        expires = datetime.fromisoformat(authorization.expires_at)
    except ValueError:
        return False
    if expires.tzinfo is None:
        return False
    return expires.astimezone(timezone.utc) > datetime.now(timezone.utc)
