"""ingest(): SHA dedup, atomic _inbox/->archive/ move, in-place mode, the
extraction-required gate for non-text files, root-page creation, and the
identity-by-content restructure (A1.4): already_ingested / self-heal /
empty_source, and the master-failure regression it fixes."""
from pathlib import Path

import wiki_graph as wg
import wiki_mcp.server as server
from conftest import drop_inbox, make_root, write_raw_page

# Byte-identical-duplicate fixtures need the SAME bytes both via drop_inbox
# and via direct archive/ writes, so this constant sits above the substance
# floor on its own (no conftest padding involved).
DUP_TEXT = ("the same canonical bytes shared by both copies in the dedup fixtures, "
            "written out long enough in plain prose to clear the deterministic "
            "ingest substance floor without any conftest padding at all.\n")


def test_ingest_text_creates_root_page(vault):
    drop_inbox(vault, "duckdb-paper.md", "DuckDB is an in-process analytical database.\n")
    res = server.ingest("_inbox/duckdb-paper.md", title="DuckDB Paper")
    assert res["status"] == "archived"
    assert res["slug"] == "duckdb-paper"
    assert (vault / "archive" / "duckdb-paper.md").is_file()
    assert not (vault / "_inbox" / "duckdb-paper.md").exists()
    page = (vault / "wiki" / "duckdb-paper.md").read_text()
    assert "title: DuckDB Paper" in page
    assert "archive/duckdb-paper.md" in page
    # extraction stored beside the archive
    assert (vault / "archive" / ".extracted" / "duckdb-paper.md.md").is_file()
    # log entry written
    log = (vault / "log.md").read_text()
    assert "ingest | DuckDB Paper" in log


def test_ingest_derives_title_from_filename(vault):
    drop_inbox(vault, "some-article.md", "content\n")
    res = server.ingest("_inbox/some-article.md")
    assert res["status"] == "archived"
    assert res["slug"] == "some-article"


def test_ingest_binary_requires_extracted_text(vault):
    p = vault / "_inbox" / "scan.pdf"
    p.write_bytes(b"%PDF-1.4 fake bytes")
    res = server.ingest("_inbox/scan.pdf")
    assert res["status"] == "rejected"
    assert res["reason"] == "empty_source"
    assert "extracted_text" in res["error"]
    assert res["next_action"]["tool"] == "ingest"
    # nothing moved, nothing created
    assert (vault / "_inbox" / "scan.pdf").exists()
    assert not (vault / "archive" / "scan.pdf").exists()


def test_ingest_binary_whitespace_only_extracted_text_rejected_same_as_missing(vault):
    """A non-text file with an extracted_text= that's ONLY whitespace must
    hit the SAME empty_source rejection as a missing extracted_text= —
    never the legacy generic {"status": "error"} path — with next_action
    present and the file left untouched."""
    p = vault / "_inbox" / "scan.pdf"
    p.write_bytes(b"%PDF-1.4 fake bytes")
    res = server.ingest("_inbox/scan.pdf", extracted_text="  \n")
    assert res["status"] == "rejected"
    assert res["reason"] == "empty_source"
    assert res["next_action"]["tool"] == "ingest"
    assert (vault / "_inbox" / "scan.pdf").is_file()
    assert not (vault / "archive" / "scan.pdf").exists()


def test_ingest_binary_with_extracted_text_succeeds(vault):
    p = vault / "_inbox" / "scan.pdf"
    p.write_bytes(b"%PDF-1.4 fake bytes")
    res = server.ingest("_inbox/scan.pdf", title="Scanned Report",
                         extracted_text="This report discusses DuckDB internals at length, "
                                        "covering the vectorized execution engine and the "
                                        "storage format in enough prose to clear the floor.")
    assert res["status"] == "archived"
    extraction = (vault / "archive" / ".extracted" / "scan.pdf.md").read_text()
    assert "DuckDB internals" in extraction


def test_ingest_duplicate_already_ingested_discards_inbox_copy(vault):
    drop_inbox(vault, "a.md", "same bytes\n")
    r1 = server.ingest("_inbox/a.md")
    assert r1["status"] == "archived"
    drop_inbox(vault, "b.md", "same bytes\n")  # byte-identical content, different name
    r2 = server.ingest("_inbox/b.md")
    assert r2["status"] == "already_ingested"
    assert r2["slug"] == r1["slug"]
    assert r2["archive_path"] == "archive/a.md"
    assert r2["healed"] is False
    assert r2["duplicate_roots"] == []
    assert not (vault / "_inbox" / "b.md").exists()
    assert not (vault / "archive" / "b.md").exists()


def test_ingest_self_heals_when_registered_file_missing(vault):
    """The registry-dangles case is now a REPAIR, not a dead end: the
    incoming byte-identical file is re-archived AT THE REGISTERED NAME so
    the existing root page's sources: keeps resolving."""
    drop_inbox(vault, "a.md", DUP_TEXT)
    r1 = server.ingest("_inbox/a.md")
    assert r1["status"] == "archived"
    # simulate the registered archive file having vanished by hand
    (vault / "archive" / "a.md").unlink()
    drop_inbox(vault, "b.md", DUP_TEXT)
    r2 = server.ingest("_inbox/b.md")
    assert r2["status"] == "already_ingested"
    assert r2["slug"] == r1["slug"]
    assert r2["healed"] is True
    assert r2["archive_path"] == "archive/a.md"
    # self-healed: the registered slot has bytes again, at its ORIGINAL name
    assert (vault / "archive" / "a.md").is_file()
    assert (vault / "archive" / "a.md").read_text() == DUP_TEXT
    assert not (vault / "_inbox" / "b.md").exists()


def test_ingest_in_place_duplicate_already_ingested_left_untouched(vault):
    """The in-place counterpart: two byte-identical files already both live
    under archive/ (rebuild/repair scenario). The non-registered one is
    left untouched (archive/ is immutable, nothing is ever auto-deleted) —
    and it's never mistaken for a second root, since already_ingested keys
    off content, not filename."""
    drop_inbox(vault, "a.md", DUP_TEXT)
    r1 = server.ingest("_inbox/a.md")
    assert r1["status"] == "archived"
    (vault / "archive" / "b.md").write_text(DUP_TEXT, encoding="utf-8")
    res = server.ingest("archive/b.md")
    assert res["status"] == "already_ingested"
    assert res["archive_path"] == "archive/a.md"
    assert res["healed"] is False
    # nothing removed — the in-place duplicate is still exactly there
    assert (vault / "archive" / "b.md").is_file()
    assert (vault / "archive" / "b.md").read_text() == DUP_TEXT


def test_ingest_name_collision(vault):
    (vault / "archive" / "a.md").write_text("existing different content\n", encoding="utf-8")
    drop_inbox(vault, "a.md", "totally different incoming content\n")
    res = server.ingest("_inbox/a.md")
    assert res["status"] == "name_collision"
    # archive/ is immutable — the existing file must be untouched
    assert (vault / "archive" / "a.md").read_text() == "existing different content\n"


def test_ingest_unregistered_duplicate_bytes_at_same_name_discards_inbox_copy(vault):
    """An inbox file whose bytes are byte-identical to an EXISTING but
    UNREGISTERED archive/<same-name> file (no `.sha256/` entry, e.g. a
    hand-copied file) must not strand the inbox copy — same rationale as
    the registered-duplicate discard: archive/ already holds these exact
    bytes, so the inbox copy is pure redundancy. Without this, a batch
    ingest run would reprocess the same stuck file forever."""
    (vault / "archive" / "a.md").write_text(DUP_TEXT, encoding="utf-8")
    drop_inbox(vault, "a.md", DUP_TEXT)
    res = server.ingest("_inbox/a.md")
    assert res["status"] == "archived"
    assert not (vault / "_inbox" / "a.md").exists()
    assert (vault / "archive" / "a.md").read_text() == DUP_TEXT


def test_ingest_in_place_mode_creates_root_without_moving(vault):
    """The rebuild path: file already lives under archive/."""
    (vault / "archive" / "already-there.md").write_text(
        "already archived text, sitting under archive/ from a previous life of the vault "
        "and written out long enough to clear the ingest substance floor.\n", encoding="utf-8")
    res = server.ingest("archive/already-there.md", title="Already There")
    assert res["status"] == "in_place"
    assert res["slug"] == "already-there"
    assert (vault / "wiki" / "already-there.md").is_file()


def test_ingest_in_place_idempotent_rerun_is_already_ingested(vault):
    (vault / "archive" / "x.md").write_text(
        "text of an archived source, written out long enough in ordinary prose to "
        "clear the deterministic ingest substance floor for this idempotence test.\n",
        encoding="utf-8")
    r1 = server.ingest("archive/x.md", title="X")
    assert r1["status"] == "in_place"
    r2 = server.ingest("archive/x.md", title="X")
    assert r2["status"] == "already_ingested"
    assert r2["slug"] == "x"
    assert r2["archive_path"] == "archive/x.md"
    assert r2["healed"] is False


def test_ingest_file_not_found(vault):
    res = server.ingest("_inbox/does-not-exist.md")
    assert res["status"] == "error"


def test_ingest_rejects_path_outside_managed_roots(vault):
    """ingest() must never move/rename/touch a file outside _inbox/ or
    archive/ — in particular, a LIVE wiki/*.md file must never be
    silently treated as a fresh source and OS-renamed into archive/ (which
    would delete it from wiki/)."""
    make_root(vault, "s.md", title="A Source")
    server.mint("DuckDB", "a-source", "")
    page_path = vault / "wiki" / "duckdb.md"
    before = page_path.read_text()
    res = server.ingest("wiki/duckdb.md")
    assert res["status"] == "rejected"
    assert res["reason"] == "path_outside_managed_roots"
    assert res["next_action"]["tool"] == "ingest"
    # untouched: still exists, unchanged content, never moved into archive/
    assert page_path.is_file()
    assert page_path.read_text() == before
    assert not (vault / "archive" / "duckdb.md").exists()


def test_ingest_rejects_dot_dot_escaping_path(vault):
    """A `../`-escaping relative path must resolve and be rejected the same
    way — resolution, not string-prefix matching, is what makes this safe."""
    outside = vault.parent / f"{vault.name}-outside-secret.md"
    outside.write_text("not part of this vault\n", encoding="utf-8")
    try:
        res = server.ingest(f"../{outside.name}")
        assert res["status"] == "rejected"
        assert res["reason"] == "path_outside_managed_roots"
        assert outside.is_file()
        assert outside.read_text() == "not part of this vault\n"
    finally:
        outside.unlink(missing_ok=True)


def test_ingest_failed_title_validation_leaves_no_partial_state(vault):
    """Regression: ingest() used to move the file into archive/ and
    register its hash BEFORE validating the title — so a rejected ingest
    (e.g. a malformed derived title) left a partial, silently-broken state:
    the source gone from _inbox/, no root page, and (pre-fix) nothing
    flagging the now-rootless archive file. Plan-then-apply means EVERY
    validation happens before the first mutation: the file must stay
    exactly where it was, nothing archived, no hash registered, no page."""
    p = vault / "_inbox" / "bad<title>.md"
    p.write_text(DUP_TEXT, encoding="utf-8")
    res = server.ingest("_inbox/bad<title>.md")
    assert res["status"] == "error"
    assert "title" in res["error"]
    # no partial state anywhere:
    assert p.is_file()
    assert p.read_text() == DUP_TEXT
    assert not (vault / "archive" / "bad<title>.md").exists()
    assert not any((vault / "archive" / ".sha256").iterdir()) \
        if (vault / "archive" / ".sha256").exists() else True
    assert not (vault / "archive" / ".extracted").exists()
    assert list((vault / "wiki").iterdir()) == []


def test_ingest_cyrillic_title_transliterates_to_nonempty_slug(vault):
    """A Cyrillic title must slugify to a real, non-empty, transliterated
    identity — never silently collapse to '' (which used to write
    wiki/.md, invisible to the scanner, and a log entry pointing at
    nothing: `root: [[]]`)."""
    drop_inbox(vault, "guitar.png", "raw source bytes\n")
    # a genuinely tiny image reading ("ноти" = sheet music) is the intended
    # accept_thin use: the caller looked, it's a deliberate drop.
    res = server.ingest("_inbox/guitar.png", title="Щепка", extracted_text="ноти",
                        accept_thin=True)
    assert res["status"] == "archived"
    assert res["slug"] == "shchepka"
    assert (vault / "wiki" / "shchepka.md").is_file()
    assert not (vault / "wiki" / ".md").exists()


def test_ingest_all_cjk_title_rejected_cleanly_no_partial_state(vault):
    """A title in a script this module doesn't transliterate (CJK here;
    same contract for emoji/Arabic/Hebrew-only titles) must be a clean,
    explicit rejection BEFORE any mutation (plan-then-apply: this guard
    runs before the 'APPLY' section) — never a silent `wiki/.md`
    write, no archive move, and no log entry (`root: [[]]`) pointing at
    nothing."""
    drop_inbox(vault, "doc.png", "raw source bytes\n")
    res = server.ingest("_inbox/doc.png", title="日本語",
                        extracted_text="some extracted reading of the document, long enough "
                                       "in ordinary prose to clear the substance floor so the "
                                       "slug guard is what this test actually exercises")
    assert res["status"] == "error"
    assert "empty slug" in res["error"]
    assert not (vault / "wiki" / ".md").exists()
    assert list((vault / "wiki").iterdir()) == []
    # no partial state anywhere:
    assert (vault / "_inbox" / "doc.png").is_file()
    assert not (vault / "archive" / "doc.png").exists()
    assert not (vault / "archive" / ".extracted").exists()
    log_path = vault / "log.md"
    assert not log_path.exists() or "root: [[]]" not in log_path.read_text()


def test_ingest_already_ingested_writes_no_log_entry(vault):
    """The already_ingested short-circuit returns before the log-append
    block entirely — pins the existing short-circuit behavior."""
    drop_inbox(vault, "a.md", "same bytes\n")
    server.ingest("_inbox/a.md")
    log_after_first = (vault / "log.md").read_text()
    drop_inbox(vault, "b.md", "same bytes\n")
    res = server.ingest("_inbox/b.md")
    assert res["status"] == "already_ingested"
    log_after_second = (vault / "log.md").read_text()
    assert log_after_second == log_after_first


# ===========================================================================
# already_ingested extraction-baseline self-heal (A1.4 follow-up)
# ===========================================================================

def test_ingest_already_ingested_heals_missing_extraction_baseline(vault):
    """The already_ingested terminal used to return BEFORE the extraction
    write ever ran, so a torn/missing archive/.extracted/<file>.md baseline
    could never repair itself even with the text right there in a
    byte-identical re-drop. It must now self-heal."""
    drop_inbox(vault, "a.md", DUP_TEXT)
    r1 = server.ingest("_inbox/a.md")
    assert r1["status"] == "archived"
    baseline = vault / "archive" / ".extracted" / "a.md.md"
    assert baseline.is_file()
    baseline.unlink()  # simulate a torn/missing extraction baseline
    drop_inbox(vault, "b.md", DUP_TEXT)  # byte-identical
    r2 = server.ingest("_inbox/b.md")
    assert r2["status"] == "already_ingested"
    assert r2["healed_extraction"] is True
    assert baseline.is_file()
    assert baseline.read_text() == DUP_TEXT


def test_ingest_already_ingested_does_not_overwrite_existing_extraction_baseline(vault):
    """A NON-empty existing baseline must never be clobbered by the
    self-heal — it's a repair for a HOLE, not a re-extraction."""
    drop_inbox(vault, "a.md", "Original extracted content.\n")
    server.ingest("_inbox/a.md")
    baseline = vault / "archive" / ".extracted" / "a.md.md"
    assert baseline.is_file()
    baseline.write_text("HAND-EDITED baseline, must survive.\n", encoding="utf-8")
    drop_inbox(vault, "b.md", "Original extracted content.\n")
    r2 = server.ingest("_inbox/b.md")
    assert r2["status"] == "already_ingested"
    assert r2["healed_extraction"] is False
    assert baseline.read_text() == "HAND-EDITED baseline, must survive.\n"


# ===========================================================================
# empty_source (A1.4)
# ===========================================================================

def test_ingest_rejects_zero_byte_file(vault):
    p = vault / "_inbox" / "empty.md"
    p.write_bytes(b"")
    res = server.ingest("_inbox/empty.md")
    assert res["status"] == "rejected"
    assert res["reason"] == "empty_source"
    # untouched
    assert p.is_file()
    assert not (vault / "archive" / "empty.md").exists()


def test_ingest_rejects_whitespace_only_text_file(vault):
    drop_inbox(vault, "blank.md", "   \n\n\t\n")
    res = server.ingest("_inbox/blank.md")
    assert res["status"] == "rejected"
    assert res["reason"] == "empty_source"


def test_ingest_whitespace_only_text_file_with_extracted_text_override_succeeds(vault):
    """An empty/whitespace-only RAW file can still be legitimately ingested
    if the caller supplies extracted_text= (e.g. a scanned page whose OCR
    text lives elsewhere) — empty_source only fires when there is truly
    NOTHING to archive or extract."""
    drop_inbox(vault, "blank.md", "   \n")
    res = server.ingest("_inbox/blank.md",
                        extracted_text="Real extracted content of the scanned page, long "
                                       "enough in ordinary prose to clear the deterministic "
                                       "ingest substance floor on its own.")
    assert res["status"] == "archived"


# ===========================================================================
# root-identity-by-content (A1.4) — the master-failure fix
# ===========================================================================

def test_ingest_in_place_different_title_same_archive_never_mints_second_root(vault):
    """The master-failure regression: a source file re-processed with its
    archive slot emptied (deleted by hand) and a DIFFERENT title= this
    time must NEVER mint a second root citing the same archive content —
    identity is resolved by CONTENT (SHA + registry), never by title, so
    there is no title-based L1 collision to bypass."""
    drop_inbox(vault, "source.md", "Some source content about a concept.\n")
    r1 = server.ingest("_inbox/source.md", title="Concept One")
    assert r1["status"] == "archived"
    first_slug = r1["slug"]
    # archive slot goes empty (file deleted by hand); registry entry survives
    (vault / "archive" / "source.md").unlink()
    # the SAME raw bytes, re-dropped under the SAME filename, but ingested
    # with a DIFFERENT title this time
    drop_inbox(vault, "source.md", "Some source content about a concept.\n")
    r2 = server.ingest("_inbox/source.md", title="A Totally Different Title")
    assert r2["status"] == "already_ingested"
    assert r2["slug"] == first_slug
    assert r2["healed"] is True
    # exactly ONE root page exists — never a second one under the new title
    pages, _archive_files, _listing_issues = wg.build_graph(str(vault))
    assert "a-totally-different-title" not in pages
    assert sum(1 for p in pages.values() if wg.is_root_page(p)) == 1


def test_ingest_already_ingested_echoes_derived_pages(vault):
    drop_inbox(vault, "a.md", "DuckDB is fast.\n")
    server.ingest("_inbox/a.md", title="A Source")
    server.mint("DuckDB", "a-source", "")
    drop_inbox(vault, "b.md", "DuckDB is fast.\n")
    res = server.ingest("_inbox/b.md")
    assert res["status"] == "already_ingested"
    assert res["slug"] == "a-source"
    assert "duckdb" in res["derived_pages"]
    assert "do NOT mint a second root" in res["note"]


def test_ingest_already_ingested_surfaces_existing_duplicate_roots(vault):
    """Pre-existing damage: TWO root pages already cite the same archive
    file (the master-failure shape, from before this fix landed). A
    further ingest() of that content must surface BOTH via
    duplicate_roots, never silently pick one and hide the other."""
    drop_inbox(vault, "a.md", "content\n")
    r1 = server.ingest("_inbox/a.md", title="First Root")
    assert r1["status"] == "archived"
    write_raw_page(vault, "second-root",
                   {"title": "Second Root", "created": "2026-01-01", "updated": "2026-01-01",
                    "sources": ["archive/a.md"]}, body="content\n")
    drop_inbox(vault, "c.md", "content\n")
    res = server.ingest("_inbox/c.md")
    assert res["status"] == "already_ingested"
    assert res["slug"] == "first-root"
    assert "second-root" in res["duplicate_roots"]


def test_ingest_bytes_archived_but_root_missing_remints_as_repair(vault):
    """If the archive bytes exist (registered) but the root PAGE is
    somehow missing (e.g. hand-deleted), no existing root cites archive_rel
    — ingest() falls through to a fresh title/slug mint, repairing the
    missing root rather than getting stuck."""
    (vault / "archive" / "orphan.md").write_text(
        "orphaned content of an archived source whose root page went missing, written "
        "long enough in plain prose to clear the ingest substance floor.\n", encoding="utf-8")
    res = server.ingest("archive/orphan.md", title="Orphan Repaired")
    assert res["status"] == "in_place"
    assert res["slug"] == "orphan-repaired"
    assert (vault / "wiki" / "orphan-repaired.md").is_file()


# ===========================================================================
# discovery echoes: mentioned_pages + near_matches on ingest
# ===========================================================================

def test_ingest_echoes_mentioned_pages(vault):
    """A fresh ingest whose text names an existing page must surface it via
    `mentioned_pages` — corpus discovery at the moment subjects are chosen."""
    make_root(vault, "s1.md", text="Consistent hashing is explained here in depth.\n",
              title="First Source")
    server.mint("Consistent Hashing", "first-source", "")
    res = make_root(vault, "s2.md",
                    text="Dynamo uses consistent hashing to partition its keyspace.\n",
                    title="Second Source")
    assert res["status"] == "archived"
    assert any(m["slug"] == "consistent-hashing" for m in res["mentioned_pages"])


def test_ingest_echoes_near_matches_for_resembling_root_title(vault):
    """ingest() used to run only the L1 hard-collision check — a new root
    whose title merely RESEMBLES an existing page had no signal at all (the
    silent root/concept-overlap gap)."""
    make_root(vault, "s1.md", text="DuckDB is an in-process analytical database.\n",
              title="First Source")
    server.mint("DuckDB", "first-source", "")
    res = make_root(vault, "s2.md", text="More notes about that same database.\n",
                    title="DuckDB Notes")
    assert res["status"] == "archived"
    assert any(m["slug"] == "duckdb" for m in res["near_matches"])


def test_ingest_already_ingested_echoes_mentioned_pages(vault):
    make_root(vault, "s1.md", text="Consistent hashing is explained here in depth.\n",
              title="First Source")
    server.mint("Consistent Hashing", "first-source", "")
    # same BYTES re-dropped under a new name -> already_ingested path
    from conftest import drop_inbox
    drop_inbox(vault, "s1-copy.md", "Consistent hashing is explained here in depth.\n")
    res = server.ingest("_inbox/s1-copy.md")
    assert res["status"] == "already_ingested"
    assert any(m["slug"] == "consistent-hashing" for m in res["mentioned_pages"])


# ===========================================================================
# substance gate (source_substance) + archive sealing
# ===========================================================================

# Incompressible fixture: 160 chars of high-entropy base64-like text
# (measured zlib ratio 0.969 > SOURCE_RATIO_MAX). Deliberately SHORT-but-
# above-floor: that is the class the ratio gate exists for — long random
# text drifts back under 0.90 as zlib amortizes, and long hex compresses
# outright (16-symbol alphabet), so neither would make an honest fixture.
NOISE_160 = ("rTYs7gM/oxTeCSRMyGKUTMyj0Edvbe//A9JUb5FhL/vWsL1Bg1U9DmQW+ZULvTzRHhBB4oMx"
             "3PzdISBIItKYn0RYqozEnR4fBjx9i9DVbgR1F61v3BSO4aIpKRzSuopQieo3xQ2Jmsn40Uli"
             "OmA+4jD8ZlRCxkjY\n")

REPETITIVE = "spam " * 2000  # zlib ratio << SOURCE_RATIO_MIN


def test_ingest_rejects_incompressible_source(vault):
    # written directly — drop_inbox would pad it over the floor
    (vault / "_inbox" / "noise.md").write_text(NOISE_160, encoding="utf-8")
    res = server.ingest("_inbox/noise.md")
    assert res["status"] == "rejected"
    assert res["reason"] == "degenerate_source"
    assert "incompressible" in res["error"]
    assert (vault / "_inbox" / "noise.md").exists()          # left in place for parking
    assert not (vault / "archive" / "noise.md").exists()
    assert list((vault / "wiki").iterdir()) == []


def test_ingest_rejects_repetitive_source(vault):
    (vault / "_inbox" / "spam.md").write_text(REPETITIVE, encoding="utf-8")
    res = server.ingest("_inbox/spam.md")
    assert res["status"] == "rejected"
    assert res["reason"] == "degenerate_source"
    assert "repetitive" in res["error"]
    assert (vault / "_inbox" / "spam.md").exists()


def test_ingest_rejects_degenerate_extracted_text_for_media(vault):
    """The gate runs on the EFFECTIVE text — for a media file that is the
    extracted_text=, so a garbage extraction can't ride in on a valid
    binary original."""
    p = vault / "_inbox" / "img.png"
    p.write_bytes(b"\x89PNG fake image bytes")
    res = server.ingest("_inbox/img.png", title="Img", extracted_text=NOISE_160)
    assert res["status"] == "rejected"
    assert res["reason"] == "degenerate_source"
    assert p.exists()


def test_ingest_thin_source_rejected_without_accept_thin(vault):
    p = vault / "_inbox" / "bookmark.md"
    p.write_text("https://linear.app/\n", encoding="utf-8")
    res = server.ingest("_inbox/bookmark.md", title="Linear")
    assert res["status"] == "rejected"
    assert res["reason"] == "thin_source"
    assert "accept_thin" in res["next_action"]["hint"]
    assert p.exists()
    assert not (vault / "archive" / "bookmark.md").exists()


def test_ingest_thin_source_accepted_with_accept_thin(vault):
    p = vault / "_inbox" / "bookmark.md"
    p.write_text("https://linear.app/\n", encoding="utf-8")
    res = server.ingest("_inbox/bookmark.md", title="Linear", accept_thin=True)
    assert res["status"] == "archived"
    assert (vault / "archive" / "bookmark.md").is_file()


def test_ingest_gutted_pointer_stub_never_ingests(vault):
    """The exact 2026-07-11 damage shape: an 82-byte registry-pointer line.
    Under the floor it is thin — and even accept_thin must NOT matter for a
    caller who never looks, because the echo forces the look; what this
    pins is that WITHOUT accept_thin it can never become a page."""
    stub = "archive/.sha256/" + "ab" * 32 + " -\n"
    (vault / "_inbox" / "gutted.md").write_text(stub, encoding="utf-8")
    res = server.ingest("_inbox/gutted.md")
    assert res["status"] == "rejected"
    assert res["reason"] == "thin_source"
    assert list((vault / "wiki").iterdir()) == []


def test_ingest_substance_gate_runs_before_any_mutation(vault):
    """Plan-then-apply: a degenerate rejection leaves NO partial state —
    no archive move, no hash registration, no extraction baseline."""
    (vault / "_inbox" / "noise.md").write_text(NOISE_160, encoding="utf-8")
    res = server.ingest("_inbox/noise.md")
    assert res["status"] == "rejected"
    assert not (vault / "archive" / ".sha256").exists()
    assert not (vault / "archive" / ".extracted").exists()


def test_ingest_seals_archived_original_read_only(vault):
    """archive/ immutability is filesystem-enforced: the archived original
    is 0444 after ingest, so a rogue in-place overwrite (the 2026-07-11
    gutting mechanism) raises PermissionError instead of destroying it."""
    import stat
    drop_inbox(vault, "a-source.md")
    res = server.ingest("_inbox/a-source.md", title="A Source")
    assert res["status"] == "archived"
    archived = vault / "archive" / "a-source.md"
    mode = stat.S_IMODE(archived.stat().st_mode)
    assert mode == 0o444
    try:
        with open(archived, "w", encoding="utf-8"):
            pass
        raised = False
    except PermissionError:
        raised = True
    assert raised, "sealed archive original was writable"
