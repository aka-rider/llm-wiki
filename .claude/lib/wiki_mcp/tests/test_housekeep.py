"""housekeep(): index regeneration, `## See also` reciprocity, dense-node
`## Referenced by` materialization, the judgment queue, and idempotency."""
from pathlib import Path

import wiki_mcp.server as server
from conftest import make_root, write_raw_page


def test_housekeep_regenerates_index(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "")
    res = server.housekeep()
    assert res["index_pages"] == 2
    idx = (vault / "index.md").read_text()
    assert "[duckdb](wiki/duckdb.md)" in idx
    assert "[a-source](wiki/a-source.md)" in idx


def test_housekeep_reciprocity_backlink(vault):
    make_root(vault, "s.md", text="DuckDB and SQLite are both embedded databases.\n", title="A Source")
    server.mint("DuckDB", "a-source", "")
    server.mint("SQLite", "a-source", "Related to [[duckdb]].")
    res = server.housekeep()
    assert res["reciprocity_added"] >= 1
    duckdb = (vault / "wiki" / "duckdb.md").read_text()
    assert "[[sqlite]]" in duckdb


def test_housekeep_materializes_dense_node_listing(vault):
    # M1 (edge typing): each client's OWN declared source must NOT be duckdb
    # — citing your own source in prose is provenance, not a new conceptual
    # relationship (see wg.compute_conceptual_inbound's (b) exemption), so a
    # client sourced FROM duckdb that merely links back to it no longer
    # makes duckdb dense. Sourcing every client from a-source instead, while
    # still linking [[duckdb]] in prose, makes each link a genuine
    # conceptual edge.
    make_root(vault, "s.md",
              text="DuckDB is a popular analytical database engine used across many "
                   "client integrations.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", "")
    for i in range(6):
        server.mint(f"DuckDB Client {i}", "a-source", f"Client {i} for [[duckdb]].")
    res = server.housekeep()
    assert res["dense_nodes_materialized"] >= 1
    duckdb = (vault / "wiki" / "duckdb.md").read_text()
    assert "## Referenced by" in duckdb
    for i in range(6):
        assert f"duckdb-client-{i}" in duckdb


def test_housekeep_judgment_queue_orphan_and_abandoned(vault):
    make_root(vault, "s.md", title="A Source")  # root, nothing cites it yet
    res = server.housekeep()
    kinds = {item["kind"] for item in res["judgment_queue"]}
    assert "abandoned_ingest" in kinds


def test_housekeep_judgment_queue_near_dupe(vault):
    make_root(vault, "s.md", text="DuckDB has a data pipeline and supports data pipelines broadly.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", "")
    # plural/singular is deliberately NOT an L1 hard collision (see fold()'s
    # docstring) — it must still surface as an L3/L4 near-dupe candidate.
    server.mint("Data Pipeline", "duckdb", "")
    server.mint("Data Pipelines", "duckdb", "")
    res = server.housekeep()
    kinds = {item["kind"] for item in res["judgment_queue"]}
    assert "near_dupe" in kinds


def test_housekeep_idempotent(vault):
    make_root(vault, "s.md", text="DuckDB and SQLite are both embedded databases.\n", title="A Source")
    server.mint("DuckDB", "a-source", "")
    server.mint("SQLite", "a-source", "Related to [[duckdb]].")
    server.housekeep()
    idx1 = (vault / "index.md").read_text()
    server.housekeep()
    idx2 = (vault / "index.md").read_text()
    assert idx1 == idx2


def test_housekeep_scope_restricts_judgment_queue(vault):
    make_root(vault, "s.md", title="A Source")
    make_root(vault, "s2.md", title="Second Source")
    res = server.housekeep(scope="a-source")
    assert res["clean"] is not None
    assert "second-source" not in res["scope"]["pages"]


def test_housekeep_scope_excludes_vault_wide_drift_from_judgment_queue(vault):
    """Vault-wide-only categories (`archive_state`, `duplicate_root`, etc. —
    `wg.SCOPE_UNFILTERED_CATEGORIES`) must never bloat a per-ingest SCOPED
    judgment_queue with damage that has nothing to do with this ingest's
    subgraph — they still surface, but only as a bare count (never a full
    item list, never a judgment_queue entry), in both `stats` and
    `scope.issues`."""
    make_root(vault, "s.md", title="A Source")
    (vault / "archive" / ".sha256").mkdir(parents=True, exist_ok=True)
    (vault / "archive" / ".sha256" / "deadbeef").symlink_to(Path("..") / "missing.md")
    res = server.housekeep(scope="a-source")
    kinds = {item["kind"] for item in res["judgment_queue"]}
    assert "archive_state" not in kinds
    assert res["judgment_queue_counts"]["archive_state"] >= 1
    assert res["stats"]["archive_state"] >= 1
    assert res["scope"]["issues"]["archive_state"] == {"count": res["stats"]["archive_state"]}


def test_housekeep_reciprocity_survives_dense_node_regen_same_run(vault):
    """Regression: reciprocity's `## See also` backlink write and dense-node
    `## Referenced by` materialization used to be two independent in-place
    text-splice passes that didn't know about each other's edits — a NEW
    reciprocity backlink appended in the same run as a dense-node listing
    used to be silently discarded when the dense-node pass truncated the
    body back to `## Referenced by`'s original position, while
    `reciprocity_added` still reported it as applied. Assert the ACTUAL FILE
    CONTENT survives across a SECOND housekeep() run that adds a BRAND NEW
    reciprocity target (sqlite) while duckdb is STILL dense from the
    first run's clients — both managed-section writers touching the same
    page in the same call, not just the returned stats.

    M1 (edge typing): each client's OWN source must NOT be duckdb — an
    own-source link is provenance, not conceptual (see wg.compute_
    conceptual_inbound), so it wouldn't count toward density. Sourced from
    a-source instead so [[duckdb]] is a genuine conceptual edge — which
    ALSO means it demands reciprocity immediately (duckdb's own prose stays
    empty, so it never links back on its own): unlike the old own-source-
    excluded shape, `## See also` is already populated with all 6 clients
    after the FIRST housekeep() run here, not just after the second — the
    regression this test guards against (a NEW target added alongside an
    EXISTING dense listing in the same run) is still fully exercised by
    sqlite's addition below."""
    make_root(vault, "s.md",
              text="DuckDB is a popular analytical database engine used alongside SQLite "
                   "for embedded workloads, with many client integrations relying on both.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", "")
    for i in range(6):
        server.mint(f"DuckDB Client {i}", "a-source", f"Client {i} for [[duckdb]].")
    server.housekeep()  # duckdb becomes dense AND reciprocity-backlinked to all 6 clients
    duckdb_after_first = (vault / "wiki" / "duckdb.md").read_text()
    assert "## Referenced by" in duckdb_after_first
    assert "## See also" in duckdb_after_first
    for i in range(6):
        assert f"duckdb-client-{i}" in duckdb_after_first

    # SQLite links [[duckdb]] organically in prose — a BRAND NEW reciprocity
    # target, in the SAME run duckdb is still dense (still >= threshold
    # conceptual inbound links from the 6 clients).
    server.mint("SQLite", "a-source", "Often compared with [[duckdb]] for embedded workloads.")
    res = server.housekeep()
    assert res["reciprocity_added"] >= 1
    assert res["dense_nodes_materialized"] >= 1

    duckdb_after_second = (vault / "wiki" / "duckdb.md").read_text()
    assert "## Referenced by" in duckdb_after_second
    assert "## See also" in duckdb_after_second
    see_also_section = duckdb_after_second.split("## See also", 1)[1].split("## Referenced by", 1)[0]
    assert "[[sqlite]]" in see_also_section
    referenced_by_section = duckdb_after_second.split("## Referenced by", 1)[1]
    for i in range(6):
        assert f"duckdb-client-{i}" in referenced_by_section


def test_housekeep_rejects_unresolvable_scope(vault):
    """A typo'd/stale scope must be a hard rejection with candidates, never
    a silently empty subgraph reported as clean: true — the per-ingest
    completion gate `/wiki-index` loops on must actually check something."""
    make_root(vault, "s.md", title="A Source")
    res = server.housekeep(scope="totally-bogus-slug-that-does-not-exist")
    assert res.get("status") == "rejected"
    assert res.get("reason") == "bad_scope"
    assert "clean" not in res
    assert "candidates" in res


def test_housekeep_index_links_actual_filename_not_slug(vault):
    """index.md must link a page's ACTUAL file (rel_path), never a
    slug-reconstructed `<slug>.md`: a non-canonical filename (hand-created
    "Hand Made.md", slug "hand-made") would otherwise get a dead
    `wiki/hand-made.md` link. The real filename is URL-encoded so a space
    stays a valid link target."""
    make_root(vault, "s.md", title="A Source")
    (vault / "wiki" / "Hand Made.md").write_text(
        "---\ntitle: Hand Made\ncreated: '2026-01-01'\nupdated: '2026-01-01'\n"
        "sources:\n- a-source\n---\n\nHand made body.\n", encoding="utf-8")
    server.housekeep()
    idx = (vault / "index.md").read_text()
    assert "wiki/Hand%20Made.md" in idx
    assert "wiki/hand-made.md" not in idx


def test_housekeep_preserves_extra_frontmatter_key(vault):
    """housekeep() rewrites every page through the same `_build_page` path
    as write()/merge() — so it must likewise preserve a hand-added extra
    frontmatter key, never strip it on the next bookkeeping pass."""
    from conftest import write_raw_page
    make_root(vault, "s.md", text="DuckDB is an analytical database.\n", title="A Source")
    write_raw_page(vault, "widget",
                   {"title": "Widget", "created": "2026-01-01", "updated": "2026-01-01",
                    "sources": ["a-source"], "aliases": ["gizmo"]},
                   body="Widget links [[a-source]].\n")
    server.housekeep()
    page = (vault / "wiki" / "widget.md").read_text()
    assert "aliases:" in page and "gizmo" in page


def test_housekeep_write_housekeep_reciprocity_stays_stable(vault):
    """Regression (A4): write()/merge() used to omit extra_see_also/
    referenced_by entirely, so ANY write() on a page housekeep() had
    already injected a reciprocity backlink into would silently drop it —
    until the next housekeep() run happened to re-add it, producing an
    oscillating count across runs on an unchanged corpus. Assert the ACTUAL
    FILE CONTENT survives a write() in between, and the second housekeep()
    run reports reciprocity_added == 0 (nothing NEW to add — it's already
    there, not re-counted)."""
    make_root(vault, "s.md", text="DuckDB and SQLite are both embedded databases.\n", title="A Source")
    server.mint("DuckDB", "a-source", "")
    server.mint("SQLite", "a-source", "Related to [[duckdb]].")
    res1 = server.housekeep()
    assert res1["reciprocity_added"] >= 1
    duckdb_after_hk1 = (vault / "wiki" / "duckdb.md").read_text()
    assert "[[sqlite]]" in duckdb_after_hk1

    # write() on the BACKLINKED page (duckdb) with new prose that doesn't
    # itself mention sqlite — the housekeep-injected backlink must survive.
    res_write = server.write("duckdb", "", "A rewritten intro about DuckDB, still no direct mention.")
    assert res_write["status"] == "written"
    duckdb_after_write = (vault / "wiki" / "duckdb.md").read_text()
    assert "[[sqlite]]" in duckdb_after_write

    res2 = server.housekeep()
    assert res2["reciprocity_added"] == 0
    duckdb_after_hk2 = (vault / "wiki" / "duckdb.md").read_text()
    assert "[[sqlite]]" in duckdb_after_hk2


def test_housekeep_log_dedup_two_noop_runs_append_one_entry(vault):
    """Two consecutive no-op housekeep() runs must append exactly ONE log
    entry total — the second run's entry text is byte-identical to the
    first's (same date, same all-zero counts), so it's skipped rather than
    growing the log with noise on every idempotent re-run."""
    make_root(vault, "s.md", title="A Source")
    server.housekeep()
    log_after_first = (vault / "log.md").read_text()
    assert log_after_first.count("housekeep |") == 1
    server.housekeep()
    log_after_second = (vault / "log.md").read_text()
    assert log_after_second == log_after_first
    assert log_after_second.count("housekeep |") == 1


def test_truncate_summary_word_boundary_and_ellipsis():
    """`_truncate_summary` cuts at the last word boundary before the limit
    and appends exactly one '…' — never mid-word."""
    s = "word " * 40  # 200 chars, well past the 160-char limit, all spaces
    out = server._truncate_summary(s.rstrip())
    assert out.endswith("…")
    assert len(out) <= server._INDEX_SUMMARY_LIMIT + 1
    assert not out[:-1].endswith(" ")           # rstrip'd right before the ellipsis
    assert s.rstrip().startswith(out[:-1])       # a verbatim, word-aligned prefix


def test_truncate_summary_short_untouched():
    assert server._truncate_summary("Short summary.") == "Short summary."


def test_housekeep_index_truncates_long_summary(vault):
    long_para = "Supercalifragilisticexpialidocious word after word after word. " * 5
    make_root(vault, "s.md", title="A Source")
    server.write("a-source", "", long_para.strip())
    server.housekeep()
    idx = (vault / "index.md").read_text()
    line = next(ln for ln in idx.splitlines() if ln.startswith("[a-source]"))
    assert line.endswith("…")


def test_housekeep_index_short_summary_untouched(vault):
    make_root(vault, "s.md", title="A Source")
    server.write("a-source", "", "Short summary.")
    server.housekeep()
    idx = (vault / "index.md").read_text()
    line = next(ln for ln in idx.splitlines() if ln.startswith("[a-source]"))
    assert line.endswith("Short summary.")
    assert "…" not in line


# ===========================================================================
# mechanical repairs (A2.1): redirect chains, missing dates, self-citation
# strip, relative Markdown Original link, always-render convergence
# ===========================================================================

def test_housekeep_renders_relative_markdown_source_link(vault):
    """`## Sources` for an archive-backed page renders a real relative
    Markdown link, not the old `[[<file>|Original]]` wikilink form."""
    make_root(vault, "s.md", title="A Source")
    page = (vault / "wiki" / "a-source.md").read_text()
    assert "[Original](../archive/s.md)" in page
    assert "[[s.md|Original]]" not in page


def test_housekeep_collapses_redirect_chain(vault):
    make_root(vault, "s.md", title="A Source")
    write_raw_page(vault, "final-page", {"title": "Final Page", "created": "2026-01-01",
                                          "updated": "2026-01-01", "sources": ["a-source"]},
                   body="Real content.\n")
    write_raw_page(vault, "middle", {"title": "Middle", "created": "2026-01-01", "updated": "2026-01-01",
                                      "sources": ["final-page"]}, body="See [[final-page]].\n")
    write_raw_page(vault, "start", {"title": "Start", "created": "2026-01-01", "updated": "2026-01-01",
                                     "sources": ["middle"]}, body="See [[middle]].\n")
    res = server.housekeep()
    assert res["redirect_chains_collapsed"] >= 1
    start_page = (vault / "wiki" / "start.md").read_text()
    assert "See [[final-page]]." in start_page


def test_housekeep_fills_missing_dates(vault):
    write_raw_page(vault, "no-dates", {"title": "No Dates", "sources": ["archive/x.md"]}, body="prose\n")
    res = server.housekeep()
    assert res["dates_filled"] >= 1
    page = (vault / "wiki" / "no-dates.md").read_text()
    assert "created: '" in page or "created: 20" in page
    assert "updated: '" in page or "updated: 20" in page


def test_housekeep_strips_self_citation_and_counts_it(vault):
    write_raw_page(vault, "widget", {"title": "Widget", "created": "2026-01-01", "updated": "2026-01-01",
                                      "sources": ["widget", "archive/x.md"]}, body="content\n")
    res = server.housekeep()
    assert res["self_citations_stripped"] >= 1
    page = (vault / "wiki" / "widget.md").read_text()
    assert "- [[widget]]" not in page


def test_housekeep_always_render_converges_multiple_fixes_in_one_run(vault):
    """A2.1's always-render adoption: a page needing SEVERAL independent
    mechanical fixes at once (missing dates AND a self-citation here) must
    have ALL of them land in a single housekeep() run — no "forgot a
    rewrite trigger" bug class where only one fix category actually causes
    a rewrite."""
    write_raw_page(vault, "messy", {"title": "Messy", "sources": ["messy", "archive/x.md"]},
                   body="content\n")
    res = server.housekeep()
    assert res["dates_filled"] >= 1
    assert res["self_citations_stripped"] >= 1
    page = (vault / "wiki" / "messy.md").read_text()
    assert "- [[messy]]" not in page
    assert "created:" in page and "updated:" in page


# ===========================================================================
# judgment_queue completeness (A2.2)
# ===========================================================================

def test_housekeep_judgment_queue_covers_new_categories_with_self_sufficient_hints(vault):
    make_root(vault, "s.md", title="A Source")
    write_raw_page(vault, "second-root", {"title": "Second Root", "created": "2026-01-01",
                                           "updated": "2026-01-01", "sources": ["archive/s.md"]},
                   body="content\n")
    (vault / "archive" / ".sha256").mkdir(parents=True, exist_ok=True)
    (vault / "archive" / ".sha256" / "deadbeef").symlink_to(Path("..") / "missing.md")
    res = server.housekeep()
    kinds = {item["kind"]: item for item in res["judgment_queue"]}
    assert "duplicate_root" in kinds
    assert "mcp__wiki__merge" in kinds["duplicate_root"]["hint"]
    assert "archive_state" in kinds
    assert "archive/.sha256" in kinds["archive_state"]["hint"]
    assert res["judgment_queue_counts"]["archive_state"] >= 1
    assert res["judgment_queue_truncated"] == []  # nothing exceeds the 15/kind cap here
    assert res["judgment_queue_counts"].get("duplicate_root", 0) >= 1


def test_housekeep_judgment_queue_covers_advisory_quote_and_self_link_hints(vault):
    """The new ADVISORY judgment-queue kinds (3c) — `inline_unattributed_
    quote` (C2) and `self_link_in_prose` (C3) — must each carry a
    self-sufficient `hint` naming the fix, same table-driven contract as
    every other `_QUEUE_SPEC` row."""
    write_raw_page(
        vault, "widget",
        {"title": "Widget", "created": "2026-01-01", "updated": "2026-01-01",
         "sources": ["archive/x.md"]},
        body='Widget is a [[widget]]. It positions itself as > "a fast and flexible tool '
             'for teams of every size" on its landing page.\n')
    res = server.housekeep()
    kinds = {item["kind"]: item for item in res["judgment_queue"]}
    assert "inline_unattributed_quote" in kinds
    assert "mcp__wiki__write" in kinds["inline_unattributed_quote"]["hint"]
    assert "self_link_in_prose" in kinds
    assert "mcp__wiki__write" in kinds["self_link_in_prose"]["hint"]
    assert res["judgment_queue_counts"]["inline_unattributed_quote"] >= 1
    assert res["judgment_queue_counts"]["self_link_in_prose"] >= 1


def test_housekeep_judgment_queue_excludes_mechanically_fixed_categories(vault):
    """redirect_chains / dense_nodes_without_listing / missing_dates are all
    mechanically resolved by the passes above in the SAME run — they must
    never appear as a judgment_queue `kind` (nothing for an LLM to judge)."""
    write_raw_page(vault, "no-dates", {"title": "No Dates", "sources": ["archive/x.md"]}, body="prose\n")
    res = server.housekeep()
    kinds = {item["kind"] for item in res["judgment_queue"]}
    assert "redirect_chain" not in kinds
    assert "dense_node_without_listing" not in kinds
    assert "missing_date" not in kinds


def test_housekeep_judgment_queue_caps_at_15_per_kind(vault):
    """>15 items of one `kind` must cap the returned `judgment_queue` at
    exactly 15 for that kind, while `judgment_queue_counts` reports the
    FULL (uncapped) count and the kind is listed in
    `judgment_queue_truncated`."""
    make_root(vault, "s.md", title="A Source")
    for i in range(20):
        write_raw_page(vault, f"orphan-{i}",
                        {"title": f"Orphan {i}", "created": "2026-01-01", "updated": "2026-01-01",
                         "sources": ["a-source"]}, body=f"Orphan page {i}, links nowhere.\n")
    res = server.housekeep()
    orphan_items = [it for it in res["judgment_queue"] if it["kind"] == "orphan"]
    assert len(orphan_items) == 15
    assert res["judgment_queue_counts"]["orphan"] == 20
    assert "orphan" in res["judgment_queue_truncated"]


def test_housekeep_second_run_is_byte_stable_with_zero_repairs(vault):
    """Run housekeep() twice on a fixture needing SEVERAL mechanical
    repairs at once (self-citation, missing dates, a redirect chain) — the
    first run fixes everything; the second run must write NOTHING (every
    page's on-disk bytes byte-for-byte unchanged) and report every repair
    counter as exactly 0 — the always-render convergence guarantee (A2.1)."""
    make_root(vault, "s.md", title="A Source")
    write_raw_page(vault, "messy", {"title": "Messy", "sources": ["messy", "archive/x.md"]},
                   body="content\n")
    write_raw_page(vault, "final-page", {"title": "Final Page", "created": "2026-01-01",
                                          "updated": "2026-01-01", "sources": ["a-source"]},
                   body="Real content.\n")
    write_raw_page(vault, "middle", {"title": "Middle", "created": "2026-01-01", "updated": "2026-01-01",
                                      "sources": ["final-page"]}, body="See [[final-page]].\n")
    write_raw_page(vault, "start", {"title": "Start", "created": "2026-01-01", "updated": "2026-01-01",
                                     "sources": ["middle"]}, body="See [[middle]].\n")

    server.housekeep()  # first run: fix everything it can

    pages_dir = vault / "wiki"
    before = {p.name: p.read_bytes() for p in pages_dir.glob("*.md")}

    res2 = server.housekeep()

    after = {p.name: p.read_bytes() for p in pages_dir.glob("*.md")}
    assert after == before
    for key in ("reciprocity_added", "dense_nodes_materialized", "links_canonicalized",
                "redirect_chains_collapsed", "self_citations_stripped", "dates_filled"):
        assert res2[key] == 0, key


def test_housekeep_never_downgrades_on_disk_dead_link(vault):
    """mint()/write() downgrade an unresolved prose link at WRITE time;
    housekeep() must never do the same to a dead link already on disk (a
    hand-edit could produce one) — it stays a visible `dead_links` scan item
    for a human/agent to fix, never a silent erase."""
    make_root(vault, "s.md", title="A Source")
    write_raw_page(vault, "hand-edited",
                   {"title": "Hand Edited", "created": "2026-01-01", "updated": "2026-01-01",
                    "sources": ["a-source"]},
                   body="See [[nonexistent-target]].\n\n## Sources\n- [[a-source]]\n")
    res = server.housekeep()
    page = (vault / "wiki" / "hand-edited.md").read_text()
    assert "[[nonexistent-target]]" in page  # link preserved, not erased
    assert any(i["kind"] == "dead_link" for i in res["judgment_queue"])


# ===========================================================================
# retrieval field (M3): model presence, embedding drain, sweep stats
# ===========================================================================

def test_housekeep_retrieval_field_reports_model_present_and_embeds_pending(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "DuckDB is fast.")
    res = server.housekeep()
    assert "retrieval" in res
    assert res["retrieval"]["model"] == "present"
    assert res["retrieval"]["embedded"] >= 1  # at least a-source, never embedded before
    assert "retrieval_hint" not in res


def test_housekeep_retrieval_field_reports_model_absent(vault, monkeypatch):
    make_root(vault, "s.md", title="A Source")
    monkeypatch.delenv("WIKI_EMBED_BACKEND", raising=False)
    res = server.housekeep()
    assert res["retrieval"]["model"] == "absent"
    assert res["retrieval"]["embedded"] == 0
    assert "wiki-model-fetch" in res["retrieval_hint"]


def test_housekeep_drains_full_pending_embeddings_queue_not_just_its_own_writes(vault):
    """The pending-embeddings queue accumulates from EVERY write-through
    call (mint/write/ingest's root mint); housekeep() drains ALL of it in
    one pass, not merely whatever it itself rewrote this run."""
    make_root(vault, "s.md", text="DuckDB and SQLite are both embedded databases.\n",
              title="A Source")
    server.mint("DuckDB", "a-source", "DuckDB is fast.")
    server.mint("SQLite", "a-source", "SQLite is embedded.")
    from wiki_mcp.retrieval import RetrievalStore
    store = RetrievalStore(vault)
    try:
        pending_before = len(store.cache.execute(
            "SELECT slug FROM stat_cache").fetchall())  # sanity: pages exist
        embedded_before = store.wiki.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
    finally:
        store.close()
    assert pending_before >= 3  # a-source, duckdb, sqlite
    res = server.housekeep()
    assert res["retrieval"]["embedded"] >= 1  # at least a-source (never embedded by mint())
    store = RetrievalStore(vault)
    try:
        embedded_after = store.wiki.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
    finally:
        store.close()
    assert embedded_after > embedded_before
    assert embedded_after == pending_before  # every content page now has a vector


def test_housekeep_second_run_reports_zero_repaired_and_pending(vault):
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "DuckDB is fast.")
    server.housekeep()
    res2 = server.housekeep()
    assert res2["retrieval"]["repaired"] == 0
    assert res2["retrieval"]["embedded"] == 0
    assert res2["retrieval"]["verdicts_pruned"] == 0
