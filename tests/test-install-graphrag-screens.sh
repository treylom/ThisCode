#!/usr/bin/env bash
# When nothing is wrong, install-graphrag.sh shows and asks for the same things as ThisCode 1.6.0 did — letter for letter.
# tests/install-graphrag-screens-1.6.0.txt was written by this file from the 1.6.0 script:
#   git show edc6cef:scripts/install-graphrag.sh > /tmp/old.sh; INSTALLER=/tmp/old.sh bash tests/test-install-graphrag-screens.sh --write
# All programs it asks are fakes and HOME is a temporary folder: no port is opened and nothing of this computer is looked at.
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WANT="$REPO_ROOT/tests/install-graphrag-screens-1.6.0.txt"
T="$(cd "$(mktemp -d)" && pwd -P)"
G="$T/home/.cache/thiscode/graphrag"
stop_mine() { [ -f "$T/server" ] && kill "$(cat "$T/server")" 2>/dev/null; rm -f "$T/server" "$T/up"; }
trap 'stop_mine; rm -rf "$T"' EXIT
export T
mkdir -p "$T/bin" "$T/engine/scripts" "$T/engine/vendor/graphrag/scripts" "$T/root"
: > "$T/engine/vendor/graphrag/scripts/requirements.txt"; : > "$T/engine/vendor/graphrag/scripts/search_server.py"
sed -e "s#/dev/nvidia0#$T/root/nvidia0#; s#/sys/bus#$T/root/sys/bus#; s#/usr/lib/wsl#$T/root/wsl#; s#/proc/meminfo#$T/meminfo#" \
  "${INSTALLER:-$REPO_ROOT/scripts/install-graphrag.sh}" > "$T/engine/scripts/install-graphrag.sh"

# The python inside the venv: pip only says what it was asked; the server is a process that "listens" while $T/up is there. Asked
# who is on the port (1.6.1), it says: this server while $T/up is there, another program while $T/stranger is, else nobody. Asked
# about one process (pid:…), it says of the server that it has the index open and listens.
cat > "$T/venv-python" <<'EOF'
#!/bin/bash
case "$*" in
  "-I - pid:$(cat "$T/server" 2>/dev/null):"*) echo "ours $(cat "$T/server")$([ ! -e "$T/up" ] || echo " listens")" ;;
  "-I - "*) if [ -e "$T/up" ]; then echo "ours $(cat "$T/server")"; elif [ -e "$T/stranger" ]; then echo "other -"; else echo "free -"; fi ;;
  "-c import importlib.util"*) [ -e "$T/torch" ]; exit ;;
  "-m pip list") echo "torch 2.16.0"; echo "fastapi 0.115.0"; echo "wheel 1" ;;
  "-m pip "*) echo "<pip: ${*:3}>" ;;
  "-m uvicorn "*) echo "$*" > "$T/started-with"; echo $$ > "$T/server"; touch "$T/up"; trap 'rm -f "$T/up"; exit 0' TERM
    for _ in $(seq 1 1200); do sleep 0.1; done ;;
esac
exit 0
EOF
cat > "$T/bin/python3" <<'EOF'
#!/bin/sh
case "$*" in
  --version) echo "Python 3.14.0" ;;
  "-m venv "*) mkdir -p "$3/bin"; cp "$T/venv-python" "$3/bin/python"; printf '#!/bin/sh\n' > "$3/bin/pip"; chmod +x "$3/bin/python" "$3/bin/pip" ;;
esac
EOF
cat > "$T/bin/uname" <<'EOF'
#!/bin/sh
[ "${1:-}" = -r ] && cat "$T/release" || cat "$T/os"
EOF
cat > "$T/bin/df" <<'EOF'
#!/bin/sh
for a in "$@"; do last="$a"; done
echo "Filesystem 1024-blocks Used Available Capacity Mounted on"
if [ "$last" = /mnt/c ]; then echo "C:\\ 498000000 1 251380224 50% /mnt/c"; else echo "/dev/x 498000000 1 104857600 50% /"; fi
EOF
printf '#!/bin/sh\necho 68719476736\n' > "$T/bin/sysctl"
echo "MemTotal:       67108864 kB" > "$T/meminfo"
printf '#!/bin/sh\n[ -e "$T/up" ] || [ -e "$T/stranger" ]\n' > "$T/bin/nc"
printf '#!/bin/sh\n[ -e "$T/up" ] && echo "{\\"status\\":\\"ok\\"}" || exit 7\n' > "$T/bin/curl"
printf '#!/bin/sh\n[ -e "$T/card" ] && echo "GPU 0: NVIDIA RTX (UUID: x)" || exit 9\n' > "$T/bin/nvidia-smi"
chmod +x "$T/bin"/* "$T/venv-python"

run() {  # run <title> <mode> [VAR=value …] — one command, its screen with folders and process numbers taken out, its exit code
  local title="$1" mode="$2" rc; shift 2
  env -u GRAPHRAG_PORT -u GRAPHRAG_PORT_AUTO -u GRAPHRAG_INDEX_DIR -u GRAPHRAG_DB_PATH HOME="$T/home" PATH="$T/bin:/usr/bin:/bin" \
    CLAUDE_DISCODE_HOME="$T/engine" GRAPHRAG_HEALTH_WAIT=20 "$@" bash "$T/engine/scripts/install-graphrag.sh" "$mode" > "$T/out" 2>&1; rc=$?
  echo "=== $title ($mode)"
  sed -e "s#$T#<T>#g; s#pid=[0-9][0-9]*#pid=<n>#g" "$T/out"
  echo "--- rc=$rc"
}
file() { echo "--- $1"; sed "s#$T#<T>#g" "$2"; }

computer() {  # computer <name> <uname> <release> — a whole life of the engine on it
  stop_mine; rm -rf "$T/home" "$T/torch" "$T/card" "$T/stranger"; mkdir -p "$T/home"
  echo "$2" > "$T/os"; echo "$3" > "$T/release"
  [ "$2" = Darwin ] || touch "$T/card"
  run "$1: before the install" --check
  run "$1: preflight" --preflight
  run "$1: first install" --apply
  file "engine.env" "$G/engine.env"
  touch "$T/torch"; rm -f "$T/card"
  run "$1: install again, torch is there" --apply
  run "$1: start without an index" --serve
  mkdir -p "$G/index"; : > "$G/index/vault_graph.db"
  run "$1: first start, as KM starts it" --serve GRAPHRAG_PORT=8400 GRAPHRAG_PORT_AUTO=1 GRAPHRAG_INDEX_DIR="$G/index" GRAPHRAG_DB_PATH="$G/index/vault_graph.db"
  file "started with" "$T/started-with"
  run "$1: check while it runs" --check
  run "$1: started again" --serve
  rm -f "$G/run/graphrag.pid"
  run "$1: already running, no pid file" --serve
  run "$1: install again while it runs" --apply
  file "engine.env" "$G/engine.env"
  stop_mine; touch "$T/stranger"
  run "$1: another program on the port, without the switch" --serve
}
{ computer Mac Darwin 27.0.0; computer Linux Linux 7.0.0-14-generic; computer WSL Linux 6.6.87.2-microsoft-standard-WSL2; } > "$T/screens"

if [ "${1:-}" = --write ]; then cp "$T/screens" "$WANT"; echo "written: $WANT"; exit 0; fi
if diff -u "$WANT" "$T/screens" > "$T/diff"; then echo "PASS"; else echo "FAIL: the screens differ from 1.6.0:"; cat "$T/diff"; exit 1; fi
