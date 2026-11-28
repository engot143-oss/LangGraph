"""Executable checks for the proposed synthetic review-only pilot profile.

These tests exercise existing, configurable safety controls only. They do not
enable agent dispatch, a model backend, repository execution, or external tools.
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
        objective="Exercise the no-model review profile",
        bug_report="Synthetic fixture only",
        repository_path=Path("/tmp/pilot-synthetic"),
        source_identity="synthetic-source",
        acceptance_criteria=("No model call is made",),
        allowed_paths=("src/",),
        validation_commands=(("/usr/bin/true",),),
        test_first_exception_reason="Synthetic backend contract check; no repository code is run.",
    )


class GovernancePilotProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        # Draft profile values are explicit in the test; project-wide defaults
        # remain unchanged until separately approved and implemented.
        self.limits = Limits(
            max_concurrent_workers=2,
            max_worker_instances=2,
            max_depth=1,
            max_repairs=0,
            paid_calls_enabled=False,
        )
        self.controller = Controller(self.limits)
        self.factory = WorkerFactory(self.controller)

    def test_review_profile_allows_two_workers_and_blocks_excess_or_nested_work(self) -> None:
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

    def test_review_profile_cannot_make_model_calls_or_enable_paid_calls(self) -> None:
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
