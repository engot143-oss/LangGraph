from __future__ import annotations

import base64
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from .controller import validate_patch_paths


class WorkspaceError(RuntimeError):
    pass


@dataclass(frozen=True)
class IsolatedWorkspace:
    workspace_id: str
    path: Path
    source_path: Path
    base_revision: str
    task_id: str


class WorkspaceManager:
    """Creates a framework-owned local clone; refuses dirty or ambiguous inputs."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _git(args: list[str], *, cwd: Path | None = None) -> str:
        env = {"PATH": "/usr/bin:/bin", "HOME": tempfile.gettempdir(), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
        completed = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=20, check=False)
        if completed.returncode:
            raise WorkspaceError(completed.stderr.strip()[:1000] or f"git exit {completed.returncode}")
        return completed.stdout.strip()

    @classmethod
    def source_identity(cls, source: Path | str) -> str:
        """Bind an approval to a clean repository revision and its complete Git tree."""
        source_path = Path(source).resolve(strict=True)
        if not source_path.is_dir() or not (source_path / ".git").exists():
            raise WorkspaceError("source must be an existing Git repository")
        top = Path(cls._git(["-C", str(source_path), "rev-parse", "--show-toplevel"])).resolve()
        if top != source_path:
            raise WorkspaceError("repository_path must be the repository root")
        dirty = cls._git(
            ["-C", str(source_path), "status", "--porcelain", "--untracked-files=all"]
        )
        if dirty:
            raise WorkspaceError("source working tree is dirty; approval requires a clean baseline")
        revision = cls._git(["-C", str(source_path), "rev-parse", "HEAD"])
        tree = cls._git(["-C", str(source_path), "rev-parse", "HEAD^{tree}"])
        identity = f"source-v1\\0{revision}\\0{tree}\\0clean"
        return sha256(identity.encode("utf-8")).hexdigest()

    @staticmethod
    def _is_bytecode_path(relative: str) -> bool:
        path = Path(relative)
        return "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}

    def create(
        self,
        source: Path | str,
        task_id: str,
        *,
        expected_source_identity: str | None = None,
    ) -> IsolatedWorkspace:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", task_id):
            raise WorkspaceError("unsafe task id")
        source_path = Path(source).resolve(strict=True)
        if not source_path.is_dir() or not (source_path / ".git").exists():
            raise WorkspaceError("source must be an existing Git repository")
        top = Path(self._git(["-C", str(source_path), "rev-parse", "--show-toplevel"])).resolve()
        if top != source_path:
            raise WorkspaceError("repository_path must be the repository root")
        if expected_source_identity is not None:
            observed_identity = self.source_identity(source_path)
            if observed_identity != expected_source_identity:
                raise WorkspaceError("source identity changed before workspace creation")
        else:
            dirty = self._git(
                ["-C", str(source_path), "status", "--porcelain", "--untracked-files=all"]
            )
            if dirty:
                raise WorkspaceError(
                    "source working tree is dirty; preserve changes and establish a reviewed baseline first"
                )
        base = self._git(["-C", str(source_path), "rev-parse", "HEAD"])
        workspace_key = sha256(f"{task_id}:{source_path}".encode("utf-8")).hexdigest()[:16]
        workspace_id = f"{task_id}-{workspace_key}"
        destination = self.root / workspace_id
        if destination.exists():
            workspace = self.resolve(workspace_id, source_path, base, task_id)
            if expected_source_identity is not None and (
                self.source_identity(workspace.path) != expected_source_identity
                or self.source_identity(source_path) != expected_source_identity
            ):
                raise WorkspaceError("workspace or source identity changed during recovery")
            return workspace

        try:
            self._git(["clone", "--no-hardlinks", "--local", "--", str(source_path), str(destination)])
            self._git(["checkout", "--detach", base], cwd=destination)
            workspace = IsolatedWorkspace(workspace_id, destination.resolve(), source_path, base, task_id)
            if expected_source_identity is not None and (
                self.source_identity(workspace.path) != expected_source_identity
                or self.source_identity(source_path) != expected_source_identity
            ):
                raise WorkspaceError("source identity changed while creating workspace")
            return workspace
        except Exception:
            shutil.rmtree(destination, ignore_errors=True)
            raise

    def _transaction_path(self, workspace_id: str) -> Path:
        return self.root / f".{workspace_id}.rollback.json"

    @staticmethod
    def _fsync_directory(directory: Path) -> None:
        try:
            fd = os.open(directory, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def _persist_transaction(
        self,
        workspace: IsolatedWorkspace,
        snapshot: dict[str, tuple[str, bytes | str, int]],
    ) -> None:
        """Durably journal the pre-patch tree so restart can undo a partial apply."""
        entries: dict[str, dict[str, object]] = {}
        for relative, (kind, value, mode) in snapshot.items():
            entry: dict[str, object] = {"kind": kind, "mode": mode}
            if kind == "file":
                entry["value"] = base64.b64encode(bytes(value)).decode("ascii")
            else:
                entry["value"] = value
            entries[relative] = entry
        payload = json.dumps(
            {
                "version": 1,
                "workspace_id": workspace.workspace_id,
                "base_revision": workspace.base_revision,
                "snapshot": entries,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        fd, temp_name = tempfile.mkstemp(prefix=".rollback-", suffix=".tmp", dir=self.root)
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self._transaction_path(workspace.workspace_id))
            self._fsync_directory(self.root)
        finally:
            temp_path.unlink(missing_ok=True)

    def _remove_transaction(self, workspace_id: str) -> None:
        journal = self._transaction_path(workspace_id)
        journal.unlink(missing_ok=True)
        self._fsync_directory(self.root)

    def _recover_transaction(
        self, workspace_id: str, workspace_path: Path, base_revision: str
    ) -> None:
        """Restore the pre-patch snapshot before a recovered workspace can be used."""
        journal = self._transaction_path(workspace_id)
        if not journal.exists():
            return
        try:
            if journal.stat().st_size > 400_000_000:
                raise WorkspaceError("patch recovery journal exceeds safe size")
            record = json.loads(journal.read_text(encoding="utf-8"))
            if (
                record.get("version") != 1
                or record.get("workspace_id") != workspace_id
                or record.get("base_revision") != base_revision
                or not isinstance(record.get("snapshot"), dict)
            ):
                raise WorkspaceError("patch recovery journal does not match workspace")
            snapshot: dict[str, tuple[str, bytes | str, int]] = {}
            for relative, entry in record["snapshot"].items():
                pure = Path(relative)
                if (
                    not relative
                    or pure.is_absolute()
                    or ".." in pure.parts
                    or ".git" in pure.parts
                    or pure.as_posix() != relative
                    or not isinstance(entry, dict)
                ):
                    raise WorkspaceError("patch recovery journal contains an unsafe path")
                kind = entry.get("kind")
                mode = entry.get("mode")
                value = entry.get("value")
                if kind not in {"file", "dir", "symlink"} or not isinstance(mode, int) or not 0 <= mode <= 0o7777:
                    raise WorkspaceError("patch recovery journal contains invalid metadata")
                if kind == "file":
                    if not isinstance(value, str):
                        raise WorkspaceError("patch recovery journal contains invalid file data")
                    value = base64.b64decode(value, validate=True)
                elif kind == "symlink" and not isinstance(value, str):
                    raise WorkspaceError("patch recovery journal contains invalid symlink data")
                elif kind == "dir":
                    value = ""
                snapshot[relative] = (kind, value, mode)
            self._restore_worktree(workspace_path, snapshot)
            self._remove_transaction(workspace_id)
        except WorkspaceError:
            raise
        except Exception as exc:
            raise WorkspaceError(f"patch recovery failed: {type(exc).__name__}") from exc

    def resolve(self, workspace_id: str, source_path: Path, base_revision: str, task_id: str) -> IsolatedWorkspace:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}-[a-f0-9]{16}", workspace_id):
            raise WorkspaceError("invalid framework workspace id")
        path = (self.root / workspace_id).resolve(strict=True)
        if path.parent != self.root:
            raise WorkspaceError("workspace path escaped managed root")
        observed = self._git(["rev-parse", "HEAD"], cwd=path)
        if observed != base_revision:
            raise WorkspaceError("workspace base revision changed unexpectedly")
        self._recover_transaction(workspace_id, path, base_revision)
        return IsolatedWorkspace(workspace_id, path, source_path.resolve(), base_revision, task_id)

    @staticmethod
    def _snapshot_worktree(root: Path) -> dict[str, tuple[str, bytes | str, int]]:
        snapshot: dict[str, tuple[str, bytes | str, int]] = {}
        total = 0
        for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
            current_path = Path(current)
            relative_dir = current_path.relative_to(root)
            if relative_dir == Path(".") and ".git" in dirs:
                dirs.remove(".git")
            for name in list(dirs):
                path = current_path / name
                relative = path.relative_to(root).as_posix()
                mode = stat.S_IMODE(path.lstat().st_mode)
                if path.is_symlink():
                    dirs.remove(name)
                    snapshot[relative] = ("symlink", os.readlink(path), mode)
                else:
                    snapshot[relative] = ("dir", "", mode)
            for name in files:
                path = current_path / name
                relative = path.relative_to(root).as_posix()
                mode = stat.S_IMODE(path.lstat().st_mode)
                if path.is_symlink():
                    snapshot[relative] = ("symlink", os.readlink(path), mode)
                else:
                    data = path.read_bytes()
                    total += len(data)
                    if total > 256_000_000:
                        raise WorkspaceError("workspace exceeds safe patch snapshot size")
                    snapshot[relative] = ("file", data, mode)
        return snapshot

    @staticmethod
    def _restore_worktree(root: Path, snapshot: dict[str, tuple[str, bytes | str, int]]) -> None:
        current_paths = [
            path for path in root.rglob("*")
            if ".git" not in path.relative_to(root).parts
        ]
        for path in sorted(current_paths, key=lambda item: len(item.parts), reverse=True):
            relative = path.relative_to(root).as_posix()
            old = snapshot.get(relative)
            current_kind = "symlink" if path.is_symlink() else ("dir" if path.is_dir() else "file")
            if old is None or old[0] != current_kind:
                if current_kind == "dir":
                    try:
                        path.rmdir()
                    except OSError:
                        pass
                else:
                    path.unlink(missing_ok=True)

        for relative, (kind, value, mode) in sorted(snapshot.items(), key=lambda item: item[0].count("/")):
            path = root / relative
            if kind == "dir":
                path.mkdir(parents=True, exist_ok=True)
                path.chmod(mode)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.exists():
                shutil.rmtree(path)
            if kind == "symlink":
                path.symlink_to(str(value))
            else:
                path.write_bytes(bytes(value))
                path.chmod(mode)

    def apply_patch(self, workspace: IsolatedWorkspace, patch: str, allowed_paths: tuple[str, ...]) -> tuple[str, ...]:
        self._recover_transaction(workspace.workspace_id, workspace.path, workspace.base_revision)
        if len(patch.encode("utf-8")) > 2_000_000:
            raise WorkspaceError("patch exceeds size limit")
        patch_paths = set(validate_patch_paths(patch, allowed_paths))
        for relative in patch_paths:
            candidate = workspace.path
            for part in Path(relative).parts:
                candidate = candidate / part
                if candidate.is_symlink():
                    raise WorkspaceError(f"patch path traverses an existing symlink: {relative}")
            resolved = candidate.resolve(strict=False)
            if workspace.path not in resolved.parents:
                raise WorkspaceError(f"patch path escapes the workspace: {relative}")
        before = set(self.changed_paths(workspace))
        snapshot = self._snapshot_worktree(workspace.path)
        fd, patch_temp = tempfile.mkstemp(prefix="glow-candidate-", suffix=".patch", dir=self.root)
        os.close(fd)
        patch_file = Path(patch_temp)
        transaction_active = False
        try:
            patch_file.write_text(patch, encoding="utf-8")
            try:
                self._git(["apply", "--check", str(patch_file)], cwd=workspace.path)
            except WorkspaceError as apply_check_error:
                try:
                    self._git(["apply", "--reverse", "--check", str(patch_file)], cwd=workspace.path)
                except WorkspaceError:
                    raise apply_check_error
                observed = set(self.changed_paths(workspace))
                if not patch_paths.issubset(observed):
                    raise apply_check_error
                return tuple(sorted(observed))
            self._persist_transaction(workspace, snapshot)
            transaction_active = True
            self._git(["apply", str(patch_file)], cwd=workspace.path)
            observed = set(self.changed_paths(workspace))
            if observed != before | patch_paths:
                raise WorkspaceError(f"applied paths differ from validated paths: {sorted(observed)!r}")
            self._remove_transaction(workspace.workspace_id)
            transaction_active = False
            return tuple(sorted(observed))
        except Exception as exc:
            if transaction_active:
                try:
                    self._restore_worktree(workspace.path, snapshot)
                    self._remove_transaction(workspace.workspace_id)
                except Exception as rollback_error:
                    raise WorkspaceError(
                        f"patch failed and workspace rollback failed: {type(rollback_error).__name__}"
                    ) from exc
            raise
        finally:
            patch_file.unlink(missing_ok=True)

    def changed_paths(self, workspace: IsolatedWorkspace) -> tuple[str, ...]:
        tracked = set(self._git(["diff", "--name-only", "HEAD"], cwd=workspace.path).splitlines())
        untracked = set(self._git(["ls-files", "--others", "--exclude-standard"], cwd=workspace.path).splitlines())
        changed = tracked | untracked
        return tuple(sorted(path for path in changed if not self._is_bytecode_path(path)))

    def cumulative_patch(self, workspace: IsolatedWorkspace) -> str:
        patch = self._git([
            "diff", "--binary", "HEAD", "--", ".",
            ":(exclude,glob)**/__pycache__/**",
            ":(exclude,glob)**/*.pyc",
            ":(exclude,glob)**/*.pyo",
        ], cwd=workspace.path)
        # Include newly-created files in a cumulative patch without staging user changes.
        untracked = self._git(["ls-files", "--others", "--exclude-standard"], cwd=workspace.path).splitlines()
        for relative in untracked:
            # Python test execution may create bytecode caches; they are not source artifacts.
            if self._is_bytecode_path(relative):
                continue
            path = (workspace.path / relative).resolve(strict=True)
            if workspace.path not in path.parents:
                raise WorkspaceError("untracked artifact escaped workspace")
            data = path.read_bytes()
            if b"\0" in data:
                raise WorkspaceError("binary new-file patches are not supported in v0.1")
            text = data.decode("utf-8")
            patch += f"diff --git a/{relative} b/{relative}\nnew file mode 100644\n--- /dev/null\n+++ b/{relative}\n@@ -0,0 +1,{len(text.splitlines())} @@\n"
            patch += "".join("+" + line for line in text.splitlines(keepends=True))
            if text and not text.endswith("\n"):
                patch += "\n"
        return patch

    def collect_context(self, workspace: IsolatedWorkspace, allowed_paths: tuple[str, ...], *, max_file_bytes: int = 64000, max_total_bytes: int = 256000) -> dict[str, str]:
        tracked = self._git(["ls-files"], cwd=workspace.path).splitlines()
        prefixes = tuple(Path(p).as_posix().rstrip("/") for p in allowed_paths)
        result: dict[str, str] = {}
        total = 0
        for relative in tracked:
            if not any(relative == prefix or relative.startswith(prefix + "/") for prefix in prefixes):
                continue
            name = Path(relative).name.lower()
            if any(token in name for token in ("secret", "credential", "token", "private", ".env", "id_rsa", "id_ed25519")):
                continue
            raw_candidate = workspace.path / relative
            if raw_candidate.is_symlink():
                continue
            candidate = raw_candidate.resolve(strict=True)
            if workspace.path not in candidate.parents or not candidate.is_file():
                continue
            if candidate.stat().st_size > max_file_bytes or total + candidate.stat().st_size > max_total_bytes:
                continue
            data = candidate.read_bytes()
            if b"\0" in data:
                continue
            try:
                content = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            result[relative] = content
            total += len(data)
        return result

    def cleanup(self, workspace: IsolatedWorkspace, owned_workspace_ids: set[str]) -> None:
        if workspace.workspace_id not in owned_workspace_ids:
            raise WorkspaceError("refusing to remove a workspace not proven to be framework-owned")
        path = (self.root / workspace.workspace_id).resolve(strict=True)
        if path.parent != self.root or path == Path(path.anchor):
            raise WorkspaceError("unsafe cleanup path")
        if path != workspace.path.resolve(strict=True):
            raise WorkspaceError("workspace identity/path mismatch")
        shutil.rmtree(path)
