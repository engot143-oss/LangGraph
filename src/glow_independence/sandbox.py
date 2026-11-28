from __future__ import annotations

import os
import resource
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence


class SandboxUnavailable(RuntimeError):
    pass


class SandboxViolation(RuntimeError):
    pass


@dataclass(frozen=True)
class SandboxLimits:
    timeout_seconds: int = 60
    memory_bytes: int = 1_500_000_000
    cpu_seconds: int = 45
    output_bytes: int = 2_000_000
    process_count: int = 32


@dataclass(frozen=True)
class CommandResult:
    argv: tuple[str, ...]
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    output_truncated: bool


class BubblewrapSandbox:
    """Linux bwrap executor. Any isolation/probe failure blocks execution."""

    def __init__(self, limits: SandboxLimits | None = None, executable: str = "bwrap") -> None:
        self.limits = limits or SandboxLimits()
        self.executable = shutil.which(executable)

    def probe(self) -> tuple[bool, str]:
        if not self.executable:
            return False, "bubblewrap executable not found"
        try:
            completed = subprocess.run(
                [self.executable, "--unshare-all", "--ro-bind", "/usr", "/usr", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "/usr/bin/true"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                env={"PATH": "/usr/bin:/bin"},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"sandbox probe failed: {type(exc).__name__}"
        if completed.returncode != 0:
            detail = completed.stderr.strip()[:400] or f"probe exit {completed.returncode}"
            return False, detail
        return True, "bubblewrap isolation probe passed"

    @staticmethod
    def _limits(limits: SandboxLimits):
        def apply() -> None:
            resource.setrlimit(resource.RLIMIT_CPU, (limits.cpu_seconds, limits.cpu_seconds))
            resource.setrlimit(resource.RLIMIT_AS, (limits.memory_bytes, limits.memory_bytes))
            # Keep one extra byte so the collector can detect and report truncation.
            file_limit = limits.output_bytes + 1
            resource.setrlimit(resource.RLIMIT_FSIZE, (file_limit, file_limit))
            resource.setrlimit(resource.RLIMIT_NPROC, (limits.process_count, limits.process_count))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        return apply

    def run(self, argv: Sequence[str], *, worktree: Path, cwd: Path | None = None) -> CommandResult:
        ready, reason = self.probe()
        if not ready:
            raise SandboxUnavailable(f"repository code execution blocked: {reason}")
        if not argv or not Path(argv[0]).is_absolute():
            raise SandboxViolation("command must use an absolute executable path")
        root = worktree.resolve(strict=True)
        target_cwd = (cwd or root).resolve(strict=True)
        if not root.is_dir() or (target_cwd != root and root not in target_cwd.parents):
            raise SandboxViolation("working directory must stay inside the isolated worktree")
        bwrap_args = [
            self.executable or "bwrap", "--die-with-parent", "--new-session", "--unshare-all",
            "--ro-bind", "/usr", "/usr",
        ]
        for system_path in ("/bin", "/lib", "/lib64", "/etc"):
            if Path(system_path).exists():
                bwrap_args.extend(["--ro-bind", system_path, system_path])
        bwrap_args.extend([
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--bind", str(root), "/work", "--chdir", "/work" + str(target_cwd.relative_to(root)).replace("\\", "/"),
            "--clearenv", "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
            "--setenv", "HOME", "/tmp", "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--setenv", "PYTHONPYCACHEPREFIX", "/tmp/pycache", "--", *argv,
        ])
        env = {"PATH": "/usr/bin:/bin"}
        with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
            process = subprocess.Popen(
                bwrap_args,
                stdin=subprocess.DEVNULL,
                stdout=stdout_file,
                stderr=stderr_file,
                env=env,
                preexec_fn=self._limits(self.limits),
                close_fds=True,
            )
            timed_out = False
            try:
                process.wait(timeout=self.limits.timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                process.kill()
                process.wait()
            truncated = False
            outputs = []
            for stream in (stdout_file, stderr_file):
                stream.seek(0)
                data = stream.read(self.limits.output_bytes + 1)
                if len(data) > self.limits.output_bytes:
                    data = data[: self.limits.output_bytes]
                    truncated = True
                outputs.append(data.decode("utf-8", errors="replace"))
        return CommandResult(tuple(argv), process.returncode, outputs[0], outputs[1], timed_out, truncated)
