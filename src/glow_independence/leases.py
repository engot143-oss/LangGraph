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
    max_tool_calls: int = 0


@dataclass(frozen=True)
class TaskLease:
    lease_id: str
    task_id: str
    scope_digest: str
    policy_version: str
    capabilities: frozenset[str]
    issued_at: datetime
    expires_at: datetime
    max_tool_calls: int
    parent_lease_id: str | None = None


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
    """Local lease enforcement backed by the TaskRegistry SQLite database.

    No graph, tool, model, or external dispatch integration is performed here.
    """

    SUPPORTED_CAPABILITIES = frozenset({"read_repo"})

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
            state TEXT NOT NULL CHECK(state IN ('ACTIVE','REVOKED','EXPIRED')),
            parent_lease_id TEXT,
            max_tool_calls INTEGER NOT NULL DEFAULT 0,
            used_tool_calls INTEGER NOT NULL DEFAULT 0,
            child_allocated_tool_calls INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS lease_operations(
            operation_id TEXT PRIMARY KEY,
            lease_id TEXT NOT NULL REFERENCES task_leases(lease_id),
            task_id TEXT NOT NULL REFERENCES tasks(task_id),
            capability TEXT NOT NULL,
            target TEXT NOT NULL,
            arguments_digest TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('RESERVED','DISPATCHING','SUCCEEDED','FAILED','UNKNOWN','CANCELLED')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            outcome_json TEXT,
            interruption_reason TEXT
        );
        CREATE INDEX IF NOT EXISTS lease_operations_by_lease
            ON lease_operations(lease_id, state);
        """)
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        """Apply lease-table upgrades in one recoverable SQLite transaction."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            lease_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(task_leases)")}
            for name, declaration in (
                ("parent_lease_id", "TEXT"),
                ("max_tool_calls", "INTEGER NOT NULL DEFAULT 0"),
                ("used_tool_calls", "INTEGER NOT NULL DEFAULT 0"),
                ("child_allocated_tool_calls", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in lease_columns:
                    self.conn.execute(f"ALTER TABLE task_leases ADD COLUMN {name} {declaration}")

            operation_sql = self.conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='lease_operations'"
            ).fetchone()["sql"]
            operation_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(lease_operations)")}
            if "'UNKNOWN'" not in operation_sql or "outcome_json" not in operation_columns or "interruption_reason" not in operation_columns:
                self.conn.execute("DROP INDEX IF EXISTS lease_operations_by_lease")
                self.conn.execute("ALTER TABLE lease_operations RENAME TO lease_operations_legacy")
                self.conn.execute("""
                    CREATE TABLE lease_operations(
                        operation_id TEXT PRIMARY KEY,
                        lease_id TEXT NOT NULL REFERENCES task_leases(lease_id),
                        task_id TEXT NOT NULL REFERENCES tasks(task_id),
                        capability TEXT NOT NULL,
                        target TEXT NOT NULL,
                        arguments_digest TEXT NOT NULL,
                        state TEXT NOT NULL CHECK(state IN (
                            'RESERVED','DISPATCHING','SUCCEEDED','FAILED','UNKNOWN','CANCELLED'
                        )),
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        outcome_json TEXT,
                        interruption_reason TEXT
                    )
                """)
                self.conn.execute("""
                    INSERT INTO lease_operations(
                        operation_id,lease_id,task_id,capability,target,arguments_digest,state,created_at,updated_at
                    )
                    SELECT operation_id,lease_id,task_id,capability,target,arguments_digest,state,created_at,updated_at
                    FROM lease_operations_legacy
                """)
                self.conn.execute("DROP TABLE lease_operations_legacy")
                self.conn.execute(
                    "CREATE INDEX lease_operations_by_lease ON lease_operations(lease_id,state)"
                )
            self.conn.commit()
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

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
            max_tool_calls=row["max_tool_calls"],
            parent_lease_id=row["parent_lease_id"],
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
                or isinstance(envelope.max_tool_calls, bool)
                or not isinstance(envelope.max_tool_calls, int)
                or envelope.max_tool_calls < 0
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
        max_tool_calls: int,
    ) -> TaskLease:
        now = self._now()
        requested_expiry = _aware_utc(expires_at, "lease expiry")
        if isinstance(max_tool_calls, bool) or not isinstance(max_tool_calls, int) or max_tool_calls <= 0:
            raise LeaseDenied("lease must have a positive integer tool-call budget")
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
        if max_tool_calls > envelope.max_tool_calls:
            raise LeaseDenied("lease tool-call budget exceeds the policy envelope")

        lease_id = str(uuid4())
        with self.conn:
            self.conn.execute(
                "INSERT INTO task_leases(lease_id,task_id,scope_digest,policy_version,capabilities_json,"
                "issued_at,expires_at,state,parent_lease_id,max_tool_calls,used_tool_calls,child_allocated_tool_calls) "
                "VALUES(?,?,?,?,?,?,?,'ACTIVE',NULL,?,0,0)",
                (
                    lease_id, task_id, scope_digest, envelope.policy_version,
                    json.dumps(sorted(requested), separators=(",", ":")),
                    now.isoformat(), requested_expiry.isoformat(), max_tool_calls,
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
            max_tool_calls=max_tool_calls,
            parent_lease_id=None,
        )

    def remaining_tool_calls(self, lease_id: str) -> int:
        row = self.conn.execute(
            "SELECT max_tool_calls-used_tool_calls-child_allocated_tool_calls AS remaining "
            "FROM task_leases WHERE lease_id=?",
            (lease_id,),
        ).fetchone()
        if row is None:
            raise LeaseDenied("unknown lease")
        return int(row["remaining"])

    def issue_child_lease(
        self,
        parent_lease_id: str,
        *,
        capabilities: set[str] | frozenset[str],
        scope_digest: str,
        expires_at: datetime,
        max_tool_calls: int,
    ) -> TaskLease:
        now = self._now()
        child_expiry = _aware_utc(expires_at, "child lease expiry")
        if isinstance(max_tool_calls, bool) or not isinstance(max_tool_calls, int) or max_tool_calls <= 0:
            raise LeaseDenied("child lease must have a positive integer tool-call budget")
        try:
            requested = frozenset(capabilities)
        except TypeError as exc:
            raise LeaseDenied("child capabilities must be an iterable of names") from exc
        if not requested or any(not isinstance(cap, str) or not cap.strip() for cap in requested):
            raise LeaseDenied("child capabilities must be a nonempty set of names")

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            parent = self.conn.execute(
                "SELECT * FROM task_leases WHERE lease_id=?", (parent_lease_id,)
            ).fetchone()
            if parent is None:
                raise LeaseDenied("unknown parent lease")
            parent_expiry = datetime.fromisoformat(parent["expires_at"]).astimezone(timezone.utc)
            if (
                parent["state"] != "ACTIVE"
                or parent_expiry <= now
                or child_expiry <= now
                or child_expiry > parent_expiry
                or scope_digest != parent["scope_digest"]
                or not self._task_matches_lease(parent, dispatchable=True)
            ):
                raise LeaseDenied("child lease exceeds or outlives the active parent scope")
            parent_caps = frozenset(json.loads(parent["capabilities_json"]))
            envelope = self._current_envelope(parent["task_id"])
            if (
                envelope is None
                or envelope.policy_version != parent["policy_version"]
                or envelope.scope_digest != scope_digest
                or not requested.issubset(parent_caps)
                or not requested.issubset(envelope.allowed_capabilities)
                or not requested.issubset(self.SUPPORTED_CAPABILITIES)
                or child_expiry > _aware_utc(envelope.expires_at, "policy expiry")
                or max_tool_calls > envelope.max_tool_calls
            ):
                raise LeaseDenied("child capability, policy, or expiry exceeds parent authority")
            reserve = self.conn.execute(
                "UPDATE task_leases SET child_allocated_tool_calls=child_allocated_tool_calls+? "
                "WHERE lease_id=? AND state='ACTIVE' "
                "AND max_tool_calls-used_tool_calls-child_allocated_tool_calls>=?",
                (max_tool_calls, parent_lease_id, max_tool_calls),
            )
            if reserve.rowcount != 1:
                raise LeaseDenied("parent has insufficient unallocated tool-call budget")

            lease_id = str(uuid4())
            self.conn.execute(
                "INSERT INTO task_leases(lease_id,task_id,scope_digest,policy_version,capabilities_json,"
                "issued_at,expires_at,state,parent_lease_id,max_tool_calls,used_tool_calls,child_allocated_tool_calls) "
                "VALUES(?,?,?,?,?,?,?,'ACTIVE',?,?,0,0)",
                (
                    lease_id, parent["task_id"], scope_digest, parent["policy_version"],
                    json.dumps(sorted(requested), separators=(",", ":")),
                    now.isoformat(), child_expiry.isoformat(), parent_lease_id, max_tool_calls,
                ),
            )
            self.conn.commit()
            return TaskLease(
                lease_id=lease_id,
                task_id=parent["task_id"],
                scope_digest=scope_digest,
                policy_version=parent["policy_version"],
                capabilities=requested,
                issued_at=now,
                expires_at=child_expiry,
                max_tool_calls=max_tool_calls,
                parent_lease_id=parent_lease_id,
            )
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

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
            if lease["max_tool_calls"] - lease["used_tool_calls"] - lease["child_allocated_tool_calls"] <= 0:
                raise LeaseDenied("lease tool-call budget is exhausted")
            self.conn.execute(
                "INSERT INTO lease_operations(operation_id,lease_id,task_id,capability,target,arguments_digest,"
                "state,created_at,updated_at) VALUES(?,?,?,?,?,?,'RESERVED',?,?)",
                (
                    operation_id, lease_id, lease["task_id"], capability, target,
                    arguments_digest, now.isoformat(), now.isoformat(),
                ),
            )
            self.conn.execute(
                "UPDATE task_leases SET used_tool_calls=used_tool_calls+1 WHERE lease_id=?",
                (lease_id,),
            )
            self.conn.commit()
            return OperationReservation(operation_id, True)
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    def _revoke_tree_in_transaction(
        self,
        lease_id: str,
        now: datetime,
        reason: str,
        *,
        root_state: str = "REVOKED",
    ) -> int:
        rows = self.conn.execute(
            "WITH RECURSIVE lease_tree(lease_id) AS ("
            "SELECT lease_id FROM task_leases WHERE lease_id=? "
            "UNION SELECT child.lease_id FROM task_leases child "
            "JOIN lease_tree parent ON child.parent_lease_id=parent.lease_id) "
            "SELECT lease_id FROM lease_tree",
            (lease_id,),
        ).fetchall()
        ids = [row["lease_id"] for row in rows]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        active_count = int(self.conn.execute(
            f"SELECT COUNT(*) FROM task_leases WHERE lease_id IN ({placeholders}) AND state='ACTIVE'",
            ids,
        ).fetchone()[0])
        self.conn.execute(
            f"UPDATE task_leases SET state='REVOKED' WHERE lease_id IN ({placeholders}) AND state='ACTIVE'",
            ids,
        )
        if root_state == "EXPIRED":
            self.conn.execute(
                "UPDATE task_leases SET state='EXPIRED' WHERE lease_id=? AND state='REVOKED'",
                (lease_id,),
            )
        self.conn.execute(
            f"UPDATE lease_operations SET state='CANCELLED',updated_at=? "
            f"WHERE lease_id IN ({placeholders}) AND state='RESERVED'",
            [now.isoformat(), *ids],
        )
        self.conn.execute(
            f"UPDATE lease_operations SET state='UNKNOWN',interruption_reason=?,updated_at=? "
            f"WHERE lease_id IN ({placeholders}) AND state='DISPATCHING'",
            [reason, now.isoformat(), *ids],
        )
        return active_count

    def _lease_tree_root_in_transaction(self, lease_id: str) -> str:
        current = lease_id
        seen: set[str] = set()
        while True:
            if current in seen:
                raise LeaseDenied("lease hierarchy contains a cycle")
            seen.add(current)
            row = self.conn.execute(
                "SELECT parent_lease_id FROM task_leases WHERE lease_id=?", (current,)
            ).fetchone()
            if row is None:
                raise LeaseDenied("lease hierarchy is incomplete")
            parent_id = row["parent_lease_id"]
            if parent_id is None:
                return current
            current = parent_id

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
                if lease_expiry <= now:
                    reason = "lease tree expired before dispatch"
                    target_lease_id = lease_id
                    root_state = "EXPIRED"
                elif not policy_valid:
                    reason = "policy version or capability changed before dispatch"
                    target_lease_id = self._lease_tree_root_in_transaction(lease_id)
                    root_state = "REVOKED"
                elif not task_valid:
                    reason = "task left an authorized state before dispatch"
                    target_lease_id = self._lease_tree_root_in_transaction(lease_id)
                    root_state = "REVOKED"
                else:
                    reason = "ancestor lease already revoked"
                    target_lease_id = self._lease_tree_root_in_transaction(lease_id)
                    root_state = "REVOKED"
                self._revoke_tree_in_transaction(
                    target_lease_id, now, reason, root_state=root_state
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

    def mark_operation_unknown(self, lease_id: str, operation_id: str, *, reason: str) -> None:
        if not isinstance(reason, str) or not reason.strip():
            raise LeaseDenied("UNKNOWN transition requires an interruption reason")
        now = self._now()
        with self.conn:
            cur = self.conn.execute(
                "UPDATE lease_operations SET state='UNKNOWN',interruption_reason=?,updated_at=? "
                "WHERE operation_id=? AND lease_id=? AND state='DISPATCHING'",
                (reason.strip(), now.isoformat(), operation_id, lease_id),
            )
            if cur.rowcount != 1:
                raise LeaseDenied("only a claimed operation can be marked UNKNOWN")

    def record_operation_result(self, lease_id: str, operation_id: str, *, outcome: str) -> None:
        if outcome not in {"SUCCEEDED", "FAILED"}:
            raise LeaseDenied("operation result must be SUCCEEDED or FAILED")
        now = self._now()
        with self.conn:
            cur = self.conn.execute(
                "UPDATE lease_operations SET state=?,outcome_json=?,updated_at=? "
                "WHERE operation_id=? AND lease_id=? AND state='DISPATCHING'",
                (outcome, json.dumps({"outcome": outcome}, sort_keys=True), now.isoformat(), operation_id, lease_id),
            )
            if cur.rowcount != 1:
                raise LeaseDenied("operation is not dispatching; UNKNOWN and terminal results cannot be overwritten")

    def revoke(self, lease_id: str) -> bool:
        """Revoke the lease tree; cancel queued work and mark in-flight work UNKNOWN."""
        now = self._now()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            exists = self.conn.execute(
                "SELECT 1 FROM task_leases WHERE lease_id=?", (lease_id,)
            ).fetchone()
            if exists is None:
                raise LeaseDenied("unknown lease")
            count = self._revoke_tree_in_transaction(
                lease_id, now, "lease tree revoked while operation was dispatching"
            )
            self.conn.commit()
            return count > 0
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise
