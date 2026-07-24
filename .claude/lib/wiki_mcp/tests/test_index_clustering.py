"""M6: `wg.cluster_index()` — deterministic greedy clustering of the
conceptual graph for index.md (anchoring, pass-1/pass-2 assignment,
leftover components, islands, aliases) — plus `housekeep()`'s clustered
`index.md` renderer built on top of it (format, byte-stable determinism)."""
import wiki_graph as wg
import wiki_mcp.server as server
from conftest import make_root


# ===========================================================================
# pure-function tests — wg.cluster_index(pages, conceptual_inbound)
# ===========================================================================

def _page(slug, links=(), sources=(), redirect=None):
    if redirect:
        return wg.Page(slug=slug, rel_path=f"{slug}.md",
                       meta={"title": slug, "created": "2026-01-01", "updated": "2026-01-01",
                             "sources": list(sources) or [redirect]},
                       prose=f"See [[{redirect}]].", prose_links=(redirect,), redirect=redirect)
    prose = " ".join(f"[[{t}]]" for t in links) if links else "Plain content, no links at all."
    return wg.Page(slug=slug, rel_path=f"{slug}.md",
                   meta={"title": slug, "created": "2026-01-01", "updated": "2026-01-01",
                         "sources": list(sources)},
                   prose=prose, prose_links=tuple(links), redirect=None)


def _graph(*pages):
    return {p.slug: p for p in pages}


def test_empty_vault_produces_empty_structure():
    assert wg.cluster_index({}, {}) == {"clusters": [], "islands": [], "aliases": []}


def test_pass1_page_linked_to_two_anchors_joins_most_linked_one():
    """A page directly adjacent to two anchors joins the one with more
    conceptual inbound (the tie rule `(-inbound, anchor_slug)` — see
    `cluster_index`'s docstring for why 'most links' reduces to this given
    binary conceptual adjacency)."""
    pages_list = [_page(f"la{i}", links=["anchor-a"]) for i in range(6)]
    pages_list += [_page(f"lb{i}", links=["anchor-b"]) for i in range(7)]
    pages_list.append(_page("anchor-a"))
    pages_list.append(_page("anchor-b"))
    pages_list.append(_page("x", links=["anchor-a", "anchor-b"]))
    pages = _graph(*pages_list)
    conceptual_inbound = wg.compute_conceptual_inbound(pages)
    assert len(conceptual_inbound["anchor-a"]) == 7   # la0..5 + x
    assert len(conceptual_inbound["anchor-b"]) == 8   # lb0..6 + x — strictly denser

    result = wg.cluster_index(pages, conceptual_inbound)
    anchors = {c["anchor"]: c for c in result["clusters"]}
    assert set(anchors) == {"anchor-a", "anchor-b"}
    assert "x" in anchors["anchor-b"]["members"]
    assert "x" not in anchors["anchor-a"]["members"]


def test_pass2_chains_multiple_hops_into_anchor_cluster():
    """A page with no DIRECT anchor adjacency (misses pass 1) still joins
    the anchor's cluster in pass 2 by chaining through an already-assigned
    neighbor — and that chaining is transitive (2+ hops)."""
    pages_list = [_page(f"la{i}", links=["anchor-a"]) for i in range(6)]
    pages_list.append(_page("anchor-a"))
    pages_list.append(_page("chain1", links=["la0"]))       # 1 hop from an assigned page
    pages_list.append(_page("chain2", links=["chain1"]))    # 2 hops from an assigned page
    pages = _graph(*pages_list)
    conceptual_inbound = wg.compute_conceptual_inbound(pages)
    result = wg.cluster_index(pages, conceptual_inbound)
    anchors = {c["anchor"]: c for c in result["clusters"]}
    assert "chain1" in anchors["anchor-a"]["members"]
    assert "chain2" in anchors["anchor-a"]["members"]
    assert result["islands"] == []


def test_leftover_component_of_three_or_more_becomes_its_own_cluster():
    """A connected component with no anchor adjacency at all (nothing in it
    reaches DENSE_INBOUND_THRESHOLD) but >= 3 members becomes its OWN
    cluster, anchored on its own max-inbound member."""
    leaf_a = _page("leaf-a", links=["leaf-b"])
    leaf_b = _page("leaf-b", links=["leaf-a"])
    leaf_c = _page("leaf-c", links=["leaf-a"])
    pages = _graph(leaf_a, leaf_b, leaf_c)
    conceptual_inbound = wg.compute_conceptual_inbound(pages)
    assert len(conceptual_inbound.get("leaf-a", ())) == 2   # leaf-b, leaf-c both link in
    result = wg.cluster_index(pages, conceptual_inbound)
    assert result["islands"] == []
    assert len(result["clusters"]) == 1
    cluster = result["clusters"][0]
    assert cluster["anchor"] == "leaf-a"
    assert cluster["members"] == ["leaf-a", "leaf-b", "leaf-c"]


def test_smaller_components_and_singletons_become_islands():
    lonely = _page("lonely")
    pair_a = _page("pair-a", links=["pair-b"])
    pair_b = _page("pair-b", links=["pair-a"])
    pages = _graph(lonely, pair_a, pair_b)
    conceptual_inbound = wg.compute_conceptual_inbound(pages)
    result = wg.cluster_index(pages, conceptual_inbound)
    assert result["clusters"] == []
    assert result["islands"] == ["lonely", "pair-a", "pair-b"]


def test_redirects_report_as_aliases_never_as_members_or_islands():
    survivor = _page("survivor")
    loser = _page("loser", redirect="survivor")
    pages = _graph(survivor, loser)
    conceptual_inbound = wg.compute_conceptual_inbound(pages)
    result = wg.cluster_index(pages, conceptual_inbound)
    assert result["aliases"] == [("loser", "survivor")]
    all_members = {m for c in result["clusters"] for m in c["members"]}
    assert "loser" not in all_members
    assert "loser" not in result["islands"]


def test_cluster_index_is_deterministic_across_calls():
    """Two calls over the exact same (pages, conceptual_inbound) — the same
    inputs `housekeep()` would pass on two consecutive runs of an unchanged
    vault — must produce byte-identical (here: value-identical) structure."""
    pages_list = [_page(f"la{i}", links=["anchor-a"]) for i in range(6)]
    pages_list += [
        _page("anchor-a"),
        _page("chain1", links=["la0"]),
        _page("leaf-a", links=["leaf-b"]),
        _page("leaf-b", links=["leaf-a"]),
        _page("leaf-c", links=["leaf-a"]),
        _page("lonely"),
        _page("survivor"),
        _page("loser", redirect="survivor"),
    ]
    pages = _graph(*pages_list)
    conceptual_inbound = wg.compute_conceptual_inbound(pages)
    r1 = wg.cluster_index(pages, conceptual_inbound)
    r2 = wg.cluster_index(pages, conceptual_inbound)
    assert r1 == r2


# ===========================================================================
# housekeep() integration — the rendered index.md format + byte stability
# ===========================================================================

def test_housekeep_index_clusters_dense_hub(vault):
    make_root(vault, "s.md",
              text="DuckDB is a popular analytical database engine used across many "
                   "client integrations.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", "")
    for i in range(6):
        server.mint(f"DuckDB Client {i}", "a-source", f"Client {i} for [[duckdb]].")
    server.housekeep()
    idx = (vault / "index.md").read_text()
    assert idx.startswith("# Wiki Index\n")
    assert "## [duckdb](wiki/duckdb.md) — 7 pages" in idx
    for i in range(6):
        assert f"[duckdb-client-{i}](wiki/duckdb-client-{i}.md)" in idx
    assert "## Islands — " in idx
    assert "## Aliases" in idx
    # a-source (the root) has no conceptual edges of its own — an island.
    islands_section = idx.split("## Islands", 1)[1].split("## Aliases", 1)[0]
    assert "[a-source](wiki/a-source.md)" in islands_section


def test_housekeep_index_aliases_section_lists_redirects(vault):
    make_root(vault, "s.md", text="DuckDB and DuckDB Two are related database engines.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", "")
    server.mint("DuckDB Two", "a-source", "Related to [[duckdb]].")
    server.merge(loser="duckdb-two", survivor="duckdb")
    server.housekeep()
    idx = (vault / "index.md").read_text()
    aliases_section = idx.split("## Aliases", 1)[1]
    assert "[duckdb-two](wiki/duckdb-two.md) → [duckdb](wiki/duckdb.md)" in aliases_section


def test_housekeep_index_byte_stable_across_two_runs(vault):
    make_root(vault, "s.md", text="DuckDB and SQLite are both embedded databases.\n", title="A Source")
    server.mint("DuckDB", "a-source", "")
    server.mint("SQLite", "a-source", "Related to [[duckdb]].")
    server.housekeep()
    idx1 = (vault / "index.md").read_text()
    server.housekeep()
    idx2 = (vault / "index.md").read_text()
    assert idx1 == idx2


def test_housekeep_index_empty_vault_has_islands_and_aliases_headers(vault):
    server.housekeep()
    idx = (vault / "index.md").read_text()
    assert idx.strip() == "# Wiki Index\n\n## Islands — 0 pages\n\n## Aliases".strip()
