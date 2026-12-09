"""Deterministic, local PDF discovery and transactional collection indexing."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from pdf_document_search.extraction import extract_pdf
from pdf_document_search.storage import connect


@dataclass(frozen=True)
class IndexSummary:
    seen: int
    indexed: int
    failed: int
    removed: int


def discover_pdfs(root: str | Path) -> tuple[Path, ...]:
    """Find PDFs recursively, skipping symlinks and paths outside the chosen root."""
    base = Path(root).expanduser().resolve(strict=True)
    if not base.is_dir():
        raise NotADirectoryError(base)
    found = []
    for current, dirs, names in os.walk(base, followlinks=False):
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


def index_collection(database: str | Path, collection_id: int) -> IndexSummary:
    """Index all current PDFs, refresh changed files, log failures, prune missing files."""
    with connect(database) as db:
        collection = db.execute(
            "SELECT root_path FROM collections WHERE id = ?", (collection_id,)
        ).fetchone()
        if collection is None:
            raise KeyError(f"Unknown collection {collection_id}")
    root = Path(collection["root_path"]).resolve(strict=True)
    paths = discover_pdfs(root)
    seen_paths = {path.relative_to(root).as_posix() for path in paths}
    with connect(database) as db:
        cursor = db.execute(
            "INSERT INTO index_runs(collection_id, state) VALUES (?, 'running')",
            (collection_id,),
        )
        run_id = int(cursor.lastrowid)

    indexed = failed = 0
    for path in paths:
        relative = path.relative_to(root).as_posix()
        try:
            sha256, size, modified_ns = _fingerprint(path)
            extracted = extract_pdf(path)
            with connect(database) as db:
                row = db.execute(
                    "SELECT id, sha256, status FROM documents WHERE collection_id = ? AND path = ?",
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
        except Exception as error:  # one broken/password-protected PDF must not stop its siblings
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

    with connect(database) as db:
        existing = db.execute(
            "SELECT id,path FROM documents WHERE collection_id = ?", (collection_id,)
        ).fetchall()
        missing_ids = [row["id"] for row in existing if row["path"] not in seen_paths]
        db.executemany("DELETE FROM documents WHERE id = ?", [(doc_id,) for doc_id in missing_ids])
        db.execute(
            """UPDATE index_runs SET finished_at=CURRENT_TIMESTAMP,state='complete',
               files_seen=?,files_indexed=? WHERE id=?""",
            (len(paths), indexed, run_id),
        )
    return IndexSummary(len(paths), indexed, failed, len(missing_ids))
