#!/usr/bin/env bash
# ThisCode 1.6.1: GRAPHRAG_PORT_AUTO=1 — a different program on the port is left alone and the server starts on the next free port.
# Real sockets on free high ports of 127.0.0.1 and a temporary HOME. The search server is a small stand-in; no model is loaded, and
# 8400 is never asked: the script under test is a copy whose usual port is a free one of this test. Only the servers this test started are stopped.
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
T="$(mktemp -d)"
G="$T/home/.cache/thiscode/graphrag"
PIDS=""
stop_mine() { [ -f "$G/run/graphrag.pid" ] && PIDS="$PIDS $(cat "$G/run/graphrag.pid")"; for p in $PIDS; do kill "$p" 2>/dev/null; done; PIDS=""; rm -f "$G/run/graphrag.pid"; }
trap 'stop_mine; rm -rf "$T"' EXIT
fail() { echo "FAIL: $*"; exit 1; }
PY="$(command -v python3)"
mkdir -p "$G/venv/bin" "$G/index" "$T/engine/vendor/graphrag/scripts" "$T/engine/scripts" "$T/other"
: > "$G/index/vault_graph.db"; : > "$T/other/vault_graph.db"

# answer.py <port> <kind> [db]: engine = this search server, its index open as the real one has it · warming = the same before it is
# ready (ready after $READY seconds; with $UNSEEN nobody can see which index it has open) · no-index = the same with no index built · nameless = it is ready and does not name its index ·
# first = as the first two versions, which have no /ready · closing = it stops at the second call · ok = another program whose
# /health says ok · plain = one without /health · silent = takes the call and never answers · redirect = sends /health elsewhere ·
# full, full-all = listens on 127.0.0.1 or on every address but takes no more calls ·
# bound = holds the port without listening · busy = this search server, which answers its first question only after 12 seconds
cat > "$T/answer.py" <<'EOF'
import json, os, socket, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
port, kind, db = int(sys.argv[1]), sys.argv[2], (sys.argv[3:] + [""])[0]
def up(): open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "up-%d" % port), "w").close()
if kind in ("silent", "full", "full-all", "bound"):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, kind != "bound"); s.bind(("0.0.0.0" if kind == "full-all" else "127.0.0.1", port)); kind == "bound" or s.listen(16 if kind == "silent" else 1)
    calls = [socket.socket() for _ in range(100 if "full" in kind else 0)]
    for c in calls: c.setblocking(False); c.connect_ex(("127.0.0.1", port))
    up(); time.sleep(600)
late = [12 if kind == "busy" else 0]
if kind == "closing":
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("127.0.0.1", port)); s.listen(16)
    up(); s.accept(); c = s.accept()[0]; s.close(); time.sleep(0.3); c.close(); sys.exit()
SEARCH = ("engine", "warming", "busy", "no-index", "nameless", "first")
held = open(db) if kind in SEARCH and kind != "no-index" and db and "UNSEEN" not in os.environ else None
start, ready_after = time.monotonic(), float(os.environ.get("READY", 9999))
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        time.sleep(late.pop() if late else 0)
        code, body = 404, {"detail": "Not Found"}
        if kind == "redirect":
            self.send_response(302); self.send_header("Location", "http://127.0.0.1:1/health"); self.send_header("Content-Length", "0"); self.end_headers(); return
        loading = kind == "warming" and time.monotonic() - start < ready_after
        if self.path == "/health" and kind in SEARCH:
            code, body = 200, {"status": "ok", "models_ready": not loading, "db_ready": kind != "no-index"}
        elif self.path == "/health" and kind == "ok":
            code, body = 200, {"status": "ok"}
        elif self.path == "/ready" and (loading or kind == "no-index"):
            code, body = 503, {"detail": {"ready": False, "reason": "warmup_in_progress" if loading else "db_not_ready"}}
        elif self.path == "/ready" and kind in ("engine", "busy", "warming"):
            code, body = 200, {"ready": True, "db_path": db}
        elif self.path == "/ready" and kind == "nameless":
            code, body = 200, {"ready": True}
        b = json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass
server = HTTPServer(("127.0.0.1", port), H); up(); server.serve_forever()
EOF
# The python of the venv: the stand-in for "-m uvicorn", the real python for everything else.
cat > "$G/venv/bin/python" <<EOF
#!/bin/sh
[ "\$1 \$2" = "-m uvicorn" ] || exec "$PY" "\$@"
for a in "\$@"; do [ "\$prev" = --port ] && port="\$a"; prev="\$a"; done
exec "$PY" "$T/answer.py" "\$port" engine "\$GRAPHRAG_DB_PATH" "\$@"
EOF
chmod +x "$G/venv/bin/python"

P="$("$PY" - <<'EOF'
import random, socket
def free(p):
    s = socket.socket()
    try: s.bind(("127.0.0.1", p)); return True
    except OSError: return False
    finally: s.close()
while True:
    p = random.randrange(20000, 30000)
    if all(free(q) for q in range(p, p + 10)): print(p); break
EOF
)"
USUAL=$((P + 8))
sed "s/8400/$USUAL/g" "${INSTALLER:-$REPO_ROOT/scripts/install-graphrag.sh}" > "$T/engine/scripts/install-graphrag.sh"
up() {  # up <port> <kind> [db] — start a program of this test and wait until it listens
  rm -f "$T/up-$1"; "$PY" "$T/answer.py" "$@" & LAST=$!; PIDS="$PIDS $LAST"; disown
  for _ in $(seq 1 600); do [ -e "$T/up-$1" ] && return; sleep 0.1; done
  fail "the test's own program did not start on $1"
}
serve() {  # serve [VAR=value …] → RC, OUT
  OUT="$(env -u GRAPHRAG_PORT -u GRAPHRAG_API_URL HOME="$T/home" CLAUDE_DISCODE_HOME="$T/engine" GRAPHRAG_HEALTH_WAIT=20 GRAPHRAG_INDEX_DIR="" GRAPHRAG_DB_PATH="" \
         "$@" bash "$T/engine/scripts/install-graphrag.sh" --serve 2>&1)"; RC=$?
}
pointer() {  # pointer <port> [db] — engine.env as --apply writes it
  printf 'GRAPHRAG_ENGINE_SCRIPTS=%s\nGRAPHRAG_ENGINE_PYTHON=%s\nGRAPHRAG_DB_PATH=%s\nGRAPHRAG_INDEX_DIR=%s\nGRAPHRAG_PORT=%s\n' \
    "$T/engine/vendor/graphrag/scripts" "$G/venv/bin/python" "${2:-$G/index/vault_graph.db}" "$G/index" "$1" > "$G/engine.env"
}
kept() { [ "$(grep -c '^GRAPHRAG_PORT=' "$G/engine.env")" -eq 1 ] && grep -qx "GRAPHRAG_PORT=$1" "$G/engine.env" || fail "$2: $(cat "$G/engine.env")"; }
alive() { kill -0 "$1" 2>/dev/null || fail "$2 was stopped"; }
moved() { [ "$RC" -eq 0 ] && [ "$(printf '%s\n' "$OUT" | grep -cxF "[serve] port $1 is used by another program, which was left as it is — starting on port $2 instead")" -eq 1 ] &&
          printf '%s\n' "$OUT" | grep -q "^\[serve\] ✓ GraphRAG server running on port $2 (pid=" || fail "$3: rc=$RC $OUT"; }

# 1) without the switch: stops as before, nothing is written
pointer "$P"; cp "$G/engine.env" "$T/before"
if command -v nc >/dev/null 2>&1; then
  up "$P" plain; serve GRAPHRAG_PORT="$P"
  [ "$RC" -eq 7 ] || fail "without the switch: rc=$RC (want 7) $OUT"
  cmp -s "$G/engine.env" "$T/before" || fail "without the switch engine.env changed"
  stop_mine; sleep 0.3
fi

# 2) every kind of different program is left alone, and the next free port is taken and kept
# (the process list also names a search server for that very port, which does not have it: nobody is waited for)
# (bound cannot take a port whose last calls are still closing — Linux keeps them for a minute — so it gets a port nobody has called)
for kind in plain ok silent full full-all bound redirect; do
  Q=$P; [ "$kind" = bound ] && Q=$((P + 5))
  pointer "$Q"; up "$Q" $kind; OTHER=$LAST
  "$PY" -c 'import time; time.sleep(600)' -m uvicorn search_server:app --port "$Q" & PIDS="$PIDS $!"; disown
  serve GRAPHRAG_PORT="$Q" GRAPHRAG_PORT_AUTO=1
  ! printf '%s\n' "$OUT" | grep -q "is busy" || fail "$kind: waited for as if it were a search server: $OUT"
  moved "$Q" $((Q + 1)) "$kind"; alive "$OTHER" "the other program ($kind)"; kept $((Q + 1)) "$kind"
  [ "$(grep -v GRAPHRAG_PORT "$G/engine.env")" = "$(grep -v GRAPHRAG_PORT "$T/before")" ] || fail "other lines of engine.env changed"
  [ "$kind" = redirect ] || { stop_mine; sleep 0.3; }
done

# 3) the next start (as KM and as a person starts it) stays on that port and says nothing new
serve GRAPHRAG_PORT=$((P + 1)) GRAPHRAG_PORT_AUTO=1
[ "$RC" -eq 0 ] && printf '%s\n' "$OUT" | grep -q "running on port $((P + 1)) " || fail "second start: rc=$RC $OUT"
! printf '%s\n' "$OUT" | grep -q "another program" || fail "second start moved again: $OUT"
serve
[ "$RC" -eq 0 ] && printf '%s\n' "$OUT" | grep -q "running on port $((P + 1)) " || fail "started by hand: rc=$RC $OUT"
kept $((P + 1)) "second start"

# 4) the first port is free again → still the same port
stop_mine; sleep 0.3; serve
printf '%s\n' "$OUT" | grep -q "running on port $((P + 1)) " || fail "went back to the first port: $OUT"
stop_mine; sleep 0.3

# 5) this index is already served on the port (no pid file) → no second server, at once: also while it loads its models, and when it is
# an older one that does not name its index — the index it has open tells
UV="-m uvicorn --app-dir /older/engine/scripts search_server:app --host 127.0.0.1 --port"
pointer "$P"
for kind in engine warming nameless first; do
  up "$P" $kind "$G/index/../index/vault_graph.db" $UV "$P"; serve GRAPHRAG_PORT="$P" GRAPHRAG_PORT_AUTO=1
  [ "$RC" -eq 0 ] && [ "$OUT" = "[apply] GraphRAG server already healthy on port $P — skip start" ] || fail "$kind: rc=$RC $OUT"
  kept "$P" "$kind"; stop_mine; sleep 0.3
done

# 6) the search server of another index is a different program; the port after it is taken too → the one after that
up "$P" engine "$T/other/vault_graph.db"; OTHER=$LAST; up $((P + 1)) plain
serve GRAPHRAG_PORT="$P" GRAPHRAG_PORT_AUTO=1
moved "$P" $((P + 2)) "another index"; alive "$OTHER" "the server of the other index"; kept $((P + 2)) "another index"
stop_mine; sleep 0.3

# 7) this index is served two ports on while a different program has the port → that one is used, no second server
pointer "$P"; up "$P" plain; up $((P + 1)) engine "$G/index/vault_graph.db"
serve GRAPHRAG_PORT="$P" GRAPHRAG_PORT_AUTO=1
[ "$RC" -eq 0 ] && [ "$OUT" = "[apply] GraphRAG server already healthy on port $((P + 1)) — skip start" ] || fail "already on the next port: rc=$RC $OUT"
kept $((P + 1)) "already on the next port"; stop_mine; sleep 0.3

# 8) engine.env belongs to another index → it is not changed, and its port is not used for this one
pointer "$P" "$T/other/vault_graph.db"; cp "$G/engine.env" "$T/before"; up "$P" plain
serve GRAPHRAG_PORT="$P" GRAPHRAG_PORT_AUTO=1
moved "$P" $((P + 1)) "engine.env of another index"
cmp -s "$G/engine.env" "$T/before" || fail "the pointer of another index was changed: $(cat "$G/engine.env")"
stop_mine; sleep 0.3; serve
printf '%s\n' "$OUT" | grep -q "running on port $USUAL " || fail "the port of another index was used: rc=$RC $OUT"
stop_mine; sleep 0.3

# 9) this index's server is busy and answers only after 12 seconds (its pid file is gone) → waited for, no second server
pointer "$P"; up "$P" busy "$G/index/vault_graph.db" $UV "$P"
serve GRAPHRAG_PORT="$P" GRAPHRAG_PORT_AUTO=1
[ "$RC" -eq 0 ] && [ "$OUT" = "[serve] the search server on port $P is busy — waiting for its answer (a few minutes at most)
[apply] GraphRAG server already healthy on port $P — skip start" ] || fail "a busy server of this index: rc=$RC $OUT"
kept "$P" "busy"; stop_mine; sleep 0.3

# 10) a number that cannot be a port → the usual port, and engine.env is put right — read by hand, or handed on by KM
for bad in 99999 65536 0 08400 123456789012345678901234567890 84x0; do
  pointer "$bad"; serve
  printf '%s\n' "$OUT" | grep -q "running on port $USUAL " || fail "engine.env says $bad: rc=$RC $OUT"
  kept "$USUAL" "engine.env said $bad"; stop_mine; sleep 0.3
done
pointer 99999; serve GRAPHRAG_PORT=99999 GRAPHRAG_PORT_AUTO=1
printf '%s\n' "$OUT" | grep -qxF "GRAPHRAG_PORT=99999 is not a port number — using $USUAL" && printf '%s\n' "$OUT" | grep -q "running on port $USUAL " || fail "asked for 99999: rc=$RC $OUT"
kept "$USUAL" "asked for 99999"; stop_mine; sleep 0.3
pointer "$P"; serve GRAPHRAG_PORT=x
printf '%s\n' "$OUT" | grep -q "running on port $P " || fail "asked for x: not the port of this index: rc=$RC $OUT"
kept "$P" "asked for x"; stop_mine; sleep 0.3

# 11) this index's server loads its models and nobody can see which index it has open → left alone, the next port
pointer "$P"; UNSEEN=1 READY=5 up "$P" warming "$G/index/vault_graph.db"; OTHER=$LAST; serve GRAPHRAG_PORT="$P" GRAPHRAG_PORT_AUTO=1
moved "$P" $((P + 1)) "loading, unseen"; alive "$OTHER" "the server nobody can see into"; kept $((P + 1)) "loading, unseen"; stop_mine; sleep 0.3

# 12) the server of another index loads its models → a different program
pointer "$P"; READY=5 up "$P" warming "$T/other/vault_graph.db" $UV "$P"; OTHER=$LAST; serve GRAPHRAG_PORT="$P" GRAPHRAG_PORT_AUTO=1
moved "$P" $((P + 1)) "another index, loading"; alive "$OTHER" "the loading server of the other index"; kept $((P + 1)) "another index, loading"
stop_mine; sleep 0.3

# 13) the same on the next port, and it never gets ready → left alone, the port after it is taken
pointer "$P"; up "$P" plain; up $((P + 1)) warming "$T/other/vault_graph.db" $UV $((P + 1)); OTHER=$LAST; serve GRAPHRAG_PORT="$P" GRAPHRAG_PORT_AUTO=1
moved "$P" $((P + 2)) "never ready"; alive "$OTHER" "the server that never gets ready"; kept $((P + 2)) "never ready"
! printf '%s\n' "$OUT" | grep -q "is busy" || fail "never ready: called busy: $OUT"
stop_mine; sleep 0.3

# 14) a search server without an index, and older ones on another index that do not name it → different programs, at once
for kind in no-index nameless first; do
  pointer "$P"; up "$P" $kind "$T/other/vault_graph.db" $UV "$P"; OTHER=$LAST; serve GRAPHRAG_PORT="$P" GRAPHRAG_PORT_AUTO=1
  moved "$P" $((P + 1)) "$kind, another index"; alive "$OTHER" "the other search server ($kind)"; kept $((P + 1)) "$kind, another index"
  stop_mine; sleep 0.3
done

# 15) without the switch, engine.env says 99999: the usual port is written there only when this index's server is the one on it;
# another index's server is left as it is and nothing is started
pointer 99999; cp "$G/engine.env" "$T/before"; up "$USUAL" engine "$T/other/vault_graph.db"; serve
[ "$RC" -eq 7 ] && ! printf '%s\n' "$OUT" | grep -q "healthy\|running" && cmp -s "$G/engine.env" "$T/before" || fail "the port of another index's server was written: rc=$RC $OUT $(cat "$G/engine.env")"
stop_mine; sleep 0.3; up "$USUAL" engine "$G/index/vault_graph.db"; serve
[ "$RC" -eq 0 ] || fail "this index's server on the usual port: rc=$RC $OUT"
kept "$USUAL" "this index's server on the usual port"; stop_mine; sleep 0.3

# 16) this index's server stops at the very moment it is asked → started again on the same port
pointer "$P"; up "$P" closing; serve GRAPHRAG_PORT="$P" GRAPHRAG_PORT_AUTO=1
[ "$RC" -eq 0 ] && printf '%s\n' "$OUT" | grep -q "running on port $P " || fail "closing: rc=$RC $OUT"
kept "$P" "closing"
echo PASS
