#!/usr/bin/env bash
# KM 2.0.2: --serve stops the pid in its pid file only when that pid is still this GraphRAG
# server. A reused pid (another program) is left running; a matching server command line is stopped —
# since 1.6.1 only when that server is on this very index (here: it has the index open, as the real one).
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
T="$(mktemp -d)"
OTHER=""; MINE=""; ELSE=""
cleanup() {
  [ -n "$OTHER" ] && kill "$OTHER" 2>/dev/null
  [ -n "$MINE" ] && kill "$MINE" 2>/dev/null
  [ -n "$ELSE" ] && kill "$ELSE" 2>/dev/null
  rm -rf "$T"
}
trap cleanup EXIT

G="$T/.cache/thiscode/graphrag"
mkdir -p "$G/venv/bin" "$G/index" "$G/run"
printf '#!/bin/sh\n[ "$1" = -m ] || exec python3 "$@"\n' > "$G/venv/bin/python"; chmod +x "$G/venv/bin/python"
: > "$G/index/vault_graph.db"
VENDOR="$T/.claude-discode/vendor/graphrag"

serve() { HOME="$T" CLAUDE_DISCODE_HOME="$T/.claude-discode" GRAPHRAG_PORT=8498 GRAPHRAG_HEALTH_WAIT=1 \
          GRAPHRAG_PREFETCH_KURE=0 bash "$REPO_ROOT/scripts/install-graphrag.sh" --serve 2>&1; }

# 1) pid file names an unrelated program → left running
sleep 300 & OTHER=$!
echo "$OTHER" > "$G/run/graphrag.pid"
OUT=$(serve)
sleep 1
kill -0 "$OTHER" 2>/dev/null || { echo "FAIL: unrelated pid $OTHER was stopped: $OUT"; exit 1; }
echo "$OUT" | grep -q "not this GraphRAG server" || { echo "FAIL: no 'not this GraphRAG server' line: $OUT"; exit 1; }

# 2) pid file names this engine's uvicorn command line, on this index → stopped
bash -c "exec -a 'python -m uvicorn --app-dir $VENDOR/scripts search_server:app' sleep 300" < "$G/index/vault_graph.db" & MINE=$!
sleep 1
echo "$MINE" > "$G/run/graphrag.pid"
OUT=$(serve)
sleep 1
if kill -0 "$MINE" 2>/dev/null; then echo "FAIL: matching server pid $MINE still running: $OUT"; exit 1; fi
echo "$OUT" | grep -q "stopping previous server pid=$MINE" || { echo "FAIL: no stop line: $OUT"; exit 1; }
MINE=""

# 3) the same command line on another index → left running
: > "$T/other.db"
bash -c "exec -a 'python -m uvicorn --app-dir $VENDOR/scripts search_server:app' sleep 300" < "$T/other.db" & ELSE=$!
sleep 1
echo "$ELSE" > "$G/run/graphrag.pid"
OUT=$(serve)
sleep 1
kill -0 "$ELSE" 2>/dev/null || { echo "FAIL: the server of another index, pid $ELSE, was stopped: $OUT"; exit 1; }
echo "$OUT" | grep -q "pid=$ELSE is the search server of another index" || { echo "FAIL: not told: $OUT"; exit 1; }
echo PASS
