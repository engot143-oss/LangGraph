from __future__ import annotations

import argparse
import importlib.util
import json
import platform
import shutil
import sqlite3
import sys
from pathlib import Path

from .sandbox import BubblewrapSandbox


def health() -> dict[str, str]:
    report = {
        "python": "Healthy" if sys.version_info >= (3, 12) else "Blocked",
        "sqlite": "Healthy" if sqlite3.sqlite_version_info >= (3, 35, 0) else "Blocked",
        "langgraph": "Healthy" if importlib.util.find_spec("langgraph") else "Blocked",
        "checkpoint_sqlite": "Blocked",
        "sandbox": "Unverified",
        "provider": "Unconfigured",
        "ava_authority": "Unknown",
        "platform": platform.platform(),
    }
    if importlib.util.find_spec("langgraph"):
        try:
            report["checkpoint_sqlite"] = "Healthy" if importlib.util.find_spec("langgraph.checkpoint.sqlite") else "Blocked"
        except (ImportError, ModuleNotFoundError, ValueError):
            report["checkpoint_sqlite"] = "Blocked"
    ready, detail = BubblewrapSandbox().probe()
    report["sandbox"] = "Healthy" if ready else "Blocked"
    report["sandbox_detail"] = detail
    return report


def main() -> None:
    parser = argparse.ArgumentParser(prog="glow-independence")
    parser.add_argument("command", choices=("health", "version"))
    args = parser.parse_args()
    if args.command == "health":
        result = health()
        print(json.dumps(result, indent=2))
        raise SystemExit(0 if all(result[k] == "Healthy" for k in ("python", "sqlite", "langgraph", "checkpoint_sqlite", "sandbox")) else 2)
    print("0.1.0")


if __name__ == "__main__":
    main()
