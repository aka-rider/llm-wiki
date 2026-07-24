"""M5: deterministic source-form classification — `wg.source_form`'s
detection table/URL-sniff, `_ensure_form_link`'s idempotent injection at
ingest()/write()/housekeep(), code-minted form pages, and the FORM_SLUGS
exemptions from the near-dupe/ungrounded-title/mint-gate checks a
code-maintained category page would otherwise trip."""
import wiki_graph as wg
import wiki_mcp.server as server
from conftest import drop_inbox, write_raw_page

PDF_TEXT = ("This report discusses DuckDB internals at length, covering the vectorized "
            "execution engine and the storage format in enough prose to clear the floor.")


# ===========================================================================
# wg.source_form — the detection table (pure function, no I/O)
# ===========================================================================

def test_source_form_extension_table():
    cases = {
        "archive/photo.png": "image-source",
        "archive/photo.JPG": "image-source",
        "archive/photo.jpeg": "image-source",
        "archive/anim.gif": "image-source",
        "archive/photo.webp": "image-source",
        "archive/icon.svg": "image-source",
        "archive/photo.heic": "image-source",
        "archive/photo.bmp": "image-source",
        "archive/photo.tiff": "image-source",
        "archive/paper.pdf": "pdf-source",
        "archive/book.epub": "book-source",
        "archive/book.mobi": "book-source",
        "archive/book.azw3": "book-source",
        "archive/clip.mp4": "video-source",
        "archive/clip.mov": "video-source",
        "archive/clip.webm": "video-source",
        "archive/clip.mkv": "video-source",
        "archive/talk.mp3": "audio-source",
        "archive/talk.m4a": "audio-source",
        "archive/talk.wav": "audio-source",
        "archive/talk.flac": "audio-source",
        "archive/talk.ogg": "audio-source",
        "archive/page.html": "webpage-source",
        "archive/page.htm": "webpage-source",
    }
    for archive_rel, expected in cases.items():
        assert wg.source_form(archive_rel) == expected, archive_rel


def test_source_form_url_sniff_video_hosts():
    for url in ("https://www.youtube.com/watch?v=abc", "https://youtu.be/abc",
                "https://vimeo.com/12345", "http://m.youtube.com/watch?v=abc"):
        assert wg.source_form("archive/note.md", url + "\n") == "video-source", url


def test_source_form_url_sniff_webpage_and_url_ext():
    assert wg.source_form("archive/note.md", "https://example.com/article\n") == "webpage-source"
    assert wg.source_form("archive/bookmark.url", "https://example.com/article\n") == "webpage-source"


def test_source_form_plain_note_is_none():
    """A plain text/markdown note — no leading bare URL — gets NO form
    classification at all: deliberately no everything-hub."""
    assert wg.source_form("archive/note.md", "Just a plain note about something.\n") is None
    assert wg.source_form("archive/note.md", "") is None


def test_source_form_url_mid_sentence_is_none():
    """A URL merely MENTIONED mid-note is not a bare-URL bookmark."""
    assert wg.source_form("archive/note.md", "See https://example.com for more.\n") is None


def test_source_form_unlisted_extension_is_none():
    assert wg.source_form("archive/data.zip") is None


# ===========================================================================
# ingest() — code-mints the form page on first classification, links every
# subsequent same-form root without re-minting
# ===========================================================================

def test_ingest_pdf_mints_form_page_with_clean_provenance(vault):
    p = vault / "_inbox" / "scan.pdf"
    p.write_bytes(b"%PDF-1.4 fake bytes")
    res = server.ingest("_inbox/scan.pdf", title="Scanned Report", extracted_text=PDF_TEXT)
    assert res["status"] == "archived"
    slug = res["slug"]

    root_text = (vault / "wiki" / f"{slug}.md").read_text()
    assert "[[pdf-source]]" in root_text
    assert "Captured as a [[pdf-source]] source." in root_text

    form_path = vault / "wiki" / "pdf-source.md"
    assert form_path.is_file()
    form_text = form_path.read_text()
    assert "title: PDF source" in form_text
    assert f"[[{slug}]]" in form_text
    assert f"sources:\n- {slug}" in form_text

    report = wg.scan(str(vault), scope=slug)
    assert report["scope"]["clean"] is True, report["scope"]["issues"]


def test_ingest_second_pdf_links_without_re_minting(vault):
    p1 = vault / "_inbox" / "scan1.pdf"
    p1.write_bytes(b"%PDF-1.4 first fake bytes")
    res1 = server.ingest("_inbox/scan1.pdf", title="First Report", extracted_text=PDF_TEXT)
    assert res1["status"] == "archived"

    p2 = vault / "_inbox" / "scan2.pdf"
    p2.write_bytes(b"%PDF-1.4 second, different fake bytes entirely")
    second_text = PDF_TEXT + " A second, differently-worded report about the same engine."
    res2 = server.ingest("_inbox/scan2.pdf", title="Second Report", extracted_text=second_text)
    assert res2["status"] == "archived"

    # exactly one pdf-source.md — the second ingest LINKED it, never re-minted
    assert sorted(vault.glob("wiki/pdf-source*.md")) == [vault / "wiki" / "pdf-source.md"]

    second_root_text = (vault / "wiki" / f"{res2['slug']}.md").read_text()
    assert "[[pdf-source]]" in second_root_text

    pages, _archive_files, _listing_issues = wg.build_graph(str(vault))
    conceptual_inbound = wg.compute_conceptual_inbound(pages)
    # both roots' [[pdf-source]] link is CONCEPTUAL (pdf-source isn't in
    # either root's own sources:, which only ever holds its archive/ path).
    assert conceptual_inbound.get("pdf-source", set()) == {res1["slug"], res2["slug"]}


# ===========================================================================
# write() — self-heals a dropped form sentence on a root page
# ===========================================================================

def test_write_reinjects_dropped_form_sentence(vault):
    p = vault / "_inbox" / "scan.pdf"
    p.write_bytes(b"%PDF-1.4 fake bytes")
    res = server.ingest("_inbox/scan.pdf", title="Scanned Report", extracted_text=PDF_TEXT)
    slug = res["slug"]
    assert "[[pdf-source]]" in (vault / "wiki" / f"{slug}.md").read_text()

    # simulate a driver rewrite that dropped the code-owned sentence
    write_res = server.write(slug, "", "A rewritten root body with no form link at all.")
    assert write_res["status"] == "written"
    assert any("form_link_restored" in c for c in write_res.get("corrected", []))

    new_text = (vault / "wiki" / f"{slug}.md").read_text()
    assert "[[pdf-source]]" in new_text
    assert "Captured as a [[pdf-source]] source." in new_text


def test_write_does_not_inject_form_link_on_non_root_page(vault):
    """write() on a page with no archive/ source at all must never invent a
    form classification out of thin air."""
    p = vault / "_inbox" / "scan.pdf"
    p.write_bytes(b"%PDF-1.4 fake bytes")
    root_res = server.ingest("_inbox/scan.pdf", title="Scanned Report", extracted_text=PDF_TEXT)
    # "DuckDB" is grounded verbatim in PDF_TEXT, so mint()'s L2 gate (hard
    # for a ROOT-sourced title) passes — this test targets write()'s
    # is_root check, not L2 grounding.
    mint_res = server.mint("DuckDB", root_res["slug"], "A concept drawn from the report.")
    assert mint_res["status"] == "minted"
    write_res = server.write("duckdb", "", "A rewritten derived-page body.")
    assert write_res["status"] == "written"
    assert not any("form_link_restored" in c for c in write_res.get("corrected", []))
    text = (vault / "wiki" / "duckdb.md").read_text()
    assert "pdf-source" not in text


# ===========================================================================
# housekeep() — migration path for a root that predates M5
# ===========================================================================

def test_housekeep_migrates_pre_existing_root(vault):
    (vault / "archive" / "legacy.pdf").write_bytes(b"%PDF-1.4 legacy pdf bytes")
    write_raw_page(
        vault, "legacy-root",
        {"title": "Legacy Root", "created": "2026-01-01", "updated": "2026-01-01",
         "sources": ["archive/legacy.pdf"]},
        body="Legacy content with no form link at all.\n")

    assert not (vault / "wiki" / "pdf-source.md").exists()
    res = server.housekeep()
    assert res["form_pages_created"] >= 1
    assert res["form_links_injected"] >= 1

    assert (vault / "wiki" / "pdf-source.md").is_file()
    legacy_text = (vault / "wiki" / "legacy-root.md").read_text()
    assert "[[pdf-source]]" in legacy_text

    # idempotent: a second run does nothing further
    res2 = server.housekeep()
    assert res2["form_pages_created"] == 0
    assert res2["form_links_injected"] == 0


# ===========================================================================
# FORM_SLUGS exemptions — near-dupe/mint-gate/ungrounded-titles
# ===========================================================================

def test_mint_video_concept_not_blocked_by_video_source(vault):
    text = ("https://youtu.be/dQw4w9WgXcQ\n\n"
            "DuckDB is mentioned here purely so a later mint's L2 gate can ground against it "
            "in this same fixture, well past the ingest substance floor.\n")
    drop_inbox(vault, "clip.md", text)
    # Titled to avoid ALSO token-prefix-colliding with "video" itself (a
    # title like "Video Clip" would be a second, genuine near-dupe
    # candidate unrelated to the FORM_SLUGS exemption this test targets).
    ingest_res = server.ingest("_inbox/clip.md", title="Some Clip")
    assert ingest_res["status"] == "archived"
    assert (vault / "wiki" / "video-source.md").is_file()

    # "DuckDB" is grounded verbatim in the extraction above, so mint()'s L2
    # gate (hard for a ROOT-sourced title) passes — this helper page exists
    # purely to give the real test target (below) a DERIVED, non-root
    # source, so ITS OWN L2 check is a soft flag, never a hard gate; this
    # test is about the near-dupe exemption specifically.
    helper = server.mint("DuckDB", ingest_res["slug"], "General discussion of media.")
    assert helper["status"] == "minted"

    video_res = server.mint("Video", "duckdb", "Video is a visual medium discussed broadly.")
    assert video_res["status"] == "minted"
    assert video_res["slug"] == "video"


def test_form_pages_absent_from_ungrounded_titles(vault):
    drop_inbox(vault, "clip.md", "https://youtu.be/dQw4w9WgXcQ\n")
    server.ingest("_inbox/clip.md", title="Video Clip")
    report = wg.scan(str(vault))
    flagged = {it["page"] for it in report["issues"]["ungrounded_titles"]}
    assert "video-source" not in flagged
