"""Shared fixtures for the wiki_mcp test suite (post-refactor: 6 tools).

Every test gets an isolated tmp_path vault (wiki/, archive/, _inbox/)
wired up via the WIKI_ROOT env var the server already honors — no mocking of
_vault_root() needed, and no test ever touches the real vault.
"""
import sys
from pathlib import Path

import pytest

# .claude/lib/wiki_mcp/tests/conftest.py -> parents[1] = .claude/lib/wiki_mcp
_PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PROJECT))

import wiki_mcp.server as server  # noqa: E402
import wiki_graph as wg  # noqa: E402  (server.py's own sys.path.insert makes this importable)


@pytest.fixture
def vault(tmp_path, monkeypatch):
    """A minimal, empty vault: wiki/, archive/, _inbox/. `WIKI_EMBED_
    BACKEND=stub` (M3) makes every test exercise the FULL repository layer
    (store open, read-repair sweep, write-through, embed_pending) with
    deterministic embeddings — no test ever downloads the real model. A
    test that specifically wants the degradation path (embeddings
    unavailable) monkeypatches this back out with `monkeypatch.delenv`."""
    (tmp_path / "wiki").mkdir(parents=True)
    (tmp_path / "archive").mkdir()
    (tmp_path / "_inbox").mkdir()
    monkeypatch.setenv("WIKI_ROOT", str(tmp_path))
    monkeypatch.setenv("WIKI_EMBED_BACKEND", "stub")
    return tmp_path


# Default fixture texts are padded above wg.SOURCE_MEASURABLE_BYTES so
# ordinary fixtures clear ingest()'s substance gate; gate-specific tests
# pass their own deliberately thin/degenerate content.
DEFAULT_INBOX_TEXT = ("raw source text with enough ordinary natural-language substance "
                      "in it to clear the deterministic ingest substance gate.\n")

DEFAULT_ROOT_TEXT = ("Source text mentioning DuckDB.\nIt goes on long enough about the "
                     "analytical engine to ground quote-pinned claims in the test suite.\n")


# Neutral filler appended by drop_inbox() to non-empty sub-floor fixture
# texts so legacy fixtures written for their CLAIM content (not their size)
# clear the substance gate without 100+ call-site edits. Never applied to
# empty/whitespace fixtures (those tests target the empty_source gate) and
# deliberately mentions no fixture concept. Gate-specific tests bypass
# drop_inbox and write files directly.
SUBSTANCE_PAD = ("\n\nFiller paragraph appended by the test conftest purely to lift this "
                 "fixture over the deterministic ingest substance floor; it names no "
                 "concept and grounds no claim used anywhere in the suite.\n")


def drop_inbox(root: Path, name: str, text: str = DEFAULT_INBOX_TEXT) -> Path:
    """Write a file into _inbox/ ready for ingest()."""
    if text.strip() and len(text.strip().encode("utf-8")) < wg.SOURCE_MEASURABLE_BYTES:
        text += SUBSTANCE_PAD
    p = root / "_inbox" / name
    p.write_text(text, encoding="utf-8")
    return p


def make_root(root: Path, name: str = "a-source.md", text: str = DEFAULT_ROOT_TEXT,
              title: str = "") -> dict:
    """Ingest one text source end-to-end and return ingest()'s result dict."""
    drop_inbox(root, name, text)
    return server.ingest(f"_inbox/{name}", title=title)


def write_raw_page(root: Path, slug: str, meta: dict, body: str = "content\n") -> Path:
    """Write a page straight to disk (bypassing mint/write) — for scanner
    tests that need fixture states the MCP tools would never normally
    produce (e.g. deliberately corrupt frontmatter, an oversized page)."""
    import yaml
    path = root / "wiki" / f"{slug}.md"
    dumped = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, default_flow_style=False)
    path.write_text(f"---\n{dumped}---\n\n{body}", encoding="utf-8")
    return path
