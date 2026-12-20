import os
import shutil
from pathlib import Path

import pytest

from pdf_document_search.indexing import (
    IndexAlreadyRunning,
    discover_pdfs,
    import_pdfs,
    index_collection,
    index_selected_pdfs,
)
from pdf_document_search.storage import add_collection, connect, initialize, remove_document
from pdf_document_search.worker import IndexWorker


def test_process_liveness_probe_does_not_signal_current_process():
    from pdf_document_search.indexing import _process_is_running

    assert _process_is_running(os.getpid())
    assert not _process_is_running(2147483647)


def test_discovery_reports_inaccessible_directory_without_pruning(monkeypatch, tmp_path):
    from pdf_document_search.indexing import discover_pdfs

    def inaccessible_walk(root, *, followlinks, onerror):
        onerror(PermissionError("directory is not readable"))
        return iter(())

    monkeypatch.setattr("pdf_document_search.indexing.os.walk", inaccessible_walk)
    with pytest.raises(PermissionError, match="not readable"):
        discover_pdfs(tmp_path)


def test_discovery_skips_symlink_files_and_directories(tmp_path):
    root = tmp_path / "collection"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    target_pdf = outside / "manual.pdf"
    target_pdf.write_bytes(b"not opened by discovery")
    try:
        (root / "linked.pdf").symlink_to(target_pdf)
        (root / "linked-folder").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"symlink creation unavailable: {error}")

    assert discover_pdfs(root) == ()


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


def test_selected_pdf_import_indexes_multiple_unique_files_without_pruning(tmp_path):
    fixtures = Path(__file__).resolve().parents[1]
    root = tmp_path / "manuals"
    root.mkdir()
    first = root / "bearings.pdf"
    second = root / "pumps.pdf"
    shutil.copyfile(fixtures / "sample_data/corpus/manuals/bearings.pdf", first)
    shutil.copyfile(fixtures / "sample_data/corpus/manuals/pumps.pdf", second)
    db = tmp_path / "index.sqlite"
    initialize(db)
    collection = add_collection(db, "demo", root)

    result = index_selected_pdfs(db, collection, [first, second, first])
    assert (result.seen, result.indexed, result.failed, result.removed) == (2, 2, 0, 0)
    with connect(db) as connection:
        assert connection.execute("SELECT count(*) FROM documents").fetchone()[0] == 2

    outside = tmp_path / "outside.pdf"
    shutil.copyfile(first, outside)
    with pytest.raises(ValueError, match="outside the collection"):
        index_selected_pdfs(db, collection, [outside])


def test_import_pdfs_copies_many_files_and_skips_duplicate_content(tmp_path):
    fixtures = Path(__file__).resolve().parents[1]
    source_dir = tmp_path / "selected"
    root = tmp_path / "collection"
    source_dir.mkdir()
    root.mkdir()
    bearing = source_dir / "bearings.pdf"
    pump = source_dir / "pumps.pdf"
    shutil.copyfile(fixtures / "sample_data/corpus/manuals/bearings.pdf", bearing)
    shutil.copyfile(fixtures / "sample_data/corpus/manuals/pumps.pdf", pump)
    db = tmp_path / "index.sqlite"
    initialize(db)
    collection = add_collection(db, "demo", root)

    imported = import_pdfs(db, collection, [bearing, pump, bearing])
    assert imported.selected == 3
    assert imported.copied == 2
    assert imported.duplicates == 1
    assert imported.indexing is not None
    assert imported.indexing.indexed == 2
    assert (root / "bearings.pdf").is_file()
    assert (root / "pumps.pdf").is_file()
    with connect(db) as connection:
        page_count = connection.execute("SELECT count(*) FROM pages").fetchone()[0]
    refreshed = index_collection(db, collection)
    assert refreshed.indexed == 2
    with connect(db) as connection:
        assert connection.execute("SELECT count(*) FROM pages").fetchone()[0] == page_count

    repeated = import_pdfs(db, collection, [bearing, pump])
    assert repeated.copied == 0
    assert repeated.duplicates == 2
    assert repeated.indexing is None


def test_import_pdfs_avoids_filename_collisions(tmp_path):
    fixtures = Path(__file__).resolve().parents[1]
    source_a = tmp_path / "a"
    source_b = tmp_path / "b"
    root = tmp_path / "collection"
    source_a.mkdir()
    source_b.mkdir()
    root.mkdir()
    first = source_a / "manual.pdf"
    second = source_b / "manual.pdf"
    shutil.copyfile(fixtures / "sample_data/corpus/manuals/bearings.pdf", first)
    shutil.copyfile(fixtures / "sample_data/corpus/manuals/pumps.pdf", second)
    db = tmp_path / "index.sqlite"
    initialize(db)
    collection = add_collection(db, "demo", root)

    result = import_pdfs(db, collection, [first, second])
    assert result.copied == 2
    assert result.indexing is not None
    assert result.indexing.indexed == 2
    assert (root / "manual.pdf").is_file()
    assert (root / "manual (2).pdf").is_file()


def test_exclusion_survives_refresh_until_explicit_reimport(tmp_path):
    fixtures = Path(__file__).resolve().parents[1]
    root = tmp_path / "manuals"
    root.mkdir()
    bearing = root / "bearings.pdf"
    shutil.copyfile(fixtures / "sample_data/corpus/manuals/bearings.pdf", bearing)
    shutil.copyfile(fixtures / "sample_data/corpus/manuals/pumps.pdf", root / "pumps.pdf")
    db = tmp_path / "index.sqlite"
    initialize(db)
    collection = add_collection(db, "demo", root)
    index_collection(db, collection)
    with connect(db) as connection:
        doc_id = connection.execute(
            "SELECT id FROM documents WHERE filename='bearings.pdf'"
        ).fetchone()["id"]

    assert remove_document(db, doc_id)
    refresh = index_collection(db, collection)
    assert refresh.indexed == 1
    assert refresh.skipped == 1
    with connect(db) as connection:
        excluded = connection.execute(
            "SELECT status FROM documents WHERE id=?", (doc_id,)
        ).fetchone()
        assert excluded["status"] == "excluded"
        assert connection.execute(
            "SELECT count(*) FROM pages WHERE document_id=?", (doc_id,)
        ).fetchone()[0] == 0

    imported = import_pdfs(db, collection, [bearing])
    assert imported.copied == 0
    assert imported.indexing is not None
    assert imported.indexing.indexed == 1
    assert imported.indexing.skipped == 0
    with connect(db) as connection:
        assert connection.execute(
            "SELECT status FROM documents WHERE id=?", (doc_id,)
        ).fetchone()["status"] == "indexed"
        assert connection.execute(
            "SELECT count(*) FROM pages WHERE document_id=? AND text LIKE '%HES-001-BX%'",
            (doc_id,),
        ).fetchone()[0] == 1


def test_index_worker_runs_in_background_and_publishes_progress(tmp_path):
    fixtures = Path(__file__).resolve().parents[1]
    root = tmp_path / "manuals"
    root.mkdir()
    shutil.copyfile(fixtures / "sample_data/corpus/manuals/bearings.pdf", root / "one.pdf")
    db = tmp_path / "index.sqlite"
    initialize(db)
    collection = add_collection(db, "demo", root)
    progress_events = []
    worker = IndexWorker(db, collection, on_progress=progress_events.append)

    assert worker.state == "pending"
    worker.start()
    result = worker.join(timeout=10)

    assert result is not None
    assert result.indexed == 1
    assert worker.state == "complete"
    assert worker.progress is not None
    assert worker.progress.state == "complete"
    assert progress_events[-1].state == "complete"
    with pytest.raises(RuntimeError, match="only be started once"):
        worker.start()


def test_index_persists_progress_and_rejects_overlapping_writer(tmp_path):
    fixtures = Path(__file__).resolve().parents[1]
    root = tmp_path / "manuals"
    root.mkdir()
    shutil.copyfile(fixtures / "sample_data/corpus/manuals/bearings.pdf", root / "one.pdf")
    db = tmp_path / "index.sqlite"
    initialize(db)
    collection = add_collection(db, "demo", root)
    progress_events = []

    def report(progress):
        progress_events.append(progress)
        if progress.state == "running":
            with pytest.raises(IndexAlreadyRunning):
                index_collection(db, collection)

    summary = index_collection(db, collection, progress=report)
    assert summary.run_id > 0
    assert [event.state for event in progress_events] == ["running", "complete"]
    assert progress_events[0].processed == 1
    with connect(db) as connection:
        run = connection.execute(
            "SELECT * FROM index_runs WHERE id=?", (summary.run_id,)
        ).fetchone()
        assert run["state"] == "complete"
        assert run["files_seen"] == 1
        assert run["files_indexed"] == 1
        assert run["files_failed"] == 0


def test_cancelled_run_preserves_progress_and_can_resume(tmp_path):
    fixtures = Path(__file__).resolve().parents[1]
    root = tmp_path / "manuals"
    root.mkdir()
    source = fixtures / "sample_data/corpus/manuals"
    shutil.copyfile(source / "bearings.pdf", root / "one.pdf")
    shutil.copyfile(source / "pumps.pdf", root / "two.pdf")
    db = tmp_path / "index.sqlite"
    initialize(db)
    collection = add_collection(db, "demo", root)
    progress_events = []

    def report(progress):
        progress_events.append(progress)

    cancelled = index_collection(
        db, collection, cancelled=lambda: any(p.processed for p in progress_events),
        progress=report,
    )
    assert cancelled.cancelled
    assert cancelled.indexed == 1
    assert cancelled.removed == 0
    with connect(db) as connection:
        run = connection.execute(
            "SELECT * FROM index_runs WHERE id=?", (cancelled.run_id,)
        ).fetchone()
        assert run["state"] == "cancelled"
        assert run["finished_at"] is not None
        assert run["files_seen"] == 2
        assert run["files_indexed"] == 1

    resumed = index_collection(db, collection)
    assert not resumed.cancelled
    assert resumed.indexed == 2


def test_new_run_recovers_owner_process_that_no_longer_exists(tmp_path, monkeypatch):
    fixtures = Path(__file__).resolve().parents[1]
    root = tmp_path / "manuals"
    root.mkdir()
    shutil.copyfile(fixtures / "sample_data/corpus/manuals/bearings.pdf", root / "one.pdf")
    db = tmp_path / "index.sqlite"
    initialize(db)
    collection = add_collection(db, "demo", root)
    monkeypatch.setattr("pdf_document_search.indexing._process_is_running", lambda pid: False)
    with connect(db) as connection:
        connection.execute(
            "INSERT INTO index_runs(collection_id,state,owner_pid) VALUES(?,'running',2147483647)",
            (collection,),
        )

    summary = index_collection(db, collection)
    with connect(db) as connection:
        old = connection.execute("SELECT * FROM index_runs WHERE id=1").fetchone()
        assert old["state"] == "failed"
        assert old["finished_at"] is not None
        new = connection.execute(
            "SELECT * FROM index_runs WHERE id=?", (summary.run_id,)
        ).fetchone()
        assert new["state"] == "complete"
