"""wiki_mcp/model_cli.py — `wiki-model-fetch`, the ONE console script that
ever writes into `.wiki/models/` (critic B2: one script name, one model
path — no `--check`/`--rebuild`; read-repair (D4) makes staleness
structurally impossible, so there's nothing for those to do).

Two modes:
  wiki-model-fetch          download the pinned EmbeddingGemma ONNX build
                             (`[tool.wiki-mcp]` in pyproject.toml — see
                             `retrieval.backend.read_model_pin`) into
                             `<vault>/.wiki/models/`.
  wiki-model-fetch --stats  load whatever embeddings are already in
                             wiki.db and print the cosine distribution of
                             the most-similar pairs, for calibrating
                             `retrieval.search`'s SIM_*_FLOOR constants
                             against THIS vault's real vector geometry
                             instead of a guessed number.

Never imported or called from inside an MCP tool call — `GemmaOnnxBackend`
only ever READS `.wiki/models/`; this script is the only WRITER, and it's
meant to be run by hand, once, as one-time setup (~300MB download).
"""

import argparse
import os
import statistics
import sys
from pathlib import Path

import numpy as np

from wiki_mcp.retrieval.backend import read_model_pin
from wiki_mcp.retrieval.store import RetrievalStore


def _vault_root() -> Path:
    """cwd or `WIKI_ROOT` — the same env var the `wiki` MCP server itself
    honors (`server._vault_root`), so `wiki-model-fetch` run from the vault
    root (the documented usage) or with `WIKI_ROOT` set both land the
    model in the SAME `.wiki/models/` the server will look for it in."""
    return Path(os.environ.get("WIKI_ROOT") or os.getcwd())


def _fetch(vault_root: Path) -> None:
    from huggingface_hub import snapshot_download

    pin = read_model_pin()
    model_dir = vault_root / ".wiki" / "models"
    model_dir.mkdir(parents=True, exist_ok=True)
    print(f"Fetching {pin['repo']}@{pin['revision']} -> {model_dir}")
    snapshot_download(
        repo_id=pin["repo"],
        revision=pin["revision"],
        allow_patterns=pin["files"],
        local_dir=str(model_dir),
    )
    print("Done.")


def _stats(vault_root: Path, sample: int) -> None:
    """Load every embedding already in `wiki.db` and print the cosine
    distribution of the top-N most-similar pairs, plus min/median/max over
    ALL pairs — run this AFTER a real embedding pass (M3+ wires
    `embed_pending` into housekeep) to calibrate
    `retrieval.search.SIM_CANDIDATE_FLOOR`/`SIM_NEIGHBOR_FLOOR` against this
    vault's actual vectors instead of the plan's starting-point guess."""
    store = RetrievalStore(vault_root)
    try:
        rows = store.wiki.execute("SELECT slug, vec FROM embeddings").fetchall()
    finally:
        store.close()
    if len(rows) < 2:
        print(f"Only {len(rows)} embedding(s) in wiki.db — nothing to calibrate yet. "
              f"Run `wiki-model-fetch` then embed pages (housekeep) first.")
        return
    slugs = [r[0] for r in rows]
    matrix = np.stack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
    sims = matrix @ matrix.T
    n = len(slugs)
    pairs = [(float(sims[i, j]), slugs[i], slugs[j]) for i in range(n) for j in range(i + 1, n)]
    pairs.sort(key=lambda p: -p[0])
    top = pairs[:sample]
    print(f"{len(pairs)} pairs across {n} embedded pages. Top {len(top)} by cosine:")
    for cos, a, b in top:
        print(f"  {cos:.4f}  {a}  <->  {b}")
    values = [p[0] for p in pairs]
    print(f"cosine over all pairs: min={min(values):.4f} "
          f"median={statistics.median(values):.4f} max={max(values):.4f}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="wiki-model-fetch",
        description="Download the pinned EmbeddingGemma ONNX model into "
                     ".wiki/models/, or (--stats) report the cosine "
                     "distribution of already-embedded pages for floor "
                     "calibration.",
    )
    parser.add_argument(
        "--stats", action="store_true",
        help="print the cosine distribution of already-embedded pages instead of downloading",
    )
    parser.add_argument(
        "--sample", type=int, default=20,
        help="how many top-cosine pairs to print with --stats (default: 20)",
    )
    args = parser.parse_args(argv)
    vault_root = _vault_root()
    if args.stats:
        _stats(vault_root, args.sample)
    else:
        _fetch(vault_root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
