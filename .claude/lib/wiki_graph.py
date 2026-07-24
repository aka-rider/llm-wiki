#!/usr/bin/env python3
"""
wiki_graph.py — deterministic, read-only health scan of a wiki/ tree.

Post-refactor scanner ("pages + links, nothing else"). The whole ontology is
PAGE and LINK plus a source chain that must terminate in `archive/`. This
module computes only mechanical, code-derivable facts about that graph — no
judgment, no LLM. `housekeep()` in wiki_mcp/server.py imports it directly;
the CLI below stays available as read-only "eyes" for a human or an agent
that wants to look without going through the MCP.

`parse_page()`/`render_page()` are the ONLY two functions in this whole
codebase that touch the on-disk page format — everything else (the scanner
below, and every wiki_mcp/server.py tool) consumes the `Page` dataclass they
produce/consume. This is deliberate: the page file used to BE the data
structure, with every component re-parsing it via its own partial lexer
(fence-aware here, not there; inline-code-aware here, not there) — a whole
class of bugs came from those lexers disagreeing. One parser, one renderer,
one typed model in between.

Usage:
    python3 .claude/lib/wiki_graph.py                  # JSON to stdout
    python3 .claude/lib/wiki_graph.py --format text    # human-readable
    python3 .claude/lib/wiki_graph.py --root .         # vault root (default: cwd)
    python3 .claude/lib/wiki_graph.py --scope duckdb   # restrict issues to one root's subgraph

Exit code is 0 unless the wiki/ directory can't be found.
"""

import argparse
import difflib
import json
import os
import re
import sqlite3  # stdlib only (critic B1) — never wiki_mcp.retrieval; this
# module reads the M3 DB-consolidated dedup/extractions tables directly so
# it stays importable with no third-party dependency beyond PyYAML.
import sys
import unicodedata
import zlib
from collections import defaultdict
from dataclasses import dataclass
from urllib.parse import quote

import yaml  # hard dependency — the ONE parser/serializer, shared by scanner + writer

# --- thresholds ---------------------------------------------------------
SOFT_CAP_WORDS = 1500
SOFT_CAP_LINES = 400
HARD_CAP_WORDS = 2500
HARD_CAP_LINES = 800
# A page whose inbound-link count reaches this is a de-facto hub — a dense
# node in the link graph. housekeep() materializes a "## Referenced by"
# listing section on it; the scanner just reports which pages qualify and
# whether the section is present/stale.
DENSE_INBOUND_THRESHOLD = 6
TITLE_MAX_LEN = 80
NEAR_DUP_CUTOFF = 0.72
# A pinned quote shorter than this is too short to be a substantive claim
# (below the "short" degenerate-quote flag) — advisory only, never a hard
# gate (see `degenerate_quote_issues`).
DEGENERATE_QUOTE_MIN_CHARS = 15
# --- source-substance thresholds (see `source_substance`) ----------------
# Calibrated 2026-07-19 against this vault's own labeled corpus: 405 real
# text sources >=120 bytes compress to zlib ratio 0.15-0.85 (worst real:
# 0.854), while gutted garbage (hex registry pointers) sits at 0.915-0.951 —
# 0.90 splits the gap with margin on both sides. Below ~120 bytes zlib
# header overhead dominates (tiny real sources show ratio >1.0) and NO
# statistical measure separates an 82-byte hex stub from a 19-byte legit
# URL bookmark, so under the floor the verdict is "thin" (a deliberate-drop
# question, not a measurement). Shannon byte entropy was evaluated and
# REJECTED: garbage hex (4.1-4.4 bits/byte) lands dead center of real
# prose's 2.75-6.0 range.
SOURCE_MEASURABLE_BYTES = 120
SOURCE_RATIO_MAX = 0.90   # above: incompressible (hex/base64/binary junk)
SOURCE_RATIO_MIN = 0.05   # below: degenerate repetition (real minimum: 0.152)

# --- M5: deterministic source-form classification -------------------------
# The six mechanical categories a source's ARCHIVED ORIGINAL can classify
# as — see `source_form()`. Never hand-minted, never stored in any page's
# frontmatter (derived fresh every time from the archive filename + its
# extraction head — see `wiki_mcp/server.py`'s `_ensure_form_link`/`_root_
# form_slug`), and — because they are code-maintained, single-conceptual-
# out-link category pages by construction — exempted from three places a
# real coined concept page would otherwise legitimately be gated by: the
# scanner's near-dupe token-prefix pass and `ungrounded_titles` (below),
# and `wiki_mcp/server.py`'s `mint()`-time `_token_prefix_matches` gate —
# without this, a genuinely new "video" CONCEPT page could never be minted
# once "video-source" exists (`token_prefix_pair("video", "video-source")`
# is True by construction: "video" is a strict hyphen-token prefix of
# "video-source").
FORM_SLUGS = frozenset({
    "image-source", "video-source", "audio-source", "pdf-source",
    "book-source", "webpage-source",
})

# Extension (lowercase, with leading dot) -> FORM_SLUGS member, for every
# form determinable from the archived file's extension ALONE.
_FORM_EXT_TABLE = {
    ".png": "image-source", ".jpg": "image-source", ".jpeg": "image-source",
    ".gif": "image-source", ".webp": "image-source", ".svg": "image-source",
    ".heic": "image-source", ".bmp": "image-source", ".tiff": "image-source",
    ".pdf": "pdf-source",
    ".epub": "book-source", ".mobi": "book-source", ".azw3": "book-source",
    ".mp4": "video-source", ".mov": "video-source", ".webm": "video-source",
    ".mkv": "video-source",
    ".mp3": "audio-source", ".m4a": "audio-source", ".wav": "audio-source",
    ".flac": "audio-source", ".ogg": "audio-source",
    ".html": "webpage-source", ".htm": "webpage-source",
}

# Extensions with no form determinable from the extension alone — a plain
# text/markdown/URL-bookmark file's form (if any) depends on WHAT its first
# line actually says (see `source_form()`'s sniff branch).
_FORM_SNIFF_EXTS = frozenset({".md", ".txt", ".markdown", ".url"})

_FORM_VIDEO_HOSTS = ("youtube.com", "youtu.be", "vimeo.com")

# A bare leading URL — the ONE shape `source_form()`'s sniff branch acts on;
# anything else (an ordinary prose note, even one that happens to open with
# a sentence mentioning a URL later on) is a plain text note, form = None.
_FORM_BARE_URL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://\S+$")


def source_form(archive_rel, head_text=""):
    """Pure, deterministic classification of an archived source's FORM (M5,
    D6) — never stored (see the `FORM_SLUGS` docstring above for why).
    Two-stage:

      1. Extension lookup (`_FORM_EXT_TABLE`) — covers every binary/media
         format outright, no `head_text` needed.
      2. For a `_FORM_SNIFF_EXTS` extension (`.md`/`.txt`/`.markdown`/
         `.url` — a source whose bytes ARE text, so its "form" isn't
         obvious from the extension alone): sniff `head_text`'s first
         non-blank line (the caller passes the extraction's own first
         ~2KB — this function does no I/O itself, see `wiki_mcp/server.
         py`'s `_root_form_slug`). A BARE leading URL (the whole line,
         nothing else — `_FORM_BARE_URL_RE`) classifies as `video-source`
         when its host is youtube.com/youtu.be/vimeo.com (or a subdomain),
         else `webpage-source`. Anything else — including a note that
         merely MENTIONS a URL mid-sentence — is a plain text note: `None`,
         deliberately no everything-hub for ordinary prose (see the M5
         plan's own rationale).

    Every other extension (unlisted, uncommon, or missing) also returns
    `None` — an unrecognized form is not a form, never a fallback guess.
    """
    name = os.path.basename(str(archive_rel))
    ext = os.path.splitext(name)[1].lower()
    form = _FORM_EXT_TABLE.get(ext)
    if form is not None:
        return form
    if ext not in _FORM_SNIFF_EXTS:
        return None
    first_line = next((ln.strip() for ln in str(head_text).splitlines() if ln.strip()), "")
    if not _FORM_BARE_URL_RE.match(first_line):
        return None
    host = first_line.split("://", 1)[1].split("/", 1)[0].lower()
    host = host.rsplit("@", 1)[-1]  # userinfo@host, if present
    host = host.split(":", 1)[0]    # host:port, if present
    if host.startswith("www."):
        host = host[4:]
    if any(host == h or host.endswith("." + h) for h in _FORM_VIDEO_HOSTS):
        return "video-source"
    return "webpage-source"


# Vault-wide hygiene categories that a `scope=` scan never filters to one
# root's subgraph (see `scan()`'s `_filt` usage below): `non_canonical_
# filename`/`slug_collision` are a page identity/filename hazard, not a
# content fact; `unrooted_archive_files`/`archive_state` aren't even keyed
# by a page slug; `duplicate_roots` is inherently cross-root, so `_filt`'s
# single-page-key pattern can't place it in one subgraph. Exposed at module
# level (not a local in `scan()`) so `wiki_mcp/server.py`'s `housekeep()`
# can collapse these SAME categories to bare counts in a scoped response —
# the ONE list of "which categories are vault-wide, not per-ingest", so the
# scanner and the writer can never disagree on it.
SCOPE_UNFILTERED_CATEGORIES = frozenset({
    "non_canonical_filename", "slug_collision", "unrooted_archive_files",
    "archive_state", "duplicate_roots", "source_substance",
})

WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
# The one redirect marker merge()/mint() ever writes: a single sentence body
# "See [[survivor]]." — case-insensitive so a hand-fixed capitalization still
# reads as a redirect.
REDIRECT_RE = re.compile(r"^See\s+\[\[([^\]|#]+)", re.IGNORECASE)
ARCHIVE_PREFIX = "archive/"

_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})")
_FENCE_CLOSE_RE = re.compile(r"^(`{3,}|~{3,})\s*$")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")

# quote-pinned claim: `"<quote>" ([[source-slug]])` — the blockquote marker
# ("> ") is optional so both `> "..." ([[x]])` and inline `"..." ([[x]])`
# forms are caught. Deliberately permissive; this is an advisory scanner
# check, not a strict grammar.
_QUOTE_CLAIM_RE = re.compile(r'"([^"]{3,500})"\s*\(\[\[([^\]|#]+)')

# The FULL attribution shape (quote + the enclosing `([[...]])`, unlike
# `_QUOTE_CLAIM_RE` above which stops at the source name) — captures group(1)
# as the exact `[[...]]` span so a caller can tell whether one SPECIFIC
# `[[link]]` occurrence (matched separately by `WIKILINK_RE`) is a quote-pin
# ATTRIBUTION link (provenance — an unresolved one must hard-reject) versus
# an ordinary prose link (navigation — safe to downgrade to plain text). See
# `quote_attribution_link_spans`.
_ATTRIBUTION_LINK_RE = re.compile(r'"[^"]{3,500}"\s*\((\[\[[^\]]+\]\])\)')

# The same FULL attribution shape as `_ATTRIBUTION_LINK_RE`, but with the
# QUOTE ITSELF also captured (group(1); group(2) is the `[[...]]` span) —
# `_ATTRIBUTION_LINK_RE` only ever needs the link span for its callers, but
# `scrub_self_attributed_quotes` needs to rebuild the match minus its
# attribution suffix, which requires the quote's own boundary.
_SELF_ATTRIBUTION_RE = re.compile(r'("[^"]{3,500}")\s*\((\[\[[^\]]+\]\])\)')

# A BARE blockquote-pinned quote: a real Markdown blockquote LINE (`>` at
# line start, MULTILINE-anchored — deliberately NOT the permissive "'>' can
# appear anywhere" shape `_QUOTE_CLAIM_RE` uses, since a bare quote has no
# `([[source]])` to disambiguate it from a `>` that's just mid-sentence
# punctuation) whose quoted text carries no attribution at all. This is the
# shape `iter_quote_claims`/`_QUOTE_CLAIM_RE` never covered — the escape a
# mutated word inside `> "…"` (no trailing `([[x]])`) sailed straight
# through the scanner with zero errors.
_BARE_QUOTE_LINE_RE = re.compile(r'^>\s*"([^"]{3,500})"', re.MULTILINE)

# A "quote" that's just a bare timestamp/chapter marker (`54:52`, `1:02:33`)
# — a video/talk-ingest artifact, never a substantive claim, no matter how
# verbatim it verifies against the source's own timestamped transcript.
_TIMESTAMP_QUOTE_RE = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?\b")

# The three MCP-managed section headings — never hand-written, always
# stripped at parse time and regenerated fresh at render time.
_HEADING_CUT_RE = re.compile(r"^(## Sources|## See also|## Referenced by)\s*$")
_REFERENCED_BY_RE = re.compile(r"^## Referenced by\s*$")

_FM_ORDER = ["title", "created", "updated", "sources"]


# ===========================================================================
# the ONE fence lexer — shared by split_code_segments, strip_managed_sections,
# and the "does this page already have a ## Referenced by" mechanical check,
# so a fenced code block containing a line that LOOKS like a managed heading
# (or a stray "## Referenced by") is never mistaken for a real one.
# ===========================================================================

def _fence_line_states(lines):
    """For each line of `lines`, True iff that line is inside (or opens/
    closes) a fenced code block. Pure line-oriented fence tracking — the
    ONE fence lexer everything else in this module builds on."""
    fence_char = None
    fence_len = 0
    states = []
    for ln in lines:
        stripped = ln.strip()
        opens = False
        if fence_char is None:
            m = _FENCE_OPEN_RE.match(stripped)
            if m:
                opens = True
        is_code_line = opens or fence_char is not None
        states.append(is_code_line)
        if opens:
            fence_char = m.group(1)[0]
            fence_len = len(m.group(1))
        elif fence_char is not None:
            m2 = _FENCE_CLOSE_RE.match(stripped)
            if m2 and stripped[0] == fence_char and len(m2.group(1)) >= fence_len:
                fence_char = None
                fence_len = 0
    return states


def split_code_segments(body):
    """Split `body` into ordered `(is_code, text)` segments (fenced code
    blocks vs prose); concatenating every segment reproduces `body` exactly.
    Used so a [[wikilink]] inside an ingested tutorial's example code block
    is never mistaken for a real graph edge."""
    lines = body.split("\n")
    states = _fence_line_states(lines)
    groups = []
    for ln, is_code in zip(lines, states):
        if groups and groups[-1][0] == is_code:
            groups[-1][1].append(ln)
        else:
            groups.append([is_code, [ln]])
    n = len(groups)
    segments = []
    for i, (is_code, glines) in enumerate(groups):
        text = "\n".join(glines)
        if i < n - 1:
            text += "\n"
        segments.append((is_code, text))
    return segments


def split_linkable_segments(text):
    """Split `text` into ordered `(linkable, text)` segments where BOTH
    fenced code blocks AND inline `code spans` are non-linkable — the ONE
    segmenter used for link discovery (`extract_links`, via `strip_code`)
    AND link healing/rewriting (`wiki_mcp.server._heal_links`), so a
    `` `[[pattern]]` `` inside inline code is consistently treated as
    literal text by every consumer: never a graph edge, and never rewritten
    by the writer's call-healing. Concatenating every segment reproduces
    `text` exactly."""
    segments = []
    for is_code, block in split_code_segments(text):
        if is_code:
            segments.append((False, block))
            continue
        pos = 0
        for m in _INLINE_CODE_RE.finditer(block):
            if m.start() > pos:
                segments.append((True, block[pos:m.start()]))
            segments.append((False, block[m.start():m.end()]))
            pos = m.end()
        if pos < len(block):
            segments.append((True, block[pos:]))
    return segments


def strip_fences_only(body):
    """Blank out FENCED code blocks only (inline `code spans` are left
    alone). Used for quote-claim extraction: a fenced example block could
    coincidentally contain a quote-shaped string, but a legitimate
    quote-pinned claim's prose routinely contains inline code formatting
    (`` `.git` ``) that must NOT be stripped, or the quote text captured
    would no longer match the source verbatim."""
    parts = []
    for is_code, text in split_code_segments(body):
        if not is_code:
            parts.append(text)
            continue
        parts.append("\n".join("" for _ in text.split("\n")))
    return "".join(parts)


def strip_code(body):
    """Blank out fenced code blocks and inline code spans before wikilinks
    are extracted. Line count / byte offsets of non-code text are preserved."""
    return _INLINE_CODE_RE.sub("", strip_fences_only(body))


def _has_managed_heading(body, heading_re):
    """True iff `body` (fence-aware) contains a line matching `heading_re`
    outside any fenced code block."""
    lines = body.split("\n")
    states = _fence_line_states(lines)
    return any(heading_re.match(ln.strip()) for ln, is_code in zip(lines, states) if not is_code)


def strip_managed_sections(body):
    """Strip the MCP-managed sections (`## Sources` / `## See also` /
    `## Referenced by`) from `body`, fence-aware: a heading-shaped line
    INSIDE a fenced code block (e.g. a markdown tutorial's example) is
    content, never a real section cut. Any OTHER `## heading` is real
    content and is kept untouched.

    Returns `(prose, stripped)`: `stripped` is True iff a managed heading
    was actually found (outside a fence) and cut, with non-blank content
    after it — callers that echo call-healing corrections (mint/write)
    surface this to the driver so a copy-forwarded managed section is never
    silently discarded with zero indication.

    Shared by `parse_page` (stripping an on-disk page's stored body) and
    wiki_mcp/server.py's mint/write/merge (stripping a driver-submitted
    `body=` argument that may contain a stale copy-forwarded section) — the
    ONE managed-section stripper, so both call sites agree on what counts
    as a real cut."""
    lines = body.split("\n")
    states = _fence_line_states(lines)
    cut = len(lines)
    for i, (ln, is_code) in enumerate(zip(lines, states)):
        if not is_code and _HEADING_CUT_RE.match(ln.strip()):
            cut = i
            break
    prose = "\n".join(lines[:cut]).rstrip("\n")
    stripped = cut < len(lines) and any(ln.strip() for ln in lines[cut:])
    return prose, stripped


def parse_frontmatter(text):
    text = text.lstrip("﻿\n")  # BOM — stripped here, the ONE parser, so the
    # scanner and the writer can never disagree on what "starts" a file.
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {"__corrupt__": True}, text
    raw = text[3:end].strip("\n")
    body = text[end + 4:]
    try:
        data = yaml.safe_load(raw) or {}
        if not isinstance(data, dict):
            data = {"__corrupt__": True}
    except Exception:
        data = {"__corrupt__": True}
    return data, body


# --- transliteration table for non-Latin scripts -------------------------
# Cyrillic -> Latin, letter-for-letter where one exists; the two "silent"
# letters (Ъ hard sign, Ь soft sign — they modify pronunciation of the
# PRECEDING consonant and have no Latin sound of their own) drop to '' —
# never to a punctuation stand-in like an apostrophe, which used to survive
# `slugify`'s non-alphanumeric collapse as a stray hyphen and `fold`'s
# stricter drop-everything pass identically either way, so the punctuation
# encoding was harmless in practice but misleading to read as "a letter".
# Scripts with NO entry here (CJK, Arabic, Hebrew, emoji, ...) are left
# untouched by `_transliterate` and then fall out of `slugify`/`fold`
# entirely (neither is alphanumeric ASCII) — by design, not omission: see
# `slugify`'s docstring for the resulting empty-slug contract callers must
# handle (ingest()/mint() both hard-reject an empty slug).
_CYRILLIC_TO_LATIN = {
    'А': 'A', 'а': 'a',
    'Б': 'B', 'б': 'b',
    'В': 'V', 'в': 'v',
    'Г': 'G', 'г': 'g',
    'Ґ': 'G', 'ґ': 'g',
    'Д': 'D', 'д': 'd',
    'Е': 'E', 'е': 'e',
    'Ж': 'Zh', 'ж': 'zh',
    'З': 'Z', 'з': 'z',
    'И': 'I', 'и': 'i',
    'Й': 'I', 'й': 'i',
    'К': 'K', 'к': 'k',
    'Л': 'L', 'л': 'l',
    'М': 'M', 'м': 'm',
    'Н': 'N', 'н': 'n',
    'О': 'O', 'о': 'o',
    'П': 'P', 'п': 'p',
    'Р': 'R', 'р': 'r',
    'С': 'S', 'с': 's',
    'Т': 'T', 'т': 't',
    'У': 'U', 'у': 'u',
    'Ф': 'F', 'ф': 'f',
    'Х': 'Kh', 'х': 'kh',
    'Ц': 'Ts', 'ц': 'ts',
    'Ч': 'Ch', 'ч': 'ch',
    'Ш': 'Sh', 'ш': 'sh',
    'Щ': 'Shch', 'щ': 'shch',
    'Ъ': '', 'ъ': '',
    'Ы': 'Y', 'ы': 'y',
    'Ь': '', 'ь': '',
    'Э': 'E', 'э': 'e',
    'Ю': 'Yu', 'ю': 'yu',
    'Я': 'Ya', 'я': 'ya',
    'Ё': 'Yo', 'ё': 'yo',
    'І': 'I', 'і': 'i',
    'Ї': 'Yi', 'ї': 'yi',
    'Є': 'Ie', 'є': 'ie',
}

def _transliterate(text):
    """Transliterate Cyrillic characters to Latin equivalents; every other
    character (including other non-Latin scripts, deliberately not covered
    by this table — see `_CYRILLIC_TO_LATIN`'s docstring) passes through
    unchanged."""
    return ''.join(_CYRILLIC_TO_LATIN.get(c, c) for c in text)


def slugify(s):
    """Canonical slug: transliterate non-Latin scripts, strip accents,
    lowercase, +/# spelled out, every run of non-alphanumerics collapsed
    to one hyphen.

    Guarantee: if NOTHING alphanumeric survives (a title in a script this
    module doesn't transliterate, e.g. CJK/Arabic/Hebrew/emoji-only), this
    returns `""` — never a hash or other silent fallback identity. Every
    caller that mints an identity from a slug (`ingest()`, `mint()`) must
    hard-reject an empty result and ask for an explicit romanized `title=`;
    writing a page at `wiki/.md` is the alternative, and it's worse
    (invisible to the scanner, which requires a non-empty slug to load a
    page at all — see `build_graph`)."""
    s = _transliterate(str(s))
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.strip().lower().replace("+", "p").replace("#", "sharp")
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")


def fold(s):
    """L1 normalized-equivalence key: transliterate, lowercase, ALL
    non-alphanumerics dropped (not just collapsed to hyphen).
    `Duck DB`, `duck-db`, `DuckDB`, and `duckdb` all fold to `duckdb` —
    this is the hard mint-collision check. Deliberately NOT plural/singular
    aware (naive stemming would false-merge `analytics`/`analytic`) —
    that stays a soft L3 signal."""
    s = _transliterate(str(s))
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", s.lower())


def token_prefix_pair(a, b):
    """True iff one slug's hyphen-token list is a STRICT prefix of the
    other's (`dbosify` is a strict prefix of `dbosify-postgres-considered-
    harmful`) — the near-dupe qualifier-variant primitive. Deliberately
    PREFIX, not token-SET containment: order-insensitive matching raises
    false positives (two slugs sharing tokens in a different order/subset
    are not automatically the same concept). Symmetric in `a`/`b` — the
    caller doesn't need to know which one is the shorter/broader slug.
    Two equal slugs are never a "pair" (nothing to detect)."""
    ta = str(a).split("-")
    tb = str(b).split("-")
    if ta == tb:
        return False
    shorter, longer = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return bool(shorter) and longer[:len(shorter)] == shorter


def fold_prefix_pair(a, b):
    """True iff one slug's `fold()` is a STRICT prefix of the other's — the
    CHARACTER-level (not hyphen-token) qualifier-variant primitive:
    `dynamo` vs `dynamodb` share no hyphen-token boundary at all (each is a
    single token), so `token_prefix_pair` can't see the relationship, but
    `fold()`'s no-separator form does (`fold("dynamo")` == "dynamo" is a
    strict prefix of `fold("dynamodb")` == "dynamodb").

    Deliberately NEVER used as a mint-time gate on its own (see `scan()`'s
    same-root-only near_dupes pass, below) — an UNSCOPED fold-prefix match
    is far too promiscuous to be a signal by itself ("go" fold-prefixes
    "google") — only paired with a shared root ancestor does it become the
    real `amazon-dynamo`/`amazon-dynamodb` shape a single ingest produces."""
    fa, fb = fold(a), fold(b)
    if not fa or not fb or fa == fb:
        return False
    shorter, longer = (fa, fb) if len(fa) <= len(fb) else (fb, fa)
    return longer.startswith(shorter)


def identity_fold_matches(pages, raw_name, query_slug=None):
    """Corpus-wide L1 identity-fold match — the single chokepoint every
    identity-fold call site (`find`, `mint`'s L1 gate, `merge`'s two fold
    uses) shares, so the `#NNN` double-identity bug (see below) can only
    ever be fixed once.

    Folds the RAW `raw_name` — NEVER an already-slugified string. This is
    the actual bug this function exists to close: `slugify()` spells `#`/
    `+` out as words ("...#2330" -> "...-sharp-2330"), so folding a slug
    derived that way produces "...sharp2330", while folding the RAW title
    of a sibling page ("...2330", `#` lost e.g. by a filename that never
    had it) produces "...2330" — the two can never fold-match even though
    they're the same identity. Folding the raw name first avoids ever
    manufacturing that "sharp" in the first place.

    Returns the slugs of every existing page whose OWN title-fold OR OWN
    slug-fold equals the query's fold — matching either direction closes
    two holes at once: a page reached by its slug (whose fold may itself
    contain a spelled-out "sharp"/"p") still matches a query folded from
    its plain title, and a caller may legitimately pass an already-slug-
    shaped string as `raw_name` instead of a human title.

    Guards the empty-fold edge: a CJK-only (or otherwise untransliterable)
    `raw_name` folds to `""` — `""` is never treated as a usable match key
    on either side. `query_slug`, when given, is the fallback query key in
    that case (a slug is itself Latin/ASCII by construction, so it always
    folds to something)."""
    qf = fold(raw_name) or (fold(query_slug) if query_slug else "")
    if not qf:
        return []
    return sorted(s for s in pages if qf == fold(pages[s].title) or qf == fold(s))


def link_target_key(raw):
    """Normalize a [[target|alias]] / [[target#section]] to a lookup slug."""
    raw = raw.split("|", 1)[0]
    raw = raw.split("#", 1)[0]
    return slugify(raw)


def extract_links(body):
    """Fence- AND inline-code-aware list of raw [[link]] targets (not yet
    slugified) in prose."""
    return WIKILINK_RE.findall(strip_code(body))


def extract_typed_links(prose):
    """Fence- AND inline-code-aware list of every `[[link]]` OCCURRENCE in
    `prose`, each tagged with its ROLE: `(raw_target, is_attribution)`.
    `extract_links` (above) collapses this to bare targets with no role —
    this is its per-occurrence counterpart, needed because role is a
    property of the SPECIFIC occurrence, not of the target: the same page
    can be linked once as a quote-pin attribution and once as ordinary
    prose in the same body (see `compute_attribution_only_keys`/`Page.
    attribution_only_keys` for how a caller rolls per-occurrence role up
    to a per-target verdict — this is edge typing's foundational
    primitive, the "provenance vs conceptual" split described in the M1
    plan).

    Uses the exact span-comparison idiom `wiki_mcp.server._heal_links`
    already uses to classify an UNRESOLVED link's role: segment via `split_
    linkable_segments` (so a `` `[[pattern]]` `` inside inline code is never
    a link at all), then for each LINKABLE segment compare every `WIKILINK_
    RE` match's span against that same segment's own `quote_attribution_
    link_spans()` set — a match is an attribution iff its span IS a
    quote-pin's `([[...]])` span (PROVENANCE — which source a claim cites);
    every other match is ordinary prose (CONCEPTUAL — a navigable
    relationship between two ideas)."""
    out = []
    for linkable, text in split_linkable_segments(prose):
        if not linkable:
            continue
        attribution_spans = quote_attribution_link_spans(text)
        for m in WIKILINK_RE.finditer(text):
            out.append((m.group(1), m.span() in attribution_spans))
    return out


def compute_attribution_only_keys(prose):
    """Roll `extract_typed_links`'s per-OCCURRENCE roles up to a per-TARGET
    verdict: every link-target key whose EVERY occurrence in `prose` is a
    quote-pin attribution. A target linked BOTH ways (one attribution
    occurrence, one ordinary prose occurrence elsewhere in the same body) is
    NOT attribution-only — the ordinary occurrence is real navigation, so
    the target counts as conceptual (the mixed-role case the M1 plan calls
    out explicitly: "a target linked both ways ... is conceptual — the
    ordinary occurrence wins"). Feeds `Page.attribution_only_keys` — called
    from `parse_page` for every on-disk page, and from `wiki_mcp/server.
    py`'s `_build_page` chokepoint for every freshly-built, not-yet-written
    Page (mint/write/merge/ingest/housekeep all construct through it) — so
    an in-flight page's conceptual edges are computed correctly in the SAME
    call that writes it, never left at the dataclass's empty default."""
    roles = defaultdict(set)
    for raw, is_attribution in extract_typed_links(prose):
        tkey = link_target_key(raw)
        if tkey:
            roles[tkey].add(is_attribution)
    return frozenset(k for k, seen in roles.items() if seen == {True})


def redirect_target(body):
    """If `body`'s first non-blank line is a redirect marker, return the
    linked-to slug; else ''."""
    linkable = strip_code(body)
    first = next((ln.strip() for ln in linkable.splitlines() if ln.strip()), "")
    m = REDIRECT_RE.match(first)
    return slugify(link_target_key(m.group(1))) if m else ""


def iter_quote_claims(body):
    """Yield (quote, source_raw) for every quote-pinned claim in `body`'s
    prose (fence-aware) — the ONE parser of the `"..." ([[source]])` shape,
    shared by the scanner's quote_mismatches/unverifiable_quotes check and
    server.py's live (warn-level) quote verification on mint()/write()."""
    for m in _QUOTE_CLAIM_RE.finditer(strip_fences_only(body)):
        yield m.group(1), m.group(2)


def iter_bare_quote_claims(body):
    """Yield the quote text of every BARE blockquote-pinned quote in
    `body`'s prose (fence-aware) — a `> "…"` line with NO `([[source]])`
    attribution. The ONE parser of that shape, paired with `iter_quote_
    claims` above; `quote_claim_issues` is the shared VERIFIER for both.

    A quote that IS attributed (`> "..." ([[source]])`) also happens to
    match `_BARE_QUOTE_LINE_RE` (its `"..."` sits on a `>` line too) — that
    quote must be reported at most ONCE, as attributed, never a second time
    here as bare. Excluded by comparing the exact (start, end) span of the
    quoted TEXT itself against every attributed match's span — identical
    spans mean it's the same quote occurrence, not a coincidentally
    similar one elsewhere in the page."""
    text = strip_fences_only(body)
    attributed_spans = {m.span(1) for m in _QUOTE_CLAIM_RE.finditer(text)}
    for m in _BARE_QUOTE_LINE_RE.finditer(text):
        if m.span(1) in attributed_spans:
            continue
        yield m.group(1)


def quote_attribution_link_spans(text):
    """Every (start, end) character span in `text` occupied by a `[[link]]`
    that is the ATTRIBUTION of a quote-pinned claim (`"..." ([[source]])`)
    — shares the quote-shape regex family with `_QUOTE_CLAIM_RE`/`iter_
    quote_claims` (the ONE place that shape lives), deliberately NOT fence-
    aware itself: the caller (`wiki_mcp.server._heal_links`) already
    segments fence/inline-code-aware text before calling this per non-code
    segment, so this stays a pure string scan over whatever it's handed.

    Used so an unresolved `[[link]]` can be told apart by ROLE: an
    attribution link is provenance (which source a quote is pinned to) —
    silently downgrading an unresolved one to plain text would change which
    source the quote claims to verify against, so it must still hard-reject
    (`unresolved_attribution`). An ordinary prose link is pure navigation —
    downgrading it to plain text on failure to resolve is safe (see
    `_heal_links`'s `downgrade=` parameter)."""
    return {m.span(1) for m in _ATTRIBUTION_LINK_RE.finditer(text)}


def scrub_self_attributed_quotes(body, slug):
    """Scrub a quote-pinned claim's `([[own-slug]])` attribution when the
    named source IS this same page (`slug`) — the B4 pattern the 2026-07-24
    review found on 9 root pages (a page pinning its own quotes to its own
    slug: circular provenance — a page can never be its own source, the
    exact invariant `_drop_self_citation` already enforces for `sources:`,
    just never for a BODY attribution before now).

    SCRUBS, never rejects (mechanical and unambiguous, per doctrine — no
    judgment call about WHETHER to fix a self-citation, unlike a genuine
    `quote_mismatch`): drops the `([[slug]])` suffix, leaving the quote as
    plain quoted prose — still readable, no longer a claim ostensibly
    verified against itself.

    Shares the exact attribution shape `_ATTRIBUTION_LINK_RE` already
    parses (`_SELF_ATTRIBUTION_RE` is the same shape, with the quote text
    additionally captured — the ONE place either regex lives) and
    normalizes the named target the same way `iter_quote_claims`'s own
    callers do (`link_target_key` + `slugify`) — so this can never
    disagree with `quote_claim_issues`/`_quote_check` about which
    attribution names THIS page. Fence-aware via `split_code_segments`
    (the ONE fence-splitter), so a coincidentally quote-shaped line inside
    a fenced example is never rewritten.

    Returns `(scrubbed_body, corrected: bool)`."""
    corrected = False

    def _sub(m):
        nonlocal corrected
        quote_text = m.group(1)  # '"..."' — with its own quote marks
        link_text = m.group(2)   # "[[target]]" / "[[target|alias]]" / "[[target#section]]"
        inner = link_text[2:-2]
        if slugify(link_target_key(inner)) == slug:
            corrected = True
            return quote_text
        return m.group(0)

    parts = []
    for is_code, text in split_code_segments(body):
        parts.append(text if is_code else _SELF_ATTRIBUTION_RE.sub(_sub, text))
    return "".join(parts), corrected


def normalize_quote(q):
    """Normalize a quote for verbatim comparison: fold curly quotes/dashes
    AND guillemets/ellipsis to their ASCII equivalents (a source's own
    extraction and a model's retyped quote routinely differ only in which
    punctuation Unicode codepoint got used — «guillemet» vs "curly" vs
    "ascii" quoting conventions, "…" vs "...", or which hyphen-ish dash was
    typed), collapse whitespace, and case-fold. Symmetric: BOTH the pinned
    quote and the source extraction text pass through this same function
    before comparison, so it's the punctuation-VARIANT, never the
    punctuation-PRESENCE, that's normalized away."""
    q = str(q)
    q = q.translate({
        0x2018: "'", 0x2019: "'", 0x201A: "'", 0x201B: "'",  # single quotes
        0x203A: "'", 0x2039: "'",                              # single guillemets ‹ ›
        0x201C: '"', 0x201D: '"', 0x201E: '"', 0x201F: '"',  # double quotes
        0x00AB: '"', 0x00BB: '"',                              # double guillemets « »
        0x2013: "-", 0x2014: "-", 0x2212: "-",                # en/em dash, minus
        0x2010: "-", 0x2011: "-", 0x2015: "-",                # hyphen, non-breaking hyphen, horizontal bar
        0x2026: "...",                                         # ellipsis
    })
    return re.sub(r"\s+", " ", q).strip().lower()


def norm_source_list(val):
    """Sources are either a vault-relative `archive/<file>` path (kept
    verbatim, case-sensitive — it's a real filename) or a page slug
    (slugified). Order-preserving de-dup. The ONE normalizer, used both by
    `render_page` (every write re-normalizes) and by wiki_mcp/server.py
    when building the working `sources` list for write()/merge()."""
    if val is None:
        return []
    items = val if isinstance(val, list) else [val]
    out = []
    for it in items:
        s = str(it).strip()
        if not s:
            continue
        if not s.startswith(ARCHIVE_PREFIX):
            s = slugify(link_target_key(s))
        if s and s not in out:
            out.append(s)
    return out


def render_source_link(src):
    """Render one `## Sources` line. A page slug becomes a wikilink; an
    `archive/<file>` path becomes a REAL relative Markdown link
    (`[Original](../archive/<file>)`) — `wiki/<slug>.md` sits one
    directory below the vault root, so `../archive/<file>` resolves
    correctly in any Markdown viewer (Obsidian included), unlike the old
    `[[<file>|Original]]` wikilink form, which only ever worked inside
    Obsidian's own attachment resolution. Pure render decision: `sources:`
    itself is untouched, this only changes what gets printed under
    `## Sources`."""
    if src.startswith(ARCHIVE_PREFIX):
        name = src[len(ARCHIVE_PREFIX):]
        return f"- [Original](../archive/{quote(name)})"
    return f"- [[{src}]]"


# ===========================================================================
# Page — the one canonical in-memory model
# ===========================================================================

@dataclass(frozen=True)
class Page:
    """The one canonical in-memory representation of a page. Everything else
    in this module and in wiki_mcp/server.py consumes THIS, never the raw
    file text — `parse_page()`/`render_page()` are its only two counterparts
    that touch the wire format.

    slug          — canonical identity (`slugify()` of the title/filename).
    rel_path      — the ACTUAL filename under wiki/ this page was
                     loaded from — the sole source of truth for where to
                     write it back; never reconstructed from `slug` (a
                     hand-created `Duck DB.md` has slug `duck-db` but
                     rel_path `Duck DB.md` — writing to `duck-db.md`
                     instead would silently fork it into a second file).
    meta          — the frontmatter dict (title, created, updated, sources,
                     plus anything else a hand-edit added); `sources` is
                     always normalized to a list of str (but NOT slug-
                     normalized — that happens at render time).
    prose         — LLM-owned content ONLY: managed sections (`## Sources`
                     / `## See also` / `## Referenced by`) are stripped at
                     parse time, fence-aware, and never round-tripped —
                     every writer re-renders them fresh from (meta, live
                     graph) via `render_page`.
    prose_links   — every raw `[[link]]` target found in `prose`, fence-
                     AND inline-code-aware (so `` `[[pattern]]` `` in a
                     tutorial snippet is text, never a graph edge) — the
                     ONLY link collection any consumer sees; computed once,
                     here.
    redirect      — the slug `prose` redirects to (`See [[x]].`), or None.
    corrupt       — True iff the frontmatter's YAML failed to parse — every
                     writer must refuse to touch a corrupt page rather than
                     round-tripping the whole file as body text.
    has_referenced_by — True iff the RAW on-disk body (before section-
                     stripping) already contained a `## Referenced by`
                     heading — a single mechanical fact computed once here
                     (never re-parsed later) purely so the scanner can
                     report a dense node whose listing is missing/stale;
                     `housekeep()`'s render always regenerates the section
                     fresh regardless of this flag.
    attribution_only_keys — M1 (edge typing): every link-target key (see
                     `link_target_key`) whose EVERY occurrence in `prose` is
                     a quote-pin attribution (`"..." ([[source]])`'s
                     `([[source]])`) — provenance, not a conceptual
                     relationship. Computed once here via `_attribution_
                     only_keys`, never re-derived by any other consumer.
                     `compute_conceptual_inbound` and `conceptual_out_keys`
                     are the two places this is spent; `compute_inbound`
                     (the full graph) deliberately ignores it — provenance
                     legitimately counts as an edge there.
    """
    slug: str
    rel_path: str
    meta: dict
    prose: str
    prose_links: tuple
    redirect: str | None
    corrupt: bool = False
    has_referenced_by: bool = False
    attribution_only_keys: frozenset = frozenset()

    @property
    def title(self) -> str:
        return str(self.meta.get("title", "") or self.slug)

    @property
    def created(self) -> str:
        return str(self.meta.get("created", ""))

    @property
    def updated(self) -> str:
        return str(self.meta.get("updated", ""))

    @property
    def sources(self) -> list:
        return list(self.meta.get("sources") or [])

    @property
    def out_keys(self) -> set:
        return {link_target_key(t) for t in self.prose_links} - {""}

    @property
    def words(self) -> int:
        return len(re.findall(r"\S+", self.prose))

    @property
    def lines(self) -> int:
        return self.prose.count("\n") + 1


def page_summary(page) -> str:
    """One-line "at a glance" summary for `page`: its first non-blank prose
    line that isn't a heading/list-item/blockquote/link-only line, falling
    back to the page's own title when no such line exists (a linkless
    stub, or a page whose prose is only headings/quotes). The ONE place
    this idiom lives (factored out of housekeep()'s index renderer, M3) —
    `wiki_mcp/server.py`'s index loop AND its retrieval-echo builders
    (`related_pages`, `near_matches`/`semantic_candidates` summaries) both
    call this, so a page's short description can never drift between the
    index and an echo describing the same page."""
    return next(
        (ln.strip() for ln in page.prose.split("\n")
         if ln.strip() and not ln.strip().startswith(("#", "-", ">", "[["))),
        page.title,
    )


def parse_page(text, slug="", rel_path=""):
    """Parse one page file's full text into a `Page` — the ONE function
    (with its counterpart `render_page`) that touches the on-disk wire
    format. `slug`/`rel_path` come from the directory listing (the caller),
    never re-derived from the text itself. (BOM-stripping lives in
    `parse_frontmatter` itself, the one parser underneath this.)"""
    meta, body = parse_frontmatter(text)
    corrupt = bool(meta.pop("__corrupt__", False)) if isinstance(meta, dict) else True
    meta = dict(meta) if isinstance(meta, dict) else {}
    sources = meta.get("sources")
    sources = [str(s) for s in sources] if isinstance(sources, list) else ([str(sources)] if sources else [])
    meta["sources"] = sources

    prose, _stripped = strip_managed_sections(body)
    has_referenced_by = _has_managed_heading(body, _REFERENCED_BY_RE)
    links = tuple(extract_links(prose))
    redirect = redirect_target(prose) or None
    attribution_only_keys = compute_attribution_only_keys(prose)

    return Page(slug=slug, rel_path=rel_path, meta=meta, prose=prose,
                prose_links=links, redirect=redirect, corrupt=corrupt,
                has_referenced_by=has_referenced_by,
                attribution_only_keys=attribution_only_keys)


def render_page(page, *, extra_see_also=frozenset(), referenced_by=None):
    """Serialize a `Page` back to on-disk text — `parse_page`'s exact
    counterpart, and the ONLY other function that touches the wire format.

    Frontmatter is rendered from `page.meta` (title/created/updated/sources,
    in that fixed order, any other keys preserved after; `sources` is
    re-normalized here — the ONE point every write re-canonicalizes it).

    If `page.redirect` is set, the body is EXACTLY `page.prose` (a redirect
    page is one line, code-written, code-recognized — no managed sections).
    Otherwise the body is assembled fresh from `page.prose` plus the
    managed sections, in fixed order: `## Sources` (from `sources`), then
    `## See also` (every OTHER out-link the prose makes, minus `sources`,
    a self-link, and M1's `attribution_only_keys` — see `conceptual_out_
    keys`, the ONE such derivation — UNION `extra_see_also` —
    housekeep()'s reciprocity backlinks), then, only when `referenced_by`
    is not None, `## Referenced
    by` (housekeep()'s dense-node listing; mint()/write()/merge() never
    pass this — that section is owned entirely by housekeep()). Routing
    EVERY write of managed sections through this one function makes stale/
    inconsistent sections structurally impossible: nothing is ever parsed
    back and re-spliced, everything is recomputed from (meta, live graph)
    on every call."""
    sources = norm_source_list(page.meta.get("sources"))
    fm = dict(page.meta)
    fm["sources"] = sources
    ordered = {k: fm[k] for k in _FM_ORDER if k in fm}
    for k, v in fm.items():
        if k not in ordered:
            ordered[k] = v
    dumped = yaml.safe_dump(ordered, sort_keys=False, allow_unicode=True,
                            default_flow_style=False, width=1000).rstrip("\n")

    if page.redirect:
        body = page.prose.strip("\n") + "\n"
    else:
        prose = page.prose.rstrip("\n")
        source_keys = {s for s in sources if not s.startswith(ARCHIVE_PREFIX)}
        out_keys = conceptual_out_keys(page, source_keys=source_keys)
        if extra_see_also:
            out_keys |= (set(extra_see_also) - {page.slug})

        parts = [prose, "", "## Sources"]
        parts += [render_source_link(s) for s in sources] if sources else ["(none)"]
        if out_keys:
            parts += ["", "## See also"]
            parts += [f"- [[{s}]]" for s in sorted(out_keys)]
        if referenced_by is not None:
            parts += ["", "## Referenced by"]
            parts += [f"- [[{s}]]" for s in sorted(referenced_by)]
        body = "\n".join(parts).strip("\n") + "\n"

    text = f"---\n{dumped}\n---\n\n{body.lstrip(chr(10))}"
    return text.rstrip("\n") + "\n"


# ===========================================================================
# graph loading — identity from the directory listing, never re-derived
# ===========================================================================

def build_graph(root):
    """Load every page under wiki/*.md (flat only — the new ontology has no
    subdirectories; the derived `index.md`/`log.md` meta files live at the
    VAULT root, outside wiki/, so every .md in wiki/ is a page and the
    slugs "index"/"log" stay free for real concept pages) into `pages:
    slug -> Page`, the set of archive/ top-level filenames that exist on
    disk, and a dict of listing-level issues (`non_canonical_filename`,
    `slug_collision`) discovered while walking the directory — identity
    comes from the directory listing itself, a page's `rel_path` is never
    reconstructed from its slug."""
    pages_dir = os.path.join(root, "wiki")
    pages = {}
    non_canonical = []
    slug_collision_files = {}
    if os.path.isdir(pages_dir):
        for fn in sorted(os.listdir(pages_dir)):
            if not fn.endswith(".md"):
                continue
            stem = fn[:-3]
            slug = slugify(stem)
            if not slug:
                continue
            full = os.path.join(pages_dir, fn)
            try:
                with open(full, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except Exception:
                continue
            if slug in pages:
                # do not silently shadow — keep the FIRST file loaded (sorted
                # order), flag every filename that collides on this slug.
                slug_collision_files.setdefault(slug, [pages[slug].rel_path]).append(fn)
                continue
            page = parse_page(text, slug=slug, rel_path=fn)
            pages[slug] = page
            if fn != f"{slug}.md":
                non_canonical.append({"page": slug, "rel_path": fn})

    archive_files = set()
    archive_dir = os.path.join(root, "archive")
    if os.path.isdir(archive_dir):
        for fn in os.listdir(archive_dir):
            if fn.startswith("."):
                continue
            if os.path.isfile(os.path.join(archive_dir, fn)):
                archive_files.add(fn)

    listing_issues = {
        "non_canonical_filename": sorted(non_canonical, key=lambda d: d["page"]),
        "slug_collision": sorted(
            ({"slug": s, "files": sorted(files)} for s, files in slug_collision_files.items()),
            key=lambda d: d["slug"]),
    }
    return pages, archive_files, listing_issues


def resolve_redirect(pages, slug, max_hops=5):
    """Follow `slug`'s redirect chain to its final target, cycle-safe — the
    ONE redirect-hop walker shared by the scanner's inbound-edge computation
    (so a stale `[[loser]]` link counts as an edge to its survivor
    IMMEDIATELY after merge(), before the next housekeep() re-render
    canonicalizes the link text itself) and wiki_mcp/server.py's own name
    resolution (`find()`/`_resolve()`). Returns `slug` unchanged if it isn't
    a page, isn't currently a redirect, or the chain doesn't resolve within
    `max_hops`."""
    seen = {slug}
    cur = slug
    hops = 0
    while cur in pages and pages[cur].redirect and hops < max_hops:
        nxt = pages[cur].redirect
        if nxt in seen or nxt not in pages:
            break
        cur = nxt
        seen.add(cur)
        hops += 1
    return cur


def content_pages(pages):
    """Every page that is NOT a redirect — the default iteration for near-
    dupe / orphan / dense-node / ungrounded-title / abandoned-ingest
    analysis. A merge loser's redirect is name-similar to its survivor BY
    CONSTRUCTION, so including redirects in near-dupe detection would
    re-flag every already-resolved merge, forever. Including redirects is
    always an explicit opt-in — iterate `pages` directly."""
    return {s: p for s, p in pages.items() if not p.redirect}


def compute_inbound(pages):
    """slug -> set of slugs whose prose links to it — resolved through
    redirect hops (see `resolve_redirect`) and with self-links excluded.
    The ONE FULL-graph inbound-edge computation (provenance edges included)
    — kept for the two consumers where a quote-pin citation or a `sources:`
    link legitimately counts as "worked"/"acknowledged": `scan()`'s
    `abandoned_ingests` and its near-dupe `_mutual_link` check. Every OTHER
    consumer (orphans, linkless_pages, dense_nodes, reciprocity, See-also)
    wants the M1 edge-typed subgraph instead — see `compute_conceptual_
    inbound`, its counterpart, so the two can never disagree on what a
    FULL edge is versus a CONCEPTUAL one."""
    inbound = defaultdict(set)
    for slug, p in pages.items():
        for raw in p.prose_links:
            tkey = link_target_key(raw)
            if not tkey or tkey not in pages:
                continue
            resolved = resolve_redirect(pages, tkey)
            if resolved == slug:
                continue
            inbound[resolved].add(slug)
    return inbound


def compute_conceptual_inbound(pages):
    """slug -> set of slugs whose prose links to it CONCEPTUALLY — M1 (edge
    typing)'s restriction of `compute_inbound` to the subgraph that actually
    represents a relationship between two ideas, rather than a citation of
    where a claim came from. An occurrence that `compute_inbound` counts is
    excluded HERE when it is:

      (a) attribution-only from the LINKER's own page — every occurrence of
          this target in the linker's prose is a quote-pin `([[source]])`
          citation (see `Page.attribution_only_keys`; a target linked BOTH
          ways — one attribution occurrence, one ordinary prose occurrence
          — is NOT excluded: the ordinary occurrence makes it conceptual),
          or
      (b) the linker's OWN declared `sources:` — a page linking to a page
          it already cites as a source restates provenance ("this concept
          comes from that page"), not a NEW conceptual relationship. Only
          page-slug sources count (an `archive/` path source was never in
          the link graph to begin with). Mirrors `compute_backlink_
          requirements`'s `a_sources` — unresolved, exactly as stored in
          `page.sources` — while the LINK TARGET itself is still redirect-
          resolved before the comparison, same as every other hop here.

    The ONE conceptual inbound-edge computation — `scan()`'s orphans/
    linkless_pages/dense_nodes and `wiki_mcp/server.py`'s reciprocity/
    dense-materialization (`_managed_backlinks`, housekeep()'s render loop)
    all read edges through THIS function, never `compute_inbound`, so they
    can never disagree on what counts as a conceptual edge. `compute_
    inbound` (this function's full-graph counterpart, above) stays the ONE
    place `abandoned_ingests` and the near-dupe `_mutual_link` check read
    from — provenance legitimately counts there."""
    inbound = defaultdict(set)
    for slug, p in pages.items():
        own_source_keys = {s for s in p.sources if not str(s).startswith(ARCHIVE_PREFIX)}
        for raw in p.prose_links:
            tkey = link_target_key(raw)
            if not tkey or tkey not in pages:
                continue
            if tkey in p.attribution_only_keys:
                continue
            resolved = resolve_redirect(pages, tkey)
            if resolved == slug:
                continue
            if resolved in own_source_keys:
                continue
            inbound[resolved].add(slug)
    return inbound


def conceptual_out_keys(page, source_keys=None):
    """A page's prose out-links restricted to the CONCEPTUAL subgraph — the
    per-page mirror of `compute_conceptual_inbound`'s per-occurrence filter,
    for every consumer that needs "what does THIS page conceptually link
    OUT to" rather than "who conceptually links IN" (`compute_backlink_
    requirements`'s `## See also` candidates, `render_page`'s own `## See
    also` derivation, `scan()`'s `linkless_pages`). Excludes: the page's own
    slug (a self-link is never a real edge), its declared `sources:` (same
    (b) exemption `compute_conceptual_inbound` applies — a page linking to a
    page it already cites restates provenance, not a new conceptual
    relationship), and every target in `attribution_only_keys` (mirrors
    `compute_conceptual_inbound`'s (a) exemption).

    `source_keys`, when given, is the caller's own already-normalized
    source-key set — `render_page` has one on hand (via `norm_source_list`)
    and must use exactly THAT, not `page.sources` raw, since `page` may not
    have been re-normalized yet at render time. When omitted, computed
    fresh from `page.sources` — the convention `compute_backlink_
    requirements` and `scan()`'s `linkless_pages` both use for a page
    that's already on disk (source-normalized by the previous write)."""
    if source_keys is None:
        source_keys = {s for s in page.sources if not str(s).startswith(ARCHIVE_PREFIX)}
    return page.out_keys - source_keys - page.attribution_only_keys - {page.slug}


def compute_backlink_requirements(pages):
    """For every page A's real `## See also` candidates (its CONCEPTUAL
    out-links — declared `sources:`, itself, and attribution-only targets
    excluded via `conceptual_out_keys`, resolved through redirect hops),
    find every target B that does NOT already link back to A in B's OWN
    prose — B needs a reciprocity backlink to A materialized in its `##
    See also`.

    The ONE reciprocity computation, shared by `housekeep()`'s whole-vault
    pass AND `wiki_mcp/server.py`'s `write()`/`merge()` (via
    `_managed_backlinks`, which re-runs this over the pre-write snapshot
    with ONLY the just-edited page swapped in for its NEW prose) — so a
    single-page `write()`/`merge()` renders EXACTLY the managed section the
    next whole-vault `housekeep()` run would, instead of silently dropping a
    previously housekeep-injected backlink until the next housekeep() run
    happens to touch that page again (the bug this fixes: injected
    backlinks live only in the managed section, which is stripped and
    recomputed fresh on every render — see `render_page` — so any render
    that skips this computation for a page loses its backlinks, even though
    nothing about the SOURCE of that backlink changed).

    Returns `b_slug -> set of a_slugs`."""
    to_backlink: dict = {}
    for a, p in pages.items():
        if p.redirect:
            continue
        see_also_targets = conceptual_out_keys(p)
        for b_raw in see_also_targets:
            if b_raw not in pages:
                continue
            b = resolve_redirect(pages, b_raw)
            if b == a:
                continue
            bp = pages.get(b)
            if bp is None or bp.redirect:
                continue
            if a in conceptual_out_keys(bp):
                continue
            to_backlink.setdefault(b, set()).add(a)
    return to_backlink


def is_root_page(page):
    """A page is a ROOT (archive-backed) iff at least one of its declared
    sources is an archive/ path — set once, by `ingest`, and never removed."""
    return any(str(s).startswith(ARCHIVE_PREFIX) for s in page.sources)


def extraction_path(root, archive_rel):
    """archive/.extracted/<archive-filename>.md — the extraction/grounding
    baseline `ingest` stores beside every archive file, text or binary."""
    name = os.path.basename(archive_rel)
    return os.path.join(root, "archive", ".extracted", name + ".md")


def _wiki_db_path(root) -> str:
    return os.path.join(root, ".wiki", "wiki.db")


def _open_wiki_db_readonly(root):
    """Read-only stdlib `sqlite3` connection to `.wiki/wiki.db` (critic B1:
    this module reads the M3 DB-consolidated `dedup`/`extractions` tables
    WITHOUT importing `wiki_mcp.retrieval` — see the module docstring, it
    stays dependency-free beyond PyYAML/stdlib). Returns `None` when the
    file doesn't exist (pre-migration / a vault that's never run an MCP
    tool call yet) or can't be opened/queried for any reason — every
    caller then falls back to (or supplements with) the on-disk
    `.sha256/`/`.extracted/` sidecars, so a vault mid-migration or a
    momentarily-locked DB never loses a read."""
    path = _wiki_db_path(root)
    if not os.path.isfile(path):
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def load_extraction_text(root, archive_rel):
    """DB-first (critic B1): `.wiki/wiki.db`'s `extractions` table is
    authoritative once `ingest()`'s dual-write (M3) or `wiki-migrate` has
    populated it — read straight off it with no filesystem I/O at all when
    it has the row. `archive/.extracted/<file>.md` stays the fallback for
    a row the DB doesn't (yet) have, so quote/title grounding never
    regresses for a vault that hasn't been migrated, and removing the file
    sidecar in a later commit (gated on this DB-first read path proving
    out, per the plan) won't break verification either."""
    conn = _open_wiki_db_readonly(root)
    if conn is not None:
        try:
            row = conn.execute(
                "SELECT text FROM extractions WHERE archive_rel = ?", (archive_rel,)
            ).fetchone()
        except sqlite3.Error:
            row = None
        finally:
            conn.close()
        if row is not None:
            return row[0]
    path = extraction_path(root, archive_rel)
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except Exception:
            return None
    return None


def archive_state_issues(root):
    """Name-level cross-check of `archive/` vs `archive/.sha256/`/the DB
    `dedup` table vs `archive/.extracted/`/the DB `extractions` table — NO
    re-hashing (that's `ingest()`'s job at write time; this is a cheap
    read-only drift detector). Yields dicts `{"detail": <subkind>, ...}`
    (never `"kind"` — that key is reserved for the judgment_queue's own
    top-level category tag once this feeds into it):
      - `registry_broken_symlink`  — a `.sha256/<hash>` SYMLINK whose
        target filename doesn't exist under `archive/`.
      - `registry_stale_pointer`   — a `.sha256/<hash>` PLAIN-FILE pointer
        (the no-symlink-support fallback `_register_hash` writes) OR a DB
        `dedup` row whose named filename doesn't exist under `archive/`
        (critic B1 — the two registries are dual-written and checked
        as a UNION, never DB-replaces-symlink: a hash present in the
        `.sha256/` dir is checked from there; a DB row for a hash the
        symlink dir doesn't have — e.g. a fresh clone before symlinks are
        recreated, or a filesystem where the symlink half of a dual-write
        silently no-ops — is checked too, so DB-only drift is never
        invisible).
      - `extraction_without_original` — `archive/.extracted/<file>.md`
        exists but `archive/<file>` doesn't.
      - `missing_extraction`       — `archive/<file>` exists but NEITHER
        its `archive/.extracted/<file>.md` baseline NOR a DB `extractions`
        row for it exists (DB-first, matching `load_extraction_text`'s own
        fallback: a file gone but the DB still holding the text is NOT
        "missing" — quote verification can still run against it).
      - `empty_extraction`         — the extraction (file OR DB row, once
        the file-based check finds nothing to flag) is empty/whitespace-
        only — an ingest that could never have verified anything against
        it."""
    archive_dir = os.path.join(root, "archive")
    sha_dir = os.path.join(archive_dir, ".sha256")
    extracted_dir = os.path.join(archive_dir, ".extracted")

    archive_files = set()
    if os.path.isdir(archive_dir):
        for fn in os.listdir(archive_dir):
            if fn.startswith("."):
                continue
            if os.path.isfile(os.path.join(archive_dir, fn)):
                archive_files.add(fn)

    issues = []

    # --- dedup registry: `.sha256/` dir scan (unchanged) UNION DB rows the
    # dir doesn't cover ------------------------------------------------------
    seen_hashes = set()
    if os.path.isdir(sha_dir):
        for hash_name in sorted(os.listdir(sha_dir)):
            if hash_name.startswith("."):
                continue  # bookkeeping dotfile (e.g. .gitkeep), never a hash pointer
            seen_hashes.add(hash_name)
            reg_path = os.path.join(sha_dir, hash_name)
            if os.path.islink(reg_path):
                tgt = os.path.basename(os.readlink(reg_path))
                if tgt not in archive_files:
                    issues.append({"detail": "registry_broken_symlink", "hash": hash_name, "target": tgt})
            elif os.path.isfile(reg_path):
                try:
                    with open(reg_path, encoding="utf-8", errors="replace") as fh:
                        tgt = fh.read().strip()
                except Exception:
                    tgt = ""
                if not tgt or tgt not in archive_files:
                    issues.append({"detail": "registry_stale_pointer", "hash": hash_name, "target": tgt})

    conn = _open_wiki_db_readonly(root)
    dedup_rows = []
    extraction_rows = []
    if conn is not None:
        try:
            dedup_rows = conn.execute("SELECT sha256, archive_rel FROM dedup").fetchall()
        except sqlite3.Error:
            dedup_rows = []
        try:
            extraction_rows = conn.execute("SELECT archive_rel, text FROM extractions").fetchall()
        except sqlite3.Error:
            extraction_rows = []
        conn.close()

    for sha256_hex, archive_rel in dedup_rows:
        if sha256_hex in seen_hashes:
            continue  # already checked via the .sha256/ dir scan above
        target = os.path.basename(str(archive_rel))
        if target not in archive_files:
            issues.append({"detail": "registry_stale_pointer", "hash": sha256_hex, "target": target})

    # --- extraction baselines: `.extracted/` dir scan (unchanged) + DB
    # fallback for `missing_extraction` only (critic B1) --------------------
    extracted_names = set()
    if os.path.isdir(extracted_dir):
        for fn in sorted(os.listdir(extracted_dir)):
            full = os.path.join(extracted_dir, fn)
            if not os.path.isfile(full):
                continue
            extracted_names.add(fn)
            if not fn.endswith(".md"):
                continue
            orig_name = fn[:-len(".md")]
            if not orig_name or orig_name not in archive_files:
                issues.append({"detail": "extraction_without_original", "extraction": fn})
                continue
            try:
                with open(full, encoding="utf-8", errors="replace") as fh:
                    empty = not fh.read().strip()
            except Exception:
                empty = False
            if empty:
                issues.append({"detail": "empty_extraction", "extraction": fn})

    db_extraction_text = {}
    for archive_rel, text in extraction_rows:
        db_extraction_text[os.path.basename(str(archive_rel))] = text or ""

    for fn in sorted(archive_files):
        if f"{fn}.md" in extracted_names:
            continue  # already resolved (present, and checked) above
        db_text = db_extraction_text.get(fn)
        if db_text is None:
            issues.append({"detail": "missing_extraction", "archive_file": fn})
        elif not db_text.strip():
            issues.append({"detail": "empty_extraction", "extraction": fn + ".md"})

    return issues


def source_substance(text):
    """The ONE source-content classifier (shared by `ingest()`'s gate and
    the `source_substance` scan category — never a second, drifting
    definition). Verdicts on the stripped text:

      - `thin`           — under `SOURCE_MEASURABLE_BYTES`: too small for
                           any statistical measure (zlib overhead dominates
                           and a garbage stub is indistinguishable from a
                           legit URL bookmark down here). A deliberate-drop
                           question for the driver/lint, not a measurement.
      - `incompressible` — zlib ratio > `SOURCE_RATIO_MAX`: no linguistic
                           structure (hex dumps, base64, binary-as-text —
                           the class the 2026-07-11 gutted registry
                           pointers belong to).
      - `repetitive`     — zlib ratio < `SOURCE_RATIO_MIN`: degenerate
                           repetition, not knowledge.
      - `ok`             — measurable and inside the natural-language band.

    zlib compression ratio is the deliberate measure here (a practical
    Kolmogorov-complexity proxy that catches BOTH degenerate tails);
    Shannon byte entropy was evaluated on this vault's corpus and rejected
    — see the threshold comments above."""
    raw = text.strip().encode("utf-8")
    n = len(raw)
    if n < SOURCE_MEASURABLE_BYTES:
        return {"bytes": n, "zlib_ratio": None, "verdict": "thin"}
    ratio = round(len(zlib.compress(raw, 9)) / n, 3)
    if ratio > SOURCE_RATIO_MAX:
        return {"bytes": n, "zlib_ratio": ratio, "verdict": "incompressible"}
    if ratio < SOURCE_RATIO_MIN:
        return {"bytes": n, "zlib_ratio": ratio, "verdict": "repetitive"}
    return {"bytes": n, "zlib_ratio": ratio, "verdict": "ok"}


def source_substance_issues(root):
    """Per-archive-file substance verdicts (non-`ok` only) — the scan-time
    mirror of `ingest()`'s substance gate, so damage that happens AFTER
    archiving (the 2026-07-11 class: originals gutted in place by a rogue
    bulk edit) surfaces on every housekeep instead of scanning clean.

    Classifies each archive original's EFFECTIVE text: its
    `.extracted/<file>.md` baseline when one has content (the only text
    side a binary/media original has), else the original itself when it
    decodes as UTF-8. Files with neither are already covered by
    `archive_state`'s `missing_extraction`/`empty_extraction`."""
    archive_dir = os.path.join(root, "archive")
    extracted_dir = os.path.join(archive_dir, ".extracted")
    issues = []
    if not os.path.isdir(archive_dir):
        return issues
    for fn in sorted(os.listdir(archive_dir)):
        if fn.startswith("."):
            continue
        full = os.path.join(archive_dir, fn)
        if not os.path.isfile(full):
            continue
        text = None
        extraction = os.path.join(extracted_dir, fn + ".md")
        if os.path.isfile(extraction):
            try:
                with open(extraction, encoding="utf-8") as fh:
                    candidate = fh.read()
                if candidate.strip():
                    text = candidate
            except OSError:
                pass
        if text is None:
            try:
                with open(full, "rb") as fh:
                    text = fh.read().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue  # binary original without a usable baseline — archive_state's domain
        verdict = source_substance(text)
        if verdict["verdict"] != "ok":
            issues.append({"file": f"archive/{fn}", **verdict})
    return issues


def _sources_ancestor_texts(pages, root, sources, seen):
    """Shared inner loop: transitively resolve one explicit `sources` list
    (archive paths load their extraction text directly; page refs recurse
    via `root_ancestor_texts`) to root-ancestor text. Split out of
    `root_ancestor_texts` so a caller that has a SOURCES LIST but no `Page`
    object yet to hang it off of (`quote_claim_issues`'s bare-quote check,
    verifying an in-flight mint()/write() `own_sources=` before it's ever
    written to disk) can reuse the exact same resolution `root_ancestor_
    texts` uses for an on-disk page's stored `sources:` — one chokepoint,
    so the two can never disagree on how a source resolves to text."""
    texts = []
    for s in sources:
        s = str(s)
        if s.startswith(ARCHIVE_PREFIX):
            t = load_extraction_text(root, s)
            if t is not None:
                texts.append(t)
            continue
        sslug = slugify(link_target_key(s))
        texts.extend(root_ancestor_texts(pages, root, sslug, seen))
    return texts


def root_ancestor_texts(pages, root, slug, seen=None):
    """Transitively collect the extraction text of every ROOT ancestor of
    `slug` (a page cites its sources; a root's own archive extraction is the
    baseline; a derived page's ancestors are found by following `sources:`
    that resolve to other pages). Cycle-safe. Returns list[str]."""
    seen = seen or set()
    if slug in seen or slug not in pages:
        return []
    seen = seen | {slug}
    return _sources_ancestor_texts(pages, root, pages[slug].sources, seen)


def page_root_ancestors(pages, slug, seen=None):
    """Every ROOT page slug `slug`'s own `sources:` chain transitively
    reaches (never a prose link — pure provenance walk, redirect-hop-aware
    via `resolve_redirect`), cycle-safe. No filesystem access (unlike
    `root_ancestor_texts`, which additionally loads extraction TEXT off
    disk for every hop) — this is identity/reachability only.

    The ONE such walk, shared by `compute_cited_roots` (does at least one
    OTHER page's provenance chain reach this root — `abandoned_ingests`'
    own fact) and `scan()`'s same-root fold-prefix near-dupe pass (two
    pages sharing a root ancestor AND a fold-prefix slug relationship is
    the exact `amazon-dynamo`/`amazon-dynamodb` shape a single ingest
    produces) — so the two can never disagree on what "same root" means."""
    seen = seen or set()
    if slug in seen or slug not in pages:
        return set()
    seen = seen | {slug}
    page = pages[slug]
    if is_root_page(page):
        return {slug}
    roots = set()
    for s in page.sources:
        s = str(s)
        if s.startswith(ARCHIVE_PREFIX):
            continue
        sslug = resolve_redirect(pages, slugify(link_target_key(s)))
        roots |= page_root_ancestors(pages, sslug, seen)
    return roots


def compute_cited_roots(pages):
    """The no-I/O, redirect-aware counterpart to `root_ancestor_texts`:
    which ROOT pages does at least one OTHER page's `sources:` chain
    transitively reach (each hop resolved through `resolve_redirect`, so a
    citation that names a since-merged redirect stub still counts)?

    This exists because `compute_inbound` (prose `[[link]]`s only) and
    `root_ancestor_texts` (loads extraction TEXT, for quote/title grounding,
    not identity) both miss the specific fact `abandoned_ingests` needs:
    "some page's *provenance chain* — its managed, prose-stripped `##
    Sources` section — names this root", independent of whether any prose
    ALSO happens to link to it.

    Returns a set of root slugs."""
    cited = set()
    for slug, p in pages.items():
        if p.redirect or is_root_page(p):
            continue  # a root citing itself, or a redirect, never "cites"
        cited |= page_root_ancestors(pages, slug, set())
    return cited


def _fold_word_index(texts):
    """Build a `fold()`-equivalent no-separator run of every alphanumeric
    "word" (a maximal run of [A-Za-z0-9], diacritics stripped, case-folded)
    found in `texts`, in order — PLUS a parallel record of each word's
    [start, end) offset into that run.

    This exists so `title_grounded()` can keep `fold()`'s deliberate
    no-separator equivalence (a title's hyphen must ground against a source
    spelling the same name with NO separator at all — "Duck-DB" against
    prose that only ever says "DuckDB") WITHOUT the false-positive that
    equivalence causes when applied to the whole corpus at once: naively
    concatenating `fold("\\n".join(texts))` collapses ALL whitespace between
    unrelated words too, so a search token can spuriously "ground" by
    straddling two adjacent words (e.g. token `team` matching inside
    `...brew tea my way...` -> `brewteamyway`). Recording each word's
    boundary lets a candidate match be checked to align exactly with one or
    more WHOLE words — i.e. it may span multiple adjacent words (that's the
    Duck-DB case: two source words "duck" + "db" with no separator between
    them still needs to ground "duckdb"), but it may never start or end
    inside a single word's interior."""
    joined = "\n".join(str(t) for t in texts)
    joined = _transliterate(joined)
    norm = unicodedata.normalize("NFKD", joined)
    norm = "".join(c for c in norm if not unicodedata.combining(c)).lower()
    words = re.findall(r"[a-z0-9]+", norm)
    starts = set()
    ends = set()
    pos = 0
    for w in words:
        starts.add(pos)
        pos += len(w)
        ends.add(pos)
    return "".join(words), starts, ends


def _grounded_in(needle_fold, foldrun, starts, ends):
    """True iff `needle_fold` occurs in `foldrun` at an offset range that
    starts at some word's start and ends at some (possibly later) word's
    end — i.e. a boundary-aligned match, never straddling into a word's
    interior. See `_fold_word_index` for why this replaces raw substring
    containment."""
    if not needle_fold:
        return False
    start = 0
    while True:
        idx = foldrun.find(needle_fold, start)
        if idx == -1:
            return False
        end = idx + len(needle_fold)
        if idx in starts and end in ends:
            return True
        start = idx + 1


def title_grounded(title, texts):
    """L2 grounding check: `title` occurs case/hyphen/space-insensitively in
    any of `texts`, or (fallback) every token of `title` with length >= 4
    occurs in some text. Mirrors server.py's mint()-time gate so the scanner
    independently re-verifies what's already on disk.

    Comparison is done via `fold()`'s no-separator equivalence (a title's
    hyphen must ground against a source spelling the same name with NO
    separator at all — "Duck-DB" against prose that only ever says
    "DuckDB") but matched through `_fold_word_index`/`_grounded_in` so a
    match must align to whole word boundaries in the source text — it can
    never be produced by two unrelated adjacent words happening to
    concatenate into the needle (see `_fold_word_index`'s docstring)."""
    if not texts:
        return False
    foldrun, starts, ends = _fold_word_index(texts)
    title_fold = fold(title)
    if title_fold and _grounded_in(title_fold, foldrun, starts, ends):
        return True
    tokens = [t for t in re.split(r"[^A-Za-z0-9]+", str(title)) if len(t) >= 4]
    if not tokens:
        return False
    return all(_grounded_in(fold(t), foldrun, starts, ends) for t in tokens)


def mentioned_titles(pages, texts, exclude=(), min_fold_len=4, cap=20):
    """Deterministic corpus-discovery echo: every EXISTING page (content,
    non-redirect) whose TITLE is word-boundary-aligned-mentioned somewhere
    in `texts` — reusing `_fold_word_index`/`_grounded_in`, the EXACT
    machinery `title_grounded()` uses for its own L2 gate, so a needle can
    only match at a real word boundary in the SOURCE text, never by
    straddling into a word's interior (the reason a title "dynamodb" in the
    text does NOT spuriously surface an existing page `dynamo` — see
    `_fold_word_index`'s docstring for the concatenation false-positive
    this closes).

    `exclude` is a set of slugs never returned (the page being minted/
    written itself, its own declared sources, ...) — the caller's job to
    populate, this function doesn't guess at self-reference. A page whose
    folded title is shorter than `min_fold_len` is skipped: a short title
    ("Go", "C") is too likely to occur incidentally in unrelated prose to
    be a specific, actionable discovery (mirrors the >=4-char token floor
    `title_grounded()`'s own fallback uses).

    Ranked by folded-title length DESCENDING — a longer, more specific
    match ("duckdb-wasm") sorts ahead of a shorter one ("duckdb") that
    ALSO happens to be mentioned in the same text — then by slug, and
    capped at `cap`. This is a discovery echo only, never a gate: `ingest`/
    `mint`/`write` never reject on its result, they just surface it."""
    texts = [t for t in texts if t]
    if not texts:
        return []
    foldrun, starts, ends = _fold_word_index(texts)
    exclude = set(exclude)
    hits = []
    for slug, p in pages.items():
        if slug in exclude or p.redirect:
            continue
        title_fold = fold(p.title)
        if len(title_fold) < min_fold_len:
            continue
        if _grounded_in(title_fold, foldrun, starts, ends):
            hits.append((len(title_fold), slug, p.title))
    hits.sort(key=lambda h: (-h[0], h[1]))
    return [{"slug": s, "title": t} for _n, s, t in hits[:cap]]


def quote_claim_issues(pages, root, text, own_sources=()):
    """The ONE mismatch-detection routine for quote-pinned claims — shared
    by `scan()` (below, over every page's stored prose) and
    `wiki_mcp/server.py`'s `_quote_check` (over a single in-flight
    mint()/write() prose, before it's written). `iter_quote_claims`/
    `iter_bare_quote_claims` are already the shared PARSERS of the two
    quote shapes; this is the shared VERIFIER for both, so a future fix to
    the anti-fabrication check never has to happen in more than one place
    (and can't drift between call sites).

    Covers TWO quote shapes:
      - ATTRIBUTED (`"..." ([[source]])`, via `iter_quote_claims`) —
        verified against THAT NAMED source's own root-ancestor text, same
        as always.
      - BARE (`> "…"` with no attribution, via `iter_bare_quote_claims`) —
        never verified before this: a mutated word inside one sailed
        through the scanner with zero errors (the real escape this closes:
        `wiki/go.md`'s "користуються" vs. its source's "користуюся").
        With no named source to check against, it's verified against the
        UNION of `own_sources`' root-ancestor text instead — `own_sources`
        is the page's OWN declared `sources:` (or, for an in-flight mint()/
        write(), the sources that call is ABOUT to write) — resolved via
        the same `_sources_ancestor_texts` chokepoint `root_ancestor_texts`
        itself resolves a stored page's sources through. Callers that pass
        no `own_sources` (there should be none — every caller already knows
        its target sources before this runs) get zero bare-quote coverage,
        never a silent false pass.

    Yields `{"kind": "unverifiable_quote"|"quote_mismatch", "source": ...,
    "quote": ...}` for every ATTRIBUTED claim whose named source has no
    root-ancestor text at all (unverifiable) or whose quote doesn't occur
    verbatim (normalized) in that text (mismatch); same two `kind`s, PLUS
    `"unattributed": True`, for a BARE quote with the same two failure
    modes against `own_sources`'s combined text — reusing the existing
    `kind`s (not a new category) keeps every downstream consumer (report
    sections, housekeep()'s judgment queue) working unmodified; the added
    `unattributed` key is what a hint_fn branches on to say "correct the
    quote or attribute it" instead of naming a single (nonexistent) source."""
    issues = []
    for quote, src_raw in iter_quote_claims(text):
        src_slug = slugify(link_target_key(src_raw))
        texts = root_ancestor_texts(pages, root, src_slug)
        if src_slug in pages and is_root_page(pages[src_slug]):
            own_src = next((x for x in pages[src_slug].sources
                             if str(x).startswith(ARCHIVE_PREFIX)), "")
            own = load_extraction_text(root, own_src) if own_src else None
            if own:
                texts = texts + [own]
        if not texts:
            issues.append({"kind": "unverifiable_quote", "source": src_slug, "quote": quote[:120]})
            continue
        if normalize_quote(quote) not in normalize_quote("\n".join(texts)):
            issues.append({"kind": "quote_mismatch", "source": src_slug, "quote": quote[:120]})

    if own_sources:
        bare_texts = _sources_ancestor_texts(pages, root, own_sources, set())
        combined_norm = normalize_quote("\n".join(bare_texts)) if bare_texts else ""
        source_label = ", ".join(norm_source_list(own_sources))
        for quote in iter_bare_quote_claims(text):
            if not bare_texts:
                issues.append({"kind": "unverifiable_quote", "source": source_label,
                                "quote": quote[:120], "unattributed": True})
            elif normalize_quote(quote) not in combined_norm:
                issues.append({"kind": "quote_mismatch", "source": source_label,
                                "quote": quote[:120], "unattributed": True})
    return issues


def _degenerate_quote_reason(title_fold, quote_text):
    """The ONE classifier behind `degenerate_quote_issues` (checked in
    order: title_echo, timestamp, short) — pulled out as its own function
    so `duplicated_quotes`'s same-ingest dupe-quote signature (below) can
    reuse the EXACT same "is this even a substantive claim" bar a page's
    own degenerate-quote check uses, rather than drifting into a second,
    subtly different definition of "substantive". Returns the reason
    string, or None if the quote is substantive."""
    q = quote_text.strip()
    if title_fold and fold(q) == title_fold:
        return "title_echo"
    if _TIMESTAMP_QUOTE_RE.match(q):
        return "timestamp"
    if len(q) < DEGENERATE_QUOTE_MIN_CHARS:
        return "short"
    return None


def degenerate_quote_issues(page_title, body):
    """A quote-pinned claim can be perfectly verbatim-verifiable (see
    `quote_claim_issues`) and still be worthless as a claim — this is a
    SEPARATE check for that shape, not a stricter version of the same one.
    Yields `{"reason": "title_echo"|"timestamp"|"short", "source": ...,
    "quote": ...}` for every quote-pinned claim in `body` that:
      - `title_echo`  — folds to the page's OWN title (a "quote" that's just
        the concept's name asserts nothing);
      - `timestamp`   — is bare-timestamp-shaped (`54:52`, video/chapter
        marker debris, not a claim about anything);
      - `short`       — is under `DEGENERATE_QUOTE_MIN_CHARS` chars (too
        short to carry a substantive claim).
    Checked in that order; a quote is reported for the FIRST reason it
    matches, never more than once."""
    title_fold = fold(page_title)
    for quote, src_raw in iter_quote_claims(body):
        reason = _degenerate_quote_reason(title_fold, quote)
        if reason:
            src_slug = slugify(link_target_key(src_raw))
            yield {"reason": reason, "source": src_slug, "quote": quote.strip()[:120]}


_INLINE_QUOTE_RE = re.compile(r'"([^"]{3,600})"')
_MIN_INLINE_QUOTE_WORDS = 8


def inline_unattributed_quote_issues(body):
    """ADVISORY-ONLY (`inline_unattributed_quotes`) — the C2 blind spot: a
    long inline `"..."` run typed mid-sentence, with no `([[source]])`
    attribution and not on its own blockquote line, escapes BOTH existing
    quote parsers. `iter_quote_claims`/`_QUOTE_CLAIM_RE` requires the
    trailing `([[source]])`; `iter_bare_quote_claims`/`_BARE_QUOTE_LINE_RE`
    requires a REAL Markdown blockquote (`>` at line start, MULTILINE-
    anchored). A literal `>` typed mid-paragraph ("...positions itself as
    > "..." and describes itself as > "..."." — the exact `linear.md`
    fabrication shape) satisfies neither, so a fabricated quote riding
    this exact channel was never checked against anything. This function
    can't verify such a quote either (it's unattributed by definition) —
    it only flags that unverifiable prose exists, for a human/LLM to pin
    properly (`> "..." ([[source]])`) or rewrite as plain prose.

    Modeled on `degenerate_quote_issues` above: fence-aware via
    `strip_fences_only`, yields one `{"quote": ...}` dict per flagged run.

    A short quoted run (<8 words) is deliberately never flagged — that's
    the exact scare-quote/terminology false-positive shape CONVENTIONS.md
    reserves inline `"..."` for, and the reason this check was originally
    left out (see C2)."""
    text = strip_fences_only(body)
    attributed_spans = {m.span(1) for m in _QUOTE_CLAIM_RE.finditer(text)}
    bare_line_spans = {m.span(1) for m in _BARE_QUOTE_LINE_RE.finditer(text)}
    for m in _INLINE_QUOTE_RE.finditer(text):
        span = m.span(1)
        if span in attributed_spans or span in bare_line_spans:
            continue
        quote = m.group(1)
        if len(quote.split()) < _MIN_INLINE_QUOTE_WORDS:
            continue
        yield {"quote": quote.strip()[:200]}


def _page_substantive_quote_norms(page):
    """Every normalized, non-degenerate quote text (attributed OR bare)
    pinned in `page`'s prose — the shared per-page fingerprint behind
    `duplicated_quotes`'s same-ingest dupe-quote signature: two CONTENT
    pages sharing >=2 of these normalized lines is the exact observed
    shape a single over-eager ingest produces (e.g. `caged-system` /
    `caged-system-fretboard-map` pulling the identical pull-quotes onto
    two pages). A quote already flagged degenerate on ITS OWN page (title-
    echo/timestamp/short) carries no duplication signal worth acting on,
    so it's excluded here via the same `_degenerate_quote_reason` bar
    `degenerate_quote_issues` uses — never a second, drifting definition
    of "substantive"."""
    title_fold = fold(page.title)
    norms = set()
    for quote, _src_raw in iter_quote_claims(page.prose):
        if _degenerate_quote_reason(title_fold, quote) is None:
            norms.add(normalize_quote(quote))
    for quote in iter_bare_quote_claims(page.prose):
        if _degenerate_quote_reason(title_fold, quote) is None:
            norms.add(normalize_quote(quote))
    return norms


# ===========================================================================
# M6 (D7): deterministic index.md clustering — no label propagation
# anywhere (order-sensitive, non-deterministic across runs); every choice
# below is a pure function of a fixed sort key, so two `cluster_index()`
# calls over the SAME (pages, conceptual_inbound) always produce the exact
# same structure, and `wiki_mcp/server.py`'s renderer built on top of it is
# what makes two consecutive `housekeep()` runs on an unchanged vault emit a
# byte-identical `index.md`.
# ===========================================================================

# Pass 2 (see `cluster_index`) is a bounded greedy chase, not an unbounded
# fixpoint loop — generous for any vault this system's page-count range
# will ever reach; a chain of unassigned pages so long it isn't fully
# absorbed within this many rounds simply finishes joining on the NEXT
# `housekeep()` call instead (self-correcting, never wrong, only briefly
# incomplete) rather than one call scanning unboundedly.
_CLUSTER_PASS2_MAX_ROUNDS = 50


def _conceptual_adjacency_content(content, conceptual_inbound):
    """Undirected conceptual adjacency restricted to CONTENT pages (no
    redirect ever anchors, joins, or counts as cluster membership — see
    `cluster_index`'s docstring) — `slug -> set of adjacent content slugs`.
    Built from the one authoritative `compute_conceptual_inbound`, never a
    second edge-typing derivation (mirrors `wiki_mcp/server.py`'s own
    `_conceptual_adjacency`, which this module can't import — server.py is
    the dependent, not the other way around)."""
    adjacency = {s: set() for s in content}
    for target, linkers in conceptual_inbound.items():
        if target not in content:
            continue
        for linker in linkers:
            if linker not in content:
                continue
            adjacency[target].add(linker)
            adjacency[linker].add(target)
    return adjacency


def cluster_index(pages, conceptual_inbound):
    """Deterministic greedy clustering of the CONCEPTUAL graph for
    `index.md` (M6, D7) — replaces a flat alphabetical dump with topical
    clusters. Every content page ends up in exactly one of three places:
    a named cluster, `islands`, or (for a redirect) `aliases`.

    Algorithm, all stages over `content_pages(pages)` only (a redirect
    never anchors/joins/counts as membership — reported separately as an
    alias pair instead):

      1. ANCHORS — every content page with conceptual inbound count >=
         `DENSE_INBOUND_THRESHOLD`, ordered `(-inbound, slug)`. Each seeds
         its own single-member cluster; anchors never merge with each
         other even when mutually adjacent.
      2. PASS 1 — every unassigned non-anchor page directly adjacent
         (undirected) to >= 1 anchor joins the anchor it shares the most
         links with. Conceptual adjacency here is a plain edge-exists bit
         (never a multi-edge count), so "most links" reduces in practice
         to its own tie rule: `(-inbound, anchor_slug)` — the higher-
         inbound adjacent anchor wins, slug breaks a further tie. Iterated
         in slug order (immaterial to the OUTCOME here — a candidate's
         anchor choice depends only on the fixed anchor set, never on
         what's been assigned so far in this pass — but fixed anyway so
         the order is never an accident a later edit could silently make
         load-bearing).
      3. PASS 2 — chains further: repeated rounds, each iterating
         UNASSIGNED pages in slug order; a page adjacent to an
         ALREADY-ASSIGNED page (an assignment made earlier in THIS SAME
         round is visible immediately — a deliberate choice: it lets one
         round absorb an entire slug-ordered chain instead of needing one
         round per hop, and the result stays order-STABLE — same input,
         same fixed iteration order, same output every call — even though
         it is order-SENSITIVE relative to a differently-ordered
         hypothetical implementation) joins the cluster of whichever
         already-assigned neighbor has the highest inbound count (tie:
         neighbor slug) — the same rule pass 1 uses, just against a
         neighbor instead of an anchor directly. Bounded at
         `_CLUSTER_PASS2_MAX_ROUNDS` rounds or an empty round, whichever
         first (see the constant's own comment).
      4. LEFTOVERS — every page still unassigned after pass 2 forms
         undirected connected components using ONLY edges to OTHER still-
         unassigned pages (an already-assigned page's cluster is fixed and
         never reopened). A component with >= 3 members becomes its own
         cluster, anchored on its max-`(-inbound, slug)` member. A smaller
         component (1 or 2 pages, including every zero-degree singleton)
         goes to `islands` instead — its members individually, not as a
         mini-cluster.

    Returns `{"clusters": [{"anchor": slug, "members": [slug, ...]}, ...],
    "islands": [...], "aliases": [(loser_slug, survivor_slug), ...]}`:
      - `clusters` ordered `(-len(members), anchor)`; `members` is the
        FULL membership (anchor included), alphabetical.
      - `islands` alphabetical.
      - `aliases` — one `(loser, survivor)` pair per redirect page in
        `pages`, `survivor` exactly `page.redirect` (already collapsed to
        its final target by `wiki_mcp/server.py`'s own redirect-chain
        pre-pass, same as everywhere else this module reads `.redirect`),
        sorted by `loser`.
    """
    content = content_pages(pages)
    inbound_count = {s: len(conceptual_inbound.get(s, ())) for s in content}
    adjacency = _conceptual_adjacency_content(content, conceptual_inbound)

    anchors = sorted(
        (s for s in content if inbound_count.get(s, 0) >= DENSE_INBOUND_THRESHOLD),
        key=lambda s: (-inbound_count[s], s))
    anchor_set = set(anchors)

    assignment = {a: a for a in anchors}
    members = {a: {a} for a in anchors}

    # --- pass 1 --------------------------------------------------------
    for slug in sorted(content):
        if slug in assignment:
            continue
        adj_anchors = [a for a in adjacency.get(slug, ()) if a in anchor_set]
        if not adj_anchors:
            continue
        chosen = min(adj_anchors, key=lambda a: (-inbound_count[a], a))
        assignment[slug] = chosen
        members[chosen].add(slug)

    # --- pass 2 (bounded, order-stable — see docstring) -----------------
    unassigned = {s for s in content if s not in assignment}
    for _round in range(_CLUSTER_PASS2_MAX_ROUNDS):
        if not unassigned:
            break
        progressed = False
        for slug in sorted(unassigned):
            if slug in assignment:
                continue  # assigned earlier THIS round
            adj_assigned = [n for n in adjacency.get(slug, ()) if n in assignment]
            if not adj_assigned:
                continue
            chosen_neighbor = min(adj_assigned, key=lambda n: (-inbound_count.get(n, 0), n))
            target_anchor = assignment[chosen_neighbor]
            assignment[slug] = target_anchor
            members[target_anchor].add(slug)
            progressed = True
        unassigned = {s for s in unassigned if s not in assignment}
        if not progressed:
            break

    # --- leftovers: connected components among still-unassigned pages ---
    islands = []
    extra_clusters = []
    seen = set()
    for slug in sorted(unassigned):
        if slug in seen:
            continue
        comp = {slug}
        seen.add(slug)
        stack = [slug]
        while stack:
            cur = stack.pop()
            for nxt in adjacency.get(cur, ()):
                if nxt in unassigned and nxt not in seen:
                    seen.add(nxt)
                    comp.add(nxt)
                    stack.append(nxt)
        if len(comp) >= 3:
            comp_anchor = min(comp, key=lambda s: (-inbound_count.get(s, 0), s))
            extra_clusters.append((comp_anchor, comp))
        else:
            islands.extend(comp)

    clusters = [{"anchor": a, "members": sorted(members[a])} for a in anchors]
    clusters += [{"anchor": a, "members": sorted(c)} for a, c in extra_clusters]
    clusters.sort(key=lambda c: (-len(c["members"]), c["anchor"]))

    aliases = sorted(((s, p.redirect) for s, p in pages.items() if p.redirect),
                      key=lambda t: t[0])

    return {"clusters": clusters, "islands": sorted(set(islands)), "aliases": aliases}


def scan(root, scope=""):
    wiki_dir = os.path.join(root, "wiki")
    if not os.path.isdir(wiki_dir):
        return {"error": f"no wiki/ directory under {root!r}"}

    pages, archive_files, listing_issues = build_graph(root)
    archive_names = archive_files | {f.lower() for f in archive_files}

    corrupt_frontmatter = sorted(s for s, p in pages.items() if p.corrupt)

    # --- link resolution (dead / inbound) — edges resolve through redirect
    # hops (compute_inbound); dead_links only needs raw membership. `inbound`
    # (FULL graph, provenance included) stays reserved for `abandoned_
    # ingests` and the near-dupe `_mutual_link` check below — every other
    # consumer (orphans, linkless_pages, dense_nodes, metrics) reads
    # `conceptual_inbound` instead (M1 edge typing — see `compute_
    # conceptual_inbound`'s docstring for why the two must never be
    # conflated). ------------------------------------------------------------
    inbound = compute_inbound(pages)
    conceptual_inbound = compute_conceptual_inbound(pages)

    dead_links = []
    for slug, p in pages.items():
        for raw in p.prose_links:
            target_raw = raw.split("|", 1)[0].split("#", 1)[0].strip()
            if not target_raw:
                continue
            if target_raw in archive_names or target_raw.lower() in archive_names:
                continue  # archive attachment link — not a page, not dead
            tkey = link_target_key(raw)
            if tkey == slug:
                continue
            if tkey not in pages:
                dead_links.append({"page": slug, "target": raw})

    dead_links = sorted({(d["page"], d["target"]): d for d in dead_links}.values(),
                         key=lambda d: (d["page"], d["target"]))

    content = content_pages(pages)

    # orphans excludes redirects (content_pages) AND root pages (those are
    # reported as abandoned_ingests instead — never both for the same page).
    # M1 (edge typing): inbound here is CONCEPTUAL — a page reachable only
    # via quote-pin citations from other pages' prose (e.g. windmill's old
    # "45 inbound links" that were 39 quote-pin self-citations) now scores
    # zero conceptual inbound and surfaces here, exposing exactly the
    # disconnection the un-typed metric was blind to.
    orphans = sorted(
        s for s, p in content.items()
        if not conceptual_inbound.get(s) and not is_root_page(p)
    )

    # --- linkless pages (zero CONCEPTUAL outbound [[links]] — the mirror
    # image of `orphans`, which is about zero conceptual INBOUND links). M1
    # (edge typing): an out-link that's EITHER a quote-pin attribution OR a
    # link back to the page's own declared `sources:` is provenance, not a
    # conceptual relationship (see `compute_conceptual_inbound`/`conceptual_
    # out_keys`), so it no longer counts here — a concept page whose only
    # links are quote attributions to its own root now fails this check.
    # That is an ACCEPTED behavioral tightening, not a bug: the minimal
    # compliant fix is one real link to a genuinely RELATED, DIFFERENT page
    # (its own `unlinked_mentions` echo, or a category sentence) — a link
    # to the page's own root/source is provenance and does NOT fix
    # linklessness anymore. A root page is exempt (its own body is
    # legitimately a thin bibliographic record with no obligation to link
    # out); a redirect has no prose to link from at all. -------------------
    # M5: a FORM_SLUGS page is code-maintained and its ONE meaningful link
    # (to the root that first classified into it) is structurally its own
    # declared `sources:` entry — excluded from conceptual_out_keys as
    # provenance, same as any other page's own-source link (see (b) above).
    # Exempt it here the same way a root page is exempt: neither owes the
    # rest of the graph an outbound conceptual link beyond restating where
    # it came from.
    linkless_pages = sorted(
        s for s, p in content.items()
        if not is_root_page(p) and s not in FORM_SLUGS and not conceptual_out_keys(p)
    )

    # --- redirect integrity ----------------------------------------------
    redirect_dead = []
    redirect_chains = []
    for s, p in pages.items():
        if not p.redirect:
            continue
        tgt = p.redirect
        if tgt not in pages:
            redirect_dead.append({"page": s, "target": tgt})
        elif pages[tgt].redirect:
            redirect_chains.append({"page": s, "target": tgt, "next": pages[tgt].redirect})

    # --- source-chain provenance -------------------------------------------
    missing_sources = sorted(s for s, p in pages.items() if not p.sources)
    broken_provenance = []
    dangling_source_refs = []
    for s, p in pages.items():
        if not p.sources:
            continue
        ok = False
        for src in p.sources:
            src = str(src)
            if src.startswith(ARCHIVE_PREFIX):
                if os.path.isfile(os.path.join(root, src)):
                    ok = True
                else:
                    dangling_source_refs.append({"page": s, "source_ref": src})
                continue
            sslug = slugify(link_target_key(src))
            if sslug not in pages:
                dangling_source_refs.append({"page": s, "source_ref": src})
                continue
            if root_ancestor_texts(pages, root, sslug) or is_root_page(pages[sslug]):
                ok = True
        if not ok:
            broken_provenance.append(s)
    broken_provenance.sort()

    # --- abandoned ingests --------------------------------------------------
    # A root counts as "worked" if EITHER (a) some page's prose links to it
    # (inbound), OR (b) some page's PROVENANCE chain — its managed, prose-
    # stripped `## Sources` section, which never becomes a prose link — names
    # it, transitively through redirects (compute_cited_roots; see its
    # docstring for why compute_inbound alone misses this). Exemption: a
    # root whose OWN body already carries quote-pinned claims is not
    # "abandoned" either — this covers a single-concept source where the
    # root page IS the concept (no separate concept page was ever needed).
    # Checked as EITHER an attributed claim (`iter_quote_claims`) OR a bare
    # blockquote one (`iter_bare_quote_claims`) — a root's own quote
    # attributed to itself is exactly `scrub_self_attributed_quotes`'s
    # target (the B4 pattern: circular, now mechanically scrubbed to a bare
    # quote by write()/mint()), so this exemption must recognize the SAME
    # claim in its post-scrub bare form, not just its pre-scrub attributed
    # one — the review's own note that "other root pages use bare
    # blockquotes for the same convention" confirms both shapes were always
    # meant to count equally here.
    cited_roots = compute_cited_roots(pages)
    abandoned_ingests = sorted(
        s for s, p in content.items()
        if is_root_page(p) and not inbound.get(s) and s not in cited_roots
        and not list(iter_quote_claims(p.prose)) and not list(iter_bare_quote_claims(p.prose))
    )

    # --- near-duplicate names (L3/L4 healing queue) -------------------------
    def _mutual_link(a, b):
        """True iff EITHER `a`'s or `b`'s prose links to the other (resolved
        through redirect hops) — the near_dupes `acknowledged` signal: the
        SAME convention mint()'s own near-dupe body-link escape hatch uses
        (a body [[link]] to the candidate IS the acknowledgment that two
        similarly-named pages are genuinely distinct, not a duplicate)."""
        def _links(x, y):
            px = pages.get(x)
            if not px:
                return False
            return any(resolve_redirect(pages, link_target_key(t)) == y for t in px.prose_links)
        return _links(a, b) or _links(b, a)

    near_dupes = []
    seen_pairs = set()
    all_slugs = sorted(content)
    for a in all_slugs:
        for b in difflib.get_close_matches(a, all_slugs, n=4, cutoff=NEAR_DUP_CUTOFF):
            if b == a:
                continue
            pair = tuple(sorted((a, b)))
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            # Exact fold-equality would already be an L1 hard mint-time block
            # (so it can only appear on disk via a hand-edit or two independent
            # mints that both slipped through) — flag those with higher signal.
            near_dupes.append({"a": pair[0], "b": pair[1], "fold_equal": fold(pair[0]) == fold(pair[1]),
                                "token_prefix": token_prefix_pair(pair[0], pair[1]),
                                "fold_prefix": False,
                                "acknowledged": _mutual_link(pair[0], pair[1])})
    # Second pass: qualifier-variant pairs (`dbosify` vs `dbosify-postgres-
    # considered-harmful`) that difflib's ratio-based cutoff misses entirely
    # once the length disparity gets large enough — token_prefix_pair catches
    # these directly, independent of difflib's score.
    for i, a in enumerate(all_slugs):
        for b in all_slugs[i + 1:]:
            pair = (a, b)
            if pair in seen_pairs:
                continue
            # M5: a FORM_SLUGS page hard-collides with any future concept
            # page that happens to be its bare qualifier root ("video" vs
            # "video-source") by construction — never a real duplicate, so
            # this pass skips any pair with a FORM_SLUGS endpoint entirely
            # (mint()'s own `_token_prefix_matches` gate carries the same
            # exemption — see FORM_SLUGS's docstring).
            if a in FORM_SLUGS or b in FORM_SLUGS:
                continue
            if token_prefix_pair(a, b):
                seen_pairs.add(pair)
                near_dupes.append({"a": a, "b": b, "fold_equal": fold(a) == fold(b), "token_prefix": True,
                                    "fold_prefix": False, "acknowledged": _mutual_link(a, b)})
    # Third pass: same-root fold-prefix pairs (`amazon-dynamo` vs
    # `amazon-dynamodb` — single hyphen-tokens each, so neither difflib's
    # cutoff nor token_prefix_pair's hyphen-token match catches them) — soft
    # signal ONLY, never a mint-time gate (see fold_prefix_pair's docstring):
    # scoped to pairs that ALSO share a root ancestor, so an unrelated
    # coincidental fold-prefix elsewhere in the vault ("go"/"google") is
    # never flagged just because the strings happen to prefix-match.
    root_ancestors_cache = {s: page_root_ancestors(pages, s) for s in content}
    for i, a in enumerate(all_slugs):
        for b in all_slugs[i + 1:]:
            pair = (a, b)
            if pair in seen_pairs:
                continue
            if not fold_prefix_pair(a, b):
                continue
            if not (root_ancestors_cache.get(a) & root_ancestors_cache.get(b)):
                continue
            seen_pairs.add(pair)
            near_dupes.append({"a": a, "b": b, "fold_equal": False, "token_prefix": False,
                                "fold_prefix": True, "acknowledged": _mutual_link(a, b)})
    near_dupes.sort(key=lambda d: (not d["fold_equal"], not d["token_prefix"], d["a"], d["b"]))

    # --- quote verification --------------------------------------------------
    unverifiable_quotes = []
    quote_mismatches = []
    for s, p in pages.items():
        for it in quote_claim_issues(pages, root, p.prose, own_sources=p.sources):
            entry = {"page": s, "source": it["source"], "quote": it["quote"]}
            if it.get("unattributed"):
                entry["unattributed"] = True
            if it["kind"] == "unverifiable_quote":
                unverifiable_quotes.append(entry)
            else:
                quote_mismatches.append(entry)

    # --- degenerate quotes (worthless even when perfectly verifiable) ------
    degenerate_quotes = []
    for s, p in pages.items():
        for it in degenerate_quote_issues(p.title, p.prose):
            degenerate_quotes.append({"page": s, **it})

    # --- inline unattributed quotes (ADVISORY — C2 blind spot; see
    # `inline_unattributed_quote_issues`'s docstring) -----------------------
    inline_unattributed_quotes = []
    for s, p in pages.items():
        for it in inline_unattributed_quote_issues(p.prose):
            inline_unattributed_quotes.append({"page": s, **it})

    # --- self-links in prose (ADVISORY — C3 blind spot) ---------------------
    # A page's own slug among its OWN prose links (an ordinary self-link, or
    # a quote-pin attributing to itself) is already silently excluded from
    # every conceptual-edge computation (`conceptual_out_keys`'s `-
    # {page.slug}`, `compute_conceptual_inbound`'s `resolved == slug` check,
    # `compute_inbound`'s same check) — harmless for graph math, but
    # invisible: nothing ever reported that the prose contains one (e.g.
    # `design-and-implementation-of-duckdb-internals.md`'s two self-
    # citations). This reuses the SAME `out_keys` derivation those
    # exclusions already compute from — never a second, drifting notion of
    # "links to itself".
    self_links_in_prose = sorted(s for s, p in pages.items() if s in p.out_keys)

    # --- duplicated quotes (same-ingest near-dupe SIGNATURE) ----------------
    # Two CONTENT pages pinning >=2 of the SAME normalized, non-degenerate
    # blockquote lines is the exact shape one over-eager ingest produces
    # (e.g. `caged-system`/`caged-system-fretboard-map` sharing identical
    # pull-quotes) — a legitimate concept split pulls DIFFERENT quotes from
    # the source, so this is a strong same-ingest dupe signal, distinct from
    # (and a stronger gate than) name-similarity-based `near_dupes`.
    quote_norms = {s: _page_substantive_quote_norms(p) for s, p in content.items()}
    duplicated_quotes = []
    for i, a in enumerate(all_slugs):
        a_norms = quote_norms.get(a) or set()
        if len(a_norms) < 2:
            continue
        for b in all_slugs[i + 1:]:
            b_norms = quote_norms.get(b) or set()
            if len(b_norms) < 2:
                continue
            shared = a_norms & b_norms
            if len(shared) >= 2:
                duplicated_quotes.append({"a": a, "b": b, "shared": sorted(q[:120] for q in shared)})

    # --- ungrounded titles ----------------------------------------------------
    # Root pages are excluded: their title is filename-derived BY DESIGN
    # (ingest() defaults title= to the source filename's stem when none is
    # given) — it never has to occur verbatim in its own extracted text, so
    # flagging it here would just be noise with no action a marker could
    # enable (see A0.3).
    ungrounded_titles = []
    for s, p in content.items():
        if is_root_page(p) or s in FORM_SLUGS:
            continue  # M5: a code-minted form title ("Video source") is
            # never expected to occur verbatim in any archive extraction.
        texts = root_ancestor_texts(pages, root, s)
        if not texts:
            continue  # no root ancestor at all — that's broken_provenance's job
        grounded = title_grounded(p.title, texts)
        if not grounded:
            direct_root = any(
                str(src).startswith(ARCHIVE_PREFIX)
                or (slugify(link_target_key(src)) in pages and is_root_page(pages[slugify(link_target_key(src))]))
                for src in p.sources
            )
            ungrounded_titles.append({"page": s, "direct_source_is_root": direct_root})

    # --- oversized -------------------------------------------------------
    oversized = []
    for s, p in pages.items():
        if p.words >= HARD_CAP_WORDS or p.lines >= HARD_CAP_LINES:
            sev = "hard"
        elif p.words >= SOFT_CAP_WORDS or p.lines >= SOFT_CAP_LINES:
            sev = "soft"
        else:
            continue
        oversized.append({"page": s, "words": p.words, "lines": p.lines, "severity": sev})
    oversized.sort(key=lambda d: -d["words"])

    # --- dense nodes (hub materialization) ------------------------------
    # M1 (edge typing): inbound here is CONCEPTUAL — a page dense only on
    # quote-pin self-citations (windmill's old shape) is no longer a hub;
    # `## Referenced by` now materializes only real conceptual density.
    dense_nodes = []
    for s, p in content.items():
        cnt = len(conceptual_inbound.get(s, ()))
        if cnt < DENSE_INBOUND_THRESHOLD:
            continue
        dense_nodes.append({"page": s, "inbound": cnt, "has_listing": p.has_referenced_by})
    dense_nodes.sort(key=lambda d: -d["inbound"])
    dense_nodes_without_listing = [d["page"] for d in dense_nodes if not d["has_listing"]]

    # --- title shape (long-tail hygiene; mint()/write() already gate live) --
    malformed_titles = [
        s for s, p in pages.items()
        if len(p.title) > TITLE_MAX_LEN or "\n" in p.title
    ]

    # --- missing dates -----------------------------------------------------
    missing_dates = [
        {"page": s, "missing": [f for f in ("created", "updated") if not getattr(p, f)]}
        for s, p in pages.items()
        if not p.created or not p.updated
    ]

    # --- unrooted archive files (ingest() safety net) -----------------------
    cited_archive_files = set()
    for p in pages.values():
        for s in p.sources:
            s = str(s)
            if s.startswith(ARCHIVE_PREFIX):
                cited_archive_files.add(s[len(ARCHIVE_PREFIX):])
    unrooted_archive_files = sorted(archive_files - cited_archive_files)

    # --- self-cited sources (regression detector; should trend to 0) -------
    # server.py's `_build_page` chokepoint drops a page's own slug from its
    # `sources:` on every write/housekeep render — this category exists to
    # CATCH a corpus that predates that fix, or a page the mechanical
    # housekeep() pass never touches (a corrupt/redirect page is skipped by
    # that pass, see server.py's housekeep() docstring).
    self_cited_sources = sorted(s for s, p in pages.items() if s in {str(x) for x in p.sources})

    # --- duplicate roots (existing damage detector; repair stays judgment) -
    # >= 2 content (non-redirect) pages both citing the SAME archive/ file —
    # the master-failure shape ingest()'s identity-by-content check (A1.4)
    # now prevents going forward; this is how EXISTING damage surfaces.
    archive_to_roots = defaultdict(list)
    for s, p in content.items():
        for src in p.sources:
            src = str(src)
            if src.startswith(ARCHIVE_PREFIX):
                archive_to_roots[src].append(s)
    duplicate_roots = sorted(
        ({"archive": archive_rel, "pages": sorted(set(roots))}
         for archive_rel, roots in archive_to_roots.items() if len(set(roots)) > 1),
        key=lambda d: d["archive"])

    # --- archive/.sha256//.extracted registry drift (A0.4) ------------------
    archive_state = archive_state_issues(root)
    source_substance_flags = source_substance_issues(root)

    # --- metrics -------------------------------------------------------------
    # M1 (edge typing): `edges`/`links_per_page`/`orphan_pct` all run over
    # the CONCEPTUAL subgraph now — a corpus that's fully cross-linked only
    # via quote-pin self-citations (windmill's old shape) used to report
    # healthy density here; `provenance_edges` keeps the excluded count
    # visible instead of silently discarding it.
    total_edges = sum(len(v) for v in inbound.values())
    conceptual_edges = sum(len(v) for v in conceptual_inbound.values())
    npages = len(pages) or 1
    metrics = {
        "pages": len(pages),
        "edges": conceptual_edges,
        "provenance_edges": total_edges - conceptual_edges,
        "links_per_page": round(conceptual_edges / npages, 2),
        "orphans": len(orphans),
        "orphan_pct": round(100 * len(orphans) / npages, 1),
    }

    issues = {
        "corrupt_frontmatter": corrupt_frontmatter,
        "dead_links": dead_links,
        "orphans": orphans,
        "linkless_pages": linkless_pages,
        "redirect_dead": redirect_dead,
        "redirect_chains": redirect_chains,
        "missing_sources": missing_sources,
        "broken_provenance": broken_provenance,
        "dangling_source_refs": dangling_source_refs,
        "abandoned_ingests": abandoned_ingests,
        "near_dupes": near_dupes,
        "duplicated_quotes": duplicated_quotes,
        "unverifiable_quotes": unverifiable_quotes,
        "quote_mismatches": quote_mismatches,
        "degenerate_quotes": degenerate_quotes,
        "inline_unattributed_quotes": inline_unattributed_quotes,
        "self_links_in_prose": self_links_in_prose,
        "ungrounded_titles": ungrounded_titles,
        "oversized": oversized,
        "dense_nodes_without_listing": dense_nodes_without_listing,
        "malformed_titles": malformed_titles,
        "missing_dates": missing_dates,
        "non_canonical_filename": listing_issues["non_canonical_filename"],
        "slug_collision": listing_issues["slug_collision"],
        "unrooted_archive_files": unrooted_archive_files,
        "self_cited_sources": self_cited_sources,
        "duplicate_roots": duplicate_roots,
        "archive_state": archive_state,
        "source_substance": source_substance_flags,
    }
    summary = {k: len(v) for k, v in issues.items()}
    summary["pages"] = len(pages)

    report = {"root": os.path.abspath(root), "summary": summary, "metrics": metrics, "issues": issues}

    if scope:
        scope_slug = slugify(scope)
        # subgraph = scope page + every page whose (transitive) sources reach it
        subgraph = set()

        def cites_scope(s, seen=None):
            seen = seen or set()
            if s in seen or s not in pages:
                return False
            seen = seen | {s}
            if s == scope_slug:
                return True
            for src in pages[s].sources:
                src = str(src)
                if src.startswith(ARCHIVE_PREFIX):
                    continue
                sslug = slugify(link_target_key(src))
                if cites_scope(sslug, seen):
                    return True
            return False

        for s in pages:
            if s == scope_slug or cites_scope(s):
                subgraph.add(s)

        def _filt(items):
            out = []
            for it in items:
                if isinstance(it, str):
                    keep = it in subgraph
                else:
                    page = it.get("page")
                    if page is not None:
                        keep = page in subgraph
                    else:
                        # Pair-shaped item (near_dupes / duplicated_quotes) —
                        # no single "page" key. Match if EITHER endpoint is
                        # in the subgraph: checking only "a" (the historical
                        # bug here) silently dropped a pair from a scoped
                        # report whenever its "a" endpoint happened to sit
                        # outside this ingest's subgraph but "b" was inside
                        # it — a near-dupe/duplicated-quote pair must surface
                        # from EITHER side.
                        keep = it.get("a") in subgraph or it.get("b") in subgraph
                if keep:
                    out.append(it)
            return out

        # Vault-wide hygiene facts (see `SCOPE_UNFILTERED_CATEGORIES`) are
        # never scope-filtered — they always show in full here (`scan()`'s
        # own contract is unchanged by housekeep()'s further count-collapse
        # of these same categories in a scoped response — see server.py).
        scoped_issues = {k: (v if k in SCOPE_UNFILTERED_CATEGORIES else _filt(v))
                         for k, v in issues.items()}
        # abandoned_ingests joins the hard gate here (never orphans — see
        # scan()'s orphans comment: a root just ingested legitimately has no
        # inbound links yet, so gating on orphans would make EVERY fresh
        # ingest permanently unclean). linkless_pages DOES join the gate
        # (unlike orphans) — a freshly minted page having zero OUTBOUND
        # links is squarely this ingest's own doing, not something that
        # needs the rest of the corpus to catch up first. degenerate_quotes
        # gates on only the title_echo reason (a quote that's just the
        # page's own name is unambiguously worthless); timestamp/short stay
        # judgment-queue-only so a talk/video ingest's legitimately short/
        # timestamped source material doesn't hard-fail this ingest's
        # completion gate. near_dupes gates only on UNACKNOWLEDGED pairs — a
        # pair either page's prose already cross-links (or a same-root
        # fold-prefix pair judged genuinely distinct) never blocks; an
        # unacknowledged pair is fixed by merge OR a cross-link stating the
        # distinction, so the gate is always satisfiable.
        title_echo_quotes = [d for d in scoped_issues["degenerate_quotes"] if d["reason"] == "title_echo"]
        unacknowledged_near_dupes = [d for d in scoped_issues["near_dupes"] if not d.get("acknowledged")]
        report["scope"] = {
            "root_slug": scope_slug,
            "pages": sorted(subgraph),
            "issues": scoped_issues,
            "clean": all(not scoped_issues[k] for k in (
                "corrupt_frontmatter", "dead_links", "missing_sources",
                "broken_provenance", "dangling_source_refs", "malformed_titles",
                "missing_dates", "abandoned_ingests", "duplicated_quotes",
                "linkless_pages")) and not title_echo_quotes and not unacknowledged_near_dupes,
        }

    return report


def as_text(report):
    if "error" in report:
        return report["error"]
    out = [f"wiki graph scan — {report['root']}", f"pages: {report['summary']['pages']}"]
    m = report.get("metrics")
    if m:
        out.append(f"link density: {m['links_per_page']} conceptual links/page  |  "
                   f"orphans: {m['orphans']} ({m['orphan_pct']}%)  |  "
                   f"conceptual edges: {m['edges']}  |  provenance edges: {m['provenance_edges']}")
    out.append("")
    if "scope" in report:
        sc = report["scope"]
        out.append(f"==== SCOPE: {sc['root_slug']} ({len(sc['pages'])} pages) ====")
        out.append(f"clean: {sc['clean']}")
        for k, v in sc["issues"].items():
            if v:
                out.append(f"  [{k}] {len(v)}")
                for it in v[:20]:
                    out.append(f"    - {json.dumps(it) if isinstance(it, dict) else it}")
        out.append("")
    labels = {
        "corrupt_frontmatter": "Pages with invalid YAML frontmatter (must be 0)",
        "dead_links": "Dead wikilinks",
        "orphans": "Orphan pages (no inbound links)",
        "linkless_pages": "Linkless pages (content page, zero outbound [[links]] in its own prose)",
        "redirect_dead": "Redirects pointing at a nonexistent page",
        "redirect_chains": "Redirect chains (redirect -> redirect; should collapse)",
        "missing_sources": "Pages with no sources: at all (PROVENANCE VIOLATION)",
        "broken_provenance": "Pages whose source chain never reaches archive/ (PROVENANCE VIOLATION)",
        "dangling_source_refs": "sources: entries pointing at nothing",
        "abandoned_ingests": "Root pages with no derived page citing them yet (prose OR sources:)",
        "near_dupes": "Near-duplicate page names (merge candidates)",
        "duplicated_quotes": "Content page pairs pinning >=2 of the SAME quote (same-ingest dupe signature)",
        "unverifiable_quotes": "Quote-pinned claims whose named source has no archive root",
        "quote_mismatches": "Quote-pinned claims not found in their source's extraction",
        "degenerate_quotes": "Quote-pinned claims that echo the title / are a timestamp / too short",
        "inline_unattributed_quotes": "Inline \"...\" runs (>=8 words) with no ([[source]]) attribution and no blockquote line (ADVISORY)",
        "self_links_in_prose": "Pages whose own prose links to themselves (ADVISORY)",
        "ungrounded_titles": "Titles that don't occur in any root ancestor's text",
        "oversized": "Oversized pages (split candidates)",
        "dense_nodes_without_listing": "Dense nodes missing a materialized '## Referenced by' listing",
        "malformed_titles": "Titles violating the shape rule (>80 chars or multi-line)",
        "missing_dates": "Pages missing created:/updated:",
        "non_canonical_filename": "Pages whose filename isn't <slug>.md (hand-created/renamed)",
        "slug_collision": "Two+ filenames slugify to the same page identity (shadowed ones skipped)",
        "unrooted_archive_files": "archive/ files not cited by any page's sources: (orphaned ingest)",
        "self_cited_sources": "Pages that list themselves in sources: (regression detector)",
        "duplicate_roots": "2+ content pages citing the same archive/ file (master-failure damage)",
        "archive_state": "archive/.sha256 / .extracted registry drift (broken symlinks, orphaned extractions)",
        "source_substance": "Sources whose effective text is thin (<120B) or degenerate (incompressible/repetitive — gutted?)",
    }
    for key, label in labels.items():
        items = report["issues"][key]
        out.append(f"## {label}: {len(items)}")
        for it in items[:50]:
            out.append(f"  - {json.dumps(it) if isinstance(it, dict) else it}")
        if len(items) > 50:
            out.append(f"  ... and {len(items) - 50} more")
        out.append("")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".", help="vault root (contains wiki/)")
    ap.add_argument("--format", choices=["json", "text"], default="json")
    ap.add_argument("--scope", default="", help="restrict issues to one root slug's subgraph")
    args = ap.parse_args()
    report = scan(args.root, scope=args.scope)
    if args.format == "text":
        print(as_text(report))
    else:
        print(json.dumps(report, indent=2))
    if "error" in report:
        sys.exit(1)


if __name__ == "__main__":
    main()
