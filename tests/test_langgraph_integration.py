"""Runtime checks for the pinned LangGraph and SQLite checkpointer dependencies."""
from __future__ import annotations

import importlib.util
import hashlib
import os
import sqlite3
import subprocess
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from glow_independence.controller import CapabilityError, Controller, Limits, task_scope_digest
from glow_independence.models import TaskSpec, WorkerRole
from glow_independence.policy import DenyAllPolicyGate, VerifiedAuthorization
from glow_independence.sandbox import CommandResult
from glow_independence.workspace import WorkspaceManager
from glow_independence.workers import WorkerFactory

HAS_LANGGRAPH = (
    importlib.util.find_spec("langgraph") is not None
    and importlib.util.find_spec("langgraph.checkpoint.sqlite") is not None
)
if os.environ.get("GLOW_REQUIRE_LANGGRAPH_INTEGRATION") == "1" and not HAS_LANGGRAPH:
    raise RuntimeError("CI requires LangGraph and SQLite checkpoint integration tests to execute")


PATCH_ONE = """diff --git a/src/sample.py b/src/sample.py
--- a/src/sample.py
+++ b/src/sample.py
@@ -1,2 +1,2 @@
 def value():
-    return 1
+    return 2
"""
PATCH_TWO = """diff --git a/src/sample.py b/src/sample.py
--- a/src/sample.py
+++ b/src/sample.py
@@ -1,2 +1,2 @@
 def value():
-    return 2
+    return 3
"""
TEST_PATCH = """diff --git a/tests/test_sample.py b/tests/test_sample.py
new file mode 100644
--- /dev/null
+++ b/tests/test_sample.py
@@ -0,0 +1,7 @@
+import sys
+import unittest
+sys.path.insert(0, "src")
+from sample import value
+
+class TestValue(unittest.TestCase):
+    def test_value_is_corrected(self): self.assertEqual(value(), 2)  # RED_EXPECTED
"""
TEST_EDIT_PATCH = """diff --git a/tests/test_sample.py b/tests/test_sample.py
--- a/tests/test_sample.py
+++ b/tests/test_sample.py
@@ -5 +5 @@
-    def test_value_is_corrected(self): self.assertEqual(value(), 2)  # RED_EXPECTED
+    def test_value_is_corrected(self): self.assertEqual(value(), 2)  # modified by builder
"""
MIXED_ALLOWED_FIRST = PATCH_ONE + TEST_EDIT_PATCH
MIXED_FORBIDDEN_FIRST = TEST_EDIT_PATCH + PATCH_ONE
TEST_AUTHOR_MIXED_ALLOWED_FIRST = TEST_PATCH + PATCH_ONE
TEST_AUTHOR_MIXED_FORBIDDEN_FIRST = PATCH_ONE + TEST_PATCH


class _AllowExactScope:
    def authorize(self, task: TaskSpec, action_digest: str) -> VerifiedAuthorization:
        return VerifiedAuthorization(
            status="AUTHORIZED",
            source="synthetic-test",
            evidence_id="synthetic-approval",
            action_digest=action_digest,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        )


class _FakeBackend:
    def __init__(self, patches: tuple[str, ...], test_patch: str = TEST_PATCH) -> None:
        self.patches = list(patches)
        self.test_patch = test_patch
        self.calls: list[WorkerRole] = []

    def invoke(self, *, role, task, skill, context):
        self.calls.append(role)
        if role == WorkerRole.INVESTIGATOR:
            return {"summary": "Synthetic inspection", "evidence": [{"path": "src/sample.py"}]}
        if role == WorkerRole.TEST_AUTHOR:
            return {"summary": "Synthetic expected-failing test", "patch": self.test_patch}
        if not self.patches:
            raise AssertionError("test backend ran out of deterministic builder patches")
        return {"summary": "Synthetic scoped patch", "patch": self.patches.pop(0)}


class _ControlledCommandSandbox:
    """Runs only deterministic commands in the synthetic integration worktree."""

    def probe(self):
        return True, "controlled synthetic test runner"

    def run(self, argv, *, worktree, cwd=None):
        completed = subprocess.run(
            argv,
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": "/tmp/pycache"},
        )
        return CommandResult(tuple(argv), completed.returncode, completed.stdout, completed.stderr, False, False)


class _FakeSandbox:
    """Test double: records checks but never executes repository-provided commands."""

    def __init__(self, exit_codes: tuple[int, ...]) -> None:
        self.exit_codes = list(exit_codes)
        self.calls = 0

    def probe(self):
        return True, "synthetic sandbox fixture"

    def run(self, argv, *, worktree, cwd=None):
        self.calls += 1
        code = self.exit_codes.pop(0) if self.exit_codes else 0
        output = (
            "FAIL: test_value (tests.test_sample.TestValue)\n"
            "AssertionError: RED_EXPECTED\n"
            "Ran 1 test in 0.001s\nFAILED (failures=1)\n"
        ) if code else "Ran 1 test in 0.001s\nOK\n"
        return CommandResult(tuple(argv), code, output, "", False, False)


class _Harness:
    def __init__(
        self,
        *,
        patches: tuple[str, ...] = (PATCH_ONE,),
        exit_codes: tuple[int, ...] = (0,),
        max_repairs: int = 2,
        deny: bool = False,
        execute_controlled_commands: bool = False,
        test_patch: str = TEST_PATCH,
    ) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        subprocess.run(["git", "init", str(self.repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Synthetic Test"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "synthetic@example.invalid"], check=True)
        (self.repo / "src").mkdir()
        (self.repo / "src" / "sample.py").write_text("def value():\n    return 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "src/sample.py"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "synthetic baseline"], check=True, capture_output=True)

        source_identity = WorkspaceManager.source_identity(self.repo)
        base = TaskSpec(
            task_id="integration-001",
            objective="Correct a synthetic function result",
            bug_report="value() returns 1 but should return 2",
            repository_path=self.repo,
            source_identity=source_identity,
            acceptance_criteria=("The fixed validation command succeeds",),
            allowed_paths=("src/",),
            validation_commands=(("/usr/bin/true",),),
            test_first_exception_reason="Synthetic runtime fixture isolates checkpoint and review behavior.",
        )
        digest = task_scope_digest(base)
        self.task = replace(base, approved=True, approved_action_digest=digest)
        self.task_state = {
            "task": {
                "task_id": self.task.task_id,
                "objective": self.task.objective,
                "bug_report": self.task.bug_report,
                "repository_path": str(self.task.repository_path),
                "source_identity": self.task.source_identity,
                "acceptance_criteria": list(self.task.acceptance_criteria),
                "allowed_paths": list(self.task.allowed_paths),
                "validation_commands": [list(command) for command in self.task.validation_commands],
                "test_paths": list(self.task.test_paths),
                "test_first_command": list(self.task.test_first_command),
                "expected_red_marker": self.task.expected_red_marker,
                "test_first_exception_reason": self.task.test_first_exception_reason,
                "approved": True,
                "approved_action_digest": digest,
                "paid_model_calls_allowed": False,
                "budget_limit_usd": 0.0,
                "depth": 0,
                "parent_task_id": None,
            },
            "repair_attempts": 0,
        }
        self.backend = _FakeBackend(patches, test_patch=test_patch)
        self.sandbox = _ControlledCommandSandbox() if execute_controlled_commands else _FakeSandbox(exit_codes)
        self.controller = Controller(Limits(max_repairs=max_repairs))
        self.deny = deny
        self.workspace_root = self.root / "workspaces"
        self._open_runtime()

    def _open_runtime(self):
        from glow_independence.artifacts import ArtifactStore
        from glow_independence.registry import TaskRegistry
        from glow_independence.workflow import create_graph, safe_sqlite_checkpointer
        from glow_independence.workspace import WorkspaceManager

        self.registry = TaskRegistry(self.root / "registry.sqlite")
        self.checkpoint_connection = sqlite3.connect(
            self.root / "checkpoints.sqlite", check_same_thread=False
        )
        checkpointer = safe_sqlite_checkpointer(self.checkpoint_connection)
        self.workspace_manager = WorkspaceManager(self.workspace_root)
        self.graph = create_graph(
            controller=self.controller,
            workers=WorkerFactory(self.controller),
            backend=self.backend,
            registry=self.registry,
            artifacts=ArtifactStore(self.root / "artifacts"),
            checkpointer=checkpointer,
            workspace_manager=self.workspace_manager,
            sandbox=self.sandbox,
            policy_gate=DenyAllPolicyGate() if self.deny else _AllowExactScope(),
        )
        self.config = {"configurable": {"thread_id": self.task.task_id}}

    def close_runtime(self):
        self.registry.close()
        self.checkpoint_connection.close()

    def reopen_runtime(self):
        self.close_runtime()
        self._open_runtime()

    def close(self):
        try:
            self.close_runtime()
        finally:
            self.temp.cleanup()


def configure_tdd_task(harness, *, expected_marker="RED_EXPECTED"):
    tdd_task = replace(
        harness.task,
        allowed_paths=("src/", "tests/"),
        test_paths=("tests/",),
        test_first_command=("/usr/bin/python3", "-m", "unittest", "discover", "-s", "tests"),
        expected_red_marker=expected_marker,
        test_first_exception_reason=None,
        approved=False,
        approved_action_digest=None,
    )
    digest = task_scope_digest(tdd_task)
    harness.task = replace(tdd_task, approved=True, approved_action_digest=digest)
    harness.task_state["task"].update({
        "allowed_paths": list(harness.task.allowed_paths),
        "test_paths": list(harness.task.test_paths),
        "test_first_command": list(harness.task.test_first_command),
        "expected_red_marker": harness.task.expected_red_marker,
        "test_first_exception_reason": None,
        "approved_action_digest": digest,
    })


def workspace_snapshot(root: Path) -> dict[str, str]:
    snapshot = {}
    for path in sorted(root.rglob("*")):
        if ".git" in path.relative_to(root).parts:
            continue
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            payload = b"SYMLINK:" + os.readlink(path).encode("utf-8")
        elif path.is_file():
            payload = path.read_bytes()
        else:
            continue
        snapshot[relative] = hashlib.sha256(payload).hexdigest()
    return snapshot


@unittest.skipUnless(HAS_LANGGRAPH, "Install the pinned project dependencies to run LangGraph integration tests")
class LangGraphIntegrationTests(unittest.TestCase):
    def make_harness(self, **kwargs):
        harness = _Harness(**kwargs)
        self.addCleanup(harness.close)
        return harness

    @staticmethod
    def review(packet, *, decision="accepted", digest=None):
        return {
            "reviewer": "BumbleB",
            "decision": decision,
            "task_id": packet["task_id"],
            "attempt_id": packet["attempt_id"],
            "patch_digest": digest or packet["patch_digest"],
            "source_identity": packet["source_identity"],
            "scope_digest": packet["scope_digest"],
            "evidence": [{"check": "synthetic independent review"}],
            "summary": "Synthetic reviewer accepted the scoped artifact",
        }

    @staticmethod
    def resume_command(review):
        from langgraph.types import Command
        return Command(resume=review)

    def test_graph_requires_persistent_checkpointer(self):
        from glow_independence.workflow import create_graph

        harness = self.make_harness()
        with self.assertRaisesRegex(ValueError, "persistent checkpointer is required"):
            create_graph(
                controller=harness.controller,
                workers=WorkerFactory(harness.controller),
                backend=harness.backend,
                registry=harness.registry,
                artifacts=None,
                checkpointer=None,
                workspace_manager=harness.workspace_manager,
                sandbox=harness.sandbox,
            )

    def test_changed_source_identity_blocks_before_authorization_side_effects(self):
        from glow_independence.workflow import GraphBuildError

        harness = self.make_harness()
        source = harness.repo / "src" / "sample.py"
        source.write_text("def value():\n    return 99\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(harness.repo), "add", "src/sample.py"], check=True)
        subprocess.run(
            ["git", "-C", str(harness.repo), "commit", "-m", "changed source after approval"],
            check=True, capture_output=True,
        )

        with self.assertRaisesRegex(GraphBuildError, "source identity changed"):
            harness.graph.invoke(harness.task_state, harness.config)

        self.assertEqual(harness.backend.calls, [])
        self.assertEqual(list(harness.workspace_root.iterdir()), [])

    def test_source_change_between_approval_and_clone_is_rejected(self):
        from glow_independence.workspace import WorkspaceError

        harness = self.make_harness()

        def commit_after_preflight_identity_check():
            source = harness.repo / "src" / "sample.py"
            source.write_text("def value():\n    return 7\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(harness.repo), "add", "src/sample.py"], check=True)
            subprocess.run(
                ["git", "-C", str(harness.repo), "commit", "-m", "race source update"],
                check=True, capture_output=True,
            )
            return True, "synthetic probe"

        harness.sandbox.probe = commit_after_preflight_identity_check
        with self.assertRaisesRegex(WorkspaceError, "source identity changed"):
            harness.graph.invoke(harness.task_state, harness.config)

        self.assertEqual(harness.backend.calls, [])
        self.assertEqual(list(harness.workspace_root.iterdir()), [])

    def test_default_deny_stops_before_workspace_or_worker_side_effects(self):
        harness = self.make_harness(deny=True)

        with self.assertRaisesRegex(PermissionError, "no verified AVA policy adapter"):
            harness.graph.invoke(harness.task_state, harness.config)

        self.assertEqual(harness.backend.calls, [])
        self.assertEqual(list(harness.workspace_root.iterdir()), [])
        self.assertEqual(
            harness.registry.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],
            0,
        )

    def test_preflight_retry_reuses_workspace_created_before_checkpoint(self):
        harness = self.make_harness()
        original_collect = harness.workspace_manager.collect_context
        calls = 0

        def fail_once(workspace, allowed_paths, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("simulated interruption after workspace creation")
            return original_collect(workspace, allowed_paths, **kwargs)

        harness.workspace_manager.collect_context = fail_once
        with self.assertRaisesRegex(RuntimeError, "after workspace creation"):
            harness.graph.invoke(harness.task_state, harness.config)

        self.assertEqual(len(list(harness.workspace_root.iterdir())), 1)
        recovered = harness.graph.invoke(None, harness.config)

        self.assertEqual(len(list(harness.workspace_root.iterdir())), 1)
        self.assertEqual(len(recovered.get("__interrupt__", ())), 1)
        self.assertEqual(len(harness.backend.calls), 2)

    def test_tdd_gate_runs_expected_red_before_builder_and_then_green(self):
        harness = self.make_harness(exit_codes=(1, 0, 0))
        tdd_task = replace(
            harness.task,
            allowed_paths=("src/", "tests/"),
            test_paths=("tests/",),
            test_first_command=("/usr/bin/python3", "-m", "unittest", "discover", "-s", "tests"),
            expected_red_marker="RED_EXPECTED",
            test_first_exception_reason=None,
            approved=False,
            approved_action_digest=None,
        )
        digest = task_scope_digest(tdd_task)
        harness.task = replace(tdd_task, approved=True, approved_action_digest=digest)
        harness.task_state["task"].update({
            "allowed_paths": list(harness.task.allowed_paths),
            "test_paths": list(harness.task.test_paths),
            "test_first_command": list(harness.task.test_first_command),
            "expected_red_marker": harness.task.expected_red_marker,
            "test_first_exception_reason": None,
            "approved_action_digest": digest,
        })

        pending = harness.graph.invoke(harness.task_state, harness.config)

        self.assertEqual(
            harness.backend.calls,
            [WorkerRole.INVESTIGATOR, WorkerRole.TEST_AUTHOR, WorkerRole.BUILDER],
        )
        self.assertEqual(harness.sandbox.calls, 3)
        self.assertEqual(pending["red_test"]["expected_red_marker"], "RED_EXPECTED")
        self.assertEqual(pending["checks"][0]["command"], list(harness.task.test_first_command))
        packet = pending["__interrupt__"][0].value
        self.assertEqual(packet["test_first_red_evidence"], pending["red_test"])

    def test_tdd_red_and_green_are_observed_in_synthetic_repository(self):
        harness = self.make_harness(execute_controlled_commands=True)
        tdd_task = replace(
            harness.task,
            allowed_paths=("src/", "tests/"),
            test_paths=("tests/",),
            test_first_command=("/usr/bin/python3", "-m", "unittest", "discover", "-s", "tests"),
            expected_red_marker="AssertionError: 1 != 2",
            test_first_exception_reason=None,
            approved=False,
            approved_action_digest=None,
        )
        digest = task_scope_digest(tdd_task)
        harness.task = replace(tdd_task, approved=True, approved_action_digest=digest)
        harness.task_state["task"].update({
            "allowed_paths": list(harness.task.allowed_paths),
            "test_paths": list(harness.task.test_paths),
            "test_first_command": list(harness.task.test_first_command),
            "expected_red_marker": harness.task.expected_red_marker,
            "test_first_exception_reason": None,
            "approved_action_digest": digest,
        })

        pending = harness.graph.invoke(harness.task_state, harness.config)

        self.assertEqual(
            harness.backend.calls,
            [WorkerRole.INVESTIGATOR, WorkerRole.TEST_AUTHOR, WorkerRole.BUILDER],
        )
        self.assertEqual(pending["red_test"]["expected_red_marker"], "AssertionError: 1 != 2")
        self.assertNotEqual(pending["red_test"]["exit_code"], 0)
        self.assertEqual(pending["checks"][0]["exit_code"], 0)
        self.assertTrue(pending["checks"][0]["passed"])
        workspace = harness.workspace_manager.resolve(
            pending["workspace_id"], harness.repo, pending["base_revision"], harness.task.task_id
        )
        self.assertNotIn("__pycache__", harness.workspace_manager.cumulative_patch(workspace))

    def test_wrong_red_marker_blocks_builder(self):
        from glow_independence.workflow import GraphBuildError

        harness = self.make_harness(exit_codes=(1,))
        tdd_task = replace(
            harness.task,
            allowed_paths=("src/", "tests/"),
            test_paths=("tests/",),
            test_first_command=("/usr/bin/python3", "-m", "unittest", "discover", "-s", "tests"),
            expected_red_marker="EXPECTED_DIFFERENT_FAILURE",
            test_first_exception_reason=None,
            approved=False,
            approved_action_digest=None,
        )
        digest = task_scope_digest(tdd_task)
        harness.task = replace(tdd_task, approved=True, approved_action_digest=digest)
        harness.task_state["task"].update({
            "allowed_paths": list(harness.task.allowed_paths),
            "test_paths": list(harness.task.test_paths),
            "test_first_command": list(harness.task.test_first_command),
            "expected_red_marker": harness.task.expected_red_marker,
            "test_first_exception_reason": None,
            "approved_action_digest": digest,
        })

        with self.assertRaisesRegex(GraphBuildError, "test-first evidence rejected"):
            harness.graph.invoke(harness.task_state, harness.config)

        self.assertEqual(harness.backend.calls, [WorkerRole.INVESTIGATOR, WorkerRole.TEST_AUTHOR])

    def test_builder_rejects_mixed_patch_without_workspace_mutation(self):
        from glow_independence.workflow import GraphBuildError

        for builder_patch in (MIXED_ALLOWED_FIRST, MIXED_FORBIDDEN_FIRST):
            with self.subTest(builder_patch=builder_patch[:40]):
                harness = self.make_harness(patches=(builder_patch,), exit_codes=(1,))
                configure_tdd_task(harness)
                snapshots = []
                original_apply = harness.workspace_manager.apply_patch

                def capture_test_author_result(workspace, patch_text, allowed_paths):
                    changed = original_apply(workspace, patch_text, allowed_paths)
                    if patch_text == TEST_PATCH:
                        snapshots.append((
                            workspace.path,
                            changed,
                            workspace_snapshot(workspace.path),
                        ))
                    return changed

                harness.workspace_manager.apply_patch = capture_test_author_result
                with self.assertRaisesRegex(GraphBuildError, "overlaps test-author scope"):
                    harness.graph.invoke(harness.task_state, harness.config)

                self.assertEqual(len(snapshots), 1)
                workspace_path, before_changed, before_snapshot = snapshots[0]
                workspace = harness.workspace_manager.resolve(
                    workspace_path.name, harness.repo,
                    subprocess.run(["git", "-C", str(harness.repo), "rev-parse", "HEAD"],
                                   check=True, capture_output=True, text=True).stdout.strip(),
                    harness.task.task_id,
                )
                self.assertEqual(harness.workspace_manager.changed_paths(workspace), before_changed)
                self.assertEqual(workspace_snapshot(workspace.path), before_snapshot)

    def test_test_author_rejects_mixed_patch_without_workspace_mutation(self):
        from glow_independence.controller import CapabilityError

        for test_patch in (TEST_AUTHOR_MIXED_ALLOWED_FIRST, TEST_AUTHOR_MIXED_FORBIDDEN_FIRST):
            with self.subTest(test_patch=test_patch[:40]):
                harness = self.make_harness(test_patch=test_patch)
                configure_tdd_task(harness)
                with self.assertRaisesRegex(CapabilityError, "outside approved scope"):
                    harness.graph.invoke(harness.task_state, harness.config)

                workspace_paths = list(harness.workspace_root.iterdir())
                self.assertEqual(len(workspace_paths), 1)
                base = subprocess.run(
                    ["git", "-C", str(harness.repo), "rev-parse", "HEAD"],
                    check=True, capture_output=True, text=True,
                ).stdout.strip()
                workspace = harness.workspace_manager.resolve(
                    workspace_paths[0].name, harness.repo, base, harness.task.task_id,
                )
                self.assertEqual(harness.workspace_manager.changed_paths(workspace), ())
                self.assertEqual(workspace_snapshot(workspace.path), {
                    "src/sample.py": hashlib.sha256(b"def value():\n    return 1\n").hexdigest(),
                })

    def test_resume_after_builder_patch_and_interrupted_verification(self):
        harness = self.make_harness(patches=(PATCH_ONE, PATCH_ONE), exit_codes=(0,))
        original_run = harness.sandbox.run

        def interrupt_verification(*args, **kwargs):
            raise RuntimeError("simulated interruption during builder verification")

        harness.sandbox.run = interrupt_verification
        with self.assertRaisesRegex(RuntimeError, "during builder verification"):
            harness.graph.invoke(harness.task_state, harness.config)

        workspace_paths = list(harness.workspace_root.iterdir())
        self.assertEqual(len(workspace_paths), 1)
        workspace_path = workspace_paths[0]
        implementation = workspace_path / "src" / "sample.py"
        applied_bytes = implementation.read_bytes()
        self.assertIn(b"return 2", applied_bytes)

        harness.reopen_runtime()
        harness.sandbox.run = original_run
        resumed = harness.graph.invoke(None, harness.config)

        self.assertEqual(implementation.read_bytes(), applied_bytes)
        self.assertEqual(len(resumed["__interrupt__"]), 1)
        self.assertEqual(resumed["patch_paths"], ["src/sample.py"])
        self.assertEqual(len(harness.backend.calls), 3)
        workspace = harness.workspace_manager.resolve(
            workspace_path.name, harness.repo, resumed["base_revision"], harness.task.task_id,
        )
        self.assertEqual(harness.workspace_manager.changed_paths(workspace), ("src/sample.py",))

    def test_resume_after_test_patch_and_interrupted_test_execution(self):
        harness = self.make_harness(exit_codes=(1, 0, 0))
        configure_tdd_task(harness)
        original_run = harness.sandbox.run

        def interrupt_test_execution(*args, **kwargs):
            raise RuntimeError("simulated interruption during test execution")

        harness.sandbox.run = interrupt_test_execution
        with self.assertRaisesRegex(RuntimeError, "during test execution"):
            harness.graph.invoke(harness.task_state, harness.config)

        workspace_paths = list(harness.workspace_root.iterdir())
        self.assertEqual(len(workspace_paths), 1)
        workspace_path = workspace_paths[0]
        self.assertTrue((workspace_path / "tests" / "test_sample.py").exists())
        authored_test = (workspace_path / "tests" / "test_sample.py").read_bytes()
        self.assertIn(b"# RED_EXPECTED", authored_test)

        harness.reopen_runtime()
        harness.sandbox.run = original_run
        resumed = harness.graph.invoke(None, harness.config)

        self.assertTrue(resumed["red_test"]["expected_red_verified"])
        self.assertEqual(len(resumed["__interrupt__"]), 1)
        self.assertEqual((workspace_path / "tests" / "test_sample.py").read_bytes(), authored_test)
        self.assertEqual(
            harness.workspace_manager.changed_paths(
                harness.workspace_manager.resolve(
                    workspace_path.name, harness.repo, resumed["base_revision"], harness.task.task_id,
                )
            ),
            ("src/sample.py", "tests/test_sample.py"),
        )

    def test_checkpoint_survives_reopen_and_matching_review_completes_once(self):
        harness = self.make_harness()
        interrupted = harness.graph.invoke(harness.task_state, harness.config)
        pending = interrupted.get("__interrupt__", ())
        self.assertEqual(len(pending), 1)
        packet = pending[0].value
        self.assertEqual(packet["task_id"], harness.task.task_id)
        self.assertEqual(packet["patch_digest"], interrupted["patch_digest"])
        self.assertEqual(len(harness.backend.calls), 2)

        harness.reopen_runtime()
        completed = harness.graph.invoke(
            self.resume_command(self.review(packet)),
            harness.config,
        )

        self.assertEqual(completed["task_state"], "Completed")
        self.assertEqual(len(harness.backend.calls), 2, "resume must not repeat worker/model calls")
        task = harness.registry.get_task(harness.task.task_id)
        self.assertEqual(task["state"], "Completed")
        self.assertEqual(
            harness.registry.conn.execute("SELECT COUNT(*) FROM acceptances").fetchone()[0],
            1,
        )

    def test_registry_checkpoint_mismatch_blocks_before_review_side_effects(self):
        harness = self.make_harness()
        paused = harness.graph.invoke(harness.task_state, harness.config)
        packet = paused["__interrupt__"][0].value
        self.assertEqual(packet["attempt_id"], "integration-001-attempt-1")
        self.assertEqual(len(harness.backend.calls), 2)
        self.assertEqual(harness.sandbox.calls, 1)

        with harness.registry.conn:
            harness.registry.conn.execute(
                "UPDATE attempts SET state='Failed' WHERE attempt_id=?",
                (packet["attempt_id"],),
            )
        harness.reopen_runtime()

        recovered = harness.graph.invoke(None, harness.config)

        self.assertEqual(recovered["task_state"], "Blocked")
        self.assertEqual(recovered["registry_task_state"], "Blocked")
        self.assertIn("checkpoint/registry reconciliation", recovered["error"])
        self.assertEqual(harness.registry.get_task(harness.task.task_id)["state"], "Blocked")
        self.assertEqual(len(harness.backend.calls), 2, "mismatch must not dispatch workers again")
        self.assertEqual(harness.sandbox.calls, 1, "mismatch must not rerun sandbox checks")
        self.assertEqual(
            harness.registry.conn.execute("SELECT COUNT(*) FROM acceptances").fetchone()[0],
            0,
        )
        self.assertEqual(
            harness.registry.conn.execute(
                "SELECT COUNT(*) FROM events WHERE kind='checkpoint_reconciliation_blocked'"
            ).fetchone()[0],
            1,
        )

    def test_terminal_registry_state_is_preserved_and_exposed_on_checkpoint_mismatch(self):
        harness = self.make_harness()
        paused = harness.graph.invoke(harness.task_state, harness.config)
        packet = paused["__interrupt__"][0].value
        self.assertEqual(packet["attempt_id"], "integration-001-attempt-1")

        with harness.registry.conn:
            harness.registry.conn.execute(
                "UPDATE tasks SET state='Completed' WHERE task_id=?",
                (harness.task.task_id,),
            )
        harness.reopen_runtime()

        recovered = harness.graph.invoke(None, harness.config)

        self.assertEqual(recovered["task_state"], "Blocked")
        self.assertEqual(recovered["registry_task_state"], "Completed")
        self.assertIn("registry task state is Completed", recovered["error"])
        self.assertEqual(harness.registry.get_task(harness.task.task_id)["state"], "Completed")
        self.assertEqual(len(harness.backend.calls), 2, "mismatch must not dispatch workers again")
        self.assertEqual(harness.sandbox.calls, 1, "mismatch must not rerun sandbox checks")
        event = harness.registry.conn.execute(
            "SELECT payload_json FROM events WHERE kind='checkpoint_reconciliation_blocked'"
        ).fetchone()
        self.assertIsNotNone(event)
        self.assertRegex(event[0], r'"registry_task_state":\s*"Completed"')

    def test_mismatched_review_digest_is_rejected_without_acceptance(self):
        harness = self.make_harness()
        interrupted = harness.graph.invoke(harness.task_state, harness.config)
        packet = interrupted["__interrupt__"][0].value

        with self.assertRaisesRegex(ValueError, "different patch digest"):
            harness.graph.invoke(
                self.resume_command(self.review(packet, digest="0" * 64)),
                harness.config,
            )

        self.assertEqual(
            harness.registry.conn.execute("SELECT COUNT(*) FROM acceptances").fetchone()[0],
            0,
        )

    def test_failed_check_retries_once_then_requires_external_acceptance(self):
        harness = self.make_harness(
            patches=(PATCH_ONE, PATCH_TWO),
            exit_codes=(1, 0),
            max_repairs=1,
        )
        interrupted = harness.graph.invoke(harness.task_state, harness.config)
        self.assertEqual(harness.sandbox.calls, 2)
        self.assertEqual(interrupted["attempt_number"], 2)
        packet = interrupted["__interrupt__"][0].value

        completed = harness.graph.invoke(
            self.resume_command(self.review(packet)),
            harness.config,
        )

        self.assertEqual(completed["task_state"], "Completed")
        self.assertEqual(len(harness.backend.calls), 4)

    def test_reviewer_requested_repair_creates_new_attempt_then_completes(self):
        harness = self.make_harness(
            patches=(PATCH_ONE, PATCH_TWO),
            exit_codes=(0, 0),
            max_repairs=1,
        )
        first = harness.graph.invoke(harness.task_state, harness.config)
        first_packet = first["__interrupt__"][0].value

        second = harness.graph.invoke(
            self.resume_command(self.review(first_packet, decision="repair_required")),
            harness.config,
        )
        self.assertEqual(len(second["__interrupt__"]), 1)
        second_packet = second["__interrupt__"][0].value
        self.assertEqual(second_packet["attempt_id"], "integration-001-attempt-2")
        self.assertEqual(second["repair_attempts"], 1)
        calls_before_reopen = len(harness.backend.calls)

        harness.reopen_runtime()
        completed = harness.graph.invoke(
            self.resume_command(self.review(second_packet)),
            harness.config,
        )
        self.assertEqual(completed["task_state"], "Completed")
        self.assertEqual(completed["repair_attempts"], 1)
        self.assertEqual(len(harness.backend.calls), calls_before_reopen)

    def test_rejected_review_blocks_task(self):
        harness = self.make_harness()
        pending = harness.graph.invoke(harness.task_state, harness.config)
        packet = pending["__interrupt__"][0].value

        result = harness.graph.invoke(
            self.resume_command(self.review(packet, decision="rejected")),
            harness.config,
        )

        self.assertEqual(result["task_state"], "Blocked")
        self.assertEqual(
            harness.registry.conn.execute("SELECT COUNT(*) FROM acceptances").fetchone()[0],
            1,
        )

    def test_invalid_external_review_evidence_is_rejected(self):
        invalid_reviews = (
            {"reviewer": "internal-verifier"},
            {"task_id": "different-task"},
            {"attempt_id": "different-attempt"},
            {"patch_digest": "0" * 64},
            {"source_identity": "0" * 64},
            {"scope_digest": "0" * 64},
            {"decision": "unknown"},
            {"evidence": []},
        )
        for override in invalid_reviews:
            with self.subTest(override=override):
                harness = self.make_harness()
                pending = harness.graph.invoke(harness.task_state, harness.config)
                packet = pending["__interrupt__"][0].value
                response = self.review(packet)
                response.update(override)

                with self.assertRaises(ValueError):
                    harness.graph.invoke(self.resume_command(response), harness.config)

                self.assertEqual(
                    harness.registry.conn.execute("SELECT COUNT(*) FROM acceptances").fetchone()[0],
                    0,
                )

    def test_repair_limit_blocks_after_final_failed_check(self):
        harness = self.make_harness(
            patches=(PATCH_ONE, PATCH_TWO),
            exit_codes=(1, 1),
            max_repairs=1,
        )

        result = harness.graph.invoke(harness.task_state, harness.config)

        self.assertEqual(result["task_state"], "Blocked")
        self.assertEqual(harness.sandbox.calls, 2)
        self.assertEqual(
            harness.registry.conn.execute("SELECT state FROM tasks").fetchone()[0],
            "Blocked",
        )
        calls_before_reopen = len(harness.backend.calls)
        harness.reopen_runtime()
        checkpoint = harness.graph.get_state(harness.config)
        self.assertEqual(checkpoint.values["repair_attempts"], 1)
        resumed = harness.graph.invoke(None, harness.config)
        self.assertEqual(resumed["task_state"], "Blocked")
        self.assertEqual(resumed["repair_attempts"], 1)
        self.assertEqual(len(harness.backend.calls), calls_before_reopen)
        self.assertEqual(harness.sandbox.calls, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
