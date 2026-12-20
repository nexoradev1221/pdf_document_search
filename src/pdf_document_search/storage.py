"""Local SQLite collection storage and page-level full-text index."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 3


@contextmanager
def connect(database: str | Path) -> Iterator[sqlite3.Connection]:
    """Open a foreign-key-enabled database and always close the connection."""
    path = Path(database)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize(database: str | Path) -> None:
    """Create or migrate the local schema and reject unknown future versions."""
    with connect(database) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            message = f"Database schema {version} is newer than supported {SCHEMA_VERSION}"
            raise RuntimeError(message)
        if version == SCHEMA_VERSION:
            return
        if version == 0:
            db.executescript(
            """
            BEGIN IMMEDIATE;
            CREATE TABLE collections (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                root_path TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE documents (
                id INTEGER PRIMARY KEY,
                collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
                path TEXT NOT NULL,
                filename TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
                modified_ns INTEGER NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending','indexed','failed','excluded')),
                error TEXT NOT NULL DEFAULT '',
                UNIQUE(collection_id, path)
            );
            CREATE TABLE pages (
                id INTEGER PRIMARY KEY,
                document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                page_number INTEGER NOT NULL CHECK(page_number > 0),
                text TEXT NOT NULL,
                ocr_status TEXT NOT NULL DEFAULT 'not_needed'
                    CHECK(ocr_status IN ('not_needed','available','disabled','complete','failed')),
                UNIQUE(document_id, page_number)
            );
            CREATE VIRTUAL TABLE page_search USING fts5(
                text, content='pages', content_rowid='id', tokenize='unicode61'
            );
            CREATE TRIGGER pages_ai AFTER INSERT ON pages BEGIN
                INSERT INTO page_search(rowid, text) VALUES (new.id, new.text);
            END;
            CREATE TRIGGER pages_ad AFTER DELETE ON pages BEGIN
                INSERT INTO page_search(page_search, rowid, text)
                VALUES ('delete', old.id, old.text);
            END;
            CREATE TRIGGER pages_au AFTER UPDATE OF text ON pages BEGIN
                INSERT INTO page_search(page_search, rowid, text)
                VALUES ('delete', old.id, old.text);
                INSERT INTO page_search(rowid, text) VALUES (new.id, new.text);
            END;
            CREATE TABLE index_runs (
                id INTEGER PRIMARY KEY,
                collection_id INTEGER REFERENCES collections(id) ON DELETE SET NULL,
                started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                finished_at TEXT,
                state TEXT NOT NULL CHECK(state IN ('running','complete','failed','cancelled')),
                files_seen INTEGER NOT NULL DEFAULT 0,
                files_indexed INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE failures (
                id INTEGER PRIMARY KEY,
                run_id INTEGER REFERENCES index_runs(id) ON DELETE CASCADE,
                path TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            PRAGMA user_version = 1;
            COMMIT;
            """
            )
            version = 1
        if version == 1:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "ALTER TABLE index_runs ADD COLUMN files_failed INTEGER NOT NULL DEFAULT 0"
            )
            db.execute("ALTER TABLE index_runs ADD COLUMN owner_pid INTEGER")
            db.execute("PRAGMA user_version = 2")
            db.commit()
            version = 2
        if version == 2:
            db.execute("BEGIN IMMEDIATE")
            db.execute("ALTER TABLE index_runs ADD COLUMN files_skipped INTEGER NOT NULL DEFAULT 0")
            db.execute("PRAGMA user_version = 3")
            db.commit()


def add_collection(database: str | Path, name: str, root: str | Path) -> int:
    """Register a canonical folder path, returning its stable local ID."""
    canonical = str(Path(root).expanduser().resolve())
    with connect(database) as db:
        db.execute(
            "INSERT OR IGNORE INTO collections(name, root_path) VALUES (?, ?)",
            (name, canonical),
        )
        row = db.execute("SELECT id FROM collections WHERE root_path = ?", (canonical,)).fetchone()
        return int(row["id"])


def remove_document(database: str | Path, document_id: int) -> bool:
    """Exclude a document from refreshes and remove its searchable page content."""
    with connect(database) as db:
        cursor = db.execute(
            "UPDATE documents SET status='excluded',error='' WHERE id=? AND status!='excluded'",
            (document_id,),
        )
        if cursor.rowcount == 1:
            db.execute("DELETE FROM pages WHERE document_id = ?", (document_id,))
        return cursor.rowcount == 1


def reimport_document(database: str | Path, document_id: int) -> bool:
    """Explicitly clear an exclusion so the next refresh can index the source again."""
    with connect(database) as db:
        cursor = db.execute(
            "UPDATE documents SET status='pending',error='' WHERE id=? AND status='excluded'",
            (document_id,),
        )
        return cursor.rowcount == 1

