"""wiki_mcp.retrieval — M2 test suite. StubBackend only, tmp dirs, no
network, no model download, ever. Covers: stub determinism/vocab
similarity, content_hash newline normalization (critic R6), the
validate()/upsert_page() read-repair primitives (stat-fresh -> sha
fallback -> hash-change detection), verdict record/prune-on-hash-change
(Ship-of-Theseus invalidation), FTS5 BM25 (+ pure-Python fallback) ranking
a lexical match, RRF fusion order, neighbor_pairs' hop-exclusion/verdict
suppression/cap, related_for_text's exclusion set, and ModelMissingError's
remedy message."""
import os

import numpy as np
import pytest

from wiki_mcp.retrieval import (
    GemmaOnnxBackend,
    ModelMissingError,
    RetrievalStore,
    StubBackend,
    content_hash,
    embed_pending,
    get_embeddings,
    neighbor_pairs,
    pending_embeddings,
    prune_stale_verdicts,
    record_verdict,
    related_for_text,
    remove_slug,
    rrf,
    upsert_page,
    valid_verdicts,
    validate,
)
from wiki_mcp.retrieval.store import _bm25_fallback, bm25_rank


@pytest.fixture
def store(tmp_path):
    s = RetrievalStore(tmp_path)
    yield s
    s.close()


@pytest.fixture
def backend():
    return StubBackend()


def _write(tmp_path, name: str, text: str):
    (tmp_path / "wiki").mkdir(exist_ok=True)
    p = tmp_path / "wiki" / name
    p.write_text(text, encoding="utf-8")
    return p


def _embed(store, backend, slug, path, title, prose):
    """Test helper: upsert + embed one page in one call, mirroring what
    M3's repository layer will do around a write."""
    upsert_page(store, slug, path, title, prose)
    embed_pending(store, backend, {slug: (title, prose)})


# ===========================================================================
# StubBackend: determinism + vocabulary-overlap similarity
# ===========================================================================

def test_stub_backend_deterministic():
    b = StubBackend()
    v1 = b.embed_page("DuckDB", "an analytical database for OLAP workloads")
    v2 = b.embed_page("DuckDB", "an analytical database for OLAP workloads")
    assert np.array_equal(v1, v2)
    assert abs(float(np.linalg.norm(v1)) - 1.0) < 1e-6


def test_stub_backend_shared_vocab_more_similar_than_unrelated():
    b = StubBackend()
    duckdb = b.embed_page("DuckDB", "DuckDB is an in-process analytical database engine")
    duckdb_variant = b.embed_page(
        "DuckDB fork", "DuckDB analytical database engine, in-process, fast"
    )
    unrelated = b.embed_page("Bread", "sourdough starter hydration ratio and gluten development")
    sim_same_vocab = float(np.dot(duckdb, duckdb_variant))
    sim_unrelated = float(np.dot(duckdb, unrelated))
    assert sim_same_vocab > sim_unrelated


def test_stub_backend_chunks_long_text():
    b = StubBackend()
    long_text = "distinct word token number " * 3000  # far over the char budget
    vec = b.embed_documents([long_text])[0]
    assert vec.shape == (64,)
    assert abs(float(np.linalg.norm(vec)) - 1.0) < 1e-5


# ===========================================================================
# content_hash — newline normalization (critic R6)
# ===========================================================================

def test_content_hash_normalizes_crlf():
    assert content_hash("T", "line one\r\nline two\r\n") == content_hash("T", "line one\nline two\n")
    assert content_hash("T", "a\rb") == content_hash("T", "a\nb")


def test_content_hash_sensitive_to_real_change():
    assert content_hash("T", "line one\n") != content_hash("T", "line two\n")


# ===========================================================================
# validate() / upsert_page() — read-repair (D4)
# ===========================================================================

def test_validate_fresh_then_sha_fallback_then_hash_change(tmp_path, store):
    path = _write(tmp_path, "duckdb.md", "DuckDB body one")
    v0 = validate(store, "duckdb", path, "DuckDB", "DuckDB body one")
    assert v0["fresh"] is False and v0["changed"] is True

    upsert_page(store, "duckdb", path, "DuckDB", "DuckDB body one")
    v1 = validate(store, "duckdb", path, "DuckDB", "DuckDB body one")
    assert v1["fresh"] is True and v1["changed"] is False

    # Simulate an atomic-save-via-rename: stat triple changes (mtime) but
    # content doesn't — sha fallback must say "not changed", not "changed".
    future = os.stat(path).st_mtime + 5
    os.utime(path, (future, future))
    v2 = validate(store, "duckdb", path, "DuckDB", "DuckDB body one")
    assert v2["fresh"] is False  # stat triple no longer matches the cached row
    assert v2["changed"] is False  # but the sha fallback proves content is identical
    assert v2["content_hash"] == v1["content_hash"]

    # A genuine content edit must be detected as changed.
    path.write_text("DuckDB body TWO", encoding="utf-8")
    v3 = validate(store, "duckdb", path, "DuckDB", "DuckDB body TWO")
    assert v3["changed"] is True
    assert v3["content_hash"] != v1["content_hash"]


def test_upsert_and_remove_slug(tmp_path, store):
    path = _write(tmp_path, "sqlite.md", "SQLite embedded engine")
    upsert_page(store, "sqlite", path, "SQLite", "SQLite embedded engine")
    row = store.cache.execute("SELECT slug FROM stat_cache WHERE slug='sqlite'").fetchone()
    assert row is not None
    hits = bm25_rank(store, ["sqlite", "embedded"], limit=5)
    assert any(slug == "sqlite" for slug, _ in hits)

    remove_slug(store, "sqlite")
    assert store.cache.execute(
        "SELECT slug FROM stat_cache WHERE slug='sqlite'"
    ).fetchone() is None
    assert store.cache.execute(
        "SELECT slug FROM page_text WHERE slug='sqlite'"
    ).fetchone() is None
    hits_after = bm25_rank(store, ["sqlite", "embedded"], limit=5)
    assert not any(slug == "sqlite" for slug, _ in hits_after)


# ===========================================================================
# verdicts — record / prune-on-hash-change (Ship-of-Theseus invalidation)
# ===========================================================================

def test_verdict_record_and_prune_on_hash_change(tmp_path, store):
    pa = _write(tmp_path, "a.md", "page a body")
    pb = _write(tmp_path, "b.md", "page b body")
    ha = upsert_page(store, "a", pa, "A", "page a body")
    hb = upsert_page(store, "b", pb, "B", "page b body")

    record_verdict(store, "a", "b", ha, hb)
    assert valid_verdicts(store, {"a": ha, "b": hb}) == {("a", "b")}
    # order-independence: recording (b, a) hits the SAME canonical row
    record_verdict(store, "b", "a", hb, ha)
    assert store.wiki.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0] == 1

    # b's content changes -> the verdict must no longer read as valid
    assert valid_verdicts(store, {"a": ha, "b": "some-other-hash"}) == set()

    pruned = prune_stale_verdicts(store, {"a": ha, "b": "some-other-hash"})
    assert pruned == 1
    assert store.wiki.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0] == 0


# ===========================================================================
# bm25_rank — FTS5 fast path + pure-Python fallback, same contract
# ===========================================================================

def test_bm25_ranks_lexical_match_above_unrelated(tmp_path, store):
    pa = _write(tmp_path, "duckdb.md", "duckdb analytical database engine")
    pb = _write(tmp_path, "bread.md", "sourdough bread hydration gluten")
    upsert_page(store, "duckdb", pa, "DuckDB", "duckdb analytical database engine")
    upsert_page(store, "bread", pb, "Bread", "sourdough bread hydration gluten")

    hits = bm25_rank(store, ["duckdb", "database"], limit=5)
    assert hits, "expected at least one BM25 hit"
    assert hits[0][0] == "duckdb"
    assert all(slug != "bread" for slug, _ in hits)
    # contract: higher score is always better, sorted descending
    scores = [s for _, s in hits]
    assert scores == sorted(scores, reverse=True)


def test_bm25_pure_python_fallback_matches_contract(tmp_path, store):
    pa = _write(tmp_path, "duckdb.md", "duckdb analytical database engine")
    pb = _write(tmp_path, "bread.md", "sourdough bread hydration gluten")
    upsert_page(store, "duckdb", pa, "DuckDB", "duckdb analytical database engine")
    upsert_page(store, "bread", pb, "Bread", "sourdough bread hydration gluten")

    hits = _bm25_fallback(store, ["duckdb", "database"], limit=5)
    assert hits and hits[0][0] == "duckdb"
    assert all(slug != "bread" for slug, _ in hits)


# ===========================================================================
# rrf — fusion order
# ===========================================================================

def test_rrf_single_ranking_preserves_order():
    fused = rrf([["x", "y", "z"]])
    assert [slug for slug, _ in fused] == ["x", "y", "z"]


def test_rrf_fuses_across_rankings():
    # 'y' is #1 in one ranking and #2 in the other -> should outrank 'x'
    # (#1 in one, absent from the other) once fused.
    fused = rrf([["x", "y", "z"], ["y", "z", "x"]])
    order = [slug for slug, _ in fused]
    assert order[0] == "y"
    assert set(order) == {"x", "y", "z"}


def test_rrf_weights_favor_the_higher_weighted_ranking():
    fused_equal = dict(rrf([["a", "b"], ["b", "a"]], weights=[1.0, 1.0]))
    assert fused_equal["a"] == fused_equal["b"]
    fused_weighted = dict(rrf([["a", "b"], ["b", "a"]], weights=[2.0, 1.0]))
    assert fused_weighted["a"] > fused_weighted["b"]


# ===========================================================================
# related_for_text — exclusion set respected
# ===========================================================================

def test_related_for_text_respects_exclusion(tmp_path, store, backend):
    pa = _write(tmp_path, "duckdb.md", "duckdb analytical database engine fast columnar")
    pb = _write(tmp_path, "duckdb2.md", "duckdb analytical database engine fast columnar clone")
    pc = _write(tmp_path, "bread.md", "sourdough bread hydration gluten")
    _embed(store, backend, "duckdb", pa, "DuckDB", "duckdb analytical database engine fast columnar")
    _embed(store, backend, "duckdb2", pb, "DuckDB Clone",
           "duckdb analytical database engine fast columnar clone")
    _embed(store, backend, "bread", pc, "Bread", "sourdough bread hydration gluten")

    pages_meta = {
        "duckdb": {"title": "DuckDB", "content_hash": store.cache.execute(
            "SELECT content_hash FROM stat_cache WHERE slug='duckdb'").fetchone()[0]},
        "duckdb2": {"title": "DuckDB Clone", "content_hash": store.cache.execute(
            "SELECT content_hash FROM stat_cache WHERE slug='duckdb2'").fetchone()[0]},
        "bread": {"title": "Bread", "content_hash": store.cache.execute(
            "SELECT content_hash FROM stat_cache WHERE slug='bread'").fetchone()[0]},
    }

    query = "duckdb analytical database engine fast columnar"
    unrestricted = related_for_text(store, backend, pages_meta, query, k=5)
    assert any(r["slug"] == "duckdb2" for r in unrestricted)

    restricted = related_for_text(store, backend, pages_meta, query, k=5, exclude=("duckdb2",))
    assert all(r["slug"] != "duckdb2" for r in restricted)


# ===========================================================================
# neighbor_pairs — hop-exclusion, verdict suppression, cap
# ===========================================================================

def _seed_neighbor_graph(tmp_path, store, backend):
    """Four pages sharing heavy vocabulary (so every pairwise cosine clears
    the default floor) — isolates the hop-exclusion/verdict/cap logic from
    similarity-threshold noise."""
    texts = {
        "a": "database engine analytics fast columnar storage system alpha",
        "b": "database engine analytics fast columnar storage system beta",
        "c": "database engine analytics fast columnar storage system gamma",
        "d": "database engine analytics fast columnar storage system delta",
    }
    hashes = {}
    for slug, text in texts.items():
        path = _write(tmp_path, f"{slug}.md", text)
        _embed(store, backend, slug, path, slug.upper(), text)
        hashes[slug] = store.cache.execute(
            "SELECT content_hash FROM stat_cache WHERE slug=?", (slug,)
        ).fetchone()[0]
    pages_meta = {slug: {"title": slug.upper(), "content_hash": h} for slug, h in hashes.items()}
    # a-b and b-c linked; d fully isolated.
    adj = {"a": {"b"}, "b": {"a", "c"}, "c": {"b"}, "d": set()}
    return pages_meta, adj, hashes


def test_neighbor_pairs_excludes_within_hop_radius(tmp_path, store, backend):
    pages_meta, adj, _ = _seed_neighbor_graph(tmp_path, store, backend)
    pairs = neighbor_pairs(store, pages_meta, adj, sim_floor=0.0)
    pair_sets = [frozenset((p["a"], p["b"])) for p in pairs]
    # a-b (1 hop) and b-c (1 hop) and a-c (2 hops via b) must ALL be
    # suppressed by hop_exclude=2.
    assert frozenset(("a", "b")) not in pair_sets
    assert frozenset(("b", "c")) not in pair_sets
    assert frozenset(("a", "c")) not in pair_sets
    # d is disconnected from everyone -> its pairs must survive.
    assert frozenset(("a", "d")) in pair_sets
    assert frozenset(("b", "d")) in pair_sets
    assert frozenset(("c", "d")) in pair_sets


def test_neighbor_pairs_suppresses_verdicted_pairs(tmp_path, store, backend):
    pages_meta, adj, hashes = _seed_neighbor_graph(tmp_path, store, backend)
    record_verdict(store, "a", "d", hashes["a"], hashes["d"])
    pairs = neighbor_pairs(store, pages_meta, adj, sim_floor=0.0)
    pair_sets = [frozenset((p["a"], p["b"])) for p in pairs]
    assert frozenset(("a", "d")) not in pair_sets
    # the other d-pairs are untouched by the verdict
    assert frozenset(("b", "d")) in pair_sets
    assert frozenset(("c", "d")) in pair_sets


def test_neighbor_pairs_respects_cap_and_sorts_descending(tmp_path, store, backend):
    # Ordering is now hybrid (dense + BM25) fused `score`, not raw cosine —
    # cosine alone is exactly the thing this milestone stopped sorting by
    # (see neighbor_pairs' docstring). `score` must still be non-increasing.
    pages_meta, adj, _ = _seed_neighbor_graph(tmp_path, store, backend)
    pairs = neighbor_pairs(store, pages_meta, adj, sim_floor=0.0, cap=2)
    assert len(pairs) == 2
    scores = [p["score"] for p in pairs]
    assert scores == sorted(scores, reverse=True)


def test_neighbor_pairs_ranks_shared_rare_vocabulary_above_dense_only_lead(tmp_path, store, backend):
    """The whole point of the hybrid-fusion change: a pair with strong
    shared RARE vocabulary but only modest dense cosine must rank ABOVE a
    pair with slightly higher cosine and no lexical overlap at all — dense
    cosine alone would keep the lexically-obvious pair buried (the measured
    real-vault problem this milestone exists to fix)."""
    # `d` shares heavy COMMON vocabulary with a/b/c (so its cosine to each
    # is close), but `e` shares RARE, distinctive tokens only with `d`
    # ("zzyzx", "qorvex") that appear nowhere else in the corpus — BM25
    # should therefore rank (d, e) far above (a, d)/(b, d)/(c, d) even
    # though the StubBackend's bag-of-hashed-tokens cosine for (d, e) is
    # the weakest of the bunch (e's text is short and otherwise unrelated).
    texts = {
        "a": "database engine analytics fast columnar storage system alpha",
        "b": "database engine analytics fast columnar storage system beta",
        "c": "database engine analytics fast columnar storage system gamma",
        "d": "database engine analytics fast columnar storage system delta zzyzx qorvex",
        "e": "zzyzx qorvex unrelated short stub",
    }
    hashes = {}
    for slug, text in texts.items():
        path = _write(tmp_path, f"{slug}.md", text)
        _embed(store, backend, slug, path, slug.upper(), text)
        hashes[slug] = store.cache.execute(
            "SELECT content_hash FROM stat_cache WHERE slug=?", (slug,)
        ).fetchone()[0]
    pages_meta = {slug: {"title": slug.upper(), "content_hash": h} for slug, h in hashes.items()}
    adj = {slug: set() for slug in texts}  # fully disconnected -> hop-exclusion never fires

    pairs = neighbor_pairs(store, pages_meta, adj, sim_floor=0.0)
    by_pair = {frozenset((p["a"], p["b"])): p for p in pairs}
    de = by_pair[frozenset(("d", "e"))]
    bd = by_pair[frozenset(("b", "d"))]
    assert de["cosine"] < bd["cosine"]  # dense signal alone favors (b, d)
    rank = {frozenset((p["a"], p["b"])): i for i, p in enumerate(pairs)}
    assert rank[frozenset(("d", "e"))] < rank[frozenset(("b", "d"))]  # fused score inverts it


def test_neighbor_pairs_emits_dense_only_pair_with_no_lexical_overlap(tmp_path, store, backend):
    """A pair that clears the dense floor but shares NO BM25-visible
    vocabulary at all (the cross-language case the plan calls out — dense
    cosine is exactly the signal BM25 can't see) must still be emitted,
    never dropped for lacking a lexical co-occurrence. Deliberately
    disjoint vocabularies -> each page's own BM25 self-query never matches
    the other at all, so `_sym_bm25_rank` is None for this pair; cosine
    between two nonnegative L2-normalized bag-of-tokens vectors is always
    >= 0, so `sim_floor=0.0` guarantees the pair still clears the floor."""
    texts = {
        "a": "database engine analytics fast columnar storage replication",
        "b": "sourdough bread hydration gluten yeast proofing technique",
    }
    hashes = {}
    for slug, text in texts.items():
        path = _write(tmp_path, f"{slug}.md", text)
        _embed(store, backend, slug, path, slug.upper(), text)
        hashes[slug] = store.cache.execute(
            "SELECT content_hash FROM stat_cache WHERE slug=?", (slug,)
        ).fetchone()[0]
    pages_meta = {slug: {"title": slug.upper(), "content_hash": h} for slug, h in hashes.items()}
    adj = {"a": set(), "b": set()}

    pairs = neighbor_pairs(store, pages_meta, adj, sim_floor=0.0)
    assert len(pairs) == 1
    assert frozenset((pairs[0]["a"], pairs[0]["b"])) == frozenset(("a", "b"))
    assert pairs[0]["score"] > 0


def test_neighbor_pairs_respects_sim_floor(tmp_path, store, backend):
    pages_meta, adj, _ = _seed_neighbor_graph(tmp_path, store, backend)
    # An impossibly high floor must exclude everything.
    pairs = neighbor_pairs(store, pages_meta, adj, sim_floor=1.01)
    assert pairs == []


# ===========================================================================
# ModelMissingError — remedy names the ONE fetch script (critic B2)
# ===========================================================================

def test_model_missing_error_names_wiki_model_fetch(tmp_path):
    backend = GemmaOnnxBackend(tmp_path)  # construction must NOT touch the fs / raise
    with pytest.raises(ModelMissingError) as excinfo:
        backend.embed_query("hello")
    assert "wiki-model-fetch" in str(excinfo.value)


def test_gemma_onnx_backend_is_a_process_singleton_per_vault(tmp_path):
    a = GemmaOnnxBackend(tmp_path)
    b = GemmaOnnxBackend(tmp_path)
    assert a is b


# ===========================================================================
# pending_embeddings — read-only diff, and embed_pending only inserts the
# genuinely-pending set
# ===========================================================================

def test_pending_embeddings_and_embed_pending(tmp_path, store, backend):
    path = _write(tmp_path, "duckdb.md", "duckdb text")
    upsert_page(store, "duckdb", path, "DuckDB", "duckdb text")
    pending = pending_embeddings(store)
    assert [slug for slug, _ in pending] == ["duckdb"]

    n = embed_pending(store, backend, {"duckdb": ("DuckDB", "duckdb text")})
    assert n == 1
    assert pending_embeddings(store) == []

    # re-embedding when nothing changed is a no-op
    assert embed_pending(store, backend, {"duckdb": ("DuckDB", "duckdb text")}) == 0

    h = store.cache.execute("SELECT content_hash FROM stat_cache WHERE slug='duckdb'").fetchone()[0]
    vecs = get_embeddings(store, {"duckdb": h})
    assert "duckdb" in vecs
    assert vecs["duckdb"].shape == (backend.dim,)
