from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Thread
from types import SimpleNamespace
import sqlite3
import tempfile
import unittest

from glow_independence.leases import LeaseAuthority, LeaseDenied
from glow_independence.models import TaskStatus
from glow_independence.registry import TaskRegistry


class BudgetPolicyProvider:
    def __init__(self, digest: str, expires_at: datetime) -> None:
        self.envelope = SimpleNamespace(
            policy_version="synthetic-budget-policy-1",
            scope_digest=digest,
            allowed_capabilities=frozenset({"read_repo"}),
            max_tool_calls=5,
            expires_at=expires_at,
            source="synthetic-test-policy",
            evidence_id="budget-test-evidence",
        )

    def get_envelope(self, task_id: str):
        return self.envelope


class TaskLeaseHierarchyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "leases.sqlite"
        self.registry = TaskRegistry(self.db_path)
        self.addCleanup(self.registry.close)
        self.now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        self.digest = "e" * 64
        self.registry.create_task(
            "root-task",
            "Synthetic lease hierarchy",
            {
                "scope_digest": self.digest,
                "source_identity": "synthetic-repo@revision-1",
                "allowed_paths": ["src"],
            },
        )
        self.registry.transition_task("root-task", TaskStatus.APPROVED, expected_version=0)
        self.provider = BudgetPolicyProvider(self.digest, self.now + timedelta(hours=1))
        self.authority = LeaseAuthority(self.registry, self.provider, clock=lambda: self.now)

    def root_lease(self, *, max_tool_calls: int = 5):
        return self.authority.issue_lease(
            "root-task",
            scope_digest=self.digest,
            capabilities={"read_repo"},
            expires_at=self.now + timedelta(minutes=50),
            max_tool_calls=max_tool_calls,
        )

    def child_lease(self, authority: LeaseAuthority, parent_id: str, *, budget: int, lease_expiry=None):
        return authority.issue_child_lease(
            parent_id,
            capabilities={"read_repo"},
            scope_digest=self.digest,
            expires_at=lease_expiry or self.now + timedelta(minutes=20),
            max_tool_calls=budget,
        )

    def reserve(self, authority: LeaseAuthority, lease_id: str, operation_id: str):
        return authority.reserve_operation(
            lease_id,
            operation_id=operation_id,
            capability="read_repo",
            target="src/example.py",
            arguments_digest=(operation_id[0] * 64),
        )

    def test_child_budget_is_reserved_and_cannot_exceed_parent_remainder(self) -> None:
        root = self.root_lease(max_tool_calls=5)
        child = self.child_lease(self.authority, root.lease_id, budget=3)
        self.assertEqual(child.parent_lease_id, root.lease_id)
        self.assertEqual(self.authority.remaining_tool_calls(root.lease_id), 2)
        self.reserve(self.authority, root.lease_id, "p")
        self.assertEqual(self.authority.remaining_tool_calls(root.lease_id), 1)
        with self.assertRaises(LeaseDenied):
            self.child_lease(self.authority, root.lease_id, budget=2)
        self.assertEqual(self.authority.remaining_tool_calls(root.lease_id), 1)

    def test_child_cannot_expand_capability_or_expiry(self) -> None:
        root = self.root_lease()
        with self.assertRaises(LeaseDenied):
            self.authority.issue_child_lease(
                root.lease_id,
                capabilities={"run_tests"},
                scope_digest=self.digest,
                expires_at=self.now + timedelta(minutes=10),
                max_tool_calls=1,
            )
        with self.assertRaises(LeaseDenied):
            self.child_lease(
                self.authority,
                root.lease_id,
                budget=1,
                lease_expiry=root.expires_at + timedelta(seconds=1),
            )

    def test_child_budget_limits_operation_reservations(self) -> None:
        root = self.root_lease()
        child = self.child_lease(self.authority, root.lease_id, budget=2)
        self.reserve(self.authority, child.lease_id, "a")
        self.reserve(self.authority, child.lease_id, "b")
        with self.assertRaises(LeaseDenied):
            self.reserve(self.authority, child.lease_id, "c")

    def test_concurrent_child_allocations_cannot_oversubscribe_parent(self) -> None:
        root = self.root_lease(max_tool_calls=5)
        second_registry = TaskRegistry(self.db_path)
        self.addCleanup(second_registry.close)
        second_authority = LeaseAuthority(second_registry, self.provider, clock=lambda: self.now)
        barrier = Barrier(2)
        outcomes: list[str] = []

        def allocate(authority: LeaseAuthority) -> None:
            barrier.wait()
            try:
                self.child_lease(authority, root.lease_id, budget=4)
                outcomes.append("granted")
            except LeaseDenied:
                outcomes.append("denied")

        threads = [
            Thread(target=allocate, args=(self.authority,)),
            Thread(target=allocate, args=(second_authority,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertCountEqual(outcomes, ["granted", "denied"])
        self.assertEqual(self.authority.remaining_tool_calls(root.lease_id), 1)

    def test_parent_revocation_propagates_and_dispatched_work_becomes_unknown(self) -> None:
        root = self.root_lease()
        child = self.child_lease(self.authority, root.lease_id, budget=3)
        grandchild = self.child_lease(self.authority, child.lease_id, budget=1)
        self.reserve(self.authority, child.lease_id, "r")
        self.reserve(self.authority, grandchild.lease_id, "d")
        self.assertTrue(self.authority.claim_dispatch(grandchild.lease_id, "d"))
        self.authority.revoke(root.lease_id)
        lease_states = self.registry.conn.execute(
            "SELECT state FROM task_leases WHERE lease_id IN (?,?,?)",
            (root.lease_id, child.lease_id, grandchild.lease_id),
        ).fetchall()
        self.assertEqual([row["state"] for row in lease_states], ["REVOKED"] * 3)
        operation_states = {
            row["operation_id"]: row["state"]
            for row in self.registry.conn.execute(
                "SELECT operation_id,state FROM lease_operations WHERE operation_id IN ('r','d')"
            ).fetchall()
        }
        self.assertEqual(operation_states, {"r": "CANCELLED", "d": "UNKNOWN"})
        self.assertFalse(self.authority.claim_dispatch(grandchild.lease_id, "d"))

    def test_child_detecting_policy_change_revokes_parent_and_sibling(self) -> None:
        root = self.root_lease()
        child = self.child_lease(self.authority, root.lease_id, budget=2)
        sibling = self.child_lease(self.authority, root.lease_id, budget=2)
        self.reserve(self.authority, child.lease_id, "changed-child")
        self.reserve(self.authority, sibling.lease_id, "sibling-reserved")
        self.provider.envelope = SimpleNamespace(
            policy_version="synthetic-budget-policy-2",
            scope_digest=self.digest,
            allowed_capabilities=frozenset({"read_repo"}),
            max_tool_calls=5,
            expires_at=self.now + timedelta(hours=1),
            source="synthetic-test-policy",
            evidence_id="changed-policy-evidence",
        )
        self.assertFalse(self.authority.claim_dispatch(child.lease_id, "changed-child"))
        rows = self.registry.conn.execute(
            "SELECT lease_id,state FROM task_leases WHERE lease_id IN (?,?,?)",
            (root.lease_id, child.lease_id, sibling.lease_id),
        ).fetchall()
        self.assertEqual({row["state"] for row in rows}, {"REVOKED"})
        self.assertEqual(
            self.registry.conn.execute(
                "SELECT state FROM lease_operations WHERE operation_id='sibling-reserved'"
            ).fetchone()["state"],
            "CANCELLED",
        )

    def test_policy_version_change_revokes_the_entire_lease_tree(self) -> None:
        root = self.root_lease()
        child = self.child_lease(self.authority, root.lease_id, budget=3)
        self.reserve(self.authority, root.lease_id, "policy-root")
        self.reserve(self.authority, child.lease_id, "policy-child")
        self.provider.envelope = SimpleNamespace(
            policy_version="synthetic-budget-policy-2",
            scope_digest=self.digest,
            allowed_capabilities=frozenset({"read_repo"}),
            max_tool_calls=5,
            expires_at=self.now + timedelta(hours=1),
            source="synthetic-test-policy",
            evidence_id="changed-policy-evidence",
        )
        self.assertFalse(self.authority.claim_dispatch(root.lease_id, "policy-root"))
        states = self.registry.conn.execute(
            "SELECT lease_id,state FROM task_leases WHERE lease_id IN (?,?)",
            (root.lease_id, child.lease_id),
        ).fetchall()
        self.assertEqual({row["state"] for row in states}, {"REVOKED"})
        self.assertEqual(
            self.registry.conn.execute(
                "SELECT state FROM lease_operations WHERE operation_id='policy-child'"
            ).fetchone()["state"],
            "CANCELLED",
        )

    def test_schema_upgrade_preserves_existing_v01_lease_and_operation_rows(self) -> None:
        legacy_path = Path(self.tmp.name) / "legacy.sqlite"
        legacy = TaskRegistry(legacy_path)
        legacy.create_task(
            "legacy-task",
            "Legacy migration fixture",
            {
                "scope_digest": self.digest,
                "source_identity": "synthetic-repo@revision-1",
                "allowed_paths": ["src"],
            },
        )
        legacy.transition_task("legacy-task", TaskStatus.APPROVED, expected_version=0)
        legacy.conn.executescript("""
        CREATE TABLE task_leases(
            lease_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES tasks(task_id),
            scope_digest TEXT NOT NULL,
            policy_version TEXT NOT NULL,
            capabilities_json TEXT NOT NULL,
            issued_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('ACTIVE','REVOKED','EXPIRED'))
        );
        CREATE TABLE lease_operations(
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
        CREATE INDEX lease_operations_by_lease ON lease_operations(lease_id,state);
        """)
        lease_expiry = (self.now + timedelta(minutes=30)).isoformat()
        with legacy.conn:
            legacy.conn.execute(
                "INSERT INTO task_leases VALUES(?,?,?,?,?,?,?,'ACTIVE')",
                (
                    "legacy-lease", "legacy-task", self.digest, "synthetic-budget-policy-1",
                    '["read_repo"]', self.now.isoformat(), lease_expiry,
                ),
            )
            legacy.conn.execute(
                "INSERT INTO lease_operations VALUES(?,?,?,?,?,?, 'RESERVED',?,?)",
                (
                    "legacy-op", "legacy-lease", "legacy-task", "read_repo",
                    "src/legacy.py", "f" * 64, self.now.isoformat(), self.now.isoformat(),
                ),
            )
        legacy.close()

        upgraded = TaskRegistry(legacy_path)
        self.addCleanup(upgraded.close)
        LeaseAuthority(upgraded, self.provider, clock=lambda: self.now)
        lease_row = upgraded.conn.execute(
            "SELECT parent_lease_id,max_tool_calls,used_tool_calls,child_allocated_tool_calls "
            "FROM task_leases WHERE lease_id='legacy-lease'"
        ).fetchone()
        operation_row = upgraded.conn.execute(
            "SELECT state,arguments_digest FROM lease_operations WHERE operation_id='legacy-op'"
        ).fetchone()
        self.assertEqual(tuple(lease_row), (None, 0, 0, 0))
        self.assertEqual(tuple(operation_row), ("RESERVED", "f" * 64))
        self.assertEqual(upgraded.conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertIsNotNone(upgraded.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='lease_operations_by_lease'"
        ).fetchone())
        with upgraded.conn:
            upgraded.conn.execute(
                "UPDATE lease_operations SET state='UNKNOWN' WHERE operation_id='legacy-op'"
            )
        self.assertEqual(
            upgraded.conn.execute(
                "SELECT state FROM lease_operations WHERE operation_id='legacy-op'"
            ).fetchone()["state"],
            "UNKNOWN",
        )

    def test_interruption_unknown_cannot_be_replayed_or_overwritten_by_late_result(self) -> None:
        root = self.root_lease()
        self.reserve(self.authority, root.lease_id, "x")
        self.assertTrue(self.authority.claim_dispatch(root.lease_id, "x"))
        self.authority.mark_operation_unknown(root.lease_id, "x", reason="synthetic owner interruption")
        self.assertFalse(self.authority.claim_dispatch(root.lease_id, "x"))
        with self.assertRaises(LeaseDenied):
            self.authority.record_operation_result(root.lease_id, "x", outcome="SUCCEEDED")
        state = self.registry.conn.execute(
            "SELECT state FROM lease_operations WHERE operation_id='x'"
        ).fetchone()["state"]
        self.assertEqual(state, "UNKNOWN")


if __name__ == "__main__":
    unittest.main()
