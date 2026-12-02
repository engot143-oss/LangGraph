from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import AcceptanceStatus, AttemptStatus, TaskStatus, WorkerStatus


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class RegistryError(RuntimeError):
    pass


class StaleUpdate(RegistryError):
    pass


TASK_TRANSITIONS = {
    TaskStatus.PROPOSED.value: {TaskStatus.APPROVED.value, TaskStatus.REJECTED.value, TaskStatus.BLOCKED.value},
    TaskStatus.APPROVED.value: {TaskStatus.IN_PROGRESS.value, TaskStatus.CANCELLED.value, TaskStatus.BLOCKED.value},
    TaskStatus.IN_PROGRESS.value: {TaskStatus.COMPLETED.value, TaskStatus.BLOCKED.value, TaskStatus.FAILED.value, TaskStatus.CANCELLED.value},
    TaskStatus.BLOCKED.value: {TaskStatus.APPROVED.value, TaskStatus.CANCELLED.value, TaskStatus.FAILED.value},
    TaskStatus.FAILED.value: set(),
    TaskStatus.CANCELLED.value: set(),
    TaskStatus.REJECTED.value: set(),
    TaskStatus.COMPLETED.value: set(),
}
ATTEMPT_TRANSITIONS = {
    AttemptStatus.PENDING.value: {AttemptStatus.RUNNING.value, AttemptStatus.BLOCKED.value, AttemptStatus.CANCELLED.value},
    AttemptStatus.RUNNING.value: {AttemptStatus.SUBMITTED.value, AttemptStatus.BLOCKED.value, AttemptStatus.FAILED.value, AttemptStatus.CANCELLED.value},
    AttemptStatus.SUBMITTED.value: set(),
    AttemptStatus.BLOCKED.value: set(),
    AttemptStatus.FAILED.value: set(),
    AttemptStatus.CANCELLED.value: set(),
}
WORKER_TRANSITIONS = {
    WorkerStatus.PROPOSED.value: {WorkerStatus.APPROVED.value, WorkerStatus.REJECTED.value, WorkerStatus.CANCELLED.value},
    WorkerStatus.APPROVED.value: {WorkerStatus.RUNNING.value, WorkerStatus.CANCELLED.value, WorkerStatus.FAILED.value},
    WorkerStatus.RUNNING.value: {WorkerStatus.STOPPING.value, WorkerStatus.FAILED.value, WorkerStatus.CANCELLED.value},
    WorkerStatus.STOPPING.value: {WorkerStatus.RETIRED.value, WorkerStatus.FAILED.value},
    WorkerStatus.RETIRED.value: set(),
    WorkerStatus.REJECTED.value: set(),
    WorkerStatus.FAILED.value: set(),
    WorkerStatus.CANCELLED.value: set(),
}


class TaskRegistry:
    """SQLite is authoritative for task/attempt/worker status; graph checkpoints are not."""

    def __init__(self, db_path: Path | str) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=10, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._setup()

    def _setup(self) -> None:
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS tasks(
            task_id TEXT PRIMARY KEY, parent_id TEXT, objective TEXT NOT NULL,
            state TEXT NOT NULL, spec_json TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS attempts(
            attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_id),
            sequence INTEGER NOT NULL, state TEXT NOT NULL, result_json TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE(task_id, sequence)
        );
        CREATE TABLE IF NOT EXISTS workers(
            worker_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
            role TEXT NOT NULL, state TEXT NOT NULL, termination_reason TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS acceptances(
            acceptance_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_id),
            attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id), artifact_digest TEXT NOT NULL,
            state TEXT NOT NULL, reviewer TEXT NOT NULL, evidence_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS events(
            event_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_id),
            kind TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS operations(
            operation_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_id),
            kind TEXT NOT NULL, state TEXT NOT NULL, outcome_json TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        PRAGMA user_version=1;
        """)

    def close(self) -> None:
        self.conn.close()

    def create_task(self, task_id: str, objective: str, spec: dict[str, Any], parent_id: str | None = None) -> None:
        now = utc_now()
        try:
            with self.conn:
                self.conn.execute(
                    "INSERT INTO tasks(task_id,parent_id,objective,state,spec_json,version,created_at,updated_at) VALUES(?,?,?,?,?,0,?,?)",
                    (task_id, parent_id, objective, TaskStatus.PROPOSED.value, json.dumps(spec, sort_keys=True), now, now),
                )
        except sqlite3.IntegrityError as exc:
            raise RegistryError(f"task already exists or parent is missing: {task_id}") from exc

    def get_task(self, task_id: str) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise RegistryError(f"unknown task: {task_id}")
        result = dict(row)
        result["spec"] = json.loads(result.pop("spec_json"))
        return result

    def get_attempt(self, attempt_id: str) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        if row is None:
            raise RegistryError(f"unknown attempt: {attempt_id}")
        result = dict(row)
        result["result"] = json.loads(result.pop("result_json")) if result.get("result_json") else None
        return result

    def has_acceptance(self, task_id: str, attempt_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM acceptances WHERE task_id=? AND attempt_id=? LIMIT 1",
            (task_id, attempt_id),
        ).fetchone()
        return row is not None

    def transition_task(self, task_id: str, new_state: TaskStatus, expected_version: int) -> int:
        current = self.get_task(task_id)
        if current["version"] != expected_version:
            raise StaleUpdate(f"task version {current['version']} does not match expected {expected_version}")
        if new_state.value not in TASK_TRANSITIONS[current["state"]]:
            raise RegistryError(f"invalid task transition {current['state']} -> {new_state.value}")
        now = utc_now()
        with self.conn:
            cur = self.conn.execute(
                "UPDATE tasks SET state=?,version=version+1,updated_at=? WHERE task_id=? AND version=?",
                (new_state.value, now, task_id, expected_version),
            )
            if cur.rowcount != 1:
                raise StaleUpdate("task changed during transition")
        return expected_version + 1

    def create_attempt(self, attempt_id: str, task_id: str, sequence: int) -> None:
        row = self.conn.execute("SELECT task_id,sequence,state FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        if row is not None:
            if row["task_id"] == task_id and row["sequence"] == sequence:
                return
            raise RegistryError("conflicting duplicate attempt id")
        same_sequence = self.conn.execute("SELECT attempt_id FROM attempts WHERE task_id=? AND sequence=?", (task_id, sequence)).fetchone()
        if same_sequence is not None:
            raise RegistryError("attempt sequence already belongs to another attempt")
        now = utc_now()
        with self.conn:
            self.conn.execute(
                "INSERT INTO attempts(attempt_id,task_id,sequence,state,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (attempt_id, task_id, sequence, AttemptStatus.PENDING.value, now, now),
            )

    def transition_attempt(self, attempt_id: str, new_state: AttemptStatus, result: dict[str, Any] | None = None) -> None:
        row = self.conn.execute("SELECT state FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        if row is None:
            raise RegistryError(f"unknown attempt: {attempt_id}")
        if row["state"] == new_state.value:
            return
        if new_state.value not in ATTEMPT_TRANSITIONS[row["state"]]:
            raise RegistryError(f"invalid attempt transition {row['state']} -> {new_state.value}")
        with self.conn:
            self.conn.execute(
                "UPDATE attempts SET state=?,result_json=?,updated_at=? WHERE attempt_id=?",
                (new_state.value, json.dumps(result, sort_keys=True) if result is not None else None, utc_now(), attempt_id),
            )

    def worker_counts(self) -> tuple[int, int]:
        active = self.conn.execute("SELECT COUNT(*) FROM workers WHERE state IN ('Proposed','Approved','Running','Stopping')").fetchone()[0]
        total = self.conn.execute("SELECT COUNT(*) FROM workers").fetchone()[0]
        return int(active), int(total)

    def create_worker(self, worker_id: str, attempt_id: str, role: str, *, max_concurrent: int, max_total: int) -> str:
        # Reserve under an immediate transaction so concurrent graph runs cannot oversubscribe.
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            existing = self.conn.execute(
                "SELECT attempt_id,role FROM workers WHERE worker_id=?", (worker_id,)
            ).fetchone()
            if existing is not None:
                if existing["attempt_id"] != attempt_id or existing["role"] != role:
                    raise RegistryError("worker id conflicts with another allocation")
                previous = self.conn.execute(
                    "SELECT worker_id FROM workers WHERE attempt_id=? AND role=?",
                    (attempt_id, role),
                ).fetchall()
                suffixes = [1]
                prefix = worker_id + ":replay-"
                for row in previous:
                    candidate = row["worker_id"]
                    if candidate.startswith(prefix):
                        try:
                            suffixes.append(int(candidate[len(prefix):]))
                        except ValueError:
                            continue
                worker_id = f"{worker_id}:replay-{max(suffixes) + 1}"
            active, total = self.worker_counts()
            if active >= max_concurrent or total >= max_total:
                raise RegistryError("worker allocation limit reached")
            now = utc_now()
            self.conn.execute(
                "INSERT INTO workers(worker_id,attempt_id,role,state,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (worker_id, attempt_id, role, WorkerStatus.PROPOSED.value, now, now),
            )
            self.conn.commit()
            return worker_id
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    def transition_worker(self, worker_id: str, new_state: WorkerStatus, reason: str | None = None) -> None:
        row = self.conn.execute("SELECT state FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
        if row is None:
            raise RegistryError(f"unknown worker: {worker_id}")
        if new_state.value not in WORKER_TRANSITIONS[row["state"]]:
            raise RegistryError(f"invalid worker transition {row['state']} -> {new_state.value}")
        with self.conn:
            self.conn.execute(
                "UPDATE workers SET state=?,termination_reason=?,updated_at=? WHERE worker_id=?",
                (new_state.value, reason, utc_now(), worker_id),
            )

    def record_acceptance(self, acceptance_id: str, task_id: str, attempt_id: str, digest: str, state: AcceptanceStatus, reviewer: str, evidence: list[dict[str, Any]]) -> bool:
        if reviewer.lower() != "bumbleb":
            raise RegistryError("acceptance requires independent BumbleB review")
        if not evidence:
            raise RegistryError("acceptance requires evidence")
        evidence_json = json.dumps(evidence, sort_keys=True)
        existing = self.conn.execute("SELECT task_id,attempt_id,artifact_digest,state,reviewer,evidence_json FROM acceptances WHERE acceptance_id=?", (acceptance_id,)).fetchone()
        expected = (task_id, attempt_id, digest, state.value, reviewer, evidence_json)
        if existing is not None:
            if tuple(existing) == expected:
                return False
            raise RegistryError("conflicting duplicate acceptance id")
        with self.conn:
            self.conn.execute(
                "INSERT INTO acceptances VALUES(?,?,?,?,?,?,?,?)",
                (acceptance_id, task_id, attempt_id, digest, state.value, reviewer, evidence_json, utc_now()),
            )
        return True

    def begin_operation(self, operation_id: str, task_id: str, kind: str) -> None:
        """Durably claim before a side effect; an existing claim blocks blind replay."""
        now = utc_now()
        try:
            with self.conn:
                self.conn.execute(
                    "INSERT INTO operations(operation_id,task_id,kind,state,created_at,updated_at) VALUES(?,?,?,'Started',?,?)",
                    (operation_id, task_id, kind, now, now),
                )
        except sqlite3.IntegrityError as exc:
            row = self.conn.execute("SELECT state FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            raise RegistryError(f"operation already claimed with state {row['state'] if row else 'UNKNOWN'}; reconcile before retry") from exc

    def finish_operation(self, operation_id: str, state: str, outcome: dict[str, Any] | None = None) -> None:
        if state not in {"Succeeded", "Failed", "Unknown"}:
            raise ValueError("invalid operation terminal state")
        with self.conn:
            cur = self.conn.execute(
                "UPDATE operations SET state=?,outcome_json=?,updated_at=? WHERE operation_id=? AND state='Started'",
                (state, json.dumps(outcome, sort_keys=True) if outcome is not None else None, utc_now(), operation_id),
            )
            if cur.rowcount != 1:
                raise RegistryError("operation was not in Started state")

    def append_event(self, event_id: str, task_id: str, kind: str, payload: dict[str, Any]) -> bool:
        """Idempotent event insert; returns False for an already-recorded event ID."""
        with self.conn:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO events(event_id,task_id,kind,payload_json,created_at) VALUES(?,?,?,?,?)",
                (event_id, task_id, kind, json.dumps(payload, sort_keys=True), utc_now()),
            )
        return cur.rowcount == 1
