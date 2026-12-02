from __future__ import annotations

from typing import Annotated, Any, TypedDict
from pathlib import Path
import re
from uuid import uuid4

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from .artifacts import ArtifactStore
from .controller import Controller, task_scope_digest, validate_patch_paths
from .models import AcceptanceStatus, AttemptStatus, ExternalReview, TaskSpec, TaskStatus, WorkerRole, WorkerStatus
from .policy import DenyAllPolicyGate, PolicyGate
from .registry import RegistryError, TaskRegistry
from .sandbox import BubblewrapSandbox
from .workspace import WorkspaceManager
from .workers import NoModelBackend, WorkerBackend, WorkerFactory, execute_worker


def classify_expected_red(result: Any, expected_marker: str) -> dict[str, Any]:
    """Classify a completed unittest run; a marker alone is never red evidence."""
    base = {
        "test_outcome": "UNKNOWN",
        "execution_status": "COMPLETED",
        "expected_red_verified": False,
        "reason": "MALFORMED_TEST_RESULTS",
    }
    if result.timed_out:
        return {**base, "execution_status": "TIMED_OUT", "reason": "EXECUTION_TIMED_OUT"}
    if result.output_truncated:
        return {**base, "execution_status": "TRUNCATED", "reason": "OUTPUT_TRUNCATED"}

    output = result.stdout + "\n" + result.stderr
    ran = re.search(r"(?m)^Ran (\d+) tests? in [0-9.]+s\s*$", output)
    if ran is None:
        return base
    test_count = int(ran.group(1))
    summary = re.search(r"(?m)^(OK(?: \([^\n]+\))?|FAILED \([^\n]+\))\s*$", output)
    if test_count < 1 or summary is None:
        return base

    summary_text = summary.group(1)
    if result.exit_code == 0:
        if summary_text.startswith("OK"):
            return {**base, "test_outcome": "PASSED", "reason": "TESTS_PASSED"}
        return base
    if not summary_text.startswith("FAILED "):
        return base

    failures = re.search(r"failures=(\d+)", summary_text)
    errors = re.search(r"errors=(\d+)", summary_text)
    fail_sections = list(re.finditer(r"(?m)^FAIL: [^\n]+\n", output))
    error_sections = re.search(r"(?m)^ERROR: ", output)
    if (failures is None or int(failures.group(1)) != 1
            or (errors is not None and int(errors.group(1)) != 0)
            or len(fail_sections) != 1 or error_sections is not None):
        return {**base, "test_outcome": "FAILED", "reason": "UNRELATED_OR_INFRASTRUCTURE_FAILURE"}

    section_start = fail_sections[0].end()
    section_end = ran.start()
    failure_body = output[section_start:section_end]
    assertion_lines = [
        line for line in failure_body.splitlines()
        if "AssertionError" in line
    ]
    if not any(expected_marker in line for line in assertion_lines):
        return {**base, "test_outcome": "FAILED", "reason": "EXPECTED_MARKER_NOT_IN_ASSERTION"}
    return {
        "test_outcome": "FAILED",
        "execution_status": "COMPLETED",
        "expected_red_verified": True,
        "reason": "EXPECTED_ASSERTION_FAILURE",
    }


def _append_unique(left: list[dict[str, Any]] | None, right: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Merge graph audit events by stable event_id, preserving first-seen order."""
    result = list(left or [])
    seen = {event.get("event_id") for event in result}
    for event in right or []:
        if event.get("event_id") not in seen:
            result.append(event)
            seen.add(event.get("event_id"))
    return result


class MissionState(TypedDict, total=False):
    task: dict[str, Any]
    ava_state: str
    task_state: str
    registry_task_state: str
    task_version: int
    attempt_id: str
    attempt_number: int
    repair_attempts: int
    finding: dict[str, Any]
    patch_digest: str
    patch_paths: list[str]
    patch_summary: str
    review_request: dict[str, Any]
    review: dict[str, Any]
    outcome: str
    error: str
    events: Annotated[list[dict[str, Any]], _append_unique]
    workspace_id: str
    base_revision: str
    repository_context: dict[str, str]
    checks: list[dict[str, Any]]
    red_test: dict[str, Any]


class GraphBuildError(RuntimeError):
    pass


def task_from_state(state: MissionState) -> TaskSpec:
    raw = dict(state["task"])
    from pathlib import Path
    raw["repository_path"] = Path(raw["repository_path"])
    if "acceptance_criteria" in raw:
        raw["acceptance_criteria"] = tuple(raw["acceptance_criteria"])
    if "allowed_paths" in raw:
        raw["allowed_paths"] = tuple(raw["allowed_paths"])
    if "test_paths" in raw:
        raw["test_paths"] = tuple(raw["test_paths"])
    if "test_first_command" in raw:
        raw["test_first_command"] = tuple(raw["test_first_command"])
    if "validation_commands" in raw:
        raw["validation_commands"] = tuple(tuple(command) for command in raw["validation_commands"])
    return TaskSpec(**raw)


def create_graph(
    *,
    controller: Controller,
    workers: WorkerFactory,
    backend: WorkerBackend | None,
    registry: TaskRegistry,
    artifacts: ArtifactStore,
    checkpointer: Any,
    workspace_manager: WorkspaceManager,
    sandbox: BubblewrapSandbox,
    policy_gate: PolicyGate | None = None,
):
    """Compile the fixed first-slice workflow with a required persistent checkpointer.

    BumbleB is reached only through the external-review interrupt. This graph never
    instantiates BumbleB, Agent7, Glow, or the memory agent as workers.
    """
    if checkpointer is None:
        raise ValueError("persistent checkpointer is required")
    worker_backend = backend or NoModelBackend()
    authority = policy_gate or DenyAllPolicyGate()

    def preflight(state: MissionState) -> dict[str, Any]:
        task = task_from_state(state)
        task.validate()
        observed_source_identity = workspace_manager.source_identity(task.repository_path)
        if observed_source_identity != task.source_identity:
            raise GraphBuildError("source identity changed since task approval")
        scope_digest = task_scope_digest(task)
        verified_authorization = authority.authorize(task, scope_digest)
        controller.preflight(task, authorization=verified_authorization)
        expected_spec = {
            "bug_report": task.bug_report,
            "repository_path": str(task.repository_path.resolve()),
            "source_identity": task.source_identity,
            "acceptance_criteria": list(task.acceptance_criteria),
            "allowed_paths": list(task.allowed_paths),
            "validation_commands": [list(command) for command in task.validation_commands],
            "test_paths": list(task.test_paths),
            "test_first_command": list(task.test_first_command),
            "expected_red_marker": task.expected_red_marker,
            "test_first_exception_reason": task.test_first_exception_reason,
            "scope_digest": scope_digest,
        }
        try:
            record = registry.get_task(task.task_id)
        except RegistryError:
            registry.create_task(task.task_id, task.objective, expected_spec, task.parent_task_id)
            record = registry.get_task(task.task_id)
        if record["objective"] != task.objective or record["spec"] != expected_spec:
            raise GraphBuildError("existing task ID conflicts with the approved task specification")
        if record["state"] == TaskStatus.PROPOSED.value:
            version = registry.transition_task(task.task_id, TaskStatus.APPROVED, record["version"])
            record = registry.get_task(task.task_id)
            if record["version"] != version:
                raise GraphBuildError("task version changed during approval transition")
        if record["state"] == TaskStatus.APPROVED.value:
            version = registry.transition_task(task.task_id, TaskStatus.IN_PROGRESS, record["version"])
        elif record["state"] == TaskStatus.IN_PROGRESS.value:
            version = record["version"]
        else:
            raise GraphBuildError(f"task cannot run from state {record['state']}")
        ready, reason = sandbox.probe()
        if not ready:
            registry.transition_task(task.task_id, TaskStatus.BLOCKED, version)
            return {"task_state": TaskStatus.BLOCKED.value, "error": f"sandbox unavailable: {reason}",
                    "events": [{"event_id": f"{task.task_id}:sandbox-blocked", "kind": "sandbox_blocked"}]}
        workspace = workspace_manager.create(
            task.repository_path, task.task_id, expected_source_identity=task.source_identity
        )
        repo_context = workspace_manager.collect_context(workspace, task.allowed_paths)
        return {"task_state": TaskStatus.IN_PROGRESS.value, "task_version": version,
                "workspace_id": workspace.workspace_id, "base_revision": workspace.base_revision,
                "repository_context": repo_context,
                "events": [{"event_id": f"{task.task_id}:preflight", "kind": "preflight_passed", "authorization_evidence_id": verified_authorization.evidence_id}] }

    def plan(state: MissionState) -> dict[str, Any]:
        task = task_from_state(state)
        attempt_id = state.get("attempt_id") or f"{task.task_id}-attempt-1"
        attempt_number = state.get("attempt_number", 1)
        try:
            registry.create_attempt(attempt_id, task.task_id, attempt_number)
        except Exception as exc:
            raise GraphBuildError(f"could not create attempt record: {type(exc).__name__}") from exc
        registry.transition_attempt(attempt_id, AttemptStatus.RUNNING)
        return {"attempt_id": attempt_id, "attempt_number": attempt_number,
                "events": [{"event_id": f"{attempt_id}:started", "kind": "attempt_started"}]}

    def investigator(state: MissionState) -> dict[str, Any]:
        task = task_from_state(state)
        active, total = registry.worker_counts()
        worker_id, role, skill = workers.create(WorkerRole.INVESTIGATOR, active=active, total_allocated=total,
                                                depth=task.depth, worker_id=f"{state['attempt_id']}:investigator")
        worker_id = registry.create_worker(
            worker_id, state["attempt_id"], role.value,
            max_concurrent=controller.limits.max_concurrent_workers,
            max_total=controller.limits.max_worker_instances,
        )
        registry.transition_worker(worker_id, WorkerStatus.APPROVED)
        registry.transition_worker(worker_id, WorkerStatus.RUNNING)
        operation_id = f"{worker_id}:model-call"
        registry.begin_operation(operation_id, task.task_id, "worker-model-call")
        try:
            result = execute_worker(worker_backend, worker_id=worker_id, role=role, task=task, skill=skill,
                                    context={"bug_report": task.bug_report, "repository_path": str(task.repository_path),
                                             "repository_context": state.get("repository_context", {}),
                                             "base_revision": state.get("base_revision")},
                                    attempt_id=state["attempt_id"])
        except Exception as exc:
            registry.finish_operation(operation_id, "Unknown", {"exception_type": type(exc).__name__})
            registry.transition_worker(worker_id, WorkerStatus.FAILED, type(exc).__name__)
            raise
        registry.finish_operation(operation_id, "Succeeded", {"outcome": result.outcome, "usage": result.usage})
        registry.transition_worker(worker_id, WorkerStatus.STOPPING)
        registry.transition_worker(worker_id, WorkerStatus.RETIRED, "investigation submitted")
        return {"finding": {"summary": result.summary, "evidence": list(result.evidence), "unresolved": list(result.unresolved)},
                "events": [{"event_id": f"{worker_id}:retired", "kind": "worker_retired", "role": role.value}]}

    def test_author(state: MissionState) -> dict[str, Any]:
        task = task_from_state(state)
        if task.test_first_exception_reason:
            raise GraphBuildError("test-author node cannot run for an excepted task")
        active, total = registry.worker_counts()
        worker_id, role, skill = workers.create(WorkerRole.TEST_AUTHOR, active=active, total_allocated=total,
                                                depth=task.depth, worker_id=f"{state['attempt_id']}:test-author")
        worker_id = registry.create_worker(
            worker_id, state["attempt_id"], role.value,
            max_concurrent=controller.limits.max_concurrent_workers,
            max_total=controller.limits.max_worker_instances,
        )
        registry.transition_worker(worker_id, WorkerStatus.APPROVED)
        registry.transition_worker(worker_id, WorkerStatus.RUNNING)
        operation_id = f"{worker_id}:model-call"
        registry.begin_operation(operation_id, task.task_id, "worker-model-call")
        try:
            result = execute_worker(worker_backend, worker_id=worker_id, role=role, task=task, skill=skill,
                                    context={"bug_report": task.bug_report, "finding": state.get("finding", {}),
                                             "repository_context": state.get("repository_context", {}),
                                             "test_paths": list(task.test_paths),
                                             "test_first_command": list(task.test_first_command),
                                             "expected_red_marker": task.expected_red_marker,
                                             "base_revision": state.get("base_revision")},
                                    attempt_id=state["attempt_id"])
        except Exception as exc:
            registry.finish_operation(operation_id, "Unknown", {"exception_type": type(exc).__name__})
            registry.transition_worker(worker_id, WorkerStatus.FAILED, type(exc).__name__)
            raise
        registry.finish_operation(operation_id, "Succeeded", {"outcome": result.outcome, "usage": result.usage})
        try:
            if not result.patch:
                raise GraphBuildError("test author returned no patch")
            test_paths = validate_patch_paths(result.patch, task.test_paths)
            workspace = workspace_manager.resolve(state["workspace_id"], task.repository_path, state["base_revision"], task.task_id)
            applied_paths = workspace_manager.apply_patch(workspace, result.patch, task.test_paths)
            if not set(applied_paths).issubset(set(test_paths)):
                raise GraphBuildError("test author modified a path outside test_paths")
            check = sandbox.run(task.test_first_command, worktree=workspace.path)
            log = artifacts.put_bytes(("STDOUT\n" + check.stdout + "\nSTDERR\n" + check.stderr).encode("utf-8"))
            red_classification = classify_expected_red(check, task.expected_red_marker)
            if not red_classification["expected_red_verified"]:
                raise GraphBuildError(
                    "test-first evidence rejected: " + red_classification["reason"]
                )
            registry.transition_worker(worker_id, WorkerStatus.STOPPING)
            registry.transition_worker(worker_id, WorkerStatus.RETIRED, "expected red test recorded")
            evidence = {
                **red_classification,
                "command": list(task.test_first_command),
                "exit_code": check.exit_code,
                "timed_out": check.timed_out,
                "output_truncated": check.output_truncated,
                "expected_red_marker": task.expected_red_marker,
                "source_identity": task.source_identity,
                "scope_digest": task_scope_digest(task),
                "base_revision": state["base_revision"],
                "stdout_digest": artifacts.put_bytes(check.stdout.encode("utf-8")),
                "stderr_digest": artifacts.put_bytes(check.stderr.encode("utf-8")),
                "log_digest": log,
            }
            return {"red_test": evidence,
                    "events": [{"event_id": f"{worker_id}:red-test", "kind": "expected_red_test_recorded",
                                "paths": list(applied_paths), "log_digest": log}]}
        except Exception as exc:
            registry.transition_worker(worker_id, WorkerStatus.FAILED, type(exc).__name__)
            raise

    def route_after_investigator(state: MissionState) -> str:
        task = task_from_state(state)
        return "builder" if task.test_first_exception_reason or state.get("red_test") else "test_author"

    def builder(state: MissionState) -> dict[str, Any]:
        task = task_from_state(state)
        active, total = registry.worker_counts()
        worker_id, role, skill = workers.create(WorkerRole.BUILDER, active=active, total_allocated=total,
                                                depth=task.depth, worker_id=f"{state['attempt_id']}:builder")
        worker_id = registry.create_worker(
            worker_id, state["attempt_id"], role.value,
            max_concurrent=controller.limits.max_concurrent_workers,
            max_total=controller.limits.max_worker_instances,
        )
        registry.transition_worker(worker_id, WorkerStatus.APPROVED)
        registry.transition_worker(worker_id, WorkerStatus.RUNNING)
        operation_id = f"{worker_id}:model-call"
        registry.begin_operation(operation_id, task.task_id, "worker-model-call")
        try:
            result = execute_worker(worker_backend, worker_id=worker_id, role=role, task=task, skill=skill,
                                    context={"finding": state.get("finding", {}), "previous_review": state.get("review"),
                                             "previous_checks": state.get("checks", []),
                                             "red_test_evidence": state.get("red_test"),
                                             "repository_context": state.get("repository_context", {}),
                                             "base_revision": state.get("base_revision"),
                                             "source_identity": task.source_identity,
                                             "scope_digest": task_scope_digest(task),
                                             "acceptance_criteria": list(task.acceptance_criteria)},
                                    attempt_id=state["attempt_id"])
        except Exception as exc:
            registry.finish_operation(operation_id, "Unknown", {"exception_type": type(exc).__name__})
            registry.transition_worker(worker_id, WorkerStatus.FAILED, type(exc).__name__)
            raise
        registry.finish_operation(operation_id, "Succeeded", {"outcome": result.outcome, "usage": result.usage})
        try:
            if result.patch is None:
                raise GraphBuildError("builder returned no patch")
            builder_patch_paths = validate_patch_paths(result.patch, task.allowed_paths)
            if not task.test_first_exception_reason:
                if not state.get("red_test"):
                    raise GraphBuildError("builder cannot run without expected red-test evidence")
                for path in builder_patch_paths:
                    candidate = Path(path)
                    if any(candidate == Path(test_path) or Path(test_path) in candidate.parents for test_path in task.test_paths):
                        raise GraphBuildError(f"builder patch overlaps test-author scope: {path}")
            workspace = workspace_manager.resolve(state["workspace_id"], task.repository_path, state["base_revision"], task.task_id)
            applied_paths = workspace_manager.apply_patch(workspace, result.patch, task.allowed_paths)
            checks: list[dict[str, Any]] = []
            commands = ((task.test_first_command,) if not task.test_first_exception_reason else ()) + task.validation_commands
            for command in commands:
                result_check = sandbox.run(command, worktree=workspace.path)
                log = artifacts.put_bytes(("STDOUT\n" + result_check.stdout + "\nSTDERR\n" + result_check.stderr).encode("utf-8"))
                checks.append({"command": list(command), "exit_code": result_check.exit_code,
                               "timed_out": result_check.timed_out, "output_truncated": result_check.output_truncated,
                               "source_identity": task.source_identity,
                               "scope_digest": task_scope_digest(task),
                               "base_revision": state["base_revision"],
                               "log_digest": log, "passed": result_check.exit_code == 0 and not result_check.timed_out and not result_check.output_truncated})
                if not checks[-1]["passed"]:
                    break
            cumulative = workspace_manager.cumulative_patch(workspace)
            digest = artifacts.put_bytes(cumulative.encode("utf-8"))
            registry.transition_worker(worker_id, WorkerStatus.STOPPING)
            registry.transition_worker(worker_id, WorkerStatus.RETIRED, "patch and checks submitted")
            registry.transition_attempt(state["attempt_id"], AttemptStatus.SUBMITTED, {
                "patch_digest": digest, "paths": list(applied_paths), "summary": result.summary, "checks": checks,
            })
            failed = not checks or not all(check["passed"] for check in checks)
            return {"patch_digest": digest, "patch_paths": list(applied_paths), "patch_summary": result.summary,
                    "checks": checks, "outcome": "repair_required" if failed else "checks_passed",
                    "events": [{"event_id": f"{worker_id}:patch", "kind": "patch_submitted", "digest": digest,
                                "check_count": len(checks), "checks_passed": not failed}]}
        except Exception as exc:
            registry.transition_worker(worker_id, WorkerStatus.FAILED, type(exc).__name__)
            raise

    def reconcile_review_checkpoint(state: MissionState, task: TaskSpec) -> dict[str, Any] | None:
        """Fail closed if the paused review checkpoint disagrees with durable registry state."""
        task_id = task.task_id
        attempt_id = state.get("attempt_id")
        task_record = registry.get_task(task_id)
        reasons: list[str] = []
        if task_record["state"] != TaskStatus.IN_PROGRESS.value:
            reasons.append(f"registry task state is {task_record['state']}")
        if state.get("task_state") != TaskStatus.IN_PROGRESS.value:
            reasons.append(f"checkpoint task state is {state.get('task_state', 'missing')}")
        if task_record["spec"].get("scope_digest") != task_scope_digest(task):
            reasons.append("registry task scope digest differs from checkpoint task")
        if not attempt_id:
            reasons.append("checkpoint attempt ID is missing")
            attempt = None
        else:
            try:
                attempt = registry.get_attempt(attempt_id)
            except RegistryError:
                attempt = None
                reasons.append("registry attempt is missing")
        if attempt is not None:
            if attempt["task_id"] != task_id:
                reasons.append("registry attempt belongs to another task")
            if attempt["sequence"] != state.get("attempt_number"):
                reasons.append("registry attempt sequence differs from checkpoint")
            if attempt["state"] != AttemptStatus.SUBMITTED.value:
                reasons.append(f"registry attempt state is {attempt['state']}")
            result = attempt.get("result") or {}
            if result.get("patch_digest") != state.get("patch_digest"):
                reasons.append("registry attempt patch digest differs from checkpoint")
            if set(result.get("paths", ())) != set(state.get("patch_paths", ())):
                reasons.append("registry attempt patch paths differ from checkpoint")
            if registry.has_acceptance(task_id, attempt_id):
                reasons.append("registry has an acceptance absent from the paused checkpoint")
        if not reasons:
            return None

        reason = "; ".join(reasons)
        registry_task_state = task_record["state"]
        if task_record["state"] in {
            TaskStatus.PROPOSED.value,
            TaskStatus.APPROVED.value,
            TaskStatus.IN_PROGRESS.value,
        }:
            registry.transition_task(task_id, TaskStatus.BLOCKED, task_record["version"])
            registry_task_state = TaskStatus.BLOCKED.value
        event_id = f"{task_id}:checkpoint-reconciliation:{attempt_id or 'missing'}"
        registry.append_event(
            event_id,
            task_id,
            "checkpoint_reconciliation_blocked",
            {
                "attempt_id": attempt_id,
                "checkpoint_patch_digest": state.get("patch_digest"),
                "registry_attempt_state": attempt["state"] if attempt else "MISSING",
                "registry_task_state": registry_task_state,
                "reasons": reasons,
            },
        )
        return {
            "task_state": TaskStatus.BLOCKED.value,
            "registry_task_state": registry_task_state,
            "outcome": "reconciliation_blocked",
            "error": f"checkpoint/registry reconciliation blocked: {reason}",
            "events": [{
                "event_id": event_id,
                "kind": "checkpoint_reconciliation_blocked",
                "reason": reason,
            }],
        }

    def request_external_review(state: MissionState) -> dict[str, Any]:
        task = task_from_state(state)
        reconciliation = reconcile_review_checkpoint(state, task)
        if reconciliation is not None:
            return reconciliation
        # interrupt must be first; resume re-enters this node from its beginning.
        packet = {
            "reviewer": "BumbleB",
            "task_id": task_from_state(state).task_id,
            "attempt_id": state["attempt_id"],
            "patch_digest": state["patch_digest"],
            "source_identity": task_from_state(state).source_identity,
            "scope_digest": task_scope_digest(task_from_state(state)),
            "base_revision": state["base_revision"],
            "patch_paths": state["patch_paths"],
            "patch_summary": state["patch_summary"],
            "patch_artifact_ref": f"artifact://sha256/{state['patch_digest']}",
            "acceptance_criteria": list(task_from_state(state).acceptance_criteria),
            "deterministic_checks": state.get("checks", []),
            "test_first_red_evidence": state.get("red_test"),
        }
        response = interrupt(packet)
        review = ExternalReview(**response)
        review.validate(
            expected_task=packet["task_id"],
            expected_attempt=packet["attempt_id"],
            expected_digest=packet["patch_digest"],
            expected_source_identity=packet["source_identity"],
            expected_scope_digest=packet["scope_digest"],
        )
        status = {"accepted": AcceptanceStatus.ACCEPTED,
                  "repair_required": AcceptanceStatus.REPAIR_REQUIRED,
                  "rejected": AcceptanceStatus.REJECTED}[review.decision]
        acceptance_id = f"{review.task_id}:{review.attempt_id}:{review.patch_digest}:{review.decision}"
        registry.record_acceptance(acceptance_id, review.task_id, review.attempt_id, review.patch_digest,
                                   status, review.reviewer, [
                                       *review.evidence,
                                       {"source_identity": packet["source_identity"],
                                        "scope_digest": packet["scope_digest"],
                                        "base_revision": packet["base_revision"]},
                                   ])
        return {"review": response, "outcome": review.decision,
                "events": [{"event_id": f"{acceptance_id}:review", "kind": "external_review_recorded", "reviewer": "BumbleB", "decision": review.decision}]}

    def route_after_builder(state: MissionState) -> str:
        if state.get("outcome") == "checks_passed":
            return "review"
        if state.get("repair_attempts", 0) < controller.limits.max_repairs:
            return "repair"
        return "blocked"

    def route_after_review(state: MissionState) -> str:
        decision = state.get("outcome")
        if decision == "accepted":
            return "complete"
        if decision == "repair_required" and state.get("repair_attempts", 0) < controller.limits.max_repairs:
            return "repair"
        return "blocked"

    def new_repair_attempt(state: MissionState) -> dict[str, Any]:
        task_id = task_from_state(state).task_id
        next_number = state.get("attempt_number", 1) + 1
        attempt_id = f"{task_id}-attempt-{next_number}"
        registry.create_attempt(attempt_id, task_id, next_number)
        registry.transition_attempt(attempt_id, AttemptStatus.RUNNING)
        return {"attempt_id": attempt_id, "attempt_number": next_number,
                "repair_attempts": state.get("repair_attempts", 0) + 1,
                "events": [{"event_id": f"{attempt_id}:started", "kind": "repair_attempt_started"}]}

    def finish(state: MissionState) -> dict[str, Any]:
        task = task_from_state(state)
        current = registry.get_task(task.task_id)
        registry.transition_task(task.task_id, TaskStatus.COMPLETED, current["version"])
        return {"task_state": TaskStatus.COMPLETED.value,
                "events": [{"event_id": f"{task.task_id}:completed", "kind": "task_completed"}]}

    def block(state: MissionState) -> dict[str, Any]:
        task = task_from_state(state)
        current = registry.get_task(task.task_id)
        if current["state"] == TaskStatus.IN_PROGRESS.value:
            registry.transition_task(task.task_id, TaskStatus.BLOCKED, current["version"])
        error = state.get("error") or "external review did not accept within repair limit"
        return {"task_state": TaskStatus.BLOCKED.value, "error": error,
                "events": [{"event_id": f"{task.task_id}:blocked", "kind": "task_blocked", "reason": error}]}

    builder_graph = StateGraph(MissionState)
    builder_graph.add_node("preflight", preflight)
    builder_graph.add_node("plan", plan)
    builder_graph.add_node("investigator", investigator)
    builder_graph.add_node("test_author", test_author)
    builder_graph.add_node("builder", builder)
    builder_graph.add_node("bumbleb_review", request_external_review)
    builder_graph.add_node("new_repair_attempt", new_repair_attempt)
    builder_graph.add_node("finish", finish)
    builder_graph.add_node("block", block)
    builder_graph.add_edge(START, "preflight")
    builder_graph.add_edge("preflight", "plan")
    builder_graph.add_edge("plan", "investigator")
    builder_graph.add_conditional_edges("investigator", route_after_investigator,
                                        {"test_author": "test_author", "builder": "builder"})
    builder_graph.add_edge("test_author", "builder")
    builder_graph.add_conditional_edges("builder", route_after_builder,
                                        {"review": "bumbleb_review", "repair": "new_repair_attempt", "blocked": "block"})
    builder_graph.add_conditional_edges("bumbleb_review", route_after_review,
                                        {"complete": "finish", "repair": "new_repair_attempt", "blocked": "block"})
    builder_graph.add_edge("new_repair_attempt", "investigator")
    builder_graph.add_edge("finish", END)
    builder_graph.add_edge("block", END)
    return builder_graph.compile(checkpointer=checkpointer)


def safe_sqlite_checkpointer(connection):
    """Create saver with pickle fallback disabled; caller owns the SQLite connection."""
    from langgraph.checkpoint.sqlite import SqliteSaver
    return SqliteSaver(connection, serde=JsonPlusSerializer(pickle_fallback=False))
