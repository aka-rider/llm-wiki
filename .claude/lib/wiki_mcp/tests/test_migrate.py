"""wiki_mcp.migrate_cli — idempotent, additive-only import of a vault's
PRE-M3 sidecar state (archive/.sha256, archive/.extracted, log.md) into
.wiki/wiki.db. Every fixture here builds vault state BY HAND (never
through server.ingest(), which would dual-write the DB live and defeat
the point of testing migration FROM a DB-less state)."""
import hashlib

from wiki_mcp import migrate_cli
from wiki_mcp.retrieval import RetrievalStore


def _legacy_vault(vault, text="raw source text long enough to be a real extraction baseline.\n"):
    """Vault state the way a PRE-M3 ingest() would have left it."""
    (vault / "archive" / "s.md").write_text(text, encoding="utf-8")
    sha_hex = hashlib.sha256(text.encode("utf-8")).hexdigest()
    sha_dir = vault / "archive" / ".sha256"
    sha_dir.mkdir(parents=True, exist_ok=True)
    (sha_dir / sha_hex).symlink_to("../s.md")
    extracted_dir = vault / "archive" / ".extracted"
    extracted_dir.mkdir(parents=True, exist_ok=True)
    (extracted_dir / "s.md.md").write_text(text, encoding="utf-8")
    (vault / "wiki" / "a-source.md").write_text(
        "---\ntitle: A Source\ncreated: '2026-07-01'\nupdated: '2026-07-01'\n"
        "sources:\n- archive/s.md\n---\n\n", encoding="utf-8")
    (vault / "log.md").write_text(
        "# Wiki Log\n\n## [2026-07-01] ingest | A Source\n- archive: archive/s.md\n"
        "- root: [[a-source]]\n\n"
        "## [2026-07-02] housekeep | 1 pages, 0 reciprocity links, 0 dense nodes, "
        "0 link(s) canonicalized, 0 redirect chain(s) collapsed, 0 self-citation(s) "
        "stripped, 0 date(s) filled\n",
        encoding="utf-8")
    return sha_hex


def test_migrate_imports_dedup_extraction_log_and_stat_cache(vault):
    assert not (vault / ".wiki").exists()
    sha_hex = _legacy_vault(vault)
    rc = migrate_cli.main([])
    assert rc == 0
    store = RetrievalStore(vault)
    try:
        dedup_row = store.wiki.execute(
            "SELECT archive_rel FROM dedup WHERE sha256=?", (sha_hex,)).fetchone()
        assert dedup_row == ("archive/s.md",)
        extraction_row = store.wiki.execute(
            "SELECT text FROM extractions WHERE archive_rel='archive/s.md'").fetchone()
        assert extraction_row is not None
        assert "raw source text" in extraction_row[0]
        log_rows = store.wiki.execute("SELECT date, slug, event FROM ingest_log ORDER BY date").fetchall()
        assert len(log_rows) == 2
        assert log_rows[0][1] == "a-source"  # the ingest entry's root slug
        assert log_rows[1][1] == ""  # the housekeep entry has no single root slug
        stat_row = store.cache.execute("SELECT slug FROM stat_cache WHERE slug='a-source'").fetchone()
        assert stat_row is not None
    finally:
        store.close()


def test_migrate_is_idempotent_for_dedup_and_extractions(vault):
    """Re-running the migration never duplicates the upsert-keyed tables."""
    _legacy_vault(vault)
    assert migrate_cli.main([]) == 0
    assert migrate_cli.main([]) == 0
    store = RetrievalStore(vault)
    try:
        n_dedup = store.wiki.execute("SELECT COUNT(*) FROM dedup").fetchone()[0]
        n_extraction = store.wiki.execute("SELECT COUNT(*) FROM extractions").fetchone()[0]
        n_stat = store.cache.execute("SELECT COUNT(*) FROM stat_cache").fetchone()[0]
    finally:
        store.close()
    assert n_dedup == 1
    assert n_extraction == 1
    assert n_stat == 1


def test_migrate_never_touches_originals(vault):
    sha_hex = _legacy_vault(vault)
    original_archive = (vault / "archive" / "s.md").read_text()
    original_log = (vault / "log.md").read_text()
    migrate_cli.main([])
    assert (vault / "archive" / "s.md").read_text() == original_archive
    assert (vault / "log.md").read_text() == original_log
    assert (vault / "archive" / ".sha256" / sha_hex).is_symlink()
    assert (vault / "archive" / ".extracted" / "s.md.md").is_file()


def test_migrate_skips_broken_registry_entry(vault):
    _legacy_vault(vault)
    sha_dir = vault / "archive" / ".sha256"
    broken_hash = "f" * 64
    (sha_dir / broken_hash).symlink_to("../missing.md")
    migrate_cli.main([])
    store = RetrievalStore(vault)
    try:
        row = store.wiki.execute("SELECT * FROM dedup WHERE sha256=?", (broken_hash,)).fetchone()
    finally:
        store.close()
    assert row is None


def test_migrate_rejects_non_vault_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("WIKI_ROOT", str(tmp_path))  # no wiki/ subdir here
    rc = migrate_cli.main([])
    assert rc == 1


def test_parse_log_entries_extracts_kind_title_archive_root():
    text = (
        "# Wiki Log\n\n"
        "## [2026-07-01] ingest | A Source\n- archive: archive/s.md\n- root: [[a-source]]\n\n"
        "## [2026-07-02] housekeep | 3 pages, 1 reciprocity links\n"
    )
    entries = migrate_cli.parse_log_entries(text)
    assert len(entries) == 2
    assert entries[0] == {"date": "2026-07-01", "kind": "ingest", "title": "A Source",
                          "archive": "archive/s.md", "root": "a-source"}
    assert entries[1]["kind"] == "housekeep"
    assert entries[1]["archive"] is None
    assert entries[1]["root"] is None
