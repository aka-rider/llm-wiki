# LLM Wiki

A wiki built on [Karpathy's idea](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f). 
You add content. The model does the boring part — categorization, cross-referencing.

**Original content** always **stays untouched** for cross-validation against hallucinations.

Target Model: **Qwen3.6-27B** or better.

**Note**: the more intelligent model the better the results. Qwen3.6-35B-A3E (fast MoE variant) already produces much worse results.

## The Flow

Drop a markdown, html, pdf, or image file in `_inbox/`. Run `/wiki-index`.

1. The original file will be moved `_inbox/` -> `archive`
2. New page(s) will appear in `wiki` referencing the original
3. Existing related pages will be relinked and updated

Run `/wiki-lint` periodically to tidy up, fix broken links, emerge and break clusters.

## Why This Exists

Karpathy's original works for Opus-class models. Manual ingestion, peer-to-peer chat with the model.
One source at a time.

This wiki? Drop your whole Notion / Confluence, or a random collection of unread articles.
You get a wiki inviting exploration. Well-structured. Also LLM-friendly.

## How: the combination of old boring discrete code and stochastic model

This wiki is essentially a Python application using LLM for:

- Summarize pages: what the content is about, tags, concepts, entities, authors
- Tools calling: the model works with the wiki only through the MCP server which ensures consistent edits

### Prerequisites

- **Claude Code** — runs the `/wiki-index` and `/wiki-lint` commands.
- **Python 3** — the bundled `./uv` wrapper bootstraps [`uv`](https://docs.astral.sh/uv/)
  and every Python dependency on first run. Use `./uv` everywhere.

### Setup

1. Fetch the pinned embedding model once (~300 MB, EmbeddingGemma-300m ONNX):
   ```bash
   ./uv run --project .claude/lib/wiki_mcp wiki-model-fetch
   ```
   `/wiki-index` refuses to run until it is present. To use a **different** model, edit
   the `[tool.wiki-mcp]` pin in `.claude/lib/wiki_mcp/pyproject.toml` (`embedding-model`,
   `embedding-revision`, `embedding-files`) before this step.
2. Open the repo in Claude Code and confirm both MCP servers are connected with `/mcp`.

Then use it as in **The Flow** above. Everything else is created on demand — the
`.wiki/` databases, `index.md`, `log.md`, and the `reports/`, `.logs/`, `_inbox.fail/`
directories; nothing to seed.
