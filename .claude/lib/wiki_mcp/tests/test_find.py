"""find(): the ONE identity resolver — exact, redirect, normalized-equivalence
(L1 fold), ambiguous, and no-match cases."""
import wiki_mcp.server as server
from conftest import make_root, write_raw_page


def test_find_exact(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "")
    res = server.find("DuckDB")
    assert res["found"] is True
    assert res["resolved"] == "duckdb"
    assert res["corrected"] is False


def test_find_no_match_gives_candidates(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "")
    res = server.find("Duckdeeb")
    assert res["found"] is False
    assert any(c["slug"] == "duckdb" for c in res["candidates"])


def test_find_normalized_equivalence_match(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "")
    res = server.find("Duck DB")
    assert res["found"] is True
    assert res["resolved"] == "duckdb"
    assert res["corrected"] is True


def test_find_ambiguous_fold_match(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("Duck-DB", "a-source", "")
    server.mint("Duck DB Two", "a-source", "")
    # 'Duck DB Two' folds to 'duckdbtwo', not ambiguous with 'duck-db' -> just
    # confirm a genuinely ambiguous case: two pages that fold identically can
    # never coexist (L1 blocks the second mint), so simulate ambiguity via a
    # query whose fold matches nothing exactly but is a substring/near miss.
    res = server.find("DuckDB")
    # 'duckdb' folds identically to 'duck-db' -> single match, not ambiguous
    assert res["found"] is True
    assert res["resolved"] == "duck-db"


def test_find_resolves_through_redirect(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "")
    server.merge("duckdb-wasm", "duckdb")  # loser doesn't exist -> redirect created
    res = server.find("DuckDB Wasm")
    assert res["found"] is True
    assert res["resolved"] == "duckdb"
    assert res["corrected"] is True


def test_find_resolves_sharp_spelling_across_raw_title_fold(vault):
    """Regression for the review's C1 live bug (the `#NNN` double-identity
    bug): `slugify()` spells `#` out as the word 'sharp', so folding the
    ALREADY-SLUGIFIED string diverges from folding the RAW query/title —
    `find("...#2330")` must still resolve to a page minted from the plain
    "...2330" title (no `#` at all), since both fold to the same raw-title
    key now."""
    make_root(vault, "s.md",
              text="A GitHub thread: Integration With Obsidian 2330, discussed at length.\n",
              title="A Source")
    server.mint("Integration With Obsidian 2330", "a-source", "")
    res = server.find("Integration With Obsidian #2330")
    assert res["found"] is True
    assert res["resolved"] == "integration-with-obsidian-2330"
    assert res["corrected"] is True


def test_find_genuinely_ambiguous_fold_match(vault):
    """Two real pages whose slugs differ only in WHERE a separator falls
    (`foo-bar` vs `foob-ar` — both fold to `foobar` since fold() strips
    separators entirely, but slugify() preserves their position) is a state
    normal mint() flow can never produce (L1 blocks a second
    fold-colliding mint) — constructed here via write_raw_page to exercise
    the real ambiguous branch, since a query slug equal to neither existing
    page ('fo-obar') still folds to the same key as both."""
    write_raw_page(vault, "foo-bar", {"title": "Foo Bar", "created": "2026-01-01",
                                       "updated": "2026-01-01", "sources": ["archive/x.md"]},
                   body="content\n")
    write_raw_page(vault, "foob-ar", {"title": "Foob Ar", "created": "2026-01-01",
                                       "updated": "2026-01-01", "sources": ["archive/x.md"]},
                   body="content\n")
    res = server.find("fo-obar")
    assert res["found"] is False
    assert "ambiguous" in res["note"]
    assert {c["slug"] for c in res["candidates"]} == {"foo-bar", "foob-ar"}
