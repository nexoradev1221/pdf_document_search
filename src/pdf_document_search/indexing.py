"""Deterministic, local PDF discovery and transactional collection indexing."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from pdf_document_search.extraction import extract_pdf
from pdf_document_search.storage import connect


@dataclass(frozen=True)
class IndexSummary:
    seen: int
    indexed: int
    failed: int
    removed: int
    cancelled: bool = False
    run_id: int = 0


@dataclass(frozen=True)
class IndexProgress:
    run_id: int
    total_files: int
    processed: int
    indexed: int
    failed: int
    state: str


class IndexAlreadyRunning(RuntimeError):
    """Raised when another live process owns the serialized index writer."""


def _process_is_running(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_process.restype = wintypes.HANDLE
        process = open_process(0x00100000, False, pid)  # SYNCHRONIZE
        if not process:
            return ctypes.get_last_error() == 5  # access denied means the PID exists
        wait_for_single_object = kernel32.WaitForSingleObject
        wait_for_single_object.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        wait_for_single_object.restype = wintypes.DWORD
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        try:
            return wait_for_single_object(process, 0) == 0x00000102  # WAIT_TIMEOUT
        finally:
            close_handle(process)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _start_run(database: str | Path, collection_id: int) -> int:
    """Acquire the SQLite writer slot and mark runs from dead processes as failed."""
    with connect(database) as db:
        db.execute("BEGIN IMMEDIATE")
        active = db.execute(
            "SELECT id, owner_pid FROM index_runs WHERE state='running'"
        ).fetchall()
        for run in active:
            if run["owner_pid"] is None or _process_is_running(run["owner_pid"]):
                raise IndexAlreadyRunning(f"Index run {run['id']} is still active")
            db.execute(
                "UPDATE index_runs SET state='failed',finished_at=CURRENT_TIMESTAMP WHERE id=?",
                (run["id"],),
            )
        cursor = db.execute(
            "INSERT INTO index_runs(collection_id,state,owner_pid) VALUES (?,'running',?)",
            (collection_id, os.getpid()),
        )
        return int(cursor.lastrowid)


def _save_progress(
    database: str | Path,
    run_id: int,
    total: int,
    indexed: int,
    failed: int,
    state: str,
) -> None:
    with connect(database) as db:
        db.execute(
            """UPDATE index_runs SET files_seen=?,files_indexed=?,files_failed=?,state=?,
               finished_at=CASE WHEN ?='running' THEN NULL ELSE CURRENT_TIMESTAMP END
               WHERE id=?""",
            (total, indexed, failed, state, state, run_id),
        )


def _report_progress(
    callback: Callable[[IndexProgress], None] | None,
    run_id: int,
    total: int,
    indexed: int,
    failed: int,
    state: str,
) -> None:
    if callback is not None:
        callback(IndexProgress(run_id, total, indexed + failed, indexed, failed, state))


def discover_pdfs(root: str | Path) -> tuple[Path, ...]:
    """Find PDFs recursively, skipping symlinks and paths outside the chosen root."""
    base = Path(root).expanduser().resolve(strict=True)
    if not base.is_dir():
        raise NotADirectoryError(base)

    def raise_walk_error(error: OSError) -> None:
        raise error

    found = []
    for current, dirs, names in os.walk(base, followlinks=False, onerror=raise_walk_error):
        current_path = Path(current)
        dirs[:] = sorted(
            name for name in dirs
            if not (current_path / name).is_symlink()
            and (current_path / name).resolve().is_relative_to(base)
        )
        for name in sorted(names):
            candidate = current_path / name
            if candidate.suffix.lower() != ".pdf" or candidate.is_symlink():
                continue
            resolved = candidate.resolve(strict=True)
            if resolved.is_relative_to(base) and resolved.is_file():
                found.append(resolved)
    return tuple(found)


def _fingerprint(path: Path) -> tuple[str, int, int]:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    stat = path.stat()
    return digest.hexdigest(), stat.st_size, stat.st_mtime_ns


def index_collection(
    database: str | Path,
    collection_id: int,
    *,
    cancelled: Callable[[], bool] | None = None,
    progress: Callable[[IndexProgress], None] | None = None,
) -> IndexSummary:
    """Index one collection with persistent progress, cancellation and restart recovery."""
    with connect(database) as db:
        collection = db.execute(
            "SELECT root_path FROM collections WHERE id = ?", (collection_id,)
        ).fetchone()
        if collection is None:
            raise KeyError(f"Unknown collection {collection_id}")
    root = Path(collection["root_path"]).resolve(strict=True)
    paths = discover_pdfs(root)
    seen_paths = {path.relative_to(root).as_posix() for path in paths}
    run_id = _start_run(database, collection_id)

    indexed = failed = 0
    try:
        for path in paths:
            if cancelled is not None and cancelled():
                _save_progress(database, run_id, len(paths), indexed, failed, "cancelled")
                _report_progress(progress, run_id, len(paths), indexed, failed, "cancelled")
                return IndexSummary(len(paths), indexed, failed, 0, True, run_id)
            relative = path.relative_to(root).as_posix()
            try:
                sha256, size, modified_ns = _fingerprint(path)
                extracted = extract_pdf(path)
                with connect(database) as db:
                    row = db.execute(
                        """SELECT id, sha256, status FROM documents
                           WHERE collection_id = ? AND path = ?""",
                        (collection_id, relative),
                    ).fetchone()
                    changed = (
                        row is None or row["sha256"] != sha256 or row["status"] != "indexed"
                    )
                    if row is None:
                        doc_id = int(db.execute(
                            """INSERT INTO documents(collection_id,path,filename,sha256,size_bytes,
                               modified_ns,title,author,subject,status)
                               VALUES(?,?,?,?,?,?,?,?,?,'indexed')""",
                            (collection_id, relative, path.name, sha256, size, modified_ns,
                             extracted.title, extracted.author, extracted.subject),
                        ).lastrowid)
                    else:
                        doc_id = int(row["id"])
                        db.execute(
                            """UPDATE documents SET filename=?,sha256=?,size_bytes=?,modified_ns=?,
                               title=?,author=?,subject=?,status='indexed',error=''
                               WHERE id=?""",
                            (path.name, sha256, size, modified_ns, extracted.title,
                             extracted.author, extracted.subject, doc_id),
                        )
                    if changed:
                        db.execute("DELETE FROM pages WHERE document_id = ?", (doc_id,))
                        db.executemany(
                            """INSERT INTO pages(document_id,page_number,text,ocr_status)
                               VALUES(?,?,?,?)""",
                            [(doc_id, page.page_number, page.text, page.ocr_status)
                             for page in extracted.pages],
                        )
                indexed += 1
            except Exception as error:  # a broken PDF must not stop its siblings
                failed += 1
                message = str(error)[:2000]
                with connect(database) as db:
                    db.execute(
                        """INSERT INTO documents(collection_id,path,filename,sha256,size_bytes,
                           modified_ns,status,error) VALUES(?,?,?,'',0,0,'failed',?)
                           ON CONFLICT(collection_id,path) DO UPDATE SET status='failed',error=?""",
                        (collection_id, relative, path.name, message, message),
                    )
                    failed_row = db.execute(
                        "SELECT id FROM documents WHERE collection_id=? AND path=?",
                        (collection_id, relative),
                    ).fetchone()
                    db.execute("DELETE FROM pages WHERE document_id=?", (failed_row["id"],))
                    db.execute(
                        "INSERT INTO failures(run_id,path,message) VALUES(?,?,?)",
                        (run_id, relative, message),
                    )
            _save_progress(database, run_id, len(paths), indexed, failed, "running")
            _report_progress(progress, run_id, len(paths), indexed, failed, "running")

        if cancelled is not None and cancelled():
            _save_progress(database, run_id, len(paths), indexed, failed, "cancelled")
            _report_progress(progress, run_id, len(paths), indexed, failed, "cancelled")
            return IndexSummary(len(paths), indexed, failed, 0, True, run_id)

        with connect(database) as db:
            existing = db.execute(
                "SELECT id,path FROM documents WHERE collection_id = ?", (collection_id,)
            ).fetchall()
            missing_ids = [row["id"] for row in existing if row["path"] not in seen_paths]
            db.executemany(
                "DELETE FROM documents WHERE id = ?", [(doc_id,) for doc_id in missing_ids]
            )
            db.execute(
                """UPDATE index_runs SET finished_at=CURRENT_TIMESTAMP,state='complete',
                   files_seen=?,files_indexed=?,files_failed=? WHERE id=?""",
                (len(paths), indexed, failed, run_id),
            )
        _report_progress(progress, run_id, len(paths), indexed, failed, "complete")
        return IndexSummary(len(paths), indexed, failed, len(missing_ids), False, run_id)
    except BaseException as error:
        state = "cancelled" if isinstance(error, KeyboardInterrupt) else "failed"
        _save_progress(database, run_id, len(paths), indexed, failed, state)
        try:
            _report_progress(progress, run_id, len(paths), indexed, failed, state)
        except Exception:
            pass
        raise
