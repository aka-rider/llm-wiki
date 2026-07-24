"""
wiki_mcp/server.py — the `wiki` MCP server, post-refactor ("pages + links,
nothing else"). Six tools, flat string arguments, deterministic call-healing.

The only entities are PAGE and LINK. A tag is a linked sentence. An author is
a linked sentence. A hub is a dense node in the link graph whose listing
section this code materializes. The page namespace IS the vocabulary —
`find()` is the one identity resolver, and every alias is a redirect page
(the same mechanism `merge()` uses for a demoted duplicate).

Every tool consumes/produces `wiki_graph.Page` — the one typed model shared
with the scanner. `wiki_graph.parse_page()`/`render_page()` are the ONLY two
functions that touch the on-disk format; this module never hand-assembles
frontmatter or managed sections itself.

Tool surface:
  ingest(path, title="", extracted_text="")   — archive a raw source, mint its root page
  find(name)                                   — the ONE identity resolver
  mint(title, source, body)                    — create a page (hard L1/L2/near-dupe/quote gates)
  write(page, source, body)                     — rewrite an existing page wholesale
  merge(loser, survivor)                        — fold a duplicate into its survivor
  housekeep(scope="")                           — index, reciprocity, dense nodes, judgment queue

Every tool follows the same three-way call-healing rule (see _heal_links /
CorrectionLog below): (a) an unambiguous fix is applied and echoed as
`corrected`; (b) genuine ambiguity is rejected with `candidates`; (c) a
parameter is never silently dropped. Every REJECTION additionally carries a
`next_action: {tool, hint}` (see `_rejected`) — a human string naming which
of the 6 tools to call next and how, so the prompt driving this server never
has to re-derive that from a `reason` code.
"""

import datetime
import difflib
import hashlib
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

# __file__ = .claude/lib/wiki_mcp/wiki_mcp/server.py
# parents[2]  = .claude/lib
_LIB = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_LIB))
import wiki_graph as wg

from wiki_mcp import retrieval as rs

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("wiki")


# ===========================================================================
# vault / filesystem plumbing
# ===========================================================================

def _vault_root() -> Path | None:
    for c in (os.environ.get("WIKI_ROOT"), str(_LIB.parents[1]), os.getcwd()):
        if c and (Path(c) / "wiki").is_dir():
            return Path(c)
    return None


def _today() -> str:
    return datetime.date.today().isoformat()


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, str(path))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _pages_dir(root: Path) -> Path:
    return root / "wiki"


_INDEX_SUMMARY_LIMIT = 160


def _truncate_summary(s: str, limit: int = _INDEX_SUMMARY_LIMIT) -> str:
    """Truncate `s` to at most `limit` chars for one `index.md` line, cutting
    at the last word boundary (never mid-word) and appending a single '…' —
    left byte-for-byte untouched (no ellipsis added) when `s` already fits."""
    if len(s) <= limit:
        return s
    cut = s.rfind(" ", 0, limit)
    if cut <= 0:  # no space at all before `limit` — nothing to break on
        cut = limit
    return s[:cut].rstrip() + "…"


# ===========================================================================
# rejection chokepoint (A2.3) — the ONE constructor for every
# {"status": "rejected", ...} return
# ===========================================================================

def _rejected(reason: str, error: str, *, tool: str, hint: str = "", **extra) -> dict:
    """The ONE constructor for every rejection this server returns. Always
    attaches `next_action: {tool, hint}` — `tool` names which of the 6
    `mcp__wiki__*` tools to call next, `hint` is a short HUMAN string (never
    machine-executable args — over-structuring this would invite blind
    execution of a plan this code never validated). Defaults `hint` to
    `error` itself, since every rejection's `error` message here is already
    written to be self-sufficient (names the fix, not just the symptom) —
    lets the calling prompt drop its own per-reason triage tables and just
    follow `next_action`."""
    result = {"status": "rejected", "reason": reason, "error": error}
    result.update(extra)
    result["next_action"] = {"tool": tool, "hint": hint or error}
    return result


# ===========================================================================
# repository layer (M3, D4/D4c) — the store is a self-validating CACHE over
# the on-disk vault, never a second source of truth. Every tool's page load
# goes through `_pages()`, which always reads disk fresh (D4: "disk always
# wins") and then read-repairs the store to match. When the store can't be
# opened at all (unwritable filesystem, etc.) every read still works —
# repository features degrade, reads never block.
# ===========================================================================

def _store(root: Path):
    """Open (or create) this vault's two-DB `RetrievalStore` sidecar — the
    repository layer's ONE entry point. Returns `None` on ANY failure
    (permissions, a corrupt DB file, ...) rather than raising, so every
    caller's `if store is not None:` guard is the ONE place "repository
    features degrade, reads never block" (D4) actually lives."""
    try:
        return rs.RetrievalStore(root)
    except Exception:
        return None


def _backend_or_none(root: Path):
    """The ONE place a tool decides whether embedding work can run RIGHT
    NOW: `rs.embedding_available` is a cheap presence check (stub: always;
    real backend: only once `.wiki/models/` actually has the pinned files
    — never a full ONNX session load just to ask "is it there"). `None`
    means "skip this echo/step, degrade gracefully" — `ingest()`'s own
    hard-fail is a SEPARATE, earlier check with its own rejection message,
    not routed through this helper."""
    if not rs.embedding_available(root):
        return None
    return rs.backend_from_env(root)


def _reseal_archive(root: Path) -> int:
    """chmod 0444 any writable file directly under `archive/` (critic R5)
    — idempotent, filesystem-only, always attempted regardless of whether
    the store could open. git checkout drops the 0444 bit (it only tracks
    the execute bit), so a fresh clone's archive is unsealed until
    something re-seals it; running this at the top of EVERY tool call
    (via `_pages()`) means that "something" is simply the first tool call,
    not a housekeep() someone has to remember to run. Returns the count
    re-sealed; best-effort — a filesystem that refuses chmod is never a
    reason to fail the surrounding tool call."""
    archive_dir = root / "archive"
    if not archive_dir.is_dir():
        return 0
    resealed = 0
    for entry in archive_dir.iterdir():
        if entry.name.startswith(".") or not entry.is_file():
            continue
        try:
            if (entry.stat().st_mode & 0o777) != 0o444:
                os.chmod(entry, 0o444)
                resealed += 1
        except OSError:
            continue
    return resealed


def _repo_sweep(root: Path, pages: dict, store) -> dict:
    """The read-repair sweep (D4): validate every on-disk page's stat
    triple against `cache.db`, repair whatever moved (mismatch -> re-hash;
    hash unchanged -> refresh validators only; hash changed -> upsert +
    the page's embedding falls into `pending_embeddings` for something
    else to pick up — critic R3, NO embedding call ever happens in this
    sweep), and reconcile `stat_cache` with the CURRENT directory listing
    (a slug no longer in `pages` had its file deleted -> `remove_slug`).
    Finishes by pruning any verdict OR unfiled-category-ack whose stored
    hash no longer matches a LIVE page (Ship-of-Theseus invalidation) —
    M4: both prune calls feed `pending_rejudge` (see `rs.mark_rejudge`) for
    any slug that's still live under a NEW hash, which is what makes the
    `rewritten_page` queue kind fire only for an actual rewrite, never a
    fresh mint. Cheap: stat + indexed lookups only — this is the
    ~10-20ms-for-the-whole-vault path D4 promises, never a rehash unless
    the stat triple itself moved.
    Returns `{repaired, verdicts_pruned}` for housekeep()'s `retrieval`
    echo (`verdicts_pruned` counts BOTH tables' pruned rows — the response
    field predates M4's unfiled_acks table and CONVENTIONS never named a
    separate counter for it); every OTHER caller (`_pages()`) discards
    this return value — the sweep's side effects on `store` are what they
    actually want.

    Redirect pages are skipped here EXACTLY like corrupt ones — a redirect
    isn't real content (`_write_through` removes it from the store on
    write, see its docstring); skipping it here too means a redirect's
    slug is absent from `hashes` below, so the "remove deleted/no-longer-
    tracked slugs" step just below naturally re-purges it if some earlier
    pre-M3 state (or a hand-edit) left it in `stat_cache` — the sweep and
    write-through can never disagree on "does this slug belong in the
    store"."""
    repaired = 0
    hashes = {}
    for slug, p in pages.items():
        if p.corrupt or p.redirect:
            continue
        path = _pages_dir(root) / p.rel_path
        try:
            v = rs.validate(store, slug, path, p.title, p.prose)
        except OSError:
            continue
        hashes[slug] = v["content_hash"]
        if not v["fresh"]:
            rs.upsert_page(store, slug, path, p.title, p.prose)
            if v["changed"]:
                repaired += 1
    cached_slugs = {row[0] for row in store.cache.execute("SELECT slug FROM stat_cache").fetchall()}
    for stale_slug in cached_slugs - set(hashes):
        rs.remove_slug(store, stale_slug)
    pruned = rs.prune_stale_verdicts(store, hashes) + rs.prune_stale_unfiled_acks(store, hashes)
    return {"repaired": repaired, "verdicts_pruned": pruned}


def _load_with_sweep(root: Path, store):
    """Disk-truth page load (`wg.build_graph`) + this call's read-repair
    sweep, given an ALREADY-OPEN `store` (or `None` — sweep skipped,
    stats zeroed). Shared by `_pages()` (a throwaway store, stats
    discarded — every ordinary tool call) and `housekeep()` (its own
    long-lived store, reused across its several internal snapshots so it
    can accumulate accurate `repaired`/`verdicts_pruned` totals for its
    `retrieval` echo instead of paying for — and discarding — a second
    connection each time)."""
    pages, _archive_files, _listing_issues = wg.build_graph(str(root))
    stats = _repo_sweep(root, pages, store) if store is not None else {"repaired": 0, "verdicts_pruned": 0}
    return pages, stats


def _pages(root: Path, store=None) -> dict:
    """Repository-layer page load (M3): always builds the graph fresh from
    disk (disk always wins — D4), re-seals `archive/` (critic R5), and
    read-repairs the store to match. `store=None` (every call site that
    doesn't otherwise need one) opens a throwaway `RetrievalStore` for
    just this sweep and closes it before returning; a call site that
    already holds one open (mint/write/merge/ingest/housekeep, for
    write-through) passes it through instead of paying for a second
    connection. Returns the `pages` dict only — sweep stats are `_load_
    with_sweep`'s concern, needed only by `housekeep()`'s echo."""
    _reseal_archive(root)
    if store is not None:
        pages, _stats = _load_with_sweep(root, store)
        return pages
    throwaway = _store(root)
    try:
        pages, _stats = _load_with_sweep(root, throwaway)
    finally:
        if throwaway is not None:
            throwaway.close()
    return pages


def _pages_meta(pages: dict, extra: "wg.Page | None" = None) -> dict:
    """`{slug: {title, content_hash, summary}}` for every non-redirect page
    in `pages` (plus `extra`, a freshly-built in-memory Page not yet in
    `pages` — mint()/write()'s own just-written page) — the ONE shape
    `related_for_page`/`related_for_text`/`semantic_candidates` all
    consume. `content_hash` is computed HERE as a pure function
    (`rs.content_hash`, no disk/DB I/O) rather than read back from
    `stat_cache` — it's guaranteed to match whatever `embed_pending` just
    stored under, since both call the exact same function on the exact
    same (title, prose)."""
    all_pages = dict(pages)
    if extra is not None:
        all_pages[extra.slug] = extra
    meta = {}
    for slug, p in all_pages.items():
        if p.redirect:
            continue
        meta[slug] = {
            "title": p.title,
            "content_hash": rs.content_hash(p.title, p.prose),
            "summary": wg.page_summary(p),
        }
    return meta


def _merge_semantic(existing: list, semantic: list) -> list:
    """Append `semantic` candidates not already present (by slug) in
    `existing`, preserving `existing`'s own order/content byte-for-byte —
    the ONE merge chokepoint `find()`'s candidate list and `mint()`'s
    `near_matches` both use, so "additive, existing entries unchanged"
    (the interface contract's exact phrase) is enforced in one place
    instead of re-derived at each call site."""
    have = {c["slug"] for c in existing}
    return existing + [c for c in semantic if c["slug"] not in have]


_RELATED_PAGES_HINT = (
    "These are semantically related pages from the retrieval index — not yet linked. If one "
    "genuinely shares a concept with what you just wrote (not just superficially similar wording), "
    "call mcp__wiki__write(page=\"{slug}\") to add a [[link]] and a one-sentence claim naming the "
    "shared concept; if only superficially similar, leave it — it resurfaces durably in lint's "
    "unlinked_neighbors queue, so skipping here never loses it.")


def _drop_self_citation(slug: str, sources: list) -> tuple:
    """Filter `slug` out of `sources` — a page can never cite itself.
    Returns `(filtered, dropped)`. This is the ONE chokepoint every write
    path funnels through (directly here, or via `_build_page` below, which
    every caller — mint/write/merge/ingest/housekeep — already routes
    through) so a self-citation cannot reach disk no matter which tool
    wrote it; `write()` additionally uses the `dropped` flag to ECHO the
    correction (see its docstring)."""
    filtered = [s for s in sources if str(s) != slug]
    return filtered, len(filtered) != len(sources)


def _build_page(slug: str, rel_path: str, title: str, created: str, updated: str,
                sources: list, prose: str, base_meta: dict | None = None) -> wg.Page:
    """Construct a fresh in-memory content Page — the shared assembly point
    for mint/write/merge/ingest/housekeep, all of which then render via
    `wg.render_page` (the ONE writer of the on-disk format).

    The four canonical frontmatter fields (title/created/updated/sources)
    always come from the explicit arguments; `sources` is passed through
    `_drop_self_citation` here — the CHOKEPOINT (A1.1) that makes a
    self-citation structurally impossible to write, regardless of which
    caller forgot to check for one upstream. `base_meta`, when given (a
    rewrite of an EXISTING page), carries forward any OTHER frontmatter keys
    that page already had — anything beyond the canonical four, e.g. a
    hand-added Obsidian field — so a rewrite never silently destroys them
    (`wg.render_page` re-emits them after the canonical block). A brand-new
    page (mint/ingest) passes no `base_meta`.

    `attribution_only_keys` (M1 edge typing) is computed HERE from `prose`
    too, via `wg.compute_attribution_only_keys` — the same call `parse_page`
    makes for an on-disk page — so a freshly-built, not-yet-written Page
    this call returns already carries the correct field for `_managed_
    backlinks`/`housekeep()`'s conceptual-inbound computation to read;
    leaving it at the `Page` dataclass's empty-frozenset default would
    silently treat every quote-pin attribution in THIS page's own new prose
    as conceptual for the rest of this same call."""
    sources, _dropped = _drop_self_citation(slug, sources)
    meta = {"title": title, "created": created, "updated": updated, "sources": list(sources)}
    if base_meta:
        for k, v in base_meta.items():
            if k not in ("title", "created", "updated", "sources"):
                meta[k] = v
    return wg.Page(slug=slug, rel_path=rel_path, meta=meta,
                   prose=prose, prose_links=tuple(wg.extract_links(prose)), redirect=None,
                   attribution_only_keys=wg.compute_attribution_only_keys(prose))


# ===========================================================================
# M5 (D6) — deterministic source-form classification. The form is derived,
# never stored: `_root_form_slug` recomputes it fresh every call from the
# root's declared archive source + that source's extraction HEAD (DB-first
# via `wg.load_extraction_text`), and `_ensure_form_link` idempotently
# stamps the one code-owned sentence that carries it onto the root's prose.
# Three call sites, one chokepoint each: `ingest()`'s root mint (which also
# code-mints the form page itself if this is its first member), `write()`'s
# self-heal when the target is a root (re-injects a driver-dropped
# sentence, never mints), and `housekeep()`'s render-loop migration pass
# (mints AND re-injects, across every existing root — see its own comment).
# ===========================================================================

_FORM_HEAD_BYTES = 2048  # "first ~2KB of the extraction" per the M5 plan —
# plenty to catch a bare leading URL; a full-extraction read isn't needed
# just to sniff the first non-blank line.

_FORM_TITLES = {
    "image-source": "Image source",
    "video-source": "Video source",
    "audio-source": "Audio source",
    "pdf-source": "PDF source",
    "book-source": "Book source",
    "webpage-source": "Webpage source",
}


def _ensure_form_link(prose: str, form_slug: str) -> tuple:
    """Idempotently append the code-owned sentence `Captured as a
    [[<form_slug>]] source.` to `prose` iff `form_slug` is not already
    among `prose`'s own `[[link]]` targets — never duplicates, never edits
    any other text (a driver that rewrote the rest of the root's prose but
    kept — or re-typed — this exact link is left alone; only its ABSENCE
    triggers an append). The link is written with its already-canonical
    slug and deliberately bypasses `_heal_links`: the form page may not
    exist yet at `write()`'s self-heal site (only `ingest()`/`housekeep()`
    ever create it — see `_ensure_form_page`), and downgrading an
    unresolved form link to plain text would silently un-classify the root.
    Returns `(new_prose, injected: bool)`."""
    out_keys = {wg.link_target_key(t) for t in wg.extract_links(prose)}
    if form_slug in out_keys:
        return prose, False
    sentence = f"Captured as a [[{form_slug}]] source."
    new_prose = prose.rstrip("\n") + "\n\n" + sentence if prose.strip() else sentence
    return new_prose, True


def _root_form_slug(root: Path, sources: list):
    """The `wg.FORM_SLUGS` member `sources` (a root/root-to-be's own
    `sources:` list) classifies as, or `None` — the ONE place a root's form
    is derived, shared by `ingest()`, `write()`, and `housekeep()`'s
    migration pass so the three can never disagree. Finds the first
    `archive/`-prefixed entry (a root has exactly one in practice; `write()`
    can only ever ADD page-slug sources via `source=`, never a second
    archive path), loads its extraction text HEAD via the DB-first `wg.
    load_extraction_text` (never a raw filesystem read — this must see
    whatever `ingest()`'s own dual-write just persisted, in the SAME call,
    for a fresh root), and classifies via `wg.source_form`. No archive
    source at all (a derived, non-root page) -> `None`, same as an
    unclassifiable form."""
    archive_rel = next((s for s in sources if str(s).startswith(wg.ARCHIVE_PREFIX)), None)
    if not archive_rel:
        return None
    text = wg.load_extraction_text(root, archive_rel) or ""
    return wg.source_form(archive_rel, text[:_FORM_HEAD_BYTES])


def _ensure_form_page(root: Path, pages: dict, store, form_slug: str, member_slug: str):
    """Code-mint `form_slug`'s page directly via `_build_page`/`_write_page`
    — no LLM gates, exactly like `ingest()`'s own root mint — iff it
    doesn't already exist in `pages`. `sources: [member_slug]` so
    provenance terminates in `archive/` through the member root being
    classified (no scanner special case needed — `root_ancestor_texts`
    already walks a page-slug source transitively); a single-line,
    code-maintained body making ONE link back to `member_slug` (the
    `## Sources`-restated link that `wg.linkless_pages`/`wg.ungrounded_
    titles` both exempt every `FORM_SLUGS` page from — see their own
    comments in `wiki_graph.py`).

    Called only from `ingest()`'s root mint and `housekeep()`'s render-loop
    migration pass (M5 point 3) — `write()`'s self-heal only ever restores
    a dropped LINK on an already-classified root, it never mints; by the
    time any root can reach `write()`, either `ingest()` or a prior
    `housekeep()` has already created every form page in use.

    Returns the newly-written `wg.Page`, or `None` if `form_slug` already
    existed (nothing to do — the caller's own "created" counter should not
    increment)."""
    if form_slug in pages:
        return None
    title = _FORM_TITLES.get(form_slug, form_slug.replace("-", " ").capitalize())
    today = _today()
    kind = form_slug[:-len("-source")] if form_slug.endswith("-source") else form_slug
    body = (f"Source-form category (code-maintained): sources whose archived original is a "
            f"{kind}. First member: [[{member_slug}]].")
    page = _build_page(form_slug, f"{form_slug}.md", title, today, today, [member_slug], body)
    return _write_page(root, page, store=store)


def _write_through(store, slug: str, rel_path: str, path: Path, text: str) -> None:
    """The repository-layer half of a page write (M3) — factored out of
    `_write_page` so a caller that already rendered the page text and
    compared it byte-for-byte BEFORE deciding whether to write at all
    (housekeep()'s two mechanical passes, which must not double-render
    just to reach `_write_page`'s own internal render) can call this
    directly right after its own `_atomic_write`.

    Takes the EXACT `text` just written to `path` — NEVER a pre-render
    in-memory `Page`'s own `.title`/`.prose`: `wg.render_page`/`wg.
    parse_page` are not byte-for-byte idempotent on prose whitespace (a
    render-then-reparse round-trip can reshape leading/trailing blank
    lines), so hashing the in-memory object here would store a hash the
    VERY NEXT read-repair sweep — which always hashes what `parse_page`
    recovers from DISK, per `_repo_sweep` — would immediately see as
    "changed", triggering a spurious re-embed and verdict-prune on every
    single page, forever. Re-parsing `text` itself instead guarantees this
    call's stored hash matches what the next sweep independently computes
    — write-through and read-repair can never disagree on what "this
    page's content" means.

    A CONTENT page is upserted (stat+hash+FTS rows; `embed_pending` picks
    up the embedding later, outside this write — critic R3); a REDIRECT
    page instead has its slug's cache/FTS/embedding rows REMOVED — a
    redirect isn't real content, so `merge()`'s loser, the pure alias-
    registration branch, and housekeep's own redirect-chain collapse all
    reach the same repository state a deleted slug would, and a demoted
    page's stale vector never keeps surfacing it in relatedness ranking.
    `store=None` is a silent no-op (D4: reads/writes degrade, never
    block); any OTHER repository-layer failure here is swallowed too —
    the file write already succeeded and must never be undone by a
    cache-layer problem."""
    if store is None:
        return
    try:
        disk_page = wg.parse_page(text, slug=slug, rel_path=rel_path)
        if disk_page.redirect:
            rs.remove_slug(store, slug)
            rs.remove_embeddings(store, slug)
        else:
            rs.upsert_page(store, slug, path, disk_page.title, disk_page.prose)
    except Exception:
        pass


def _write_page(root: Path, page: wg.Page, *, extra_see_also=frozenset(), referenced_by=None,
                store=None) -> wg.Page:
    """The ONE writer of a page to disk — every mint/write/merge/ingest
    write funnels through here (housekeep's two mechanical passes render
    for a byte-comparison first and call `_write_through` directly
    instead — see its docstring). Write-through (M3): `store`, when
    given, gets the SAME write recorded via `_write_through` in this same
    call, so the repository layer never observes a page write it didn't
    also see.

    Returns the DISK-TRUTH `Page` (re-parsed from the exact bytes just
    written), NOT the `page` argument — a caller that goes on to build
    `_pages_meta`/`embed_pending` input for THIS same page (mint()/
    write()'s own `related_pages` echo) must use this return value, never
    the pre-render `page` it passed in: `render_page`/`parse_page` aren't
    byte-for-byte idempotent on prose whitespace (see `_write_through`'s
    docstring), so hashing the pre-render object would compute a
    DIFFERENT content_hash than the one `_write_through` just stored the
    embedding under — a guaranteed cache miss on the very echo this
    write-through exists to make free."""
    path = _pages_dir(root) / page.rel_path
    text = wg.render_page(page, extra_see_also=extra_see_also, referenced_by=referenced_by)
    _atomic_write(path, text)
    _write_through(store, page.slug, page.rel_path, path, text)
    return wg.parse_page(text, slug=page.slug, rel_path=page.rel_path)


def _managed_backlinks(pages: dict, new_page: wg.Page):
    """What `extra_see_also`/`referenced_by` does this ONE freshly-built
    page (`new_page` — not yet written to disk) need, so `write()`/`merge()`
    render EXACTLY the managed sections the next whole-vault `housekeep()`
    run would? Without this, a page that housekeep() had previously
    materialized a reciprocity backlink or a `## Referenced by` listing onto
    would silently lose it the moment ANY `write()`/`merge()` call touched
    that page again — both managed sections are recomputed fresh on every
    render (never round-tripped, see `render_page`), so a caller that omits
    them isn't "leaving them alone", it's actively erasing them.

    `pages` is the pre-write snapshot for every OTHER page; `new_page`
    stands in for its own (stale, pre-edit) entry in that snapshot so the
    reciprocity check in `compute_backlink_requirements` sees THIS page's
    NEW out-links (e.g. "does the target already link back to me in my new
    prose?"), not the on-disk-before-this-write ones.

    Deliberately single-page: only the page actually being written gets its
    OWN managed sections recomputed here — this never cascades into
    recomputing any OTHER page's `## See also`/`## Referenced by` (that
    whole-vault pass stays `housekeep()`'s job). That's safe because managed
    sections are stripped at parse time and never become real graph edges
    (see `render_page`'s docstring) — a backlink this call injects into
    `new_page` cannot itself trigger some THIRD page needing to react.

    M1 (edge typing): `referenced_by` (dense-node materialization) reads
    `wg.compute_conceptual_inbound`, not `wg.compute_inbound` — a page dense
    only on quote-pin self-citations must not materialize a `## Referenced
    by` listing; `compute_backlink_requirements` is already conceptual-only
    internally (see its own docstring)."""
    calc_pages = dict(pages)
    calc_pages[new_page.slug] = new_page
    to_backlink = wg.compute_backlink_requirements(calc_pages)
    extra_see_also = to_backlink.get(new_page.slug, set())
    conceptual_inbound = wg.compute_conceptual_inbound(calc_pages)
    linkers = conceptual_inbound.get(new_page.slug, set())
    referenced_by = sorted(linkers) if len(linkers) >= wg.DENSE_INBOUND_THRESHOLD else None
    return extra_see_also, referenced_by


def _existing_see_also_targets(old_text: str) -> set:
    """Best-effort extraction of the slugs already listed under an OLD
    on-disk page's OWN rendered `## See also` section (if it has one) —
    used only so `housekeep()`'s `reciprocity_added` counter doesn't
    re-count a backlink that was already materialized in a PREVIOUS run,
    just because this run happens to rewrite the page for some unrelated
    reason (see the call site)."""
    if "## See also" not in old_text:
        return set()
    section = old_text.split("## See also", 1)[1]
    section = section.split("## Referenced by", 1)[0]
    return {wg.link_target_key(m) for m in wg.WIKILINK_RE.findall(section)}


def _all_slugs(pages: dict):
    return sorted(pages)


def _candidates(pages: dict, key: str, n: int = 5):
    """Ranked candidate suggestions for a name that didn't resolve.
    Token-prefix matches (A1.2's near-dupe primitive: `key` is a qualifier-
    variant of an existing slug, or vice versa) rank FIRST — recall for
    plain substring/close matches is already covered by `close`/`sub`
    below, so promoting token-prefix hits to the front surfaces the most
    LIKELY intended target first."""
    slugs = _all_slugs(pages)
    token_pref = [s for s in slugs if wg.token_prefix_pair(key, s)]
    close = difflib.get_close_matches(key, slugs, n=n, cutoff=0.6)
    sub = [s for s in slugs if (key in s or s in key) and s not in close]
    combined = list(dict.fromkeys(token_pref + close + sub))[:n]
    return [{"slug": s, "title": pages[s].title} for s in combined]


# ===========================================================================
# find() — the ONE identity resolver
# ===========================================================================

def _resolve(root: Path, pages: dict, name: str, max_hops: int = 5,
             follow_redirects: bool = True) -> dict:
    """Core resolution shared by find() and every tool's internal lookups.

    Returns a dict:
      slug        — the query's own slug (wg.slugify(name))
      found       — bool
      resolved    — canonical slug actually pointed at (only if found)
      corrected   — True if resolution required a redirect hop or an L1
                    fold-equivalence match (an unambiguous auto-fix)
      note        — human-readable explanation of what happened
      candidates  — near-match suggestions (only when not found)

    `follow_redirects=False` (write()'s own `page=` resolution only — see
    its docstring) stops at the FIRST page the name identifies (exact slug,
    or its single L1 fold-equivalence match) without walking any further
    redirect hop — so a name that itself identifies a redirect stub
    resolves to that stub, not to the page it points at. Every other
    consumer (find(), _heal_links() for [[links]] inside prose, merge()'s
    survivor lookup) keeps the default auto-following behavior.
    """
    key = wg.slugify(str(name))
    if not key:
        return {"slug": key, "found": False, "candidates": [],
                "note": "empty name"}

    if key in pages:
        cur = wg.resolve_redirect(pages, key, max_hops=max_hops) if follow_redirects else key
        corrected = cur != key
        note = f"redirect -> [[{cur}]]" if corrected else "exact match"
        return {"slug": key, "found": True, "resolved": cur,
                "corrected": corrected, "note": note, "candidates": []}

    # L1 fold-equivalence: "Duck DB" / "duck-db" / "DuckDB" all fold alike.
    # Fold the RAW name (never `key`, the already-slugified string) — see
    # `wg.identity_fold_matches`'s docstring for why folding a slug instead
    # is the `#NNN` double-identity bug.
    fold_matches = wg.identity_fold_matches(pages, name, key)
    if len(fold_matches) == 1:
        target = fold_matches[0]
        cur = wg.resolve_redirect(pages, target, max_hops=max_hops) if follow_redirects else target
        return {"slug": key, "found": True, "resolved": cur, "corrected": True,
                "note": f"normalized-equivalence match -> [[{cur}]]", "candidates": []}
    if len(fold_matches) > 1:
        return {"slug": key, "found": False,
                "candidates": [{"slug": s, "title": pages[s].title} for s in fold_matches],
                "note": "ambiguous — multiple normalized-equivalence matches"}

    return {"slug": key, "found": False,
            "candidates": _candidates(pages, key),
            "note": "no page — mint it, or pick a candidate"}


@mcp.tool()
def find(name: str) -> dict:
    """Resolve `name` to its canonical page — the ONE identity resolver.

    - Exact slug match           -> found, resolved == the page.
    - Redirect (alias) match     -> found, resolved == the redirect's target
      (corrected: true).
    - Normalized-equivalence match ("Duck DB" ~ "duckdb", case/hyphen/space
      folded) -> found, resolved == the real page (corrected: true).
    - Ambiguous or no match      -> found: false, candidates: [...] — when the
      retrieval index is live (embeddings available), this list is EXTENDED
      with semantic candidates (cosine >= the retrieval floor against the
      query text), each tagged `"via": "semantic"` and appended AFTER the
      lexical/fold candidates — additive only, never reordering what lexical
      matching already found. Omitted (list unchanged) when embeddings
      aren't available — degrade, never infer.

    Call this before writing any `[[link]]` and before minting any page.
    """
    root = _vault_root()
    if root is None:
        return {"error": "wiki/ not found; set WIKI_ROOT"}
    store = _store(root)
    try:
        pages = _pages(root, store=store)
        res = _resolve(root, pages, name)
        out = {"query": name, "slug": res["slug"], "found": res["found"],
               "candidates": res.get("candidates", []), "note": res.get("note", "")}
        if res["found"]:
            out["resolved"] = res["resolved"]
            out["path"] = f"wiki/{pages[res['resolved']].rel_path}"
            out["wikilink"] = f"[[{res['resolved']}]]"
            out["corrected"] = res.get("corrected", False)
        else:
            backend = _backend_or_none(root)
            if store is not None and backend is not None:
                pages_meta = _pages_meta(pages)
                semantic = rs.semantic_candidates(store, backend, pages_meta, name)
                out["candidates"] = _merge_semantic(out["candidates"], semantic)
        return out
    finally:
        if store is not None:
            store.close()


# ===========================================================================
# link healing — the three-way rule, shared by mint()/write()/merge()
# ===========================================================================

def _heal_links(root: Path, pages: dict, prose: str, downgrade: bool = False):
    """Resolve every `[[link]]` in `prose` (fence- AND inline-code-aware —
    a `` `[[pattern]]` `` inside inline code is literal text, never a link
    to heal or reject).

    `downgrade` (only ever set by `mint()`/`write()` — `housekeep()`/`merge()`
    keep the default `False`, see their call sites) changes what happens to
    an unresolved ORDINARY prose link: instead of rejecting the whole call,
    it's rewritten to plain text (display text kept, so `[[foo|Bar]]`
    becomes `Bar`, and a bare `[[foo]]` becomes `foo`) and echoed via the new
    `downgraded` return value — attempting a link becomes free (worst case
    it's exactly the plain text the driver would have written anyway, plus a
    suggestion), which is the actual fix for a driver that stops linking
    because a wrong guess risks losing an entire quote-pinned page.

    **Carve-out**: an unresolved quote-pin ATTRIBUTION link (`"..."
    ([[source]])` — see `wg.quote_attribution_link_spans`) is NEVER
    downgraded, `downgrade` or not — attribution is provenance (which
    source a quote claims to verify against), not navigation, so silently
    turning it into plain text would silently change what the quote claims
    to cite. An unresolved attribution always lands in `rejections`.

    Returns (new_prose, corrections, rejections, downgraded):
      corrections — list of "CORRECTED CALL: ..." strings (redirect-resolved
                    or fold-equivalence-resolved links rewritten to canonical).
      rejections  — list of {"link": raw, "candidates": [...],
                    "attribution": bool} for every link that resolves to
                    nothing AND either `downgrade` is False or it's an
                    attribution link — the WHOLE call is rejected when this
                    is non-empty (no partial page).
      downgraded  — list of {"link": raw, "kept_text": ..., "candidates": [...]}
                    for every ordinary (non-attribution) unresolved link that
                    was rewritten to plain text instead of rejecting (only
                    ever non-empty when `downgrade=True`).
    """
    corrections: list[str] = []
    rejections: list[dict] = []
    downgraded: list[dict] = []
    out_segments = []
    for linkable, text in wg.split_linkable_segments(prose):
        if not linkable:
            out_segments.append(text)
            continue

        attribution_spans = wg.quote_attribution_link_spans(text)

        def _sub(m):
            raw = m.group(1)
            target = raw.split("|", 1)[0].split("#", 1)[0]
            rest = raw[len(target):]  # preserves |display and #section
            res = _resolve(root, pages, target)
            if not res["found"]:
                is_attribution = m.span() in attribution_spans
                if downgrade and not is_attribution:
                    kept_text = raw.split("|", 1)[1] if "|" in raw else target
                    downgraded.append({"link": f"[[{raw}]]", "kept_text": kept_text,
                                        "candidates": res["candidates"]})
                    return kept_text
                rejections.append({"link": f"[[{raw}]]", "candidates": res["candidates"],
                                    "attribution": is_attribution})
                return m.group(0)
            if res["corrected"]:
                corrections.append(
                    f"CORRECTED CALL: link [[{raw}]] -> [[{res['resolved']}{rest}]] ({res['note']})")
            return f"[[{res['resolved']}{rest}]]"

        out_segments.append(wg.WIKILINK_RE.sub(_sub, text))
    return "".join(out_segments), corrections, rejections, downgraded


def _linked_slugs(prose: str) -> set:
    """Every resolved-slug target a prose body [[links]] to — used by the
    mint() near-dupe body-link escape hatch (A1.2)."""
    return {wg.link_target_key(t) for t in wg.extract_links(prose)} - {""}


# ===========================================================================
# L1 / L2 / near-dupe title gates (mint only)
# ===========================================================================

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
TITLE_MAX_LEN = wg.TITLE_MAX_LEN  # 80 — shape check shared with the scanner


def _validate_title(value, field: str = "title", max_len: int = TITLE_MAX_LEN):
    """Single clean line, no control chars / tool-debris / wikilink syntax,
    <= max_len chars. Rejected (never silently sanitized) on failure."""
    s = "" if value is None else str(value)
    if _CONTROL_CHAR_RE.search(s):
        return None, (f"{field} contains control characters or a newline — this looks like "
                       f"malformed/leaked input (e.g. tool-call debris), not a clean {field}.")
    stripped = s.strip()
    if not stripped:
        return None, f"{field} must not be empty."
    if "<" in stripped or ">" in stripped:
        return None, f"{field} contains '<' or '>' — looks like leaked tool-call/HTML debris."
    if "[[" in stripped or "]]" in stripped:
        return None, f"{field} contains '[[' or ']]' (wikilink syntax) — a {field} is plain text."
    if len(stripped) > max_len:
        return None, f"{field} exceeds {max_len} chars (got {len(stripped)}); shorten it."
    return stripped, None


# A `---` line followed (within a few lines) by a `title:` line — the shape
# of a SECOND, duplicated YAML frontmatter block pasted verbatim into a
# page's body (the `cpp.md` artifact, review-verified B5: the page's REAL
# frontmatter parses fine, so nothing upstream ever saw the second copy
# sitting in the body text). A single legitimate `---` horizontal rule in
# ordinary prose is common and harmless; one immediately followed by a
# `title:` line is not — never real content, and unambiguous enough to
# hard-reject outright rather than silently strip (silently stripping would
# risk guessing at a driver's oddly-shaped but genuine prose, exactly what
# `strip_managed_sections` deliberately never does either).
_FRONTMATTER_IN_BODY_RE = re.compile(r"^---\s*$\n(?:.*\n){0,10}?^title:\s", re.MULTILINE)


def _frontmatter_in_body(body: str) -> bool:
    """True iff `body` (the driver-submitted `body=`, AFTER `wg.strip_
    managed_sections` has already cut any real `## Sources`/`## See also`/
    `## Referenced by` section) still contains a second frontmatter-shaped
    block — see `_FRONTMATTER_IN_BODY_RE`'s comment for why this is
    checked here, hard-reject, never scrub-and-keep-going."""
    return bool(_FRONTMATTER_IN_BODY_RE.search(body or ""))


def _l1_reject(pages: dict, slug: str, title: str = ""):
    """Hard collision check. Returns a `_rejected(...)` dict or None.

    `title` is the caller's RAW title (`title_clean`, before `slugify()`
    spelled out any `#`/`+`) — passed to `wg.identity_fold_matches` so the
    fold stage below matches the same way `find()`'s does (see its
    docstring for the `#NNN` double-identity bug this avoids). Falls back
    to `slug` itself when omitted (still safe, just narrower)."""
    if slug in pages:
        target = pages[slug]
        if target.redirect:
            return _rejected(
                "l1_exists",
                f"[[{slug}]] already exists as a redirect to [[{target.redirect}]] — use write "
                f"on [[{target.redirect}]] (or write [[{slug}]] directly to revive it as its own "
                f"page).", tool="write")
        return _rejected("l1_exists", f"[[{slug}]] already exists — use write on it, not mint.",
                          tool="write")
    fold_matches = wg.identity_fold_matches(pages, title or slug, slug)
    if len(fold_matches) == 1:
        return _rejected(
            "l1_fold_collision",
            f"'{slug}' is a normalized-equivalence collision with existing [[{fold_matches[0]}]] "
            f"— use write on [[{fold_matches[0]}]].", tool="write",
            candidates=[{"slug": fold_matches[0], "title": pages[fold_matches[0]].title}])
    if len(fold_matches) > 1:
        return _rejected(
            "l1_fold_ambiguous",
            f"'{slug}' normalized-equivalence-collides with multiple existing pages; clarify "
            f"which.", tool="find",
            candidates=[{"slug": s, "title": pages[s].title} for s in fold_matches])
    return None


def _l2_check(root: Path, pages: dict, title: str, src_slug: str):
    """Scoped grounded-title gate (mint only). Returns
    (hard_reject: dict|None, soft_ungrounded: bool)."""
    src_page = pages[src_slug]
    if wg.is_root_page(src_page):
        texts = wg.root_ancestor_texts(pages, str(root), src_slug)
        if not wg.title_grounded(title, texts):
            return (_rejected(
                "l2_ungrounded_title",
                f"'{title}' does not occur in the archived source's extracted text "
                f"([[{src_slug}]]) — mint is for entities the source actually names, not "
                f"invented ones. If this is a coined CATEGORY: state it as a linked sentence at "
                f"first use on the CONCEPT page (e.g. \"DuckDB is an [[analytical-database]]\"), "
                f"call find() on that category name — if it already exists, link it, don't mint "
                f"again; if it misses, THEN mint it with source=<the concept page>, never the "
                f"root — a thin one-line body is fine for a category at birth.", tool="mint"),
                    False)
        return None, False
    # derived source: title is a model-coined abstraction — soft-flag only
    texts = wg.root_ancestor_texts(pages, str(root), src_slug)
    grounded = wg.title_grounded(title, texts) if texts else False
    return None, (not grounded)


def _token_prefix_matches(pages: dict, slug: str):
    """Every EXISTING page — content OR redirect — whose slug forms a
    token-prefix pair with `slug` (`wg.token_prefix_pair`, symmetric in
    both directions) — mint()'s near-dupe qualifier-variant gate (A1.2):
    `dbosify` vs `dbosify-postgres-considered-harmful`, in EITHER minting
    order.

    A REDIRECT candidate (e.g. a merge loser's now-abandoned alias) is
    resolved to its SURVIVOR before being reported: the near-dupe signal a
    stale alias carries belongs to whatever page actually owns that content
    now, not the redirect stub itself — so `widget-pro-max` still gets
    gated against [[gadget]] even after `widget-pro` (its literal
    token-prefix match) was `merge()`d away. Multiple aliases resolving to
    the same survivor collapse to ONE candidate; a candidate that resolves
    to nothing (a dangling redirect), to another redirect, or to `slug`
    itself is skipped — there's no live page there to gate against.

    M5 (D6): a `wg.FORM_SLUGS` candidate is skipped outright — a
    code-maintained form category ("video-source") token-prefix-collides
    with its own bare qualifier root ("video") BY CONSTRUCTION, and that
    is never a real duplicate (see `FORM_SLUGS`'s own docstring); without
    this, a genuinely new "video" CONCEPT page could never be minted once
    "video-source" exists."""
    resolved = set()
    for s, p in pages.items():
        if s == slug or s in wg.FORM_SLUGS or not wg.token_prefix_pair(slug, s):
            continue
        target = wg.resolve_redirect(pages, s) if p.redirect else s
        if not target or target == slug or target not in pages or pages[target].redirect:
            continue
        resolved.add(target)
    return sorted(resolved)


# ===========================================================================
# quote verification — hard-reject on mismatch, soft-echo on unverifiable
# (A1.3; shared by mint/write)
# ===========================================================================

def _quote_check(root: Path, pages: dict, prose: str, own_sources: list | None = None):
    """Live quote verification on an in-flight mint()/write() prose.
    Delegates the actual mismatch-detection to `wg.quote_claim_issues` — the
    ONE place that logic lives, shared with `wg.scan()`'s on-disk
    `quote_mismatches`/`unverifiable_quotes` check, so a future fix to the
    anti-fabrication check never has to happen twice. `own_sources` is the
    page's OWN target `sources:` list for THIS call (mint()'s `[src_slug]`,
    write()'s already-unioned `sources`) — required so a BARE blockquote
    quote (`> "…"`, no `([[source]])` attribution) gets checked too, against
    that list's combined root-ancestor text, same as `wg.scan()` checks one
    already on disk against `p.sources`.

    Returns `(mismatches, warnings)`: `mismatches` (kind == "quote_mismatch")
    is what the caller hard-rejects on; `warnings` (kind ==
    "unverifiable_quote") stays a soft, non-blocking echo — hard-failing an
    unverifiable quote would punish legitimate citations of a
    baseline-less/derived page, not just fabrication."""
    issues = wg.quote_claim_issues(pages, str(root), prose, own_sources=own_sources or [])
    mismatches = [q for q in issues if q["kind"] == "quote_mismatch"]
    warnings = [q for q in issues if q["kind"] == "unverifiable_quote"]
    return mismatches, warnings


def _quote_mismatch_rejection(mismatches: list, tool: str):
    return _rejected(
        "quote_mismatch",
        f"{len(mismatches)} quote-pinned claim(s) don't verify verbatim against their named "
        f"source's extracted text — for each, either fix the quote to the source's EXACT words, "
        f"or remove the quote pin entirely (keep the sentence as ordinary unpinned prose) if it "
        f"can't be made verbatim, then retry.", tool=tool, mismatches=mismatches)


def _near_matches(pages: dict, slug: str, n: int = 5):
    others = [s for s in pages if s != slug]
    close = difflib.get_close_matches(slug, others, n=n, cutoff=0.6)
    return [{"slug": s, "title": pages[s].title} for s in close]


def _token_share_candidates(pages: dict, slug: str, n: int = 5):
    """Every EXISTING page (content, non-redirect) whose hyphen-token set
    shares at least one token with `slug` — the difflib-miss case a coined
    CATEGORY mint needs: `analytical-database` shares the token 'database'
    with an existing `database` page, but difflib's ratio-based cutoff
    misses that relationship entirely once the token-count/length disparity
    is large enough (mint()'s `near_matches` echo, extended for a
    derived-sourced mint — see its call site)."""
    tokens = set(str(slug).split("-"))
    out = []
    for s, p in pages.items():
        if s == slug or p.redirect:
            continue
        if set(s.split("-")) & tokens:
            out.append(s)
    return sorted(out)[:n]


# ===========================================================================
# mint
# ===========================================================================

@mcp.tool()
def mint(title: str, source: str, body: str) -> dict:
    """Create a new page. `source` must resolve (via find()) to an existing
    page — the root you extracted this concept from, or the concept page a
    coined category classifies. `body` is prose only; `## Sources`/`## See
    also` are rendered mechanically from `source` and the links your prose
    makes.

    Hard rejects (nothing is written; every rejection carries `next_action`):
      - the title's slug already exists            -> "use write on [[slug]]"
      - a normalized-equivalence collision (L1)     -> "Duck DB" ~ "duckdb"
      - `source` doesn't resolve                    -> candidates
      - a root-sourced title that never occurs in the archived source's
        extracted text (L2) — blocks invented entities.
      - `title`'s slug is a qualifier-variant of an EXISTING page's slug
        (`near_dupe_title` — a strict hyphen-token-prefix match, e.g.
        `dbosify` vs `dbosify-postgres-considered-harmful`, in either
        minting order) UNLESS `body` already `[[links]]` the candidate —
        that link is the acknowledgment that they're genuinely distinct,
        and it's exactly the cross-link two adjacent concepts should have
        anyway. If they're actually the same concept, `write` the existing
        page instead.
      - one or more quote-pinned claims in `body` that don't verify
        verbatim against their named source's extracted text
        (`quote_mismatch`) — fix the quote or unpin it, then retry.
      - an unresolved `[[link]]` that is a quote-pin ATTRIBUTION
        (`"..." ([[source]])` — provenance, not navigation)
        (`unresolved_attribution`) -> per-link candidates. An unresolved
        ORDINARY prose link is NOT a hard reject any more — see
        `downgraded_links` below.

    Soft echoes on success: `corrected` (auto-healed links/source),
    `near_matches` (L3 candidates worth a merge? — for a derived-sourced/
    coined-category mint this is EXTENDED with token-share candidates and a
    `near_matches_hint` urging an immediate merge if one names the same
    category), `ungrounded_title` (a derived-sourced / coined category title
    that doesn't ground in any root ancestor's text — informational, not
    blocking), `quote_warnings` (unverifiable, not mismatched — see the
    module-level `_quote_check`), `downgraded_links` (an unresolved ordinary
    `[[link]]` in `body` was rewritten to plain text instead of rejecting the
    whole page — `[{link, kept_text, candidates}]`, with a repair-instruction
    hint: mint the target, then `write` this page again with a real link),
    `unlinked_mentions` (existing pages named in the written prose but never
    `[[linked]]` — cap 10; also catches a `downgraded_links` target that was
    since minted and forgotten), `related_pages` (k=5, semantic — the
    just-minted page's own document vector against every other page's,
    excluding source/already-linked; omitted when embeddings aren't live)
    with a self-correcting `related_pages_hint`.
    """
    root = _vault_root()
    if root is None:
        return {"status": "error", "error": "wiki/ not found; set WIKI_ROOT"}

    title_clean, err = _validate_title(title)
    if err:
        return {"status": "error", "error": err}
    slug = wg.slugify(title_clean)
    if not slug:
        return {"status": "error", "error": "title produces an empty slug"}

    store = _store(root)
    try:
        pages = _pages(root, store=store)

        rej = _l1_reject(pages, slug, title=title_clean)
        if rej:
            return rej

        source = str(source or "").strip()
        if not source:
            return _rejected(
                "missing_source",
                "mint requires source=<existing page slug> — the root you extracted this from, or "
                "the concept page a coined category classifies.", tool="mint")
        src_res = _resolve(root, pages, source)
        if not src_res["found"]:
            return _rejected("bad_source", "source does not resolve", tool="find",
                              candidates=src_res["candidates"])
        src_slug = src_res["resolved"]
        corrections = []
        if src_res["corrected"]:
            corrections.append(f"CORRECTED CALL: source '{source}' -> [[{src_slug}]] ({src_res['note']})")

        hard, soft_ungrounded = _l2_check(root, pages, title_clean, src_slug)
        if hard:
            return hard

        prose, stripped_managed = wg.strip_managed_sections(body or "")
        if _frontmatter_in_body(prose):
            return _rejected(
                "frontmatter_in_body",
                "body contains what looks like a second YAML frontmatter block (a '---' line "
                "followed by a 'title:' line) — this is never real page content, only a write-path "
                "artifact (e.g. a stale copy-forwarded frontmatter block). Strip it and resubmit "
                "just the prose.", tool="mint")
        healed_prose, link_corrections, rejections, downgraded_links = _heal_links(
            root, pages, prose, downgrade=True)
        if rejections:
            # downgrade=True means every item here is an unresolved quote-pin
            # ATTRIBUTION (an ordinary prose link would have been downgraded to
            # plain text instead — see _heal_links) — provenance, not
            # navigation, so it still hard-rejects rather than silently
            # changing which source a quote claims to verify against.
            return _rejected(
                "unresolved_attribution",
                "one or more quote-pin attribution [[links]] (\"...\" ([[source]])) do not resolve — "
                "mint the target first, or fix the typo. (An ordinary prose [[link]] that doesn't "
                "resolve is no longer rejected — it's downgraded to plain text instead; see "
                "downgraded_links on a successful call.)", tool="mint", rejected_links=rejections)
        corrections += link_corrections
        linked_slugs = _linked_slugs(healed_prose)

        # --- near-dupe qualifier-variant gate (A1.2) — after link healing, so
        # the body-link escape hatch checks against RESOLVED slugs. -------------
        tp_matches = _token_prefix_matches(pages, slug)
        if tp_matches:
            unacknowledged = [m for m in tp_matches if m not in linked_slugs]
            if unacknowledged:
                cand_text = ", ".join(f"[[{m}]]" for m in unacknowledged)
                return _rejected(
                    "near_dupe_title",
                    f"'{slug}' looks like a qualifier variant of existing {cand_text} (near-dupe "
                    f"gate) — if this is the SAME concept, write() the existing page instead of "
                    f"minting. If it's genuinely distinct, re-call mint with a body that [[links]] "
                    f"the candidate and states the distinction.", tool="mint",
                    candidates=[{"slug": m, "title": pages[m].title} for m in unacknowledged])

        # Self-attributed quote-pins (the B4 pattern — a page pinning its own
        # quotes to its own slug, circular provenance) — scrub, never reject:
        # mechanical and unambiguous, same doctrine as `_drop_self_citation`
        # for `sources:`. Before `_quote_check` so the (now-plain) prose is
        # never evaluated as a claim ostensibly verified against itself.
        healed_prose, self_attr_scrubbed = wg.scrub_self_attributed_quotes(healed_prose, slug)
        if self_attr_scrubbed:
            corrections.append(
                f"CORRECTED CALL: dropped a self-attributed quote-pin (\"...\" ([[{slug}]])) — a "
                f"page cannot verify its own quote against itself; the quote is kept as plain prose.")

        mismatches, quote_warnings = _quote_check(root, pages, healed_prose, own_sources=[src_slug])
        if mismatches:
            return _quote_mismatch_rejection(mismatches, tool="mint")

        today = _today()
        page = _build_page(slug, f"{slug}.md", title_clean, today, today, [src_slug], healed_prose)
        disk_page = _write_page(root, page, store=store)

        result = {"status": "minted", "slug": slug, "path": f"wiki/{page.rel_path}"}
        if corrections:
            result["corrected"] = corrections
        # A derived-sourced (category-like) mint — see _l2_check — is the exact
        # shape a coined category takes; difflib's ratio-based near_matches
        # misses a real category-merge candidate whenever the two names only
        # share a HYPHEN TOKEN ("analytical-database" vs "database"), so extend
        # it with token-share candidates and a strengthened merge-NOW hint (A1.4
        # of this plan — see _token_share_candidates).
        is_category_like = not wg.is_root_page(pages[src_slug])
        near = _near_matches(pages, slug)
        if is_category_like:
            near_slugs = {n["slug"] for n in near}
            for cand in _token_share_candidates(pages, slug):
                if cand not in near_slugs:
                    near.append({"slug": cand, "title": pages[cand].title})
                    near_slugs.add(cand)
        # Semantic near_matches (M3, interface contract): additive, tagged
        # "via": "semantic" — exhausted BEFORE this mint could have coined a
        # near-synonym category unnecessarily. Uses the PRE-write `pages`
        # snapshot (this new page isn't a candidate for duplicating itself).
        backend = _backend_or_none(root)
        if store is not None and backend is not None:
            near_slugs = {n["slug"] for n in near} | {slug}
            pages_meta = _pages_meta(pages)
            semantic_near = rs.semantic_candidates(store, backend, pages_meta, title_clean,
                                                    exclude=near_slugs)
            near = _merge_semantic(near, semantic_near)
        if near:
            result["near_matches"] = near
            if is_category_like:
                result["near_matches_hint"] = (
                    "This mint is derived-sourced (a coined category, not a root-sourced entity) — "
                    "if ANY of these near_matches names the SAME category (not just a similar word), "
                    "call mcp__wiki__merge(loser=<this new page>, survivor=<the existing category>) "
                    "NOW rather than letting two pages for the same category coexist.")
        if soft_ungrounded:
            result["ungrounded_title"] = True
        if quote_warnings:
            result["quote_warnings"] = quote_warnings
        if stripped_managed:
            result["stripped_managed_sections"] = True
        if downgraded_links:
            result["downgraded_links"] = downgraded_links
            result["downgraded_links_hint"] = (
                "Each of these [[links]] didn't resolve and was written as plain text (display kept) "
                "instead of rejecting the page — if the target should exist, mcp__wiki__mint it, then "
                "mcp__wiki__write(page=\"" + slug + "\") this page again with a real [[link]] to it.")
        unlinked = [m for m in wg.mentioned_titles(pages, [healed_prose], exclude={slug, src_slug})
                    if m["slug"] not in linked_slugs][:10]
        if unlinked:
            result["unlinked_mentions"] = unlinked

        # related_pages (M3, interface contract): k=5 via the page's OWN
        # just-embedded document vector, excluding self/source/already-linked
        # (mint: inbound is always empty — the page is brand new). Omitted
        # entirely when embeddings aren't live (degrade, never infer).
        if store is not None and backend is not None:
            rs.embed_pending(store, backend, {slug: (disk_page.title, disk_page.prose)})
            pages_meta = _pages_meta(pages, extra=disk_page)
            related = rs.related_for_page(store, pages_meta, slug, k=5,
                                          exclude={src_slug} | linked_slugs)
            if related:
                result["related_pages"] = related
                result["related_pages_hint"] = _RELATED_PAGES_HINT.format(slug=slug)
        return result
    finally:
        if store is not None:
            store.close()


# ===========================================================================
# write
# ===========================================================================

@mcp.tool()
def write(page: str, source: str, body: str) -> dict:
    """Rewrite an existing page's prose wholesale (full-page rewrite — read
    the old body forward, add to it, pass the WHOLE new prose here; there is
    no surgical/append mode). `page` must resolve via find() — a typo'd
    write is rejected with candidates ("or mint it"), so it can never
    silently create a garbage sibling.

    `source` is optional: pass an existing page's slug to union it into this
    page's `sources:`/`## Sources`; empty = pure rewrite (e.g. authoring the
    root page's body right after `ingest`, or healing a page with no new
    citation).

    `page` is resolved WITHOUT auto-following a redirect it names directly
    (unlike every other consumer of `find()`-style resolution): if `page`
    itself is currently a redirect stub, `write()` edits exactly that stub,
    converting it back into a real page — this is what an `l1_exists`
    rejection's "or write [[slug]] directly to revive it as its own page"
    recovery message promises. To edit the SURVIVOR of a merge instead,
    pass the survivor's own name.

    A self-citation in the resulting `sources:` (this page naming itself,
    directly or via `source=`) is silently dropped and echoed via
    `corrected` — never written (A1.1). If that drop empties `sources:`
    entirely, the ordinary `no_sources` rejection fires, naming the cause.
    A quote-pinned claim that doesn't verify verbatim against its named
    source hard-rejects (`quote_mismatch`), same as mint().

    An unresolved `[[link]]` in `body` is downgraded to plain text (display
    kept) and echoed via `downgraded_links` instead of rejecting the whole
    call — UNLESS it's an unresolved quote-pin ATTRIBUTION (`"..."
    ([[source]])`), which still hard-rejects as `unresolved_attribution`
    (provenance, not navigation — see `_heal_links`). `unlinked_mentions`
    (existing pages named in the written prose but never `[[linked]]`, cap
    10) is also echoed on success, as is `related_pages` (k=5, semantic —
    excluding self/sources/already-linked either direction; omitted when
    embeddings aren't live) with a self-correcting `related_pages_hint`.

    M5 (D6): when the resulting page is a ROOT (its `sources:` includes an
    `archive/` path), the code-owned form-classification sentence
    (`Captured as a [[<form>-source]] source.`) is self-healed onto the
    written prose if a driver rewrite dropped it — never restate, remove,
    or hand-edit this sentence; if it's missing, `write()` puts it back on
    its own and echoes `"form_link_restored"` in `corrected`.
    """
    root = _vault_root()
    if root is None:
        return {"status": "error", "error": "wiki/ not found; set WIKI_ROOT"}

    store = _store(root)
    try:
        pages = _pages(root, store=store)
        res = _resolve(root, pages, page, follow_redirects=False)
        if not res["found"]:
            return _rejected("no_such_page", f"no page resolves for '{page}' — mint it first, or "
                              f"fix the typo.", tool="mint", candidates=res["candidates"])
        slug = res["resolved"]
        corrections = []
        if res["corrected"]:
            corrections.append(f"CORRECTED CALL: page '{page}' -> [[{slug}]] ({res['note']})")

        existing = pages[slug]
        if existing.corrupt:
            return {"status": "error",
                    "error": f"[[{slug}]] has corrupt frontmatter — fix by hand first."}

        sources = wg.norm_source_list(existing.meta.get("sources"))
        source = str(source or "").strip()
        if source:
            src_res = _resolve(root, pages, source)
            if not src_res["found"]:
                return _rejected("bad_source", "source does not resolve", tool="find",
                                  candidates=src_res["candidates"])
            src_slug = src_res["resolved"]
            if src_res["corrected"]:
                corrections.append(f"CORRECTED CALL: source '{source}' -> [[{src_slug}]] ({src_res['note']})")
            if src_slug not in sources:
                sources = sources + [src_slug]

        sources, self_cited = _drop_self_citation(slug, sources)
        if self_cited:
            corrections.append(
                f"CORRECTED CALL: dropped self-citation ([[{slug}]]) from sources — a page cannot "
                f"cite itself as its own source.")

        if not sources:
            cause = " (its only source was a self-citation, now dropped)" if self_cited else ""
            return _rejected(
                "no_sources", f"[[{slug}]] would end up with zero sources{cause} — pass "
                f"source=<page slug>.", tool="write")

        prose, stripped_managed = wg.strip_managed_sections(body or "")
        if _frontmatter_in_body(prose):
            return _rejected(
                "frontmatter_in_body",
                "body contains what looks like a second YAML frontmatter block (a '---' line "
                "followed by a 'title:' line) — this is never real page content, only a write-path "
                "artifact (e.g. a stale copy-forwarded frontmatter block). Strip it and resubmit "
                "just the prose.", tool="write")
        healed_prose, link_corrections, rejections, downgraded_links = _heal_links(
            root, pages, prose, downgrade=True)
        if rejections:
            # downgrade=True means every item here is an unresolved quote-pin
            # ATTRIBUTION — see mint()'s identical comment / _heal_links.
            return _rejected(
                "unresolved_attribution",
                "one or more quote-pin attribution [[links]] (\"...\" ([[source]])) do not resolve — "
                "mint the target first, or fix the typo. (An ordinary prose [[link]] that doesn't "
                "resolve is no longer rejected — it's downgraded to plain text instead; see "
                "downgraded_links on a successful call.)", tool="write", rejected_links=rejections)
        corrections += link_corrections

        # M5 (D6): self-heal the code-owned form-classification sentence
        # when this write's target is (or, via `source=`, becomes) a ROOT
        # page — a driver rewrite that dropped it gets it back in THIS same
        # write, never waiting for the next housekeep() migration pass.
        # Appended AFTER link healing (so it's never itself subject to
        # `_heal_links`'s downgrade — see `_ensure_form_link`'s docstring)
        # and BEFORE quote verification (immaterial either way: the
        # injected sentence carries no quote). Never mints the form page
        # itself (see `_ensure_form_page`'s docstring) — by the time any
        # root can reach `write()`, `ingest()` already minted it.
        is_root = any(str(s).startswith(wg.ARCHIVE_PREFIX) for s in sources)
        form_slug = _root_form_slug(root, sources) if is_root else None
        if form_slug:
            healed_prose, form_restored = _ensure_form_link(healed_prose, form_slug)
            if form_restored:
                corrections.append(
                    f"CORRECTED CALL: form_link_restored — re-injected the code-owned sentence "
                    f"\"Captured as a [[{form_slug}]] source.\" (dropped from the rewritten body; "
                    f"never remove it by hand — see CONVENTIONS).")

        # Self-attributed quote-pins (the B4 pattern — a page pinning its own
        # quotes to its own slug, circular provenance) — scrub, never reject:
        # mechanical and unambiguous, same doctrine as `_drop_self_citation`
        # for `sources:`. Before `_quote_check` so the (now-plain) prose is
        # never evaluated as a claim ostensibly verified against itself.
        healed_prose, self_attr_scrubbed = wg.scrub_self_attributed_quotes(healed_prose, slug)
        if self_attr_scrubbed:
            corrections.append(
                f"CORRECTED CALL: dropped a self-attributed quote-pin (\"...\" ([[{slug}]])) — a "
                f"page cannot verify its own quote against itself; the quote is kept as plain prose.")

        mismatches, quote_warnings = _quote_check(root, pages, healed_prose, own_sources=sources)
        if mismatches:
            return _quote_mismatch_rejection(mismatches, tool="write")

        title = existing.title
        created = existing.created or _today()
        updated = _today()
        new_page = _build_page(slug, existing.rel_path, title, created, updated, sources,
                               healed_prose, base_meta=existing.meta)
        extra_see_also, referenced_by = _managed_backlinks(pages, new_page)
        disk_page = _write_page(root, new_page, extra_see_also=extra_see_also,
                                referenced_by=referenced_by, store=store)

        result = {"status": "written", "slug": slug, "path": f"wiki/{existing.rel_path}"}
        if corrections:
            result["corrected"] = corrections
        if quote_warnings:
            result["quote_warnings"] = quote_warnings
        if stripped_managed:
            result["stripped_managed_sections"] = True
        if downgraded_links:
            result["downgraded_links"] = downgraded_links
            result["downgraded_links_hint"] = (
                "Each of these [[links]] didn't resolve and was written as plain text (display kept) "
                "instead of rejecting the page — if the target should exist, mcp__wiki__mint it, then "
                "mcp__wiki__write(page=\"" + slug + "\") this page again with a real [[link]] to it.")
        linked_slugs = _linked_slugs(healed_prose)
        unlinked = [m for m in wg.mentioned_titles(pages, [healed_prose], exclude={slug, *sources})
                    if m["slug"] not in linked_slugs][:10]
        if unlinked:
            result["unlinked_mentions"] = unlinked

        # related_pages (M3, interface contract): k=5 via the page's OWN
        # just-embedded document vector, excluding self/sources/already-
        # linked-EITHER-direction (write() may be touching a page with real
        # pre-existing inbound links, unlike a fresh mint()).
        backend = _backend_or_none(root)
        if store is not None and backend is not None:
            rs.embed_pending(store, backend, {slug: (disk_page.title, disk_page.prose)})
            pages_meta = _pages_meta(pages, extra=disk_page)
            inbound = wg.compute_conceptual_inbound(pages).get(slug, set())
            related = rs.related_for_page(store, pages_meta, slug, k=5,
                                          exclude=set(sources) | linked_slugs | inbound)
            if related:
                result["related_pages"] = related
                result["related_pages_hint"] = _RELATED_PAGES_HINT.format(slug=slug)
        return result
    finally:
        if store is not None:
            store.close()


# ===========================================================================
# merge
# ===========================================================================

@mcp.tool()
def merge(loser: str, survivor: str) -> dict:
    """Fold `loser` into `survivor`. Nothing is ever deleted.

    - If `loser` exists as a real page: its prose is moved under an
      attributed `## From [[loser]]` heading in `survivor`, sources are
      unioned, and `loser` becomes a one-line redirect page
      ("See [[survivor]]."). Returns `needs_rewrite: survivor` — follow up
      with one `write` to re-integrate the merged prose cleanly (that
      mandated follow-up `write` is also where quote-mismatch verification
      applies — `merge()` itself relocates existing, already-written prose
      verbatim and does not re-check it).
    - If `loser` does not exist: creates a redirect page at that slug
      (= alias registration) — the same mechanism, no prose to move.

    merge() is a genuine TWO-PAGE operation — it does NOT rewrite inbound
    `[[loser]]` links vault-wide (a former eager rewrite made unsynchronized
    concurrent `merge()` calls unsafe: two subagents could write the same
    unrelated third page at once). Instead, a stale `[[loser]]` link counts
    as a graph edge to `survivor` immediately (edges resolve through
    redirect hops at read time — see `wg.resolve_redirect`/`compute_inbound`),
    and the link TEXT itself is canonicalized to `[[survivor]]` the next
    time `housekeep()` runs its single-writer re-render pass over that page.
    """
    root = _vault_root()
    if root is None:
        return {"status": "error", "error": "wiki/ not found; set WIKI_ROOT"}

    store = _store(root)
    try:
        pages = _pages(root, store=store)
        surv_res = _resolve(root, pages, survivor)
        if not surv_res["found"]:
            return _rejected("no_such_survivor", f"survivor '{survivor}' does not resolve — mint "
                              f"it first.", tool="mint", candidates=surv_res["candidates"])
        survivor_slug = surv_res["resolved"]

        loser_slug = wg.slugify(str(loser))
        if not loser_slug:
            return {"status": "error", "error": "loser produces an empty slug"}
        # Fold the RAW `loser` (never `loser_slug`) — same identity-fold
        # chokepoint `find()`/`_l1_reject` use; see
        # `wg.identity_fold_matches`'s docstring for the `#NNN`
        # double-identity bug this avoids.
        if loser_slug == survivor_slug or survivor_slug in wg.identity_fold_matches(
                {survivor_slug: pages[survivor_slug]}, str(loser), loser_slug):
            return _rejected(
                "same_page",
                "loser and survivor are the same page (after normalized-equivalence folding).",
                tool="find")

        if loser_slug in pages:
            loser_page = pages[loser_slug]
            if loser_page.redirect:
                if loser_page.redirect == survivor_slug:
                    return {"status": "already_redirected", "loser": loser_slug, "survivor": survivor_slug}
                return _rejected(
                    "conflicting_redirect",
                    f"[[{loser_slug}]] already redirects to [[{loser_page.redirect}]], not "
                    f"[[{survivor_slug}]] — resolve by hand.", tool="find")

            survivor_page = pages[survivor_slug]
            if loser_page.corrupt or survivor_page.corrupt:
                bad = loser_slug if loser_page.corrupt else survivor_slug
                return {"status": "error",
                        "error": f"[[{bad}]] has corrupt frontmatter — fix by hand first."}

            loser_prose = loser_page.prose
            survivor_prose = survivor_page.prose
            merged_prose = (survivor_prose.rstrip("\n") + "\n\n" +
                            f"## From [[{loser_slug}]]\n\n" + loser_prose.strip() + "\n")

            survivor_sources = wg.norm_source_list(survivor_page.meta.get("sources"))
            for s in wg.norm_source_list(loser_page.meta.get("sources")):
                # Never let the survivor end up citing itself: a common case is
                # a concept page's own coined-category loser being merged back
                # into it (the loser was minted with source=<survivor>, so its
                # sources trivially includes the survivor's own slug) — that
                # must not become a self-citation in survivor_sources.
                if s != survivor_slug and s not in survivor_sources:
                    survivor_sources.append(s)

            # downgrade=False (the default) — merge() relocates already-written
            # content verbatim; a dead link here stays a hard rejection to
            # surface, never silently erased into plain text (see _heal_links).
            healed_prose, corrections, rejections, _downgraded = _heal_links(root, pages, merged_prose)
            # Rejections here would mean the loser cited a link the survivor's
            # namespace can't resolve — vanishingly unlikely (the loser was a
            # valid page) but never silently drop content: surface it.
            if rejections:
                return _rejected(
                    "unresolved_links_after_merge",
                    "merged prose contains an unresolved [[link]] — fix it, then retry.",
                    tool="merge", rejected_links=rejections)

            new_survivor = _build_page(survivor_slug, survivor_page.rel_path, survivor_page.title,
                                        survivor_page.created or _today(), _today(),
                                        survivor_sources, healed_prose, base_meta=survivor_page.meta)
            extra_see_also, referenced_by = _managed_backlinks(pages, new_survivor)
            _write_page(root, new_survivor, extra_see_also=extra_see_also, referenced_by=referenced_by,
                       store=store)

            # loser becomes a redirect — keep its own created date, bump updated.
            # Exactly one line, code-written/code-recognized — no managed
            # sections (render_page special-cases page.redirect for this).
            # `_write_page`'s own redirect branch removes the loser's
            # stat/FTS/embedding rows from the store (M3) — the slug's
            # underlying concept has been redefined to `survivor`.
            redirect_page = wg.Page(
                slug=loser_slug, rel_path=loser_page.rel_path,
                meta={"title": loser_page.meta.get("title", loser_slug),
                      "created": loser_page.created or _today(), "updated": _today(),
                      "sources": [survivor_slug]},
                prose=f"See [[{survivor_slug}]].", prose_links=(survivor_slug,),
                redirect=survivor_slug)
            _write_page(root, redirect_page, store=store)

            return {"status": "merged", "loser": loser_slug, "survivor": survivor_slug,
                    "needs_rewrite": survivor_slug}

        # loser does not exist as any file — pure alias registration.
        # Fold the RAW `loser` (never `loser_slug`) — same chokepoint as above.
        conflicting = [s for s in wg.identity_fold_matches(pages, str(loser), loser_slug)
                       if s != survivor_slug]
        if conflicting:
            return _rejected(
                "l1_fold_ambiguous",
                f"'{loser_slug}' normalized-equivalence-collides with an unrelated existing page — "
                f"clarify before registering it as an alias of [[{survivor_slug}]].", tool="find",
                candidates=[{"slug": s, "title": pages[s].title} for s in conflicting])

        title_clean, err = _validate_title(loser)
        if err:
            return {"status": "error", "error": err}
        today = _today()
        redirect_page = wg.Page(
            slug=loser_slug, rel_path=f"{loser_slug}.md",
            meta={"title": title_clean, "created": today, "updated": today, "sources": [survivor_slug]},
            prose=f"See [[{survivor_slug}]].", prose_links=(survivor_slug,), redirect=survivor_slug)
        _write_page(root, redirect_page, store=store)
        return {"status": "redirect_created", "loser": loser_slug, "survivor": survivor_slug}
    finally:
        if store is not None:
            store.close()


# ===========================================================================
# ingest
# ===========================================================================

_TEXT_EXTS = {".md", ".markdown", ".txt"}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha_registry_path(root: Path, sha_hex: str) -> Path:
    return root / "archive" / ".sha256" / sha_hex


def _register_hash(root: Path, sha_hex: str, filename: str, store=None) -> None:
    """Register `sha_hex` -> `filename` in BOTH the `archive/.sha256/`
    symlink dir (unchanged — every existing reader, including a fresh
    checkout with no DB yet, keeps working) AND, when `store` is open, the
    `dedup` DB table (M3 dual-write, D4b) — the symlink write stays
    idempotent (skipped once it exists); the DB write is a plain upsert,
    always attempted so an ALREADY-symlinked hash still gets its DB row
    backfilled the first time this runs against it post-migration."""
    reg = _sha_registry_path(root, sha_hex)
    reg.parent.mkdir(parents=True, exist_ok=True)
    if not reg.exists() and not reg.is_symlink():
        try:
            reg.symlink_to(Path("..") / filename)
        except OSError:
            # symlinks unsupported on this filesystem — fall back to a plain
            # pointer file with the same read contract (_read_registry follows
            # both shapes).
            reg.write_text(filename, encoding="utf-8")
    if store is not None:
        try:
            rs.record_dedup(store, sha_hex, f"archive/{filename}")
        except Exception:
            pass


def _read_registry(root: Path, sha_hex: str):
    reg = _sha_registry_path(root, sha_hex)
    if reg.is_symlink():
        return os.path.basename(os.readlink(str(reg)))
    if reg.is_file():
        return reg.read_text(encoding="utf-8").strip()
    return None


def _lookup_registered_name(root: Path, store, sha_hex: str):
    """DB-first dedup lookup (M3, D4b): the `dedup` table is authoritative
    for READS once populated (by `_register_hash`'s dual-write, or
    `wiki-migrate`); `archive/.sha256/` symlinks stay the fallback for a
    hash the DB doesn't (yet) have. Returns the archive/ BASENAME — the
    exact contract `_read_registry` always had, so this is a drop-in
    replacement at every call site."""
    if store is not None:
        archive_rel = rs.lookup_dedup(store, sha_hex)
        if archive_rel:
            return os.path.basename(archive_rel)
    return _read_registry(root, sha_hex)


def _extraction_dir(root: Path) -> Path:
    return root / "archive" / ".extracted"


def _seal_archived(target: Path) -> None:
    """Make an archived original read-only (0444). archive/ is documented
    as immutable; this makes it filesystem-enforced, so any future rogue
    bulk edit (the 2026-07-11 gutting was a shell loop redirecting INTO
    archived files) fails with EPERM instead of destroying originals.
    Idempotent; deliberate removal still works (rm/unlink needs only
    directory write permission). Best-effort — a filesystem that refuses
    chmod must not fail the ingest."""
    try:
        os.chmod(target, 0o444)
    except OSError:
        pass


def _roots_citing(pages: dict, archive_rel: str) -> list:
    """Every content (non-redirect) page whose `sources:` names
    `archive_rel` verbatim — ingest()'s root-identity-by-content check
    (A1.4)."""
    return sorted(s for s, p in pages.items() if not p.redirect and archive_rel in p.sources)


@mcp.tool()
def ingest(path: str, title: str = "", extracted_text: str = "", accept_thin: bool = False) -> dict:
    """Archive one raw source and mint its root page — identity is resolved
    by CONTENT (SHA-256 + the archive/.sha256/ registry), never by the
    `title=` passed this call, so a source re-dropped under a different
    title can never mint a second root (the master-failure bug this fixed:
    a file moved back into `_inbox/` with an emptied/missing archive slot
    used to re-archive successfully, and a different `title=` this time
    meant no L1 title collision, silently minting a SECOND root citing the
    SAME archive file).

    `path` may be a file under `_inbox/` (moved into `archive/`, bytes
    intact) or already under `archive/` (in-place mode: no move — the
    rebuild/repair path).

    A non-text file (anything but .md/.txt/.markdown) REQUIRES
    `extracted_text` — no extraction, no archive move, no page. A 0-byte
    file, or a text file with no non-whitespace content (and no
    `extracted_text=` override), is rejected as `empty_source` — nothing to
    archive or extract, so no page is created from nothing.

    Substance gate (`wg.source_substance`, BEFORE any hashing/move):
    effective text whose zlib ratio marks it `incompressible` or
    `repetitive` is hard-rejected as `degenerate_source` — hex/base64/
    binary-as-text or degenerate repetition is not knowledge; park it, do
    not mint pages for it. Effective text under `wg.SOURCE_MEASURABLE_
    BYTES` is rejected as `thin_source` UNLESS `accept_thin=True`: below
    the floor no measure separates garbage from a deliberate micro-drop
    (a bare URL bookmark), so the caller must LOOK at the content and
    re-call with `accept_thin=True` only when it is a genuine deliberate
    drop. Accepted thin sources stay permanently visible in the scanner's
    `source_substance` category for lint review.

    Identity resolution, in order:
      1. SHA-256 of the incoming bytes is looked up in the `.sha256/`
         registry. If REGISTERED and the registered archive file EXISTS,
         that registered name IS the canonical `archive_rel` — an incoming
         `_inbox/` duplicate is discarded, an in-place duplicate is left
         untouched (archive/ is immutable).
      2. If registered but the registered file is MISSING (a torn/damaged
         archive), this call SELF-HEALS: the incoming bytes are archived
         (or renamed, if already in-place) AT THE REGISTERED NAME, so every
         existing page's `sources: [archive/<registered_name>]` keeps
         resolving without needing a rewrite. `healed: true` in the
         response names this.
      3. Otherwise (unregistered): today's normal target-name / SHA
         name-collision logic.
    Then, regardless of which branch resolved `archive_rel`: if ANY
    existing content page already cites this `archive_rel`, the call
    terminates as `already_ingested` — echoing `{slug, derived_pages,
    duplicate_roots, healed, healed_extraction, note}` — and mints NOTHING.
    `duplicate_roots` is non-empty only if pre-existing damage already has
    more than one root citing the same archive file; `derived_pages` lists
    what already cites the (first/canonical) existing root, so the caller
    can `write()` directly onto it instead of minting a duplicate.
    `healed_extraction: true` means this call ALSO repaired a missing/
    empty `archive/.extracted/<file>.md` grounding baseline using whatever
    text this call has in hand (`extracted_text=` or a freshly re-read text
    file) — this terminal used to return before the extraction write ever
    ran, so a torn baseline could never self-heal even with the text right
    there; an existing NON-empty baseline is never overwritten.

    Only when NO existing page cites `archive_rel` does this proceed to
    title/slug validation and mint (or re-mint, if the bytes are archived
    but the root page itself is somehow missing) a fresh root page.

    Plan-then-apply: title/slug/L1 validation happens BEFORE the physical
    archive move for a genuinely NEW source, so a rejected mint (e.g. a
    malformed title) never leaves that specific mutation partially applied.
    The identity-resolution mutations above (dedup discard, self-heal) are
    the one documented exception — each is itself a terminal or
    self-contained repair outcome, not followed by any validation that
    could invalidate it.

    Status is one of: archived | in_place | already_ingested |
    name_collision | rejected | error.

    Root body is empty prose (just the mechanical `## Sources` link to the
    archived file) — author it with `write(<returned slug>, "", body)`.

    Soft discovery echoes, on `archived`/`in_place`/`already_ingested`:
    `mentioned_pages` — existing pages this source's OWN extracted text
    names (word-boundary-aligned, see `wg.mentioned_titles`) — surfaced at
    exactly the moment subjects are chosen, so a concept the source
    discusses that already has a page is never silently re-minted or left
    unlinked. `archived`/`in_place` additionally echo `near_matches` (the
    same L3 near-match signal `mint()` gives) — fixes the previous silent
    gap where a brand-new root's title merely RESEMBLING an existing page
    had no signal at all. All three ALSO echo `related_pages` (k=8, RRF
    over dense+BM25 against the source's own extraction text, excluding
    the root and `mentioned_pages`) with a self-correcting
    `related_pages_hint` — omitted when embeddings aren't live.

    Model-absent hard-fail (M3, owner's earlier call): if the embedding
    model isn't available (no `WIKI_EMBED_BACKEND=stub` and `.wiki/models/`
    doesn't have the pinned files), this call REJECTS immediately as
    `embedding_model_absent`, BEFORE any mutation (no archive move, no
    registry write) — a discovery-blind ingest (no `related_pages`, no
    semantic `near_matches`) defeats this system's whole purpose, unlike
    every OTHER tool, which degrades gracefully instead.
    """
    root = _vault_root()
    if root is None:
        return {"status": "error", "error": "wiki/ not found; set WIKI_ROOT"}

    if not rs.embedding_available(root):
        return _rejected(
            "embedding_model_absent",
            f"the embedding model isn't available — ingest() requires live discovery "
            f"(related_pages/semantic near_matches) so a source is never filed blind; run "
            f"`{rs.MODEL_FETCH_REMEDY}` (~300MB, one-time), then retry.",
            tool="ingest", hint=rs.MODEL_FETCH_REMEDY)

    p = Path(path)
    if not p.is_absolute():
        p = root / path
    if not p.is_file():
        return {"status": "error", "error": f"file not found: {path}"}

    # --- path containment: ingest() may only ever touch a file that lives
    # under _inbox/ or archive/ (the two legal roots) — never a live page,
    # never anything reached by a `..`-escaping path. Resolved so a
    # `../`-escaping relative path or a symlink can't slip through; checked
    # BEFORE any hashing/dedup/move logic runs, so illegal paths are a hard
    # rejection, not something acted on and then discovered to be wrong.
    inbox_dir = (root / "_inbox").resolve()
    archive_dir = (root / "archive").resolve()
    try:
        p_resolved = p.resolve()
    except OSError:
        return {"status": "error", "error": f"file not found: {path}"}
    in_place = p_resolved != archive_dir and archive_dir in p_resolved.parents
    in_inbox = p_resolved != inbox_dir and inbox_dir in p_resolved.parents
    if not in_place and not in_inbox:
        return _rejected(
            "path_outside_managed_roots",
            f"'{path}' resolves outside both _inbox/ and archive/ — ingest() will not move, "
            f"rename, or touch a file anywhere else (e.g. a live wiki/ file, or a path "
            f"that escapes the vault via '..').", tool="ingest")

    try:
        file_size = p.stat().st_size
    except OSError:
        return {"status": "error", "error": f"file not found: {path}"}
    if file_size == 0:
        return _rejected("empty_source", f"'{path}' is a 0-byte file — nothing to archive or "
                          f"extract.", tool="ingest")

    ext = p.suffix.lower()
    is_text = ext in _TEXT_EXTS
    extracted_text_clean = (extracted_text or "").strip()
    file_text = _read(p) if is_text else ""  # captured NOW, before any move below can touch p
    if not is_text and not extracted_text_clean:
        # Missing entirely and whitespace-only are the SAME state here —
        # extracted_text_clean is already `.strip()`d above — so this one
        # check covers both; self-correcting (next_action), same chokepoint
        # as every other empty_source case below.
        return _rejected(
            "empty_source",
            f"non-text file ({ext or 'no extension'}) requires extracted_text= — "
            f"no extraction, no archive move, no page.", tool="ingest")
    if is_text and not extracted_text_clean and not file_text.strip():
        return _rejected("empty_source", f"'{path}' contains no non-whitespace text — nothing "
                          f"to archive or extract.", tool="ingest")

    # --- substance gate: the effective text must plausibly BE knowledge
    # before any identity work runs. Deterministic (wg.source_substance —
    # the one classifier the scanner also uses); rejected sources are left
    # exactly where they are, so a batch run parks them in _inbox.fail/.
    substance = wg.source_substance(extracted_text_clean or file_text)
    if substance["verdict"] in ("incompressible", "repetitive"):
        return _rejected(
            "degenerate_source",
            f"'{path}' effective text is {substance['verdict']} ({substance['bytes']}B, zlib "
            f"ratio {substance['zlib_ratio']}) — hex/base64/binary-as-text or degenerate "
            f"repetition, not natural-language knowledge. Park this source for the human; do "
            f"NOT mint pages for it and do NOT paraphrase it into extracted_text=.",
            tool="ingest")
    if substance["verdict"] == "thin" and not accept_thin:
        return _rejected(
            "thin_source",
            f"'{path}' effective text is only {substance['bytes']}B — below the "
            f"{wg.SOURCE_MEASURABLE_BYTES}B floor where garbage is indistinguishable from a "
            f"deliberate micro-drop (e.g. a bare URL bookmark).",
            tool="ingest",
            hint=f"READ the {substance['bytes']}B of content first; if it is a genuine "
                 f"deliberate drop (a URL, a one-line note), re-call ingest with "
                 f"accept_thin=true — otherwise park the file for the human.")

    # --- repository store: opened once, used for DB-first dedup lookup,
    # dual-write (dedup/extraction/ingest_log), and this call's write-
    # through + related_pages echo; closed in the `finally` below
    # regardless of which branch returns (D4: degrade, never block — every
    # `store is not None` guard below is this call's ONE such guard). -----
    store = _store(root)
    try:
        return _ingest_impl(root, p, path, title, accept_thin, in_place, in_inbox, p_resolved,
                            extracted_text_clean, file_text, store)
    finally:
        if store is not None:
            store.close()


def _ingest_impl(root: Path, p: Path, path: str, title: str, accept_thin: bool, in_place: bool,
                 in_inbox: bool, p_resolved: Path, extracted_text_clean: str, file_text: str,
                 store) -> dict:
    """The identity-resolution + APPLY body of `ingest()` (M3: split out so
    the store's `try/finally` in `ingest()` itself wraps ONLY the part that
    actually touches the store/filesystem — every earlier pure-validation
    rejection in `ingest()` returns before a store is even opened)."""
    # --- canonical identity: SHA + registry, resolved BEFORE any title/slug
    # reasoning — the master-failure fix (A1.4). archive_rel is the ONE
    # identity every subsequent step keys off. ------------------------------
    sha_hex = _sha256_file(p)
    registered_name = _lookup_registered_name(root, store, sha_hex)
    healed = False
    already_archived = False

    if registered_name:
        registered_path = root / "archive" / registered_name
        archive_rel = f"archive/{registered_name}"
        if registered_path.is_file():
            target_final = registered_path
            same_file = in_place and p_resolved == registered_path.resolve()
            if not same_file:
                if in_inbox:
                    p.unlink()  # discard the byte-identical duplicate
                # in_place, not same_file: archive/ is immutable — the
                # second, differently-named byte-identical copy is left
                # exactly where it is.
            already_archived = True
        else:
            # Registered but the file is GONE — SELF-HEAL: this incoming
            # file's bytes ARE the canonical content for sha_hex; re-archive
            # them AT THE REGISTERED NAME (never the incoming file's own
            # name), so every existing page's `sources:` (which names
            # archive/<registered_name> verbatim) keeps resolving without a
            # rewrite. Repointing the .sha256 registry entry alone would NOT
            # be enough — pages store the archive PATH string, not a hash.
            registered_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(str(p_resolved if in_place else p), str(registered_path))
            _seal_archived(registered_path)
            target_final = registered_path
            healed = True
            already_archived = True
    else:
        target_name = p.name
        target = root / "archive" / target_name
        if in_place:
            target_final = p_resolved
            already_archived = True
        elif target.exists():
            if _sha256_file(target) != sha_hex:
                return {"status": "name_collision",
                        "error": f"archive/{target_name} already exists with different content — "
                                 f"archive/ is immutable; pick a different filename or investigate "
                                 f"the existing file by hand."}
            target_final = target  # identical bytes already at this name, unregistered — just register below
            already_archived = True
            if in_inbox:
                p.unlink()  # discard the byte-identical duplicate — same rationale as the
                # registered-duplicate discard above: archive/ already holds these exact
                # bytes, so the inbox copy adds nothing and would otherwise be stranded
                # forever (a batch run would reprocess it on every re-run).
        else:
            target_final = target
        archive_rel = f"archive/{target_final.name}"

    # --- root-identity check: does any EXISTING page already cite this
    # archive_rel? Terminal — NEVER mint a second root, regardless of the
    # title= passed this call (the master-failure fix). --------------------
    pages = _pages(root, store=store)
    citing_roots = _roots_citing(pages, archive_rel)
    if citing_roots:
        canonical = citing_roots[0]
        derived_pages = sorted(s for s, pg in pages.items()
                                if not pg.redirect and canonical in pg.sources)

        # --- extraction-baseline self-heal: this terminal used to return
        # BEFORE the extraction write further down ever ran, so a missing/
        # torn archive/.extracted/<file>.md baseline could never repair
        # itself even when this very call has the text in hand (an
        # extracted_text= override, or a freshly re-read text file). Never
        # overwrites a baseline that already has non-empty content — this
        # is a REPAIR of a hole, not a re-extraction. Dual-written (M3):
        # the DB `extractions` row is refreshed whenever the FILE baseline
        # is (never independently — the two stay in lockstep). ------------
        healed_extraction = False
        _seal_archived(target_final)  # progressive hardening of pre-seal archives
        extraction_candidate = extracted_text_clean or file_text
        if extraction_candidate.strip():
            extraction_path = _extraction_dir(root) / (target_final.name + ".md")
            existing_extraction = _read(extraction_path) if extraction_path.is_file() else ""
            if not existing_extraction.strip():
                _atomic_write(extraction_path, extraction_candidate)
                healed_extraction = True
                if store is not None:
                    try:
                        rs.record_extraction(store, archive_rel, extraction_candidate)
                    except Exception:
                        pass

        result = {
            "status": "already_ingested", "slug": canonical,
            "path": f"wiki/{pages[canonical].rel_path}", "archive_path": archive_rel,
            "derived_pages": derived_pages, "duplicate_roots": citing_roots[1:], "healed": healed,
            "healed_extraction": healed_extraction,
            "note": "do NOT mint a second root — APPEND new claims to the existing page(s) via write().",
        }
        # Deterministic corpus-discovery echo (item 2 of the linking-quality
        # fix): existing pages this source's OWN text names — discovery at
        # exactly the moment subjects are chosen, independent of whether the
        # driver ever thinks to call find() on them.
        mentioned = wg.mentioned_titles(pages, [extraction_candidate], exclude={canonical})
        if mentioned:
            result["mentioned_pages"] = mentioned
        # related_pages (M3, interface contract): k=8, RRF-fused dense+BM25
        # over the source's own extraction text, excluding the root and
        # anything already in mentioned_pages (no double-surfacing).
        backend = _backend_or_none(root)
        if store is not None and backend is not None and extraction_candidate.strip():
            exclude = {canonical} | {m["slug"] for m in mentioned}
            pages_meta = _pages_meta(pages)
            related = rs.related_for_text(store, backend, pages_meta, extraction_candidate,
                                          k=8, exclude=exclude)
            if related:
                result["related_pages"] = related
                result["related_pages_hint"] = _RELATED_PAGES_HINT.format(slug=canonical)
        return result

    # --- no existing root cites this archive_rel: title/slug/L1 as today
    # (fresh ingest, or a repair-mint if the bytes are archived but the root
    # page itself is somehow missing). --------------------------------------
    title_clean = str(title).strip() or target_final.stem
    title_clean, err = _validate_title(title_clean)
    if err:
        return {"status": "error", "error": f"derive a title explicitly (title=): {err}"}
    slug = wg.slugify(title_clean)
    if not slug:
        # Same self-correcting shape as mint()'s own empty-slug guard — but
        # here it's the ONLY thing standing between a non-Latin/non-
        # transliterable title (or filename stem, in the no-title-given
        # fallback above) and a page silently written to `wiki/.md`
        # (invisible to the scanner: build_graph() requires a non-empty slug
        # to load a page at all — see its `if not slug: continue`), with a
        # `root: [[]]` log entry pointing at nothing. Reject before any
        # further mutation and ask for an explicit, already-romanized title=.
        return {"status": "error",
                "error": f"title '{title_clean}' produces an empty slug (no Latin/Cyrillic "
                         f"characters survive slugify) — pass an explicit, romanized title= "
                         f"(e.g. transliterate the name by hand)."}
    rej = _l1_reject(pages, slug, title=title_clean)
    if rej:
        prefixed = "root-page title collides with an existing page: " + rej["error"]
        rej["error"] = prefixed
        rej["next_action"]["hint"] = prefixed
        return rej

    # --- APPLY: the only remaining mutation is the physical archive move
    # for a genuinely new (never-registered, never-in-place) source; every
    # OTHER identity-resolution mutation already happened above. -----------
    extraction_text = extracted_text_clean or file_text

    if not already_archived:
        target_final.parent.mkdir(parents=True, exist_ok=True)
        os.replace(str(p), str(target_final))
    _seal_archived(target_final)

    _register_hash(root, sha_hex, target_final.name, store=store)
    _atomic_write(_extraction_dir(root) / (target_final.name + ".md"), extraction_text)
    if store is not None:
        try:
            rs.record_extraction(store, archive_rel, extraction_text)
        except Exception:
            pass

    today = _today()
    # M5 (D6): classify this root's form (extension table, or a bare-URL
    # sniff for a .md/.txt/.markdown/.url source — see wg.source_form) and
    # stamp the code-owned sentence onto its (otherwise empty) prose right
    # at mint time — a plain text note classifies as None (no form link,
    # deliberately no everything-hub). `_root_form_slug` reads the
    # extraction back via the DB-first `wg.load_extraction_text`, which is
    # already valid at this point (the dual-write just above persisted it).
    form_slug = _root_form_slug(root, [archive_rel])
    root_prose = ""
    if form_slug:
        root_prose, _injected = _ensure_form_link(root_prose, form_slug)
    page = _build_page(slug, f"{slug}.md", title_clean, today, today, [archive_rel], root_prose)
    _write_page(root, page, store=store)
    if form_slug:
        # Code-mint the form page itself (no LLM gates) iff this is its
        # first member — every subsequent root that classifies into the
        # same form just links it, never re-mints (see _ensure_form_page).
        _ensure_form_page(root, pages, store, form_slug, slug)

    log_entry = f"\n## [{today}] ingest | {title_clean}\n- archive: {archive_rel}\n- root: [[{slug}]]\n"
    log_path = root / "log.md"
    prev = _read(log_path) if log_path.exists() else "# Wiki Log\n"
    _atomic_write(log_path, prev.rstrip("\n") + "\n" + log_entry)
    if store is not None:
        try:
            rs.log_ingest_event(store, slug, f"ingest | {title_clean} | archive: {archive_rel}", today)
        except Exception:
            pass

    result = {"status": "in_place" if in_place else "archived", "slug": slug,
              "path": f"wiki/{page.rel_path}", "archive_path": archive_rel}
    # Same two soft discovery echoes mint() already gives: mentioned_pages
    # (existing pages this source's own text names — surfaced at the exact
    # moment subjects are chosen) and near_matches (fixes the silent root/
    # concept overlap: ingest() used to run only the L1 hard-collision
    # check, with no signal at all when a new root's title merely
    # RESEMBLES an existing page).
    mentioned = wg.mentioned_titles(pages, [extraction_text], exclude={slug})
    if mentioned:
        result["mentioned_pages"] = mentioned
    near = _near_matches(pages, slug)
    backend = _backend_or_none(root)
    if store is not None and backend is not None:
        pages_meta = _pages_meta(pages)
        exclude = {slug} | {n["slug"] for n in near}
        semantic_near = rs.semantic_candidates(store, backend, pages_meta, title_clean,
                                                exclude=exclude)
        near = _merge_semantic(near, semantic_near)
    if near:
        result["near_matches"] = near
    # related_pages (M3, interface contract): k=8 over the source's own
    # extraction text, excluding the root and mentioned_pages. The root
    # page's own prose is empty at this point (write() authors it later) —
    # this ranks OTHER, already-embedded pages against the extraction text,
    # so it doesn't depend on this root having a vector of its own.
    if store is not None and backend is not None and extraction_text.strip():
        exclude = {slug} | {m["slug"] for m in mentioned}
        pages_meta = _pages_meta(pages)
        related = rs.related_for_text(store, backend, pages_meta, extraction_text, k=8,
                                      exclude=exclude)
        if related:
            result["related_pages"] = related
            result["related_pages_hint"] = _RELATED_PAGES_HINT.format(slug=slug)
    return result


# ===========================================================================
# housekeep
# ===========================================================================

# --- judgment_queue: table-driven, self-sufficient hints (A2.2) -----------
# Mechanically-fixed categories (redirect_chains, dense_nodes_without_
# listing, missing_dates) are EXCLUDED — housekeep()'s own render pass
# above always resolves them in the SAME run this scan reflects, so a human/
# LLM has nothing to judge for those. Every OTHER actionable scan category
# gets an entry here: `(issue_key, kind, hint_fn)`. `hint_fn(it)` must
# return a hint that NAMES THE TOOL and the fix — self-sufficient enough
# that an orchestrator that has never seen this `kind` before can still act
# on it without re-deriving anything from the bare `reason`/`kind` string.
_QUEUE_CAP = 15


def _qentry(kind: str, it, hint: str) -> dict:
    fields = it if isinstance(it, dict) else {"page": it}
    return {"kind": kind, **fields, "hint": hint}


_QUEUE_SPEC = [
    ("near_dupes", "near_dupe", lambda it: (
        f"Possible duplicate — read both [[{it['a']}]] and [[{it['b']}]]; if the same concept, "
        f"call mcp__wiki__merge(loser=<thinner/less-cited one>, survivor=<the other>), then "
        f"mcp__wiki__write(page=<survivor>) to re-integrate. If genuinely different concepts "
        f"that happen to have similar names, leave both — a [[link]] on either page naming the "
        f"other IS the acknowledgment that stops this pair from re-appearing "
        f"(`acknowledged: true`).")),
    ("duplicated_quotes", "duplicated_quote", lambda it: (
        f"[[{it['a']}]] and [[{it['b']}]] both pin the SAME quote(s) ({len(it['shared'])} shared) "
        f"— the same-ingest near-dupe signature (a legitimate concept split pulls DIFFERENT "
        f"quotes). If they're the same concept, call mcp__wiki__merge(loser=<thinner/less-cited "
        f"one>, survivor=<the other>), then mcp__wiki__write(page=<survivor>) to re-integrate. If "
        f"genuinely distinct facets, keep the shared quote on ONE of them and mcp__wiki__write the "
        f"other to cross-link instead of re-pinning the same quote.")),
    ("orphans", "orphan", lambda it: (
        f"[[{it}]] has zero CONCEPTUAL inbound links (an orphan). THE WRITE SIDE IS THE "
        f"NEIGHBOR, NEVER THE ORPHAN (critic R7) — a sentence added on [[{it}]]'s own page only "
        f"produces a managed `## See also` mirror that never enters the link graph and cannot "
        f"un-orphan it. Read this item's `candidates` (top-5 semantic rescue candidates, when "
        f"present) and judge each like an `unlinked_neighbor` verdict: a genuine shared concept, "
        f"nameable in one sentence (one of CONVENTIONS' two cross-corpus link-sentence grades, "
        f"never a fabricated world-claim) -> call mcp__wiki__write(page=<that NEIGHBOR>, "
        f"body=<its existing prose plus one sentence linking [[{it}]]>). `candidates` absent means "
        f"the semantic index isn't live yet — fall back to [[{it}]]'s own `source`'s other derived "
        f"pages or a sibling mcp__wiki__find() turns up, and say so. No genuine neighbor among "
        f"them -> leave it; that's information for the next lint pass, not a failure.")),
    ("linkless_pages", "linkless_page", lambda it: (
        f"[[{it}]] has zero CONCEPTUAL [[links]] in its own prose (the mirror of an orphan — this "
        f"checks OUTBOUND links, not inbound; a quote-pin attribution or a link back to its own "
        f"declared source is provenance, not conceptual — it does NOT fix this, see M1 edge "
        f"typing) — call mcp__wiki__write(page=\"{it}\", body=<its existing prose plus at least "
        f"one real [[link]] to a genuinely RELATED, DIFFERENT page>); start from that page's own "
        f"`unlinked_mentions` echo if you just wrote it, or a category sentence.")),
    ("abandoned_ingests", "abandoned_ingest", lambda it: (
        f"Root [[{it}]] has no derived page citing it yet — call mcp__wiki__mint(title=<subject>, "
        f"source=\"{it}\", body=<quote-pinned claims>) for its 1-4 subject(s), or "
        f"mcp__wiki__write(page=\"{it}\") to add claims directly onto the root if it IS the "
        f"single concept.")),
    ("unverifiable_quotes", "unverifiable_quote", lambda it: (
        f"Bare blockquote on [[{it['page']}]] (no ([[source]]) attribution) has no verifiable "
        f"root-ancestor text among its own sources ({it['source']}) — correct the quote or "
        f"attribute it with ([[source]])."
        if it.get("unattributed") else
        f"Quote on [[{it['page']}]] names source [[{it['source']}]], which has no archive root — "
        f"re-open the actual source chain; call mcp__wiki__write(page=\"{it['page']}\", "
        f"source=<the correct ancestor>) to fix it, or confirm it's correct and leave it.")),
    ("quote_mismatches", "quote_mismatch", lambda it: (
        f"Bare blockquote on [[{it['page']}]] (no ([[source]]) attribution) doesn't verify "
        f"verbatim against its own sources' ({it['source']}) extraction — correct the quote or "
        f"attribute it with ([[source]])."
        if it.get("unattributed") else
        f"Quote on [[{it['page']}]] doesn't verify verbatim against [[{it['source']}]]'s "
        f"extraction — call mcp__wiki__write(page=\"{it['page']}\", body=<quote corrected to the "
        f"source's exact words, or unpinned>).")),
    ("ungrounded_titles", "ungrounded_title", lambda it: (
        f"[[{it['page']}]]'s title never occurs in its root ancestor's text — "
        + ("this should be structurally impossible for a root-sourced title (mint's L2 gate is "
           "hard); a hand-edit likely bypassed the MCP — investigate."
           if it["direct_source_is_root"] else
           "expected for a derived-sourced coined category — sanity-check the name isn't "
           "smuggling in an invented claim."))),
    ("dead_links", "dead_link", lambda it: (
        f"[[{it['page']}]] links to '{it['target']}', which doesn't resolve — call "
        f"mcp__wiki__find(name=\"{it['target']}\"); mcp__wiki__mint it if it should be a real "
        f"page, or mcp__wiki__write(page=\"{it['page']}\") to rewrite it as plain text.")),
    ("degenerate_quotes", "degenerate_quote", lambda it: (
        f"Quote on [[{it['page']}]] ({it['reason']}) verifies but is worthless as a claim — call "
        f"mcp__wiki__write(page=\"{it['page']}\") to replace it with a substantive quote from "
        f"[[{it['source']}]], or drop the pinned-quote form entirely.")),
    ("inline_unattributed_quotes", "inline_unattributed_quote", lambda it: (
        f"[[{it['page']}]] has an inline \"...\" run ({it['quote'][:60]}...) with no "
        f"([[source]]) attribution and not on its own blockquote line — ADVISORY: this text was "
        f"never checked against anything (that's exactly the gap it flags). Read [[{it['page']}]]'s "
        f"own source(s); pin the quote as `> \"...\" ([[src]])` if it's verbatim-verifiable, or "
        f"rewrite it as plain unquoted prose via mcp__wiki__write if it isn't.")),
    ("self_links_in_prose", "self_link_in_prose", lambda it: (
        f"[[{it}]]'s own prose contains a [[{it}]] self-link or self-attributed quote-pin — "
        f"harmless for graph math (self-links are already excluded from every conceptual-edge "
        f"computation) but circular and confusing to a reader — call mcp__wiki__write(page=\"{it}\") "
        f"to remove the self-link, rewording the sentence to stand on its own.")),
    ("oversized", "oversized", lambda it: (
        f"[[{it['page']}]] is {it['words']} words / {it['lines']} lines ({it['severity']} cap) — "
        f"split it: mcp__wiki__mint a hub-ish concept page and mcp__wiki__write each aspect as "
        f"its own <topic>-<aspect> page, linked both ways.")),
    ("missing_sources", "missing_sources", lambda it: (
        f"[[{it}]] has no sources: at all — call mcp__wiki__write(page=\"{it}\", source=<a real "
        f"page or root>, body=<its existing prose>) to restore provenance.")),
    ("broken_provenance", "broken_provenance", lambda it: (
        f"[[{it}]]'s source chain never reaches archive/ — call mcp__wiki__write(page=\"{it}\", "
        f"source=<a page whose own chain DOES reach an archive/ root>).")),
    ("dangling_source_refs", "dangling_source_ref", lambda it: (
        f"[[{it['page']}]] cites source_ref '{it['source_ref']}', which resolves to nothing — "
        f"call mcp__wiki__write(page=\"{it['page']}\", source=<the correct page slug>) to fix it.")),
    ("corrupt_frontmatter", "corrupt_frontmatter", lambda it: (
        f"[[{it}]] has invalid YAML frontmatter — this should never come from an MCP-written "
        f"page; open wiki/{it}.md by hand, fix the YAML, then re-run mcp__wiki__housekeep().")),
    ("redirect_dead", "redirect_dead", lambda it: (
        f"[[{it['page']}]] redirects to '{it['target']}', which doesn't exist — call "
        f"mcp__wiki__write(page=\"{it['page']}\") to revive it as a real page, or "
        f"mcp__wiki__merge(loser=\"{it['page']}\", survivor=<the correct page>) to re-point it.")),
    ("malformed_titles", "malformed_title", lambda it: (
        f"[[{it}]]'s title violates the shape rule (>80 chars or multi-line) — this should never "
        f"come from an MCP-written page; fix wiki/{it}.md's frontmatter title by hand.")),
    ("slug_collision", "slug_collision", lambda it: (
        f"Filenames {it['files']} all slugify to '{it['slug']}' — only the first (sorted order) "
        f"loads; rename the others to distinct filenames by hand, then re-run "
        f"mcp__wiki__housekeep().")),
    ("non_canonical_filename", "non_canonical_filename", lambda it: (
        f"[[{it['page']}]]'s filename ('{it['rel_path']}') isn't '<slug>.md' — harmless "
        f"(housekeep writes back to the actual file) but rename it by hand to '{it['page']}.md' "
        f"for consistency.")),
    ("unrooted_archive_files", "unrooted_archive_file", lambda it: (
        f"archive/{it} isn't cited by any page's sources: — call "
        f"mcp__wiki__ingest(path=\"archive/{it}\") to (re-)mint its root page (a non-text file "
        f"needs extracted_text=<your reading of it> passed on this call too — see CONVENTIONS).")),
    ("archive_state", "archive_state", lambda it: (
        f"Archive registry/extraction drift ({it['detail']}) — inspect archive/.sha256/ and "
        f"archive/.extracted/ by hand; if the original file still exists, call "
        f"mcp__wiki__ingest(path=\"archive/<file>\") to re-register/re-extract it.")),
    ("source_substance", "source_substance", lambda it: (
        f"{it['file']} has {it['verdict']} effective text ({it['bytes']}B"
        + (f", zlib ratio {it['zlib_ratio']}" if it.get("zlib_ratio") is not None else "")
        + ") — a thin source may be a deliberate micro-drop (verify by reading it; leave a note "
          "in the lint report), but incompressible/repetitive text means the source was likely "
          "gutted/corrupted AFTER archiving — check the original by hand, recover it if you can, "
          "and recommend quarantine in the report otherwise (never delete).")),
    ("duplicate_roots", "duplicate_root", lambda it: (
        f"Pages {it['pages']} all cite {it['archive']} as a root — pick a survivor (the one with "
        f"the most/best content), call mcp__wiki__merge(loser=<other>, survivor=<survivor>) for "
        f"each of the rest, then mcp__wiki__write(page=<survivor>) to re-integrate.")),
    ("self_cited_sources", "self_cited_source", lambda it: (
        f"[[{it}]] lists itself in sources: — this should be auto-stripped by "
        f"mcp__wiki__housekeep()'s own mechanical pass; if it persists after a run, the page is "
        f"corrupt or was otherwise skipped — investigate by hand.")),
]


# ===========================================================================
# weave queue kinds (M4) — `unlinked_neighbor`/`uncategorized_category`/
# `rewritten_page` aren't `wg.scan()` issues (they read the retrieval store,
# which `wiki_graph.py` deliberately stays free of — see M2), so they're
# built here, separately from `_QUEUE_SPEC`, and merged into the same
# `judgment_queue`/`judgment_queue_counts`/`judgment_queue_truncated` shape
# by `housekeep()` itself. All three degrade the same way as every other
# retrieval-backed echo: `store is None` (repository layer unusable) skips
# every one of them; `unlinked_neighbor` ADDITIONALLY needs the embedding
# `backend` (cosine similarity IS its whole generation mechanism), while
# `uncategorized_category`/`rewritten_page` are pure graph-topology/store
# facts that still fire without a backend — only their optional `candidates`
# field needs one.
# ===========================================================================

def _conceptual_adjacency(pages: dict) -> dict:
    """Undirected adjacency over the CONCEPTUAL subgraph (M1), built from
    the one authoritative `wg.compute_conceptual_inbound` rather than
    re-deriving edge-typing rules here — `neighbor_pairs`' hop-exclusion
    needs a symmetric graph (a real relationship is undirected, even though
    the underlying `[[link]]` is one-directional prose)."""
    adj: dict = {}
    inbound = wg.compute_conceptual_inbound(pages)
    for target, linkers in inbound.items():
        for linker in linkers:
            adj.setdefault(target, set()).add(linker)
            adj.setdefault(linker, set()).add(target)
    return adj


def _weave_write_side(pages: dict, a: str, b: str) -> tuple:
    """Engine-designated WRITE side for an `unlinked_neighbor` verdict (the
    plan's core mechanical invariant): fewer outbound conceptual links (the
    needier page writes); tie -> more recently `updated:` (ISO `YYYY-MM-DD`
    strings compare correctly as dates); tie -> lexicographically first
    slug. Returns `(page, neighbor)`. The ONE place this rule is computed —
    `_unlinked_neighbor_items` and its hint both read the result, never
    re-derive it."""
    pa, pb = pages[a], pages[b]
    ca, cb = len(wg.conceptual_out_keys(pa)), len(wg.conceptual_out_keys(pb))
    if ca != cb:
        return (a, b) if ca < cb else (b, a)
    if pa.updated != pb.updated:
        return (a, b) if pa.updated > pb.updated else (b, a)
    return (a, b) if a < b else (b, a)


def _unlinked_neighbor_hint(page: str, neighbor: str) -> str:
    return (
        f"Candidate conceptual link the graph is missing between [[{page}]] and [[{neighbor}]] "
        f"(no ingest ever weaved it, or a later rewrite silently dropped it) — read `page_summary`/"
        f"`neighbor_summary` and judge exactly one of three verdicts. LINK (same concept, or "
        f"genuinely related and nameable in one sentence): call mcp__wiki__write(page=\"{page}\", "
        f"body=<its existing prose plus one sentence containing [[{neighbor}]], one of CONVENTIONS' "
        f"two cross-corpus link-sentence grades> — write [[{page}]] ONLY (it's the engine-designated "
        f"write side), never [[{neighbor}]]; housekeep()'s reciprocity mirrors it back "
        f"automatically. If either page is a category page, this is a membership question — see "
        f"CONVENTIONS' \"category membership sweep\" instead of an ordinary link. MERGE (same page "
        f"under two names): mcp__wiki__merge(loser=<thinner/less-cited one>, survivor=<the other>), "
        f"then mcp__wiki__write(page=<survivor>) to re-integrate. UNRELATED (no real relation): "
        f"call mcp__wiki__housekeep(ack_unrelated=\"{page}|{neighbor}\") so this exact judgment is "
        f"never re-spent — the acknowledgment auto-expires (this pair re-queues) if either page is "
        f"substantially rewritten afterward.")


def _unlinked_neighbor_items(pages: dict, pages_meta: dict, store, conceptual_adj: dict,
                              scope_pages) -> tuple:
    """`unlinked_neighbor` items for housekeep()'s judgment queue (M4).
    `rs.neighbor_pairs` already applies the similarity floor, hop-exclusion,
    and valid-verdict suppression — called here with an effectively
    unbounded cap so `count` (below) reflects the TRUE number of qualifying
    pairs before this kind's OWN 150-item cap (`rs.NEIGHBOR_CAP`, wider than
    the usual `_QUEUE_CAP`) is applied, exactly like every other kind's
    `judgment_queue_counts`/`_truncated` contract. `scope_pages` (a set, or
    None for an unscoped call) restricts to pairs with >= 1 endpoint in the
    subgraph — this kind never joins the `clean` gate regardless (a
    judgment call is never worth hard-failing an ingest over)."""
    all_pairs = rs.neighbor_pairs(store, pages_meta, conceptual_adj, cap=10**9)
    if scope_pages is not None:
        all_pairs = [p for p in all_pairs if p["a"] in scope_pages or p["b"] in scope_pages]
    count = len(all_pairs)
    capped = all_pairs[:rs.NEIGHBOR_CAP]
    items = []
    for pair in capped:
        page, neighbor = _weave_write_side(pages, pair["a"], pair["b"])
        items.append({
            "kind": "unlinked_neighbor", "page": page, "neighbor": neighbor,
            "cosine": pair["cosine"],
            "score": pair["score"],
            "page_summary": wg.page_summary(pages[page]),
            "neighbor_summary": wg.page_summary(pages[neighbor]),
            "hint": _unlinked_neighbor_hint(page, neighbor),
        })
    return items, count, count > len(items)


def _uncategorized_category_hint(slug: str) -> str:
    return (
        f"[[{slug}]] is dense enough (conceptual inbound >= 5) that EVERY one of its own outbound "
        f"conceptual links points only to a strictly-lower-inbound page — the mechanical signal a "
        f"rung of hierarchy is missing above it. File it per CONVENTIONS' \"category pages "
        f"categorize too\": exactly ONE linked filing sentence, claiming only its title's own head "
        f"noun (surviving a homonym sanity-read) or a classification its member pages' own sourced "
        f"sentences collectively already state — never world knowledge alone. No supportable "
        f"parent -> mcp__wiki__write(page=\"{slug}\") a neutral connective to a related page, or "
        f"leave it explicitly unfiled and call mcp__wiki__housekeep(ack_unfiled=\"{slug}\") — a "
        f"valid, reported outcome, never a failure to chase.")


def _uncategorized_category_items(pages: dict, pages_meta: dict, store, backend,
                                   conceptual_inbound: dict, scope_pages) -> tuple:
    """`uncategorized_category` items (M4): mechanical dense-unfiled
    detection — no category marking, no LLM judgment spent here. Pure
    graph topology (conceptual inbound count + conceptual out-links), so it
    fires even without an embedding `backend`; `candidates` (top-5 `rs.
    related_for_page`) is added only when `backend` is available (omitted,
    never inferred, otherwise — the degradation clause)."""
    hashes = {s: m["content_hash"] for s, m in pages_meta.items()}
    acked = rs.valid_unfiled_acks(store, hashes)
    inbound_count = {s: len(v) for s, v in conceptual_inbound.items()}
    content = wg.content_pages(pages)
    dense = []
    for slug, p in content.items():
        cnt = inbound_count.get(slug, 0)
        if cnt < 5 or slug in acked:
            continue
        qualifies = True
        for raw in wg.conceptual_out_keys(p):
            resolved = wg.resolve_redirect(pages, raw)
            if resolved not in pages:
                continue  # dead link — "nowhere", doesn't disqualify
            if inbound_count.get(resolved, 0) >= cnt:
                qualifies = False
                break
        if qualifies:
            dense.append((slug, cnt))
    dense.sort(key=lambda t: (-t[1], t[0]))
    if scope_pages is not None:
        dense = [t for t in dense if t[0] in scope_pages]
    count = len(dense)
    capped = dense[:_QUEUE_CAP]
    items = []
    for slug, cnt in capped:
        item = {"kind": "uncategorized_category", "page": slug, "member_count": cnt}
        if backend is not None:
            item["candidates"] = rs.related_for_page(store, pages_meta, slug, k=5)
        item["hint"] = _uncategorized_category_hint(slug)
        items.append(item)
    return items, count, count > len(items)


def _rewritten_page_hint(slug: str) -> str:
    return (
        f"[[{slug}]]'s content changed since a stored `unlinked_neighbor` verdict or "
        f"`uncategorized_category` unfiled-ack was judged against it — that judgment is now "
        f"pruned, so its neighborhood re-queues on its own; THIS item is about [[{slug}]]'s own "
        f"outbound links. Re-read its CURRENT text and verify every outbound conceptual link's "
        f"carrying sentence still holds — a link is stale ONLY if the quote it cited is gone, the "
        f"claim it made was superseded (now under a live [!WARNING]), or a neutral connective's "
        f"asserted coverage no longer exists on the target. Bias toward KEEPING a link that still "
        f"reads true, even if the surrounding prose moved. Fix every stale sentence you find in "
        f"ONE mcp__wiki__write(page=\"{slug}\") call; report links_removed: [{{page, target, "
        f"reason}}].")


def _rewritten_page_items(pages: dict, store, scope_pages) -> tuple:
    """`rewritten_page` items (M4): drains `pending_rejudge` (see `rs.
    peek_pending_rejudge`/`rs.clear_pending_rejudge`'s docstrings) — fires
    ONLY for a page whose content-hash change actually invalidated a stored
    verdict/ack, never for every write (a fresh mint never appears here,
    since nothing was judged against it yet to invalidate). A page no
    longer live (deleted, now a redirect, corrupt) is cleared immediately
    — nothing to ever rejudge; a live page outside this call's `scope`, or
    beyond the `_QUEUE_CAP`, is left queued for a later run rather than
    dropped ("cleared when emitted", not "cleared when computed")."""
    pending = rs.peek_pending_rejudge(store)
    content_slugs = set(wg.content_pages(pages))
    dead = [s for s in pending if s not in content_slugs]
    if dead:
        rs.clear_pending_rejudge(store, dead)
    live = sorted(s for s in pending if s in content_slugs)
    if scope_pages is not None:
        live = [s for s in live if s in scope_pages]
    count = len(live)
    emitted = live[:_QUEUE_CAP]
    if emitted:
        rs.clear_pending_rejudge(store, emitted)
    items = [{"kind": "rewritten_page", "page": s, "hint": _rewritten_page_hint(s)} for s in emitted]
    return items, count, count > len(items)


def _issue_count(items) -> int:
    """Uniform item count for one `issues[...]` value, whether it's a live
    list (unscoped, or a scope-filtered category) or a scoped COUNT-ONLY
    marker (`{"count": N}` — see `housekeep()`'s collapse of
    `wg.SCOPE_UNFILTERED_CATEGORIES` in a scoped response; `wg.scan()`
    itself never produces this shape). The ONE place both `_build_judgment_
    queue` and `housekeep()`'s own scoped `stats` computation read this
    value, so they can't disagree on what "the count" means for either
    shape."""
    return items["count"] if isinstance(items, dict) else len(items)


def _build_judgment_queue(issues: dict):
    """Table-driven judgment_queue (A2.2): every actionable scan category,
    capped at `_QUEUE_CAP` items per kind, each carrying a self-sufficient
    `hint`. Returns `(judgment_queue, counts, truncated_kinds)` — `counts`
    is the FULL (uncapped) per-kind count, so a caller can tell a queue is
    truncated even without noticing the cap.

    A category whose `issues[...]` value is a scoped count-only marker
    (see `_issue_count`) contributes its count to `counts` but NOTHING to
    `judgment_queue` — there's no item list to enumerate, by construction
    (see `housekeep()`'s scope handling)."""
    judgment_queue = []
    counts = {}
    truncated = []
    for issue_key, kind, hint_fn in _QUEUE_SPEC:
        items = issues.get(issue_key, [])
        n = _issue_count(items)
        counts[kind] = n
        if not isinstance(items, list):
            continue
        if n > _QUEUE_CAP:
            truncated.append(kind)
        for it in items[:_QUEUE_CAP]:
            judgment_queue.append(_qentry(kind, it, hint_fn(it)))
    return judgment_queue, counts, truncated


# ===========================================================================
# ack_unrelated / ack_unfiled (M4) — housekeep()'s own verdict-recording
# params, resolved with the SAME identity discipline as every other name
# this server takes: a typo rejects with candidates, never silently no-ops
# and never partially applies within one pair/slug.
# ===========================================================================

def _apply_ack_unrelated(root: Path, pages: dict, store, raw: str) -> list:
    """Parse+apply `ack_unrelated="a|b,c|d"`. Each `a|b` token is resolved
    independently — a typo on EITHER side rejects that whole pair (no
    partial application: never record a verdict against an unresolved
    name), but other valid pairs in the same call still apply. Returns the
    `corrected` outcome list — one entry per pair, in input order."""
    out = []
    if not raw.strip():
        return out
    for token in raw.split(","):
        pair_raw = token.strip()
        if not pair_raw:
            continue
        parts = pair_raw.split("|")
        if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
            out.append({"pair": pair_raw, "status": "rejected",
                        "error": "malformed pair — expected exactly 'a|b'"})
            continue
        a_res = _resolve(root, pages, parts[0].strip())
        b_res = _resolve(root, pages, parts[1].strip())
        if not a_res["found"] or not b_res["found"]:
            bad_side = parts[0].strip() if not a_res["found"] else parts[1].strip()
            candidates = a_res["candidates"] if not a_res["found"] else b_res["candidates"]
            out.append({"pair": pair_raw, "status": "rejected",
                        "error": f"'{bad_side}' does not resolve to any page",
                        "candidates": candidates})
            continue
        a, b = a_res["resolved"], b_res["resolved"]
        if a == b:
            out.append({"pair": pair_raw, "status": "rejected",
                        "error": "both sides resolve to the same page"})
            continue
        a_hash = rs.content_hash(pages[a].title, pages[a].prose)
        b_hash = rs.content_hash(pages[b].title, pages[b].prose)
        rs.record_verdict(store, a, b, a_hash, b_hash)
        out.append({"pair": f"{a}|{b}", "status": "acknowledged"})
    return out


def _apply_ack_unfiled(root: Path, pages: dict, store, raw: str) -> list:
    """Parse+apply `ack_unfiled="slug1,slug2"`. Same per-item resolution
    discipline as `_apply_ack_unrelated`: a typo'd slug rejects only ITSELF
    (with `candidates`), other valid slugs in the same call still apply."""
    out = []
    if not raw.strip():
        return out
    for token in raw.split(","):
        slug_raw = token.strip()
        if not slug_raw:
            continue
        res = _resolve(root, pages, slug_raw)
        if not res["found"]:
            out.append({"slug": slug_raw, "status": "rejected",
                        "error": f"'{slug_raw}' does not resolve to any page",
                        "candidates": res["candidates"]})
            continue
        slug = res["resolved"]
        h = rs.content_hash(pages[slug].title, pages[slug].prose)
        rs.record_unfiled_ack(store, slug, h)
        out.append({"slug": slug, "status": "acknowledged"})
    return out


@mcp.tool()
def housekeep(scope: str = "", ack_unrelated: str = "", ack_unfiled: str = "") -> dict:
    """Bookkeeping pass: regenerate the vault-root `index.md`, refresh `## See also`
    reciprocity (every real A->B link gets a B->A backlink), materialize
    `## Referenced by` on dense nodes (pages with many inbound links — de
    facto hubs), collapse redirect chains (A->B->C becomes A->C directly),
    fill missing created:/updated: dates, strip any self-citation from
    `sources:` (A1.1's chokepoint — counted as `self_citations_stripped`),
    canonicalize any stale `[[link]]` text left over from a prior `merge()`
    (edges already resolve through redirects at read time — see `merge()`'s
    docstring — this pass is what catches the link TEXT up), append a log
    entry, then run the graph scanner. Every non-redirect, non-corrupt page
    is re-rendered and compared byte-for-byte on every run (write iff
    different) — so every mechanical repair converges in ONE run; there is
    no separate "did this page need touching" heuristic to fall out of sync
    with what actually changed.

    M5 (D6): before that render loop runs, code-mints any missing source-
    form page an existing ROOT already classifies into (`form_pages_
    created` — the migration path for a root that predates M5), then the
    render loop itself self-heals every root's code-owned form sentence if
    a hand-edit or driver rewrite dropped it (`form_links_injected`) — see
    `_ensure_form_link`/`_root_form_slug`/`_ensure_form_page`.

    M6 (D7): `index.md` is rendered via `wg.cluster_index()` — topical
    clusters anchored on dense nodes, then `## Islands`, then `## Aliases`
    for every redirect — instead of a flat alphabetical dump; see its
    docstring for the algorithm. Deterministic: two consecutive housekeep()
    calls over an unchanged vault produce byte-identical `index.md`.

    `scope=<root slug>` restricts the returned `judgment_queue`/`stats` to
    that ingest's subgraph (the cheap per-ingest completion gate) — it is
    resolved through the same identity resolution `find()` uses (exact ->
    redirect -> normalized-equivalence) before scanning, so a typo'd/stale
    scope is a hard rejection with candidates, never a silently empty
    subgraph reported as `clean: true`. The mechanical passes above always
    run over the whole vault (cheap, idempotent) regardless of `scope`.

    Five categories are inherently VAULT-WIDE, never keyed to one subgraph
    (`non_canonical_filename`, `slug_collision`, `unrooted_archive_file`,
    `archive_state`, `duplicate_root` — see `wg.SCOPE_UNFILTERED_
    CATEGORIES`): a scoped call still surfaces their drift, but only as a
    bare count in `stats` — never as `judgment_queue` entries, never a full
    item list — so a context-constrained per-ingest closeout is never
    handed the whole vault's damage just because ITS category happens to be
    one of these five. An unscoped call keeps reporting them as full item
    lists in both `stats` and `judgment_queue`, same as every other
    category.

    Returns `{stats, metrics, judgment_queue, judgment_queue_counts,
    judgment_queue_truncated, clean}` — the judgment queue is the ONLY
    place this system asks for LLM judgment, covering every scan category
    that ISN'T already mechanically fixed by the passes above (near-dupes,
    orphans, abandoned ingests, quote problems, ungrounded titles, dead
    links, oversized pages, provenance gaps, and the registry/duplicate-
    root drift categories). Each item's `hint` names the tool and the fix.

    M3: also the batch catch-up point for the repository layer. A
    `retrieval` field reports `{model: "present"|"absent", embedded,
    repaired, verdicts_pruned}` — `repaired`/`verdicts_pruned` accumulate
    across every read-repair sweep this call runs (it loads the graph
    fresh multiple times internally, same as every other tool); `embedded`
    drains the FULL vault-wide `pending_embeddings` queue (not just pages
    THIS run touched — housekeep is the batch point drift re-embeds land
    at, per D5), but only when the embedding model is actually available —
    when it's `absent`, a `retrieval_hint` names `wiki-model-fetch`.

    M4: three more judgment-queue kinds, all retrieval-backed, all
    degrading the same way (see the "weave queue kinds" section above
    `_unlinked_neighbor_items`): `unlinked_neighbor` (a candidate
    conceptual link the graph is missing — needs the embedding backend),
    `uncategorized_category` (mechanical dense-unfiled detection — fires
    without a backend, `candidates` needs one), `rewritten_page` (a page
    whose content-hash change invalidated a stored verdict/ack — pure
    store state, no backend needed). Orphan items are enriched with
    `candidates` (top-5 semantic rescue targets) when the backend is
    available.

    `ack_unrelated="a|b,c|d"` and `ack_unfiled="slug1,slug2"` record
    durable judgment verdicts so the SAME pair/page is never re-queued —
    each side is resolved via the same identity resolution `scope` uses; a
    typo'd side rejects ONLY that pair/slug (with `candidates`, no partial
    application within it) while every other valid pair/slug in the same
    call still applies. Both are echoed under `corrected` (a list of
    `{pair|slug, status: "acknowledged"|"rejected", ...}`), and are applied
    BEFORE this call's own `judgment_queue` is built, so an acknowledgment
    is reflected in this SAME response, not just the next one.
    """
    root = _vault_root()
    if root is None:
        return {"error": "wiki/ not found; set WIKI_ROOT"}

    store = _store(root)
    try:
        _reseal_archive(root)
        pages, sweep1 = _load_with_sweep(root, store)

        scope_slug = ""
        if scope:
            scope_res = _resolve(root, pages, scope)
            if not scope_res["found"]:
                return _rejected(
                    "bad_scope", f"scope '{scope}' does not resolve to any page — housekeep() will "
                    f"not silently scan an empty subgraph as if it were clean.", tool="find",
                    candidates=scope_res["candidates"])
            scope_slug = scope_res["resolved"]

        # --- ack_unrelated / ack_unfiled (M4) — applied BEFORE this call's own
        # judgment_queue is built (see docstring), and before store is None is
        # even a possibility to worry about: with no store, there's nowhere to
        # persist a verdict/ack, so both are reported rejected rather than
        # silently swallowed. ---------------------------------------------------
        ack_corrected = []
        if store is None:
            for token in (ack_unrelated or "").split(","):
                if token.strip():
                    ack_corrected.append({"pair": token.strip(), "status": "rejected",
                                          "error": "repository store unavailable"})
            for token in (ack_unfiled or "").split(","):
                if token.strip():
                    ack_corrected.append({"slug": token.strip(), "status": "rejected",
                                          "error": "repository store unavailable"})
        else:
            ack_corrected += _apply_ack_unrelated(root, pages, store, ack_unrelated)
            ack_corrected += _apply_ack_unfiled(root, pages, store, ack_unfiled)

        # --- collapse redirect chains (A2.1) — a dedicated pre-pass so the rest
        # of this run (inbound/backlink computation, the main render loop, the
        # scan at the end) all see the COLLAPSED graph, not the stale one. ------
        redirect_chains_collapsed = 0
        for slug, p in pages.items():
            if not p.redirect or p.corrupt:
                continue
            final = wg.resolve_redirect(pages, slug)
            if final == slug or final == p.redirect or final not in pages or pages[final].redirect:
                continue  # no chain, or doesn't resolve to a real non-redirect page
            new_redirect = wg.Page(
                slug=slug, rel_path=p.rel_path,
                meta={"title": p.meta.get("title", slug), "created": p.created or _today(),
                      "updated": _today(), "sources": [final]},
                prose=f"See [[{final}]].", prose_links=(final,), redirect=final)
            text = wg.render_page(new_redirect)
            path = _pages_dir(root) / p.rel_path
            old_text = _read(path) if path.exists() else ""
            if text != old_text:
                _atomic_write(path, text)
                _write_through(store, slug, p.rel_path, path, text)
                redirect_chains_collapsed += 1

        pages, sweep2 = _load_with_sweep(root, store)  # fresh snapshot: redirect-chain
        # collapse above may have changed what resolve_redirect/compute_inbound see.

        # --- compute reciprocity requirements and dense-node membership, all
        # pure data derived from ONE pre-pass graph snapshot, no I/O yet -------
        # M1 (edge typing): dense-node materialization reads CONCEPTUAL inbound
        # — a page dense only on quote-pin self-citations no longer earns a
        # `## Referenced by` listing (see wg.compute_conceptual_inbound).
        conceptual_inbound = wg.compute_conceptual_inbound(pages)
        to_backlink = wg.compute_backlink_requirements(pages)  # shared with
        # write()/merge()'s _managed_backlinks — see its docstring.

        # --- M5 (D6) migration pre-pass: code-mint any form page an
        # EXISTING root classifies into but doesn't have yet — this IS the
        # migration for every root that predates M5 (a root ingested since
        # M5 already got its form page at ingest time — see `_ensure_form_
        # page`'s docstring — so this is a no-op for it here). Done BEFORE
        # the render loop below so a form link that loop is about to inject
        # never points at a not-yet-real page even transiently within this
        # one housekeep() call; `pages` is patched in place with each newly
        # written form page so every computation below already sees it.
        form_pages_created = 0
        needed_forms: dict = {}
        for slug in sorted(pages):
            p = pages[slug]
            if p.redirect or p.corrupt or not wg.is_root_page(p):
                continue
            filtered_sources, _self_cited = _drop_self_citation(slug, p.sources)
            form_slug = _root_form_slug(root, filtered_sources)
            if form_slug and form_slug not in pages:
                needed_forms.setdefault(form_slug, slug)  # first (slug order) root claims "First member"
        for form_slug, member_slug in sorted(needed_forms.items()):
            written = _ensure_form_page(root, pages, store, form_slug, member_slug)
            if written is not None:
                pages[form_slug] = written
                form_pages_created += 1

        # --- apply: ONE managed-section + link-canonicalization + self-citation
        # + missing-dates rewrite per page, in a single write, ALWAYS re-
        # rendered and compared byte-for-byte (no skip-heuristic — A2.1's
        # "always-render" adoption: the old heuristic of "does this page need
        # ANY of these specific fixes" was itself a bug source whenever a NEW
        # fix category was added and the heuristic wasn't updated to match; a
        # render is cheap, comparing bytes before writing keeps this idempotent
        # regardless of how many fix categories exist). Every write of managed
        # sections routes through wg.render_page — see its docstring for why
        # this makes "two independent in-place text-splice passes that didn't
        # know about each other's edits" structurally impossible. ---------------
        reciprocity_added = 0
        dense_materialized = 0
        links_canonicalized = 0
        self_citations_stripped = 0
        dates_filled = 0
        form_links_injected = 0
        for slug, p in pages.items():
            if p.redirect or p.corrupt:
                continue

            # Conservative on purpose: if healing finds ANY unresolved link
            # (e.g. a hand-deleted target), skip canonicalization for this page
            # entirely rather than rewrite around it — the dead link is already
            # surfaced via judgment_queue for a human/agent to fix, and a
            # partial/one-sided canonicalization would be a worse silent edit.
            # downgrade=False (the default) — a dead link already on disk stays
            # a scan item for a human/agent to fix, never a silent erase.
            healed_prose, _corrections, rejections, _downgraded = _heal_links(root, pages, p.prose)
            needs_canon = (not rejections) and healed_prose != p.prose
            prose_for_render = healed_prose if needs_canon else p.prose

            filtered_sources, self_cited = _drop_self_citation(slug, p.sources)

            # M5 (D6): this run's migration/self-heal for every ROOT page's
            # form-classification sentence — the pre-pass just above already
            # guaranteed the target form page exists, so this can never
            # inject a transiently-dead link. A page whose sentence is
            # already present is untouched (see _ensure_form_link).
            form_injected = False
            if any(str(s).startswith(wg.ARCHIVE_PREFIX) for s in filtered_sources):
                form_slug = _root_form_slug(root, filtered_sources)
                if form_slug:
                    prose_for_render, form_injected = _ensure_form_link(prose_for_render, form_slug)

            created = p.created or _today()
            updated = p.updated or _today()
            filled_dates = (not p.created) or (not p.updated)

            extra_see_also = to_backlink.get(slug, set())
            linkers = conceptual_inbound.get(slug, set())
            referenced_by = sorted(linkers) if len(linkers) >= wg.DENSE_INBOUND_THRESHOLD else None

            new_page = _build_page(slug, p.rel_path, p.title, created, updated,
                                    filtered_sources, prose_for_render, base_meta=p.meta)
            text = wg.render_page(new_page, extra_see_also=extra_see_also, referenced_by=referenced_by)

            path = _pages_dir(root) / p.rel_path
            old_text = _read(path) if path.exists() else ""
            if text != old_text:
                _atomic_write(path, text)
                _write_through(store, slug, p.rel_path, path, text)
                # Count only backlinks that are NEW in this write — a page can
                # be rewritten this run for an unrelated reason (link
                # canonicalization, a newly-dense `## Referenced by`) while its
                # reciprocity requirement is unchanged from the PREVIOUS run;
                # `len(extra_see_also)` alone would re-count those every time
                # they happen to co-occur with any other change to the page.
                reciprocity_added += len(extra_see_also - _existing_see_also_targets(old_text))
                if referenced_by is not None:
                    dense_materialized += 1
                if needs_canon:
                    links_canonicalized += 1
                if self_cited:
                    self_citations_stripped += 1
                if filled_dates:
                    dates_filled += 1
                if form_injected:
                    form_links_injected += 1

        # --- index (M6, D7): clustered structure — wg.cluster_index() is a
        # pure/deterministic function of (pages, conceptual_inbound); see
        # its docstring for the algorithm. Computed fresh over THIS run's
        # post-render snapshot so index.md always reflects exactly what's
        # on disk, and two consecutive housekeep() calls over an unchanged
        # vault emit byte-identical output (same inputs -> same clustering
        # -> same rendered lines). ---------------------------------------------
        pages, sweep3 = _load_with_sweep(root, store)
        index_conceptual_inbound = wg.compute_conceptual_inbound(pages)
        clustering = wg.cluster_index(pages, index_conceptual_inbound)

        def _index_page_line(slug):
            p = pages[slug]
            # Link the ACTUAL file (rel_path), never a slug-reconstructed name:
            # a non-canonical filename (e.g. hand-created "Hand Made.md", slug
            # "hand-made") would otherwise get a dead `wiki/hand-made.md` link.
            # URL-encode so a space/paren in such a filename stays a valid target.
            return f"[{slug}](wiki/{quote(p.rel_path)}) — {_truncate_summary(wg.page_summary(p))}"

        lines = ["# Wiki Index", ""]
        for cluster in clustering["clusters"]:
            anchor_page = pages[cluster["anchor"]]
            lines.append(f"## [{cluster['anchor']}](wiki/{quote(anchor_page.rel_path)}) — "
                         f"{len(cluster['members'])} pages")
            lines.append("")
            for slug in cluster["members"]:
                lines.append(_index_page_line(slug))
                lines.append("")
        lines.append(f"## Islands — {len(clustering['islands'])} pages")
        lines.append("")
        for slug in clustering["islands"]:
            lines.append(_index_page_line(slug))
            lines.append("")
        lines.append("## Aliases")
        lines.append("")
        for loser_slug, survivor_slug in clustering["aliases"]:
            loser_page = pages[loser_slug]
            survivor_page = pages.get(survivor_slug)
            survivor_text = (f"[{survivor_slug}](wiki/{quote(survivor_page.rel_path)})"
                             if survivor_page is not None else survivor_slug)
            lines.append(f"[{loser_slug}](wiki/{quote(loser_page.rel_path)}) → {survivor_text}")
            lines.append("")
        _atomic_write(root / "index.md", "\n".join(lines).rstrip("\n") + "\n")

        # --- log ---------------------------------------------------------------
        log_path = root / "log.md"
        prev = _read(log_path) if log_path.exists() else "# Wiki Log\n"
        today = _today()
        new_entry = (f"## [{today}] housekeep | {len(pages)} pages, "
                     f"{reciprocity_added} reciprocity links, {dense_materialized} dense nodes, "
                     f"{links_canonicalized} link(s) canonicalized, {redirect_chains_collapsed} "
                     f"redirect chain(s) collapsed, {self_citations_stripped} self-citation(s) "
                     f"stripped, {dates_filled} date(s) filled, {form_pages_created} form page(s) "
                     f"created, {form_links_injected} form link(s) injected")
        # Dedup: a no-op re-run (e.g. housekeep() called twice back-to-back with
        # nothing changed in between) produces the exact same entry text as its
        # predecessor (same date, same all-zero counts) — skip appending a
        # byte-identical duplicate instead of growing the log with noise every
        # time this idempotent pass is re-run (see test_housekeep_idempotent).
        # The DB `ingest_log` dual-write (M3) mirrors this SAME dedup gate, so
        # the two never diverge on how many entries a repeated no-op run adds.
        prev_stripped = prev.rstrip("\n")
        last_entry = ("## [" + prev_stripped.rsplit("\n## [", 1)[1]) if "\n## [" in prev_stripped else ""
        if new_entry != last_entry:
            _atomic_write(log_path, prev_stripped + "\n\n" + new_entry + "\n")
            if store is not None:
                try:
                    rs.log_ingest_event(store, "", new_entry.replace("\n", " "), today)
                except Exception:
                    pass

        # --- retrieval (M3): batch catch-up point — drains the FULL pending-
        # embeddings queue (every page ANY tool call left pending, not just
        # this run's writes), reports the model's availability. Runs BEFORE
        # the scan/judgment-queue/weave-kinds work below (M4) so a page
        # embedded ONLY as a side effect of THIS run (e.g. one this pass
        # just rewrote) is already visible to `_unlinked_neighbor_items`/
        # `_uncategorized_category_items`'s `related_for_page` calls in the
        # SAME response, not just the next one. -------------------------------
        backend = _backend_or_none(root)
        embedded = 0
        if store is not None and backend is not None:
            pending = rs.pending_embeddings(store)
            to_embed = {slug: (pages[slug].title, pages[slug].prose)
                        for slug, _h in pending if slug in pages}
            embedded = rs.embed_pending(store, backend, to_embed)

        # --- scan + judgment queue ------------------------------------------
        report = wg.scan(str(root), scope=scope_slug)

        if scope_slug:
            # Scoped: judgment_queue/stats come from THIS ingest's subgraph
            # only — but the five vault-wide categories (wg.SCOPE_UNFILTERED_
            # CATEGORIES) aren't really "this subgraph"'s facts (see scan()'s
            # own comment), so they're collapsed to a bare `{"count": N}`
            # marker here: still visible (so real drift is never hidden), but
            # never a full item list / never a judgment_queue entry for a
            # per-ingest closeout that didn't cause and can't fix vault-wide
            # damage on its own — that stays /wiki-lint's job.
            scope_report = dict(report.get("scope") or {})
            scope_issues = dict(scope_report.get("issues", {}))
            for key in wg.SCOPE_UNFILTERED_CATEGORIES:
                if key in scope_issues:
                    scope_issues[key] = {"count": len(scope_issues[key])}
            scope_report["issues"] = scope_issues
            judgment_queue, judgment_queue_counts, judgment_queue_truncated = _build_judgment_queue(
                scope_issues)
            stats = {k: _issue_count(v) for k, v in scope_issues.items()}
            stats["pages"] = len(scope_report.get("pages", []))
        else:
            judgment_queue, judgment_queue_counts, judgment_queue_truncated = _build_judgment_queue(
                report["issues"])
            stats = report["summary"]

        result = {
            "stats": stats,
            "metrics": report["metrics"],
            "reciprocity_added": reciprocity_added,
            "dense_nodes_materialized": dense_materialized,
            "links_canonicalized": links_canonicalized,
            "redirect_chains_collapsed": redirect_chains_collapsed,
            "self_citations_stripped": self_citations_stripped,
            "dates_filled": dates_filled,
            "form_pages_created": form_pages_created,
            "form_links_injected": form_links_injected,
            "index_pages": len(pages),
            "judgment_queue": judgment_queue,
            "judgment_queue_counts": judgment_queue_counts,
            "judgment_queue_truncated": judgment_queue_truncated,
        }
        if scope_slug:
            result["scope"] = scope_report
            result["clean"] = scope_report.get("clean")

        # --- weave queue kinds (M4) — merged into the SAME judgment_queue/
        # judgment_queue_counts/judgment_queue_truncated shape every other
        # kind uses. `store is None` (repository layer unusable) skips all
        # of it, same degradation as ack_unrelated/ack_unfiled above.
        # `scope_pages` is the subgraph slug set _filt() itself uses —
        # None for an unscoped call (no filtering), so every helper's own
        # `scope_pages is not None` check doubles as "is this call scoped
        # at all". None of these three kinds affects `clean` — a judgment
        # call (unlinked_neighbor) or a non-gating mechanical signal
        # (uncategorized_category, rewritten_page) is never worth
        # hard-failing an ingest's completion gate over. -----------------------
        if store is not None:
            scope_pages = set(scope_report["pages"]) if scope_slug else None
            pages_meta = _pages_meta(pages)
            # Fresh conceptual-inbound over the POST-RENDER snapshot (`pages`
            # was reassigned to `sweep3`'s load above, after every mechanical
            # fix this run applied) — NOT the pre-render-loop `conceptual_
            # inbound` local above (that one's scope is deliberately the
            # render loop's own dense-node materialization against the PRE-
            # render graph; reusing it here would judge weave candidates
            # against a graph this same call is about to change).
            conceptual_inbound_final = wg.compute_conceptual_inbound(pages)

            if backend is not None:
                conceptual_adj = _conceptual_adjacency(pages)
                un_items, un_count, un_trunc = _unlinked_neighbor_items(
                    pages, pages_meta, store, conceptual_adj, scope_pages)
                judgment_queue += un_items
                judgment_queue_counts["unlinked_neighbor"] = un_count
                if un_trunc:
                    judgment_queue_truncated.append("unlinked_neighbor")

            uc_items, uc_count, uc_trunc = _uncategorized_category_items(
                pages, pages_meta, store, backend, conceptual_inbound_final, scope_pages)
            judgment_queue += uc_items
            judgment_queue_counts["uncategorized_category"] = uc_count
            if uc_trunc:
                judgment_queue_truncated.append("uncategorized_category")

            rw_items, rw_count, rw_trunc = _rewritten_page_items(pages, store, scope_pages)
            judgment_queue += rw_items
            judgment_queue_counts["rewritten_page"] = rw_count
            if rw_trunc:
                judgment_queue_truncated.append("rewritten_page")

            # Orphan enrichment (critic R7): `candidates` (top-5 semantic
            # rescue targets) needs the embedding backend — omitted, never
            # inferred, when it's absent.
            if backend is not None:
                for item in judgment_queue:
                    if item["kind"] == "orphan":
                        item["candidates"] = rs.related_for_page(store, pages_meta, item["page"], k=5)
            # `judgment_queue`/`_counts`/`_truncated` above are the SAME list/
            # dict objects already stored under `result[...]` (see the earlier
            # `result = {...}` construction) — every mutation above (`+=`,
            # `[...] =`, `.append`) is already visible through `result`, no
            # re-assignment needed.

        if ack_corrected:
            result["corrected"] = ack_corrected

        # --- retrieval (M3): reports the model's availability and sums the
        # read-repair sweep stats across this call's several internal loads
        # (`embedded` was already computed above, before the scan/weave work,
        # so a page this run just embedded is visible to this SAME response's
        # weave-candidate generation — see the comment above).
        repaired = sweep1["repaired"] + sweep2["repaired"] + sweep3["repaired"]
        verdicts_pruned = (sweep1["verdicts_pruned"] + sweep2["verdicts_pruned"]
                           + sweep3["verdicts_pruned"])
        result["retrieval"] = {
            "model": "present" if backend is not None else "absent",
            "embedded": embedded, "repaired": repaired, "verdicts_pruned": verdicts_pruned,
        }
        if backend is None:
            result["retrieval_hint"] = (
                f"embedding model not downloaded — related_pages/semantic candidates/near_matches "
                f"extensions stay omitted, and ingest() will hard-reject, until you run "
                f"`{rs.MODEL_FETCH_REMEDY}`.")
        return result
    finally:
        if store is not None:
            store.close()


def main():
    mcp.run()


if __name__ == "__main__":
    main()
