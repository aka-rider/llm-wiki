"""wiki_mcp.retrieval — the retrieval package (M2 of the clustering plan):
embeddings, the two-DB sidecar store, and BM25+dense+RRF search, all
importable standalone with no `wiki_mcp.server`/MCP dependency.

Nothing in here is wired into the MCP tool surface yet — that's a later
milestone. Every symbol below is exercised directly by
`tests/test_retrieval.py` against `StubBackend`, never the real ONNX model,
so the whole suite runs with no network access and no 300MB download.
"""

from .backend import (
    DEFAULT_MAX_TOKENS,
    DEFAULT_TARGET_CHUNKS,
    EMBED_DIM,
    DOCUMENT_PROMPT,
    QUERY_PROMPT,
    MODEL_FETCH_REMEDY,
    EmbeddingBackend,
    GemmaOnnxBackend,
    ModelMissingError,
    StubBackend,
    backend_from_env,
    chunk_text,
    embedding_available,
    model_files_present,
    read_model_pin,
)
from .search import (
    NEIGHBOR_CAP,
    SIM_CANDIDATE_FLOOR,
    SIM_NEIGHBOR_FLOOR,
    neighbor_pairs,
    related_for_page,
    related_for_text,
    rrf,
    semantic_candidates,
)
from .store import (
    RetrievalStore,
    bm25_rank,
    clear_pending_rejudge,
    content_hash,
    embed_pending,
    get_embeddings,
    log_ingest_event,
    lookup_dedup,
    lookup_extraction,
    mark_rejudge,
    peek_pending_rejudge,
    pending_embeddings,
    prune_stale_unfiled_acks,
    prune_stale_verdicts,
    record_dedup,
    record_extraction,
    record_unfiled_ack,
    record_verdict,
    remove_embeddings,
    remove_slug,
    upsert_page,
    valid_unfiled_acks,
    valid_verdicts,
    validate,
)

__all__ = [
    # backend.py
    "DEFAULT_MAX_TOKENS", "DEFAULT_TARGET_CHUNKS", "EMBED_DIM",
    "DOCUMENT_PROMPT", "QUERY_PROMPT", "MODEL_FETCH_REMEDY",
    "EmbeddingBackend", "GemmaOnnxBackend", "ModelMissingError", "StubBackend",
    "backend_from_env", "chunk_text", "embedding_available",
    "model_files_present", "read_model_pin",
    # search.py
    "NEIGHBOR_CAP", "SIM_CANDIDATE_FLOOR", "SIM_NEIGHBOR_FLOOR",
    "neighbor_pairs", "related_for_page", "related_for_text", "rrf",
    "semantic_candidates",
    # store.py
    "RetrievalStore", "bm25_rank", "clear_pending_rejudge", "content_hash",
    "embed_pending", "get_embeddings", "log_ingest_event", "lookup_dedup",
    "lookup_extraction", "mark_rejudge", "peek_pending_rejudge",
    "pending_embeddings", "prune_stale_unfiled_acks", "prune_stale_verdicts",
    "record_dedup", "record_extraction", "record_unfiled_ack", "record_verdict",
    "remove_embeddings", "remove_slug", "upsert_page", "valid_unfiled_acks",
    "valid_verdicts", "validate",
]
