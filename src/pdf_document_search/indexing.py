"""Deterministic, local PDF discovery and transactional collection indexing."""

from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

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
    skipped: int = 0


@dataclass(frozen=True)
class ImportSummary:
    selected: int
    copied: int
    duplicates: int
    indexing: IndexSummary | None


@dataclass(frozen=True)
class IndexProgress:
    run_id: int
    total_files: int
    processed: int
    indexed: int
    failed: int
    state: str
    skipped: int = 0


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
    skipped: int,
    state: str,
) -> None:
    with connect(database) as db:
        db.execute(
            """UPDATE index_runs SET files_seen=?,files_indexed=?,files_failed=?,
               files_skipped=?,state=?,
               finished_at=CASE WHEN ?='running' THEN NULL ELSE CURRENT_TIMESTAMP END
               WHERE id=?""",
            (total, indexed, failed, skipped, state, state, run_id),
        )


def _report_progress(
    callback: Callable[[IndexProgress], None] | None,
    run_id: int,
    total: int,
    indexed: int,
    failed: int,
    state: str,
    skipped: int = 0,
) -> None:
    if callback is not None:
        processed = indexed + failed + skipped
        callback(IndexProgress(run_id, total, processed, indexed, failed, state, skipped))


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
    selected_files: Iterable[str | Path] | None = None,
    cancelled: Callable[[], bool] | None = None,
    progress: Callable[[IndexProgress], None] | None = None,
) -> IndexSummary:
    """Index a collection or explicitly selected files with persistent run state."""
    with connect(database) as db:
        collection = db.execute(
            "SELECT root_path FROM collections WHERE id = ?", (collection_id,)
        ).fetchone()
        if collection is None:
            raise KeyError(f"Unknown collection {collection_id}")
    root = Path(collection["root_path"]).resolve(strict=True)
    explicit_selection = selected_files is not None
    if explicit_selection:
        selected = set()
        for source in selected_files:
            source_path = Path(source).expanduser()
            if source_path.is_symlink():
                raise ValueError(f"Symbolic links cannot be imported: {source_path}")
            path = source_path.resolve(strict=True)
            if not path.is_file() or path.suffix.lower() != ".pdf":
                raise ValueError(f"Selected file is not a PDF: {source_path}")
            try:
                path.relative_to(root)
            except ValueError as error:
                raise ValueError(f"Selected PDF is outside the collection: {path}") from error
            selected.add(path)
        paths = tuple(sorted(selected))
    else:
        paths = discover_pdfs(root)
    seen_paths = {path.relative_to(root).as_posix() for path in paths}
    run_id = _start_run(database, collection_id)

    indexed = failed = skipped = 0
    try:
        for path in paths:
            if cancelled is not None and cancelled():
                _save_progress(
                    database, run_id, len(paths), indexed, failed, skipped, "cancelled"
                )
                _report_progress(
                    progress, run_id, len(paths), indexed, failed, "cancelled", skipped
                )
                return IndexSummary(len(paths), indexed, failed, 0, True, run_id, skipped)
            relative = path.relative_to(root).as_posix()
            if not explicit_selection:
                with connect(database) as db:
                    existing = db.execute(
                        "SELECT status FROM documents WHERE collection_id=? AND path=?",
                        (collection_id, relative),
                    ).fetchone()
                if existing is not None and existing["status"] == "excluded":
                    skipped += 1
                    _save_progress(
                        database, run_id, len(paths), indexed, failed, skipped, "running"
                    )
                    _report_progress(
                        progress, run_id, len(paths), indexed, failed, "running", skipped
                    )
                    continue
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
            _save_progress(database, run_id, len(paths), indexed, failed, skipped, "running")
            _report_progress(progress, run_id, len(paths), indexed, failed, "running", skipped)

        if cancelled is not None and cancelled():
            _save_progress(database, run_id, len(paths), indexed, failed, skipped, "cancelled")
            _report_progress(
                progress, run_id, len(paths), indexed, failed, "cancelled", skipped
            )
            return IndexSummary(len(paths), indexed, failed, 0, True, run_id, skipped)

        with connect(database) as db:
            if explicit_selection:
                missing_ids = []
            else:
                existing = db.execute(
                    "SELECT id,path FROM documents WHERE collection_id = ?", (collection_id,)
                ).fetchall()
                missing_ids = [row["id"] for row in existing if row["path"] not in seen_paths]
            db.executemany(
                "DELETE FROM documents WHERE id = ?", [(doc_id,) for doc_id in missing_ids]
            )
            db.execute(
                """UPDATE index_runs SET finished_at=CURRENT_TIMESTAMP,state='complete',
                   files_seen=?,files_indexed=?,files_failed=?,files_skipped=? WHERE id=?""",
                (len(paths), indexed, failed, skipped, run_id),
            )
        _report_progress(progress, run_id, len(paths), indexed, failed, "complete", skipped)
        return IndexSummary(len(paths), indexed, failed, len(missing_ids), False, run_id, skipped)
    except BaseException as error:
        state = "cancelled" if isinstance(error, KeyboardInterrupt) else "failed"
        _save_progress(database, run_id, len(paths), indexed, failed, skipped, state)
        try:
            _report_progress(progress, run_id, len(paths), indexed, failed, state, skipped)
        except Exception:
            pass
        raise


def index_selected_pdfs(
    database: str | Path,
    collection_id: int,
    files: Iterable[str | Path],
    *,
    cancelled: Callable[[], bool] | None = None,
    progress: Callable[[IndexProgress], None] | None = None,
) -> IndexSummary:
    """Index explicitly selected PDFs already inside a collection without pruning others."""
    return index_collection(
        database,
        collection_id,
        selected_files=files,
        cancelled=cancelled,
        progress=progress,
    )


def import_pdfs(
    database: str | Path,
    collection_id: int,
    files: Iterable[str | Path],
    *,
    cancelled: Callable[[], bool] | None = None,
    progress: Callable[[IndexProgress], None] | None = None,
) -> ImportSummary:
    """Copy selected PDFs into a collection and index them without pruning other files."""
    sources = []
    for selected_file in files:
        candidate = Path(selected_file).expanduser()
        if candidate.is_symlink():
            raise ValueError(f"Symbolic links cannot be imported: {candidate}")
        source = candidate.resolve(strict=True)
        if not source.is_file() or source.suffix.lower() != ".pdf":
            raise ValueError(f"Selected file is not a PDF: {candidate}")
        sources.append(source)

    with connect(database) as db:
        collection = db.execute(
            "SELECT root_path FROM collections WHERE id=?", (collection_id,)
        ).fetchone()
        if collection is None:
            raise KeyError(f"Unknown collection {collection_id}")
        documents = db.execute(
            "SELECT path,sha256,status FROM documents WHERE collection_id=?",
            (collection_id,),
        ).fetchall()
    root = Path(collection["root_path"]).resolve()
    root.mkdir(parents=True, exist_ok=True)
    active_hashes = {row["sha256"] for row in documents if row["status"] != "excluded"}
    excluded_paths = {
        row["sha256"]: row["path"] for row in documents if row["status"] == "excluded"
    }
    selected_paths = []
    seen_hashes = set()
    copied = duplicates = 0

    for source in sources:
        digest, _, _ = _fingerprint(source)
        if digest in active_hashes or digest in seen_hashes:
            duplicates += 1
            continue
        seen_hashes.add(digest)
        excluded_relative = excluded_paths.get(digest)
        if excluded_relative is not None:
            previous_path = (root / Path(excluded_relative)).resolve()
            if not previous_path.is_relative_to(root):
                raise RuntimeError("Stored document path escapes its collection root")
            if not previous_path.exists() or _fingerprint(previous_path)[0] == digest:
                destination = previous_path
                if previous_path.exists():
                    with connect(database) as db:
                        db.execute(
                            "UPDATE documents SET status='pending',error='' "
                            "WHERE collection_id=? AND path=? AND status='excluded'",
                            (collection_id, excluded_relative),
                        )
            else:
                destination = _available_destination(root, source.name, digest)
        else:
            try:
                source.relative_to(root)
                destination = source
            except ValueError:
                destination = _available_destination(root, source.name, digest)
        if destination != source and not destination.exists():
            _copy_without_overwrite(source, destination)
            copied += 1
        selected_paths.append(destination)
        active_hashes.add(digest)

    indexing = None
    if selected_paths:
        indexing = index_selected_pdfs(
            database,
            collection_id,
            selected_paths,
            cancelled=cancelled,
            progress=progress,
        )
    return ImportSummary(len(sources), copied, duplicates, indexing)


def _copy_without_overwrite(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with destination.open("xb") as target:
            created = True
            with source.open("rb") as stream:
                shutil.copyfileobj(stream, target, 1024 * 1024)
        shutil.copystat(source, destination)
    except BaseException:
        if created:
            destination.unlink(missing_ok=True)
        raise


def _available_destination(root: Path, filename: str, digest: str) -> Path:
    source_name = Path(filename)
    candidate = root / source_name.name
    suffix = 2
    while candidate.exists():
        try:
            if candidate.is_file() and _fingerprint(candidate)[0] == digest:
                return candidate
        except OSError:
            pass
        candidate = root / f"{source_name.stem} ({suffix}){source_name.suffix}"
        suffix += 1
    return candidate
