import shutil
from pathlib import Path

from pdf_document_search.indexing import discover_pdfs, index_collection
from pdf_document_search.storage import add_collection, connect, initialize


def test_recursive_index_refresh_failure_and_removal(tmp_path):
    fixtures = Path(__file__).resolve().parents[1]
    root = tmp_path / "manuals"
    (root / "nested").mkdir(parents=True)
    bearing = fixtures / "sample_data" / "corpus" / "manuals" / "bearings.pdf"
    pump = fixtures / "sample_data" / "corpus" / "manuals" / "pumps.pdf"
    shutil.copyfile(bearing, root / "nested" / "reference.pdf")
    shutil.copyfile(fixtures / "tests" / "fixtures" / "corrupt.pdf", root / "broken.pdf")
    (root / "ignore.txt").write_text("not a PDF", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    initialize(db)
    collection = add_collection(db, "demo", root)

    assert len(discover_pdfs(root)) == 2
    result = index_collection(db, collection)
    assert (result.seen, result.indexed, result.failed, result.removed) == (2, 1, 1, 0)
    with connect(db) as connection:
        first = connection.execute(
            "SELECT p.page_number FROM page_search s JOIN pages p ON p.id=s.rowid "
            "WHERE page_search MATCH ? AND p.text LIKE ?", ("HES", "%HES-001-BX%")
        ).fetchone()
        assert first["page_number"] == 2
        assert connection.execute("SELECT count(*) FROM failures").fetchone()[0] == 1

    corrupt = fixtures / "tests" / "fixtures" / "corrupt.pdf"
    shutil.copyfile(corrupt, root / "nested" / "reference.pdf")
    assert index_collection(db, collection).failed == 2
    shutil.copyfile(bearing, root / "nested" / "reference.pdf")
    assert index_collection(db, collection).failed == 1
    with connect(db) as connection:
        assert connection.execute(
            "SELECT count(*) FROM pages WHERE text LIKE '%HES-001-BX%'"
        ).fetchone()[0] == 1

    shutil.copyfile(pump, root / "nested" / "reference.pdf")
    refreshed = index_collection(db, collection)
    assert refreshed.indexed == 1
    with connect(db) as connection:
        assert connection.execute(
            "SELECT count(*) FROM pages WHERE text LIKE '%HES-001-BX%'"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT count(*) FROM pages WHERE text LIKE '%HES-002-BX%'"
        ).fetchone()[0] == 1

    (root / "nested" / "reference.pdf").unlink()
    removed = index_collection(db, collection)
    assert removed.removed == 1
    with connect(db) as connection:
        assert connection.execute("SELECT count(*) FROM documents").fetchone()[0] == 1
