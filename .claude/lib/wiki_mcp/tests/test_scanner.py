"""wiki_graph.scan(): pure link-graph checks, exercised directly against
hand-written fixture pages (including states the MCP would never itself
produce, e.g. corrupt frontmatter) as well as against MCP-written pages."""
from pathlib import Path

import wiki_graph as wg
import wiki_mcp.server as server
from conftest import make_root, write_raw_page


def test_scan_dead_link(vault):
    make_root(vault, "s.md", title="A Source")
    write_raw_page(vault, "orphan-writer", {"title": "Orphan Writer", "created": "2026-01-01",
                                             "updated": "2026-01-01", "sources": ["a-source"]},
                   body="See [[nonexistent-target]].\n\n## Sources\n- [[a-source]]\n")
    report = wg.scan(str(vault))
    assert any(d["page"] == "orphan-writer" for d in report["issues"]["dead_links"])


def test_scan_corrupt_frontmatter(vault):
    p = vault / "wiki" / "broken.md"
    p.write_text("---\ntitle: [unterminated\n---\n\nbody\n", encoding="utf-8")
    report = wg.scan(str(vault))
    assert "broken" in report["issues"]["corrupt_frontmatter"]


def test_scan_missing_sources(vault):
    write_raw_page(vault, "no-sources", {"title": "No Sources", "created": "2026-01-01",
                                          "updated": "2026-01-01"}, body="Some prose.\n")
    report = wg.scan(str(vault))
    assert "no-sources" in report["issues"]["missing_sources"]


def test_scan_broken_provenance_cycle(vault):
    # Two pages citing each other, never reaching an archive/ root.
    write_raw_page(vault, "a", {"title": "A", "created": "2026-01-01", "updated": "2026-01-01",
                                 "sources": ["b"]}, body="cites [[b]]\n")
    write_raw_page(vault, "b", {"title": "B", "created": "2026-01-01", "updated": "2026-01-01",
                                 "sources": ["a"]}, body="cites [[a]]\n")
    report = wg.scan(str(vault))
    assert "a" in report["issues"]["broken_provenance"]
    assert "b" in report["issues"]["broken_provenance"]


def test_scan_oversized(vault):
    big_body = "word " * 3000
    write_raw_page(vault, "huge", {"title": "Huge", "created": "2026-01-01", "updated": "2026-01-01",
                                    "sources": ["archive/x.md"]}, body=big_body)
    report = wg.scan(str(vault))
    hit = next(d for d in report["issues"]["oversized"] if d["page"] == "huge")
    assert hit["severity"] == "hard"


def test_scan_redirect_dead_and_chain(vault):
    write_raw_page(vault, "dead-redirect", {"title": "Dead Redirect", "created": "2026-01-01",
                                             "updated": "2026-01-01", "sources": ["nowhere"]},
                   body="See [[nowhere]].\n")
    write_raw_page(vault, "r1", {"title": "R1", "created": "2026-01-01", "updated": "2026-01-01",
                                  "sources": ["r2"]}, body="See [[r2]].\n")
    write_raw_page(vault, "r2", {"title": "R2", "created": "2026-01-01", "updated": "2026-01-01",
                                  "sources": ["r1"]}, body="See [[r1]].\n")
    report = wg.scan(str(vault))
    assert any(d["page"] == "dead-redirect" for d in report["issues"]["redirect_dead"])
    assert any(d["page"] == "r1" for d in report["issues"]["redirect_chains"])


def test_scan_source_chain_terminates_in_archive(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "prose")
    report = wg.scan(str(vault))
    assert "duckdb" not in report["issues"]["broken_provenance"]
    assert "a-source" not in report["issues"]["broken_provenance"]


def test_scan_scope_subgraph(vault):
    make_root(vault, "s1.md", text="This source discusses Concept One in depth.\n", title="Source One")
    make_root(vault, "s2.md", title="Source Two")
    server.mint("Concept One", "source-one", "")
    report = wg.scan(str(vault), scope="source-one")
    assert "concept-one" in report["scope"]["pages"]
    assert "source-two" not in report["scope"]["pages"]


def test_title_grounded_rejects_cross_word_straddle_match():
    """The core anti-fabrication mechanism (L2 hard reject for root-sourced
    titles): a token must never spuriously 'ground' by straddling two
    unrelated adjacent words when the corpus is folded for containment
    checking. Regression: naive `fold("\\n".join(texts))` strips ALL
    separators including spaces, so "I brew tea my way" collapses to
    "ibrewteamyway", which contains "team" as a raw substring even though
    no such word occurs anywhere in the text."""
    texts = ["I brew tea my way every morning.\n"]
    assert wg.title_grounded("Team", texts) is False
    # sanity: an actual whole-word occurrence must still ground.
    assert wg.title_grounded("Tea", texts) is True


def test_title_grounded_hyphen_still_grounds_against_no_separator_spelling():
    """The equivalence this fix must NOT break: a title's hyphen grounds
    against a source spelling the same name with NO separator at all."""
    assert wg.title_grounded("Duck-DB", ["DuckDB is an in-process database.\n"]) is True


def test_scan_quote_mismatch_and_unverifiable(vault):
    make_root(vault, "s.md", text="DuckDB is an in-process analytical database.\n", title="A Source")
    write_raw_page(vault, "claims", {"title": "Claims", "created": "2026-01-01", "updated": "2026-01-01",
                                      "sources": ["a-source"]},
                   body='DuckDB claims: > "this exact sentence is not in the source" ([[a-source]]).\n\n'
                        'Also: > "some other claim entirely" ([[nowhere-source]]).\n')
    report = wg.scan(str(vault))
    assert any(d["page"] == "claims" and d["source"] == "a-source"
               for d in report["issues"]["quote_mismatches"])
    assert any(d["page"] == "claims" and d["source"] == "nowhere-source"
               for d in report["issues"]["unverifiable_quotes"])


# ===========================================================================
# bare blockquote quotes (no ([[source]]) attribution) — the gate closed by
# extending quote_claim_issues/iter_bare_quote_claims to a shape
# iter_quote_claims never parsed at all (the real escape: wiki/go.md's
# mutated bare quote verified clean with zero errors before this).
# ===========================================================================

def test_scan_bare_quote_mismatch(vault):
    """A bare `> "..."` quote (no ([[source]]) attribution) mutated by one
    word must be caught, verified against its page's OWN sources: — this
    shape was previously invisible to iter_quote_claims entirely."""
    make_root(vault, "s.md", text="The team said we mostly use macOS for development.\n",
              title="A Source")
    write_raw_page(vault, "claims", {"title": "Claims", "created": "2026-01-01", "updated": "2026-01-01",
                                      "sources": ["a-source"]},
                   body='Some prose.\n\n> "we mostly use Linux for development"\n\nMore prose.\n')
    report = wg.scan(str(vault))
    hit = next(d for d in report["issues"]["quote_mismatches"] if d["page"] == "claims")
    assert hit["unattributed"] is True


def test_scan_bare_quote_verbatim_not_flagged(vault):
    """A verbatim (unmutated) bare blockquote quote must NOT be flagged —
    the closed gate must not turn the ordinary "just quote it, unattributed"
    shape into a false-positive machine."""
    make_root(vault, "s.md", text="The team said we mostly use macOS for development.\n",
              title="A Source")
    write_raw_page(vault, "claims", {"title": "Claims", "created": "2026-01-01", "updated": "2026-01-01",
                                      "sources": ["a-source"]},
                   body='Some prose.\n\n> "we mostly use macOS for development"\n\nMore prose.\n')
    report = wg.scan(str(vault))
    assert not any(d["page"] == "claims" for d in report["issues"]["quote_mismatches"])
    assert not any(d["page"] == "claims" for d in report["issues"]["unverifiable_quotes"])


def test_scan_attributed_quote_on_blockquote_line_still_verifies_once(vault):
    """An attributed claim (`"..." ([[source]])`) that happens to sit on a
    `>` blockquote line keeps verifying exactly as before the bare-quote
    gate was added, and is reported AT MOST ONCE — never twice, once as
    attributed and once again as bare, for the same quote occurrence."""
    make_root(vault, "s.md", text="DuckDB is an in-process analytical database.\n", title="A Source")
    write_raw_page(vault, "claims", {"title": "Claims", "created": "2026-01-01", "updated": "2026-01-01",
                                      "sources": ["a-source"]},
                   body='> "this exact sentence is not in the source" ([[a-source]])\n')
    report = wg.scan(str(vault))
    mismatches = [d for d in report["issues"]["quote_mismatches"] if d["page"] == "claims"]
    assert len(mismatches) == 1
    assert mismatches[0]["source"] == "a-source"
    assert "unattributed" not in mismatches[0]


def test_scan_ungrounded_title(vault):
    make_root(vault, "s.md", text="DuckDB is an in-process analytical database.\n", title="A Source")
    write_raw_page(vault, "totally-invented-thing",
                   {"title": "Totally Invented Thing", "created": "2026-01-01", "updated": "2026-01-01",
                    "sources": ["a-source"]}, body="Some prose.\n")
    report = wg.scan(str(vault))
    hit = next(d for d in report["issues"]["ungrounded_titles"] if d["page"] == "totally-invented-thing")
    assert hit["direct_source_is_root"] is True


def test_scan_dense_nodes_without_listing(vault):
    # M1 (edge typing): each client's OWN source must NOT be duckdb — an
    # own-source link is provenance, not conceptual (see wg.compute_
    # conceptual_inbound), so it would no longer count toward density.
    # Sourced from a-source instead so the [[duckdb]] link is genuinely
    # conceptual.
    make_root(vault, "s.md",
              text="Source text mentioning DuckDB, used by many client integrations. It "
                   "goes on long enough about the analytical engine to ground claims.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", "")
    for i in range(wg.DENSE_INBOUND_THRESHOLD):
        server.mint(f"Client {i}", "a-source", "Uses [[duckdb]].")
    report = wg.scan(str(vault))
    assert "duckdb" in report["issues"]["dense_nodes_without_listing"]


def test_scan_malformed_title(vault):
    write_raw_page(vault, "bad-title", {"title": "x" * 100, "created": "2026-01-01",
                                         "updated": "2026-01-01", "sources": ["archive/x.md"]},
                   body="prose\n")
    report = wg.scan(str(vault))
    assert "bad-title" in report["issues"]["malformed_titles"]


def test_scan_missing_dates(vault):
    write_raw_page(vault, "no-dates", {"title": "No Dates", "sources": ["archive/x.md"]}, body="prose\n")
    report = wg.scan(str(vault))
    hit = next(d for d in report["issues"]["missing_dates"] if d["page"] == "no-dates")
    assert set(hit["missing"]) == {"created", "updated"}


def test_scan_non_canonical_filename_flagged_not_crashed(vault):
    """Regression: a hand-created page whose FILENAME doesn't match its
    slug (pages were keyed by slugify(filename) but paths were rebuilt
    from the slug elsewhere) used to crash housekeep()/write() with an
    unhandled FileNotFoundError. The scanner must instead surface it as a
    `non_canonical_filename` issue, and the page must still be a normal,
    loadable member of the graph (never silently shadowed/invisible)."""
    make_root(vault, "s.md", title="A Source")
    write_raw_page(vault, "duck-db", {"title": "Duck DB", "created": "2026-01-01",
                                       "updated": "2026-01-01", "sources": ["a-source"]},
                   body="Hand-made page.\n")
    # write_raw_page always writes to <slug>.md; rename it to a non-canonical
    # filename on disk to reproduce the hand-created-file scenario exactly.
    (vault / "wiki" / "duck-db.md").rename(vault / "wiki" / "Duck DB.md")
    report = wg.scan(str(vault))
    assert {"page": "duck-db", "rel_path": "Duck DB.md"} in report["issues"]["non_canonical_filename"]
    pages, _archive_files, _listing_issues = wg.build_graph(str(vault))
    assert "duck-db" in pages
    assert pages["duck-db"].rel_path == "Duck DB.md"

    # housekeep() (via the MCP server) must not crash, and must write back
    # to the ACTUAL filename, never a slug-reconstructed duplicate.
    server.housekeep()
    assert not (vault / "wiki" / "duck-db.md").exists()
    assert (vault / "wiki" / "Duck DB.md").exists()


def test_scan_slug_collision_keeps_first_flags_both(vault):
    """Two files that slugify to the same identity must never silently
    shadow one another — the scanner keeps the first (sorted order) and
    flags every colliding filename."""
    write_raw_page(vault, "duck-db", {"title": "Duck DB", "created": "2026-01-01",
                                       "updated": "2026-01-01", "sources": ["archive/x.md"]},
                   body="First.\n")
    (vault / "wiki" / "Duck DB.md").write_text(
        "---\ntitle: Duck DB\ncreated: '2026-01-01'\nupdated: '2026-01-01'\n"
        "sources:\n- archive/x.md\n---\n\nSecond (hand-named collision).\n", encoding="utf-8")
    report = wg.scan(str(vault))
    hit = next(d for d in report["issues"]["slug_collision"] if d["slug"] == "duck-db")
    assert set(hit["files"]) == {"duck-db.md", "Duck DB.md"}
    pages, _archive_files, _listing_issues = wg.build_graph(str(vault))
    # "Duck DB.md" sorts before "duck-db.md" (uppercase < lowercase in
    # byte/codepoint order) so it's the one kept — the FIRST file loaded in
    # sorted order, never silently shadowed by the second.
    assert pages["duck-db"].prose.strip() == "Second (hand-named collision)."


def test_scan_unrooted_archive_files(vault):
    """A file sitting in archive/ with no page citing it in `sources:` (the
    ingest() plan-then-apply safety net: even if a mutation sequence were
    somehow interrupted after the move but before the page write, this
    check would catch the orphaned archive file) must be flagged."""
    make_root(vault, "s.md", title="A Source")
    report = wg.scan(str(vault))
    assert report["issues"]["unrooted_archive_files"] == []
    (vault / "archive" / "orphan.md").write_text("nobody cites this\n", encoding="utf-8")
    report2 = wg.scan(str(vault))
    assert "orphan.md" in report2["issues"]["unrooted_archive_files"]


def test_scan_pure_out_linker_stays_orphan_and_never_dense(vault):
    """Regression: managed sections (## Sources / ## See also / ##
    Referenced by) used to be included when computing graph edges, so a
    page that only links OUT (never receives an inbound prose link) got
    credited with phantom inbound edges via its own '## Sources' entry —
    defeating orphan detection — and a page linking out to >= threshold
    pages became a false 'dense node' by counting its own outbound links.
    A page with zero real inbound links must stay an orphan and never
    qualify as dense, no matter how many pages IT links to."""
    targets = [f"target-{i}" for i in range(wg.DENSE_INBOUND_THRESHOLD + 2)]
    for t in targets:
        write_raw_page(vault, t, {"title": t, "created": "2026-01-01", "updated": "2026-01-01",
                                   "sources": ["archive/x.md"]}, body="content\n")
    links = " ".join(f"[[{t}]]" for t in targets)
    # sourced from target-0 (a page, not archive/) so this page is NOT a
    # root itself — it must be a plain orphan, not an abandoned_ingest.
    write_raw_page(vault, "pure-out-linker",
                   {"title": "Pure Out Linker", "created": "2026-01-01", "updated": "2026-01-01",
                    "sources": ["target-0"]}, body=f"Mentions {links}.\n")
    report = wg.scan(str(vault))
    assert "pure-out-linker" in report["issues"]["orphans"]
    pages, _archive_files, _listing_issues = wg.build_graph(str(vault))
    inbound = wg.compute_inbound(pages)
    assert len(inbound.get("pure-out-linker", ())) < wg.DENSE_INBOUND_THRESHOLD
    # cross-check against the actual dense-node computation the scanner
    # itself does, not just a hand re-derivation of the threshold:
    assert "pure-out-linker" not in [
        s for s, p in wg.content_pages(pages).items()
        if len(inbound.get(s, ())) >= wg.DENSE_INBOUND_THRESHOLD
    ]


def test_scan_merged_pair_not_reflagged_as_near_dupe(vault):
    """Regression: near_dupes used to iterate ALL pages including
    redirects — every merge loser's redirect is name-similar to its
    survivor BY CONSTRUCTION, so an already-resolved merge kept reappearing
    in the judgment queue forever. content_pages() excludes redirects from
    near-dupe detection by default."""
    write_raw_page(vault, "foo-bar", {"title": "Foo Bar", "created": "2026-01-01",
                                       "updated": "2026-01-01", "sources": ["archive/x.md"]},
                   body="content\n")
    write_raw_page(vault, "foo-barz", {"title": "Foo Barz", "created": "2026-01-01",
                                        "updated": "2026-01-01", "sources": ["archive/x.md"]},
                   body="content\n")
    report_before = wg.scan(str(vault))
    assert any(d["a"] == "foo-bar" and d["b"] == "foo-barz" for d in report_before["issues"]["near_dupes"])
    server.merge("foo-barz", "foo-bar")
    report_after = wg.scan(str(vault))
    assert not any(d["a"] == "foo-bar" and d["b"] == "foo-barz" for d in report_after["issues"]["near_dupes"])


def test_housekeep_stale_referenced_by_removed_when_density_drops(vault):
    """`## Referenced by` is pure render output, recomputed on every write —
    never round-tripped. Once a page's real inbound count drops back below
    the dense threshold, the NEXT time it's re-rendered the section must
    disappear on its own (no separate 'un-densify' step needed)."""
    # M1 (edge typing): each client's OWN source must NOT be hub — an
    # own-source link is provenance, not conceptual (see wg.compute_
    # conceptual_inbound), so it would no longer count toward density.
    # Sourced from a-source instead so the [[hub]] link is genuinely
    # conceptual.
    make_root(vault, "s.md",
              text="Source text mentioning DuckDB, used by many client integrations. It "
                   "goes on long enough about the analytical engine to ground claims.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", "")
    server.mint("Hub", "duckdb", "")  # derived source -> soft L2 gate only
    clients = []
    for i in range(wg.DENSE_INBOUND_THRESHOLD):
        r = server.mint(f"Client {i}", "a-source", f"Uses [[hub]].")
        clients.append(r["slug"])
    server.housekeep()
    hub_page = (vault / "wiki" / "hub.md").read_text()
    assert "## Referenced by" in hub_page

    # Drop every client's inbound link to hub — hub is no longer dense.
    for slug in clients:
        server.write(slug, "", "No longer mentions the hub.")
    server.housekeep()
    hub_page_after = (vault / "wiki" / "hub.md").read_text()
    assert "## Referenced by" not in hub_page_after


def test_parse_page_strips_bom_without_corrupting_frontmatter(vault):
    """A BOM-prefixed file (common from some editors/OS exports) must parse
    exactly like the same file without a BOM — stripped inside
    parse_frontmatter/parse_page itself, the ONE parser, so the scanner and
    the writer can never disagree on what 'starts' a file."""
    text = ("﻿---\ntitle: X\ncreated: '2026-01-01'\nupdated: '2026-01-01'\n"
            "sources: [a]\n---\n\nHello.\n")
    p = wg.parse_page(text, slug="x", rel_path="x.md")
    assert p.corrupt is False
    assert p.prose.strip() == "Hello."
    assert p.title == "X"


def test_normalize_quote_folds_curly_quotes_and_dashes():
    """A quote retyped with Unicode curly quotes/dashes (common when a
    model or an editor auto-"smart-quotes" text) must still verify verbatim
    against a source extraction that spells the same text with plain ASCII
    punctuation — normalize_quote folds both to the same canonical form."""
    curly = "It’s a “test” — right?"
    ascii_ = "It's a \"test\" - right?"
    assert wg.normalize_quote(curly) == wg.normalize_quote(ascii_)


def test_quote_mismatch_not_raised_for_curly_vs_ascii_punctuation(vault):
    """End-to-end: a quote-pinned claim using curly punctuation must verify
    against a source extraction using plain ASCII punctuation (and vice
    versa) — not spuriously flagged as a quote_mismatch."""
    make_root(vault, "s.md", text="DuckDB's creator said: \"it's fast\" - paraphrased loosely.\n",
              title="A Source")
    write_raw_page(vault, "claims", {"title": "Claims", "created": "2026-01-01", "updated": "2026-01-01",
                                      "sources": ["a-source"]},
                   body='Claim: > "DuckDB’s creator said: “it’s fast” — paraphrased loosely." ([[a-source]]).\n')
    report = wg.scan(str(vault))
    assert not any(d["page"] == "claims" for d in report["issues"]["quote_mismatches"])


# ===========================================================================
# normalize_quote — guillemets / ellipsis / hyphen variants (A0.1)
# ===========================================================================

def test_normalize_quote_folds_guillemets_and_single_guillemets():
    double = "«a real quote»"
    single = "‹a real quote›"
    ascii_ = '"a real quote"'
    assert wg.normalize_quote(double) == wg.normalize_quote(ascii_)
    assert wg.normalize_quote(single) == wg.normalize_quote(ascii_.replace('"', "'"))


def test_normalize_quote_folds_ellipsis_and_hyphen_variants():
    ellipsis_form = "wait for it…done"
    ascii_form = "wait for it...done"
    assert wg.normalize_quote(ellipsis_form) == wg.normalize_quote(ascii_form)
    # U+2010 hyphen, U+2011 non-breaking hyphen, U+2015 horizontal bar
    for hyphenish in ("well‐known", "well‑known", "well―known"):
        assert wg.normalize_quote(hyphenish) == wg.normalize_quote("well-known")


def test_quote_mismatch_not_raised_for_guillemet_vs_ascii_embedded_quote(vault):
    """End-to-end mirror of the curly-quote regression test, for guillemets:
    a claim's EMBEDDED quotation typed with guillemets (« ») must still
    verify against a source extraction that spells the same embedded
    quotation with plain ASCII double quotes (and vice versa) — the
    false-positive class A0.1 fixes. Guillemets aren't the literal ASCII
    `"` the claim-parsing regex delimits on, so they legally nest inside
    the claim's own outer `"..."` wrapper, same as curly quotes do."""
    make_root(vault, "s.md", text="DuckDB's creator said: \"it's fast\" - paraphrased loosely.\n",
              title="A Source")
    write_raw_page(vault, "claims", {"title": "Claims", "created": "2026-01-01", "updated": "2026-01-01",
                                      "sources": ["a-source"]},
                   body='Claim: > "DuckDB\'s creator said: «it\'s fast» - paraphrased loosely." '
                        '([[a-source]]).\n')
    report = wg.scan(str(vault))
    assert not any(d["page"] == "claims" for d in report["issues"]["quote_mismatches"])


# ===========================================================================
# token_prefix_pair primitive + scan() near_dupes integration (A0.2)
# ===========================================================================

def test_token_prefix_pair_catches_qualifier_variant_both_directions():
    assert wg.token_prefix_pair("dbosify", "dbosify-postgres-considered-harmful") is True
    assert wg.token_prefix_pair("dbosify-postgres-considered-harmful", "dbosify") is True


def test_token_prefix_pair_rejects_difflib_false_pair_and_equal_slugs():
    # dqlite / sqlite: difflib-similar by edit distance, but NOT a
    # token-prefix pair (neither's token list is a prefix of the other's).
    assert wg.token_prefix_pair("dqlite", "sqlite") is False
    assert wg.token_prefix_pair("duckdb", "duckdb") is False
    # different token count but not a PREFIX (order-insensitive containment
    # would false-positive here; strict prefix must not).
    assert wg.token_prefix_pair("postgres-considered-harmful", "dbosify-postgres") is False


def test_scan_near_dupes_token_prefix_pass_catches_pair_difflib_misses(vault):
    """A short slug vs. a long qualifier-variant scores below difflib's
    NEAR_DUP_CUTOFF once the length disparity is large enough — the
    dedicated token_prefix second pass in scan() must still catch it."""
    write_raw_page(vault, "dbosify",
                   {"title": "Dbosify", "created": "2026-01-01", "updated": "2026-01-01",
                    "sources": ["archive/x.md"]}, body="content\n")
    write_raw_page(vault, "dbosify-postgres-considered-harmful",
                   {"title": "Dbosify Postgres Considered Harmful", "created": "2026-01-01",
                    "updated": "2026-01-01", "sources": ["archive/x.md"]}, body="content\n")
    report = wg.scan(str(vault))
    hit = next((d for d in report["issues"]["near_dupes"]
                if {d["a"], d["b"]} == {"dbosify", "dbosify-postgres-considered-harmful"}), None)
    assert hit is not None
    assert hit["token_prefix"] is True


# ===========================================================================
# ungrounded_titles excludes root pages (A0.3)
# ===========================================================================

def test_ungrounded_titles_excludes_root_pages(vault):
    """A root page's title is filename-derived by design — it must never be
    flagged as ungrounded just because it doesn't verbatim-occur in its own
    extracted text."""
    res = make_root(vault, "s.md", text="Nothing about the title here.\n",
                     title="A Title Nowhere In The Text")
    assert res["status"] == "archived"
    report = wg.scan(str(vault))
    assert not any(d["page"] == res["slug"] for d in report["issues"]["ungrounded_titles"])


# ===========================================================================
# archive_state — registry/extraction drift (A0.4)
# ===========================================================================

def test_archive_state_registry_broken_symlink(vault):
    (vault / "archive" / ".sha256").mkdir(parents=True)
    (vault / "archive" / ".sha256" / "deadbeef").symlink_to(Path("..") / "missing.md")
    issues = wg.archive_state_issues(str(vault))
    assert any(it["detail"] == "registry_broken_symlink" for it in issues)


def test_archive_state_stale_pointer_plain_file(vault):
    (vault / "archive" / ".sha256").mkdir(parents=True)
    (vault / "archive" / ".sha256" / "deadbeef").write_text("missing.md", encoding="utf-8")
    issues = wg.archive_state_issues(str(vault))
    assert any(it["detail"] == "registry_stale_pointer" for it in issues)


def test_archive_state_sha256_gitkeep_not_a_pointer(vault):
    # The `.gitkeep` placeholder that keeps the otherwise-empty `.sha256/`
    # directory tracked in git is a bookkeeping dotfile, NOT a hash pointer —
    # the registry scan must skip it, not flag it as registry drift.
    (vault / "archive" / ".sha256").mkdir(parents=True)
    (vault / "archive" / ".sha256" / ".gitkeep").write_text("", encoding="utf-8")
    issues = wg.archive_state_issues(str(vault))
    assert not any(it.get("hash") == ".gitkeep" for it in issues)
    assert not any(it["detail"] == "registry_stale_pointer" for it in issues)


def test_archive_state_extraction_without_original(vault):
    (vault / "archive" / ".extracted").mkdir(parents=True)
    (vault / "archive" / ".extracted" / "ghost.md.md").write_text("some extraction\n", encoding="utf-8")
    issues = wg.archive_state_issues(str(vault))
    assert any(it["detail"] == "extraction_without_original" and it["extraction"] == "ghost.md.md"
               for it in issues)


def test_archive_state_missing_and_empty_extraction(vault):
    (vault / "archive" / "present.md").write_text("content\n", encoding="utf-8")
    issues = wg.archive_state_issues(str(vault))
    assert any(it["detail"] == "missing_extraction" and it["archive_file"] == "present.md"
               for it in issues)

    (vault / "archive" / ".extracted").mkdir(parents=True)
    (vault / "archive" / ".extracted" / "present.md.md").write_text("   \n", encoding="utf-8")
    issues2 = wg.archive_state_issues(str(vault))
    assert any(it["detail"] == "empty_extraction" and it["extraction"] == "present.md.md"
               for it in issues2)
    assert not any(it["detail"] == "missing_extraction" for it in issues2)


# ===========================================================================
# self_cited_sources / duplicate_roots (A0.5 / A0.6)
# ===========================================================================

def test_scan_self_cited_sources(vault):
    write_raw_page(vault, "self-citer",
                   {"title": "Self Citer", "created": "2026-01-01", "updated": "2026-01-01",
                    "sources": ["self-citer", "archive/x.md"]}, body="content\n")
    report = wg.scan(str(vault))
    assert "self-citer" in report["issues"]["self_cited_sources"]


def test_scan_duplicate_roots(vault):
    write_raw_page(vault, "root-a",
                   {"title": "Root A", "created": "2026-01-01", "updated": "2026-01-01",
                    "sources": ["archive/shared.md"]}, body="content\n")
    write_raw_page(vault, "root-b",
                   {"title": "Root B", "created": "2026-01-01", "updated": "2026-01-01",
                    "sources": ["archive/shared.md"]}, body="content\n")
    report = wg.scan(str(vault))
    hit = next(d for d in report["issues"]["duplicate_roots"] if d["archive"] == "archive/shared.md")
    assert set(hit["pages"]) == {"root-a", "root-b"}


# ===========================================================================
# transliteration (slugify / fold)
# ===========================================================================

def test_slugify_transliterates_cyrillic():
    assert wg.slugify("Щепка") == "shchepka"
    assert wg.slugify("ґрунт") == "grunt"       # Ukrainian Ge-with-upturn
    assert wg.slugify("Йогурт") == "iogurt"     # Й -> letter 'I', not punctuation
    assert wg.slugify("мать") == "mat"          # Ь (soft sign) drops, not '-'


def test_fold_transliterates_cyrillic_same_as_slugify():
    assert wg.fold("Щепка") == wg.fold("shchepka")
    assert wg.fold("ґрунт") == wg.fold("grunt")


def test_slugify_all_non_transliterated_script_is_empty():
    """A title in a script this module has no transliteration table for
    (CJK here) must slugify to '' — never a hash or other silent fallback
    identity (see slugify()'s docstring) — so callers (ingest()/mint()) can
    hard-reject it explicitly."""
    assert wg.slugify("日本語") == ""
    assert wg.slugify("😀😀😀") == ""


# ===========================================================================
# abandoned_ingests: sources-chain citation (B6)
# ===========================================================================

def test_abandoned_ingests_cited_only_via_sources_chain_not_flagged(vault):
    """A concept page that cites its root ONLY via `sources:` (never a prose
    [[link]] — the managed `## Sources` section is stripped and never
    becomes a prose link) must count as having 'worked' the root."""
    make_root(vault, "s.md", text="Source text mentioning the Concept explicitly.\n", title="A Source")
    res = server.mint("Concept", "a-source", "Some prose with no link back to the root.")
    assert res["status"] == "minted"
    report = wg.scan(str(vault))
    assert "a-source" not in report["issues"]["abandoned_ingests"]


def test_abandoned_ingests_citation_through_redirect_hop_counts(vault):
    """A page whose `sources:` names a slug that is now a REDIRECT to the
    root (the exact shape `merge()` produces: a loser's `sources:` becomes
    `[survivor_slug]`) must still count the root as cited — the
    reachability walk resolves each hop through `resolve_redirect`."""
    make_root(vault, "s.md", title="A Source")
    write_raw_page(vault, "old-name", {"title": "Old Name", "created": "2026-01-01",
                                        "updated": "2026-01-01", "sources": ["a-source"]},
                   body="See [[a-source]].\n")
    write_raw_page(vault, "concept", {"title": "Concept", "created": "2026-01-01",
                                       "updated": "2026-01-01", "sources": ["old-name"]},
                   body="Some prose citing the redirect stub, not the root directly.\n")
    report = wg.scan(str(vault))
    assert "a-source" not in report["issues"]["abandoned_ingests"]


def test_abandoned_ingests_bare_root_still_flags(vault):
    make_root(vault, "s.md", title="A Source")
    report = wg.scan(str(vault))
    assert "a-source" in report["issues"]["abandoned_ingests"]


def test_abandoned_ingests_root_with_own_quote_pinned_claims_exempt(vault):
    """A single-concept source where the root page IS the concept (its own
    body carries quote-pinned claims) must not be flagged 'abandoned' just
    because no SEPARATE concept page cites it back. Uses a genuine BARE
    blockquote line (no attribution) — the convention for a root's own
    claims (verified against its OWN `sources:` — see `_quote_check`'s
    `own_sources`); a SELF-attributed quote-pin (`([[a-source]])` naming
    itself) is the circular B4 pattern `write()` now mechanically scrubs
    (see `scrub_self_attributed_quotes`), so it's no longer a fixture this
    exemption can rely on."""
    make_root(vault, "s.md", text="DuckDB is an in-process analytical database.\n", title="A Source")
    server.write("a-source", "",
                  'DuckDB claims:\n\n> "DuckDB is an in-process analytical database."')
    report = wg.scan(str(vault))
    assert "a-source" not in report["issues"]["abandoned_ingests"]


def test_scope_clean_false_for_bare_uncited_root(vault):
    make_root(vault, "s.md", title="A Source")
    report = wg.scan(str(vault), scope="a-source")
    assert report["scope"]["clean"] is False
    assert "a-source" in report["scope"]["issues"]["abandoned_ingests"]


# ===========================================================================
# degenerate quotes (B8)
# ===========================================================================

def test_degenerate_quote_title_echo_flagged(vault):
    make_root(vault, "s.md", text="DuckDB is an in-process analytical database.\n", title="A Source")
    server.mint("DuckDB", "a-source", 'Intro. > "DuckDB" ([[a-source]]).')
    report = wg.scan(str(vault))
    hit = next(d for d in report["issues"]["degenerate_quotes"] if d["page"] == "duckdb")
    assert hit["reason"] == "title_echo"


def test_degenerate_quote_timestamp_flagged(vault):
    make_root(vault, "s.md", text="54:52 - Drone Racing discussion begins here.\n", title="A Talk")
    server.mint("Drone Racing", "a-talk", 'Intro. > "54:52 - Drone Racing" ([[a-talk]]).')
    report = wg.scan(str(vault))
    hit = next(d for d in report["issues"]["degenerate_quotes"] if d["page"] == "drone-racing")
    assert hit["reason"] == "timestamp"


def test_degenerate_quote_short_flagged(vault):
    make_root(vault, "s.md", text="DuckDB is fast, yes.\n", title="A Source")
    server.mint("DuckDB", "a-source", 'Intro. > "fast, yes" ([[a-source]]).')
    report = wg.scan(str(vault))
    hit = next(d for d in report["issues"]["degenerate_quotes"] if d["page"] == "duckdb")
    assert hit["reason"] == "short"


def test_degenerate_quote_real_claim_not_flagged(vault):
    make_root(vault, "s.md", text="DuckDB is an in-process analytical database engine.\n",
              title="A Source")
    server.mint("DuckDB", "a-source",
                'Intro. > "DuckDB is an in-process analytical database engine" ([[a-source]]).')
    report = wg.scan(str(vault))
    assert not any(d["page"] == "duckdb" for d in report["issues"]["degenerate_quotes"])


def test_scope_clean_only_title_echo_degenerate_quote_gates(vault):
    """Only the title_echo reason blocks scope.clean; timestamp/short stay
    judgment-queue-only so a talk/video ingest's legitimately short or
    timestamped source material doesn't hard-fail the per-ingest gate.

    M1 (edge typing): duckdb needs at least one CONCEPTUAL out-link (here,
    an ordinary link to [[sqlite]]) so this test isolates the degenerate_
    quotes/title_echo gate alone — without one, duckdb's only link would be
    a quote-pin attribution to its own source (a-source), which is
    provenance, not conceptual (see wg.compute_conceptual_inbound), making
    duckdb linkless and tripping a SEPARATE gate this test doesn't mean to
    exercise. sqlite is sourced from an UNRELATED second root (never citing
    a-source) so it falls outside the "a-source" scope entirely — sourcing
    it from a-source too would make IT linkless (its own only link would
    also be a same-source-citation) and pollute this scope's own clean
    gate with an unrelated page's issue."""
    make_root(vault, "s.md", text="DuckDB is fast, yes, unlike SQLite.\n", title="A Source")
    make_root(vault, "other.md", text="SQLite is a lightweight embedded database.\n",
              title="Other Source")
    server.mint("SQLite", "other-source", "")
    server.mint("DuckDB", "a-source",
                'Intro. > "fast, yes" ([[a-source]]). Compare with [[sqlite]].')
    # give the root a citing concept so abandoned_ingests doesn't also gate it
    report = wg.scan(str(vault), scope="a-source")
    assert any(d["reason"] == "short" for d in report["scope"]["issues"]["degenerate_quotes"])
    assert report["scope"]["clean"] is True

    server.write("duckdb", "", 'Intro. > "DuckDB" ([[a-source]]). Compare with [[sqlite]].')
    report2 = wg.scan(str(vault), scope="a-source")
    assert any(d["reason"] == "title_echo" for d in report2["scope"]["issues"]["degenerate_quotes"])
    assert report2["scope"]["clean"] is False


# ===========================================================================
# inline_unattributed_quotes / self_links_in_prose (ADVISORY — C2/C3)
# ===========================================================================

def test_inline_unattributed_quote_flagged(vault):
    """A long (>=8 word) inline '"..."' run with no ([[source]]) attribution
    and not on its own blockquote line — the exact shape that let
    `linear.md`'s fabricated marketing quotes through undetected (C2) —
    must surface as an ADVISORY finding."""
    write_raw_page(
        vault, "widget",
        {"title": "Widget", "created": "2026-01-01", "updated": "2026-01-01",
         "sources": ["archive/x.md"]},
        body='Widget is a [[software]]. It positions itself as > "a fast and flexible tool '
             'for teams of every size" on its landing page.\n')
    report = wg.scan(str(vault))
    hits = [d for d in report["issues"]["inline_unattributed_quotes"] if d["page"] == "widget"]
    assert len(hits) == 1
    assert "fast and flexible tool" in hits[0]["quote"]


def test_inline_unattributed_quote_short_run_not_flagged(vault):
    """A short quoted term (<8 words) is scare-quotes/terminology, not a
    claim — never flagged, per CONVENTIONS' inline-quote carve-out."""
    write_raw_page(
        vault, "widget",
        {"title": "Widget", "created": "2026-01-01", "updated": "2026-01-01",
         "sources": ["archive/x.md"]},
        body='Widget calls itself "the fast one" in its own docs.\n')
    report = wg.scan(str(vault))
    assert not any(d["page"] == "widget" for d in report["issues"]["inline_unattributed_quotes"])


def test_inline_unattributed_quote_attributed_form_not_flagged(vault):
    """A properly attributed inline quote (`"..." ([[source]])`) is a real,
    verified quote-pin — never advisory-flagged just for not being on its
    own blockquote line (that's a style preference CONVENTIONS documents,
    not this check's job)."""
    make_root(vault, "s.md", text="Widget is a fast and flexible tool for teams of every size.\n",
              title="A Source")
    server.mint("Widget", "a-source",
                'Widget positions itself as > "a fast and flexible tool for teams of every '
                'size" ([[a-source]]).')
    report = wg.scan(str(vault))
    assert not any(d["page"] == "widget" for d in report["issues"]["inline_unattributed_quotes"])


def test_inline_unattributed_quotes_scoped_clean_stays_true(vault):
    """ADVISORY ONLY — never gates a scoped `clean` result. Companion
    'gadget' page (real, mutually-linked) keeps both pages off the
    UNRELATED `linkless_pages`/`orphans` gates so only the new advisory
    category is exercised."""
    make_root(vault, "s.md", title="A Source")
    write_raw_page(
        vault, "gadget",
        {"title": "Gadget", "created": "2026-01-01", "updated": "2026-01-01",
         "sources": ["a-source"]},
        body="Gadget is comparable to [[widget]].\n")
    write_raw_page(
        vault, "widget",
        {"title": "Widget", "created": "2026-01-01", "updated": "2026-01-01",
         "sources": ["a-source"]},
        body='Widget is comparable to [[gadget]]. It positions itself as > "a fast and '
             'flexible tool for teams of every size" on its landing page.\n')
    report = wg.scan(str(vault), scope="a-source")
    assert any(d["page"] == "widget" for d in report["scope"]["issues"]["inline_unattributed_quotes"])
    assert report["scope"]["clean"] is True


def test_self_link_in_prose_flagged(vault):
    """A page whose own prose links to (or quote-pin attributes to) its OWN
    slug — the B4 pattern, silently dropped as a graph edge everywhere and
    previously invisible (C3) — must surface as an ADVISORY finding."""
    write_raw_page(
        vault, "widget",
        {"title": "Widget", "created": "2026-01-01", "updated": "2026-01-01",
         "sources": ["archive/x.md"]},
        body="Widget is a [[software]] tool. See also [[widget]] for more.\n")
    report = wg.scan(str(vault))
    assert "widget" in report["issues"]["self_links_in_prose"]


def test_self_link_in_prose_not_flagged_without_one(vault):
    write_raw_page(
        vault, "widget",
        {"title": "Widget", "created": "2026-01-01", "updated": "2026-01-01",
         "sources": ["archive/x.md"]},
        body="Widget is a [[software]] tool.\n")
    report = wg.scan(str(vault))
    assert "widget" not in report["issues"]["self_links_in_prose"]


def test_self_links_in_prose_scoped_clean_stays_true(vault):
    """ADVISORY ONLY — never gates a scoped `clean` result. Companion
    'gadget' page (real, mutually-linked) keeps both pages off the
    UNRELATED `linkless_pages`/`orphans` gates so only the new advisory
    category is exercised."""
    make_root(vault, "s.md", title="A Source")
    write_raw_page(
        vault, "gadget",
        {"title": "Gadget", "created": "2026-01-01", "updated": "2026-01-01",
         "sources": ["a-source"]},
        body="Gadget is comparable to [[widget]].\n")
    write_raw_page(
        vault, "widget",
        {"title": "Widget", "created": "2026-01-01", "updated": "2026-01-01",
         "sources": ["a-source"]},
        body="Widget is comparable to [[gadget]]. See also [[widget]] for more.\n")
    report = wg.scan(str(vault), scope="a-source")
    assert "widget" in report["scope"]["issues"]["self_links_in_prose"]
    assert report["scope"]["clean"] is True


# ===========================================================================
# mentioned_titles (deterministic corpus-discovery echo)
# ===========================================================================

def test_mentioned_titles_word_boundary_no_interior_match(vault):
    """A title must never surface from INSIDE a longer word: text saying
    'dynamodb' must not surface an existing page 'dynamo' (the same
    concatenation false-positive title_grounded() closes)."""
    make_root(vault, "s.md", text="The dynamo paper predates everything.\n", title="A Source")
    server.mint("Dynamo", "a-source", "")
    pages, _a, _l = wg.build_graph(str(vault))
    assert not any(m["slug"] == "dynamo"
                   for m in wg.mentioned_titles(pages, ["dynamodb is a managed service"]))
    assert any(m["slug"] == "dynamo"
               for m in wg.mentioned_titles(pages, ["the dynamo paper is a classic"]))


def test_mentioned_titles_min_fold_len_floor(vault):
    """A short title ('Go') occurs incidentally in almost any prose — below
    the >=4-folded-chars floor it is never surfaced."""
    make_root(vault, "s.md", text="Go is a language. Rust is another language.\n", title="A Source")
    server.mint("Go", "a-source", "")
    server.mint("Rust", "a-source", "")
    pages, _a, _l = wg.build_graph(str(vault))
    hits = {m["slug"] for m in wg.mentioned_titles(pages, ["let us go over rust basics"])}
    assert "go" not in hits
    assert "rust" in hits


def test_mentioned_titles_ranking_excludes_redirects_and_exclude_set(vault):
    make_root(vault, "s.md",
              text="DuckDB Wasm builds on DuckDB. SQLite is unrelated here.\n", title="A Source")
    server.mint("DuckDB", "a-source", "")
    server.mint("DuckDB Wasm", "a-source", "The wasm build of [[duckdb]].")
    server.mint("SQLite", "a-source", "")
    server.merge("sqlite", "duckdb")  # sqlite becomes a redirect
    pages, _a, _l = wg.build_graph(str(vault))
    text = "duckdb wasm is the browser build of duckdb, not of sqlite"
    hits = wg.mentioned_titles(pages, [text])
    slugs = [m["slug"] for m in hits]
    # longer (more specific) title ranks first; redirects never surface
    assert slugs[0] == "duckdb-wasm"
    assert "duckdb" in slugs
    assert "sqlite" not in slugs
    # exclude set honored
    assert "duckdb" not in {m["slug"] for m in wg.mentioned_titles(pages, [text], exclude={"duckdb"})}


# ===========================================================================
# duplicated_quotes (same-ingest dupe signature)
# ===========================================================================

_Q1 = "the root map is the foundation of everything on the fretboard"
_Q2 = "the third is the most important note for defining chord quality"
_Q3 = "bridge the gap between vertical and horizontal playing styles"


def _quotes_root(vault):
    make_root(vault, "caged.md",
              text=(f'"{_Q1}". Also: "{_Q2}". And finally: "{_Q3}". '
                    "The CAGED System and the CAGED Fretboard Map are both discussed.\n"),
              title="CAGED Source")


def test_scan_duplicated_quotes_flags_two_shared(vault):
    _quotes_root(vault)
    body_a = (f'Claim: > "{_Q1}" ([[caged-source]]). Second: > "{_Q2}" ([[caged-source]]).')
    body_b = (f'Same: > "{_Q1}" ([[caged-source]]). Again: > "{_Q2}" ([[caged-source]]).')
    assert server.mint("CAGED System", "caged-source", body_a)["status"] == "minted"
    assert server.mint("CAGED Fretboard Map", "caged-source",
                       f"A facet of [[caged-system]]. {body_b}")["status"] == "minted"
    report = wg.scan(str(vault))
    hit = next(d for d in report["issues"]["duplicated_quotes"]
               if {d["a"], d["b"]} == {"caged-system", "caged-fretboard-map"})
    assert len(hit["shared"]) == 2


def test_scan_duplicated_quotes_one_shared_not_flagged(vault):
    _quotes_root(vault)
    assert server.mint("CAGED System", "caged-source",
                       f'Claim: > "{_Q1}" ([[caged-source]]). Also: > "{_Q2}" ([[caged-source]]).'
                       )["status"] == "minted"
    assert server.mint("CAGED Fretboard Map", "caged-source",
                       f'A facet of [[caged-system]]. Overlap: > "{_Q1}" ([[caged-source]]). '
                       f'Distinct: > "{_Q3}" ([[caged-source]]).')["status"] == "minted"
    report = wg.scan(str(vault))
    assert not any({d["a"], d["b"]} == {"caged-system", "caged-fretboard-map"}
                   for d in report["issues"]["duplicated_quotes"])


def test_scan_duplicated_quotes_gates_scoped_clean(vault):
    _quotes_root(vault)
    body = (f'Claim: > "{_Q1}" ([[caged-source]]). Second: > "{_Q2}" ([[caged-source]]).')
    server.mint("CAGED System", "caged-source", body)
    server.mint("CAGED Fretboard Map", "caged-source", f"A facet of [[caged-system]]. {body}")
    report = wg.scan(str(vault), scope="caged-source")
    assert report["scope"]["clean"] is False
    assert report["scope"]["issues"]["duplicated_quotes"]


# ===========================================================================
# near_dupes: acknowledged flag, same-root fold-prefix pass, either-endpoint
# scope filtering, and the linkless_pages gate
# ===========================================================================

def _moon_root(vault):
    # titled "Lunar Source" (not "Moon Source") — a root slug 'moon-source'
    # would itself token-prefix-collide with the 'moon' page this fixture
    # mints, tripping mint()'s (correct, unrelated) near-dupe gate.
    make_root(vault, "m.md",
              text="The moon is discussed, and so is moonshine history in general.\n",
              title="Lunar Source")


def test_scan_same_root_fold_prefix_pair_flagged_and_gate_satisfiable(vault):
    """'moon' vs 'moonshine-history': single hyphen-tokens, difflib ratio
    far below cutoff, no token-prefix — only the same-root fold-prefix pass
    sees the pair. Unacknowledged it fails the scoped gate; cross-linking
    both ways (which also cures linkless_pages) makes the very same
    subgraph clean — the gate is always satisfiable without a merge."""
    _moon_root(vault)
    server.mint("Moon", "lunar-source", "")
    server.mint("Moonshine History", "lunar-source", "")
    report = wg.scan(str(vault), scope="lunar-source")
    hit = next(d for d in report["issues"]["near_dupes"]
               if {d["a"], d["b"]} == {"moon", "moonshine-history"})
    assert hit["fold_prefix"] is True and hit["acknowledged"] is False
    assert report["scope"]["clean"] is False
    assert set(report["scope"]["issues"]["linkless_pages"]) == {"moon", "moonshine-history"}

    server.write("moon", "", "Distinct from [[moonshine-history]].")
    server.write("moonshine-history", "", "About distilling, not the [[moon]] itself.")
    report2 = wg.scan(str(vault), scope="lunar-source")
    hit2 = next(d for d in report2["issues"]["near_dupes"]
                if {d["a"], d["b"]} == {"moon", "moonshine-history"})
    assert hit2["acknowledged"] is True
    assert report2["scope"]["issues"]["linkless_pages"] == []
    assert report2["scope"]["clean"] is True


def test_scan_fold_prefix_without_shared_root_not_flagged(vault):
    """'go'/'google'-style coincidences: a fold-prefix pair whose pages
    share NO root ancestor is never flagged by the third pass."""
    _moon_root(vault)
    make_root(vault, "other.md", text="Moonshine history is the topic here.\n",
              title="Other Source")
    server.mint("Moon", "lunar-source", "")
    server.mint("Moonshine History", "other-source", "")
    report = wg.scan(str(vault))
    assert not any({d["a"], d["b"]} == {"moon", "moonshine-history"}
                   for d in report["issues"]["near_dupes"])


def test_scan_scope_filter_keeps_pair_matched_only_on_b_endpoint(vault):
    """Regression for the _filt either-endpoint bug: a near-dupe pair whose
    alphabetically-first endpoint ('a') sits OUTSIDE the scoped subgraph
    must still surface when 'b' is inside it."""
    make_root(vault, "s1.md", text="Concept One is defined here at length.\n", title="Source One")
    make_root(vault, "s2.md", text="Concept Two is defined here at length.\n", title="Source Two")
    server.mint("Concept One", "source-one", "")
    server.mint("Concept Two", "source-two", "")
    full = wg.scan(str(vault))
    pair = next(d for d in full["issues"]["near_dupes"]
                if {d["a"], d["b"]} == {"concept-one", "concept-two"})
    assert pair["a"] == "concept-one"  # sorted — 'b' endpoint is concept-two
    scoped = wg.scan(str(vault), scope="source-two")
    assert any({d["a"], d["b"]} == {"concept-one", "concept-two"}
               for d in scoped["scope"]["issues"]["near_dupes"])


def test_scan_linkless_pages_root_and_redirect_exempt(vault):
    make_root(vault, "s.md", text="DuckDB and SQLite are both discussed here.\n", title="A Source")
    server.mint("DuckDB", "a-source", "")
    server.mint("SQLite", "a-source", "Compare with [[duckdb]].")
    report = wg.scan(str(vault))
    assert "duckdb" in report["issues"]["linkless_pages"]      # derived, zero out-links
    assert "sqlite" not in report["issues"]["linkless_pages"]  # has a prose link
    assert "a-source" not in report["issues"]["linkless_pages"]  # root exempt
    server.merge("duckdb", "sqlite")  # duckdb becomes a redirect ("See [[sqlite]].")
    report2 = wg.scan(str(vault))
    assert "duckdb" not in report2["issues"]["linkless_pages"]  # redirect exempt


def test_scan_linkless_page_own_source_link_no_longer_suffices_for_scoped_clean(vault):
    """M1 (edge typing): a link back to a page's OWN declared root/source is
    provenance, not conceptual (see wg.compute_conceptual_inbound) — it no
    longer satisfies the linkless gate by itself (accepted behavioral
    tightening; the old "link to your own root is enough" escape hatch is
    gone — see wg.scan()'s linkless_pages comment). Only a real link to a
    genuinely DIFFERENT, related page does. sqlite is sourced from an
    UNRELATED second root so it falls outside the "a-source" scope entirely
    (see test_scope_clean_only_title_echo_degenerate_quote_gates for why)."""
    make_root(vault, "s.md", text="DuckDB is discussed at length here, unlike SQLite.\n",
              title="A Source")
    make_root(vault, "other.md", text="SQLite is a lightweight embedded database.\n",
              title="Other Source")
    server.mint("SQLite", "other-source", "")
    server.mint("DuckDB", "a-source", "Documented in [[a-source]].")
    report = wg.scan(str(vault), scope="a-source")
    assert "duckdb" in report["scope"]["issues"]["linkless_pages"]
    assert report["scope"]["clean"] is False

    server.write("duckdb", "", "Documented in [[a-source]]. Compare with [[sqlite]].")
    report2 = wg.scan(str(vault), scope="a-source")
    assert report2["scope"]["issues"]["linkless_pages"] == []
    assert report2["scope"]["clean"] is True


# ===========================================================================
# source_substance scan category
# ===========================================================================

def _noise_160():
    # 160 chars of high-entropy base64-like text — measured zlib ratio 0.969,
    # above SOURCE_RATIO_MAX (same fixture rationale as test_ingest.NOISE_160).
    return ("rTYs7gM/oxTeCSRMyGKUTMyj0Edvbe//A9JUb5FhL/vWsL1Bg1U9DmQW+ZULvTzRHhBB4oMx"
            "3PzdISBIItKYn0RYqozEnR4fBjx9i9DVbgR1F61v3BSO4aIpKRzSuopQieo3xQ2Jmsn40Uli"
            "OmA+4jD8ZlRCxkjY")


def test_scan_source_substance_flags_gutted_archive_file(vault):
    """The 2026-07-11 damage class: an archived original replaced in place
    by incompressible garbage must surface on every scan — it must never
    scan clean again."""
    make_root(vault, "s.md", title="A Source")
    import os, stat
    target = vault / "archive" / "s.md"
    os.chmod(target, 0o644)  # simulate a rogue actor lifting the seal
    target.write_text(_noise_160() + "\n", encoding="utf-8")
    # keep the baseline in sync with the damage (the scanner prefers the
    # baseline as the effective text)
    baseline = vault / "archive" / ".extracted" / "s.md.md"
    baseline.write_text(_noise_160() + "\n", encoding="utf-8")
    report = wg.scan(str(vault))
    hits = {it["file"]: it for it in report["issues"]["source_substance"]}
    assert "archive/s.md" in hits
    assert hits["archive/s.md"]["verdict"] == "incompressible"


def test_scan_source_substance_lists_thin_sources(vault):
    """An accepted thin micro-drop stays permanently visible for lint."""
    p = vault / "_inbox" / "bookmark.md"
    p.write_text("https://linear.app/\n", encoding="utf-8")
    res = server.ingest("_inbox/bookmark.md", title="Linear", accept_thin=True)
    assert res["status"] == "archived"
    report = wg.scan(str(vault))
    hits = {it["file"]: it for it in report["issues"]["source_substance"]}
    assert "archive/bookmark.md" in hits
    assert hits["archive/bookmark.md"]["verdict"] == "thin"


def test_scan_source_substance_clean_on_ordinary_sources(vault):
    make_root(vault, "s.md", title="A Source")
    report = wg.scan(str(vault))
    assert report["issues"]["source_substance"] == []


# ===========================================================================
# load_extraction_text — DB-first (M3, critic B1)
# ===========================================================================

def test_load_extraction_text_db_first_survives_deleted_file(vault):
    """ingest() dual-writes the extraction to BOTH archive/.extracted/ AND
    the DB `extractions` table (M3). Deleting the FILE must not lose the
    text — wiki_graph.load_extraction_text() falls back to the DB row."""
    make_root(vault, "s.md",
              text="DuckDB's creator said: \"it's fast\" in this long enough source text.\n",
              title="A Source")
    baseline = vault / "archive" / ".extracted" / "s.md.md"
    assert baseline.is_file()
    baseline.unlink()

    text = wg.load_extraction_text(str(vault), "archive/s.md")
    assert text is not None
    assert "it's fast" in text


def test_quote_verification_still_works_after_extraction_file_deleted(vault):
    """The real payoff of DB-first extraction reads: a quote-pinned claim
    still verifies verbatim even after its archive/.extracted/ baseline
    file is gone, because quote_claim_issues()/root_ancestor_texts() go
    through load_extraction_text(), which is DB-first."""
    make_root(vault, "s.md",
              text="DuckDB's creator said: \"it's fast\" in this long enough source text.\n",
              title="A Source")
    (vault / "archive" / ".extracted" / "s.md.md").unlink()

    res = server.mint("DuckDB", "a-source",
                       'DuckDB claims: > "it\'s fast" ([[a-source]]).')
    assert res["status"] == "minted"


def test_archive_state_issues_missing_extraction_suppressed_by_db_row(vault):
    """archive_state_issues()'s own missing_extraction check must agree
    with load_extraction_text()'s DB-first fallback — a file gone but the
    DB still holding the text is NOT "missing" for either."""
    make_root(vault, "s.md", title="A Source")
    (vault / "archive" / ".extracted" / "s.md.md").unlink()
    issues = wg.archive_state_issues(str(vault))
    assert not any(it["detail"] == "missing_extraction" and it.get("archive_file") == "s.md"
                   for it in issues)
