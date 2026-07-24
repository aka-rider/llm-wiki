"""wiki_mcp/retrieval/backend.py — the EmbeddingBackend abstraction (D2).

One protocol, two implementations:
  - `GemmaOnnxBackend` — the real thing: EmbeddingGemma-300M via onnxruntime
    + tokenizers, loaded lazily (process-singleton, keyed by vault root) from
    `<vault>/.wiki/models/` — the ONE model path (critic B2), populated only
    by `wiki_mcp.model_cli` (`wiki-model-fetch`), never downloaded from
    inside a tool call.
  - `StubBackend` — a deterministic 64-dim bag-of-hashed-tokens backend, no
    model, no network, ever. Every test in this package (and every future
    conftest fixture) runs against this one via `WIKI_EMBED_BACKEND=stub`.

`backend_from_env()` is the ONE place a caller picks between them.

Critic R1 (folded in): EmbeddingGemma's 2048-token context window does NOT
cover this wiki's own 2500-word/~800-line page hard cap (roughly 3000-3800
tokens in English, more in Ukrainian) — silently truncating the tail would
throw away real content instead of grounding the embedding in the whole
page. So EVERY embed path here — both backends, both `embed_documents` and
`embed_query` — routes through the same `chunk_text()` + mean-pool +
re-normalize sequence. No embed call in this module ever hands the model
(or the stub's bag-of-words) more than `chunk_text`'s per-chunk budget in
one shot.
"""

import os
import zlib
from pathlib import Path
from typing import Protocol, runtime_checkable

import numpy as np

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover — exercised only on Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]


# ===========================================================================
# the model pin — the ONE source of truth, read from THIS package's own
# pyproject.toml `[tool.wiki-mcp]` table (never hand-duplicated in code)
# ===========================================================================

# backend.py -> parents[0]=retrieval, [1]=wiki_mcp (package), [2]=wiki_mcp
# (project dir, contains pyproject.toml) — same "count parents to the
# project root" idiom server.py uses for _LIB.
_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def read_model_pin() -> dict:
    """Parse `[tool.wiki-mcp]` out of this package's pyproject.toml —
    `embedding-model` (HF repo id), `embedding-revision` (pinned 40-hex
    commit sha, never a floating branch), `embedding-files` (exact
    filenames `wiki-model-fetch` downloads and `GemmaOnnxBackend` reads).
    `model_cli.py` and `GemmaOnnxBackend` both call this rather than each
    re-deriving the pin — one script, one path, one pin (critic B2)."""
    with open(_PROJECT_ROOT / "pyproject.toml", "rb") as fh:
        data = tomllib.load(fh)
    section = data["tool"]["wiki-mcp"]
    return {
        "repo": section["embedding-model"],
        "revision": section["embedding-revision"],
        "files": list(section["embedding-files"]),
    }


def _onnx_graph_file(files: list) -> str:
    """Pick the `.onnx` graph file out of the pin's file list (as opposed to
    its `_data` companion, which the ONNX runtime loads implicitly from
    alongside the graph file — never opened directly by name)."""
    for f in files:
        if f.endswith(".onnx"):
            return f
    raise ValueError("[tool.wiki-mcp] embedding-files has no '*.onnx' graph file")


# ===========================================================================
# ModelMissingError — the ONLY hard-fail this package raises, and only when
# an embed is actually requested (D4: "the ONLY remaining failure")
# ===========================================================================

MODEL_FETCH_REMEDY = "./uv run --project .claude/lib/wiki_mcp wiki-model-fetch"


class ModelMissingError(RuntimeError):
    """Raised by `GemmaOnnxBackend` the first time an embed is actually
    requested (never at construction, never at `backend_from_env()` time —
    holding a backend handle costs nothing) and `.wiki/models/` doesn't yet
    have the pinned files. The message always names the ONE remedy command
    so a driving prompt never has to look it up."""

    def __init__(self, model_dir: Path):
        super().__init__(
            f"embedding model not found at {model_dir} — run `{MODEL_FETCH_REMEDY}` "
            f"to download it (~300MB, one-time)."
        )


# ===========================================================================
# EmbeddingBackend protocol
# ===========================================================================

@runtime_checkable
class EmbeddingBackend(Protocol):
    """What `store.py`/`search.py` need from ANY embedding backend. `dim`
    and `model_id` are plain attributes (not properties) so a stub can just
    set them as class-level constants."""

    model_id: str
    dim: int

    def embed_documents(self, texts: list) -> np.ndarray:
        """`texts` -> an (len(texts), dim) f32 array, each row L2-normalized.
        Text is used as-is — no prompt template applied here; `embed_page`
        is the one place the document prompt gets added."""
        ...

    def embed_query(self, text: str) -> np.ndarray:
        """One free-text query -> a (dim,) f32 L2-normalized vector, with
        the query prompt template applied."""
        ...

    def embed_page(self, title: str, prose: str) -> np.ndarray:
        """One page's title+prose -> a (dim,) f32 L2-normalized vector, with
        the document prompt template applied — the ONE chokepoint every
        caller uses to embed a page, so the prompt convention lives here
        once instead of being re-derived at each call site."""
        ...


# ===========================================================================
# shared chunk-then-pool machinery (critic R1) — used by BOTH backends
# ===========================================================================

DEFAULT_MAX_TOKENS = 1800  # stays comfortably under the model's 2048-token window
DEFAULT_TARGET_CHUNKS = 4  # "~4 pieces" per the plan, for a page at the hard size cap
_CHARS_PER_TOKEN_ESTIMATE = 4  # conservative: UNDER-estimates chars/token for
# languages that pack more meaning per character (e.g. Ukrainian Cyrillic),
# which only ever makes this split text MORE eagerly than strictly required
# — never less. GemmaOnnxBackend re-verifies against the real tokenizer and
# hard-truncates any chunk that still overshoots (belt-and-suspenders).


def chunk_text(text: str, max_tokens: int = DEFAULT_MAX_TOKENS,
                target_chunks: int = DEFAULT_TARGET_CHUNKS) -> list:
    """Split `text` into pieces no single embed call can silently truncate.
    Character-budget approximation, not real tokenization (real
    tokenization happens once per chunk downstream, where it's cheap) — a
    piece under `max_tokens * _CHARS_PER_TOKEN_ESTIMATE` chars is returned
    whole (the common case: most pages are far under the cap, so this is a
    single `[text]` list and costs nothing). Over that, splits into at least
    `target_chunks` roughly-equal pieces. Deterministic, pure, no I/O — the
    same function StubBackend and GemmaOnnxBackend both call, so the
    chunking behavior itself is exercised by tests against the stub without
    ever touching the real tokenizer."""
    max_chars = max_tokens * _CHARS_PER_TOKEN_ESTIMATE
    if len(text) <= max_chars:
        return [text]
    n_chunks = max(target_chunks, -(-len(text) // max_chars))  # ceil division
    piece_len = -(-len(text) // n_chunks)
    return [text[i:i + piece_len] for i in range(0, len(text), piece_len)]


def _l2_normalize(vec: np.ndarray) -> np.ndarray:
    norm = np.linalg.norm(vec)
    if norm == 0:
        return vec.astype(np.float32)
    return (vec / norm).astype(np.float32)


def _mean_pool_chunks(chunk_vectors: list) -> np.ndarray:
    """Mean-pool per-chunk vectors then re-normalize (critic R1's exact
    phrase) — average first, normalize once at the end, never per-chunk
    then average (which would silently re-weight chunks by their own
    pre-pool magnitude)."""
    stacked = np.stack(chunk_vectors).astype(np.float32)
    return _l2_normalize(stacked.mean(axis=0))


# ===========================================================================
# StubBackend — deterministic, no model, no network (tests only)
# ===========================================================================

def _stub_tokens(text: str) -> list:
    """Unicode-aware alphabetic-run tokenizer (works across Latin and
    Cyrillic since Python's `re` module is Unicode-aware by default) —
    lowercased, no length filter (StubBackend's whole point is raw
    vocabulary overlap, not lexical hygiene)."""
    import re
    return re.findall(r"[^\W\d_]+", text.lower())


class StubBackend:
    """Deterministic 64-dim bag-of-hashed-tokens backend (`zlib.crc32(token)
    % 64`, counted, L2-normalized). No model, no download, no network —
    ever. Two texts sharing vocabulary land close in cosine space and two
    disjoint-vocabulary texts land near-orthogonal, which is everything
    `search.py`'s ranking/fusion logic needs to be exercised deterministically.
    Selected by `WIKI_EMBED_BACKEND=stub` (see `backend_from_env`) — the
    standing rule for this whole test suite and every future conftest
    fixture, so no test ever downloads the real 300MB model."""

    model_id = "stub-bow-64"
    dim = 64

    def _vector_for_chunk(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dim, dtype=np.float32)
        for token in _stub_tokens(text):
            vec[zlib.crc32(token.encode("utf-8")) % self.dim] += 1.0
        return _l2_normalize(vec)

    def _pooled(self, text: str) -> np.ndarray:
        chunks = chunk_text(text)
        return _mean_pool_chunks([self._vector_for_chunk(c) for c in chunks])

    def embed_documents(self, texts: list) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        return np.stack([self._pooled(t) for t in texts]).astype(np.float32)

    def embed_query(self, text: str) -> np.ndarray:
        return self._pooled(text)

    def embed_page(self, title: str, prose: str) -> np.ndarray:
        return self._pooled(f"{title}\n{prose}")


# ===========================================================================
# GemmaOnnxBackend — the real thing
# ===========================================================================

EMBED_DIM = 768  # EmbeddingGemma-300M's native (non-Matryoshka-truncated) dimension

DOCUMENT_PROMPT = "title: {title} | text: "
QUERY_PROMPT = "task: search result | query: "


class GemmaOnnxBackend:
    """Lazy, process-wide singleton (keyed by resolved vault root) wrapping
    an ONNX InferenceSession for `onnx-community/embeddinggemma-300m-ONNX`.

    Deliberate exception to server.py's "no long-lived state, always a
    fresh scan" rule: the loaded session + tokenizer are MODEL state
    (immutable for the process's lifetime, keyed by the pinned revision),
    never VAULT state — caching them introduces none of the staleness risk
    the read-repair design (D4) exists to eliminate for pages.

    Construction (`GemmaOnnxBackend(vault_root)`) is cheap and never
    touches the filesystem beyond string paths — it does NOT load the
    session or raise `ModelMissingError`. That only happens on the first
    actual `embed_documents`/`embed_query`/`embed_page` call
    (`_ensure_loaded`), per D4's "only remaining failure: embedding model
    not downloaded" — a caller that merely holds a backend handle without
    embedding anything never pays the model-absent cost.
    """

    _instances: dict = {}

    def __new__(cls, vault_root):
        key = Path(vault_root).resolve()
        inst = cls._instances.get(key)
        if inst is None:
            inst = super().__new__(cls)
            inst._vault_root = key
            inst._session = None
            inst._tokenizer = None
            inst._pooled_output_name = None
            cls._instances[key] = inst
        return inst

    dim = EMBED_DIM

    @property
    def model_id(self) -> str:
        return read_model_pin()["repo"]

    def _model_dir(self) -> Path:
        return self._vault_root / ".wiki" / "models"

    def _ensure_loaded(self) -> None:
        if self._session is not None:
            return
        pin = read_model_pin()
        model_dir = self._model_dir()
        onnx_path = model_dir / _onnx_graph_file(pin["files"])
        tokenizer_path = model_dir / "tokenizer.json"
        if not onnx_path.exists() or not tokenizer_path.exists():
            raise ModelMissingError(model_dir)
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self._tokenizer = Tokenizer.from_file(str(tokenizer_path))
        self._session = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
        output_names = {o.name for o in self._session.get_outputs()}
        # Detected from session.get_outputs(): use the in-graph pooled
        # output when the exported model provides one, else fall back to
        # mean-pooling the token-level hidden states by attention mask.
        self._pooled_output_name = "sentence_embedding" if "sentence_embedding" in output_names else None

    def _build_onnx_inputs(self, ids: list) -> dict:
        """Only pass the inputs the graph actually declares (detected from
        `session.get_inputs()`, the same "ask the graph" idiom the output
        side uses for pooling) — a defensive companion so this glue doesn't
        hard-fail if the exported graph wants `position_ids`/`token_type_ids`
        that a plainer export wouldn't need."""
        input_ids = np.array([ids], dtype=np.int64)
        candidates = {
            "input_ids": input_ids,
            "attention_mask": np.ones_like(input_ids),
            "position_ids": np.arange(len(ids), dtype=np.int64)[None, :],
            "token_type_ids": np.zeros_like(input_ids),
        }
        wanted = {inp.name for inp in self._session.get_inputs()}
        return {name: value for name, value in candidates.items() if name in wanted}

    def _embed_one_chunk(self, text: str) -> np.ndarray:
        """Tokenize + run ONE chunk through the ONNX session, returning its
        RAW (not yet L2-normalized) pooled vector — normalization happens
        once, after mean-pooling across a text's chunks (`_pooled`)."""
        ids = self._tokenizer.encode(text).ids
        ids = ids[:2048]  # hard safety net; chunk_text's char budget should
        # already keep chunks well under the model's real window, so this
        # truncation is a last-resort guard, not the primary strategy.
        inputs = self._build_onnx_inputs(ids)
        outputs = self._session.run(None, inputs)
        output_map = dict(zip((o.name for o in self._session.get_outputs()), outputs))
        if self._pooled_output_name:
            return np.asarray(output_map[self._pooled_output_name][0], dtype=np.float32)
        hidden = np.asarray(
            output_map.get("last_hidden_state", output_map.get("token_embeddings", outputs[0])),
            dtype=np.float32,
        )[0]  # (seq_len, dim)
        attention_mask = inputs.get("attention_mask", np.ones((1, len(ids)), dtype=np.int64))[0]
        mask = attention_mask[:, None].astype(np.float32)
        summed = (hidden * mask).sum(axis=0)
        counts = np.clip(mask.sum(axis=0), 1.0, None)
        return summed / counts

    def _pooled(self, text: str) -> np.ndarray:
        self._ensure_loaded()
        chunks = chunk_text(text)
        return _mean_pool_chunks([self._embed_one_chunk(c) for c in chunks])

    def embed_documents(self, texts: list) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        return np.stack([self._pooled(t) for t in texts]).astype(np.float32)

    def embed_query(self, text: str) -> np.ndarray:
        return self._pooled(f"{QUERY_PROMPT}{text}")

    def embed_page(self, title: str, prose: str) -> np.ndarray:
        formatted = f"{DOCUMENT_PROMPT.format(title=title or 'Untitled')}{prose}"
        return self._pooled(formatted)


# ===========================================================================
# backend_from_env — the ONE place a caller obtains a backend
# ===========================================================================

def backend_from_env(vault_root) -> "EmbeddingBackend":
    """`WIKI_EMBED_BACKEND=stub` (set by this package's conftest for the
    whole test suite) selects `StubBackend` — no network, no model, ever, in
    tests. Anything else selects `GemmaOnnxBackend`, whose construction
    never touches the model files (see its docstring) — `ModelMissingError`
    only fires on the caller's first actual embed call."""
    if os.environ.get("WIKI_EMBED_BACKEND") == "stub":
        return StubBackend()
    return GemmaOnnxBackend(Path(vault_root))


# ===========================================================================
# embedding_available — the ONE predicate M3's server.py tools call to
# decide whether embedding work can run RIGHT NOW, without paying for a
# full ONNX session load just to ask "is it there" (`GemmaOnnxBackend.
# _ensure_loaded` only does that lazily, on the first real embed call).
# ===========================================================================

def model_files_present(vault_root) -> bool:
    """Cheap on-disk presence check for the pinned model files under
    `<vault>/.wiki/models/` — no session load, no import of onnxruntime/
    tokenizers. `False` whenever the pin itself can't be read (e.g. this
    package's own pyproject.toml is missing/malformed) — never raises, so
    a caller deciding whether to degrade never has to catch anything."""
    try:
        pin = read_model_pin()
        model_dir = Path(vault_root) / ".wiki" / "models"
        onnx_path = model_dir / _onnx_graph_file(pin["files"])
        tokenizer_path = model_dir / "tokenizer.json"
    except (KeyError, ValueError, OSError):
        return False
    return onnx_path.exists() and tokenizer_path.exists()


def embedding_available(vault_root) -> bool:
    """True iff `backend_from_env(vault_root)` can actually embed something
    right now: the stub world (`WIKI_EMBED_BACKEND=stub`) always can — no
    model, no download, ever; the real backend only once the pinned files
    are on disk. The ONE predicate `ingest()`'s model-absent hard-fail and
    every other tool's degradation check call (D4's "the ONLY remaining
    failure"), so "is embedding available" is never independently
    re-derived at a call site."""
    if os.environ.get("WIKI_EMBED_BACKEND") == "stub":
        return True
    return model_files_present(vault_root)
