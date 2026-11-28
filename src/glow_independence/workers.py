from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Protocol
from uuid import uuid4

from .controller import Controller
from .models import TaskSpec, WorkerResult, WorkerRole


BUILTIN_SKILLS = {
    "investigator": """Inspect the supplied repository context and bug report. Return observed facts, hypotheses labeled as such, reproduction ideas, relevant file paths, and unresolved questions. Do not edit files or execute repository code.""",
    "test_author": """Write or update only the approved tests that capture the reported bug. Return a unified diff limited to approved test_paths. Do not edit implementation files or weaken unrelated assertions. The test-first command must fail with the exact expected red marker before any builder runs.""",
    "builder": """Implement only the approved bug fix after the approved test-first check has failed for the expected reason. Return a unified diff limited to approved non-test paths, explain the root cause as observation or inference, and map changes to acceptance criteria. Never modify the tests authored for this task.""",
}


@dataclass(frozen=True)
class Skill:
    skill_id: str
    version: str
    body: str
    digest: str


class SkillCatalog:
    """Small trusted catalog; retrieved skill content never grants capabilities."""

    def __init__(self, skills: dict[str, str] | None = None) -> None:
        entries = skills or BUILTIN_SKILLS
        self._skills = {
            role: Skill(role, "1", body, sha256(body.encode("utf-8")).hexdigest())
            for role, body in entries.items()
        }

    def get_for_role(self, role: WorkerRole) -> Skill:
        try:
            return self._skills[role.value]
        except KeyError as exc:
            raise ValueError(f"no approved skill for role {role.value}") from exc


class WorkerBackend(Protocol):
    def invoke(self, *, role: WorkerRole, task: TaskSpec, skill: Skill, context: dict[str, Any]) -> dict[str, Any]: ...


class ProviderUnavailable(RuntimeError):
    pass


class NoModelBackend:
    """Default backend. Fails closed instead of making paid or unconfigured calls."""

    def invoke(self, *, role: WorkerRole, task: TaskSpec, skill: Skill, context: dict[str, Any]) -> dict[str, Any]:
        raise ProviderUnavailable("No model backend is configured; no model call was made")


class WorkerFactory:
    def __init__(self, controller: Controller, skills: SkillCatalog | None = None) -> None:
        self.controller = controller
        self.skills = skills or SkillCatalog()
        self.allocated = 0

    def create(self, role: WorkerRole | str, *, active: int, total_allocated: int, depth: int = 0, worker_id: str | None = None) -> tuple[str, WorkerRole, Skill]:
        approved = self.controller.authorize_worker(
            role, active=active, total_allocated=total_allocated, depth=depth
        )
        return worker_id or f"worker-{uuid4()}", approved, self.skills.get_for_role(approved)


def execute_worker(
    backend: WorkerBackend,
    *, worker_id: str,
    role: WorkerRole,
    task: TaskSpec,
    skill: Skill,
    context: dict[str, Any],
    attempt_id: str,
) -> WorkerResult:
    raw = backend.invoke(role=role, task=task, skill=skill, context=context)
    if not isinstance(raw, dict):
        raise TypeError("worker backend must return an object")
    if raw.get("worker_id") not in (None, worker_id):
        raise ValueError("worker result contains a mismatched worker id")
    summary = raw.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("worker result summary is required")
    patch = raw.get("patch")
    if role in {WorkerRole.TEST_AUTHOR, WorkerRole.BUILDER} and not isinstance(patch, str):
        raise ValueError(f"{role.value} must return a patch string")
    return WorkerResult(
        worker_id=worker_id,
        task_id=task.task_id,
        attempt_id=attempt_id,
        role=role,
        summary=summary,
        outcome=str(raw.get("outcome", "submitted")),
        evidence=tuple(raw.get("evidence", ())),
        patch=patch,
        unresolved=tuple(raw.get("unresolved", ())),
        usage=raw.get("usage", {"status": "UNKNOWN"}),
    )
