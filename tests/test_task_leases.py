from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from glow_independence.leases import (
    LeaseAuthority,
    LeaseDenied,
    PolicyEnvelope,
)
from glow_independence.models import TaskStatus
from glow_independence.registry import TaskRegistry


class FakePolicyProvider:
    def __init__(self, envelope: PolicyEnvelope) -> None:
        self.envelope = envelope

    def get_envelope(self, task_id: str) -> PolicyEnvelope:
        return self.envelope


class TaskLeaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.registry = TaskRegistry(Path(self.temp_dir.name) / "registry.sqlite")
        self.addCleanup(self.registry.close)
        self.now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        self.digest = "a" * 64
        self.envelope = PolicyEnvelope(
            policy_version="test-policy-1",
            scope_digest=self.digest,
            allowed_capabilities=frozenset({"read_repo", "run_tests"}),
            expires_at=self.now + timedelta(hours=1),
            source="synthetic-test-policy",
            evidence_id="test-evidence-1",
        )
        self.authority = LeaseAuthority(
            self.registry,
            FakePolicyProvider(self.envelope),
            clock=lambda: self.now,
        )
        self.registry.create_task(
            "task-1",
            "Test a bounded task",
            {"approved": True, "approved_action_digest": self.digest},
        )
        self.registry.transition_task("task-1", TaskStatus.APPROVED, expected_version=0)

    def test_issue_binds_lease_to_approved_scope_and_verified_envelope(self) -> None:
        lease = self.authority.issue_lease(
            "task-1",
            scope_digest=self.digest,
            capabilities={"read_repo"},
            expires_at=self.now + timedelta(minutes=30),
        )
        self.assertEqual(lease.task_id, "task-1")
        self.assertEqual(lease.scope_digest, self.digest)
        self.assertEqual(lease.policy_version, "test-policy-1")
        self.assertEqual(lease.capabilities, frozenset({"read_repo"}))

    def test_issue_rejects_mismatched_approval_or_policy_scope(self) -> None:
        with self.assertRaises(LeaseDenied):
            self.authority.issue_lease(
                "task-1",
                scope_digest="b" * 64,
                capabilities={"read_repo"},
                expires_at=self.now + timedelta(minutes=30),
            )

    def test_issue_rejects_expired_or_excessive_policy_values(self) -> None:
        self.envelope = PolicyEnvelope(
            policy_version="test-policy-1",
            scope_digest=self.digest,
            allowed_capabilities=frozenset({"read_repo"}),
            expires_at=self.now - timedelta(seconds=1),
            source="synthetic-test-policy",
            evidence_id="test-evidence-1",
        )
        self.authority = LeaseAuthority(self.registry, FakePolicyProvider(self.envelope), clock=lambda: self.now)
        with self.assertRaises(LeaseDenied):
            self.authority.issue_lease(
                "task-1",
                scope_digest=self.digest,
                capabilities={"read_repo", "run_tests"},
                expires_at=self.now + timedelta(minutes=30),
            )

    def test_operation_binding_and_dispatch_claim_are_one_time(self) -> None:
        lease = self.authority.issue_lease(
            "task-1",
            scope_digest=self.digest,
            capabilities={"read_repo"},
            expires_at=self.now + timedelta(minutes=30),
        )
        first = self.authority.reserve_operation(
            lease.lease_id,
            operation_id="op-1",
            capability="read_repo",
            target="repo://approved",
            arguments_digest="c" * 64,
        )
        replay = self.authority.reserve_operation(
            lease.lease_id,
            operation_id="op-1",
            capability="read_repo",
            target="repo://approved",
            arguments_digest="c" * 64,
        )
        self.assertTrue(first.created)
        self.assertFalse(replay.created)
        with self.assertRaises(LeaseDenied):
            self.authority.reserve_operation(
                lease.lease_id,
                operation_id="op-1",
                capability="read_repo",
                target="repo://other",
                arguments_digest="c" * 64,
            )
        self.assertTrue(self.authority.claim_dispatch(lease.lease_id, "op-1"))
        self.assertFalse(self.authority.claim_dispatch(lease.lease_id, "op-1"))

    def test_revocation_cancels_reserved_operation_before_dispatch(self) -> None:
        lease = self.authority.issue_lease(
            "task-1",
            scope_digest=self.digest,
            capabilities={"read_repo"},
            expires_at=self.now + timedelta(minutes=30),
        )
        self.authority.reserve_operation(
            lease.lease_id,
            operation_id="op-2",
            capability="read_repo",
            target="repo://approved",
            arguments_digest="d" * 64,
        )
        self.authority.revoke(lease.lease_id)
        self.assertFalse(self.authority.claim_dispatch(lease.lease_id, "op-2"))


if __name__ == "__main__":
    unittest.main()
