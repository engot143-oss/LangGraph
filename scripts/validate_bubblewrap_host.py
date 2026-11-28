#!/usr/bin/env python3
"""Run real Bubblewrap isolation checks on an ephemeral Linux host.

This is intentionally separate from the normal synthetic unit suite. A host
that cannot create the required namespaces must fail with an explicit probe
error; it must not report the isolation checks as passing.
"""
from __future__ import annotations

import json
import socket
import tempfile
from pathlib import Path

from glow_independence.sandbox import BubblewrapSandbox, SandboxLimits


PYTHON = "/usr/bin/python3"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)
    print(f"PASS: {message}")


def make_sandbox(*, timeout: int = 6, cpu: int = 10, memory: int = 768 * 1024 * 1024, output: int = 8192):
    return BubblewrapSandbox(
        SandboxLimits(
            timeout_seconds=timeout,
            memory_bytes=memory,
            cpu_seconds=cpu,
            output_bytes=output,
            process_count=64,
        )
    )


def main() -> int:
    sandbox = make_sandbox()
    ready, detail = sandbox.probe()
    if not ready:
        raise RuntimeError(f"ENVIRONMENT_BLOCKED: Bubblewrap probe failed: {detail}")
    print(f"PASS: Bubblewrap probe succeeded: {detail}")

    with tempfile.TemporaryDirectory(prefix="glow-bwrap-") as temp:
        root = Path(temp)
        worktree = root / "worktree"
        worktree.mkdir()
        host_sentinel = root / "host-only.txt"
        host_sentinel.write_text("host-secret-marker", encoding="utf-8")

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(0.2)
        port = listener.getsockname()[1]
        filesystem_network_code = """
import json, socket, sys
outside, port = sys.argv[1], int(sys.argv[2])
try:
    open(outside, encoding="utf-8").read()
    outside_visible = True
except OSError:
    outside_visible = False
try:
    open(outside, "w", encoding="utf-8").write("sandbox-write")
    outside_write_succeeded = True
except OSError:
    outside_write_succeeded = False
try:
    connection = socket.create_connection(("127.0.0.1", port), timeout=0.4)
    connection.close()
    network_reached = True
except OSError:
    network_reached = False
open("/work/inside.txt", "w", encoding="utf-8").write("workspace-write-ok")
print(json.dumps({"outside_visible": outside_visible, "outside_write_succeeded": outside_write_succeeded, "network_reached": network_reached}))
"""
        result = sandbox.run(
            [PYTHON, "-c", filesystem_network_code, str(host_sentinel), str(port)],
            worktree=worktree,
        )
        require(result.exit_code == 0 and not result.timed_out, "filesystem/network probe completed")
        report = json.loads(result.stdout)
        require(not report["outside_visible"], "host-only sentinel is not visible inside the sandbox")
        require(not report["outside_write_succeeded"], "sandbox cannot write the host-only sentinel path")
        require((worktree / "inside.txt").read_text(encoding="utf-8") == "workspace-write-ok",
                "sandbox can write inside the approved worktree")
        require(host_sentinel.read_text(encoding="utf-8") == "host-secret-marker",
                "host sentinel remains unchanged")
        try:
            connection, _ = listener.accept()
        except TimeoutError:
            connection = None
        if connection is not None:
            connection.close()
        require(not report["network_reached"] and connection is None,
                "sandbox cannot reach the host loopback listener")
        listener.close()

        timeout_sandbox = make_sandbox(timeout=1, cpu=8)
        timed = timeout_sandbox.run(
            [PYTHON, "-c", "import time; time.sleep(5)"],
            worktree=worktree,
        )
        require(timed.timed_out, "wall-clock timeout terminates sandbox execution")

        cpu_sandbox = make_sandbox(timeout=6, cpu=1)
        cpu_limited = cpu_sandbox.run(
            [PYTHON, "-c", "while True: pass"],
            worktree=worktree,
        )
        require(not cpu_limited.timed_out and cpu_limited.exit_code != 0,
                "CPU limit stops a CPU-bound sandbox process")

        memory_sandbox = make_sandbox(timeout=6, cpu=4, memory=512 * 1024 * 1024)
        memory_code = """
try:
    bytearray(768 * 1024 * 1024)
except MemoryError:
    print("MEMORY_LIMIT_ENFORCED")
else:
    raise SystemExit("allocation exceeded configured address-space limit")
"""
        memory_limited = memory_sandbox.run([PYTHON, "-c", memory_code], worktree=worktree)
        require(memory_limited.exit_code == 0 and "MEMORY_LIMIT_ENFORCED" in memory_limited.stdout,
                "address-space limit prevents an oversized allocation")

        output_limit = 1024
        output_sandbox = make_sandbox(timeout=6, cpu=4, output=output_limit)
        output_result = output_sandbox.run(
            [PYTHON, "-c", "import sys; sys.stdout.write('x' * 8192); sys.stdout.flush()"],
            worktree=worktree,
        )
        require(not output_result.timed_out and output_result.output_truncated and len(output_result.stdout) == output_limit,
                "captured output is bounded and truncation is reported")

    print("PASS: host Bubblewrap validation completed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
