"""write(): full-page rewrite, typo'd-write rejection with candidates,
source union, and the same link-healing/quote-warning machinery as mint()."""
import wiki_mcp.server as server
from conftest import make_root, write_raw_page


def _seed(vault):
    make_root(vault, "s.md", text="DuckDB is an in-process analytical database.\n", title="A Source")
    server.mint("DuckDB", "a-source", "Intro line.")
    return vault


def test_write_rewrites_prose(vault):
    _seed(vault)
    res = server.write("DuckDB", "", "New, fuller prose about DuckDB.")
    assert res["status"] == "written"
    page = (vault / "wiki" / "duckdb.md").read_text()
    assert "New, fuller prose about DuckDB." in page
    assert "Intro line." not in page  # full rewrite, not append


def test_write_rejects_typo_with_candidates(vault):
    _seed(vault)
    res = server.write("Duckdeeb", "", "some body")
    assert res["status"] == "rejected"
    assert res["reason"] == "no_such_page"
    assert any(c["slug"] == "duckdb" for c in res["candidates"])


def test_write_corrects_normalized_equivalence(vault):
    _seed(vault)
    res = server.write("Duck DB", "", "Rewritten via a spaced/cased name.")
    assert res["status"] == "written"
    assert res["slug"] == "duckdb"
    assert res.get("corrected")


def test_write_unions_source(vault):
    _seed(vault)
    make_root(vault, "s2.md", text="Second source about DuckDB internals.\n", title="Second Source")
    res = server.write("duckdb", "second-source", "Now cites two sources.")
    assert res["status"] == "written"
    page = (vault / "wiki" / "duckdb.md").read_text()
    assert "a-source" in page and "second-source" in page


def test_write_downgrades_unresolved_prose_link(vault):
    """Mirror of mint()'s downgrade contract: an unresolved ordinary prose
    link is written as plain text + echoed, never a whole-call rejection."""
    _seed(vault)
    res = server.write("duckdb", "", "See [[nonexistent-thing]].")
    assert res["status"] == "written"
    assert res["downgraded_links"][0]["link"] == "[[nonexistent-thing]]"
    assert res["downgraded_links"][0]["kept_text"] == "nonexistent-thing"
    page = (vault / "wiki" / "duckdb.md").read_text()
    assert "[[nonexistent-thing]]" not in page
    assert "nonexistent-thing" in page


def test_write_rejects_unresolved_quote_attribution(vault):
    """The provenance carve-out holds at write() too — and nothing is
    written."""
    _seed(vault)
    before = (vault / "wiki" / "duckdb.md").read_text()
    res = server.write("duckdb", "",
                        'Claim: > "DuckDB is an in-process analytical database." ([[no-such-src]]).')
    assert res["status"] == "rejected"
    assert res["reason"] == "unresolved_attribution"
    assert (vault / "wiki" / "duckdb.md").read_text() == before


def test_write_echoes_unlinked_mentions(vault):
    _seed(vault)
    make_root(vault, "s2.md", text="SQLite is the embedded database everyone ships.\n",
              title="Second Source")
    server.mint("SQLite", "second-source", "")
    res = server.write("duckdb", "", "Often compared with SQLite in embedded use cases.")
    assert res["status"] == "written"
    assert any(m["slug"] == "sqlite" for m in res["unlinked_mentions"])


def test_write_quote_mismatch_rejects(vault):
    """A1.3: quote_mismatch is now a HARD reject at write() (was a soft
    warn) — nothing is written; the rejection names each mismatch and
    offers both exits (fix the quote, or unpin it)."""
    _seed(vault)
    before = (vault / "wiki" / "duckdb.md").read_text()
    res = server.write("duckdb", "",
                        'DuckDB claims: > "this exact sentence is not in the source" ([[a-source]]).')
    assert res["status"] == "rejected"
    assert res["reason"] == "quote_mismatch"
    assert res["mismatches"][0]["source"] == "a-source"
    assert res["next_action"]["tool"] == "write"
    # nothing was written
    assert (vault / "wiki" / "duckdb.md").read_text() == before


def test_write_root_self_citation_is_not_a_self_link(vault):
    """A root page's quote-pinned claims legitimately cite ITSELF as the
    named source (`([[this-page]])`) — that must never leak into `## See
    also` as a self-link (regression: _compose_body used to only exclude
    frontmatter sources:, which for a root page is an archive/ path, not its
    own slug, so the self-citation slipped through)."""
    _seed(vault)
    res = server.write("duckdb", "",
                        'DuckDB claims: > "DuckDB is an in-process analytical database." ([[duckdb]]).')
    assert res["status"] == "written"
    page = (vault / "wiki" / "duckdb.md").read_text()
    see_also = page.split("## See also")[-1] if "## See also" in page else ""
    assert "[[duckdb]]" not in see_also


def test_write_quote_verified_no_warning(vault):
    _seed(vault)
    res = server.write("duckdb", "",
                        'DuckDB claims: > "DuckDB is an in-process analytical database." ([[a-source]]).')
    assert res["status"] == "written"
    assert not res.get("quote_warnings")


def test_write_revives_redirect_directly_instead_of_editing_survivor(vault):
    """write()'s own `page=` argument resolution must NOT auto-follow a
    redirect it names directly — auto-following would silently rewrite the
    SURVIVOR's real content instead of reviving the redirect, defeating the
    l1_exists rejection's own documented recovery path ('use write on
    [[survivor]] (or write [[slug]] directly to revive it as its own
    page)')."""
    _seed(vault)
    # 'duckdb-wasm' is a token-prefix qualifier variant of 'duckdb' (A1.2's
    # near-dupe gate) — link [[duckdb]] in the body to use the escape hatch.
    server.mint("DuckDB Wasm", "duckdb", "The wasm build of [[DuckDB]].")
    merge_res = server.merge("duckdb-wasm", "duckdb")
    assert merge_res["status"] == "merged"
    survivor_before = (vault / "wiki" / "duckdb.md").read_text()
    redirect_before = (vault / "wiki" / "duckdb-wasm.md").read_text()
    assert "See [[duckdb]]." in redirect_before

    res = server.write("duckdb-wasm", "duckdb", "DuckDB Wasm revived as its own page.")
    assert res["status"] == "written"
    assert res["slug"] == "duckdb-wasm"

    revived = (vault / "wiki" / "duckdb-wasm.md").read_text()
    assert "DuckDB Wasm revived as its own page." in revived
    assert "See [[duckdb]]." not in revived
    # the survivor must be entirely untouched by this write() call
    survivor_after = (vault / "wiki" / "duckdb.md").read_text()
    assert survivor_after == survivor_before


def test_write_echoes_stripped_managed_sections(vault):
    """If the driver's `body=` still contains a managed section with
    content (e.g. a stale copy-forward of the file's own rendered `## See
    also`), `_prose_only` silently discarding it must be echoed back —
    never a silent drop, matching every other correction this codebase
    makes on mint()/write()."""
    _seed(vault)
    body_with_managed_section = (
        "New prose about DuckDB.\n\n"
        "## See also\n"
        "- [[some-stale-thing]]\n"
    )
    res = server.write("duckdb", "", body_with_managed_section)
    assert res["status"] == "written"
    assert res.get("stripped_managed_sections") is True
    page = (vault / "wiki" / "duckdb.md").read_text()
    # the stale content was actually dropped (not silently kept either) —
    # the echo just means the driver was TOLD it happened.
    assert "some-stale-thing" not in page


def test_write_no_managed_section_in_body_does_not_echo_stripped(vault):
    _seed(vault)
    res = server.write("duckdb", "", "Ordinary new prose, nothing managed here.")
    assert res["status"] == "written"
    assert "stripped_managed_sections" not in res


def test_write_rejects_no_sources(vault):
    """write()'s no_sources rejection: a page that currently has no
    sources: at all (a fixture state the MCP itself would never produce,
    but a hand-edit could) and no source= argument would end up with zero
    sources — reject rather than silently writing an unprovenanced page."""
    write_raw_page(vault, "sourceless",
                   {"title": "Sourceless", "created": "2026-01-01", "updated": "2026-01-01"},
                   body="Some prose.\n")
    res = server.write("sourceless", "", "New prose, still no source.")
    assert res["status"] == "rejected"
    assert res["reason"] == "no_sources"


def test_write_preserves_extra_frontmatter_key(vault):
    """A hand-added frontmatter key beyond the canonical four
    (title/created/updated/sources) — e.g. an Obsidian `aliases:` a user
    added by hand — must survive a full-page rewrite, never be silently
    destroyed. `render_page` re-emits extra meta keys after the canonical
    block; `_build_page` carries them forward via `base_meta`."""
    write_raw_page(vault, "widget",
                   {"title": "Widget", "created": "2026-01-01", "updated": "2026-01-01",
                    "sources": ["archive/x.md"], "aliases": ["gizmo"]},
                   body="Original prose.\n")
    res = server.write("widget", "", "Rewritten prose.")
    assert res["status"] == "written"
    page = (vault / "wiki" / "widget.md").read_text()
    assert "aliases:" in page and "gizmo" in page


# ===========================================================================
# self-citation drop + echo (A1.1)
# ===========================================================================

def test_write_drops_self_citation_and_echoes_correction(vault):
    """A hand-edited page that lists itself in sources: (or a source=
    argument naming the page itself) must have that self-citation silently
    DROPPED (never written) and the drop ECHOED via `corrected` — matching
    every other correction this codebase makes."""
    write_raw_page(vault, "widget",
                   {"title": "Widget", "created": "2026-01-01", "updated": "2026-01-01",
                    "sources": ["widget", "archive/x.md"]}, body="Original prose.\n")
    res = server.write("widget", "", "Rewritten prose.")
    assert res["status"] == "written"
    assert any("self-citation" in c for c in res.get("corrected", []))
    page = (vault / "wiki" / "widget.md").read_text()
    assert "- [[widget]]" not in page
    assert "archive/x.md" in page


def test_write_preexisting_frontmatter_self_citation_with_empty_source_arg_rejects(vault):
    """If a page's ONLY source is itself (a fixture state a hand-edit could
    produce) and `source=` isn't given, dropping the self-citation must
    empty `sources:` entirely — the ordinary no_sources rejection fires,
    naming the self-citation as the cause."""
    write_raw_page(vault, "loner",
                   {"title": "Loner", "created": "2026-01-01", "updated": "2026-01-01",
                    "sources": ["loner"]}, body="Original prose.\n")
    res = server.write("loner", "", "Rewritten prose.")
    assert res["status"] == "rejected"
    assert res["reason"] == "no_sources"
    assert "self-citation" in res["error"]


# ===========================================================================
# self-attributed quote-pin scrub (B4 — the review's 9-root-page pattern)
# ===========================================================================

def test_write_scrubs_self_attributed_quote_and_echoes_correction(vault):
    """A quote-pinned claim attributed to the page's OWN slug
    (`"..." ([[own-slug]])`) is circular provenance — the B4 pattern the
    2026-07-24 review found on 9 root pages. `write()` must SCRUB the
    attribution (never reject): the quote survives as plain quoted prose,
    and the correction is echoed via `corrected`, same doctrine as
    `_drop_self_citation` for `sources:`."""
    make_root(vault, "s.md", text="Widget is a fast and flexible tool for teams.\n",
              title="A Source")
    server.mint("Widget", "a-source", "Intro line.")
    res = server.write(
        "widget", "",
        'Widget positions itself as > "a fast and flexible tool for teams" ([[widget]]).')
    assert res["status"] == "written"
    assert any("self-attributed quote-pin" in c for c in res.get("corrected", []))
    page = (vault / "wiki" / "widget.md").read_text()
    assert '"a fast and flexible tool for teams"' in page
    assert "([[widget]])" not in page


def test_mint_self_attributed_quote_rejects_as_unresolved_not_scrubbed(vault):
    """At MINT time the page being created doesn't exist in the graph YET,
    so a quote attributed to its own about-to-be-minted slug is an
    UNRESOLVED attribution link — the pre-existing `unresolved_attribution`
    hard-reject fires first (nothing is ever written); the scrub guard
    only has a chance to fire on an EXISTING page (write()'s own case,
    above) or a subsequent write() of a freshly-minted one."""
    make_root(vault, "s.md", text="Widget is a fast and flexible tool for teams.\n",
              title="A Source")
    res = server.mint(
        "Widget", "a-source",
        'Widget positions itself as > "a fast and flexible tool for teams" ([[widget]]).')
    assert res["status"] == "rejected"
    assert res["reason"] == "unresolved_attribution"
    assert not (vault / "wiki" / "widget.md").exists()


# ===========================================================================
# frontmatter-in-body guard (the cpp.md artifact)
# ===========================================================================

def test_write_rejects_duplicated_frontmatter_block_in_body(vault):
    """A second YAML-frontmatter-shaped block ('---' line followed by a
    'title:' line) pasted into the body — the exact `cpp.md` artifact the
    2026-07-24 review found — must hard-reject, never silently write."""
    _seed(vault)
    before = (vault / "wiki" / "duckdb.md").read_text()
    body = (
        "Real prose about DuckDB.\n\n"
        "---\ntitle: DuckDB\ncreated: '2026-01-01'\nupdated: '2026-01-01'\n"
        "sources:\n- a-source\n---\n\nDuplicated prose."
    )
    res = server.write("duckdb", "", body)
    assert res["status"] == "rejected"
    assert res["reason"] == "frontmatter_in_body"
    assert (vault / "wiki" / "duckdb.md").read_text() == before


# ===========================================================================
# quote_mismatch guillemet-variant verifies (A0.1 + A1.3 interaction)
# ===========================================================================

def test_write_quote_with_guillemets_verifies_against_ascii_embedded_source(vault):
    """write()-level mirror of the scanner's guillemet-vs-ascii regression:
    an embedded quotation typed with guillemets in the claim must still
    verify (never quote_mismatch-reject) against a source whose OWN
    extraction spells the same embedded quotation with plain ASCII double
    quotes."""
    make_root(vault, "s.md", text="DuckDB's creator said: \"it's fast\" - paraphrased loosely.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", "Intro line.")
    res = server.write("duckdb", "",
                        'Claim: > "DuckDB\'s creator said: «it\'s fast» - paraphrased loosely." '
                        '([[a-source]]).')
    assert res["status"] == "written"
    assert not res.get("quote_warnings")
