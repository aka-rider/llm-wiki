"""wiki_mcp/retrieval/search.py — RRF fusion, dense+lexical page relatedness,
and the all-pairs weave-candidate scan (`neighbor_pairs`).

Nothing here is wired into `wiki_mcp.server`'s tool surface yet (M3+): every
function takes plain data (a store, a backend, a `pages_meta` dict the
caller already built) so it's fully testable against `StubBackend` and a
hand-built tiny graph, with no dependency on `wiki_graph.Page` or the MCP
server at all.

`pages_meta` convention used throughout this module: `{slug: {"title":
str, "content_hash": str, "summary": str (optional)}}` — the caller's own
fresh, post-read-repair view of the pages under consideration. This module
never re-embeds or re-hashes anything; it only ranks vectors the store
already has (`embed_pending` is the only embed-on-write path).
"""

import re

import numpy as np

from .store import bm25_rank, get_embeddings, get_page_texts, valid_verdicts

# Calibrated against the real vault via `wiki-model-fetch --stats`
# (2026-07-20, EmbeddingGemma-300M quantized, 540 pages): all-pairs cosine
# noise median 0.21; the known genuinely-related-but-thin pairs this system
# exists to connect (duckdb↔clickhouse 0.366, we-are-ukraine↔
# winteriscoming-ukraine 0.366, duckdb↔columnar-database 0.415,
# troll-factory↔disinformation-bots 0.522) sit in the 0.36–0.52 band — a
# 0.60 floor silently excluded every one of them. The floor is therefore
# deliberately permissive (just above 1.5× noise median): PRECISION is
# enforced by NEIGHBOR_CAP + cosine-descending emission (each lint run
# works only the current top of the backlog) and by durable "unrelated"
# verdicts (a bad pair costs one judgment, once) — not by the floor.
SIM_CANDIDATE_FLOOR = 0.55  # near_matches / semantic-candidate threshold
# (query→doc scale, different from doc→doc below — recalibrate separately
# if categories stop surfacing)
SIM_NEIGHBOR_FLOOR = 0.35  # unlinked_neighbors doc→doc threshold (see above)
NEIGHBOR_CAP = 150  # unlinked_neighbors gets its OWN cap, wider than the
# usual 15-item judgment-queue cap, because draining the weave backlog at
# scale is this milestone's whole point (see plan's interface contract)
NEIGHBOR_LEXICAL_TOPK = 30  # `neighbor_pairs`' per-page BM25 self-query is
# truncated to its own top 30 hits — wide enough to catch a thin page's
# genuinely-related sibling (rare shared vocabulary ranks it near the top
# of a small vault's BM25 results) without turning every page into an
# honorary neighbor of every other page it shares a stopword-adjacent term
# with


# ===========================================================================
# rrf — Reciprocal Rank Fusion
# ===========================================================================

def rrf(rankings: list, weights: list = None, k: int = 60) -> list:
    """Reciprocal Rank Fusion: score(slug) = Sum_i w_i / (k + rank_i), rank
    1-based within ranking i, summed only over the rankings that actually
    contain the slug (RRF's whole point — the lists never need a shared
    score scale, unlike blending raw cosine with a raw BM25 score directly).
    `weights` defaults to 1.0 per ranking. Returns `[(slug, score), ...]`
    sorted score-descending; ties keep first-appearance order (stable sort
    over Python dict insertion order), so fusion is deterministic given the
    same inputs."""
    if weights is None:
        weights = [1.0] * len(rankings)
    scores = {}
    for ranking, w in zip(rankings, weights):
        for i, slug in enumerate(ranking):
            scores[slug] = scores.get(slug, 0.0) + w / (k + i + 1)
    return sorted(scores.items(), key=lambda kv: -kv[1])


# ===========================================================================
# term hygiene for BM25 querying (search.py's job — store.bm25_rank takes
# already-cleaned terms)
# ===========================================================================

def _query_terms(text: str, cap: int = 64) -> list:
    """Unique, lowercased, alphabetic-run tokens of length >= 3 (drops
    short noise and punctuation/number runs that would otherwise dominate
    an OR-joined FTS5 MATCH), capped at `cap` tokens so a long page body
    never builds an unbounded query. First-occurrence order (stable,
    deterministic)."""
    seen = []
    seen_set = set()
    for tok in re.findall(r"[^\W\d_]+", text.lower()):
        if len(tok) < 3 or tok in seen_set:
            continue
        seen_set.add(tok)
        seen.append(tok)
        if len(seen) >= cap:
            break
    return seen


# ===========================================================================
# related_for_text — ingest()'s related_pages echo, semantic near_matches
# ===========================================================================

def related_for_text(store, backend, pages_meta: dict, text: str, k: int = 8,
                      exclude=()) -> list:
    """Rank every page in `pages_meta` by relevance to free text `text` —
    the engine for `ingest()`'s `related_pages` echo (query = the source's
    own extraction) and semantic `near_matches` (query = a candidate title).

    Dense signal: cosine between the chunked mean-pooled query embedding
    and each page's OWN stored document vector (never re-embeds a page
    here). Lexical signal: BM25 over the same text's cleaned term set.
    RRF-fused. `exclude` (self / already-linked / already-`mentioned_pages`)
    is applied AFTER fusion so excluded slugs never distort other
    candidates' ranks by occupying rank slots."""
    exclude_set = set(exclude)
    hashes = {slug: meta["content_hash"] for slug, meta in pages_meta.items()}
    vecs = get_embeddings(store, hashes)

    dense_ranking = []
    cosine_by_slug = {}
    if vecs:
        qvec = backend.embed_query(text)
        sims = [(slug, float(np.dot(qvec, v))) for slug, v in vecs.items()]
        sims.sort(key=lambda pair: -pair[1])
        dense_ranking = [slug for slug, _ in sims]
        cosine_by_slug = dict(sims)

    terms = _query_terms(text)
    bm25_hits = bm25_rank(store, terms, limit=max(k * 4, 40)) if terms else []
    bm25_ranking = [slug for slug, _score in bm25_hits]
    bm25_rank_by_slug = {slug: i + 1 for i, slug in enumerate(bm25_ranking)}

    fused = rrf([dense_ranking, bm25_ranking])

    results = []
    for slug, score in fused:
        if slug in exclude_set or slug not in pages_meta:
            continue
        meta = pages_meta[slug]
        results.append({
            "slug": slug,
            "title": meta.get("title", slug),
            "summary": meta.get("summary", ""),
            "cosine": cosine_by_slug.get(slug),
            "bm25_rank": bm25_rank_by_slug.get(slug),
            "rrf": score,
        })
        if len(results) >= k:
            break
    return results


# ===========================================================================
# related_for_page — mint()/write()'s related_pages echo, doc-doc only
# ===========================================================================

def related_for_page(store, pages_meta: dict, slug: str, k: int = 5, exclude=()) -> list:
    """Doc-doc relatedness using the page's OWN just-embedded document
    vector as the query — no query embed call, "free from write-through"
    since `embed_pending` already put this page's vector in `embeddings`
    by the time `mint()`/`write()` echoes it. No BM25/no RRF: a page's own
    document vector already IS the whole-document semantic fingerprint
    that query-time fusion exists to approximate for free text in
    `related_for_text`. Returns `[]` if `slug` itself isn't embedded yet
    (nothing to rank against)."""
    exclude_set = set(exclude) | {slug}
    hashes = {s: m["content_hash"] for s, m in pages_meta.items()}
    vecs = get_embeddings(store, hashes)
    if slug not in vecs:
        return []
    qvec = vecs[slug]
    sims = [(s, float(np.dot(qvec, v))) for s, v in vecs.items() if s not in exclude_set]
    sims.sort(key=lambda pair: -pair[1])
    results = []
    for s, cos in sims[:k]:
        meta = pages_meta[s]
        results.append({
            "slug": s,
            "title": meta.get("title", s),
            "summary": meta.get("summary", ""),
            "cosine": cos,
        })
    return results


# ===========================================================================
# semantic_candidates — find()'s miss list / mint()'s near_matches, M3
# ===========================================================================

def semantic_candidates(store, backend, pages_meta: dict, query_text: str, *,
                         exclude=(), floor: float = SIM_CANDIDATE_FLOOR) -> list:
    """Query-vs-every-page-vector candidates for a name that missed lexical
    resolution — `find()`'s miss list and `mint()`'s `near_matches`, both
    ADDITIVE to whatever lexical/fold matching already found (this function
    never reorders or drops an existing candidate; see server.py's
    dedup-by-slug merge, the only place the two lists get combined). Every
    result is tagged `"via": "semantic"` so a driver can tell a candidate
    came from the retrieval index rather than exact/fold/difflib matching.
    Pure single-query dense search — no BM25/no RRF (that's
    `related_for_text`'s job, for `ingest()`'s richer echo); `[]` whenever
    nothing in `pages_meta` is embedded yet (embeddings not live for this
    vault — the degradation clause: omit, never infer)."""
    hashes = {s: m["content_hash"] for s, m in pages_meta.items()}
    vecs = get_embeddings(store, hashes)
    if not vecs:
        return []
    exclude_set = set(exclude)
    qvec = backend.embed_query(query_text)
    sims = [(s, float(np.dot(qvec, v))) for s, v in vecs.items() if s not in exclude_set]
    sims.sort(key=lambda pair: -pair[1])
    out = []
    for s, cos in sims:
        if cos < floor:
            continue
        meta = pages_meta[s]
        out.append({"slug": s, "title": meta.get("title", s), "cosine": cos, "via": "semantic"})
    return out


# ===========================================================================
# neighbor_pairs — housekeep's unlinked_neighbors judgment-queue source
# ===========================================================================

def _within_hops(adj: dict, start: str, hops: int) -> set:
    """BFS out to `hops` undirected steps from `start` in `adj` (adjacency
    must be symmetric — the caller supplies the same undirected conceptual
    graph on both sides of every edge). Used to auto-suppress
    already-close pairs (same-ingest siblings, already-linked pairs, and
    one further hop out) from `neighbor_pairs`'s candidates."""
    visited = {start}
    frontier = {start}
    for _ in range(hops):
        nxt = set()
        for node in frontier:
            for neighbor in adj.get(node, ()):
                if neighbor not in visited:
                    nxt.add(neighbor)
        visited |= nxt
        frontier = nxt
        if not frontier:
            break
    visited.discard(start)
    return visited


def _lexical_neighbor_ranks(store, ordered: list, top_k: int = NEIGHBOR_LEXICAL_TOPK) -> dict:
    """Per-page BM25 self-query: each page's OWN title+body becomes its FTS
    query (same term hygiene as `related_for_text`'s `_query_terms`), and
    the hit list — restricted to OTHER pages in `ordered` (only embedded
    pages can appear in a `neighbor_pairs` candidate) — becomes that page's
    lexical neighbor ranking, truncated to `top_k`. This is `neighbor_pairs`'
    lexical signal: two pages that each rank the other highly by shared rare
    vocabulary (e.g. "columnar", "OLAP") get pulled up the weave queue even
    when dense cosine alone ranks them deep in the noise floor (see
    SIM_NEIGHBOR_FLOOR's calibration comment — duckdb<->clickhouse is
    exactly this case). Returns `{slug: {other_slug: rank}}`, 1-based ranks,
    present only for pages the BM25 hit list actually returned — a page
    with no distinctive terms (empty text, or every token filtered by
    `_query_terms`) simply contributes an empty ranking, never an error."""
    ordered_set = set(ordered)
    texts = get_page_texts(store, ordered)
    ranks = {}
    for slug in ordered:
        title, body = texts.get(slug, ("", ""))
        terms = _query_terms(f"{title}\n{body}")
        rank_map = {}
        if terms:
            # Buffer beyond top_k: the hit list includes the page itself
            # (always its own top match) and may include pages outside
            # `ordered` (not yet embedded) — both are skipped below without
            # consuming a rank slot, so over-fetch to still land top_k
            # ordered-neighbor ranks.
            hits = bm25_rank(store, terms, limit=top_k + 16)
            i = 0
            for other, _score in hits:
                if other == slug or other not in ordered_set:
                    continue
                i += 1
                rank_map[other] = i
                if i >= top_k:
                    break
        ranks[slug] = rank_map
    return ranks


def _sym_bm25_rank(lex_ranks: dict, a: str, b: str):
    """Symmetrized BM25 rank for pair (a, b): the BETTER (lower/closer-to-1)
    of a's rank for b and b's rank for a, since either direction finding the
    other in its own top-K is enough evidence of lexical relatedness.
    `None` (not `inf`) when NEITHER direction found the other — `rrf`
    already treats absence from a ranking as "no contribution", the correct
    behavior here (see `neighbor_pairs`' docstring: a dense-only pair, e.g.
    across languages BM25 can't bridge, must still be emittable)."""
    ra = lex_ranks.get(a, {}).get(b)
    rb = lex_ranks.get(b, {}).get(a)
    candidates = [r for r in (ra, rb) if r is not None]
    return min(candidates) if candidates else None


def neighbor_pairs(store, pages_meta: dict, conceptual_adj: dict, *,
                    sim_floor: float = SIM_NEIGHBOR_FLOOR, hop_exclude: int = 2,
                    cap: int = NEIGHBOR_CAP) -> list:
    """All-pairs candidate weave links: numpy brute-force cosine over every
    embedded page pair in `pages_meta` (this vault's scale — hundreds of
    pages, not millions — makes O(n^2) genuinely cheap; an ANN index would
    be premature here). A pair survives iff:

      - cosine >= `sim_floor`;
      - MORE than `hop_exclude` undirected hops apart in `conceptual_adj`
        (hop_exclude=2 auto-suppresses same-ingest siblings AND
        already-linked pairs — a linked pair is 1 hop, so excluding
        everything within 2 also catches "shares a link away" pairs one
        step further out);
      - carries no valid verdict yet (`store.valid_verdicts` — already
        judged, don't re-spend judgment on it).

    Surviving pairs are then ordered by HYBRID (dense + BM25) fusion, not
    raw cosine: cosine alone buries genuinely-related-but-thin pairs deep in
    the backlog even when they clear `sim_floor` (measured on the real
    vault: duckdb<->clickhouse and we-are-ukraine<->winteriscoming-ukraine
    both clear 0.35 but rank ~8000th of ~9200 by cosine alone — this queue
    is capped and drained top-down, so "clears the floor" isn't enough,
    RANK is what matters). RRF-fuses two rankings over the surviving set:
    the dense-cosine rank (`sims` above, descending) and the symmetrized
    BM25 self-query rank (`_lexical_neighbor_ranks`/`_sym_bm25_rank`) — a
    pair absent from every BM25 hit list (no shared distinctive vocabulary,
    e.g. a cross-language pair) still gets ranked on its dense contribution
    alone, never dropped for lacking a lexical signal. Each result keeps
    `cosine` (existing driver prompts read it) and adds the fused `score`;
    ordered by `score` descending, capped at `cap` (this queue kind's OWN
    cap, wider than the usual 15-item judgment-queue cap — draining the
    weave backlog at scale is the point)."""
    hashes = {s: m["content_hash"] for s, m in pages_meta.items()}
    vecs = get_embeddings(store, hashes)
    ordered = [s for s in pages_meta if s in vecs]
    if len(ordered) < 2:
        return []

    matrix = np.stack([vecs[s] for s in ordered])
    sims = matrix @ matrix.T  # rows are L2-normalized -> dot product IS cosine

    valid = valid_verdicts(store, hashes)
    close = {s: _within_hops(conceptual_adj, s, hop_exclude) for s in ordered}

    candidates = []  # [(lo, hi, cosine), ...], lo/hi = pages_meta iteration order
    n = len(ordered)
    for i in range(n):
        for j in range(i + 1, n):
            cos = float(sims[i, j])
            if cos < sim_floor:
                continue
            a, b = ordered[i], ordered[j]
            if b in close[a]:
                continue
            lo, hi = (a, b) if a <= b else (b, a)
            if (lo, hi) in valid:
                continue
            candidates.append((a, b, cos))

    if not candidates:
        return []

    # Dense-cosine rank over the surviving set.
    candidates.sort(key=lambda c: -c[2])
    dense_ranking = [(a, b) for a, b, _ in candidates]
    cosine_by_pair = {(a, b): cos for a, b, cos in candidates}

    # Lexical (BM25) rank over the same surviving set, symmetrized per pair.
    lex_ranks = _lexical_neighbor_ranks(store, ordered)
    bm25_scored = []
    for a, b in dense_ranking:
        r = _sym_bm25_rank(lex_ranks, a, b)
        if r is not None:
            bm25_scored.append(((a, b), r))
    bm25_scored.sort(key=lambda pair: pair[1])
    bm25_ranking = [pair for pair, _ in bm25_scored]

    fused = rrf([dense_ranking, bm25_ranking])  # score-descending, stable ties

    results = []
    for (a, b), score in fused[:cap]:
        results.append({"a": a, "b": b, "cosine": cosine_by_pair[(a, b)], "score": score})
    return results
