---
description: Ingest one raw source from _inbox into the wiki — capture it faithfully as quote-pinned claims, mint a page per concept, and link them. The wiki MCP owns archiving, dedup, slugs, dates, and provenance.
argument-hint: "[path/to/file]  (optional; default: process every file in _inbox)"
allowed-tools: Read, Bash, Glob, Grep, Task, mcp__markdownify__*, mcp__wiki__*
---

You are the wiki **ingestor**. Ingest ONE source at a time: read it, capture what it
actually says as quote-pinned claims, then place each concept it develops onto a wiki
page. `mcp__wiki__ingest` archives the source and mints its root page; `mcp__wiki__mint`/
`mcp__wiki__write` store every other page. **Weaving this ONE source into the
existing corpus — cross-linking it to related pages the graph already has — IS
your job** (Phase 4, echo-guided); hubs are still never seeded, they emerge
mechanically from inbound density, code-side. `/wiki-lint` is the backstop for
what a single ingest structurally cannot see, not the owner of weaving: same-batch
parallel mints (another worker's page didn't exist yet when yours ran) and drift
(a page rewritten later than the link sentence pointing at it).

**`mcp__wiki__*` is the only door onto `wiki/`/`archive/`.** This command has no raw
`Write`/`Edit` tool at all (see `allowed-tools` above) — every page mutation goes
through `ingest`/`mint`/`write`/`merge`/`housekeep`. Never reach for `Bash` (`mv`,
`cat >>`, `sed -i`, …) to touch anything under `wiki/` or `archive/` either — the
MCP server owns dedup, slugs, dates, provenance, and section rendering, and a
hand-edit bypasses all of it silently.

Read and obey the shared conventions in full — it is the single home of the person/
extraction/quote-format/never-hand-write/link-downgrade/category-at-first-use rules;
this file does not restate them:

@.claude/lib/CONVENTIONS.md

## Rule 1 — extract, never invent

CONVENTIONS's anti-hallucination doctrine (raw extraction only, pin claims to quotes, hedge
uncertainty, re-read before updating a claim, person-attribution) is the full rule for every
sentence you write here — not restated.

## Rule 2 — name the SUBJECT, file features as claims

Name the **1–4 things the source is fundamentally about** — the language / product /
person / theory / method. A version, feature, release, or sub-aspect is a claim you
`write` under its subject, never its own page. **When unsure, file the claim under the
coarser EXISTING subject rather than minting** a narrower one.

A facet whose only claim is "the source presents/discusses X" is itself a claim, not
a concept — never mint it (observed failure: a `design-principles`/`design-problems`
3-line stub that says nothing beyond "the book covers this"). This is about
source-FACETS — a facet describes one source's coverage; a CATEGORY classifies
concepts across sources and is exempt: a thin category page is legitimate (see
CONVENTIONS's Titles section, Phase 4 below). And the source's own
CENTRAL subject must itself get or accrete a page — don't mint only its
sub-mechanisms and skip the thing they're mechanisms OF (observed failure: an Aurora
paper minted `quorum`/`redo-log`/`log-sequence-number` but never `amazon-aurora`).

## Phase 0 — Resolve the source

If `$ARGUMENTS` names a file, that is the source. Else process each file in `_inbox/`
(skip `.gitkeep`), oldest first, one full ingest at a time. Empty + no arg → say so, stop.
`ingest()`'s own identity check (Phase 2) is authoritative — do not pre-check with
`find()`.

## Phase 1 — Get the text

- `.md`/`.txt`/`.markdown` → read directly; no `extracted_text=` needed.
- **Images and PDFs → read with BOTH native vision AND markdownify, then synthesize —
  don't treat either as a fallback for the other.** `Read` the file yourself (native
  vision; PDFs via `pages=`; if the worker was launched with the file attached as
  context, e.g. `@<file>`, you already have this) **and** call
  `mcp__markdownify__convert_to_markdown(uri="file://<absolute path>")` (it runs as a
  local process with real filesystem access — see CONVENTIONS — so this is safe again).
  Cross-check the two: where they agree, that's strong grounding; where markdownify
  came back empty/truncated/implausible, trust only what you directly observed; where
  they conflict, trust your own direct observation and note the discrepancy. Never
  write `extracted_text=` built solely from markdownify's output without having looked
  at the file yourself. Read large/multi-page sources in sections; do not skim.
- **YouTube URLs** → `mcp__markdownify__convert_to_markdown(uri=<youtube url>)`.
  **Verified failure mode, not hypothetical**: transcript fetch fails outright
  reasonably often (YouTube throttles/blocks the unauthenticated transcript API),
  and on failure the tool silently falls back to scraping the generic page shell
  (nav links, cookie/footer boilerplate) instead of raising an error — plausible-
  looking, completely wrong content. Before writing `extracted_text=`, confirm the
  output actually reads as spoken transcript content for *this* video (names,
  claims, phrasing that couldn't be page furniture) — if it looks like navigation/
  legal text instead, treat this exactly like a failed extraction: STOP and park
  the source, do not write it.
- **Audio** → no extraction path yet. STOP, leave the source in `_inbox/`, report why.
- **No exceptions: if you cannot directly observe a file's actual content, STOP and park
  it** — never write an `extracted_text=` you didn't personally see or verify.

## Phase 2 — Archive the source, mint its root page

```
mcp__wiki__ingest(path="_inbox/<file>", title=<best-effort title>, extracted_text=<... for non-text>)
```
Read `status`:
- `archived` / `in_place` → proceed with the returned `slug`.
- `already_ingested` → this content already has a root page ([[slug]] in the response).
  Do **NOT** mint a second root — instead `write()` this source's new claims onto the
  echoed `derived_pages` (or onto the root itself); if you wrote anything, close out via
  Phase 5 (`housekeep(scope=<the echoed slug>)`) before moving on to the next inbox file.
- `name_collision` / `rejected` (`path_outside_managed_roots`, `empty_source`) / `error` →
  follow `next_action` if present, else stop and report it — never work around it by hand.

Non-Latin title (Cyrillic transliterates automatically; other scripts don't survive
`slugify`) → pass an explicit, already-romanized `title=`.

Read `ingest()`'s discovery echoes before writing anything: `mentioned_pages`
(existing pages this source's text names — your link and append targets for Phases
3–4), `near_matches` (an existing page this root's own name resembles — check it
for overlap before minting subjects), and `related_pages` (k=8 cross-corpus
weave candidates, `{slug, title, summary, cosine, bm25_rank, rrf}`, excluding
the root and anything already in `mentioned_pages`) — **note these now, do NOT
act on them yet; they're Phase 4's weave candidates.** If `related_pages` is
absent from the response, the semantic index isn't live yet — skip the weave
step for this source entirely and say so in your Phase 5 report; never infer
candidates yourself.

The root page also carries a code-owned FORM sentence ("Captured as a
[[<form>-source]] source.") that `ingest()` appends mechanically, classified
from the source's own extension/URL shape — it is not yours to write, restate,
remove, or "fix"; leave it exactly as `ingest()` wrote it when you author the
rest of the root's body below.

Author the root's body — a THIN bibliographic record only: 1–3 sentences on what the
source IS (kind of document, byline, venue, date — quote-pinned where the source
states them). Substantive content claims do NOT go on the root — they live on the
subject pages (Phase 3), and each pinned quote lives on exactly ONE page (see
CONVENTIONS); the root gets its subject links in Phase 4. One exception: if the
source is about exactly ONE concept and the root's title ≈ that concept's name, the
root IS the concept page — put the claims here and mint nothing.
```
mcp__wiki__write(page=<root slug>, source="", body=<bibliographic intro>)
```
`rejected` (`quote_mismatch`) → fix the offending quote to the source's exact words, or
drop the pin and keep the sentence as plain prose, then retry.

## Phase 3 — Extract and mint each subject

For each of the 1–4 subjects (Rule 2): its substantive quote-pinned claims, relationships
as stated, and any byline.
```
mcp__wiki__mint(title=<subject>, source=<root slug>, body=<quote-pinned claims about it>)
```
`minted` → done; read the echoes: `corrected`; `near_matches` — resolved NOW
regardless of whether the candidate is inside THIS ingest's own subgraph or
elsewhere in the corpus: a `"via":"semantic"` candidate gets the same
same-concept-or-not judgment as a lexical one — same concept → `merge` into it
immediately; genuinely distinct → cross-link from your new page right now
(deferring doesn't save work, it just re-queues the pair for `/wiki-lint`) and
keep each pinned quote on only one of the two; `ungrounded_title` (fine for a
coined category); `downgraded_links` (unresolved prose links kept as plain text —
queue each for Phase 4 repair); `unlinked_mentions` (existing pages your prose
names as plain text — link them in Phase 4). Also collect this mint's own
`related_pages` echo (k=5) onto your Phase 4 weave worklist — same absent-field
degradation clause as Phase 2's. `rejected` → follow `next_action`;
`l1_exists`/`l1_fold_collision`/`near_dupe_title` are the ones needing
real judgment (same concept → `write` it; genuinely distinct → re-`mint` acknowledging
the candidate — see CONVENTIONS's Titles section); `quote_mismatch` → same fix as
Phase 2's `write`; `unresolved_attribution` → fix the quote-pin's source name (never
guess a source).

For a subject that already has a page, **append** by re-`write`-ing it (read the current
body forward, add this source's new claims, `source=<root slug>`) — this is how a concept
accretes across sources over time.

## Phase 4 — Weave links (a second pass, never skipped)

Every subject page now exists — this pass turns isolated pages into a graph. Work the
checklist, one `write()` per page that needs it:

1. **Rewrite the root**: its bibliographic intro plus one linked sentence per
   minted/written subject ("This post analyzes [[amazon-dynamo]] and
   [[amazon-dynamodb]]").
2. **Repair echoed gaps**: every page whose Phase 2/3 echoes listed
   `downgraded_links` or `unlinked_mentions` naming a page that NOW exists gets one
   `write()` adding the real `[[links]]` — this is how sibling subjects that didn't
   exist yet at mint time get their cross-links.
3. **Categorize — file under existing, coin last**: each concept page states its
   category as a linked sentence ("dbosify replaces a [[workflow-engine]]"); exhaust
   `find()`'s and the mint-time `near_matches`' candidates — lexical AND semantic
   (`"via":"semantic"`) — before coining; only once every candidate is genuinely a
   different thing do you mint the category NOW with `source=<the concept page>` —
   full rule in CONVENTIONS's Titles section, including the near-synonym-wins and
   merge-NOW duties.
4. **Weave into the corpus**: for each candidate collected from `related_pages`
   (Phases 2 and 3), judge it — *can you name the specific shared concept in one
   sentence without asserting anything no source said? If the only sentence
   available is generic ("both are technologies") — skip.*
   - **Same concept as an existing page** → `merge` (the semantic index caught a
     duplicate before `/wiki-lint` had to).
   - **Genuinely related** → write ONE sentence containing the `[[link]]` on
     YOUR OWN ingest's page — **never `write()` the far-side corpus page**;
     `housekeep()`'s existing reciprocity mirrors your link into the far side's
     `## See also` for you. Writing the far side yourself risks a concurrent-write
     collision with whatever else is touching it right now (a parallel batch
     worker, a lint subagent). Use one of CONVENTIONS's Cross-corpus link
     sentences grades — quote-pinned relation if the sources actually support
     one, the exact neutral-connective form otherwise.
   - **Spurious** → skip silently. This is safe, not a gap: the pair resurfaces
     durably in `/wiki-lint`'s `unlinked_neighbors` queue for a second look at
     whole-graph scale.
   If `related_pages` was absent anywhere in this ingest (semantic index not
   live), skip this item entirely and say so in the Phase 5 report.

Where this source disagrees with an existing claim, add a
`> [!WARNING] Contradiction with [[other]]: ...` line on **both** pages via `write` —
never overwrite.

## Phase 5 — Closeout: scoped housekeep

```
mcp__wiki__housekeep(scope=<root slug>)
```
Read `clean`. If `false`, work every `judgment_queue` item directly — a scoped call already
restricts it to this ingest's subgraph, so there is nothing to filter yourself; each item's
`hint` names the tool and the fix. The gate also fails on a `linkless_page` (a derived page
with zero outbound **conceptual** links — provenance and quote-pin `([[…]])` citations no
longer count, so this means Phase 4 wasn't finished), a `duplicated_quote` pair (the
same quote pinned on two pages — keep it on one, cross-link the other), and an
unacknowledged near-dupe (merge, or cross-link stating the distinction). A scoped call may
also list in-scope `unlinked_neighbors` — work them as Phase 4 item 4 above, or if you
already judged and rejected a pair there, note it in the closeout report as
judged-unrelated; either way an `unlinked_neighbors` item does NOT fail this gate (see
CONVENTIONS — a judgment call is never worth hard-failing an ingest over). Then rerun
`housekeep(scope=...)`. Five vault-wide-only
categories (`duplicate_root`, `archive_state`, `unrooted_archive_file`,
`non_canonical_filename`, `slug_collision`) never appear as queue items here — only as a
`stats` count — that drift belongs to `/wiki-lint`. If a problem survives 3 rounds, STOP and
report it unfixed.

**Report**: archive path; root slug; pages minted vs written; categories assigned; corpus
links woven (and any candidates judged unrelated or skipped for lack of a live semantic
index); contradictions; final `clean` status; high-value references worth ingesting next. Then
repeat from Phase 0 for the next inbox file.
