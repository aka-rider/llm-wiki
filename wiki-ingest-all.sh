#!/usr/bin/env bash
#
# wiki-ingest-all.sh
# -----------------------------------------------------------------------------
# Treat every file in a source directory (default: _inbox/) as a source to
# index. For each file, start a FRESH headless Claude Code worker (new context
# window). The worker runs
#   /wiki-index @<file>
# and does all the linking, page creation, and archive dance via ingest()/
# mint()/write()/housekeep(scope=...).
#
# Files are NOT tracked here — /wiki-index's ingest() moves/registers them
# itself. Only failures are caught — and only when the source dir is _inbox/
# (a failure source can be safely parked in _inbox.fail/); when re-running the
# rebuild directly over archive/ (ingest()'s in-place mode), a failed worker's
# file is already immutable archive/ content, so it is left exactly where it
# is and just reported — see REBUILD NOTE below.
#
# Usage:
#   ./wiki-ingest-all.sh                # ingest every file in _inbox/ (default)
#   ./wiki-ingest-all.sh archive         # REBUILD: re-ingest every file already
#                                        # in archive/ in-place (ingest() detects
#                                        # this and skips the _inbox/ -> archive/
#                                        # move — just (re)registers the hash and
#                                        # (re)creates the root page).
#   ./wiki-ingest-all.sh path/to/dir     # any other directory of raw sources
#
# Env overrides:
#   MODEL=opus        # force the model every source runs under — unset by
#                      # default, so each source inherits Claude Code's
#                      # configured model (see below)
#   PERMS="--permission-mode acceptEdits"
#   RUN_LINT=1         # run /wiki-lint automatically after the batch completes
#                       # (isolated per-source workers can't see each other's
#                       # near-dupe mints — without this, or running /wiki-lint
#                       # by hand afterward, those never get merged)
#
# Layout:
#   .logs/    full stdout+stderr of each worker, one file per source
#   _inbox.fail/  sources whose worker exited non-zero (only for _inbox/ runs)
# -----------------------------------------------------------------------------
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
SRC_DIR_ARG="${1:-_inbox}"
if [[ "$SRC_DIR_ARG" = /* ]]; then
  SRC_DIR="$SRC_DIR_ARG"
else
  SRC_DIR="${ROOT}/${SRC_DIR_ARG}"
fi
LOG_DIR="${ROOT}/.logs"
FAIL_DIR="${ROOT}/_inbox.fail"
IS_ARCHIVE_RUN=false
[[ "$(cd "$SRC_DIR" 2>/dev/null && pwd)" = "$(cd "${ROOT}/archive" 2>/dev/null && pwd)" ]] && IS_ARCHIVE_RUN=true

# --- Permissions -------------------------------------------------------------
PERMS="${PERMS:---permission-mode acceptEdits}"

if [[ ! -d "$SRC_DIR" ]]; then
  echo "Source directory not found: $SRC_DIR" >&2
  exit 1
fi
mkdir -p "$LOG_DIR" "$FAIL_DIR"

# Collect source files (top level only; skip bookkeeping dotfiles/dotdirs —
# archive/'s own .sha256/ and .extracted/ sidecars, and any .gitkeep), sorted.
sources=()
while IFS= read -r -d '' f; do sources+=("$f"); done < <(
  find "$SRC_DIR" -maxdepth 1 -type f ! -name '.*' -print0 | sort -z
)

# Warn about skipped subdirectories: this script only ever looks at
# top-level FILES (-maxdepth 1 -type f above) — a subdirectory under
# _inbox/ (e.g. books/, cooking/, dev/, Dutch/) is silently invisible to
# it otherwise, which reads as "nothing to ingest" even when there's a
# pile of unprocessed sources one level down.
skipped_dirs=()
while IFS= read -r -d '' d; do skipped_dirs+=("$d"); done < <(
  find "$SRC_DIR" -mindepth 1 -maxdepth 1 -type d ! -name '.*' -print0 | sort -z
)
if [[ ${#skipped_dirs[@]} -gt 0 ]]; then
  echo "WARNING: ${#skipped_dirs[@]} subdirector$([[ ${#skipped_dirs[@]} -eq 1 ]] && echo y || echo ies) under $SRC_DIR are skipped (this script only reads top-level files):"
  for d in "${skipped_dirs[@]}"; do
    echo "  - $(basename "$d")/"
  done
  echo "  Move files up a level, or run: ./wiki-ingest-all.sh '$SRC_DIR/<subdir>'"
  echo "------------------------------------------------------------"
fi

if [[ ${#sources[@]} -eq 0 ]]; then
  echo "No sources left in $SRC_DIR — nothing to do."
  exit 0
fi

# --- Model selection -----------------------------------------------------------
# By default every source runs under whatever model Claude Code is configured
# to use — plain-text included. Do NOT route plain-text (.md/.txt/.markdown)
# sources to a cheaper model on the theory that only binary sources need
# multimodal reading: /wiki-index's judgment calls (Rule 2 subject-vs-claim
# filing, category-mint restraint, contradiction sweeps, anti-hallucination
# gates) are just as demanding for a text source as for a PDF. Set MODEL to
# force a specific model for every source; leave it unset to inherit Claude
# Code's default.
MODEL="${MODEL:-}"
model_args=()
[[ -n "$MODEL" ]] && model_args+=(--model "$MODEL")

echo "Found ${#sources[@]} source(s) in $SRC_DIR"
$IS_ARCHIVE_RUN && echo "REBUILD mode: re-ingesting archive/ in place — no move, no _inbox.fail/ parking."
echo "Permissions: $PERMS"
echo "------------------------------------------------------------"

failed=0
for src in "${sources[@]}"; do
  name="$(basename "$src")"
  log="${LOG_DIR}/${name}.log"

  echo "▶  $name  — /wiki-index worker starting (model: ${MODEL:-Claude Code default})"

  # /wiki-index handles everything: page creation, linking, archiving.
  # We just run it and capture output. `@${src}` attaches the file itself
  # (text inline, images/PDFs as multimodal context) regardless of model.
  if claude -p "/wiki-index @${src}" $PERMS ${model_args[@]+"${model_args[@]}"} --output-format text > "$log" 2>&1; then
    echo "✔  $name  — done   (log: $log)"
  else
    rc=$?
    failed=$((failed + 1))
    if $IS_ARCHIVE_RUN; then
      echo "✗  $name  — FAILED (exit $rc, see $log) — left in place under archive/ (immutable; not moved)"
    elif [[ ! -e "$src" ]]; then
      # ingest() already moved $src into archive/ (and minted its page) before
      # the worker failed on something downstream (e.g. a later API hiccup) —
      # the source is gone from $SRC_DIR because it succeeded, not because it
      # vanished. Nothing to park; flag for a manual look, don't misreport it
      # as a parked failure.
      echo "✗  $name  — worker exited non-zero (exit $rc, see $log) but source was already archived by ingest() before the failure — check archive/ + wiki/ for completeness, nothing parked"
    elif mv "$src" "$FAIL_DIR/" 2>>"$log"; then
      echo "✗  $name  — FAILED (exit $rc, see $log) — parked in $FAIL_DIR/"
    else
      echo "✗  $name  — FAILED (exit $rc, see $log) — additionally could not park in $FAIL_DIR/ (see $log for mv error); left in place under $SRC_DIR/"
    fi
  fi
  echo "------------------------------------------------------------"
done

if $IS_ARCHIVE_RUN; then
  echo "Batch complete. Failed: $failed (see .logs/*.log; nothing was moved out of archive/)."
else
  # Per-run count ($failed), not a cumulative ls of _inbox.fail/ — that dir
  # can carry failures parked by earlier runs too, which would misreport
  # THIS run's failure count.
  echo "Batch complete. Failed: $failed (see .logs/*.log)"
fi

# --- /wiki-lint reminder -----------------------------------------------------
# Each worker above ran in total isolation (a fresh headless context per
# source) and only ever sees ITS OWN new pages via find() — so a near-dupe
# minted by worker N against a sibling concept worker M ALSO just minted
# (e.g. `1password-environments` / `1password-environments-beta`, both
# coined independently in the same batch) is invisible to both, and stays
# unmerged until something looks at the whole vault at once. That's
# `/wiki-lint`'s job, never this script's — but skipping it silently means
# nobody ever runs it. RUN_LINT=1 opts into running it automatically here;
# by default this is just a printed reminder.
if [[ "${RUN_LINT:-0}" = "1" ]]; then
  lint_log="${LOG_DIR}/wiki-lint.log"
  echo "RUN_LINT=1 — running /wiki-lint now to catch cross-worker near-dupes (log: $lint_log)"
  claude -p "/wiki-lint" $PERMS --output-format text > "$lint_log" 2>&1 \
    && echo "/wiki-lint done (log: $lint_log)" \
    || echo "/wiki-lint exited non-zero (see $lint_log) — check it by hand"
else
  echo "------------------------------------------------------------"
  echo "Reminder: isolated per-source workers cannot see each other's mints, so"
  echo "cross-worker near-dupes are never merged by this script. Run /wiki-lint now"
  echo "(or re-run this batch with RUN_LINT=1 to do it automatically)."
fi
