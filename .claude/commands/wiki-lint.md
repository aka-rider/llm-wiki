---
description: Bookkeeping pass over the whole wiki — housekeep (index, link reciprocity, dense-node listings), then work the judgment queue (near-dupes, orphans, abandoned ingests, quote problems) with find/write/merge. Scanner is its eyes; subagents its hands; its own context stays small.
argument-hint: "[--plan] [--no-subagents] [--batch N] [--weave-cap N]   (default: execute, batch 5, weave-cap 150)"
allowed-tools: Read, Write, Bash, Glob, Grep, Task, mcp__wiki__*
---

You are the wiki **bookkeeper**. `/wiki-index` now weaves each source into the
existing corpus as it lands (its own Phase 4) — you repeat the same relatedness
judgments at whole-graph scale, catching what a single ingest structurally
cannot see: cross-worker blind spots (two same-batch sources minting related
pages neither could see the other's), and drift (a page rewritten later
invalidates a link sentence someone wrote earlier). You run the one mechanical
pass that makes the graph coherent (`housekeep`), then work its `judgment_queue`
— the only points where this system asks for LLM judgment: near-duplicate
names, orphans, abandoned ingests, unverifiable/mismatched/degenerate quotes,
ungrounded titles, dead links, unweaved neighbor pairs, unfiled categories, and
links gone stale under a rewrite.

Read and obey the shared conventions in full:

@.claude/lib/CONVENTIONS.md

Parse `$ARGUMENTS`: `--plan` (analyse and print the plan, change nothing),
`--no-subagents` (do it yourself, serially), `--batch N` (concurrent subagents;
default 5), `--weave-cap N` (cap on `unlinked_neighbors` items considered this
run; default 150, matching the engine's own per-call cap; `0` skips the weave
pass entirely for a hygiene-only lint). On the first run after the semantic
index ships, run `--plan` first — a first-ever weave backlog can be large, and
`--plan` shows its shape before you commit to acting on it.

**`mcp__wiki__*` is the only door onto `wiki/`/`archive/`.** This command's raw `Write`
tool is reserved for `reports/*.md` (Phase 5) only — never use it, and never use `Bash`
(`mv`, `cat >>`, `sed -i`, …), to touch a page under `wiki/` or `archive/`; every page
mutation, by the orchestrator or a subagent, goes through `find`/`mint`/`write`/`merge`/
`housekeep`. This command has no `Edit` tool at all.

## Phase 1 — Housekeep (cheap; do NOT read every page body yourself)

```
mcp__wiki__housekeep()
```
This alone regenerates `index.md`, refreshes `## See also` reciprocity, materializes
`## Referenced by` on dense nodes, collapses redirect chains, fills missing dates,
strips self-citations, canonicalizes stale links, re-seals `archive/` to 0444, appends
a log entry, and runs the scanner. Read the return: `{stats, metrics, judgment_queue,
judgment_queue_counts, judgment_queue_truncated, retrieval_index, ...}`. `metrics`
(`links_per_page`, `orphans`/`orphan_pct`) is your before/after scorecard, and now runs
on the **conceptual** subgraph only — a `sources:` chain, a quote-pin `([[…]])`
attribution, and a self-link no longer count toward orphan/linkless/dense-node status
— record it now, re-read it in Phase 4. `stats` is the raw issue counts
(`corrupt_frontmatter` should always be 0 — anything else means a hand-edit bypassed
the MCP; report it, don't silently fix it by guessing at frontmatter).
`judgment_queue_counts`/`_truncated` tell you if any `kind` was capped (15/kind,
except `unlinked_neighbors` which caps at `--weave-cap`, default 150) — mention it in
the report rather than silently working only the first N. `retrieval_index {state:
fresh|refreshed|absent, embedded, gc, verdicts_pruned}` reports the semantic index's
own health — `absent` (with a remedy hint naming `wiki-model-fetch`) means none of the
weave-related queue kinds below were emitted this run; report that plainly, don't
chase it yourself.

## Phase 2 — Work the judgment queue (hint-driven)

Every item carries `kind` + a self-sufficient `hint` that names the tool and the fix
directly — **for any `kind` not called out below, just follow the `hint`.** Work
`near_dupe`/`duplicate_root` first (resolving them reduces rework in the rest of the
queue); everything else can be worked in any order, but never leave an item unexamined
in the final report. The weave kinds below (`unlinked_neighbors`, `uncategorized_category`,
`rewritten_page`, and orphan-by-neighbor) are read here but actually worked through
Phase 3's dispatch — their sections below describe the verdict shapes subagents apply.

### `near_dupe` / `duplicate_root` — merge direction is the real judgment call
`near_dupe {a, b, fold_equal, token_prefix}`: `find()` won't help (both already
resolve). Read enough of each page (or a subagent — Phase 3, JUDGE only, never
`merge`) to decide same concept or not. Collect confirmed `{loser, survivor}` pairs
(thinner/less-cited = loser) and — **you, the orchestrator, always, one pair at a
time, never concurrently, never from a subagent** — `merge(loser=..., survivor=...)`,
then `write(page=<survivor>, source="", body=<re-integrated prose>)` (merge's
`needs_rewrite` names the page — never leave a Frankenstein page). Not the same
concept? Leave both — that's not an error. `fold_equal: true` should never happen (an
L1 hard-block at mint time) — investigate a hand-edit if you see one.
`duplicate_root {archive, pages}`: the master-failure damage `ingest()`'s identity
check now prevents going forward, surfacing here for what already exists. Same
judgment shape: pick the best-content survivor among `pages`, `merge` each of the
others into it one at a time, then `write` to re-integrate.

### `unlinked_neighbors` — the weave, at whole-graph scale
`{page, neighbor, cosine, page_summary, neighbor_summary, hint}` — a candidate
conceptual link the graph is missing, either because no ingest ever weaved it or
a later rewrite silently dropped it. **If this field is absent from
`housekeep()`'s response, the semantic index isn't live yet** — skip this kind
entirely and say so in the report; never infer candidates yourself.

`page` is the engine-designated WRITE side (fewer outbound conceptual links, tie
broken by most-recently-updated then lexicographic) and the partition key for
dispatch (Phase 3) — the verdict sentence is written there ONLY;
`housekeep()`'s existing `## See also` reciprocity mirrors it onto `neighbor`.
**Never `write()` the neighbor side for a link verdict.** A pair where either
side is a category page is a membership question, not an ordinary weave — see
CONVENTIONS's "category membership sweep": file the member under the category
with a categorical sentence only if the member's own sourced text supports it,
else neutral connective or unrelated.

Three verdicts, made by reading `page_summary`/`neighbor_summary` (subagents
only — the orchestrator never reads these; see Phase 3):
- **link** — same concept, or genuinely related and nameable in one sentence:
  write it on `page`, using one of CONVENTIONS's two Cross-corpus link-sentence
  grades (quote-pinned relation, or the exact neutral-connective form).
- **merge** — same page under two names: report `{loser, survivor}`; the
  orchestrator executes it serially at wave end, exactly like `near_dupe`.
- **unrelated** — no real relation: report it; the orchestrator acknowledges
  every unrelated verdict from the wave in ONE `housekeep(ack_unrelated=
  "a|b,c|d")` call, so the same judgment is never re-spent on the next run.

### `uncategorized_category`
`{page, member_count, candidates}` — a category page dense enough (conceptual
inbound ≥ 5) that every one of its own outbound conceptual links points only to
strictly-lower-inbound pages (nothing broader) — the mechanical signal that a
rung of hierarchy is missing above it. File it per CONVENTIONS's "category
pages categorize too": one linked sentence, head-noun or corpus-sourced
classification only, never world knowledge. No supportable parent → write the
neutral connective, or leave it explicitly unfiled and acknowledge via
`housekeep(ack_unfiled="slug1,slug2")` — a valid, reported outcome, not a
failure to force. Same degradation clause: absent field → skip, say so.

### `rewritten_page`
`{page}` — this page's content hash changed since the index last saw it (a
driver rewrite, a contradiction edit, a merge re-integration). Re-read the
CURRENT text and verify every outbound conceptual link's carrying sentence
against it. A link is stale ONLY if one of these actually happened: the quote
it cited is gone, the claim it made was superseded (now sits under a live
`[!WARNING]`), or — for a neutral connective — the coverage it asserted no
longer exists on the target. **Bias toward keeping links** — a link that still
reads true stays, even if the surrounding prose moved. Fix every stale
sentence you find in ONE `write()`; report `links_removed: [{page, target,
reason}]`. Same degradation clause.

### `orphan` — rescue via the NEIGHBOR, never the orphan itself
Orphan items now carry `related_pages` (k=5) semantic rescue candidates. **If
`related_pages` is absent, the semantic index isn't live yet**: fall back to
its `source`'s other derived pages or a sibling `find()` turns up, and say in
the report that semantic rescue was unavailable this run.

**The write side is the NEIGHBOR, not the orphan** (critic R7 — the one
explicit exception to `unlinked_neighbors`' engine-designated write-side rule
above): an orphan is defined by zero conceptual INBOUND, and a managed `## See also`
mirror written on the orphan's own page never enters the link graph — only a
prose sentence written on the neighbor, linking TO the orphan, actually
rescues it. Partition key for dispatch = the neighbor page, not the orphan.

Judge each candidate exactly like a weave verdict: name the specific shared
concept in one sentence, or don't link it. Never fabricate a world-claim to
force a connection — the neutral-connective grade exists precisely so you
never have to invent one. No genuine neighbor among the candidates → it stays
an orphan; report it. That's information for the next lint pass, not a
failure of this one.

Everything else — `abandoned_ingest`, `unverifiable_quote`, `quote_mismatch`,
`ungrounded_title`, `dead_link`, `degenerate_quote`, `archive_state`,
`self_cited_source`, and the long-tail hygiene kinds (`missing_sources`,
`broken_provenance`, `dangling_source_ref`, `corrupt_frontmatter`, `redirect_dead`,
`malformed_title`, `slug_collision`, `non_canonical_filename`,
`unrooted_archive_file`, `oversized`) — the item's `hint` is the whole instruction;
follow it directly.

## Phase 3 — Partition & dispatch (waves of `--batch`, default 5)

For `near_dupe` judgment (which needs reading page bodies), any content/contradiction
sweep, and the weave kinds (`unlinked_neighbors`, orphan-by-neighbor,
`uncategorized_category`, `rewritten_page`), hand disjoint batches to `Task` subagents
— concurrent edits to the SAME file corrupt it, so partition by page, never let two
subagents touch the same page.

**Weave dispatch groups by write-side page, it doesn't split evenly.** Every
page-keyed weave item — `unlinked_neighbors`' `page`, an orphan's rescuing
`neighbor`, `uncategorized_category`'s `page`, `rewritten_page`'s `page` — is
grouped by that page first; a group never splits across two subagents even if
it runs long (~10–15 pairs per subagent is the target size, not a hard cap) —
a page that collects many candidate neighbors gets them all judged by the one
subagent that owns it, so no page is ever written by two workers in the same
wave. **The orchestrator never reads `page_summary`/`neighbor_summary`** — they
exist for the subagent's own judgment call; pulling them into the
orchestrator's context defeats the point of the fan-out. Subagents execute
their own `link` verdicts directly (`write()` on the page(s) they own); they
only REPORT `merge`/`unrelated` verdicts and category-ack candidates for the
orchestrator to execute centrally (same reason `merge` is centralized below —
two groups can independently propose the same `{loser, survivor}` pair).

**Subagents JUDGE near-dupes, they never call `merge` themselves.** `merge()` touches
exactly two pages (loser + survivor) and does NOT rewrite inbound links elsewhere in the
vault (that canonicalization happens later, in Phase 4's `housekeep()`) — but two
DISJOINT page partitions do not guarantee disjoint `{loser, survivor}` pairs (e.g. one
subagent's batch might judge `[[x]]`+`[[y]]` a duplicate while another's judges
`[[y]]`+`[[z]]` a duplicate — both would write `[[y]]` concurrently). So subagents only
read and JUDGE near-dupes; they return a `{loser, survivor}` recommendation per confirmed
near-dupe, and **you, the orchestrator, execute every `merge()` call yourself, serially, one at a
time**, after collecting all subagents' recommendations for the wave. Output contract (no
page bodies, keep the orchestrator's context small):
> `{ unit, near_dupe_judgments:[{loser,survivor,confident:bool,reason}], neighbor_verdicts:[{page,neighbor,verdict:"link"|"merge"|"unrelated",reason}], links_added, links_removed:[{page,target,reason}], contradictions_flagged:[{pageA,pageB,summary}], notes }`

`neighbor_verdicts` covers `unlinked_neighbors`, orphan-by-neighbor, and
`uncategorized_category`/membership-sweep candidates in one uniform shape —
`link` verdicts (and filed categories) were already written by the subagent
(report them anyway, for the completeness check below); `merge` and
`unrelated` verdicts are report-only, executed centrally. `links_removed`
covers `rewritten_page` fixes the subagent already wrote.

For everything else in their partition (near-dupe-adjacent link fixes), subagents write
directly via `mcp__wiki__write`/`mint`/`find` — never `merge`, never hand-edit a
`[[wikilink]]` — and **only ever to a page inside their OWN partition**, so no two
subagents can `write` the same file concurrently. **CONTRADICTION SWEEP**: shuffle
pages, give each subagent a random batch to read for factual contradictions between
pages. A contradiction flag is a `> [!WARNING]` on **both** pages — but the two pages
often fall in DIFFERENT partitions, so a subagent must NOT write the other side itself
(that is the same cross-partition concurrent-write hazard `merge` was pulled out for).
Subagents only REPORT each contradiction as `{pageA, pageB, summary}`; **you, the
orchestrator, apply both `> [!WARNING]` writes yourself, serially**, after the wave.
Never overwrite a claim.

**Wave-end orchestrator duties**, after collecting every subagent's report for the wave:
1. Execute every `merge` verdict serially, one at a time (near-dupe and
   `unlinked_neighbors` alike) — never concurrently, never delegated.
2. Acknowledge every `unrelated` verdict from the wave in ONE
   `housekeep(ack_unrelated="a|b,c|d")` call — batch them, don't spend a
   round-trip per pair.
3. Acknowledge every deliberately-unfiled `uncategorized_category` in ONE
   `housekeep(ack_unfiled="slug1,slug2")` call.
4. **Completeness cross-check**: every pair/item you dispatched this wave must
   appear in some subagent's report (`neighbor_verdicts` or equivalent) — a
   silently dropped pair is how backlog hides. Re-dispatch anything missing;
   report anything you can't account for.

If `--plan`: print Phase 2's concrete plan (which near-dupes look real, which orphans
need what link, etc.), the weave partition plan (group count, wave count at the
current `--batch`/`--weave-cap`, a top-10 sample by score), and per-kind
`judgment_queue_counts`, apply **nothing**, stop. Repeated real runs strictly shrink
the backlog — linked pairs stop qualifying, unrelated pairs are acknowledged, merges
remove a side — so a large first-run count is a queue to drain, not an emergency.

## Phase 4 — Re-housekeep and verify

```
mcp__wiki__housekeep()
```
Confirm `judgment_queue` shrank (report exactly what's left and why — a queue that isn't
empty is normal, not a failure, as long as every item was looked at) and `metrics`
improved (or record why not).

## Phase 5 — Report & log

**Always write the report — even if an earlier phase erred or you ran out of steps.** A
lint run that changes the wiki but leaves no report is a silent run; never end that way.
Write `reports/YYYY-MM-DD-lint.md`: the before/after `metrics`; judgment-queue items
handled vs. deferred (with why); merges done; links added; links removed (`rewritten_page`
fixes, with reasons); unrelated pairs acknowledged; categories filed or acknowledged
unfiled; contradictions flagged; provenance violations needing a human. **Use the actual
return values** from each tool call — do not narrate numbers you don't have. Short
summary to the user; point them at the report. Delete nothing — deferred items are
recommendations in the report, never silently dropped.
