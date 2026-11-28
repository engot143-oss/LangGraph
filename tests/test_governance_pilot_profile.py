"""Executable checks for configurable limits and the default no-model backend.

These tests do not establish a read-only task profile or authorize live dispatch.
They exercise existing guard interfaces only; no production settings are changed.
"""
from __future__ import annotations

import unittest
from pathlib import Path

from glow_independence.controller import CapabilityError, Controller, Limits
from glow_independence.models import TaskSpec, WorkerRole
from glow_independence.workers import (
    NoModelBackend,
    ProviderUnavailable,
    SkillCatalog,
    WorkerFactory,
)


def synthetic_task() -> TaskSpec:
    return TaskSpec(
        task_id="pilot-synthetic",
        objective="Exercise the no-model backend guard",
        bug_report="Synthetic fixture only",
        repository_path=Path("/tmp/pilot-synthetic"),
        source_identity="synthetic-source",
        acceptance_criteria=("No model call is made",),
        allowed_paths=("src/",),
        validation_commands=(("/usr/bin/true",),),
        test_first_exception_reason="Synthetic backend contract check; no repository code is run.",
    )


class GovernanceLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        # Explicit draft values; project-wide defaults remain unchanged.
        self.limits = Limits(
            max_concurrent_workers=2,
            max_worker_instances=2,
            max_depth=1,
            paid_calls_enabled=False,
        )
        self.controller = Controller(self.limits)
        self.factory = WorkerFactory(self.controller)

    def test_configured_worker_caps_allow_two_and_reject_excess_or_nested_work(self) -> None:
        _, first_role, _ = self.factory.create(
            WorkerRole.INVESTIGATOR, active=0, total_allocated=0, depth=0
        )
        _, second_role, _ = self.factory.create(
            WorkerRole.TEST_AUTHOR, active=1, total_allocated=1, depth=0
        )
        self.assertEqual(first_role, WorkerRole.INVESTIGATOR)
        self.assertEqual(second_role, WorkerRole.TEST_AUTHOR)

        with self.assertRaisesRegex(CapabilityError, "concurrent worker limit"):
            self.factory.create(
                WorkerRole.BUILDER, active=2, total_allocated=2, depth=0
            )
        with self.assertRaisesRegex(CapabilityError, "worker-instance limit"):
            self.factory.create(
                WorkerRole.BUILDER, active=1, total_allocated=2, depth=0
            )
        with self.assertRaisesRegex(CapabilityError, "delegation depth limit"):
            self.factory.create(
                WorkerRole.BUILDER, active=0, total_allocated=0, depth=2
            )

    def test_no_model_backend_fails_closed_and_paid_calls_stay_disabled(self) -> None:
        self.assertFalse(self.limits.paid_calls_enabled)
        backend = NoModelBackend()
        skill = SkillCatalog().get_for_role(WorkerRole.INVESTIGATOR)

        with self.assertRaisesRegex(ProviderUnavailable, "no model call was made"):
            backend.invoke(
                role=WorkerRole.INVESTIGATOR,
                task=synthetic_task(),
                skill=skill,
                context={"synthetic": True},
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
