"""M3 repository layer: write-through, related_pages/semantic-candidate
echoes, the model-absent degradation path, merge()'s vector cleanup,
ingest()'s dual-write parity, and the archive/ re-seal sweep. All on
StubBackend (the `vault` fixture sets WIKI_EMBED_BACKEND=stub) — a test
that specifically wants the degraded (no-embeddings) path monkeypatches
that back out."""
import hashlib
import os

import wiki_graph as wg
import wiki_mcp.server as server
from conftest import drop_inbox, make_root
from wiki_mcp.retrieval import RetrievalStore, content_hash


def _duckdb_text():
    return ("DuckDB is a fast in-process analytical database engine built for columnar "
            "workloads and OLAP queries over large datasets.")


def _postgres_text():
    return ("Postgres is a general purpose analytical database engine also used for "
            "columnar workloads and OLAP queries over large datasets.")


# ===========================================================================
# write-through: store hash matches disk after mint()/write()
# ===========================================================================

def test_mint_write_through_hash_matches_disk(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "DuckDB is fast.")
    page = wg.parse_page((vault / "wiki" / "duckdb.md").read_text(), slug="duckdb", rel_path="duckdb.md")
    expected_hash = content_hash(page.title, page.prose)
    store = RetrievalStore(vault)
    try:
        row = store.cache.execute(
            "SELECT content_hash FROM stat_cache WHERE slug='duckdb'").fetchone()
    finally:
        store.close()
    assert row is not None
    assert row[0] == expected_hash


def test_write_through_hash_updates_after_rewrite(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "DuckDB is fast.")
    server.write("duckdb", "", "DuckDB is fast and embeds well.")
    page = wg.parse_page((vault / "wiki" / "duckdb.md").read_text(), slug="duckdb", rel_path="duckdb.md")
    expected_hash = content_hash(page.title, page.prose)
    store = RetrievalStore(vault)
    try:
        row = store.cache.execute(
            "SELECT content_hash FROM stat_cache WHERE slug='duckdb'").fetchone()
    finally:
        store.close()
    assert row[0] == expected_hash


# ===========================================================================
# related_pages echo — mint()/write(), StubBackend
# ===========================================================================

def test_mint_echoes_related_pages_for_shared_vocabulary(vault):
    make_root(vault, "s.md", text="DuckDB and Postgres are both discussed at length here.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", _duckdb_text())
    res = server.mint("Postgres", "a-source", _postgres_text())
    assert res["status"] == "minted"
    assert "related_pages" in res
    assert any(r["slug"] == "duckdb" for r in res["related_pages"])
    assert "related_pages_hint" in res


def test_mint_related_pages_excludes_source(vault):
    """The mint's OWN declared source must never show up as a 'related'
    suggestion — that relationship is already provenance, not discovery."""
    make_root(vault, "s.md", text=_duckdb_text() + " " + _postgres_text(), title="A Source")
    res = server.mint("DuckDB", "a-source", _duckdb_text())
    for r in res.get("related_pages", []):
        assert r["slug"] != "a-source"


def test_write_echoes_related_pages_excludes_already_linked(vault):
    make_root(vault, "s.md", text="DuckDB and Postgres are both discussed at length here.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", _duckdb_text())
    server.mint("Postgres", "a-source", _postgres_text())
    # Link them explicitly, THEN rewrite duckdb — postgres must not be
    # re-suggested as "related" since it's already linked.
    res = server.write("duckdb", "", _duckdb_text() + " Compare with [[postgres]].")
    assert res["status"] == "written"
    assert not any(r["slug"] == "postgres" for r in res.get("related_pages", []))


# ===========================================================================
# degradation: no related_pages / no near_matches extension when embeddings
# are unavailable (WIKI_EMBED_BACKEND unset, no real model on disk)
# ===========================================================================

def test_mint_omits_related_pages_when_embeddings_unavailable(vault, monkeypatch):
    # Build the vault (ingest + first mint) with the stub backend live —
    # ingest() itself hard-fails without embeddings (a SEPARATE, earlier
    # check; covered by its own tests) — THEN remove it for the mint()
    # call actually under test, to isolate the degradation path.
    make_root(vault, "s.md", text="DuckDB and Postgres are both discussed at length here.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", _duckdb_text())
    monkeypatch.delenv("WIKI_EMBED_BACKEND", raising=False)
    res = server.mint("Postgres", "a-source", _postgres_text())
    assert res["status"] == "minted"
    assert "related_pages" not in res


def test_write_omits_related_pages_when_embeddings_unavailable(vault, monkeypatch):
    make_root(vault, "s.md", text="DuckDB and Postgres are both discussed at length here.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", _duckdb_text())
    server.mint("Postgres", "a-source", _postgres_text())
    monkeypatch.delenv("WIKI_EMBED_BACKEND", raising=False)
    res = server.write("duckdb", "", _duckdb_text() + " Updated.")
    assert res["status"] == "written"
    assert "related_pages" not in res


def test_find_no_semantic_extension_when_embeddings_unavailable(vault, monkeypatch):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", _duckdb_text())
    monkeypatch.delenv("WIKI_EMBED_BACKEND", raising=False)
    res = server.find("Something Nothing Alike")
    assert res["found"] is False
    assert not any(c.get("via") == "semantic" for c in res["candidates"])


# ===========================================================================
# ingest() hard-fails when embeddings are unavailable — BEFORE any mutation
# ===========================================================================

def test_ingest_hard_fails_when_embedding_model_absent_before_any_mutation(vault, monkeypatch):
    monkeypatch.delenv("WIKI_EMBED_BACKEND", raising=False)
    p = drop_inbox(vault, "a.md", "raw source text with enough ordinary natural-language "
                                   "substance in it to clear the deterministic ingest substance gate.\n")
    res = server.ingest("_inbox/a.md")
    assert res["status"] == "rejected"
    assert res["reason"] == "embedding_model_absent"
    assert "wiki-model-fetch" in res["next_action"]["hint"]
    # nothing moved — the inbox file is untouched, nothing landed in archive/
    assert p.exists()
    assert list((vault / "archive").iterdir()) == []
    assert list((vault / "wiki").iterdir()) == []


def test_ingest_succeeds_with_stub_backend(vault):
    """Sanity counterpart: the SAME vault, with the stub backend available
    (the default `vault` fixture state), ingests normally."""
    drop_inbox(vault, "a.md", "raw source text with enough ordinary natural-language substance "
                              "in it to clear the deterministic ingest substance gate.\n")
    res = server.ingest("_inbox/a.md")
    assert res["status"] == "archived"


# ===========================================================================
# find()/mint() semantic candidates, tagged "via": "semantic"
# ===========================================================================

def test_find_miss_surfaces_semantic_candidate(vault):
    make_root(vault, "s.md", text="DuckDB is discussed here as an analytical database engine.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", _duckdb_text())
    res = server.find("Postgres analytical database engine columnar OLAP")
    assert res["found"] is False
    semantic = [c for c in res["candidates"] if c.get("via") == "semantic"]
    assert any(c["slug"] == "duckdb" for c in semantic)
    assert all("cosine" in c for c in semantic)


def test_mint_near_matches_extended_with_semantic_candidates(vault):
    """mint()'s semantic near_matches queries `embed_query(title)` — title
    text only (per the interface contract), not the body — so the target
    page's OWN prose must actually share the new title's words for the
    stub's bag-of-words cosine to clear the floor. A title that shares
    neither a difflib-close spelling nor a hyphen-token with "duckdb"
    (so the ordinary near_matches signal misses it entirely) must still
    surface here, tagged "via": "semantic"."""
    make_root(vault, "s.md", text="DuckDB is an analytical database engine discussed here.\n",
              title="A Source")
    # A short, tightly-matching body — the stub's raw bag-of-words cosine
    # needs the title-only query to be a substantial FRACTION of the target
    # page's own vocabulary to clear SIM_CANDIDATE_FLOOR (0.55); a long,
    # topic-diluted body (like _duckdb_text()) dilutes it below the floor.
    server.mint("DuckDB", "a-source", "DuckDB analytical database engine.")
    # source=duckdb (derived) so this mint is the SOFT-grounded L2 path, not
    # the hard root-scoped one.
    res = server.mint("Analytical Database Engine", "duckdb",
                       "A generic analytical database engine concept page.")
    assert res["status"] == "minted"
    semantic = [c for c in res.get("near_matches", []) if c.get("via") == "semantic"]
    assert any(c["slug"] == "duckdb" for c in semantic)


# ===========================================================================
# merge() removes the loser's vector/cache rows
# ===========================================================================

def test_merge_removes_loser_vector_and_cache_rows(vault):
    make_root(vault, "s.md", text="DuckDB has a data pipeline and supports data pipelines broadly.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", "")
    server.mint("Data Pipeline", "duckdb", "Data pipeline notes about DuckDB integration workloads.")
    store = RetrievalStore(vault)
    try:
        before = store.wiki.execute(
            "SELECT COUNT(*) FROM embeddings WHERE slug='data-pipeline'").fetchone()[0]
    finally:
        store.close()
    assert before >= 1

    res = server.merge("data-pipeline", "duckdb")
    assert res["status"] == "merged"

    store = RetrievalStore(vault)
    try:
        after_vec = store.wiki.execute(
            "SELECT COUNT(*) FROM embeddings WHERE slug='data-pipeline'").fetchone()[0]
        after_cache = store.cache.execute(
            "SELECT COUNT(*) FROM stat_cache WHERE slug='data-pipeline'").fetchone()[0]
    finally:
        store.close()
    assert after_vec == 0
    assert after_cache == 0


# ===========================================================================
# ingest() dual-write parity: symlink AND dedup row; .extracted file AND
# extractions row
# ===========================================================================

def test_ingest_dual_writes_dedup_and_extraction_rows(vault):
    text = "DuckDB is fast, an analytical engine indeed for sure, discussed at length.\n"
    res = make_root(vault, "s.md", text=text, title="A Source")
    assert res["status"] == "archived"
    sha_hex = hashlib.sha256((vault / "archive" / "s.md").read_bytes()).hexdigest()
    reg = vault / "archive" / ".sha256" / sha_hex
    assert reg.exists() or reg.is_symlink()

    store = RetrievalStore(vault)
    try:
        dedup_row = store.wiki.execute(
            "SELECT archive_rel FROM dedup WHERE sha256=?", (sha_hex,)).fetchone()
        extraction_row = store.wiki.execute(
            "SELECT text FROM extractions WHERE archive_rel='archive/s.md'").fetchone()
    finally:
        store.close()
    assert dedup_row == ("archive/s.md",)
    assert extraction_row is not None
    assert extraction_row[0] == (vault / "archive" / ".extracted" / "s.md.md").read_text()


# ===========================================================================
# archive/ re-seal sweep — runs at the top of EVERY tool call, not just
# housekeep() (critic R5)
# ===========================================================================

def test_reseal_sweep_reseals_writable_archive_file_on_any_tool_call(vault):
    make_root(vault, "s.md", title="A Source")
    target = vault / "archive" / "s.md"
    os.chmod(target, 0o644)
    assert (target.stat().st_mode & 0o777) == 0o644
    server.find("nothing-to-see-here")  # ANY tool call runs the sweep, not just housekeep()
    assert (target.stat().st_mode & 0o777) == 0o444
