from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
import re
from typing import Any


class TaskStatus(StrEnum):
    PROPOSED = "Proposed"
    APPROVED = "Approved"
    IN_PROGRESS = "InProgress"
    COMPLETED = "Completed"
    BLOCKED = "Blocked"
    FAILED = "Failed"
    CANCELLED = "Cancelled"
    REJECTED = "Rejected"


class AttemptStatus(StrEnum):
    PENDING = "Pending"
    RUNNING = "Running"
    SUBMITTED = "Submitted"
    BLOCKED = "Blocked"
    FAILED = "Failed"
    CANCELLED = "Cancelled"


class WorkerStatus(StrEnum):
    PROPOSED = "Proposed"
    APPROVED = "Approved"
    RUNNING = "Running"
    STOPPING = "Stopping"
    RETIRED = "Retired"
    REJECTED = "Rejected"
    FAILED = "Failed"
    CANCELLED = "Cancelled"


class AcceptanceStatus(StrEnum):
    PENDING = "Pending"
    ACCEPTED = "Accepted"
    REPAIR_REQUIRED = "RepairRequired"
    REJECTED = "Rejected"


class WorkerRole(StrEnum):
    INVESTIGATOR = "investigator"
    TEST_AUTHOR = "test_author"
    BUILDER = "builder"


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    objective: str
    bug_report: str
    repository_path: Path
    acceptance_criteria: tuple[str, ...]
    source_identity: str | None = None
    allowed_paths: tuple[str, ...] = ()
    validation_commands: tuple[tuple[str, ...], ...] = ()
    test_paths: tuple[str, ...] = ()
    test_first_command: tuple[str, ...] = ()
    expected_red_marker: str | None = None
    test_first_exception_reason: str | None = None
    approved: bool = False
    approved_action_digest: str | None = None
    paid_model_calls_allowed: bool = False
    budget_limit_usd: float = 0.0
    depth: int = 0
    parent_task_id: str | None = None

    def validate(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", self.task_id):
            raise ValueError("task_id must be 1-80 safe ASCII letters, digits, underscores, or hyphens")
        if not self.objective.strip() or not self.bug_report.strip():
            raise ValueError("objective and bug_report are required")
        if not isinstance(self.source_identity, str) or not self.source_identity.strip():
            raise ValueError("task must be bound to a source identity")
        if self.depth < 0 or self.depth > 2:
            raise ValueError("task depth must be between 0 and 2")
        if self.budget_limit_usd < 0:
            raise ValueError("budget_limit_usd cannot be negative")
        if self.approved and not self.approved_action_digest:
            raise ValueError("approved task must carry an approval scope digest")
        if self.paid_model_calls_allowed and self.budget_limit_usd <= 0:
            raise ValueError("paid model calls require a positive explicit budget")
        if not self.allowed_paths:
            raise ValueError("at least one explicit repository path must be in scope")
        if not self.validation_commands:
            raise ValueError("at least one fixed acceptance command is required")
        for item in self.allowed_paths:
            candidate = Path(item)
            if candidate.is_absolute() or ".." in candidate.parts:
                raise ValueError(f"unsafe allowed path: {item}")
        for command in self.validation_commands:
            if not command or not Path(command[0]).is_absolute():
                raise ValueError("validation commands must use a fixed absolute executable path")
        tdd_fields = (bool(self.test_paths), bool(self.test_first_command), bool(self.expected_red_marker))
        if self.test_first_exception_reason is not None and (
            not isinstance(self.test_first_exception_reason, str) or not self.test_first_exception_reason.strip()
        ):
            raise ValueError("TDD exception reason cannot be blank")
        if self.test_first_exception_reason:
            if any(tdd_fields):
                raise ValueError("TDD exception cannot be combined with a test-first contract")
        elif not all(tdd_fields):
            raise ValueError("task requires a complete test-first contract or an explicit exception reason")
        for item in self.test_paths:
            candidate = Path(item)
            if candidate.is_absolute() or ".." in candidate.parts:
                raise ValueError(f"unsafe test path: {item}")
            if not any(candidate == Path(scope) or Path(scope) in candidate.parents for scope in self.allowed_paths):
                raise ValueError(f"test path is outside allowed_paths: {item}")
        if self.test_first_command and not Path(self.test_first_command[0]).is_absolute():
            raise ValueError("test-first command must use a fixed absolute executable path")
        if self.expected_red_marker is not None and not self.expected_red_marker.strip():
            raise ValueError("expected_red_marker cannot be blank")


@dataclass(frozen=True)
class WorkerResult:
    worker_id: str
    task_id: str
    attempt_id: str
    role: WorkerRole
    summary: str
    outcome: str
    evidence: tuple[dict[str, Any], ...] = ()
    patch: str | None = None
    unresolved: tuple[str, ...] = ()
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExternalReview:
    reviewer: str
    decision: str
    task_id: str
    attempt_id: str
    patch_digest: str
    source_identity: str
    scope_digest: str
    evidence: tuple[dict[str, Any], ...]
    summary: str

    def validate(
        self, *, expected_task: str, expected_attempt: str, expected_digest: str,
        expected_source_identity: str, expected_scope_digest: str,
    ) -> None:
        if self.reviewer.lower() != "bumbleb":
            raise ValueError("independent acceptance requires BumbleB evidence")
        if self.task_id != expected_task or self.attempt_id != expected_attempt:
            raise ValueError("review is bound to a different task or attempt")
        if self.patch_digest != expected_digest:
            raise ValueError("review is bound to a different patch digest")
        if self.source_identity != expected_source_identity or self.scope_digest != expected_scope_digest:
            raise ValueError("review is bound to a different approved source or scope")
        if self.decision not in {"accepted", "repair_required", "rejected"}:
            raise ValueError("unsupported external review decision")
        if not self.evidence or not self.summary.strip():
            raise ValueError("review requires evidence and a summary")
