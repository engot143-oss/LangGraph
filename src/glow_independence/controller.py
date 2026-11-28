from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import PurePosixPath
import re
import shlex
from typing import Iterable

from .models import TaskSpec, WorkerRole
from .policy import VerifiedAuthorization, authorization_is_current


class AuthorizationError(RuntimeError):
    pass


class CapabilityError(RuntimeError):
    pass


@dataclass(frozen=True)
class Limits:
    max_concurrent_workers: int = 3
    max_worker_instances: int = 10
    max_depth: int = 2
    max_repairs: int = 2
    paid_calls_enabled: bool = False


class Controller:
    """Deterministic guardrails. Model output never changes these policies."""

    INTERNAL_ROLES = frozenset({WorkerRole.INVESTIGATOR, WorkerRole.TEST_AUTHOR, WorkerRole.BUILDER})
    EXTERNAL_ROLES = frozenset({"bumbleb", "agent7", "glow", "memory-agent"})

    def __init__(self, limits: Limits | None = None) -> None:
        self.limits = limits or Limits()

    def preflight(self, task: TaskSpec, *, authorization: VerifiedAuthorization) -> None:
        task.validate()
        expected = task_scope_digest(task)
        if not task.approved or task.approved_action_digest != expected:
            raise AuthorizationError("task approval is missing or bound to a different scope")
        if not authorization_is_current(authorization, expected):
            raise AuthorizationError("verified authorization is missing, expired, or scope-mismatched")
        if task.paid_model_calls_allowed:
            if not self.limits.paid_calls_enabled:
                raise AuthorizationError("paid model calls are disabled in this build")
            if task.budget_limit_usd <= 0:
                raise AuthorizationError("paid model call budget is missing")
        if task.depth > self.limits.max_depth:
            raise CapabilityError("maximum delegation depth exceeded")

    def authorize_worker(
        self,
        role: WorkerRole | str,
        *,
        active: int,
        total_allocated: int,
        depth: int,
    ) -> WorkerRole:
        try:
            normalized = WorkerRole(role)
        except ValueError as exc:
            if str(role).lower() in self.EXTERNAL_ROLES:
                raise CapabilityError(f"{role} is outside the LangGraph worker pool") from exc
            raise CapabilityError(f"unregistered worker role: {role}") from exc
        if normalized not in self.INTERNAL_ROLES:
            raise CapabilityError("worker role is not approved")
        if active >= self.limits.max_concurrent_workers:
            raise CapabilityError("concurrent worker limit reached")
        if total_allocated >= self.limits.max_worker_instances:
            raise CapabilityError("worker-instance limit reached")
        if depth > self.limits.max_depth:
            raise CapabilityError("delegation depth limit reached")
        return normalized



def task_scope_digest(task: TaskSpec) -> str:
    """Canonical scope hash; excludes the approval field itself."""
    payload = {
        "task_id": task.task_id,
        "objective": task.objective,
        "bug_report": task.bug_report,
        "repository_path": str(task.repository_path.resolve()),
        "source_identity": task.source_identity,
        "source_identity": task.source_identity,
        "acceptance_criteria": list(task.acceptance_criteria),
        "allowed_paths": list(task.allowed_paths),
        "validation_commands": [list(command) for command in task.validation_commands],
        "test_paths": list(task.test_paths),
        "test_first_command": list(task.test_first_command),
        "expected_red_marker": task.expected_red_marker,
        "test_first_exception_reason": task.test_first_exception_reason,
        "paid_model_calls_allowed": task.paid_model_calls_allowed,
        "budget_limit_usd": task.budget_limit_usd,
        "depth": task.depth,
        "parent_task_id": task.parent_task_id,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest()


def action_digest(action: str, target: str, arguments: str) -> str:
    """Stable hash for binding a human approval to one exact action scope."""
    material = "\0".join((action, target, arguments)).encode("utf-8")
    return sha256(material).hexdigest()


def validate_patch_paths(patch: str, allowed_paths: Iterable[str]) -> tuple[str, ...]:
    """Validate every path and reject unsupported rename, copy, binary, and symlink changes."""
    allowed = tuple(PurePosixPath(item) for item in allowed_paths)
    touched: set[str] = set()

    def add_path(raw_path: str) -> None:
        raw_path = raw_path.strip()
        if raw_path == "/dev/null":
            return
        if raw_path.startswith('"'):
            try:
                parts = shlex.split(raw_path)
            except ValueError as exc:
                raise CapabilityError("patch contains malformed quoted path") from exc
            if not parts:
                raise CapabilityError("patch contains an empty path")
            raw_path = parts[0]
        else:
            raw_path = raw_path.split("\t", 1)[0]
        if raw_path.startswith(("a/", "b/")):
            raw_path = raw_path[2:]
        if not raw_path or "\\" in raw_path or re.match(r"^[A-Za-z]:", raw_path):
            raise CapabilityError(f"patch contains unsafe path: {raw_path}")
        path = PurePosixPath(raw_path)
        if path.is_absolute() or not path.parts or any(part in {"..", "."} for part in path.parts):
            raise CapabilityError(f"patch contains unsafe path: {raw_path}")
        if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
            raise CapabilityError("generated Python bytecode paths are not patchable")
        normalized = path.as_posix()
        touched.add(normalized)
        if allowed and not any(path == base or base in path.parents for base in allowed):
            raise CapabilityError(f"patch path is outside approved scope: {normalized}")

    for line in patch.splitlines():
        if line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            raise CapabilityError("patch rename and copy operations are unsupported")
        if re.match(r"^(?:new|old) (?:file )?mode 120000$", line):
            raise CapabilityError("patch symlink changes are unsupported")
        if line.startswith(("GIT binary patch", "Binary files ")):
            raise CapabilityError("binary patches are unsupported")
        if line.startswith("diff --git "):
            try:
                paths = shlex.split(line[len("diff --git "):])
            except ValueError as exc:
                raise CapabilityError("patch contains malformed diff header") from exc
            if len(paths) != 2:
                raise CapabilityError("patch contains ambiguous diff header paths")
            add_path(paths[0])
            add_path(paths[1])
        elif line.startswith(("+++ ", "--- ")):
            add_path(line[4:])

    if not touched:
        raise CapabilityError("patch contains no supported file paths")
    return tuple(sorted(touched))


def memory_sync_allowed(source: str, destination: str) -> bool:
    """Permit only the owner-reported one-way GlowIndex-to-RAG copy."""
    return source == "GlowIndex" and destination == "RAG"
