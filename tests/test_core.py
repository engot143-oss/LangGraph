from __future__ import annotations

import hashlib
import tempfile
import unittest
from unittest.mock import Mock, patch
from datetime import datetime, timedelta, timezone
from pathlib import Path

from glow_independence.artifacts import ArtifactStore
from glow_independence.controller import (
    AuthorizationError,
    CapabilityError,
    Controller,
    Limits,
    task_scope_digest,
    validate_patch_paths,
)
from glow_independence.memory import OneWayMemoryAgent
from glow_independence.models import AcceptanceStatus, AttemptStatus, TaskSpec, TaskStatus, WorkerRole, WorkerStatus
from glow_independence.policy import VerifiedAuthorization
from glow_independence.registry import RegistryError, StaleUpdate, TaskRegistry
from glow_independence.sandbox import BubblewrapSandbox, CommandResult, SandboxLimits, SandboxUnavailable
from glow_independence.workers import SkillCatalog, WorkerFactory
from glow_independence.workspace import WorkspaceError, WorkspaceManager


def make_task(**overrides):
    values = dict(
        task_id="test-001",
        objective="Fix a known bug",
        bug_report="The sample function returns the wrong value",
        repository_path=Path("/tmp/sample-repo"),
        source_identity="synthetic-source-identity",
        acceptance_criteria=("Known failing check passes",),
        allowed_paths=("src/",),
        validation_commands=(("/usr/bin/python3", "-m", "unittest"),),
        test_first_exception_reason="Synthetic core unit fixture; test-first execution is covered separately.",
    )
    values.update(overrides)
    task = TaskSpec(**values)
    digest = task_scope_digest(task)
    if values.get("approved"):
        values["approved_action_digest"] = digest
        task = TaskSpec(**values)
    return task


class CoreTests(unittest.TestCase):
    def test_tdd_contract_is_explicit_in_task_and_worker_models(self):
        self.assertIn("TEST_AUTHOR", WorkerRole.__members__)
        self.assertIn("test_paths", TaskSpec.__dataclass_fields__)
        self.assertIn("test_first_command", TaskSpec.__dataclass_fields__)
        self.assertIn("expected_red_marker", TaskSpec.__dataclass_fields__)
        self.assertIn("test_first_exception_reason", TaskSpec.__dataclass_fields__)

    def test_scope_digest_binds_test_first_contract(self):
        contract = make_task(
            test_paths=("tests/",),
            test_first_command=("/usr/bin/python3", "-m", "unittest", "tests.test_case"),
            expected_red_marker="AssertionError: expected corrected value",
            test_first_exception_reason=None,
        )
        changed = make_task(
            test_paths=("tests/",),
            test_first_command=("/usr/bin/python3", "-m", "unittest", "tests.test_case"),
            expected_red_marker="different failure",
            test_first_exception_reason=None,
        )
        self.assertNotEqual(task_scope_digest(contract), task_scope_digest(changed))

    def test_scope_digest_binds_source_identity(self):
        first = make_task(source_identity="revision-and-tree:one")
        changed = make_task(source_identity="revision-and-tree:two")
        self.assertNotEqual(task_scope_digest(first), task_scope_digest(changed))

    def test_task_requires_complete_tdd_contract_or_explicit_exception(self):
        with self.assertRaisesRegex(ValueError, "complete test-first contract"):
            make_task(test_first_exception_reason=None).validate()
        with self.assertRaisesRegex(ValueError, "exception reason cannot be blank"):
            make_task(test_first_exception_reason="   ").validate()
        with self.assertRaisesRegex(ValueError, "cannot be combined"):
            make_task(
                test_paths=("tests/",),
                test_first_command=("/usr/bin/python3", "-m", "unittest"),
                expected_red_marker="expected failure",
            ).validate()

    def classify_red(self, result, marker):
        from glow_independence import workflow

        classifier = getattr(workflow, "classify_expected_red", None)
        self.assertTrue(callable(classifier), "workflow must expose expected-red classifier")
        return classifier(result, marker)

    def test_expected_red_requires_one_assertion_failure_with_marker(self):
        valid = CommandResult(
            ("python", "-m", "unittest"), 1,
            "FAIL: test_value (tests.test_sample.TestValue)\n"
            "AssertionError: expected 2, got 1\n"
            "Ran 1 test in 0.001s\nFAILED (failures=1)\n",
            "", False, False,
        )
        evidence = self.classify_red(valid, "expected 2, got 1")
        self.assertEqual(evidence["test_outcome"], "FAILED")
        self.assertEqual(evidence["execution_status"], "COMPLETED")
        self.assertTrue(evidence["expected_red_verified"])
        self.assertEqual(evidence["reason"], "EXPECTED_ASSERTION_FAILURE")

    def test_expected_red_rejects_marker_with_passing_tests(self):
        result = CommandResult(
            ("python", "-m", "unittest"), 0,
            "expected failure marker\nRan 1 test in 0.001s\nOK\n",
            "", False, False,
        )
        evidence = self.classify_red(result, "expected failure marker")
        self.assertFalse(evidence["expected_red_verified"])
        self.assertEqual(evidence["test_outcome"], "PASSED")

    def test_expected_red_rejects_marker_with_unrelated_error(self):
        result = CommandResult(
            ("python", "-m", "unittest"), 1,
            "ERROR: test_import (tests.test_sample.TestValue)\n"
            "ModuleNotFoundError: expected marker printed by setup\n"
            "Ran 1 test in 0.001s\nFAILED (errors=1)\n",
            "", False, False,
        )
        evidence = self.classify_red(result, "expected marker")
        self.assertFalse(evidence["expected_red_verified"])
        self.assertEqual(evidence["reason"], "UNRELATED_OR_INFRASTRUCTURE_FAILURE")

    def test_expected_red_rejects_marker_printed_inside_unrelated_failure_block(self):
        result = CommandResult(
            ("python", "-m", "unittest"), 1,
            "FAIL: test_value (tests.test_sample.TestValue)\n"
            "expected marker printed by test setup\n"
            "AssertionError: different assertion failed\n"
            "Ran 1 test in 0.001s\nFAILED (failures=1)\n",
            "", False, False,
        )
        evidence = self.classify_red(result, "expected marker")
        self.assertFalse(evidence["expected_red_verified"])
        self.assertEqual(evidence["reason"], "EXPECTED_MARKER_NOT_IN_ASSERTION")

    def test_expected_red_timeout_before_or_after_marker_is_incomplete(self):
        for output in ("", "FAIL: test_value\nAssertionError: expected\n"):
            with self.subTest(output=output):
                result = CommandResult(("python",), 1, output, "", True, False)
                evidence = self.classify_red(result, "expected")
                self.assertFalse(evidence["expected_red_verified"])
                self.assertEqual(evidence["execution_status"], "TIMED_OUT")

    def test_expected_red_truncated_and_malformed_results_are_not_accepted(self):
        truncated = CommandResult(
            ("python",), 1, "FAIL: test_value\nAssertionError: expected",
            "", False, True,
        )
        malformed = CommandResult(("python",), 1, "AssertionError: expected", "", False, False)
        for result in (truncated, malformed):
            evidence = self.classify_red(result, "expected")
            self.assertFalse(evidence["expected_red_verified"])
        self.assertEqual(self.classify_red(truncated, "expected")["execution_status"], "TRUNCATED")
        self.assertEqual(self.classify_red(malformed, "expected")["reason"], "MALFORMED_TEST_RESULTS")

    def test_scope_digest_changes_when_scope_changes(self):
        original = make_task()
        changed = make_task(objective="Different goal")
        self.assertNotEqual(task_scope_digest(original), task_scope_digest(changed))

    def test_controller_rejects_unverified_or_mismatched_approval(self):
        task = make_task(approved=True)
        controller = Controller()
        expired = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        decision = VerifiedAuthorization("AUTHORIZED", "test", "evidence-1", "wrong", expired)
        with self.assertRaises(AuthorizationError):
            controller.preflight(task, authorization=decision)

    def test_external_roles_cannot_be_spawned(self):
        factory = WorkerFactory(Controller())
        for role in ("bumbleb", "agent7", "glow", "memory-agent"):
            with self.subTest(role=role), self.assertRaises(CapabilityError):
                factory.create(role, active=0, total_allocated=0)
        _, role, skill = factory.create(WorkerRole.INVESTIGATOR, active=0, total_allocated=0)
        self.assertEqual(role, WorkerRole.INVESTIGATOR)
        self.assertTrue(skill.digest)

    def test_patch_paths_reject_traversal_and_scope_escape(self):
        with self.assertRaises(CapabilityError):
            validate_patch_paths("--- a/../secrets.txt\n+++ b/../secrets.txt\n", ("src/",))
        with self.assertRaises(CapabilityError):
            validate_patch_paths("--- a/tests/test_x.py\n+++ b/tests/test_x.py\n", ("src/",))
        self.assertEqual(validate_patch_paths("--- a/src/a.py\n+++ b/src/a.py\n", ("src/",)), ("src/a.py",))
        deletion = "diff --git a/src/old.py b/src/old.py\ndeleted file mode 100644\n--- a/src/old.py\n+++ /dev/null\n"
        self.assertEqual(validate_patch_paths(deletion, ("src/",)), ("src/old.py",))
        symlink = "diff --git a/src/link b/src/link\nnew file mode 120000\n--- /dev/null\n+++ b/src/link\n"
        with self.assertRaises(CapabilityError):
            validate_patch_paths(symlink, ("src/",))
        rename = "diff --git a/src/old.py b/src/new.py\nsimilarity index 100%\nrename from src/old.py\nrename to src/new.py\n"
        with self.assertRaises(CapabilityError):
            validate_patch_paths(rename, ("src/",))
        bytecode = "--- a/src/__pycache__/value.pyc\n+++ b/src/__pycache__/value.pyc\n"
        with self.assertRaises(CapabilityError):
            validate_patch_paths(bytecode, ("src/",))

    def test_artifact_is_content_addressed_and_verified(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ArtifactStore(Path(temp) / "artifacts")
            data = b"patch bytes"
            digest = store.put_bytes(data)
            self.assertEqual(digest, hashlib.sha256(data).hexdigest())
            self.assertEqual(store.get_bytes(digest), data)
            with self.assertRaises(ValueError):
                store.get_bytes("../bad")

    def test_registry_transitions_are_versioned_and_idempotency_is_enforced(self):
        with tempfile.TemporaryDirectory() as temp:
            registry = TaskRegistry(Path(temp) / "state.sqlite")
            registry.create_task("t1", "objective", {"scope": "x"})
            self.assertEqual(registry.transition_task("t1", TaskStatus.APPROVED, 0), 1)
            with self.assertRaises(StaleUpdate):
                registry.transition_task("t1", TaskStatus.IN_PROGRESS, 0)
            registry.create_attempt("a1", "t1", 1)
            registry.create_attempt("a1", "t1", 1)  # same operation is an idempotent no-op
            registry.transition_attempt("a1", AttemptStatus.RUNNING)
            registry.transition_attempt("a1", AttemptStatus.RUNNING)  # checkpoint replay is idempotent
            self.assertEqual(
                registry.conn.execute("SELECT state FROM attempts WHERE attempt_id='a1'").fetchone()[0],
                AttemptStatus.RUNNING.value,
            )
            registry.begin_operation("op1", "t1", "model-call")
            with self.assertRaises(RegistryError):
                registry.begin_operation("op1", "t1", "model-call")
            registry.finish_operation("op1", "Unknown", {"reason": "simulated ambiguity"})
            registry.close()

    def test_worker_allocation_uses_a_new_id_after_interrupted_failed_run(self):
        with tempfile.TemporaryDirectory() as temp:
            registry = TaskRegistry(Path(temp) / "state.sqlite")
            registry.create_task("t1", "objective", {"scope": "x"})
            registry.transition_task("t1", TaskStatus.APPROVED, 0)
            registry.create_attempt("a1", "t1", 1)
            registry.transition_attempt("a1", AttemptStatus.RUNNING)
            first = registry.create_worker("a1:test_author", "a1", "test_author",
                                           max_concurrent=3, max_total=10)
            self.assertEqual(first, "a1:test_author")
            registry.transition_worker(first, WorkerStatus.APPROVED)
            registry.transition_worker(first, WorkerStatus.RUNNING)
            registry.transition_worker(first, WorkerStatus.FAILED, "simulated interrupted run")

            replay = registry.create_worker("a1:test_author", "a1", "test_author",
                                            max_concurrent=3, max_total=10)
            self.assertEqual(replay, "a1:test_author:replay-2")
            self.assertEqual(registry.worker_counts(), (1, 2))
            registry.close()

    def test_acceptance_requires_external_bumbleb_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            registry = TaskRegistry(Path(temp) / "state.sqlite")
            registry.create_task("t1", "objective", {})
            registry.transition_task("t1", TaskStatus.APPROVED, 0)
            registry.create_attempt("a1", "t1", 1)
            with self.assertRaises(RegistryError):
                registry.record_acceptance("acc1", "t1", "a1", "d" * 64, AcceptanceStatus.ACCEPTED,
                                           "internal-verifier", [{"check": "unit"}])
            registry.close()

    def test_memory_agent_allows_only_glowindex_to_rag_direction(self):
        class Reader:
            def read_snapshot(self, cursor=None):
                return ([{"id": "r1", "text": "fixture"}], None)
        class Writer:
            def __init__(self): self.calls = []
            def upsert_copy(self, records, source_revision): self.calls.append((records, source_revision))
        writer = Writer()
        report = OneWayMemoryAgent(Reader(), writer).sync_page("rev-1")
        self.assertEqual((report.source, report.destination, report.copied_records), ("GlowIndex", "RAG", 1))
        self.assertEqual(len(writer.calls), 1)
        self.assertFalse(hasattr(Writer, "write_to_glowindex"))

    def test_workspace_clones_clean_repo_and_applies_scoped_patch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            source.mkdir()
            import subprocess
            subprocess.run(["git", "init", str(source)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(source), "config", "user.email", "test@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(source), "config", "user.name", "Test"], check=True)
            (source / "src").mkdir()
            (source / "src" / "hello.py").write_text("def value():\n    return 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(source), "add", "src/hello.py"], check=True)
            subprocess.run(["git", "-C", str(source), "commit", "-m", "base"], check=True, capture_output=True)
            manager = WorkspaceManager(root / "workspaces")
            workspace = manager.create(source, "task1")
            patch = """diff --git a/src/hello.py b/src/hello.py
--- a/src/hello.py
+++ b/src/hello.py
@@ -1,2 +1,2 @@
 def value():
-    return 1
+    return 2
"""
            changed = manager.apply_patch(workspace, patch, ("src/",))
            self.assertEqual(changed, ("src/hello.py",))
            replayed = manager.apply_patch(workspace, patch, ("src/",))
            self.assertEqual(replayed, changed, "replaying a completed patch must be idempotent")
            self.assertIn("return 2", manager.cumulative_patch(workspace))
            manager.cleanup(workspace, {workspace.workspace_id})
            self.assertFalse(workspace.path.exists())

    def test_workspace_recovers_partial_patch_after_hard_process_termination(self):
        import subprocess
        import sys
        import time

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            source.mkdir()
            subprocess.run(["git", "init", str(source)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(source), "config", "user.email", "test@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(source), "config", "user.name", "Test"], check=True)
            (source / "src").mkdir()
            (source / "src" / "one.py").write_text("value = 1\n", encoding="utf-8")
            (source / "src" / "two.py").write_text("value = 10\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(source), "add", "src"], check=True)
            subprocess.run(["git", "-C", str(source), "commit", "-m", "base"], check=True, capture_output=True)
            manager = WorkspaceManager(root / "workspaces")
            workspace = manager.create(source, "task-crash")
            before = {
                "src/one.py": (workspace.path / "src" / "one.py").read_bytes(),
                "src/two.py": (workspace.path / "src" / "two.py").read_bytes(),
            }
            patch_text = """diff --git a/src/one.py b/src/one.py
--- a/src/one.py
+++ b/src/one.py
@@ -1 +1 @@
-value = 1
+value = 2
diff --git a/src/two.py b/src/two.py
--- a/src/two.py
+++ b/src/two.py
@@ -1 +1 @@
-value = 10
+value = 20
"""
            patch_file = root / "candidate.patch"
            patch_file.write_text(patch_text, encoding="utf-8")
            ready_file = root / "partial-apply-ready"
            child = r"""
import sys
import time
from pathlib import Path
from glow_independence.workspace import WorkspaceManager

manager_root = Path(sys.argv[1])
workspace_id = sys.argv[2]
source = Path(sys.argv[3])
task_id = sys.argv[4]
patch_path = Path(sys.argv[5])
ready_path = Path(sys.argv[6])
manager = WorkspaceManager(manager_root)
workspace = manager.resolve(workspace_id, source, sys.argv[7], task_id)
original_git = manager._git

def interrupt_after_first_file(args, *, cwd=None):
    if args[:1] == ["apply"] and "--check" not in args:
        full_patch = Path(args[-1]).read_text(encoding="utf-8")
        first_file_patch = "diff --git " + full_patch.split("diff --git ", 1)[1].split("diff --git ", 1)[0]
        partial_path = manager_root / "first-only.patch"
        partial_path.write_text(first_file_patch, encoding="utf-8")
        original_git(["apply", str(partial_path)], cwd=cwd)
        ready_path.write_text("partial", encoding="utf-8")
        while True:
            time.sleep(10)
    return original_git(args, cwd=cwd)

manager._git = interrupt_after_first_file
manager.apply_patch(workspace, patch_path.read_text(encoding="utf-8"), ("src/",))
"""
            # Kill after the child has applied only the first file of the multi-file patch.
            process = subprocess.Popen(
                [
                    sys.executable, "-c", child,
                    str(manager.root), workspace.workspace_id, str(source), workspace.task_id,
                    str(patch_file), str(ready_file), workspace.base_revision,
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.monotonic() + 10
                while not ready_file.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                if not ready_file.exists():
                    if process.poll() is None:
                        process.kill()
                    stdout, stderr = process.communicate(timeout=5)
                    self.fail(f"child did not reach partial apply state: {stdout} {stderr}")
                self.assertEqual((workspace.path / "src" / "one.py").read_text(encoding="utf-8"), "value = 2\n")
                self.assertEqual((workspace.path / "src" / "two.py").read_bytes(), before["src/two.py"])
                self.assertTrue(manager._transaction_path(workspace.workspace_id).exists())
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)
            self.assertNotEqual(process.returncode, 0)

            recovered = manager.resolve(workspace.workspace_id, source, workspace.base_revision, workspace.task_id)
            self.assertEqual(
                {
                    "src/one.py": (recovered.path / "src" / "one.py").read_bytes(),
                    "src/two.py": (recovered.path / "src" / "two.py").read_bytes(),
                },
                before,
            )
            self.assertEqual(manager.changed_paths(recovered), ())
            self.assertFalse(manager._transaction_path(workspace.workspace_id).exists())

    def test_workspace_patch_rejects_existing_symlink_traversal(self):
        import subprocess

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            source.mkdir()
            subprocess.run(["git", "init", str(source)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(source), "config", "user.email", "test@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(source), "config", "user.name", "Test"], check=True)
            (source / "src").mkdir()
            (source / "src" / "safe.py").write_text("value = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(source), "add", "src"], check=True)
            subprocess.run(["git", "-C", str(source), "commit", "-m", "base"], check=True, capture_output=True)
            manager = WorkspaceManager(root / "workspaces")
            workspace = manager.create(source, "task-symlink")
            outside = root / "outside"
            outside.mkdir()
            protected = outside / "protected.py"
            protected.write_text("secret = 1\n", encoding="utf-8")
            (workspace.path / "src" / "escape").symlink_to(outside, target_is_directory=True)
            before_paths = manager.changed_paths(workspace)
            patch_text = """diff --git a/src/escape/protected.py b/src/escape/protected.py
--- a/src/escape/protected.py
+++ b/src/escape/protected.py
@@ -1 +1 @@
-secret = 1
+secret = 2
"""
            with self.assertRaisesRegex(WorkspaceError, "existing symlink"):
                manager.apply_patch(workspace, patch_text, ("src/",))
            self.assertEqual(protected.read_text(encoding="utf-8"), "secret = 1\n")
            self.assertEqual(manager.changed_paths(workspace), before_paths)

    def test_workspace_patch_failure_rolls_back_every_changed_file(self):
        import subprocess

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            source.mkdir()
            subprocess.run(["git", "init", str(source)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(source), "config", "user.email", "test@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(source), "config", "user.name", "Test"], check=True)
            (source / "src").mkdir()
            source_file = source / "src" / "hello.py"
            source_file.write_text("def value():\n    return 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(source), "add", "src/hello.py"], check=True)
            subprocess.run(["git", "-C", str(source), "commit", "-m", "base"], check=True, capture_output=True)
            manager = WorkspaceManager(root / "workspaces")
            workspace = manager.create(source, "task-rollback")
            original_bytes = (workspace.path / "src" / "hello.py").read_bytes()
            before_paths = manager.changed_paths(workspace)
            candidate = """diff --git a/src/hello.py b/src/hello.py
--- a/src/hello.py
+++ b/src/hello.py
@@ -1,2 +1,2 @@
 def value():
-    return 1
+    return 2
"""
            git = manager._git

            def fail_after_apply(args, *, cwd=None):
                result = git(args, cwd=cwd)
                if args[:2] == ["apply", "--check"]:
                    return result
                if args[:1] == ["apply"]:
                    raise WorkspaceError("simulated failure after file mutation")
                return result

            with patch.object(manager, "_git", side_effect=fail_after_apply):
                with self.assertRaisesRegex(WorkspaceError, "simulated failure"):
                    manager.apply_patch(workspace, candidate, ("src/",))

            self.assertEqual((workspace.path / "src" / "hello.py").read_bytes(), original_bytes)
            self.assertEqual(manager.changed_paths(workspace), before_paths)

    def test_bytecode_is_excluded_without_hiding_source_changes(self):
        import subprocess

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            (source / "src" / "__pycache__").mkdir(parents=True)
            subprocess.run(["git", "init", str(source)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(source), "config", "user.email", "test@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(source), "config", "user.name", "Test"], check=True)
            (source / "src" / "hello.py").write_text("def value():\n    return 1\n", encoding="utf-8")
            tracked_bytecode = source / "src" / "__pycache__" / "tracked.pyc"
            tracked_bytecode.write_bytes(b"compiled-original")
            subprocess.run(["git", "-C", str(source), "add", "src"], check=True)
            subprocess.run(["git", "-C", str(source), "commit", "-m", "base with bytecode"], check=True, capture_output=True)
            manager = WorkspaceManager(root / "workspaces")
            workspace = manager.create(source, "task-bytecode")
            source_file = workspace.path / "src" / "hello.py"
            source_file.write_text("def value():\n    return 2\n", encoding="utf-8")
            (workspace.path / "src" / "__pycache__" / "tracked.pyc").write_bytes(b"compiled-changed")
            (workspace.path / "src" / "__pycache__" / "new.pyc").write_bytes(b"compiled-new")

            self.assertEqual(manager.changed_paths(workspace), ("src/hello.py",))
            patch = manager.cumulative_patch(workspace)
            self.assertIn("src/hello.py", patch)
            self.assertNotIn("tracked.pyc", patch)
            self.assertNotIn("new.pyc", patch)
            self.assertIn("return 2", patch)

    def test_sandbox_disables_python_bytecode_for_fresh_test_reruns(self):
        sandbox = BubblewrapSandbox(executable="/usr/bin/true")
        sandbox.probe = lambda: (True, "synthetic probe")
        process = Mock(returncode=0)

        with tempfile.TemporaryDirectory() as temp:
            with patch("glow_independence.sandbox.subprocess.Popen", return_value=process) as popen:
                sandbox.run(("/usr/bin/true",), worktree=Path(temp))

        args = popen.call_args.args[0]
        triples = [args[index:index + 3] for index in range(len(args) - 2)]
        self.assertIn(["--setenv", "PYTHONDONTWRITEBYTECODE", "1"], triples)
        self.assertIn(["--setenv", "PYTHONPYCACHEPREFIX", "/tmp/pycache"], triples)

    def test_sandbox_file_limit_reserves_truncation_sentinel_byte(self):
        import subprocess
        import sys

        limits = SandboxLimits(output_bytes=17)
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "import resource; print(resource.getrlimit(resource.RLIMIT_FSIZE)[0])",
            ],
            capture_output=True,
            text=True,
            check=True,
            preexec_fn=BubblewrapSandbox._limits(limits),
        )
        self.assertEqual(completed.stdout.strip(), "18")

    def test_sandbox_fails_closed_when_backend_is_absent(self):
        sandbox = BubblewrapSandbox(executable="glow-no-such-sandbox-binary")
        ok, _ = sandbox.probe()
        self.assertFalse(ok)
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(SandboxUnavailable):
                sandbox.run(("/usr/bin/true",), worktree=Path(temp))


if __name__ == "__main__":
    unittest.main(verbosity=2)
