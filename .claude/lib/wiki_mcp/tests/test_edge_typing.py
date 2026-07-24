"""M1 — edge typing: a `[[link]]` occurrence is PROVENANCE iff it is (1) a
quote-pin attribution (`"..." ([[source]])`'s `([[source]])`) or (2) its
resolved target is in the linking page's own direct `sources:` — everything
else is CONCEPTUAL. `compute_inbound` (the full graph, provenance included)
stays the ONE inbound computation `abandoned_ingests` and the near-dupe
`_mutual_link` check read from; every OTHER health metric (orphans,
linkless_pages, dense_nodes, reciprocity, See-also, `metrics`) reads
`compute_conceptual_inbound`/`conceptual_out_keys` instead. See wg.py's
`extract_typed_links`/`Page.attribution_only_keys`/`compute_conceptual_
inbound`/`conceptual_out_keys` docstrings for the exact rules this file
exercises."""
import wiki_graph as wg
import wiki_mcp.server as server
from conftest import make_root, write_raw_page


def _fm(sources):
    return {"title": "T", "created": "2026-01-01", "updated": "2026-01-01", "sources": sources}


# ===========================================================================
# extract_typed_links — per-occurrence role classification
# ===========================================================================

def test_extract_typed_links_marks_attribution_and_ordinary_occurrences():
    prose = 'See [[foo]] for context.\n\n> "exact words" ([[bar]])\n'
    typed = wg.extract_typed_links(prose)
    assert ("foo", False) in typed
    assert ("bar", True) in typed


def test_extract_typed_links_ignores_fenced_and_inline_code():
    prose = (
        "Normal [[foo]] link.\n\n"
        "```\n[[fenced-link]]\n```\n\n"
        "Inline `[[inline-code-link]]` code.\n"
    )
    targets = [t for t, _is_attr in wg.extract_typed_links(prose)]
    assert targets == ["foo"]


# ===========================================================================
# Page.attribution_only_keys — per-target rollup (mixed role wins conceptual)
# ===========================================================================

def test_attribution_only_keys_pure_attribution_target():
    text = ("---\ntitle: X\ncreated: '2026-01-01'\nupdated: '2026-01-01'\n"
            "sources: [archive/x.md]\n---\n\n> \"exact words\" ([[bar]])\n")
    p = wg.parse_page(text, slug="x", rel_path="x.md")
    assert p.attribution_only_keys == frozenset({"bar"})


def test_attribution_only_keys_excludes_mixed_role_target():
    """A target linked BOTH as a quote-pin attribution AND as ordinary
    prose is NOT attribution-only — the ordinary occurrence wins, per the
    M1 plan's explicit call-out."""
    text = ("---\ntitle: X\ncreated: '2026-01-01'\nupdated: '2026-01-01'\n"
            "sources: [archive/x.md]\n---\n\n"
            "Compare directly with [[bar]] for more.\n\n"
            "> \"exact words\" ([[bar]])\n")
    p = wg.parse_page(text, slug="x", rel_path="x.md")
    assert p.attribution_only_keys == frozenset()


# ===========================================================================
# compute_conceptual_inbound vs compute_inbound
# ===========================================================================

def test_attribution_only_link_counts_full_inbound_not_conceptual(vault):
    """Isolates exemption (a) — attribution-only — from exemption (b) —
    own-source: bar is NOT foo's declared source here, only a quote-pin
    attribution target."""
    write_raw_page(vault, "bar", _fm(["archive/bar.md"]), body="Bar prose.\n")
    write_raw_page(vault, "foo", _fm(["archive/foo.md"]), body='> "some claim" ([[bar]])\n')
    pages, _archive_files, _issues = wg.build_graph(str(vault))
    full = wg.compute_inbound(pages)
    conceptual = wg.compute_conceptual_inbound(pages)
    assert full.get("bar") == {"foo"}
    assert conceptual.get("bar", set()) == set()


def test_mixed_role_target_counts_as_conceptual_inbound(vault):
    write_raw_page(vault, "bar", _fm(["archive/bar.md"]), body="Bar prose.\n")
    write_raw_page(vault, "foo", _fm(["archive/foo.md"]),
                   body='Compare directly with [[bar]].\n\n> "some claim" ([[bar]])\n')
    pages, _archive_files, _issues = wg.build_graph(str(vault))
    conceptual = wg.compute_conceptual_inbound(pages)
    assert conceptual.get("bar") == {"foo"}


def test_own_source_link_is_provenance_not_conceptual(vault):
    """Isolates exemption (b) — own-source — from exemption (a): the link
    is ordinary prose (no quote-pin), but bar IS foo's declared source."""
    write_raw_page(vault, "bar", _fm(["archive/bar.md"]), body="Bar prose.\n")
    write_raw_page(vault, "foo", _fm(["bar"]), body="See [[bar]] for background.\n")
    pages, _archive_files, _issues = wg.build_graph(str(vault))
    full = wg.compute_inbound(pages)
    conceptual = wg.compute_conceptual_inbound(pages)
    assert full.get("bar") == {"foo"}
    assert conceptual.get("bar", set()) == set()


def test_link_to_unrelated_root_is_conceptual(vault):
    """The mirror of the previous case: bar is NOT foo's declared source
    (foo's own source is a DIFFERENT archive file) — an ordinary prose link
    to bar is a genuine conceptual relationship."""
    write_raw_page(vault, "bar", _fm(["archive/bar.md"]), body="Bar prose.\n")
    write_raw_page(vault, "foo", _fm(["archive/foo.md"]), body="Related to [[bar]].\n")
    pages, _archive_files, _issues = wg.build_graph(str(vault))
    conceptual = wg.compute_conceptual_inbound(pages)
    assert conceptual.get("bar") == {"foo"}


# ===========================================================================
# See also / reciprocity — conceptual-only
# ===========================================================================

def test_backlink_requirements_exclude_attribution_only_targets(vault):
    write_raw_page(vault, "bar", _fm(["archive/bar.md"]), body="Bar prose.\n")
    write_raw_page(vault, "foo", _fm(["archive/foo.md"]), body='> "some claim" ([[bar]])\n')
    pages, _archive_files, _issues = wg.build_graph(str(vault))
    to_backlink = wg.compute_backlink_requirements(pages)
    assert "bar" not in to_backlink


def test_backlink_requirements_include_genuine_conceptual_targets(vault):
    """Contrast case: an ordinary link to a page that's neither an
    attribution target nor the linker's own source DOES generate a
    reciprocity requirement — M1 narrows the edge set, it doesn't remove
    reciprocity itself."""
    write_raw_page(vault, "bar", _fm(["archive/bar.md"]), body="Bar prose.\n")
    write_raw_page(vault, "foo", _fm(["archive/foo.md"]), body="Related to [[bar]].\n")
    pages, _archive_files, _issues = wg.build_graph(str(vault))
    to_backlink = wg.compute_backlink_requirements(pages)
    assert to_backlink.get("bar") == {"foo"}


def test_reciprocity_does_not_backlink_attribution_only_target(vault):
    """End-to-end via the real MCP tools: housekeep()'s reciprocity pass
    must not inject a `## See also` backlink onto a page that's linked to
    ONLY via quote-pin attribution."""
    make_root(vault, "s.md",
              text="Bar prose, quoted for grounding, discussed by Foo enthusiasts.\n",
              title="Bar")
    server.mint("Foo", "bar", '> "prose, quoted for grounding" ([[bar]])')
    server.housekeep()
    bar_page = (vault / "wiki" / "bar.md").read_text()
    assert "## See also" not in bar_page


# ===========================================================================
# dense-node materialization requires conceptual inbound
# ===========================================================================

def test_dense_node_requires_conceptual_inbound_not_provenance(vault):
    """A page reachable only via quote-pin attributions from many pages must
    NOT be reported as dense — this is windmill's exact old shape (39
    quote-pin self-citations counted as '45 inbound links')."""
    write_raw_page(vault, "root", _fm(["archive/root.md"]), body="Root prose.\n")
    for i in range(wg.DENSE_INBOUND_THRESHOLD):
        write_raw_page(vault, f"citer-{i}", _fm(["root"]), body='> "root prose" ([[root]])\n')
    pages, _archive_files, _issues = wg.build_graph(str(vault))
    full = wg.compute_inbound(pages)
    conceptual = wg.compute_conceptual_inbound(pages)
    assert len(full.get("root", set())) == wg.DENSE_INBOUND_THRESHOLD
    assert len(conceptual.get("root", set())) == 0

    report = wg.scan(str(vault))
    assert "root" not in [d["page"] for d in report["issues"]["dense_nodes_without_listing"]]


# ===========================================================================
# metrics.provenance_edges
# ===========================================================================

def test_metrics_provenance_edges_present_and_correct(vault):
    write_raw_page(vault, "bar", _fm(["archive/bar.md"]), body="Bar prose.\n")
    write_raw_page(vault, "foo", _fm(["archive/foo.md"]), body='> "some claim" ([[bar]])\n')
    write_raw_page(vault, "baz", _fm(["archive/baz.md"]), body="Related to [[bar]].\n")
    report = wg.scan(str(vault))
    m = report["metrics"]
    # full inbound: bar<-foo (attribution), bar<-baz (ordinary) = 2 edges;
    # conceptual: bar<-baz only = 1 edge; provenance = 2 - 1 = 1.
    assert m["edges"] == 1
    assert m["provenance_edges"] == 1


# ===========================================================================
# windmill-shaped fixture (root + derived page pinning several quotes,
# citing root in sources) — the exact shape the M1 plan names.
# ===========================================================================

def test_windmill_shaped_quote_pins_zero_conceptual_full_inbound_not_abandoned(vault):
    """root + a SINGLE derived page ('windmill') pinning several `> "…"
    ([[root]])` quotes, with root cited in windmill's own `sources:`:
    root's conceptual inbound from windmill is 0, full inbound is 1 (per-
    LINKER, not per-occurrence — `compute_inbound` counts a linking PAGE
    once regardless of how many times it cites the same target), and root
    is NOT abandoned (a quote-pin citation legitimately counts as "worked"
    for `abandoned_ingests`, which reads the FULL graph — see wg.compute_
    inbound's docstring)."""
    write_raw_page(vault, "root", _fm(["archive/root.md"]),
                   body="Windmill root prose, quoted multiple times.\n")
    write_raw_page(vault, "windmill", _fm(["root"]), body=(
        '> "first claim" ([[root]])\n\n'
        '> "second claim" ([[root]])\n\n'
        '> "third claim" ([[root]])\n\n'
        '> "fourth claim" ([[root]])\n'
    ))
    pages, _archive_files, _issues = wg.build_graph(str(vault))
    full = wg.compute_inbound(pages)
    conceptual = wg.compute_conceptual_inbound(pages)
    assert full.get("root") == {"windmill"}
    assert conceptual.get("root", set()) == set()

    report = wg.scan(str(vault))
    assert "root" not in report["issues"]["abandoned_ingests"]
