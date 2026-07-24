"""merge(): both modes (loser exists / loser is a pure alias), inbound-link
rewrite, and nothing is ever deleted (loser always survives as a redirect)."""
import wiki_mcp.server as server
from conftest import make_root


def _seed(vault):
    make_root(vault, "s.md", text="DuckDB and DuckDB-Wasm are related analytical databases.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", "")
    # 'duckdb-wasm' is a token-prefix qualifier variant of 'duckdb' (A1.2's
    # near-dupe gate) — link [[DuckDB]] in the body to use the escape hatch.
    server.mint("DuckDB Wasm", "a-source", "The wasm build of DuckDB, see [[DuckDB]].")
    return vault


def test_merge_real_page_moves_prose_and_redirects_loser(vault):
    _seed(vault)
    res = server.merge("duckdb-wasm", "duckdb")
    assert res["status"] == "merged"
    assert res["needs_rewrite"] == "duckdb"
    loser = (vault / "wiki" / "duckdb-wasm.md").read_text()
    assert "See [[duckdb]]." in loser
    survivor = (vault / "wiki" / "duckdb.md").read_text()
    assert "## From [[duckdb-wasm]]" in survivor
    assert "wasm build of DuckDB" in survivor


def test_merge_loser_minted_from_survivor_does_not_self_cite(vault):
    """A common merge shape: the loser was originally minted WITH
    source=<survivor> (e.g. a coined sub-concept later folded back into its
    parent), so the loser's own sources: trivially includes the survivor's
    slug. Unioning that into the survivor's sources must never produce a
    self-citation."""
    _seed(vault)
    # 'duckdb-extension' is a token-prefix qualifier variant of 'duckdb' —
    # link [[DuckDB]] to use the near-dupe escape hatch.
    server.mint("DuckDB Extension", "duckdb", "An extension mechanism for [[DuckDB]].")
    res = server.merge("duckdb-extension", "duckdb")
    assert res["status"] == "merged"
    import wiki_graph as wg
    pages, _archive_files, _listing_issues = wg.build_graph(str(vault))
    assert "duckdb" not in pages["duckdb"].sources


def test_merge_edge_counted_immediately_then_link_text_canonicalized_by_housekeep(vault):
    """Regression / NEW CONTRACT (was test_merge_rewrites_inbound_links,
    which encoded the OLD, buggy behavior): merge() used to eagerly rewrite
    every inbound [[loser]] link vault-wide — a hidden global side effect
    that made concurrent merge() calls from parallel /wiki-lint subagents
    unsafe (two subagents could unknowingly write the same third page at
    once, even with disjoint page partitions). merge() is now a genuine
    TWO-PAGE operation: it touches only loser+survivor.

    The new contract: (1) the graph edge counts for the survivor
    IMMEDIATELY after merge() — because edges resolve through redirect
    hops at read time — even though the on-disk link text is untouched;
    (2) the stale [[duckdb-wasm]] text survives merge() itself; (3) the
    next housekeep() run canonicalizes it to [[duckdb]] as part of its
    single-writer re-render pass."""
    import wiki_graph as wg
    _seed(vault)
    # source=duckdb (derived) so this mint isn't subject to the hard,
    # root-scoped L2 grounding gate — this test is about inbound-link rewrite.
    server.mint("SQLite", "duckdb", "Often compared to [[duckdb-wasm]].")
    res = server.merge("duckdb-wasm", "duckdb")
    assert res["status"] == "merged"
    assert "rewired_inbound" not in res  # no more vault-wide side effect

    # (1) edge counted for survivor immediately, without a rewrite.
    page_before = (vault / "wiki" / "sqlite.md").read_text()
    assert "[[duckdb-wasm]]" in page_before  # (2) link text untouched by merge()
    pages, _archive_files, _listing_issues = wg.build_graph(str(vault))
    inbound = wg.compute_inbound(pages)
    assert "sqlite" in inbound.get("duckdb", set())

    # (3) housekeep()'s re-render pass canonicalizes the link text.
    hk = server.housekeep()
    assert hk["links_canonicalized"] >= 1
    page_after = (vault / "wiki" / "sqlite.md").read_text()
    assert "[[duckdb]]" in page_after
    assert "[[duckdb-wasm]]" not in page_after


def test_merge_loser_absent_creates_redirect(vault):
    _seed(vault)
    res = server.merge("duckdb-lite", "duckdb")
    assert res["status"] == "redirect_created"
    page = (vault / "wiki" / "duckdb-lite.md").read_text()
    assert "See [[duckdb]]." in page


def test_merge_idempotent_already_redirected(vault):
    _seed(vault)
    server.merge("duckdb-lite", "duckdb")
    res = server.merge("duckdb-lite", "duckdb")
    assert res["status"] == "already_redirected"


def test_merge_rejects_same_page(vault):
    _seed(vault)
    res = server.merge("DuckDB", "duckdb")
    assert res["status"] == "rejected"
    assert res["reason"] == "same_page"


def test_merge_rejects_missing_survivor(vault):
    _seed(vault)
    res = server.merge("duckdb-lite", "no-such-page")
    assert res["status"] == "rejected"
    assert res["reason"] == "no_such_survivor"


def test_merge_rejects_conflicting_redirect(vault):
    """A loser slug that already redirects somewhere ELSE must be a hard
    rejection, not silently re-pointed at a different survivor."""
    _seed(vault)
    server.mint("SQLite", "duckdb", "")
    first = server.merge("duckdb-lite", "duckdb")  # duckdb-lite -> redirect to duckdb
    assert first["status"] == "redirect_created"
    res = server.merge("duckdb-lite", "sqlite")
    assert res["status"] == "rejected"
    assert res["reason"] == "conflicting_redirect"
    # untouched — still redirects to the ORIGINAL survivor
    page = (vault / "wiki" / "duckdb-lite.md").read_text()
    assert "See [[duckdb]]." in page


def test_merge_fold_fix_detects_same_page_across_sharp_spelling(vault):
    """Regression for the review's C1 live bug at merge()'s two fold sites:
    a `loser=` argument spelled with a raw '#' ('...#2330') must be
    recognized as the SAME identity as a survivor minted from the plain
    '...2330' title (no separate mint ever created a '...-sharp-2330'
    page) — folding the RAW `loser` string now matches the survivor's own
    title-fold, so this must reject `same_page` instead of silently
    registering a spurious new alias page."""
    make_root(vault, "s.md",
              text="A GitHub thread: Integration With Obsidian 2330, discussed at length.\n",
              title="A Source")
    server.mint("Integration With Obsidian 2330", "a-source", "")
    res = server.merge("Integration With Obsidian #2330", "integration-with-obsidian-2330")
    assert res["status"] == "rejected"
    assert res["reason"] == "same_page"
    assert not (vault / "wiki" / "integration-with-obsidian-sharp-2330.md").exists()
