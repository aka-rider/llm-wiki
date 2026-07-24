"""M4 — housekeep() weave-queue integration: `unlinked_neighbor`,
`uncategorized_category`, `rewritten_page`, `ack_unrelated`/`ack_unfiled`,
and orphan-candidate enrichment. StubBackend only (the `vault` fixture sets
`WIKI_EMBED_BACKEND=stub`) — deterministic bag-of-hashed-tokens cosine, no
model download, ever. See `wiki_mcp/server.py`'s "weave queue kinds (M4)"
section for the engine contract this file exercises."""
import wiki_graph as wg
import wiki_mcp.server as server
from conftest import make_root


# ===========================================================================
# fixtures
# ===========================================================================

def _vocab(tag: str) -> str:
    """Heavy shared vocabulary so StubBackend's bag-of-hashed-tokens cosine
    clears SIM_NEIGHBOR_FLOOR (0.60) between otherwise-unrelated pages —
    mirrors test_retrieval.py's own _seed_neighbor_graph pattern."""
    return (f"database engine analytics fast columnar storage system architecture "
            f"replication {tag} content marker words padding this out nicely.")


def _seed(vault) -> str:
    """Ingest one root + mint a root-grounded anchor concept page. Every
    OTHER page in this file mints FROM the anchor (a DERIVED source, not
    the root) — mint()'s L2 title-grounding gate is a hard reject only for
    root-sourced titles (CONVENTIONS: "mint is for entities the source
    actually names"); a derived-sourced (category-like) title is only a
    soft echo, by design (categories are coined) — so arbitrary test
    titles don't need to literally appear in the source text. Returns the
    anchor's slug."""
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "DuckDB is an analytical database engine.")
    return "duckdb"


def _mint_pair(vault, anchor):
    server.mint("Page Alpha", anchor, _vocab("alpha"))
    server.mint("Page Beta", anchor, _vocab("beta"))


def _fake_page(slug, updated, out_targets=()):
    """A minimal in-memory wg.Page for _weave_write_side unit tests — no
    disk I/O, no store. `out_targets` are raw (unbracketed) link targets,
    matching Page.prose_links' own shape (see wg.extract_links)."""
    return wg.Page(slug=slug, rel_path=f"{slug}.md",
                   meta={"title": slug, "created": "2026-01-01", "updated": updated, "sources": []},
                   prose="placeholder", prose_links=tuple(out_targets), redirect=None)


# ===========================================================================
# _weave_write_side — engine-designated write side + tie-breaks (unit-level)
# ===========================================================================

def test_weave_write_side_fewer_outbound_links_wins():
    pages = {
        "a": _fake_page("a", "2026-01-01", out_targets=()),
        "b": _fake_page("b", "2026-01-01", out_targets=("c",)),
    }
    assert server._weave_write_side(pages, "a", "b") == ("a", "b")
    assert server._weave_write_side(pages, "b", "a") == ("a", "b")


def test_weave_write_side_tie_breaks_on_recency_then_lexicographic():
    # equal out-count (0 each) -> more recently `updated:` wins as write side
    pages = {"a": _fake_page("a", "2026-01-01"), "b": _fake_page("b", "2026-02-01")}
    assert server._weave_write_side(pages, "a", "b") == ("b", "a")
    # equal out-count AND equal updated -> lexicographically first slug
    pages2 = {"x": _fake_page("x", "2026-01-01"), "y": _fake_page("y", "2026-01-01")}
    assert server._weave_write_side(pages2, "y", "x") == ("x", "y")


# ===========================================================================
# unlinked_neighbor — emission, suppression, shape
# ===========================================================================

def test_unlinked_neighbor_emitted_for_similar_unlinked_pair(vault):
    anchor = _seed(vault)
    _mint_pair(vault, anchor)
    res = server.housekeep()
    items = [i for i in res["judgment_queue"] if i["kind"] == "unlinked_neighbor"]
    pairs = {frozenset((i["page"], i["neighbor"])) for i in items}
    assert frozenset(("page-alpha", "page-beta")) in pairs
    item = next(i for i in items if {i["page"], i["neighbor"]} == {"page-alpha", "page-beta"})
    assert "page_summary" in item and "neighbor_summary" in item
    assert "mcp__wiki__write" in item["hint"] and "mcp__wiki__housekeep(ack_unrelated=" in item["hint"]


def test_unlinked_neighbor_suppressed_within_two_hops(vault):
    anchor = _seed(vault)
    server.mint("Page Alpha", anchor, _vocab("alpha"))
    server.mint("Page Beta", anchor, _vocab("beta") + " See [[page-alpha]] for more.")
    res = server.housekeep()
    items = [i for i in res["judgment_queue"] if i["kind"] == "unlinked_neighbor"]
    pairs = {frozenset((i["page"], i["neighbor"])) for i in items}
    assert frozenset(("page-alpha", "page-beta")) not in pairs


def test_unlinked_neighbor_excludes_redirects(vault):
    anchor = _seed(vault)
    server.mint("Page Alpha", anchor, _vocab("alpha"))
    server.mint("Page Gamma", anchor, _vocab("alpha") + " gamma variant extra wording.")
    server.merge(loser="page-gamma", survivor="page-alpha")
    res = server.housekeep()
    items = [i for i in res["judgment_queue"] if i["kind"] == "unlinked_neighbor"]
    assert all("page-gamma" not in (i["page"], i["neighbor"]) for i in items)


def test_unlinked_neighbor_cap_and_true_count(vault):
    anchor = _seed(vault)
    for i in range(20):
        server.mint(f"Node {i}", anchor, _vocab(f"node{i}"))
    res = server.housekeep()
    count = res["judgment_queue_counts"]["unlinked_neighbor"]
    items = [i for i in res["judgment_queue"] if i["kind"] == "unlinked_neighbor"]
    assert len(items) == 150
    assert count > 150  # true uncapped count exceeds the emitted cap
    assert "unlinked_neighbor" in res["judgment_queue_truncated"]
    # Ordering is hybrid (dense + BM25) fused `score`, not raw cosine (see
    # `neighbor_pairs`' docstring) — `score` must still be non-increasing.
    scores = [i["score"] for i in items]
    assert scores == sorted(scores, reverse=True)


# ===========================================================================
# ack_unrelated — roundtrip, hash invalidation, per-pair typo isolation
# ===========================================================================

def test_ack_unrelated_roundtrip_queue_ack_gone_rewrite_back(vault):
    anchor = _seed(vault)
    _mint_pair(vault, anchor)
    res1 = server.housekeep()
    assert any(i["kind"] == "unlinked_neighbor" for i in res1["judgment_queue"])

    ack_res = server.housekeep(ack_unrelated="page-alpha|page-beta")
    assert ack_res["corrected"] == [{"pair": "page-alpha|page-beta", "status": "acknowledged"}]
    pairs_after_ack = {frozenset((i["page"], i["neighbor"]))
                        for i in ack_res["judgment_queue"] if i["kind"] == "unlinked_neighbor"}
    assert frozenset(("page-alpha", "page-beta")) not in pairs_after_ack

    res3 = server.housekeep()  # gone, still, on a later plain call
    pairs3 = {frozenset((i["page"], i["neighbor"]))
              for i in res3["judgment_queue"] if i["kind"] == "unlinked_neighbor"}
    assert frozenset(("page-alpha", "page-beta")) not in pairs3

    server.write(page="page-alpha", source="", body=_vocab("alpha") + " extra rewritten wording.")
    res4 = server.housekeep()  # back, once the verdict's hash is invalidated
    pairs4 = {frozenset((i["page"], i["neighbor"]))
              for i in res4["judgment_queue"] if i["kind"] == "unlinked_neighbor"}
    assert frozenset(("page-alpha", "page-beta")) in pairs4


def test_ack_unrelated_typo_rejects_only_that_pair(vault):
    anchor = _seed(vault)
    server.mint("Page Alpha", anchor, _vocab("alpha"))
    server.mint("Page Beta", anchor, _vocab("beta"))
    server.mint("Page Gamma", anchor, _vocab("gamma"))
    res = server.housekeep(ack_unrelated="page-alpha|page-bxta,page-alpha|page-gamma")
    corrected = res["corrected"]
    rejected = next(c for c in corrected if c.get("pair") == "page-alpha|page-bxta")
    assert rejected["status"] == "rejected"
    assert "candidates" in rejected
    accepted = next(c for c in corrected if c.get("status") == "acknowledged")
    assert accepted["pair"] == "page-alpha|page-gamma"


# ===========================================================================
# uncategorized_category — mechanical dense-unfiled detection
# ===========================================================================

def test_uncategorized_category_fires_dense_not_filed_not_below_threshold(vault):
    anchor = _seed(vault)

    # (1) fires: 5 inbound, zero outbound conceptual links (nowhere to go).
    server.mint("Big Cat", anchor, "")
    for i in range(5):
        server.mint(f"Member {i}", anchor,
                    f"Member {i} belongs to the [[big-cat]] grouping in this fixture, padded out.")

    # (2) not filed: links to a broader category whose own inbound is >= its own.
    server.mint("Database", anchor, "")
    for i in range(5):
        server.mint(f"Gadget {i}", anchor,
                    f"Gadget {i} relies on a [[database]] backend in this fixture, padded out.")
    server.mint("Analytical Database", anchor,
                "It is a specialized [[database]] category for analytics, padded out here.")
    for i in range(5):
        server.mint(f"Widget {i}", anchor,
                    f"Widget {i} is an [[analytical-database]] engine in this fixture, padded out.")

    # (3) below threshold: only 3 inbound.
    server.mint("Small Cat", anchor, "")
    for i in range(3):
        server.mint(f"Tiny {i}", anchor,
                    f"Tiny {i} belongs to the [[small-cat]] grouping in this fixture, padded out.")

    res = server.housekeep()
    items = {i["page"]: i for i in res["judgment_queue"] if i["kind"] == "uncategorized_category"}
    assert "big-cat" in items
    assert items["big-cat"]["member_count"] == 5
    assert "candidates" in items["big-cat"]  # backend present
    assert "analytical-database" not in items  # links to database, whose inbound isn't strictly lower
    assert "small-cat" not in items  # below the >=5 threshold


# ===========================================================================
# ack_unfiled — roundtrip, hash invalidation
# ===========================================================================

def test_ack_unfiled_roundtrip_and_hash_invalidation(vault):
    anchor = _seed(vault)
    server.mint("Big Cat", anchor, "")
    for i in range(5):
        server.mint(f"Member {i}", anchor,
                    f"Member {i} belongs to the [[big-cat]] grouping in this fixture, padded out.")

    res1 = server.housekeep()
    items1 = [i for i in res1["judgment_queue"] if i["kind"] == "uncategorized_category"]
    assert any(i["page"] == "big-cat" for i in items1)

    ack = server.housekeep(ack_unfiled="big-cat")
    assert ack["corrected"] == [{"slug": "big-cat", "status": "acknowledged"}]
    res2 = server.housekeep()
    items2 = [i for i in res2["judgment_queue"] if i["kind"] == "uncategorized_category"]
    assert not any(i["page"] == "big-cat" for i in items2)

    server.write(page="big-cat", source="", body="Filler note that changes big-cat's content hash.")
    res3 = server.housekeep()
    items3 = [i for i in res3["judgment_queue"] if i["kind"] == "uncategorized_category"]
    assert any(i["page"] == "big-cat" for i in items3)


# ===========================================================================
# rewritten_page — fires only after a verdict-invalidating rewrite
# ===========================================================================

def test_rewritten_page_fires_only_after_verdict_invalidating_rewrite(vault):
    anchor = _seed(vault)
    _mint_pair(vault, anchor)
    res1 = server.housekeep()
    assert not any(i["kind"] == "rewritten_page" for i in res1["judgment_queue"])  # fresh mint: never

    server.housekeep(ack_unrelated="page-alpha|page-beta")  # creates a verdict
    server.write(page="page-alpha", source="", body=_vocab("alpha") + " extra words after rewrite.")
    res2 = server.housekeep()
    pages_seen = [i["page"] for i in res2["judgment_queue"] if i["kind"] == "rewritten_page"]
    assert "page-alpha" in pages_seen
    assert "page-beta" not in pages_seen  # beta itself was never rewritten


# ===========================================================================
# orphan enrichment — candidates + neighbor-side hint (critic R7)
# ===========================================================================

def test_orphan_items_carry_candidates_and_neighbor_side_hint(vault):
    anchor = _seed(vault)
    server.mint("Page Alpha", anchor, _vocab("alpha"))  # nothing links TO it -> orphan
    res = server.housekeep()
    orphans = [i for i in res["judgment_queue"] if i["kind"] == "orphan" and i["page"] == "page-alpha"]
    assert orphans
    item = orphans[0]
    assert "candidates" in item
    assert "NEIGHBOR" in item["hint"]


# ===========================================================================
# scoped housekeep — in-scope pair emitted, `clean` never gated by it
# ===========================================================================

def test_unlinked_neighbor_scoped_emits_pair_never_gates_clean(vault):
    anchor = _seed(vault)
    _mint_pair(vault, anchor)
    before = server.housekeep(scope=anchor)
    assert any(i["kind"] == "unlinked_neighbor" for i in before["judgment_queue"])
    clean_before = before["clean"]

    server.housekeep(ack_unrelated="page-alpha|page-beta")
    after = server.housekeep(scope=anchor)
    assert not any(i["kind"] == "unlinked_neighbor" for i in after["judgment_queue"])
    assert after["clean"] == clean_before  # queue emptied, clean unchanged either way


# ===========================================================================
# degradation — no embedding backend: unlinked_neighbor/candidates omitted,
# everything else (store-only kinds, mechanical passes) still works.
# ===========================================================================

def test_degradation_without_embeddings(vault, monkeypatch):
    anchor = _seed(vault)
    _mint_pair(vault, anchor)
    monkeypatch.delenv("WIKI_EMBED_BACKEND", raising=False)
    res = server.housekeep()
    assert res["retrieval"]["model"] == "absent"
    assert "unlinked_neighbor" not in res["judgment_queue_counts"]
    assert not any(i["kind"] == "unlinked_neighbor" for i in res["judgment_queue"])
    orphan_items = [i for i in res["judgment_queue"] if i["kind"] == "orphan"]
    assert all("candidates" not in i for i in orphan_items)
    # store-only kinds still compute without a backend.
    assert "uncategorized_category" in res["judgment_queue_counts"]
    assert "rewritten_page" in res["judgment_queue_counts"]
