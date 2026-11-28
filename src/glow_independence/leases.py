from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import sqlite3
from pathlib import PurePosixPath
from typing import Callable, Protocol
from uuid import uuid4

from .models import TaskStatus
from .registry import TaskRegistry


class LeaseDenied(PermissionError):
    """A lease or operation failed a fail-closed authorization check."""


@dataclass(frozen=True)
class PolicyEnvelope:
    """Snapshot returned by an explicitly trusted policy provider.

    This value is not itself proof of cryptographic verification. The provider
    supplied to LeaseAuthority is responsible for that trust decision.
    """

    policy_version: str
    scope_digest: str
    allowed_capabilities: frozenset[str]
    expires_at: datetime
    source: str
    evidence_id: str


@dataclass(frozen=True)
class TaskLease:
    lease_id: str
    task_id: str
    scope_digest: str
    policy_version: str
    capabilities: frozenset[str]
    issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class OperationReservation:
    operation_id: str
    created: bool


class PolicyProvider(Protocol):
    def get_envelope(self, task_id: str) -> PolicyEnvelope: ...


def _aware_utc(value: datetime, label: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise LeaseDenied(f"{label} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


class LeaseAuthority:
    SUPPORTED_CAPABILITIES = frozenset({"read_repo"})

    """Local lease enforcement backed by the TaskRegistry SQLite database.

    No graph, tool, model, or external dispatch integration is performed here.
    """

    def __init__(
        self,
        registry: TaskRegistry,
        policy_provider: PolicyProvider,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.registry = registry
        self.policy_provider = policy_provider
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.conn = registry.conn
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS task_leases(
            lease_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES tasks(task_id),
            scope_digest TEXT NOT NULL,
            policy_version TEXT NOT NULL,
            capabilities_json TEXT NOT NULL,
            issued_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('ACTIVE','REVOKED','EXPIRED'))
        );
        CREATE TABLE IF NOT EXISTS lease_operations(
            operation_id TEXT PRIMARY KEY,
            lease_id TEXT NOT NULL REFERENCES task_leases(lease_id),
            task_id TEXT NOT NULL REFERENCES tasks(task_id),
            capability TEXT NOT NULL,
            target TEXT NOT NULL,
            arguments_digest TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('RESERVED','DISPATCHING','CANCELLED')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS lease_operations_by_lease
            ON lease_operations(lease_id, state);
        """)

    def _now(self) -> datetime:
        return _aware_utc(self.clock(), "clock value")

    @staticmethod
    def _decode_lease(row: sqlite3.Row) -> TaskLease:
        return TaskLease(
            lease_id=row["lease_id"],
            task_id=row["task_id"],
            scope_digest=row["scope_digest"],
            policy_version=row["policy_version"],
            capabilities=frozenset(json.loads(row["capabilities_json"])),
            issued_at=datetime.fromisoformat(row["issued_at"]).astimezone(timezone.utc),
            expires_at=datetime.fromisoformat(row["expires_at"]).astimezone(timezone.utc),
        )

    def _task_matches_lease(self, lease: sqlite3.Row, *, dispatchable: bool) -> bool:
        task = self.conn.execute(
            "SELECT state,spec_json FROM tasks WHERE task_id=?", (lease["task_id"],)
        ).fetchone()
        if task is None:
            return False
        allowed_states = {TaskStatus.APPROVED.value, TaskStatus.IN_PROGRESS.value}
        if dispatchable and task["state"] not in allowed_states:
            return False
        try:
            spec = json.loads(task["spec_json"])
        except (TypeError, json.JSONDecodeError):
            return False
        return spec.get("scope_digest") == lease["scope_digest"]

    def _current_envelope(self, task_id: str) -> PolicyEnvelope | None:
        try:
            envelope = self.policy_provider.get_envelope(task_id)
            expiry = _aware_utc(envelope.expires_at, "policy expiry")
            if (
                not isinstance(envelope.policy_version, str)
                or not envelope.policy_version.strip()
                or not isinstance(envelope.scope_digest, str)
                or not isinstance(envelope.allowed_capabilities, (set, frozenset))
                or any(not isinstance(cap, str) or not cap.strip() for cap in envelope.allowed_capabilities)
                or not isinstance(envelope.source, str)
                or not envelope.source.strip()
                or not isinstance(envelope.evidence_id, str)
                or not envelope.evidence_id.strip()
                or expiry <= self._now()
            ):
                return None
            return envelope
        except Exception:
            return None

    @staticmethod
    def _target_in_scope(target: str, allowed_paths: object) -> bool:
        if (
            not isinstance(target, str)
            or not target
            or "\\" in target
            or ":" in target
        ):
            return False
        path = PurePosixPath(target)
        if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
            return False
        if not isinstance(allowed_paths, list) or not allowed_paths:
            return False
        for item in allowed_paths:
            if not isinstance(item, str) or not item or "\\" in item or ":" in item:
                continue
            root = PurePosixPath(item)
            if root.is_absolute() or any(part in {"", ".", ".."} for part in root.parts):
                continue
            if path == root or root in path.parents:
                return True
        return False

    def issue_lease(
        self,
        task_id: str,
        *,
        scope_digest: str,
        capabilities: set[str] | frozenset[str],
        expires_at: datetime,
    ) -> TaskLease:
        now = self._now()
        requested_expiry = _aware_utc(expires_at, "lease expiry")
        try:
            task = self.registry.get_task(task_id)
        except Exception as exc:
            raise LeaseDenied("lease task does not exist") from exc
        spec = task["spec"]
        if (
            task["state"] not in {TaskStatus.APPROVED.value, TaskStatus.IN_PROGRESS.value}
            or not isinstance(spec.get("scope_digest"), str)
            or spec.get("scope_digest") != scope_digest
            or not isinstance(spec.get("source_identity"), str)
            or not spec.get("source_identity").strip()
            or not isinstance(spec.get("allowed_paths"), list)
            or not spec.get("allowed_paths")
        ):
            raise LeaseDenied("lease is not bound to the persisted approved task scope")

        envelope = self._current_envelope(task_id)
        if envelope is None or envelope.scope_digest != scope_digest:
            raise LeaseDenied("trusted policy envelope is stale or invalid")

        try:
            requested = frozenset(capabilities)
        except TypeError as exc:
            raise LeaseDenied("lease capabilities must be an iterable of names") from exc
        if not requested or any(not isinstance(item, str) or not item.strip() for item in requested):
            raise LeaseDenied("lease capabilities must be a nonempty set of names")
        if not requested.issubset(envelope.allowed_capabilities):
            raise LeaseDenied("requested capability exceeds the policy envelope")
        if not requested.issubset(self.SUPPORTED_CAPABILITIES):
            raise LeaseDenied("capability has no enforced action binding in this slice")
        envelope_expiry = _aware_utc(envelope.expires_at, "policy expiry")
        if requested_expiry <= now or requested_expiry > envelope_expiry:
            raise LeaseDenied("lease expiry exceeds its valid policy window")

        lease_id = str(uuid4())
        with self.conn:
            self.conn.execute(
                "INSERT INTO task_leases VALUES(?,?,?,?,?,?,?,'ACTIVE')",
                (
                    lease_id,
                    task_id,
                    scope_digest,
                    envelope.policy_version,
                    json.dumps(sorted(requested), separators=(",", ":")),
                    now.isoformat(),
                    requested_expiry.isoformat(),
                ),
            )
        return TaskLease(
            lease_id=lease_id,
            task_id=task_id,
            scope_digest=scope_digest,
            policy_version=envelope.policy_version,
            capabilities=requested,
            issued_at=now,
            expires_at=requested_expiry,
        )

    def reserve_operation(
        self,
        lease_id: str,
        *,
        operation_id: str,
        capability: str,
        target: str,
        arguments_digest: str,
    ) -> OperationReservation:
        if not all(isinstance(value, str) and value.strip() for value in (
            lease_id, operation_id, capability, target, arguments_digest
        )):
            raise LeaseDenied("operation binding fields must be nonempty strings")
        now = self._now()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            lease = self.conn.execute(
                "SELECT * FROM task_leases WHERE lease_id=?", (lease_id,)
            ).fetchone()
            if lease is None:
                raise LeaseDenied("unknown lease")
            existing = self.conn.execute(
                "SELECT * FROM lease_operations WHERE operation_id=?", (operation_id,)
            ).fetchone()
            expected_binding = (lease_id, lease["task_id"], capability, target, arguments_digest)
            if existing is not None:
                actual_binding = (
                    existing["lease_id"], existing["task_id"], existing["capability"],
                    existing["target"], existing["arguments_digest"],
                )
                if actual_binding != expected_binding:
                    raise LeaseDenied("operation id is already bound to a different request")
                self.conn.commit()
                return OperationReservation(operation_id, False)

            if lease["state"] != "ACTIVE" or datetime.fromisoformat(lease["expires_at"]).astimezone(timezone.utc) <= now:
                raise LeaseDenied("lease is revoked or expired")
            if not self._task_matches_lease(lease, dispatchable=True):
                raise LeaseDenied("task is no longer approved for this scope")
            if capability not in json.loads(lease["capabilities_json"]):
                raise LeaseDenied("capability is outside the lease")
            spec = self.registry.get_task(lease["task_id"])["spec"]
            if not self._target_in_scope(target, spec.get("allowed_paths")):
                raise LeaseDenied("operation target is outside the task's allowed paths")
            self.conn.execute(
                "INSERT INTO lease_operations VALUES(?,?,?,?,?,?, 'RESERVED',?,?)",
                (
                    operation_id, lease_id, lease["task_id"], capability, target,
                    arguments_digest, now.isoformat(), now.isoformat(),
                ),
            )
            self.conn.commit()
            return OperationReservation(operation_id, True)
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    def claim_dispatch(self, lease_id: str, operation_id: str) -> bool:
        """Claim a local dispatch slot once after rechecking lease, policy, and task.

        This durable claim is not an external-action authorization guarantee:
        a future dispatcher must enforce the same policy at its action boundary.
        No external dispatcher is wired into this slice.
        """
        now = self._now()
        envelope = self._current_envelope(
            (self.conn.execute("SELECT task_id FROM task_leases WHERE lease_id=?", (lease_id,)).fetchone() or {"task_id": ""})["task_id"]
        )
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            lease = self.conn.execute(
                "SELECT * FROM task_leases WHERE lease_id=?", (lease_id,)
            ).fetchone()
            operation = self.conn.execute(
                "SELECT * FROM lease_operations WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if lease is None or operation is None or operation["lease_id"] != lease_id:
                raise LeaseDenied("lease or reserved operation is missing")
            lease_expiry = datetime.fromisoformat(lease["expires_at"]).astimezone(timezone.utc)
            policy_valid = (
                envelope is not None
                and envelope.scope_digest == lease["scope_digest"]
                and envelope.policy_version == lease["policy_version"]
                and operation["capability"] in envelope.allowed_capabilities
                and operation["capability"] in json.loads(lease["capabilities_json"])
            )
            task_valid = self._task_matches_lease(lease, dispatchable=True)
            if lease["state"] != "ACTIVE" or lease_expiry <= now or not policy_valid or not task_valid:
                self.conn.execute(
                    "UPDATE lease_operations SET state='CANCELLED',updated_at=? "
                    "WHERE operation_id=? AND state='RESERVED'",
                    (now.isoformat(), operation_id),
                )
                if lease["state"] == "ACTIVE" and (lease_expiry <= now or not policy_valid):
                    self.conn.execute(
                        "UPDATE task_leases SET state=? WHERE lease_id=? AND state='ACTIVE'",
                        ("EXPIRED" if lease_expiry <= now else "REVOKED", lease_id),
                    )
                    self.conn.execute(
                        "UPDATE lease_operations SET state='CANCELLED',updated_at=? "
                        "WHERE lease_id=? AND state='RESERVED'",
                        (now.isoformat(), lease_id),
                    )
                self.conn.commit()
                return False
            if operation["state"] != "RESERVED":
                self.conn.commit()
                return False
            cur = self.conn.execute(
                "UPDATE lease_operations SET state='DISPATCHING',updated_at=? "
                "WHERE operation_id=? AND lease_id=? AND state='RESERVED'",
                (now.isoformat(), operation_id, lease_id),
            )
            self.conn.commit()
            return cur.rowcount == 1
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    def revoke(self, lease_id: str) -> bool:
        """Revoke a lease and cancel its operations that have not been claimed."""
        now = self._now()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT state FROM task_leases WHERE lease_id=?", (lease_id,)
            ).fetchone()
            if row is None:
                raise LeaseDenied("unknown lease")
            if row["state"] != "ACTIVE":
                self.conn.commit()
                return False
            self.conn.execute(
                "UPDATE task_leases SET state='REVOKED' WHERE lease_id=? AND state='ACTIVE'",
                (lease_id,),
            )
            self.conn.execute(
                "UPDATE lease_operations SET state='CANCELLED',updated_at=? "
                "WHERE lease_id=? AND state='RESERVED'",
                (now.isoformat(), lease_id),
            )
            self.conn.commit()
            return True
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise
