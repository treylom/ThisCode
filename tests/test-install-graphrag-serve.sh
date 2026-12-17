#!/usr/bin/env bash
# KM 2.0.2: install-graphrag.sh --serve refuses cleanly without a venv / index, and the port comes from GRAPHRAG_PORT.
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT

OUT=$(HOME="$T" GRAPHRAG_PORT=8499 bash "$REPO_ROOT/scripts/install-graphrag.sh" --serve 2>&1); RC=$?
[ "$RC" -eq 4 ] || { echo "FAIL: --serve without venv rc=$RC (want 4): $OUT"; exit 1; }
echo "$OUT" | grep -q "venv missing" || { echo "FAIL: no 'venv missing' line: $OUT"; exit 1; }

mkdir -p "$T/.cache/thiscode/graphrag/venv/bin"
printf '#!/bin/sh\nexit 0\n' > "$T/.cache/thiscode/graphrag/venv/bin/python"; chmod +x "$T/.cache/thiscode/graphrag/venv/bin/python"
OUT=$(HOME="$T" GRAPHRAG_PORT=8499 bash "$REPO_ROOT/scripts/install-graphrag.sh" --serve 2>&1); RC=$?
[ "$RC" -eq 5 ] || { echo "FAIL: --serve without index rc=$RC (want 5): $OUT"; exit 1; }
echo "$OUT" | grep -q "no index at $T/.cache/thiscode/graphrag/index/vault_graph.db" || { echo "FAIL: index path: $OUT"; exit 1; }

OUT=$(HOME="$T" GRAPHRAG_PORT=8499 bash "$REPO_ROOT/scripts/install-graphrag.sh" --check 2>&1)
echo "$OUT" | grep -q "venv: $T/.cache/thiscode/graphrag/venv present" || { echo "FAIL: --check venv line: $OUT"; exit 1; }
bash "$REPO_ROOT/scripts/install-graphrag.sh" --help 2>&1 | grep -q -- "--serve" || { echo "FAIL: usage lacks --serve"; exit 1; }
echo PASS
