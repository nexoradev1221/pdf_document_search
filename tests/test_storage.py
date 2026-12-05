import sqlite3

import pytest

from pdf_document_search.extraction import extract_pdf
from pdf_document_search.storage import add_collection, connect, initialize, remove_document


def test_schema_and_collection_are_idempotent(tmp_path):
    db = tmp_path / "private" / "index.sqlite"
    initialize(db)
    first = add_collection(db, "workshop", tmp_path)
    assert add_collection(db, "renamed", tmp_path) == first
    with connect(db) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute("SELECT name FROM collections").fetchone()[0] == "workshop"
        connection.execute(
            "INSERT INTO documents(collection_id,path,filename,sha256,size_bytes,modified_ns) "
            "VALUES(?,?,?,?,?,?)",
            (first, "a.pdf", "a.pdf", "abc", 1, 1),
        )
        doc_id = connection.execute("SELECT id FROM documents").fetchone()[0]
        connection.execute(
            "INSERT INTO pages(document_id,page_number,text) VALUES(?,?,?)",
            (doc_id, 2, "Bearing part HES-001-BX"),
        )
        result = connection.execute(
            "SELECT rowid FROM page_search WHERE page_search MATCH ?", ("HES",)
        ).fetchone()
        assert result is not None
    assert remove_document(db, doc_id)
    with connect(db) as connection:
        count = connection.execute(
            "SELECT count(*) FROM page_search WHERE page_search MATCH 'HES'"
        ).fetchone()[0]
        assert count == 0
    assert not remove_document(db, doc_id)


def test_future_schema_version_is_rejected(tmp_path):
    db = tmp_path / "future.sqlite"
    with sqlite3.connect(db) as connection:
        connection.execute("PRAGMA user_version = 999")
    with pytest.raises(RuntimeError, match="newer"):
        initialize(db)


def test_pdf_extraction_records_physical_pages_and_image_status():
    root = __import__("pathlib").Path(__file__).resolve().parents[1] / "sample_data" / "corpus"
    native = extract_pdf(root / "manuals" / "bearings.pdf")
    assert native.pages[1].page_number == 2
    assert "HES-001-BX" in native.pages[1].text
    assert native.pages[1].ocr_status == "not_needed"
    scanned = extract_pdf(root / "scans" / "scanned.pdf")
    assert scanned.pages[1].page_number == 2
    assert scanned.pages[1].text == ""
    assert scanned.pages[1].ocr_status == "available"
