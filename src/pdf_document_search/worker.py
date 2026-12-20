"""One-shot background runner for local collection indexing."""

from __future__ import annotations

from pathlib import Path
from threading import Event, Lock, Thread
from typing import Callable

from pdf_document_search.indexing import IndexProgress, IndexSummary, index_collection


class IndexWorker:
    """Run collection indexing in one thread and expose safe progress snapshots."""

    def __init__(
        self,
        database: str | Path,
        collection_id: int,
        *,
        on_progress: Callable[[IndexProgress], None] | None = None,
    ) -> None:
        self._database = database
        self._collection_id = collection_id
        self._on_progress_callback = on_progress
        self._cancel_requested = Event()
        self._lock = Lock()
        self._thread: Thread | None = None
        self._progress: IndexProgress | None = None
        self._result: IndexSummary | None = None
        self._error: Exception | None = None

    def start(self) -> None:
        """Start the worker once; SQLite run control protects other writers."""
        with self._lock:
            if self._thread is not None:
                raise RuntimeError("An index worker can only be started once")
            self._thread = Thread(
                target=self._run,
                name=f"pdf-index-{self._collection_id}",
                daemon=True,
            )
            self._thread.start()

    def _run(self) -> None:
        try:
            result = index_collection(
                self._database,
                self._collection_id,
                cancelled=self._cancel_requested.is_set,
                progress=self._publish,
            )
        except Exception as error:
            with self._lock:
                self._error = error
        else:
            with self._lock:
                self._result = result

    def _publish(self, progress: IndexProgress) -> None:
        with self._lock:
            self._progress = progress
        if self._on_progress_callback is not None:
            self._on_progress_callback(progress)

    def cancel(self) -> None:
        """Request cancellation; the worker stops between document operations."""
        self._cancel_requested.set()

    def join(self, timeout: float | None = None) -> IndexSummary | None:
        """Wait up to timeout and return the result if indexing has completed."""
        thread = self._thread
        if thread is None:
            return None
        thread.join(timeout)
        return self.result if not thread.is_alive() else None

    @property
    def progress(self) -> IndexProgress | None:
        with self._lock:
            return self._progress

    @property
    def result(self) -> IndexSummary | None:
        with self._lock:
            return self._result

    @property
    def error(self) -> Exception | None:
        with self._lock:
            return self._error

    @property
    def state(self) -> str:
        thread = self._thread
        if thread is None:
            return "pending"
        if thread.is_alive():
            return "running"
        if self.error is not None:
            return "failed"
        if self.result is not None and self.result.cancelled:
            return "cancelled"
        return "complete"
