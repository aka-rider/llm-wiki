# Wiki conventions (shared)

> This file is the single source of truth for how the wiki is structured. Both
> `/wiki-index` and `/wiki-lint` load it. Edit it here, not in the commands. Every rule
> below is stated exactly once — the commands reference it, never restate it.

## The ontology: PAGE and LINK, nothing else

The terminal state is cross-linked pages. There is no tag/author/broader/see-also
entity, no controlled vocabulary file, no MOC/hub taxonomy. A tag is a linked sentence
("DuckDB is an [[analytical-database]]"). An author (or commenter) is a linked
sentence only once they have their own page — see the anti-hallucination doctrine
below for when that's earned; until then, plain text. A category is minted at first
use, as the target of a linked sentence — see Titles below. A hub is simply a page with
enough inbound links — code notices and materializes a listing; nothing is ever
pre-declared a hub. **The user provides content; the LLM only categorizes, places,
links, and deduplicates; Python does everything mechanical** (slugs, dates, dedup,
provenance, section rendering — never hand-write a page, slug, frontmatter, date, or a
managed section).

## Three layers (Karpathy's pattern)

```
_inbox/                 # unprocessed raw drops, and nothing else — kept small
archive/                # immutable originals — never modified after ingest
  .sha256/<hash>         # code-managed dedup registry (symlink -> archived file)
  .extracted/<file>.md   # code-managed extraction/grounding baseline
wiki/<slug>.md          # every page — root (archive-backed) and derived, flat files
index.md                # vault root, DERIVED — regenerated wholesale by housekeep()
log.md                  # vault root, append-only, grep-parseable operation log
reports/                # lint output — OUTSIDE the knowledge graph
```

1. **`_inbox/`** — raw drops. A file lives here only until `ingest()` moves it,
   byte-for-byte, into `archive/`.
2. **`archive/`** — immutable originals. **Immutable means the source BYTES**; the
   `.sha256/`/`.extracted/` sidecars are code-managed, written/read only by
   `ingest()`/the scanner, never by hand.
3. **`wiki/`** — the LLM-written, interlinked markdown. Every page is a flat file
   directly under `wiki/`; no subdirectories, no folder-index pages. The derived
   `index.md`/`log.md` meta files live at the VAULT root, outside `wiki/`, so the
   slugs "index"/"log" stay free for real concept pages.

## Every page has a source, and it terminates in `archive/`

No "source page vs. derived page" split in frontmatter — every page has `sources:`,
a list of a **root page** slug (`ingest()` set this, once) and/or ordinary page
slug(s) (what you minted/wrote this one from). A page can never cite itself —
`write`/`mint`/`merge`/`housekeep` all drop a self-citation mechanically.

The one provenance invariant enforced everywhere: **every page's source chain
terminates in an `archive/` file** (`housekeep()`'s `broken_provenance` check) — a
claim tracing back only to other claims, never an archived original, is exactly the
fabrication risk this system exists to make structurally rare.

## Page format

```markdown
---
title: DuckDB
created: 2026-07-09
updated: 2026-07-09
sources: [duckdb-paper]
---
In-process analytical database from CWI.

DuckDB is an in-process [[analytical-database]]: > "DuckDB is an in-process
analytical data management system" ([[duckdb-paper]]).
…more quote-pinned claims, links inline in prose…

## Sources
- [[duckdb-paper]]

## See also
- [[sqlite]]
```

`## Sources`/`## See also`/`## Referenced by` are **rendered mechanically — never by
hand.** Pass prose only; the tool derives `## Sources` from `sources:` and `## See
also` from whatever your prose links to that isn't already a declared source. A
redirect page (a merge loser, or a registered alias) is exactly one line:
`See [[survivor]].` — code-written, code-recognized.

## Titles: link-don't-mint, don't invent, don't multiply

**Link freely — the tool downgrades what doesn't resolve.** An unresolved ordinary
prose `[[link]]` never fails a `mint`/`write`: it is kept as plain text (display
text preserved) and echoed back as `downgraded_links` with candidates — attempting
a link costs nothing, so link every existing page you name (`find()` when unsure)
and repair echoed misses in `/wiki-index` Phase 4 (mint the target, then re-`write`
the page with a real link). The ONE exception: a quote-pin's `([[source]])`
attribution is provenance, not navigation — an unresolved one hard-rejects the
whole call (`unresolved_attribution`); fix the source name, never guess. Either
way a dead link can never reach disk.

**Naming a subject** (the SUBJECT vs. feature-of-subject judgment call) is
`/wiki-index`'s Rule 2 — not restated here.

**`mint` enforces title anti-multiplication for you:**
- normalized-equivalence collision ("Duck DB" ≡ `duckdb`) → hard-reject
  (`l1_exists`/`l1_fold_collision`); `write` the existing page instead.
- root-sourced title absent from the archived source's text → hard-reject
  (`l2_ungrounded_title`, catches fabrication); a derived-sourced (category) title
  that doesn't ground is only a soft echo — categories are coined by design.
  **Categories: file under existing, coin last, link at first use.** Write the
  categorical claim as a linked sentence the first time it's true ("DuckDB is an
  [[analytical-database]]"). If `find(<category>)` misses, exhaust its candidates
  first — BOTH lexical matches and, when an entry carries `"via":"semantic"` (the
  semantic index's contribution — absent tag/field means the semantic index isn't
  live yet: treat candidates as lexical-only and say so in your report, never
  infer a semantic match yourself), the semantic ones too. An existing
  near-synonym category ALWAYS wins over coining a new one, lexical or semantic.
  Only once every candidate has been checked and rejected do you mint: `source=
  <the concept page being classified>` (never the root) and a one-line body that
  `[[links]]` the member. A category page is legitimately thin at birth — it
  accretes members as later ingests link it, and housekeep's dense-node listing
  materializes the hub. Heed the strengthened `near_matches` echo on such a mint:
  if any candidate names the SAME category, `merge` yours into it immediately.
  **At most 1–2 immediate-category links per CONCEPT page** — breadth belongs to
  the category hierarchy (a category linking a broader category), never to the
  leaf page — and only classifications the source itself states or directly
  supports.

  **Category pages categorize too.** A category page `/wiki-lint` queues as
  `uncategorized_category` gets exactly ONE linked filing sentence of its own,
  claiming only (a) its title's own head noun — "analytical database" →
  [[database]] — surviving a homonym sanity-read of the target (a "database"
  page about filing cabinets is not this "database"), or (b) a classification
  its member pages' own sourced sentences already state, collectively. Never
  world knowledge alone — a category page earns its parent link exactly like a
  concept page earns its own: from what the corpus already says, not from what
  you know. No supportable parent → write the neutral connective (below) to a
  related page, or leave it explicitly unfiled — a valid, reported outcome,
  acknowledged via `housekeep(ack_unfiled=<slug>)`, never a failure to chase.

  **Category membership sweep.** An `unlinked_neighbors` pair where either side
  is a category page is a membership question, not an ordinary weave: read the
  candidate member's own sourced sentences and file it under the category with
  a categorical sentence ONLY if the member's own text supports that
  membership; otherwise write the neutral connective (below) or judge the pair
  unrelated — never file a member into a category on world knowledge or bare
  resemblance.
- **qualifier-variant of an existing slug** (`dbosify` vs.
  `dbosify-postgres-considered-harmful`, either minting order) → hard-reject
  (`near_dupe_title`) naming the candidate. Same concept? `write` it. Genuinely
  distinct? re-`mint` with a body that `[[links]]` the candidate — that link IS the
  cross-link two adjacent concepts should have; a page-size split (below) needs it too.

`near_matches` (a softer L3 signal) is always echoed on a successful mint — read it,
`merge` a genuine duplicate later.

## Cross-corpus link sentences — two grades, nothing else

Every sentence that links a page to a genuinely different page elsewhere in the
corpus — not a source, not its own category — is exactly one of two grades. This
governs `/wiki-index` Phase 4's weave step and every `link` verdict on
`/wiki-lint`'s `unlinked_neighbors` queue alike:

1. **Source-supported relation** — an ordinary claim. Quote-pinned like any other
   substantive sentence when it asserts something beyond mere coverage ("DynamoDB's
   partitioning borrows from [[amazon-dynamo]]: > \"…\" ([[amazon-dynamo]])").
2. **Neutral connective** — when no source states a relation but the pages are
   genuinely about a shared concept, write EXACTLY this form: `See also
   [[slug]], which covers <the target's own echoed one-line summary>.` This
   asserts only that the wiki covers a related topic — never a world fact, never
   a comparison, cause, taxonomy, or evaluation. No comparative ("more/less
   than"), causal ("led to", "because"), taxonomic ("a kind of", "predecessor
   of"), or evaluative ("better", "superior") predicate belongs in this
   sentence — if you actually have support for one of those, that's grade 1,
   quote-pinned; otherwise stay in grade 2's plain coverage claim. At most ~3
   neutral connectives per page — past that you're papering over a graph gap,
   not describing the page.

The quote-pin rule's intro exemption extends to grade 2: a neutral connective
never needs a quote-pin (see below) — it makes no claim about the world, only
about what this wiki already contains.

## Quote-pinned claims (the anti-fabrication mechanism)

Every substantive sentence is one short attributed statement pinned to a verbatim
quote: `> "<exact quote>" ([[source-slug]])` — the ONLY accepted claim format, no
"Key Claims:" bullet-list shorthand. **The `([[source-slug]])` attribution is
required on every pin, no exceptions** — a bare `> "quote"` with no attribution is
mechanically verified too (against the page's own declared `sources:`, since no
single source was named), so it will no longer sail through unnoticed, but it is
still malformed: attribute it. Name the source in prose words too ("the FlowState
documentary shows…"), never a bare "the documentary". Checked against the
**named source's own archive root(s)** extraction — never "anywhere in the chain"
(that would let a fabricated attribution pass via a sibling source). `write`/`mint`
HARD-REJECT (`quote_mismatch`, nothing written) a non-verbatim quote — fix it to the
source's exact words, or drop the pin and keep the sentence as plain prose.
`unverifiable_quote` (named source has no archive root at all) stays a soft echo.

Verbatim-verifiable isn't sufficient: a "quote" that's just the page's own title, a
bare timestamp (`54:52`), or too short to carry a claim is **degenerate** — worthless
even verified — flagged separately (`degenerate_quotes`). A claim you cannot quote
substantively is a claim you should not assert. The intro (1–2 sentences) needs no
quote; every claim after it does — except a grade-2 neutral connective (see
Cross-corpus link sentences above), which never needs one.

**A given pinned quote lives on exactly ONE page per ingest.** Two pages pulling
the same quote(s) from the same source is the near-dupe signature the scanner flags
as `duplicated_quotes` — it fails the ingest's scoped `clean` gate. Pin each quote
on the page it best supports; the other page cross-links instead of re-pinning.

**A verbatim quote must be blockquote-shaped**: `> "<exact quote>" ([[source-slug]])`
on its own line — that is the ONLY form the mechanical verifier
(`quote_claim_issues`/`_quote_check`) or the scanner's `duplicated_quotes`/
`degenerate_quotes` checks ever confirm against the source. An inline `"…"` run
embedded mid-sentence is reserved for terminology/scare quotes (a short quoted term,
never a multi-word claim) and is NEVER treated as source material — it carries no
attribution, so nothing verifies it; a long unattributed inline run is exactly the
shape that let a fabricated marketing quote (`linear.md`) sail through undetected,
and now surfaces as the advisory `inline_unattributed_quotes` lint.

## The 6 tools — the MCP owns every mechanical decision

- **`ingest(path, title="", extracted_text="")`** — archive one source, mint its bare
  root page. Identity is resolved by CONTENT (SHA-256 + registry), never `title=` — a
  re-dropped source can never mint a second root; `already_ingested` (echoing
  `derived_pages`) means append claims there instead. Non-text requires
  `extracted_text=`; a 0-byte/whitespace-only source is `empty_source` — either way,
  no page from nothing. Author the body after with `write(<slug>, "", body)`.
  Echoes `mentioned_pages` (existing pages this source's own text names — your link
  and append targets) and `near_matches` (an existing page the root's name
  resembles — check for overlap before minting subjects). Also echoes
  `related_pages` (k=8, `{slug, title, summary, cosine, bm25_rank, rrf}` +
  self-correcting `related_pages_hint`; excludes the root and anything already
  in `mentioned_pages`) — cross-corpus weave candidates for Phase 4. **If
  `related_pages` is absent from the response, the semantic index isn't live
  yet** — skip the weave step for this source and say so in the report; never
  infer candidates yourself. The root page also carries a code-owned FORM
  sentence ("Captured as a [[<form>-source]] source.") that `ingest()` appends
  mechanically from the source's own extension/URL shape — never yours to
  write, restate, remove, or "fix"; `write()`/`housekeep()` re-inject it if a
  rewrite ever drops it.
- **`find(name)`** — the ONE identity resolver: exact / redirect / normalized-
  equivalence match → `found: true`; else ranked `candidates` (qualifier-variant
  matches rank first). On a miss, semantic near-matches (cosine ≥ ~0.55) are
  merged into `candidates`, tagged `"via":"semantic"` — additive, existing
  lexical candidates unaffected. Absent tag/field → semantic index not live;
  treat `candidates` as lexical-only and say so. Call before any `[[link]]` and
  before minting.
- **`mint(title, source, body)`** — create a page; `source` is the root you extracted
  this from, or the concept page a coined category classifies. Hard-gates: L1/L2,
  near-dupe qualifier-variant, unresolved quote-pin attributions
  (`unresolved_attribution`), `quote_mismatch`. Soft echoes: `downgraded_links`
  (unresolved prose links kept as plain text — repair in Phase 4) and
  `unlinked_mentions` (existing pages the prose names without linking). Also
  echoes `related_pages` (k=5, the page's own vector, excluding itself, its
  sources, and anything already linked either direction) — same weave-candidate
  shape and degradation clause as `ingest()`'s; `near_matches` may itself carry
  semantic-only entries tagged `"via":"semantic"` (same floor/degradation as
  `find()`).
- **`write(page, source, body)`** — rewrite a page's prose wholesale (no surgical
  append — read forward, add, pass it all). `source=""` is a pure rewrite; non-empty
  unions into `sources:`. Typo'd `page` → rejected with candidates, never a garbage
  sibling. Same `quote_mismatch`/`unresolved_attribution` hard-gates and
  `downgraded_links`/`unlinked_mentions`/`related_pages`/semantic-`near_matches`
  echoes as `mint`.
- **`merge(loser, survivor)`** — fold a duplicate in; nothing deleted. An existing
  loser's prose moves under an attributed heading in the survivor and the loser
  becomes a redirect; a nonexistent loser just registers one (an alias). Returns
  `needs_rewrite` — one clean follow-up `write` (that's also where quote
  verification applies; `merge` only relocates already-written prose).
- **`housekeep(scope="", ack_unrelated="", ack_unfiled="")`** — regenerates
  `index.md`, reciprocity, dense-node listings, collapses redirect chains, fills
  missing dates, strips self-citations, canonicalizes stale links, re-seals
  `archive/` to 0444, logs, scans. Returns `{stats, metrics, judgment_queue,
  judgment_queue_counts, judgment_queue_truncated, retrieval_index}` — the queue
  covers every scan category NOT already mechanically fixed by this pass; each
  item's `hint` names the tool and the fix. `scope=<root slug>` is the per-ingest
  completion gate (`clean`) — it also fails on a linkless derived page, a
  `duplicated_quotes` pair, or an unacknowledged near-dupe within the subgraph (a
  cross-link on either page acknowledges a genuinely-distinct pair), but never on
  an unjudged `unlinked_neighbors` pair (a judgment call is never worth
  hard-failing an ingest over — that would just invite gaming the gate with
  spurious links).
  **Metrics are conceptual-only**: `orphans`, `linkless`, dense-node thresholds,
  and `links_per_page` all run on the conceptual subgraph — a `sources:` chain,
  a quote-pin `([[…]])` attribution, and a self-link no longer count as inbound
  or outbound for any of these; a page whose only links are provenance is still
  linkless.
  `retrieval_index {state: fresh|refreshed|absent, embedded, gc,
  verdicts_pruned}` reports the semantic index's own health each call —
  `absent` means the weave-related queue kinds below are not emitted this run
  (a remedy hint naming `wiki-model-fetch` accompanies it); report it plainly,
  never chase it yourself.
  **New judgment-queue kinds** (degradation clause as above applies to every
  one — absent, not inferred):
  - `unlinked_neighbors {page, neighbor, cosine, page_summary, neighbor_summary,
    hint}` — a candidate conceptual link the graph is missing (same-ingest
    siblings are auto-suppressed by the engine). `page` is the
    engine-designated WRITE side and the partition key for dispatch — the
    verdict sentence is written there ONLY; `housekeep()`'s existing `## See
    also` reciprocity mirrors it onto `neighbor` — never `write()` the
    neighbor side for a link verdict. A pair with a category page on either
    side is a membership question (above). Three verdicts: link (one sentence,
    one of the two grades above), merge (`{loser, survivor}`, executed like
    any `near_dupe`), unrelated (acknowledged via
    `ack_unrelated="a|b,c|d"`, slugs resolved via `find()`, echoed under
    `corrected`).
  - `uncategorized_category {page, member_count, candidates}` — a category page
    dense enough (conceptual inbound ≥ 5) that every one of its own outbound
    conceptual links points only to strictly-lower-inbound pages — file it per
    "Category pages categorize too" above, or acknowledge it deliberately
    unfiled via `ack_unfiled="slug"`.
  - `rewritten_page {page}` — this page's content hash changed since the index
    last saw it; its outbound conceptual link sentences may now be stale (the
    quote they cited is gone, the claim was superseded under a live
    `[!WARNING]`, or a neutral connective's asserted coverage vanished) — fix
    every stale one in ONE `write()`, biased toward keeping links that still
    read true.
  - `orphan` items now also carry `related_pages` (k=5) semantic rescue
    candidates. **The write side for an orphan verdict is the NEIGHBOR, not the
    orphan**: an orphan is defined by zero conceptual INBOUND, and a sentence
    written on the orphan's own page only produces a managed `## See also`
    mirror that never enters the link graph — only a sentence written on the
    neighbor, linking TO the orphan, actually rescues it.

Every tool: (a) an unambiguous fix (redirect hop, fold match, dropped self-citation)
is auto-corrected and echoed as `corrected: [...]`; (b) genuine ambiguity is rejected
with `candidates`; (c) a parameter is never silently dropped. Every rejection also
carries `next_action: {tool, hint}` — follow it instead of re-deriving the fix from
the bare `reason`.

## Contradictions — flag, never silently overwrite

Flag a disagreement with an existing claim inline on **both** pages, as ordinary
prose (no special frontmatter) — never delete or overwrite the old claim:
```
> [!WARNING] Contradiction with [[other-page]]: <one-line statement of the disagreement>
```

## Page size

- **Target:** 150–1000 words. Atomic — one page is about one thing.
- **Soft cap (~1500 words / ~400 lines):** prefer splitting on the next edit.
- **Hard cap (~2500 words / ~800 lines):** split now — `mint` a hub-ish concept page,
  `write` each aspect as its own flat `wiki/<topic>-<aspect>.md`, linked both
  ways (the aspect page's body must `[[link]]` its parent, or `mint` rejects it as
  `near_dupe_title` — see Titles above).

## `index.md` and `log.md` — written by code, not by hand

Regenerated/appended exclusively by `housekeep()`/`ingest()`; never hand-write
either. `index.md` is a marker-less Markdown-link catalogue (`[slug](wiki/slug.md) —
one-line blurb`); `log.md` is append-only, grep-parseable
(`grep "^## \[" log.md | tail -10`) — both live at the vault root, outside `wiki/`.

## Anti-hallucination doctrine

- **Raw extraction only.** State what sources say, attributed — no facts from
  training or the open web.
- **No world-knowledge definitional intros.** A concept page's intro sentence must
  be derivable from THIS source's pinned material, or hedged — never a textbook
  definition pulled from the model's own knowledge instead of what was actually
  read. Counter-examples (real, caught in audit): "BioWare's 1999 RPG…",
  "statically typed, compiled programming language", "bi-national channel
  (French–German)" — none traced to a pinned quote.
- **Pin key claims to quotes.** A claim you cannot quote is a claim you should not
  assert.
- **Hedge uncertainty in the text**, don't launder it into confident prose.
- **Re-read the source before updating a claim** — don't treat prior wiki pages as
  ground truth; re-open the relevant `archive/` file. (This is about CLAIMS —
  adding a `[[link]]` to an existing page your prose merely names needs no
  re-verification; follow the `mentioned_pages`/`unlinked_mentions` echoes freely.)
- **A person (or forum commenter) the source says nothing about beyond
  authorship/attribution stays plain prose** — "by Jane Doe", "commenter
  *sephirostoy* argued…" — never minted, never `[[linked]]`. Mint a person page only
  when the source makes a quotable claim about them; an invented bio is corruption,
  and so is a page whose entire content is a byline dressed up as an entity.
- **Never invent an extraction.** `extracted_text=` for a non-text source must be a
  direct, personal reading you performed THIS turn (native `Read` for images/PDFs —
  see `/wiki-index` Phase 1). Can't observe it directly → stop and park it; a
  plausible-sounding guess is fabrication every downstream check verifies against.
