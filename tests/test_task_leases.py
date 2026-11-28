from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from glow_independence.leases import LeaseAuthority, LeaseDenied, PolicyEnvelope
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
        self.db_path = Path(self.temp_dir.name) / "registry.sqlite"
        self.registry = TaskRegistry(self.db_path)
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
            max_tool_calls=10,
        )
        self.policy_provider = FakePolicyProvider(self.envelope)
        self.authority = LeaseAuthority(self.registry, self.policy_provider, clock=lambda: self.now)
        self.registry.create_task(
            "task-1",
            "Test a bounded task",
            {
                "scope_digest": self.digest,
                "source_identity": "synthetic-repo@revision-1",
                "allowed_paths": ["src"],
            },
        )
        self.registry.transition_task("task-1", TaskStatus.APPROVED, expected_version=0)

    def _lease(self, *, capability: str = "read_repo"):
        return self.authority.issue_lease(
            "task-1",
            scope_digest=self.digest,
            capabilities={capability},
            expires_at=self.now + timedelta(minutes=30),
            max_tool_calls=5,
        )

    def _reserve(self, lease_id: str, operation_id: str = "op-1", target: str = "src/foo.py"):
        return self.authority.reserve_operation(
            lease_id,
            operation_id=operation_id,
            capability="read_repo",
            target=target,
            arguments_digest="c" * 64,
        )

    def test_issue_binds_lease_to_persisted_task_scope_and_policy(self) -> None:
        lease = self._lease()
        self.assertEqual(lease.task_id, "task-1")
        self.assertEqual(lease.scope_digest, self.digest)
        self.assertEqual(lease.policy_version, "test-policy-1")
        self.assertEqual(lease.capabilities, frozenset({"read_repo"}))

    def test_issue_rejects_capability_without_action_binding(self) -> None:
        with self.assertRaises(LeaseDenied):
            self.authority.issue_lease(
                "task-1",
                scope_digest=self.digest,
                capabilities={"run_tests"},
                expires_at=self.now + timedelta(minutes=30),
                max_tool_calls=1,
            )

    def test_issue_rejects_mismatched_task_or_policy_scope(self) -> None:
        with self.assertRaises(LeaseDenied):
            self.authority.issue_lease(
                "task-1",
                scope_digest="b" * 64,
                capabilities={"read_repo"},
                expires_at=self.now + timedelta(minutes=30),
                max_tool_calls=1,
            )

    def test_issue_rejects_expired_or_excessive_policy_values(self) -> None:
        self.policy_provider.envelope = PolicyEnvelope(
            policy_version="test-policy-1",
            scope_digest=self.digest,
            allowed_capabilities=frozenset({"read_repo"}),
            expires_at=self.now - timedelta(seconds=1),
            source="synthetic-test-policy",
            evidence_id="test-evidence-1",
        )
        with self.assertRaises(LeaseDenied):
            self.authority.issue_lease(
                "task-1",
                scope_digest=self.digest,
                capabilities={"read_repo", "run_tests"},
                expires_at=self.now + timedelta(minutes=30),
                max_tool_calls=2,
            )

    def test_operation_binding_and_dispatch_claim_are_one_time(self) -> None:
        lease = self._lease()
        first = self._reserve(lease.lease_id)
        replay = self._reserve(lease.lease_id)
        self.assertTrue(first.created)
        self.assertFalse(replay.created)
        with self.assertRaises(LeaseDenied):
            self._reserve(lease.lease_id, operation_id="op-traversal", target="src/../outside.py")
        with self.assertRaises(LeaseDenied):
            self._reserve(lease.lease_id, operation_id="op-outside", target="other/file.py")
        self.assertTrue(self.authority.claim_dispatch(lease.lease_id, "op-1"))
        self.assertFalse(self.authority.claim_dispatch(lease.lease_id, "op-1"))

    def test_revocation_cancels_reserved_operation_before_dispatch(self) -> None:
        lease = self._lease()
        self._reserve(lease.lease_id, operation_id="op-2")
        self.authority.revoke(lease.lease_id)
        self.assertFalse(self.authority.claim_dispatch(lease.lease_id, "op-2"))

    def test_cancelled_task_cannot_claim_a_reserved_operation(self) -> None:
        lease = self._lease()
        self._reserve(lease.lease_id, operation_id="op-3")
        self.registry.transition_task("task-1", TaskStatus.CANCELLED, expected_version=1)
        self.assertFalse(self.authority.claim_dispatch(lease.lease_id, "op-3"))

    def test_policy_change_invalidates_dispatch_claim(self) -> None:
        lease = self._lease()
        self._reserve(lease.lease_id, operation_id="op-4")
        self.policy_provider.envelope = PolicyEnvelope(
            policy_version="test-policy-2",
            scope_digest=self.digest,
            allowed_capabilities=frozenset({"read_repo"}),
            expires_at=self.now + timedelta(hours=1),
            source="synthetic-test-policy",
            evidence_id="test-evidence-2",
        )
        self.assertFalse(self.authority.claim_dispatch(lease.lease_id, "op-4"))

    def test_two_sqlite_connections_cannot_claim_the_same_dispatch_twice(self) -> None:
        lease = self._lease()
        self._reserve(lease.lease_id, operation_id="op-5")
        second_registry = TaskRegistry(self.db_path)
        self.addCleanup(second_registry.close)
        second_authority = LeaseAuthority(second_registry, self.policy_provider, clock=lambda: self.now)
        barrier = threading.Barrier(2)
        outcomes: list[bool] = []
        errors: list[BaseException] = []

        def claim(authority: LeaseAuthority) -> None:
            try:
                barrier.wait()
                outcomes.append(authority.claim_dispatch(lease.lease_id, "op-5"))
            except BaseException as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=claim, args=(self.authority,)),
            threading.Thread(target=claim, args=(second_authority,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertFalse(any(thread.is_alive() for thread in threads), "dispatch claim thread timed out")
        self.assertEqual(errors, [])
        self.assertEqual(sorted(outcomes), [False, True])


if __name__ == "__main__":
    unittest.main()
