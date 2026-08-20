#!/usr/bin/env bash
# Start the local codex-proxy: a LiteLLM proxy (isolated venv, does not touch
# runtime/venv) that bridges codex CLI's hard-wired /v1/responses calls to a
# chat-completions-only backend (currently Moonshot Kimi K3). codex CLI 0.147.0
# removed native wire_api="chat" support, so this local bridge is the fix.
#
# The workers/verifier only ever see LITELLM_MASTER_KEY (a local placeholder,
# = DANUS_CODEX_API_KEY in config/codex.env) via CODEX_API_BASE_URL pointed at
# this proxy; the real upstream key (DANUS_MOONSHOT_API_KEY) stays only here.
#
# Run via services.sh so it outlives the launching shell:
#   bash scripts/services.sh up codex-proxy
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/../scripts/env.sh"
: "${DANUS_MOONSHOT_API_KEY:?DANUS_MOONSHOT_API_KEY not set (config/codex.env)}"
export LITELLM_MASTER_KEY="${DANUS_CODEX_API_KEY:?DANUS_CODEX_API_KEY not set (config/codex.env)}"
export CODEX_PROXY_PORT="${CODEX_PROXY_PORT:-8098}"

# codex CLI's Responses API uses the OpenAI "previous_response_id" stateful
# pattern (each turn sends only new items, not full history). LiteLLM's
# Responses->Chat bridge reconstructs that history from its own spend-logs
# DB (litellm/responses/litellm_completion_transformation/session_handler.py)
# — with no DB, every follow-up turn arrives with an orphan tool-result and no
# paired assistant tool_calls message, which is exactly the 2026-08-19 pilot
# failure ("did not have response messages: exec_command:0, ..."). Postgres
# is the only backend Prisma's bundled schema.prisma supports (no sqlite), and
# this sandbox has no root/apt — so this uses `pgserver` (pure-userspace
# embedded postgres, pip-installed into this isolated venv) instead of a
# system install. get_server() is idempotent: starts it if not running yet,
# leaves it alone (and detached, PPID=1) if it already is.
DANUS_PG_URI="$("$DANUS_ROOT/runtime/litellm-venv/bin/python3" -c "
import pgserver
print(pgserver.get_server('$DANUS_ROOT/runtime/pgdata', cleanup_mode=None).get_uri())
")"
# pgserver's URI has an empty host before "?host=<socket-dir>" (valid for
# libpq/psycopg2); Prisma's Rust query engine rejects an empty host segment
# (P1013), so it needs a placeholder hostname there too — the actual routing
# still happens via the ?host= socket-dir param. NOTE: `?` is a bash glob
# metachar inside ${var/pattern/repl} (matches any one char) — must be
# escaped as \? or e.g. "/postgres?" wrongly matches "/postgres:" earlier
# in the string and silently produces a garbage URL.
export DATABASE_URL="${DANUS_PG_URI/\/postgres\?/\/litellm_proxy\?}"
export DATABASE_URL="${DATABASE_URL/:\/\/postgres:@\//:\/\/postgres:@localhost\/}"
# prisma generate/db push need the `prisma-client-py` entry point (used at
# proxy startup by --use_prisma_db_push) which pip only puts in this venv's
# bin/, not on PATH by default.
export PATH="$DANUS_ROOT/runtime/litellm-venv/bin:$PATH"

# litellm's Responses->Chat bridge has real bugs (interleaved tool-call/text
# ordering, empty-text blocks) that break every codex session against a
# Chat-Completions-only backend; see patches/litellm-kimi-bridge-fix.patch
# and runtime/litellm-venv/DANUS_PATCHES.md for the full writeup. This venv
# is gitignored and pip-installed, so the patch does NOT survive a rebuild —
# reapply it here, idempotently (skip if already applied; the marker is the
# "DANUS PATCH" comment the patch itself adds).
_transform_py="$DANUS_ROOT/runtime/litellm-venv/lib/python3.12/site-packages/litellm/responses/litellm_completion_transformation/transformation.py"
if [ -f "$_transform_py" ] && ! grep -q "DANUS PATCH" "$_transform_py"; then
  echo "[start-codex-proxy] applying patches/litellm-kimi-bridge-fix.patch (not yet applied to this venv)"
  if ! patch -p1 -d "$DANUS_ROOT/runtime/litellm-venv/lib/python3.12/site-packages" \
       < "$DANUS_ROOT/patches/litellm-kimi-bridge-fix.patch"; then
    echo "[start-codex-proxy] WARNING: patch failed to apply (litellm version drift?) — Kimi/Chat-Completions backends may hit the known bridge bugs. See runtime/litellm-venv/DANUS_PATCHES.md" >&2
  fi
fi

_debug_flag=()
if [ "${DANUS_CODEX_PROXY_DEBUG:-0}" = "1" ]; then
  _debug_flag=(--detailed_debug)
  echo "[start-codex-proxy] DANUS_CODEX_PROXY_DEBUG=1 -> --detailed_debug (verbose; raw request/response bodies land in the log)"
fi

echo "[start-codex-proxy] port=$CODEX_PROXY_PORT config=$DANUS_ROOT/runtime/litellm-config.yaml database=litellm_proxy (embedded pgserver)"
exec "$DANUS_ROOT/runtime/litellm-venv/bin/litellm" \
  --config "$DANUS_ROOT/runtime/litellm-config.yaml" \
  --host 127.0.0.1 --port "$CODEX_PROXY_PORT" \
  --use_prisma_db_push "${_debug_flag[@]}"
