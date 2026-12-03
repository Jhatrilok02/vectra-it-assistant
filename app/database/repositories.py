"""Small data-access helpers used outside the retrieval hot path."""
from __future__ import annotations

import atexit
import logging
import queue
import threading
import time

from sqlalchemy import Engine, func, select

from app.database.connection import session_scope
from app.database.models import Document, DocumentChunk, QueryAudit

log = logging.getLogger(__name__)


class AuditWriter:
    """Writes audit rows on a background thread so the database round trip is not part of
    the employee's response time. Bounded queue: if the database is slow or down, rows
    are dropped with an error log rather than piling up in memory or blocking answers."""

    def __init__(self, maxsize: int = 1000):
        self._q: queue.Queue = queue.Queue(maxsize=maxsize)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.dropped = 0

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="audit-writer", daemon=True)
                self._thread.start()

    def submit(self, engine: Engine | None, fields: dict) -> None:
        self._ensure_thread()
        try:
            self._q.put_nowait((engine, fields))
        except queue.Full:
            self.dropped += 1
            log.error("audit_dropped_queue_full", extra={"request_id": fields.get("request_id")})

    def _loop(self) -> None:
        while True:
            engine, fields = self._q.get()
            try:
                with session_scope(engine) as s:
                    s.add(QueryAudit(**fields))
            except Exception as exc:  # noqa: BLE001
                log.error("audit_write_failed", extra={"request_id": fields.get("request_id"),
                                                       "error": type(exc).__name__})
            finally:
                self._q.task_done()

    def flush(self, timeout_s: float = 10.0) -> bool:
        """Waits until queued rows are written (used at shutdown, by scripts and tests)."""
        deadline = time.monotonic() + timeout_s
        while self._q.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.02)
        return not self._q.unfinished_tasks


_audit_writer = AuditWriter()
# Scripts that call answer() and exit immediately must not lose queued audit rows.
atexit.register(lambda: _audit_writer.flush(5.0))


def write_audit(engine: Engine | None, **fields) -> None:
    """Best-effort and asynchronous: an audit failure never breaks the employee's answer."""
    _audit_writer.submit(engine, fields)


def flush_audit(timeout_s: float = 10.0) -> bool:
    return _audit_writer.flush(timeout_s)


def index_summary(engine: Engine | None = None) -> list[dict]:
    with session_scope(engine) as s:
        rows = s.execute(
            select(
                Document.doc_id,
                Document.title,
                Document.status,
                Document.is_indexed,
                Document.exclusion_reason,
                func.count(DocumentChunk.id).filter(DocumentChunk.is_active.is_(True)).label("active_chunks"),
            )
            .outerjoin(DocumentChunk, DocumentChunk.document_id == Document.id)
            .group_by(Document.id)
            .order_by(Document.doc_id)
        ).all()
    return [r._asdict() for r in rows]
