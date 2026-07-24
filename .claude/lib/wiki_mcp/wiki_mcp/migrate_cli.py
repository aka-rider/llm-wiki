"""wiki_mcp/migrate_cli.py — `wiki-migrate`, the ONE console script that
imports a vault's EXISTING pre-M3 state into `.wiki/wiki.db` (D4b storage
consolidation): every `archive/.sha256/` entry -> a `dedup` row, every
`archive/.extracted/*.md` file -> an `extractions` row, every `wiki/log.md`
entry -> an `ingest_log` row, plus an initial `stat_cache`/FTS population
for every page currently on disk (so the very next tool call's read-repair
sweep finds everything already fresh instead of re-hashing/re-indexing the
whole vault one page at a time).

Idempotent and ADDITIVE-ONLY: every table write here is an upsert (dedup,
extractions, stat_cache) or a plain append that's harmless to repeat
(ingest_log — a plain history table, not an identity registry); nothing
under `archive/`, `wiki/`, or `log.md` is ever deleted, moved, or modified
— this script only ever WRITES into `.wiki/wiki.db`. Run it once right
after upgrading to M3, or any time `.wiki/wiki.db` is deleted/rebuilt and
you want the DB caught back up to the pre-M3 sidecars in one pass instead
of drifting in one page at a time over subsequent tool calls.
"""

import argparse
import os
import re
import sys
from pathlib import Path

# migrate_cli.py -> parents[0]=wiki_mcp (package) [1]=wiki_mcp (project dir,
# contains pyproject.toml) [2]=.claude/lib — the SAME "count parents to the
# project root" idiom server.py uses for its own `_LIB`.
_LIB = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_LIB))
import wiki_graph as wg  # noqa: E402

from wiki_mcp.retrieval.store import (  # noqa: E402
    RetrievalStore,
    log_ingest_event,
    record_dedup,
    record_extraction,
    upsert_page,
)


def _vault_root() -> Path:
    """cwd or `WIKI_ROOT` — the same env var `wiki_mcp.server`/`model_cli`
    both honor, so running this from the vault root (the documented usage)
    or with `WIKI_ROOT` set both target the SAME `.wiki/wiki.db` the MCP
    server will read."""
    return Path(os.environ.get("WIKI_ROOT") or os.getcwd())


# ===========================================================================
# dedup — archive/.sha256/<hash> -> dedup(sha256, archive_rel)
# ===========================================================================

def migrate_dedup(root: Path, store: RetrievalStore) -> dict:
    """Handles both shapes `_register_hash` ever writes (a symlink, or —
    on a filesystem without symlink support — a plain pointer file).
    Returns `{"imported": N, "skipped_broken": N}` — an entry pointing at
    a filename that doesn't exist under `archive/` is counted but never
    imported (a stale pointer isn't a fact worth writing into the
    portable, git-tracked DB; `archive_state_issues` already flags it
    mechanically on every scan)."""
    sha_dir = root / "archive" / ".sha256"
    archive_dir = root / "archive"
    imported = 0
    skipped = 0
    if not sha_dir.is_dir():
        return {"imported": 0, "skipped_broken": 0}
    archive_files = {p.name for p in archive_dir.iterdir() if p.is_file()} if archive_dir.is_dir() else set()
    for entry in sorted(sha_dir.iterdir()):
        hash_name = entry.name
        if entry.is_symlink():
            target = os.path.basename(os.readlink(str(entry)))
        elif entry.is_file():
            try:
                target = entry.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                target = ""
        else:
            continue
        if not target or target not in archive_files:
            skipped += 1
            continue
        record_dedup(store, hash_name, f"archive/{target}")
        imported += 1
    return {"imported": imported, "skipped_broken": skipped}


# ===========================================================================
# extractions — archive/.extracted/<file>.md -> extractions(archive_rel, text)
# ===========================================================================

def migrate_extractions(root: Path, store: RetrievalStore) -> dict:
    extracted_dir = root / "archive" / ".extracted"
    imported = 0
    skipped = 0
    if not extracted_dir.is_dir():
        return {"imported": 0, "skipped_broken": 0}
    for entry in sorted(extracted_dir.iterdir()):
        if not entry.is_file() or not entry.name.endswith(".md"):
            continue
        orig_name = entry.name[:-len(".md")]
        if not orig_name:
            skipped += 1
            continue
        try:
            text = entry.read_text(encoding="utf-8", errors="replace")
        except OSError:
            skipped += 1
            continue
        record_extraction(store, f"archive/{orig_name}", text)
        imported += 1
    return {"imported": imported, "skipped_broken": skipped}


# ===========================================================================
# ingest_log — wiki/log.md -> ingest_log(date, slug, event)
# ===========================================================================

_LOG_ENTRY_RE = re.compile(r"^## \[(\d{4}-\d{2}-\d{2})\] (\S+) \| (.*)$")
_LOG_ARCHIVE_RE = re.compile(r"^-\s*archive:\s*(\S+)")
_LOG_ROOT_RE = re.compile(r"^-\s*root:\s*\[\[([^\]]+)\]\]")


def parse_log_entries(text: str) -> list:
    """Parse `log.md`'s `## [date] kind | title` blocks (each optionally
    followed by `- archive: ...`/`- root: [[slug]]` detail lines — the
    exact shape `ingest()` writes; `housekeep()`'s own summary entries
    have neither) into `[{date, kind, title, archive, root}, ...]`, file
    order. The ONE parser `migrate_ingest_log` and its own test both use,
    so the log format is defined in exactly one place."""
    entries = []
    current = None

    def flush():
        if current is not None:
            entries.append(current)

    for line in text.splitlines():
        m = _LOG_ENTRY_RE.match(line)
        if m:
            flush()
            current = {"date": m.group(1), "kind": m.group(2), "title": m.group(3),
                       "archive": None, "root": None}
            continue
        if current is None:
            continue
        m = _LOG_ARCHIVE_RE.match(line.strip())
        if m:
            current["archive"] = m.group(1)
            continue
        m = _LOG_ROOT_RE.match(line.strip())
        if m:
            current["root"] = m.group(1)
    flush()
    return entries


def migrate_ingest_log(root: Path, store: RetrievalStore) -> dict:
    """One `ingest_log` row per parsed `log.md` block — `slug` from its
    `- root: [[slug]]` line when present (a housekeep summary entry has
    none -> `slug=""`, matching the live dual-write's own convention, see
    `server.housekeep`), `event` a faithful one-line re-join of the
    block's kind/title/archive/root so nothing the original entry said is
    lost. Not deduplicated against rows live dual-write may already have
    inserted for the SAME historical entries — this script is meant to run
    ONCE, right after the M3 upgrade and before any new ingest (see the
    module docstring); a repeat run just appends a second copy of the same
    rows, harmless for a plain history table nothing keys identity off
    of."""
    log_path = root / "log.md"
    if not log_path.is_file():
        return {"imported": 0}
    text = log_path.read_text(encoding="utf-8", errors="replace")
    entries = parse_log_entries(text)
    for e in entries:
        parts = [f"{e['kind']} | {e['title']}"]
        if e["archive"]:
            parts.append(f"archive: {e['archive']}")
        if e["root"]:
            parts.append(f"root: [[{e['root']}]]")
        log_ingest_event(store, e["root"] or "", " | ".join(parts), e["date"])
    return {"imported": len(entries)}


# ===========================================================================
# stat_cache — initial seed for every content page currently on disk
# ===========================================================================

def migrate_stat_cache(root: Path, store: RetrievalStore) -> dict:
    """Populate `stat_cache`/`page_text`/`pages_fts` for every CONTENT
    (non-redirect, non-corrupt) page currently on disk — the same
    `upsert_page` write-through every tool call already does at write
    time, run once up front for the WHOLE vault so the very first post-
    migration tool call's read-repair sweep finds everything already
    fresh (no vault-wide re-hash/re-index the first time someone calls a
    tool after this). Redirect pages are skipped — they don't belong in
    the store, see `server._write_through`'s docstring for why."""
    pages, _archive_files, _listing_issues = wg.build_graph(str(root))
    pages_dir = root / "wiki"
    imported = 0
    for slug, p in pages.items():
        if p.corrupt or p.redirect:
            continue
        path = pages_dir / p.rel_path
        upsert_page(store, slug, path, p.title, p.prose)
        imported += 1
    return {"imported": imported, "total_pages": len(pages)}


# ===========================================================================
# CLI
# ===========================================================================

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="wiki-migrate",
        description="Idempotent, additive-only import of a vault's existing archive/.sha256, "
                     "archive/.extracted, and log.md state into .wiki/wiki.db (D4b), plus an "
                     "initial stat_cache/FTS seed. Never deletes or modifies archive/, wiki/, or "
                     "log.md.",
    )
    parser.parse_args(argv)
    root = _vault_root()
    if not (root / "wiki").is_dir():
        print(f"error: {root} doesn't look like a wiki vault (no wiki/ dir) — set WIKI_ROOT or "
              f"run from the vault root.", file=sys.stderr)
        return 1

    store = RetrievalStore(root)
    try:
        dedup_stats = migrate_dedup(root, store)
        extraction_stats = migrate_extractions(root, store)
        log_stats = migrate_ingest_log(root, store)
        stat_stats = migrate_stat_cache(root, store)

        dedup_rows = store.wiki.execute("SELECT COUNT(*) FROM dedup").fetchone()[0]
        extraction_rows = store.wiki.execute("SELECT COUNT(*) FROM extractions").fetchone()[0]
        ingest_log_rows = store.wiki.execute("SELECT COUNT(*) FROM ingest_log").fetchone()[0]
        stat_rows = store.cache.execute("SELECT COUNT(*) FROM stat_cache").fetchone()[0]
    finally:
        store.close()

    print(f"wiki-migrate: {root}")
    print(f"  dedup:        {dedup_stats['imported']} imported, "
          f"{dedup_stats['skipped_broken']} skipped (broken pointer)")
    print(f"  extractions:  {extraction_stats['imported']} imported, "
          f"{extraction_stats['skipped_broken']} skipped")
    print(f"  ingest_log:   {log_stats['imported']} entries imported from log.md")
    print(f"  stat_cache:   {stat_stats['imported']}/{stat_stats['total_pages']} content pages seeded")
    print(f"  DB totals:    dedup={dedup_rows} extractions={extraction_rows} "
          f"ingest_log={ingest_log_rows} stat_cache={stat_rows}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
