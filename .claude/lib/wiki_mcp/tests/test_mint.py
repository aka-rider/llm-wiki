"""mint(): L1 hard collision, scoped L2 grounded-title gate, unresolved-link
rejection, and the soft echoes (near_matches / ungrounded_title / corrected)."""
import wiki_graph as wg
import wiki_mcp.server as server
from conftest import make_root


def test_mint_success_root_sourced(vault):
    make_root(vault, "s.md", text="DuckDB is an in-process analytical database.\n", title="A Source")
    res = server.mint("DuckDB", "a-source", "DuckDB is fast.")
    assert res["status"] == "minted"
    assert res["slug"] == "duckdb"
    page = (vault / "wiki" / "duckdb.md").read_text()
    assert "sources:" in page
    assert "- [[a-source]]" in page


def test_mint_rejects_existing_page(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "")
    res = server.mint("DuckDB", "a-source", "")
    assert res["status"] == "rejected"
    assert res["reason"] == "l1_exists"


def test_mint_rejects_l1_fold_collision(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "")
    res = server.mint("Duck DB", "a-source", "")
    assert res["status"] == "rejected"
    assert res["reason"] == "l1_fold_collision"
    assert res["candidates"][0]["slug"] == "duckdb"


def test_mint_rejects_bad_source(vault):
    res = server.mint("DuckDB", "no-such-source", "")
    assert res["status"] == "rejected"
    assert res["reason"] == "bad_source"


def test_mint_requires_source(vault):
    res = server.mint("DuckDB", "", "")
    assert res["status"] == "rejected"
    assert res["reason"] == "missing_source"


def test_mint_l2_hard_rejects_fabricated_root_sourced_title(vault):
    make_root(vault, "s.md", text="This source discusses embedded databases in general.\n",
              title="A Source")
    res = server.mint("Glorbnaxious Brewery", "a-source", "")
    assert res["status"] == "rejected"
    assert res["reason"] == "l2_ungrounded_title"


def test_mint_l2_hard_rejects_title_that_only_straddle_matches(vault):
    """Regression for the L2 grounding false-positive: a fabricated title
    whose fold()-equivalent would spuriously "occur" in the source only by
    straddling two unrelated adjacent words (naive concatenation of "I brew
    tea my way" contains "team") must still hard-reject."""
    make_root(vault, "s.md", text="I brew tea my way every single morning without fail.\n",
              title="A Source")
    res = server.mint("Team", "a-source", "")
    assert res["status"] == "rejected"
    assert res["reason"] == "l2_ungrounded_title"


def test_mint_l2_soft_flags_derived_sourced_coined_category(vault):
    make_root(vault, "s.md", text="DuckDB is an in-process analytical database.\n", title="A Source")
    server.mint("DuckDB", "a-source", "")
    res = server.mint("Analytical Database", "duckdb", "")
    assert res["status"] == "minted"
    # 'analytical database' does not verbatim-occur, but the >=4-char-token
    # fallback ('analytical', 'database') DOES occur in the root text, so
    # this specific example actually grounds. Use a genuinely coined label
    # instead to exercise the soft flag.
    res2 = server.mint("Columnar Storage Engines", "duckdb", "")
    assert res2["status"] == "minted"
    assert res2.get("ungrounded_title") is True


def test_mint_downgrades_unresolved_prose_link(vault):
    """An unresolved ORDINARY prose link no longer rejects the whole page —
    it's rewritten to plain text and echoed via `downgraded_links` (with
    candidates), so attempting a link is free instead of a whole-page
    gamble. The page IS written, with no dead link on disk."""
    make_root(vault, "s.md", title="A Source")
    res = server.mint("DuckDB", "a-source", "See [[nonexistent-page]] for more.")
    assert res["status"] == "minted"
    dg = res["downgraded_links"]
    assert dg[0]["link"] == "[[nonexistent-page]]"
    assert dg[0]["kept_text"] == "nonexistent-page"
    assert "candidates" in dg[0]
    assert res["downgraded_links_hint"]
    page = (vault / "wiki" / "duckdb.md").read_text()
    assert "[[nonexistent-page]]" not in page
    assert "nonexistent-page" in page  # kept as plain text, not silently dropped
    # no dead link ever reaches disk — the scanner agrees
    report = wg.scan(str(vault))
    assert not any(d["page"] == "duckdb" for d in report["issues"]["dead_links"])


def test_mint_downgraded_aliased_link_keeps_display_text(vault):
    make_root(vault, "s.md", title="A Source")
    res = server.mint("DuckDB", "a-source", "See [[nonexistent-page|the missing thing]].")
    assert res["status"] == "minted"
    assert res["downgraded_links"][0]["kept_text"] == "the missing thing"
    page = (vault / "wiki" / "duckdb.md").read_text()
    assert "the missing thing" in page
    assert "[[nonexistent-page" not in page


def test_mint_rejects_unresolved_quote_attribution(vault):
    """The downgrade carve-out: a quote-pin ATTRIBUTION link (`"..."
    ([[source]])`) is provenance, not navigation — downgrading it to plain
    text would silently change which source the quote claims to verify
    against, so it still hard-rejects, and nothing is written."""
    make_root(vault, "s.md", text="DuckDB is an in-process analytical database.\n", title="A Source")
    res = server.mint("DuckDB", "a-source",
                       'Claim: > "DuckDB is an in-process analytical database." ([[no-such-src]]).')
    assert res["status"] == "rejected"
    assert res["reason"] == "unresolved_attribution"
    assert res["rejected_links"][0]["link"] == "[[no-such-src]]"
    assert res["rejected_links"][0]["attribution"] is True
    assert not (vault / "wiki" / "duckdb.md").exists()


def test_mint_heals_link_to_redirect_target(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "")
    server.merge("duckdb-wasm", "duckdb")
    # source=duckdb (a DERIVED page) so the L2 grounding gate is soft, not
    # hard — this test is about link healing, not title grounding.
    res = server.mint("SQLite", "duckdb", "Compare with [[duckdb-wasm]].")
    assert res["status"] == "minted"
    assert any("duckdb-wasm" in c and "duckdb" in c for c in res.get("corrected", []))
    page = (vault / "wiki" / "sqlite.md").read_text()
    assert "[[duckdb]]" in page
    assert "[[duckdb-wasm]]" not in page


# ===========================================================================
# #NNN double-identity regression (C1 / the fold-fix)
# ===========================================================================

def test_mint_rejects_l1_fold_collision_across_sharp_spelling(vault):
    """Regression for the review's C1 live bug: `slugify()` spells `#` out
    as the word 'sharp' ('...#2330' -> slug '...-sharp-2330'), so folding
    the ALREADY-SLUGIFIED string ('...sharp2330') could never fold-match a
    sibling minted from a raw title lacking the '#' ('...2330' ->
    '...2330') — the two identities could coexist forever. Folding the RAW
    title first closes this: both fold to the identical 'integration
    with obsidian 2330' key, so the SECOND mint must now L1-fold-collide
    instead of silently minting a second page for the same subject."""
    make_root(vault, "s.md",
              text="A GitHub thread: Integration With Obsidian 2330, discussed at length.\n",
              title="A Source")
    res1 = server.mint("Integration With Obsidian 2330", "a-source", "")
    assert res1["status"] == "minted"
    assert res1["slug"] == "integration-with-obsidian-2330"

    res2 = server.mint("Integration With Obsidian #2330", "a-source", "")
    assert res2["status"] == "rejected"
    assert res2["reason"] == "l1_fold_collision"
    assert res2["candidates"][0]["slug"] == "integration-with-obsidian-2330"


# ===========================================================================
# frontmatter-in-body guard (the cpp.md artifact)
# ===========================================================================

def test_mint_rejects_duplicated_frontmatter_block_in_body(vault):
    """A second YAML-frontmatter-shaped block ('---' line followed by a
    'title:' line) pasted into the body — the exact `cpp.md` artifact the
    2026-07-24 review found — must hard-reject, never silently write."""
    make_root(vault, "s.md", title="A Source")
    body = (
        "Real prose about DuckDB.\n\n"
        "---\ntitle: DuckDB\ncreated: '2026-01-01'\nupdated: '2026-01-01'\n"
        "sources:\n- a-source\n---\n\nDuplicated prose."
    )
    res = server.mint("DuckDB", "a-source", body)
    assert res["status"] == "rejected"
    assert res["reason"] == "frontmatter_in_body"
    assert not (vault / "wiki" / "duckdb.md").exists()


def test_mint_echoes_near_matches(vault):
    make_root(vault, "s.md", text="DuckDB, from DuckDB Labs, is an in-process analytical database.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", "")
    # 'duckdb-labs' is a token-prefix qualifier variant of the existing
    # 'duckdb' (A1.2's near-dupe gate) — link the candidate in the body to
    # use the escape hatch, so this mint can still succeed and exercise the
    # (separate) near_matches echo.
    res = server.mint("DuckDB Labs", "a-source", "The company behind [[DuckDB]].")
    assert res["status"] == "minted"
    assert any(c["slug"] == "duckdb" for c in res.get("near_matches", []))


def test_mint_rejects_malformed_title(vault):
    make_root(vault, "s.md", title="A Source")
    res = server.mint("x" * 100, "a-source", "")
    assert res["status"] == "error"


def test_mint_index_title_no_collision_with_meta_index_md(vault):
    """A real page legitimately titled "Index" (plausible in this domain —
    a database index) must be mintable and visible via find()/scan(): the
    derived meta files (index.md, log.md) live at the VAULT root, outside
    wiki/, precisely so the "index"/"log" slugs stay free for real pages."""
    make_root(vault, "s.md", text="A database index speeds up lookups.\n", title="A Source")
    res = server.mint("Index", "a-source", "A database index is a data structure.")
    assert res["status"] == "minted"
    assert res["slug"] == "index"
    assert (vault / "wiki" / "index.md").is_file()

    found = server.find("Index")
    assert found["found"] is True
    assert found["resolved"] == "index"

    pages, _archive_files, _listing_issues = wg.build_graph(str(vault))
    assert "index" in pages  # visible in the graph, not silently excluded

    # a second mint of the same title must hard-reject as an ordinary L1
    # collision — never a silent overwrite made possible by invisibility.
    res2 = server.mint("Index", "a-source", "")
    assert res2["status"] == "rejected"


def test_mint_fenced_managed_heading_lookalike_is_content_not_a_cut(vault):
    """Regression: the managed-section stripper used to cut the body at the
    FIRST literal '## Sources' line found ANYWHERE, including inside a
    fenced code block (e.g. a tutorial example showing the wiki's own page
    format) — silently discarding everything after it. The stripper is now
    fence-aware: a heading-shaped line inside a fence is content, and
    everything after the fence (including a legitimate own '## Sources'
    cut later, outside any fence) must survive untouched."""
    make_root(vault, "s.md", title="A Source")  # default text mentions DuckDB
    server.mint("DuckDB", "a-source", "")
    body = ("Fence intro prose.\n\n"
            "```markdown\n## Sources\n- example inside a code block\n```\n\n"
            "IMPORTANT PROSE AFTER THE FENCE.\n")
    # source=duckdb (derived) so this mint isn't subject to the hard,
    # root-scoped L2 grounding gate — this test is about fence-awareness.
    res = server.mint("Fence", "duckdb", body)
    assert res["status"] == "minted"
    page = (vault / "wiki" / "fence.md").read_text()
    assert "IMPORTANT PROSE AFTER THE FENCE" in page
    assert "example inside a code block" in page


def test_mint_wikilink_in_inline_code_is_literal_text_not_a_link(vault):
    """Regression: mint()/write() rejected `[[pattern]]` inside inline code
    (`` `[[pattern]]` ``) as an unresolved link — the healer was fence-aware
    but not inline-code-aware, while the scanner's own extract_links()
    already correctly ignored it. `[[pattern]]` inside a backtick span must
    mint successfully (never rejected) and must not appear as a real
    out-link/edge."""
    make_root(vault, "s.md", title="A Source")  # default text mentions DuckDB
    server.mint("DuckDB", "a-source", "")
    # source=duckdb (derived) so this mint isn't subject to the hard,
    # root-scoped L2 grounding gate — this test is about inline-code awareness.
    res = server.mint("Inline", "duckdb", "Use the `[[pattern]]` syntax in Obsidian.")
    assert res["status"] == "minted"
    page = (vault / "wiki" / "inline.md").read_text()
    assert "`[[pattern]]`" in page
    assert "pattern" not in wg.extract_links(page)  # not a graph edge
    pages, _archive_files, _listing_issues = wg.build_graph(str(vault))
    assert "pattern" not in pages["inline"].out_keys


# ===========================================================================
# near-dupe qualifier-variant gate (A1.2)
# ===========================================================================

def test_mint_rejects_near_dupe_qualifier_variant(vault):
    make_root(vault, "s.md", title="A Source")  # default text mentions DuckDB
    server.mint("DuckDB", "a-source", "")
    res = server.mint("DuckDB Postgres Considered Harmful", "duckdb", "No link back to the parent.")
    assert res["status"] == "rejected"
    assert res["reason"] == "near_dupe_title"
    assert res["candidates"][0]["slug"] == "duckdb"
    assert res["next_action"]["tool"] == "mint"
    # nothing written
    assert not (vault / "wiki" / "duckdb-postgres-considered-harmful.md").exists()


def test_mint_near_dupe_body_link_escape_hatch_allows_mint(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "")
    res = server.mint("DuckDB Postgres Considered Harmful", "duckdb",
                       "A genuinely distinct essay about [[DuckDB]] internals.")
    assert res["status"] == "minted"
    assert (vault / "wiki" / "duckdb-postgres-considered-harmful.md").is_file()


def test_mint_near_dupe_gate_catches_reversed_minting_order(vault):
    """The gate must catch the qualifier-variant pair regardless of WHICH
    one was minted first — mint the LONG variant first (root-sourced, so it
    must actually ground), then the SHORT one (the reverse of the usual
    ordering) must still be caught."""
    make_root(vault, "s.md",
              text="DuckDB Postgres Considered Harmful is an essay about running DuckDB atop "
                   "Postgres.\n", title="A Source")
    r1 = server.mint("DuckDB Postgres Considered Harmful", "a-source", "An essay about databases.")
    assert r1["status"] == "minted"
    res = server.mint("DuckDB", "a-source", "The database itself, unlinked.")
    assert res["status"] == "rejected"
    assert res["reason"] == "near_dupe_title"
    assert res["candidates"][0]["slug"] == "duckdb-postgres-considered-harmful"


def test_find_ranks_token_prefix_candidates_first(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "")
    r2 = server.mint("DuckDB Postgres Considered Harmful", "duckdb", "See [[DuckDB]].")
    assert r2["status"] == "minted"
    # A competing candidate that's a CLOSER difflib match for the query
    # (one character off: 'duckdb-postgres' vs 'duckdb-postgre') but is NOT
    # a token-prefix pair ('postgre' != 'postgres') — this is what actually
    # exercises the ranking: without the token-prefix-first promotion, raw
    # string-similarity would put THIS candidate at position 0.
    r3 = server.mint("DuckDB Postgre", "duckdb", "An unrelated near-miss name, see [[DuckDB]].")
    assert r3["status"] == "minted"
    res = server.find("duckdb-postgres")
    assert res["found"] is False
    # both 'duckdb' and 'duckdb-postgres-considered-harmful' are token-
    # prefix matches for the query — they must rank ahead of any plain
    # difflib/substring match (recall for those is already covered), and
    # the FIRST candidate specifically must be a genuine token-prefix match.
    assert res["candidates"][0]["slug"] == "duckdb"
    top_slugs = {c["slug"] for c in res["candidates"][:2]}
    assert top_slugs == {"duckdb", "duckdb-postgres-considered-harmful"}


# ===========================================================================
# near-dupe gate: redirect aliases resolve to their survivor (A1.2 fix)
# ===========================================================================

def test_mint_near_dupe_gate_resolves_redirect_alias_to_survivor(vault):
    """A merge loser's now-abandoned alias slug must still gate a LATER
    token-prefix variant — resolved to the SURVIVOR the loser was folded
    into, not the dead redirect stub (which `_token_prefix_matches` used to
    skip entirely, silently ungating this exact case)."""
    make_root(vault, "s.md", text="Gadget and Widget Pro are both examples of small hardware.\n",
              title="A Source")
    server.mint("Gadget", "a-source", "")
    server.mint("Widget Pro", "a-source", "Related to [[gadget]].")
    merge_res = server.merge("widget-pro", "gadget")
    assert merge_res["status"] == "merged"
    res = server.mint("Widget Pro Max", "gadget", "No link to the survivor.")
    assert res["status"] == "rejected"
    assert res["reason"] == "near_dupe_title"
    assert res["candidates"][0]["slug"] == "gadget"
    assert not (vault / "wiki" / "widget-pro-max.md").exists()


def test_mint_near_dupe_gate_redirect_alias_acknowledged_via_survivor_link(vault):
    """Same setup, but the body DOES link the survivor — the escape hatch
    still works once the candidate is correctly resolved."""
    make_root(vault, "s.md", text="Gadget and Widget Pro are both examples of small hardware.\n",
              title="A Source")
    server.mint("Gadget", "a-source", "")
    server.mint("Widget Pro", "a-source", "Related to [[gadget]].")
    server.merge("widget-pro", "gadget")
    res = server.mint("Widget Pro Max", "gadget", "A distinct variant of [[gadget]].")
    assert res["status"] == "minted"
    assert (vault / "wiki" / "widget-pro-max.md").is_file()


# ===========================================================================
# quote_mismatch hard reject (A1.3)
# ===========================================================================

# ===========================================================================
# category (derived-sourced) mint: token-share near_matches + merge-NOW hint
# ===========================================================================

def test_mint_category_extends_near_matches_with_token_share(vault):
    """A derived-sourced (coined-category) mint must surface an existing
    page sharing a hyphen TOKEN ('analytical-database' vs 'database') —
    difflib's ratio cutoff misses that relationship — plus the strengthened
    merge-NOW hint. Root-sourced mints get neither."""
    make_root(vault, "s.md", text="This database paper describes DuckDB in depth.\n",
              title="A Source")
    server.mint("Database", "a-source", "")
    server.mint("DuckDB", "a-source", "")
    res = server.mint("Analytical Database", "duckdb", "The category [[duckdb]] belongs to.")
    assert res["status"] == "minted"
    assert any(c["slug"] == "database" for c in res["near_matches"])
    assert "merge" in res["near_matches_hint"]


def test_mint_root_sourced_near_matches_have_no_category_hint(vault):
    make_root(vault, "s.md", text="DuckDB, from DuckDB Labs, is an in-process analytical database.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", "")
    res = server.mint("DuckDB Labs", "a-source", "The company behind [[DuckDB]].")
    assert res["status"] == "minted"
    assert "near_matches_hint" not in res


def test_mint_l2_reject_hint_names_category_recipe(vault):
    """The L2 hard-reject for a root-sourced ungrounded title must carry the
    full category recipe (linked sentence first, find(), then mint with
    source=<concept page>) — the driver follows next_action/hints, not
    documentation."""
    make_root(vault, "s.md", text="This source discusses embedded databases in general.\n",
              title="A Source")
    res = server.mint("DBMS", "a-source", "")
    assert res["status"] == "rejected"
    assert res["reason"] == "l2_ungrounded_title"
    assert "source=<the concept page>" in res["error"]


# ===========================================================================
# unlinked_mentions echo (deterministic corpus discovery)
# ===========================================================================

def test_mint_echoes_unlinked_mentions(vault):
    """Prose naming an existing page as PLAIN TEXT must surface it via
    `unlinked_mentions`; the same name actually [[linked]] must not."""
    make_root(vault, "s.md", text="Consistent hashing and Amazon Dynamo are discussed.\n",
              title="A Source")
    server.mint("Consistent Hashing", "a-source", "")
    res = server.mint("Amazon Dynamo", "a-source",
                       "Amazon Dynamo relies on consistent hashing for partitioning.")
    assert res["status"] == "minted"
    assert any(m["slug"] == "consistent-hashing" for m in res["unlinked_mentions"])


def test_mint_linked_mention_not_echoed(vault):
    make_root(vault, "s.md", text="Consistent hashing and Amazon Dynamo are discussed.\n",
              title="A Source")
    server.mint("Consistent Hashing", "a-source", "")
    res = server.mint("Amazon Dynamo", "a-source",
                       "Amazon Dynamo relies on [[consistent-hashing]] for partitioning.")
    assert res["status"] == "minted"
    assert not any(m["slug"] == "consistent-hashing" for m in res.get("unlinked_mentions", []))


def test_mint_quote_mismatch_rejects(vault):
    make_root(vault, "s.md", text="DuckDB is an in-process analytical database.\n", title="A Source")
    server.mint("DuckDB", "a-source", "")
    # source=duckdb (derived) so this mint isn't subject to the hard,
    # root-scoped L2 grounding gate — this test is about quote verification.
    res = server.mint("SQLite", "duckdb",
                       'SQLite claims: > "this exact sentence is not in the source" ([[a-source]]).')
    assert res["status"] == "rejected"
    assert res["reason"] == "quote_mismatch"
    assert res["mismatches"][0]["source"] == "a-source"
    assert res["next_action"]["tool"] == "mint"
    assert not (vault / "wiki" / "sqlite.md").exists()
