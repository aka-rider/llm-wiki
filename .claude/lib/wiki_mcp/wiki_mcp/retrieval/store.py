"""wiki_mcp/retrieval/store.py — the two-DB sidecar (D4b), and the
read-repair primitives M3's repository layer will call.

Two SQLite databases live under `<vault>/.wiki/` (created if absent):

  `wiki.db`  — PORTABLE, meant to be git-tracked. Zero machine-specific
               columns: embeddings (model-pinned, machine-independent),
               verdicts (the non-rebuildable LLM judgments), the SHA-256
               dedup registry, extraction baselines, the ingest log, and
               model-pin `meta`. A fresh clone gets embeddings + judgments
               for free.
  `cache.db` — LOCAL, gitignored, rebuildable in ~1s: stat validators
               (`stat_cache`), the FTS5 index (`pages_fts`), and this
               store's own plain-text mirror (`page_text`) that backs the
               pure-Python BM25 fallback when FTS5 isn't available.

Both open WAL + `busy_timeout=5000` — parallel lint subagents and
per-worker server processes must never collide or block indefinitely.

Critic R3 (folded in): NOTHING in this module holds a write transaction
open while calling an embedding backend. `pending_embeddings()` is a
read-only diff; `embed_pending()` runs every model call with no transaction
open at all, then stores the results in one short `with store.wiki:` block.

Critic R6 (folded in): `content_hash()` normalizes `\\r\\n`/`\\r` to `\\n`
BEFORE hashing, so an autocrlf clone or a Windows-edited file never
invalidates every embedding and verdict on first contact.
"""

import datetime
import hashlib
import math
import re
import sqlite3
from collections import Counter
from pathlib import Path

import numpy as np


# ===========================================================================
# content identity — the ONE hash function every table below keys off of
# ===========================================================================

def content_hash(title: str, prose: str) -> str:
    """sha256(title + '\\0' + prose), both normalized to LF line endings
    FIRST (critic R6). This is the identity `stat_cache`, `embeddings`, and
    `verdicts` all key off — a page is "the same content" iff this matches,
    regardless of which machine or line-ending convention produced the
    bytes on disk."""
    norm_title = title.replace("\r\n", "\n").replace("\r", "\n")
    norm_prose = prose.replace("\r\n", "\n").replace("\r", "\n")
    payload = f"{norm_title}\0{norm_prose}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _today() -> str:
    return datetime.date.today().isoformat()


def _stat_triple(path: Path):
    st = path.stat()
    return (st.st_ino, st.st_mtime_ns, st.st_size)


# ===========================================================================
# RetrievalStore — owns both connections + schema
# ===========================================================================

class RetrievalStore:
    """Owns the two SQLite sidecars for one vault. Creates `.wiki/` (and
    both DB files, and their schema) if they don't exist yet — there is no
    separate "init" step; opening the store IS the init."""

    def __init__(self, vault_root):
        self.vault_root = Path(vault_root)
        wiki_dir = self.vault_root / ".wiki"
        wiki_dir.mkdir(parents=True, exist_ok=True)
        self.wiki = self._connect(wiki_dir / "wiki.db")
        self.cache = self._connect(wiki_dir / "cache.db")
        self.fts5_available = self._init_cache_schema()
        self._init_wiki_schema()

    @staticmethod
    def _connect(path: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(str(path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def close(self) -> None:
        self.wiki.close()
        self.cache.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _init_wiki_schema(self) -> None:
        with self.wiki:
            self.wiki.execute(
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            self.wiki.execute(
                "CREATE TABLE IF NOT EXISTS embeddings ("
                "content_hash TEXT PRIMARY KEY, slug TEXT NOT NULL, "
                "updated TEXT NOT NULL, vec BLOB NOT NULL)"
            )
            self.wiki.execute(
                "CREATE INDEX IF NOT EXISTS embeddings_slug ON embeddings(slug)"
            )
            self.wiki.execute(
                "CREATE TABLE IF NOT EXISTS verdicts ("
                "a TEXT NOT NULL, b TEXT NOT NULL, "
                "a_hash TEXT NOT NULL, b_hash TEXT NOT NULL, "
                "date TEXT NOT NULL, PRIMARY KEY (a, b))"
            )
            self.wiki.execute(
                "CREATE TABLE IF NOT EXISTS dedup ("
                "sha256 TEXT PRIMARY KEY, archive_rel TEXT NOT NULL)"
            )
            self.wiki.execute(
                "CREATE TABLE IF NOT EXISTS extractions ("
                "archive_rel TEXT PRIMARY KEY, text TEXT NOT NULL)"
            )
            self.wiki.execute(
                "CREATE TABLE IF NOT EXISTS ingest_log ("
                "date TEXT NOT NULL, slug TEXT NOT NULL, event TEXT NOT NULL)"
            )
            # M4: `unfiled_acks` is `verdicts`' single-page twin —
            # `housekeep(ack_unfiled=...)`'s durable record that a dense
            # `uncategorized_category` candidate was deliberately left
            # unfiled, hash-keyed for the SAME Ship-of-Theseus invalidation
            # `verdicts` gets (see `prune_stale_unfiled_acks`).
            self.wiki.execute(
                "CREATE TABLE IF NOT EXISTS unfiled_acks ("
                "slug TEXT PRIMARY KEY, content_hash TEXT NOT NULL, date TEXT NOT NULL)"
            )
            # M4: `pending_rejudge` is the durable event log behind the
            # `rewritten_page` queue kind — a slug lands here exactly once
            # (INSERT OR IGNORE) whenever `prune_stale_verdicts`/`prune_
            # stale_unfiled_acks` discovers that ITS OWN content hash
            # changed, invalidating a verdict or ack that named it. Housekeep
            # peeks it (`peek_pending_rejudge`), emits a queue item per
            # still-live page, and clears ONLY the emitted rows
            # (`clear_pending_rejudge`) — a page over the per-kind cap or
            # outside this call's `scope` stays queued for a later run
            # instead of being silently dropped.
            self.wiki.execute(
                "CREATE TABLE IF NOT EXISTS pending_rejudge (slug TEXT PRIMARY KEY)"
            )

    def _init_cache_schema(self) -> bool:
        """Returns whether FTS5 is available in this Python's sqlite3 build
        (verified present in this repo's uv venv — SQLite 3.47.1 — but
        probed rather than assumed, since the pure-Python `bm25_rank`
        fallback exists precisely for the environment where it isn't)."""
        with self.cache:
            self.cache.execute(
                "CREATE TABLE IF NOT EXISTS stat_cache ("
                "slug TEXT PRIMARY KEY, inode INTEGER, mtime_ns INTEGER, "
                "size INTEGER, content_hash TEXT NOT NULL)"
            )
            self.cache.execute(
                "CREATE TABLE IF NOT EXISTS fts_state ("
                "slug TEXT PRIMARY KEY, content_hash TEXT NOT NULL)"
            )
            # This store's own plain-text mirror — always kept in sync by
            # `upsert_page` regardless of FTS5 availability. It backs the
            # pure-Python BM25 fallback (`_bm25_fallback`) so that path
            # never depends on the FTS5 virtual table existing at all, and
            # it's cheap: cache.db is local/gitignored/rebuildable, so
            # storing page text here duplicates nothing portable.
            self.cache.execute(
                "CREATE TABLE IF NOT EXISTS page_text ("
                "slug TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL)"
            )
        try:
            with self.cache:
                self.cache.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5("
                    "slug UNINDEXED, title, body, "
                    "tokenize='unicode61 remove_diacritics 2')"
                )
            return True
        except sqlite3.OperationalError:
            return False


# ===========================================================================
# read-repair primitives (D4) — M3's repository layer calls these directly
# ===========================================================================

def validate(store: RetrievalStore, slug: str, path: Path, title: str, prose: str) -> dict:
    """Stat-triple-first, sha-fallback validator for ONE page.

    Fast path: `(inode, mtime_ns, size)` matches the cached row -> `fresh`,
    no hashing needed (this is the ~10-20ms-for-the-whole-vault path D4
    promises). A mismatch — including the routine atomic-save-via-rename
    case, which always changes inode — falls back to `content_hash`, the
    only way to distinguish "moved but byte-identical" from "actually
    edited". Returns `{fresh, changed, content_hash}`; the caller decides
    whether `changed` means "re-embed and prune this page's verdicts"."""
    row = store.cache.execute(
        "SELECT inode, mtime_ns, size, content_hash FROM stat_cache WHERE slug = ?",
        (slug,),
    ).fetchone()
    cur_triple = _stat_triple(path)
    if row is not None and tuple(row[:3]) == cur_triple:
        return {"fresh": True, "changed": False, "content_hash": row[3]}
    new_hash = content_hash(title, prose)
    changed = row is None or row[3] != new_hash
    return {"fresh": False, "changed": changed, "content_hash": new_hash}


def upsert_page(store: RetrievalStore, slug: str, path: Path, title: str, prose: str) -> str:
    """Refresh `stat_cache` + `page_text` (+ `pages_fts` when available) for
    one page — called after a write, or after `validate()` finds a change.
    Always recomputes the hash (one sha256 over a page body — cheap); a
    caller that already knows the content is unchanged (`validate()`'s
    `fresh: True`) can skip calling this entirely. Returns the content_hash
    written, so callers don't have to recompute it themselves."""
    triple = _stat_triple(path)
    h = content_hash(title, prose)
    with store.cache:
        store.cache.execute(
            "INSERT INTO stat_cache(slug, inode, mtime_ns, size, content_hash) "
            "VALUES (?,?,?,?,?) "
            "ON CONFLICT(slug) DO UPDATE SET inode=excluded.inode, "
            "mtime_ns=excluded.mtime_ns, size=excluded.size, "
            "content_hash=excluded.content_hash",
            (slug, triple[0], triple[1], triple[2], h),
        )
        store.cache.execute(
            "INSERT INTO page_text(slug, title, body) VALUES (?,?,?) "
            "ON CONFLICT(slug) DO UPDATE SET title=excluded.title, body=excluded.body",
            (slug, title, prose),
        )
        store.cache.execute(
            "INSERT INTO fts_state(slug, content_hash) VALUES (?,?) "
            "ON CONFLICT(slug) DO UPDATE SET content_hash=excluded.content_hash",
            (slug, h),
        )
        if store.fts5_available:
            store.cache.execute("DELETE FROM pages_fts WHERE slug = ?", (slug,))
            store.cache.execute(
                "INSERT INTO pages_fts(slug, title, body) VALUES (?,?,?)", (slug, title, prose)
            )
    return h


def get_page_texts(store: RetrievalStore, slugs) -> dict:
    """Bulk-fetch `(title, body)` from this store's own `page_text` mirror
    for the given slugs — `neighbor_pairs`' lexical-ranking signal needs
    each page's own text to build its BM25 self-query, and `page_text` is
    kept in sync by `upsert_page` regardless of FTS5 availability (see
    module docstring), so this never depends on the FTS5 virtual table
    existing. Slugs with no row (never upserted) are simply absent from the
    result — the caller treats that as empty text, not an error."""
    slugs = list(slugs)
    if not slugs:
        return {}
    placeholders = ",".join("?" for _ in slugs)
    rows = store.cache.execute(
        f"SELECT slug, title, body FROM page_text WHERE slug IN ({placeholders})",
        slugs,
    ).fetchall()
    return {slug: (title, body) for slug, title, body in rows}


def remove_slug(store: RetrievalStore, slug: str) -> None:
    """Remove one page from every derived-state table keyed by slug —
    `merge()`'s loser cleanup, or read-repair discovering a deleted file.
    Deliberately leaves `embeddings` alone: its PK is `content_hash`, not
    slug, so a removed page's old vector row is simply orphaned (harmless —
    nothing can look it up by a dead slug; a future GC pass can sweep
    orphaned vectors, but leaving them is never a correctness issue)."""
    with store.cache:
        store.cache.execute("DELETE FROM stat_cache WHERE slug = ?", (slug,))
        store.cache.execute("DELETE FROM fts_state WHERE slug = ?", (slug,))
        store.cache.execute("DELETE FROM page_text WHERE slug = ?", (slug,))
        if store.fts5_available:
            store.cache.execute("DELETE FROM pages_fts WHERE slug = ?", (slug,))


# ===========================================================================
# verdicts — the non-rebuildable LLM judgments, Ship-of-Theseus invalidated
# ===========================================================================

def record_verdict(store: RetrievalStore, a: str, b: str, a_hash: str, b_hash: str,
                    date: str = None) -> None:
    """Persist one judged pair, canonicalized to `(min(a,b), max(a,b))` slug
    order so `(a, b)` and `(b, a)` are always the SAME row — pairs are
    undirected. Both content hashes are stored WITH the verdict so a later
    edit to either page invalidates it automatically (`valid_verdicts`/
    `prune_stale_verdicts`) instead of silently going stale."""
    lo, hi = (a, b) if a <= b else (b, a)
    lo_hash, hi_hash = (a_hash, b_hash) if a <= b else (b_hash, a_hash)
    with store.wiki:
        store.wiki.execute(
            "INSERT INTO verdicts(a, b, a_hash, b_hash, date) VALUES (?,?,?,?,?) "
            "ON CONFLICT(a, b) DO UPDATE SET a_hash=excluded.a_hash, "
            "b_hash=excluded.b_hash, date=excluded.date",
            (lo, hi, lo_hash, hi_hash, date or _today()),
        )


def valid_verdicts(store: RetrievalStore, current_hashes: dict) -> set:
    """`current_hashes`: slug -> current content_hash, supplied by the
    caller (who already has the fresh pages post read-repair). Returns the
    set of `(a, b)` pairs whose STORED hashes still match — a row where
    either side has since been rewritten is silently excluded (read-only;
    `prune_stale_verdicts` is the GC half that actually deletes such rows).
    A slug absent from `current_hashes` (deleted page) invalidates its
    verdicts too, since it can't match anything."""
    rows = store.wiki.execute("SELECT a, b, a_hash, b_hash FROM verdicts").fetchall()
    return {
        (a, b) for a, b, a_hash, b_hash in rows
        if current_hashes.get(a) == a_hash and current_hashes.get(b) == b_hash
    }


def prune_stale_verdicts(store: RetrievalStore, current_hashes: dict) -> int:
    """Delete every verdict row whose stored hash no longer matches
    `current_hashes` (the Ship-of-Theseus GC pass — housekeep calls this;
    `valid_verdicts` is the read-only twin ordinary queries use). Returns
    the number of rows removed, so a caller can report it.

    M4: also feeds `pending_rejudge` (via `mark_rejudge`) for every slug
    that's STILL a live page (present in `current_hashes`) but under a
    DIFFERENT hash than the pruned row stored — i.e. the page was actually
    rewritten, not deleted. A slug absent from `current_hashes` (deleted/
    corrupt/redirected away) is excluded: there's no page left to write a
    rejudged link sentence on, so queuing it would be a dead end."""
    rows = store.wiki.execute("SELECT a, b, a_hash, b_hash FROM verdicts").fetchall()
    stale = [
        (a, b) for a, b, a_hash, b_hash in rows
        if current_hashes.get(a) != a_hash or current_hashes.get(b) != b_hash
    ]
    rejudge = set()
    for a, b, a_hash, b_hash in rows:
        if current_hashes.get(a) not in (None, a_hash):
            rejudge.add(a)
        if current_hashes.get(b) not in (None, b_hash):
            rejudge.add(b)
    if stale:
        with store.wiki:
            store.wiki.executemany("DELETE FROM verdicts WHERE a=? AND b=?", stale)
    if rejudge:
        mark_rejudge(store, rejudge)
    return len(stale)


# ===========================================================================
# unfiled_acks — verdicts' single-page twin (M4: `ack_unfiled`)
# ===========================================================================

def record_unfiled_ack(store: RetrievalStore, slug: str, content_hash: str, date: str = None) -> None:
    """Persist one deliberately-unfiled `uncategorized_category` acknowledgment
    — same Ship-of-Theseus shape as `record_verdict`, one page instead of a
    pair."""
    with store.wiki:
        store.wiki.execute(
            "INSERT INTO unfiled_acks(slug, content_hash, date) VALUES (?,?,?) "
            "ON CONFLICT(slug) DO UPDATE SET content_hash=excluded.content_hash, "
            "date=excluded.date",
            (slug, content_hash, date or _today()),
        )


def valid_unfiled_acks(store: RetrievalStore, current_hashes: dict) -> set:
    """Slugs whose `unfiled_acks` row's stored hash still matches
    `current_hashes` — `uncategorized_category` detection excludes these.
    Read-only twin of `prune_stale_unfiled_acks`, mirroring `valid_
    verdicts`/`prune_stale_verdicts`."""
    rows = store.wiki.execute("SELECT slug, content_hash FROM unfiled_acks").fetchall()
    return {slug for slug, h in rows if current_hashes.get(slug) == h}


def prune_stale_unfiled_acks(store: RetrievalStore, current_hashes: dict) -> int:
    """Delete every `unfiled_acks` row whose stored hash no longer matches
    `current_hashes`, feeding `pending_rejudge` for any slug that's still a
    live page under a new hash — same shape as `prune_stale_verdicts`,
    one page instead of a pair. Returns the number of rows removed."""
    rows = store.wiki.execute("SELECT slug, content_hash FROM unfiled_acks").fetchall()
    stale = [slug for slug, h in rows if current_hashes.get(slug) != h]
    rejudge = {slug for slug in stale if current_hashes.get(slug) is not None}
    if stale:
        with store.wiki:
            store.wiki.executemany("DELETE FROM unfiled_acks WHERE slug=?", [(s,) for s in stale])
    if rejudge:
        mark_rejudge(store, rejudge)
    return len(stale)


# ===========================================================================
# pending_rejudge — the `rewritten_page` queue kind's durable event log
# ===========================================================================

def mark_rejudge(store: RetrievalStore, slugs) -> None:
    """Queue every slug in `slugs` for a future `rewritten_page` item
    (INSERT OR IGNORE — a slug already pending stays pending exactly once,
    no duplicate/count inflation from being invalidated by more than one
    stale verdict/ack in the same sweep). The ONE writer of this table;
    `prune_stale_verdicts`/`prune_stale_unfiled_acks` are its only callers."""
    slugs = sorted(set(slugs))
    if not slugs:
        return
    with store.wiki:
        store.wiki.executemany(
            "INSERT OR IGNORE INTO pending_rejudge(slug) VALUES (?)", [(s,) for s in slugs]
        )


def peek_pending_rejudge(store: RetrievalStore) -> list:
    """Read-only: every slug currently queued for rejudgment, sorted.
    Housekeep is the only reader — it decides what's actually emittable
    (still a live page, in scope, under the per-kind cap) before clearing
    anything, so this never deletes on its own."""
    rows = store.wiki.execute("SELECT slug FROM pending_rejudge ORDER BY slug").fetchall()
    return [r[0] for r in rows]


def clear_pending_rejudge(store: RetrievalStore, slugs) -> None:
    """Delete exactly the given slugs from `pending_rejudge` — housekeep
    calls this ONLY for the `rewritten_page` items it actually emitted this
    run ("cleared when emitted"); anything left uncleared (over the cap, or
    outside this call's `scope`) stays queued for a later run rather than
    being silently dropped."""
    slugs = list(slugs)
    if not slugs:
        return
    with store.wiki:
        store.wiki.executemany("DELETE FROM pending_rejudge WHERE slug=?", [(s,) for s in slugs])


# ===========================================================================
# embeddings — pending diff (read-only) + embed OUTSIDE any write lock
# (critic R3)
# ===========================================================================

def pending_embeddings(store: RetrievalStore) -> list:
    """`[(slug, content_hash), ...]` for every page in `stat_cache` whose
    CURRENT content_hash has no row in `embeddings` yet. A plain diff over
    two small in-memory sets, computed in Python rather than a cross-database
    SQL JOIN (the two tables live in separate `.db` files/connections by
    design — see the module docstring) — at this vault's scale (hundreds of
    pages) that costs nothing and keeps the two databases genuinely
    independent, no ATTACH needed. Read-only; opens no write transaction."""
    stat_rows = store.cache.execute("SELECT slug, content_hash FROM stat_cache").fetchall()
    have = {row[0] for row in store.wiki.execute("SELECT content_hash FROM embeddings").fetchall()}
    return [(slug, h) for slug, h in stat_rows if h not in have]


def embed_pending(store: RetrievalStore, backend, pages: dict) -> int:
    """Embed every page `pending_embeddings()` names AND that's present in
    `pages` (slug -> (title, prose), supplied by the caller, who already
    holds the parsed pages in memory — this store never caches page bodies
    itself, `page_text` in cache.db is a SEPARATE local mirror for the BM25
    fallback, not this function's input).

    Critic R3: the model calls happen in this loop with NO sqlite
    transaction open at all — only the final INSERT is one short write
    transaction (`with store.wiki:`), so a slow batch of embedding calls
    never holds the write lock and never blocks a parallel writer. Returns
    the number of pages actually embedded."""
    pending = [(slug, h) for slug, h in pending_embeddings(store) if slug in pages]
    if not pending:
        return 0
    now = _today()
    rows = []
    for slug, h in pending:
        title, prose = pages[slug]
        vec = backend.embed_page(title, prose)
        rows.append((h, slug, now, np.asarray(vec, dtype=np.float32).tobytes()))
    with store.wiki:
        store.wiki.executemany(
            "INSERT OR REPLACE INTO embeddings(content_hash, slug, updated, vec) "
            "VALUES (?, ?, ?, ?)",
            rows,
        )
    return len(rows)


def remove_embeddings(store: RetrievalStore, slug: str) -> None:
    """Delete every `embeddings` row for `slug` — `merge()`'s loser cleanup
    ONLY. Ordinary read-repair deletion (`remove_slug`, above) deliberately
    leaves orphaned embedding rows alone (harmless — nothing can look them
    up by a dead slug, see its own docstring); `merge()` is different: the
    slug's underlying CONCEPT has been redefined to point at `survivor`, so
    the loser's OLD vector must not keep surfacing in `related_for_*`/
    `neighbor_pairs` ranked under a slug that no longer represents that
    content."""
    with store.wiki:
        store.wiki.execute("DELETE FROM embeddings WHERE slug = ?", (slug,))


def get_embeddings(store: RetrievalStore, hash_by_slug: dict) -> dict:
    """Bulk-fetch current embeddings for a slug -> content_hash map (the
    caller's own fresh, post-read-repair view). Only rows whose (slug,
    content_hash) matches EXACTLY are returned — a page that's changed
    since it was last embedded is silently absent, which is correct: it's
    "not embedded yet" from this call's point of view, and
    `pending_embeddings()` is what will pick it up. One query per slug
    (simplest, and plenty fast at this vault's scale — hundreds, not
    millions, of pages) rather than a paired (slug, hash) IN-clause, which
    SQLite has no single-placeholder-list form for anyway."""
    result = {}
    for slug, h in hash_by_slug.items():
        row = store.wiki.execute(
            "SELECT vec FROM embeddings WHERE content_hash = ? AND slug = ?", (h, slug)
        ).fetchone()
        if row is not None:
            result[slug] = np.frombuffer(row[0], dtype=np.float32)
    return result


# ===========================================================================
# dedup / extractions / ingest_log — plain keyed accessors over the
# migration-target tables (D4b replaces archive/.sha256/ and
# archive/.extracted/ and wiki/log.md; the migration itself is M3+)
# ===========================================================================

def record_dedup(store: RetrievalStore, sha256: str, archive_rel: str) -> None:
    with store.wiki:
        store.wiki.execute(
            "INSERT INTO dedup(sha256, archive_rel) VALUES (?, ?) "
            "ON CONFLICT(sha256) DO UPDATE SET archive_rel=excluded.archive_rel",
            (sha256, archive_rel),
        )


def lookup_dedup(store: RetrievalStore, sha256: str):
    row = store.wiki.execute("SELECT archive_rel FROM dedup WHERE sha256 = ?", (sha256,)).fetchone()
    return row[0] if row else None


def record_extraction(store: RetrievalStore, archive_rel: str, text: str) -> None:
    with store.wiki:
        store.wiki.execute(
            "INSERT INTO extractions(archive_rel, text) VALUES (?, ?) "
            "ON CONFLICT(archive_rel) DO UPDATE SET text=excluded.text",
            (archive_rel, text),
        )


def lookup_extraction(store: RetrievalStore, archive_rel: str):
    row = store.wiki.execute(
        "SELECT text FROM extractions WHERE archive_rel = ?", (archive_rel,)
    ).fetchone()
    return row[0] if row else None


def log_ingest_event(store: RetrievalStore, slug: str, event: str, date: str = None) -> None:
    with store.wiki:
        store.wiki.execute(
            "INSERT INTO ingest_log(date, slug, event) VALUES (?, ?, ?)",
            (date or _today(), slug, event),
        )


# ===========================================================================
# bm25_rank — FTS5 fast path + pure-Python fallback, same signature
# ===========================================================================

def _bm25_tokenize(text: str) -> list:
    return re.findall(r"[^\W\d_]+", (text or "").lower())


def bm25_rank(store: RetrievalStore, query_terms: list, limit: int = 20) -> list:
    """Rank pages by BM25 relevance to `query_terms` — a list of ALREADY
    lowercased/deduped/capped tokens (term hygiene is `search.py`'s job,
    not this chokepoint's). Returns `[(slug, score), ...]`, HIGHER score is
    ALWAYS better, sorted descending — true regardless of which
    implementation ran, so callers never need to know:

      - `store.fts5_available` -> SQLite's native FTS5 `bm25()` (title
        weighted 3.0, body 1.0, per CONVENTIONS' page-format weighting);
        FTS5's own `bm25()` returns a "lower is better" value by SQLite
        convention, so this wrapper negates it to match this function's
        "higher is better" contract.
      - otherwise -> `_bm25_fallback`, a small pure-Python BM25 over
        `page_text` (this store's own plain-text mirror, always kept in
        sync by `upsert_page` regardless of FTS5 availability) — verified
        unnecessary in this repo's own uv venv (SQLite 3.47.1 has FTS5),
        but keeps this package portable to one that doesn't.
    """
    if not query_terms:
        return []
    if store.fts5_available:
        return _bm25_fts5(store, query_terms, limit)
    return _bm25_fallback(store, query_terms, limit)


def _bm25_fts5(store: RetrievalStore, query_terms: list, limit: int) -> list:
    match_query = " OR ".join(f'"{t}"' for t in query_terms)  # each term double-quoted
    # -> a literal-token OR match; never interpreted as FTS5 query syntax,
    # so a term drawn from arbitrary page text can't inject FTS5 operators.
    rows = store.cache.execute(
        "SELECT slug, bm25(pages_fts, 3.0, 1.0) AS score FROM pages_fts "
        "WHERE pages_fts MATCH ? ORDER BY score LIMIT ?",
        (match_query, limit),
    ).fetchall()
    return [(slug, -score) for slug, score in rows]


def _bm25_fallback(store: RetrievalStore, query_terms: list, limit: int,
                    k1: float = 1.5, b: float = 0.75, title_weight: int = 3) -> list:
    """Pure-Python Okapi BM25 over `page_text` — same ranking model as
    SQLite's `bm25()`, minus its C-level speed. Title/body weighting is
    approximated by repeating each title token `title_weight` times before
    scoring (crude but simple, and simplicity is worth more here than
    matching FTS5's internal weighting to the decimal — this path only
    exists as a fallback for a Python build without the FTS5 extension)."""
    rows = store.cache.execute("SELECT slug, title, body FROM page_text").fetchall()
    if not rows:
        return []
    query_set = set(query_terms)
    docs = []
    for slug, title, body in rows:
        tokens = _bm25_tokenize(title) * title_weight + _bm25_tokenize(body)
        docs.append((slug, tokens))
    n_docs = len(docs)
    total_len = sum(len(toks) for _, toks in docs)
    avg_len = (total_len / n_docs) if n_docs else 0.0
    doc_freq = Counter()
    for _, toks in docs:
        doc_freq.update(set(toks) & query_set)
    scored = []
    for slug, toks in docs:
        if not toks:
            continue
        term_freq = Counter(toks)
        dl = len(toks)
        score = 0.0
        for term in query_terms:
            f = term_freq.get(term, 0)
            if f == 0:
                continue
            n_qi = doc_freq.get(term, 0)
            idf = math.log(1 + (n_docs - n_qi + 0.5) / (n_qi + 0.5))
            score += idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / avg_len))
        if score > 0:
            scored.append((slug, score))
    scored.sort(key=lambda pair: -pair[1])
    return scored[:limit]
