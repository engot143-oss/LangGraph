from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


class GlowIndexReader(Protocol):
    def read_snapshot(self, cursor: str | None = None) -> tuple[list[dict[str, Any]], str | None]: ...


class RagIndexWriter(Protocol):
    def upsert_copy(self, records: list[dict[str, Any]], source_revision: str) -> None: ...


@dataclass(frozen=True)
class SyncReport:
    source: str
    destination: str
    source_revision: str
    copied_records: int
    next_cursor: str | None


class OneWayMemoryAgent:
    """Separate memory-sync boundary. It can read GlowIndex and write only to RAG."""

    def __init__(self, reader: GlowIndexReader, rag_writer: RagIndexWriter) -> None:
        self._reader = reader
        self._rag_writer = rag_writer

    def sync_page(self, source_revision: str, cursor: str | None = None) -> SyncReport:
        if not source_revision.strip():
            raise ValueError("source_revision is required to bind the copy")
        records, next_cursor = self._reader.read_snapshot(cursor)
        if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
            raise TypeError("GlowIndex reader returned an invalid record batch")
        self._rag_writer.upsert_copy(records, source_revision)
        return SyncReport("GlowIndex", "RAG", source_revision, len(records), next_cursor)
