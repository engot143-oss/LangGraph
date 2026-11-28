from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path

_DIGEST = re.compile(r"^[a-f0-9]{64}$")


class ArtifactStore:
    """Content-addressed artifact store; graph state retains references, not large payloads."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.blobs = self.root / "blobs"
        self.blobs.mkdir(exist_ok=True)

    def put_bytes(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        directory = self.blobs / digest[:2]
        directory.mkdir(exist_ok=True)
        target = directory / digest
        if target.exists():
            if self.get_bytes(digest) != data:
                raise RuntimeError("content-address collision or artifact corruption")
            return digest
        fd, temp_name = tempfile.mkstemp(prefix=".artifact-", dir=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, target)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        return digest

    def get_bytes(self, digest: str) -> bytes:
        if not _DIGEST.fullmatch(digest):
            raise ValueError("invalid artifact digest")
        target = self.blobs / digest[:2] / digest
        data = target.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise RuntimeError("artifact digest mismatch")
        return data

    def path_for(self, digest: str) -> Path:
        if not _DIGEST.fullmatch(digest):
            raise ValueError("invalid artifact digest")
        path = self.blobs / digest[:2] / digest
        if not path.is_file():
            raise FileNotFoundError(digest)
        return path
