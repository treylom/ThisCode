#!/usr/bin/env bash
# install-graphrag.sh — thiscode v2.3
# GraphRAG FastAPI server (port 8400) — optional local engine for km Tier 1
# v2.3: v2.1.1 backbone + bundled vendor/graphrag/ source path
#       venv 위치 = ~/.cache/thiscode/graphrag/venv (writable home cache)
# source: thiscode/vendor/graphrag/ (bundled GraphRAG source snapshot)
# RRF 가중치: α=0.3 (Dense) / β=0.4 (Sparse) / γ=0.15 (Decomposed) / δ=0.15 (Entity)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLAUDE_DISCODE_HOME="${CLAUDE_DISCODE_HOME:-$(cd "$SCRIPT_DIR/.." && pwd)}"
GRAPHRAG_VENDOR="$CLAUDE_DISCODE_HOME/vendor/graphrag"
GRAPHRAG_HOME="${HOME}/.cache/thiscode/graphrag"
GRAPHRAG_VENV="$GRAPHRAG_HOME/venv"
GRAPHRAG_RUN="$GRAPHRAG_HOME/run"
# KM 2.0.2: the index lives next to the venv; KM's tofugraph.sh finds the engine through ENGINE_ENV.
GRAPHRAG_INDEX="${GRAPHRAG_INDEX_DIR:-$GRAPHRAG_HOME/index}"
GRAPHRAG_DB="${GRAPHRAG_DB_PATH:-$GRAPHRAG_INDEX/vault_graph.db}"
ENGINE_ENV="$GRAPHRAG_HOME/engine.env"
ENTRY_MODULE="search_server:app"
# The port of this index: the one asked for, else the one it was last started on, else 8400.
is_port() { case "$1" in ''|0*|*[!0-9]*|??????*) return 1 ;; esac; [ "$1" -le 65535 ]; }
NEW_PORT=0   # 1 = the number in engine.env has to change once the server is up
STORED=""    # the usable number engine.env has for this very index
own_pointer() {  # engine.env is the one of this very index
  local stored; stored="$(sed -n 's/^GRAPHRAG_DB_PATH=//p' "$ENGINE_ENV" 2>/dev/null | tail -n 1)"
  [ "$stored" = "$GRAPHRAG_DB" ] || [ "$stored" -ef "$GRAPHRAG_DB" ]
}
if own_pointer; then
  STORED="$(sed -n 's/^GRAPHRAG_PORT=//p' "$ENGINE_ENV" | tail -n 1)"
  is_port "$STORED" || { STORED=""; NEW_PORT=1; }
fi
PORT="${GRAPHRAG_PORT:-}"
if ! is_port "$PORT"; then
  ASKED="$PORT"; PORT="${STORED:-8400}"
  [ -z "$ASKED" ] || echo "GRAPHRAG_PORT=$ASKED is not a port number — using $PORT" >&2
fi

usage() {
  cat <<EOF >&2
Usage: $0 [--check | --apply | --serve | --preflight]
  --check      (default) health probe + venv/requirements report
  --apply      preflight → venv → pip install → engine.env → uvicorn nohup (only once an index exists)
  --serve      (re)start the server this script started, on the built index (after: tofugraph.sh build)
  --preflight  preflight only (Python / disk / port / bundled source)
env: GRAPHRAG_PORT (8400) · GRAPHRAG_PORT_AUTO (1 = another port when a different program uses this one) · GRAPHRAG_VAULT_PATH · GRAPHRAG_INDEX_DIR · GRAPHRAG_DB_PATH ·
     GRAPHRAG_EMBED_MODEL · GRAPHRAG_RERANKER_MODEL (unset = public defaults) ·
     GRAPHRAG_PREFETCH_KURE (1 = fetch KURE-Reranker-nano for deep-search step rerank) · GRAPHRAG_KM_RERANKER_MODEL
EOF
}

MODE=check
case "${1:-}" in
  --check)     MODE=check ;;
  --apply)     MODE=apply ;;
  --serve)     MODE=serve ;;
  --preflight) MODE=preflight ;;
  -h|--help)   usage; exit 0 ;;
  "")          MODE=check ;;
  *)           echo "unknown arg: $1" >&2; usage; exit 2 ;;
esac

# Who is on a port of this computer? <who> <the process that listens there, - when that cannot be told> [no-index | names-it]
#   free · ours (this search server on this very index) · search (a search server on another index, one without an index, or one
#   that cannot be told) · other (any other program) · unknown (nobody could look)
# ours needs one proof: the process that listens there has this very index open — a search server opens its index before it listens
# and keeps it open. What /ready says is not enough: behind a forwarded port it can be another computer's. Everything this script
# says, writes or stops rests on it. It asks 127.0.0.1 only and stops nothing.
#   who_is_on <port>
#   who_is_on pid:<process>:<port> → ours when that process has this index open, and «listens» when it is one that listens there
who_is_on() {
  local py="$GRAPHRAG_VENV/bin/python"
  [ -x "$py" ] || py="$(command -v python3)" || { echo "unknown -"; return 0; }
  "$py" -I - "$1" "$GRAPHRAG_DB" "$MODE" <<'PY' || echo "unknown -"
import http.client, json, os, re, shutil, socket, struct, subprocess, sys, threading, time, unicodedata
target, db, mode = sys.argv[1:4]

def run(*command):
    try:
        return subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=10, env=dict(os.environ, LC_ALL="en_US.UTF-8")).stdout
    except (OSError, subprocess.SubprocessError):
        return ""

LSOF = shutil.which("lsof") or "/usr/sbin/lsof"
LINUX = os.path.isdir("/proc/self/fd")

def fds(pid):
    try:
        return ["/proc/%s/fd/%s" % (pid, fd) for fd in os.listdir("/proc/%s/fd" % pid)]
    except OSError:
        return []

def same_index(path):
    try:
        return os.path.samefile(path, db)
    except OSError:
        return os.path.realpath(path) == os.path.realpath(db)

def has_index_open(pids):
    """Every one of them has it open: this file, or the one that was there before the index was deleted and built again."""
    same = lambda name: unicodedata.normalize("NFC", name) == unicodedata.normalize("NFC", os.path.realpath(db))
    if LINUX:
        def opened(pid, fd):
            try:
                if os.stat(fd).st_nlink:
                    return os.path.samefile(fd, db)
                here = os.readlink("/proc/self/ns/mnt") == os.readlink("/proc/%s/ns/mnt" % pid)  # not a container, whose paths are its own
                return here and same(re.sub(r" \(deleted\)$", "", os.readlink(fd)))
            except OSError:
                return False
        return all(any(opened(pid, fd) for fd in fds(pid)) for pid in pids)
    if set(pids) <= set(run(LSOF, "-t", "-a", "-p", ",".join(pids), "--", db).split()):
        return True
    return all(any(line[:1] == "n" and same(line[1:]) for line in run(LSOF, "-nP", "-p", pid, "-Fn").splitlines()) for pid in pids)

pid, port = target.split(":")[1:] if target.startswith("pid:") else ("", target)
port = int(port)

def listeners():
    """The processes a call to 127.0.0.1:port reaches; empty when it cannot be told."""
    exact, every = set(), set()  # listening on 127.0.0.1 itself comes before listening on every address
    if not LINUX:
        pid = ""
        for line in run(LSOF, "-nP", "-iTCP:%d" % port, "-sTCP:LISTEN", "-Fpn").splitlines():
            if line[:1] == "p":
                pid = line[1:]
            elif line == "n127.0.0.1:%d" % port:
                exact.add(pid)
            elif line == "n*:%d" % port:
                every.add(pid)
        return exact or every
    here = "%08X" % struct.unpack("=I", socket.inet_aton("127.0.0.1"))
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name) as f:
                rows = [line.split() for line in f][1:]
        except OSError:
            continue
        for row in rows:
            address, _, number = row[1].partition(":")
            if row[3] == "0A" and int(number, 16) == port:
                if address.endswith(here):
                    exact.add("socket:[%s]" % row[9])
                elif not address.strip("0"):
                    every.add("socket:[%s]" % row[9])
    wanted, seen, found = exact or every, set(), set()
    for pid in filter(str.isdigit, os.listdir("/proc") if wanted else ()):
        for fd in fds(pid):
            try:
                name = os.readlink(fd)
            except OSError:
                continue
            if name in wanted:
                seen.add(name)
                found.add(pid)
    return found if seen == wanted else set()

def started_on_another(pid):
    """A server that has no index open: was it started on another index? Since 1.6.0 its environment names the index. True also when that cannot be read."""
    if LINUX:
        try:
            with open("/proc/%s/environ" % pid, errors="replace") as f:
                names = ["".join(x.split("=", 1)[1:]) for x in f.read().split("\0") if x.startswith("GRAPHRAG_DB_PATH=")]
        except OSError:
            return True
    else:
        text = run("ps", "-wwE", "-o", "command=", "-p", pid)
        if " PATH=" not in text and " HOME=" not in text:
            return True
        names = re.findall(r" GRAPHRAG_DB_PATH=(.*?)(?= [A-Za-z_]\w*=|$)", text.strip())
    return not all(os.path.isabs(name) and same_index(name) for name in names)

if pid:
    print("ours" if has_index_open([pid]) else "unknown", pid, *["listens"] * (pid in listeners()))
    sys.exit()

def busy():
    print("[%s] the search server on port %d is busy — waiting for its answer (a few minutes at most)" % (mode, port), file=sys.stderr, flush=True)

def answer(path, patience):
    end = None
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=patience)
        c.connect()
        end = threading.Timer(patience, c.sock.shutdown, [socket.SHUT_RDWR])  # the whole answer, not each piece of it
        end.daemon = True
        end.start()
        c.request("GET", path)
        r = c.getresponse()
        d = json.loads(r.read(1000000)) if r.status in (200, 503) else {}
    except Exception:
        return {}
    finally:
        if end:
            end.cancel()
    return d if isinstance(d, dict) else {}

def nobody():  # free · other = taken, but no calls are answered · None = somebody takes calls
    try:
        socket.create_connection(("127.0.0.1", port), 3).close()
        return None
    except ConnectionResetError:  # somebody is there and takes no more calls
        return "other"
    except OSError:
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as uvicorn does: a server that has just stopped does not count
        try:
            s.bind(("127.0.0.1", port))
            return "free"
        except OSError:
            return "other"

def look():
    """(who, the listening processes it was told from, what else its /ready says) · None = they changed meanwhile."""
    there = listeners()
    # A GraphRAG server at work can take a minute to answer: wait for it when the process that listens is one.
    search = any(re.search(r"uvicorn .*search_server:app", run("ps", "-ww", "-o", "command=", "-p", pid)) for pid in there)
    patience = 120 if search else 10
    late = threading.Timer(10, busy)
    late.daemon = True
    if search:
        late.start()
    health = {}
    gone = nobody()
    if not gone:
        health = answer("/health", patience)
        if not health:  # it may have been closing just then
            time.sleep(1)
            gone = nobody()
    if gone:
        return gone, there, ""
    who, more = "search" if search and not health else "other", ""
    if health.get("status") == "ok" and isinstance(health.get("models_ready"), bool):
        ready = answer("/ready", patience)  # it can only say that it is another index's; while it loads its models not even that
        named, why = str(ready.get("db_path") or ""), ready.get("detail")
        there = there or listeners()
        ours = bool(there) and has_index_open(there) and (not os.path.isabs(named) or same_index(named))
        who = "ours" if ours else "search"
        if isinstance(why, dict) and why.get("reason") == "db_not_ready":
            more = "" if any(map(started_on_another, there)) else "no-index"
        elif os.path.isabs(named) and same_index(named):
            more = "names-it"
    late.cancel()
    return (who, there, "" if who == "ours" else more) if listeners() == there else None

who, pids, more = look() or look() or ("search", set(), "")
print(who, *(pids if len(pids) == 1 else ["-"]), *more.split())
PY
}

preflight() {
  local fail=0
  echo "[preflight] Python 3.10+ check..."
  # v2.3.2: regex 안 3.9 false pass 정정 — sys.version_info tuple compare 사용
  if ! python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>/dev/null; then
    echo "  ✗ Python 3.10+ 필요 (vendored code uses 3.10 syntax: Path | str)" >&2; fail=1
  else
    echo "  ✓ $(python3 --version 2>&1)"
  fi
  echo "[preflight] disk 5GB+ check..."
  local free_kb free_gb
  free_kb=$(df -k "$HOME" 2>/dev/null | tail -n 1 | awk '{print $4}')
  free_gb=$(( ${free_kb:-0} / 1024 / 1024 ))
  if [ "$free_gb" -lt 5 ]; then
    echo "  ✗ disk 5GB+ 필요 (현재 ${free_gb}GB)" >&2; fail=1
  else
    echo "  ✓ ${free_gb}GB free"
  fi
  # Inside WSL that number is the virtual disk's, which can be far larger than what is left on the PC. The virtual disk is
  # on C: unless it was moved, so C: is looked at too — a warning only, never a stop, and nothing is said when there is room.
  case "$(uname -r)" in *[Mm]icrosoft*)
    local c_kb
    c_kb=$(df -Pk /mnt/c 2>/dev/null | awk 'NR == 2 && $NF == "/mnt/c" {print $4}') || c_kb=""
    case "$c_kb" in
      ''|*[!0-9]*) echo "  ⚠ WSL: the number above is the virtual disk's. What is left on the Windows drive could not be read — check it in Windows" >&2 ;;
      *) if [ $(( c_kb / 1024 / 1024 )) -lt 5 ]; then
           echo "  ⚠ WSL: only $(( c_kb / 1024 / 1024 ))GB free on Windows C: (5GB+ needed). The number above is the virtual disk's; unless you moved WSL to another drive, free some space on C: first" >&2
         fi ;;
    esac ;;
  esac
  echo "[preflight] RAM check (optional local GraphRAG server = memory-heavy)..."
  local ram_gb=0
  if [ "$(uname)" = "Darwin" ]; then
    ram_gb=$(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1024 / 1024 / 1024 ))
  else
    ram_gb=$(( $(awk '/MemTotal/{print $2}' /proc/meminfo 2>/dev/null || echo 0) / 1024 / 1024 ))
  fi
  if [ "${ram_gb:-0}" -lt 8 ]; then
    echo "  ⚠ RAM ${ram_gb}GB < 8GB 권장. GraphRAG(Dense embedding + FastAPI + index)는 메모리 과다 — 저사양에서 thrash 위험." >&2
    echo "    → 권고: GraphRAG 미사용, Obsidian CLI(km Tier 2 when configured) 사용: bash scripts/install-obsidian-cli.sh (로컬 전문 검색으로 시작)" >&2
    echo "    → 그래도 설치 강행: GRAPHRAG_FORCE=1 $0 --apply" >&2
    if [ "$MODE" = "apply" ] && [ "${GRAPHRAG_FORCE:-0}" != "1" ]; then
      echo "  ✗ RAM 부족 — apply 중단 (Obsidian CLI 권고. override: GRAPHRAG_FORCE=1)" >&2; fail=1
    fi
  else
    echo "  ✓ RAM ${ram_gb}GB"
  fi
  echo "[preflight] port $PORT check..."
  if nc -z localhost "$PORT" 2>/dev/null; then
    echo "  ⚠ port $PORT in use (may be existing GraphRAG — apply will skip start)" >&2
  else
    echo "  ✓ port $PORT free"
  fi
  echo "[preflight] bundled GraphRAG source check..."
  if [ ! -d "$GRAPHRAG_VENDOR/scripts" ]; then
    echo "  ✗ vendor/graphrag/scripts/ missing at $GRAPHRAG_VENDOR" >&2; fail=1
  else
    local n
    n=$(find "$GRAPHRAG_VENDOR/scripts" -maxdepth 1 -name "*.py" 2>/dev/null | wc -l | tr -d ' ')
    echo "  ✓ bundled GraphRAG source present ($n Python files)"
  fi
  return $fail
}

if [ "$MODE" = "preflight" ]; then
  preflight
  exit $?
fi

if [ "$MODE" = "check" ]; then
  local_fail=0
  echo "python3: $(command -v python3 2>/dev/null || { echo MISSING; local_fail=1; })"
  if [ -d "$GRAPHRAG_VENDOR/scripts" ]; then
    echo "bundled GraphRAG source: $GRAPHRAG_VENDOR/scripts present"
  else
    echo "bundled GraphRAG source: $GRAPHRAG_VENDOR/scripts MISSING (required)"
    local_fail=1
  fi
  if [ -f "$GRAPHRAG_VENDOR/scripts/requirements.txt" ]; then
    echo "requirements: $GRAPHRAG_VENDOR/scripts/requirements.txt present"
  else
    echo "requirements: $GRAPHRAG_VENDOR/scripts/requirements.txt MISSING (required)"
    local_fail=1
  fi
  echo "venv: $GRAPHRAG_VENV $([ -d "$GRAPHRAG_VENV" ] && echo present || echo 'not yet (run --apply)')"
  case "$(who_is_on "$PORT")" in
    ours*)          echo "GraphRAG server: running on port $PORT" ;;
    search*|other*) echo "GraphRAG server: not running — port $PORT is used by another program, or by a search server that does not say it is on this index" ;;
    *)              echo "GraphRAG server: not running (optional — Tier 1 fall through)" ;;
  esac
  if [ "$local_fail" -eq 0 ]; then
    exit 0
  else
    echo "[--check] required artifact MISSING — run --apply to fix" >&2
    exit 5
  fi
fi

write_engine_env() {
  # Plain KEY=VALUE lines only — KM's tofugraph.sh reads them without running this file.
  # A port somebody else uses is not written: the number this index had stays, or there is none until the server is up.
  local number="$PORT"
  case "$(who_is_on "$PORT")" in
    free*|ours*) ;;
    *) number="$STORED"; [ "$number" = "$PORT" ] || NEW_PORT=1 ;;
  esac
  mkdir -p "$GRAPHRAG_HOME"
  {
    echo "GRAPHRAG_ENGINE_SCRIPTS=$GRAPHRAG_VENDOR/scripts"
    echo "GRAPHRAG_ENGINE_PYTHON=$GRAPHRAG_VENV/bin/python"
    echo "GRAPHRAG_INSTALLER=$SCRIPT_DIR/install-graphrag.sh"
    echo "GRAPHRAG_DB_PATH=$GRAPHRAG_DB"
    echo "GRAPHRAG_INDEX_DIR=$GRAPHRAG_INDEX"
    [ -z "$number" ] || echo "GRAPHRAG_PORT=$number"
  } > "$ENGINE_ENV.tmp" && mv "$ENGINE_ENV.tmp" "$ENGINE_ENV"
  echo "[apply] engine pointer: $ENGINE_ENV"
  [ -n "$number" ] || echo "[apply] port $PORT is in use — engine.env gets a port when the server is started"
}

PIDFILE="$GRAPHRAG_RUN/graphrag.pid"

if [ "$MODE" = "apply" ]; then
# MODE=apply — install part
if ! command -v python3 >/dev/null; then
  echo "python3 missing — install python3 first" >&2
  exit 4
fi

preflight || { echo "[apply] preflight FAILED — fix issues above" >&2; exit 1; }

if [ ! -d "$GRAPHRAG_VENDOR/scripts" ]; then
  echo "vendor/graphrag/scripts/ missing — thiscode repo corrupted?" >&2
  echo "  Expected: $GRAPHRAG_VENDOR/scripts/ (bundled in thiscode)" >&2
  exit 5
fi

mkdir -p "$GRAPHRAG_RUN"

# v2.3.2: flock — concurrent --apply 안 race condition 차단 (codex Axis B CRITICAL)
LOCK="$GRAPHRAG_RUN/install.lock"
PIDFILE="$GRAPHRAG_RUN/graphrag.pid"
exec 9>"$LOCK"
if command -v flock >/dev/null 2>&1; then
  flock -n 9 || { echo "[apply] another GraphRAG install is running (flock $LOCK)" >&2; exit 7; }
fi

# Ubuntu and Debian ship python3 without ensurepip: it is in the python3-venv package, which needs an administrator
# password. There the venv is made without pip and pip's own installer puts pip into it. Nothing outside the venv changes.
# When that does not work, the half-made venv is removed and python3 itself says which package to install, as before.
GET_PIP_URL="https://bootstrap.pypa.io/get-pip.py"
make_venv() {
  if python3 -c "import ensurepip" >/dev/null 2>&1; then
    python3 -m venv "$GRAPHRAG_VENV"
    return
  fi
  echo "[apply] this python3 has no ensurepip — downloading pip's installer from $GET_PIP_URL (it then downloads pip from PyPI, into $GRAPHRAG_VENV only)"
  if python3 -m venv --without-pip "$GRAPHRAG_VENV" &&
     curl -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 10 --max-time 120 --retry 2 \
       -o "$GRAPHRAG_VENV/get-pip.py" "$GET_PIP_URL" &&
     "$GRAPHRAG_VENV/bin/python" "$GRAPHRAG_VENV/get-pip.py" && [ -x "$GRAPHRAG_VENV/bin/pip" ]; then
    rm -f "$GRAPHRAG_VENV/get-pip.py"
    return
  fi
  echo "[apply] pip could not be put into the venv that way — what to install instead:" >&2
  rm -rf "$GRAPHRAG_VENV"
  python3 -m venv "$GRAPHRAG_VENV" || { rm -rf "$GRAPHRAG_VENV"; exit 1; }
}

# v2.3.2.2: venv in-place create (atomic rename 제거 — broken venv 차단)
# venv internal pyvenv.cfg + symlinks 안 absolute path hardcoded → mv 후 broken.
# corrupt venv 안 idempotency = rm -rf + 재create.
if [ ! -x "$GRAPHRAG_VENV/bin/python" ] || [ ! -x "$GRAPHRAG_VENV/bin/pip" ]; then
  echo "[apply] (re)creating venv at $GRAPHRAG_VENV (in-place)..."
  rm -rf "$GRAPHRAG_VENV"
  make_venv
fi
# On Linux the usual torch brings NVIDIA's graphics-card packages, several GB, also to a computer without such a card.
# There the CPU build is put in first and the requirements then find torch already there. A sign of a card without its
# driver counts as a card. torch comes without its dependencies: the requirements step takes those from PyPI, as always.
CPU_TORCH_URL="https://download.pytorch.org/whl/cpu"
nvidia_card() {
  local smi vendor
  for smi in nvidia-smi /usr/lib/wsl/lib/nvidia-smi; do
    case "$("$smi" -L 2>/dev/null || true)" in *"GPU "*) return 0 ;; esac
  done
  [ -e /dev/nvidia0 ] && return 0
  for vendor in /sys/bus/pci/devices/*/vendor; do
    case "$(cat "$vendor" 2>/dev/null || true)$(cat "${vendor%vendor}class" 2>/dev/null || true)" in
      0x10de0x03*) return 0 ;;
    esac
  done
  return 1
}
cpu_torch_first() {
  [ "$(uname -s)" = "Linux" ] || return 0
  "$GRAPHRAG_VENV/bin/python" -c "import importlib.util, sys; sys.exit(importlib.util.find_spec('torch') is None)" && return 0
  nvidia_card && return 0
  echo "[apply] no NVIDIA graphics card here — installing the CPU build of torch (the usual one adds several GB for that card)"
  "$GRAPHRAG_VENV/bin/python" -m pip install --retries 3 --timeout 60 --no-deps --index-url "$CPU_TORCH_URL" "torch>=2.2" ||
    echo "[apply] ⚠ the CPU build could not be installed — going on with the usual torch (several GB)" >&2
}

echo "[apply] pip install requirements (verbose for debug)..."
# v2.3.2.1: --quiet 제거 — silent fail 차단 (CI 안 networkx import fail mystery 검증)
"$GRAPHRAG_VENV/bin/python" -m pip install --upgrade pip
cpu_torch_first
"$GRAPHRAG_VENV/bin/python" -m pip install --retries 3 --timeout 60 -r "$GRAPHRAG_VENDOR/scripts/requirements.txt"
echo "[apply] pip install complete — verifying installed packages..."
"$GRAPHRAG_VENV/bin/python" -m pip list 2>&1 | grep -iE "networkx|community|louvain|fastapi|uvicorn|numpy|httpx|pyyaml|sentence|torch" || true
write_engine_env
# KM 2.0.2: the deep-search step rerank (POST /api/rerank) needs KURE-Reranker-nano in the local model cache — the
# server never downloads it by itself (no cache = snapshot_id null = S2 skipped; search itself still works).
# Fetch it once here (~0.6GB). Off: GRAPHRAG_PREFETCH_KURE=0 · offline (HF_HUB_OFFLINE=1) = cache check only.
if [ "${GRAPHRAG_PREFETCH_KURE:-1}" = "1" ]; then
  if "$GRAPHRAG_VENV/bin/python" -c "from huggingface_hub import snapshot_download; snapshot_download('nlpai-lab/KURE-Reranker-nano')" >/dev/null 2>&1; then
    echo "[apply] ✓ KURE-Reranker-nano in model cache — deep-search step rerank available"
  else
    echo "[apply] ⚠ KURE-Reranker-nano not in model cache — /api/rerank off, deep search runs without S2 (search still works)" >&2
    echo "        fix: rerun with network, or set GRAPHRAG_KM_RERANKER_MODEL=<local KURE folder> before --serve" >&2
  fi
fi
if [ ! -f "$GRAPHRAG_DB" ]; then
  echo "[apply] ✓ engine installed — no index yet at $GRAPHRAG_DB (server not started)"
  echo "  next: tofugraph.sh build   (KM · builds the index here)"
  echo "        $0 --serve           (starts the server on that index)"
  exit 0
fi
fi  # MODE=apply install part

# MODE=apply (index present) | MODE=serve — server start part
if [ ! -x "$GRAPHRAG_VENV/bin/python" ]; then
  echo "[serve] venv missing at $GRAPHRAG_VENV — run $0 --apply first" >&2
  exit 4
fi
if [ ! -f "$GRAPHRAG_DB" ]; then
  echo "[serve] no index at $GRAPHRAG_DB — run tofugraph.sh build first" >&2
  exit 5
fi
mkdir -p "$GRAPHRAG_RUN" "$GRAPHRAG_HOME/logs"
# Nothing was started, and whoever has the port was left alone. $1 = search or other, as who_is_on says it.
not_started() {
  [ "$MODE" != "apply" ] || echo "[apply] the engine is installed; only the server was not started:" >&2
  if [ "$1" = "search" ]; then
    echo "[$MODE] port $PORT is used by a search server of another index (or one that does not say which) — it was left as it is and nothing was started" >&2
    echo "  Another port: GRAPHRAG_PORT=<number> $0 --serve" >&2
  else
    echo "[apply] port $PORT is occupied but /health is not GraphRAG" >&2
    echo "  Manual: 본 port 사용 process 확인 + cleanup 의무" >&2
  fi
  exit 7
}

# GRAPHRAG_PORT_AUTO=1 (KM 2.0.6 sets it): when somebody else uses the port, leave them alone and take the next free one.
# Without it the start stops, as before — an older KM would not know the new port.
next_port() {
  local next
  for next in $(seq $((PORT + 1)) $((PORT + 50))); do
    is_port "$next" || break
    case "$(who_is_on "$next")" in
      free*) echo "[$MODE] port $PORT is used by another program, which was left as it is — starting on port $next instead" ;;
      ours*) ;;
      *) continue ;;
    esac
    PORT="$next"; NEW_PORT=1
    return 0
  done
  return 1
}

# --serve restarts only a server of this engine on this index: the one its pid file names, or, when the pid file has gone to another
# index's since, the one that listens on this port. Never another process.
if [ "$MODE" = "serve" ] && [ -f "$PIDFILE" ]; then
  OLD_PID="$(cat "$PIDFILE" 2>/dev/null || true)"; OLD_PORT=""
  # A stale pid file can name a pid the system has since given to another program: stop it only when its
  # command line is still this GraphRAG server (uvicorn on this engine's scripts folder) and it is on this index.
  engine_server() {
    local command; command="$(ps -ww -o command= -p "$1" 2>/dev/null || true)"
    OLD_PORT="$(printf '%s\n' "$command" | sed -n 's/.* --port \([0-9][0-9]*\).*/\1/p')"
    case "$command" in *uvicorn*"--app-dir $GRAPHRAG_VENDOR/scripts"*) return 0 ;; esac
    [ -z "$command" ] || echo "[serve] pid file names pid=$1, which is not this GraphRAG server — left running"
    return 1
  }
  # It is the very process that listens on its port, and it has the index open, or says that it serves this path (the index was moved
  # away and built again) or no index at all (before 1.6.0 --apply started it before there was one). With the index open but not seen
  # to listen it is starting, stopping, or cannot be told: then it is not stopped, and no second one is started next to it.
  on_this_index() {
    case "$(who_is_on "pid:$1:${OLD_PORT:-0}")" in
      "ours $1 listens") return 0 ;;
      "ours $1")
        echo "[serve] pid=$1 has this index open, but it cannot be seen that it listens on port ${OLD_PORT:-?} (it may be starting or stopping) — it was left as it is and nothing was started" >&2
        echo "  Try again in a minute. If it says the same then, restart the computer" >&2
        exit 7 ;;
    esac
    [ -n "$OLD_PORT" ] || return 1
    case "$(who_is_on "$OLD_PORT")" in "search $1 no-index"|"search $1 names-it") return 0 ;; esac
    return 1
  }
  KEEP_PIDFILE=0
  if [ -z "$OLD_PID" ] || ! engine_server "$OLD_PID"; then
    OLD_PID=""
  elif ! on_this_index "$OLD_PID"; then
    echo "[serve] pid=$OLD_PID is the search server of another index (or does not say which) — left running"
    # This index's own server may have been started before that one: then it is the one on this port.
    KEEP_PIDFILE=1; OLD_PID="$(who_is_on "$PORT")"
    case "$OLD_PID" in "ours -") OLD_PID="" ;; ours*) OLD_PID="${OLD_PID#ours }"; engine_server "$OLD_PID" >/dev/null || OLD_PID="" ;; *) OLD_PID="" ;; esac
  fi
  if [ -n "$OLD_PID" ]; then
    # Somebody else has the port it has to go to, and no other may be taken or is free: then the server that runs is not stopped for nothing.
    if [ "$OLD_PORT" != "$PORT" ]; then
      ON="$(who_is_on "$PORT")"
      case "$ON" in
        free*|ours*) ;;
        *) if [ "${GRAPHRAG_PORT_AUTO:-0}" != "1" ] || ! (next_port >/dev/null); then not_started "${ON%% *}"; fi ;;
      esac
    fi
    echo "[serve] stopping previous server pid=$OLD_PID"
    kill "$OLD_PID" 2>/dev/null || true
    STOP_WAIT=120; WAITED=0
    while ps -o stat= -p "$OLD_PID" 2>/dev/null | grep -q '^[^Z]'; do  # Z = it has ended and nobody has collected it
      [ "$WAITED" != 10 ] || echo "[serve] it is still stopping — waiting for it (two minutes at most)"
      if [ "$WAITED" -ge "$STOP_WAIT" ]; then
        echo "[serve] ⚠ pid=$OLD_PID was told to stop and still runs — try again in a minute" >&2
        exit 6
      fi
      sleep 1; WAITED=$((WAITED + 1))
    done
  fi
  [ "$KEEP_PIDFILE" = 1 ] || rm -f "$PIDFILE"
fi

# The next start and KM read the port from engine.env. Only the pointer of this very index is changed.
keep_port() {
  own_pointer || return 0
  { grep -v '^GRAPHRAG_PORT=' "$ENGINE_ENV"; echo "GRAPHRAG_PORT=$PORT"; } > "$ENGINE_ENV.tmp" && mv "$ENGINE_ENV.tmp" "$ENGINE_ENV"
}
# v2.3.2: cleanup trap — failed health 시 orphan uvicorn 방지
STARTED_PID=""
cleanup() {
  if [ -n "$STARTED_PID" ] && kill -0 "$STARTED_PID" 2>/dev/null; then
    kill "$STARTED_PID" 2>/dev/null || true
    sleep 1
    kill -9 "$STARTED_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

start_server() {  # 0 = it is up · 1 = it ended by itself, for one when somebody else took the port meanwhile
  echo "[$MODE] starting GraphRAG server (uvicorn, background) on $GRAPHRAG_DB ..."
  # KM 2.0.2: point the server at the built index (its own defaults look under the repo's .team-os/).
  GRAPHRAG_DB_PATH="$GRAPHRAG_DB" GRAPHRAG_INDEX_DIR="$GRAPHRAG_INDEX" \
  GRAPHRAG_VAULT_PATH="${GRAPHRAG_VAULT_PATH:-}" GRAPHRAG_QUERY_LOG_DIR="$GRAPHRAG_HOME/logs" \
  GRAPHRAG_EMBED_WORKER_STATUS="$GRAPHRAG_HOME/index-generations/status.json" \
  nohup "$GRAPHRAG_VENV/bin/python" -m uvicorn --app-dir "$GRAPHRAG_VENDOR/scripts" "$ENTRY_MODULE" \
    --host 127.0.0.1 --port "$PORT" >"$GRAPHRAG_RUN/graphrag.log" 2>&1 &
  STARTED_PID=$!
  PID=$STARTED_PID
  WAIT_S="${GRAPHRAG_HEALTH_WAIT:-60}"
  echo "[$MODE] pid=$PID — waiting for health (${WAIT_S}s)..."
  local on
  for _ in $(seq 1 "$WAIT_S"); do
    sleep 1
    if ! kill -0 "$PID" 2>/dev/null; then STARTED_PID=""; return 1; fi
    curl -fsS --connect-timeout 1 --max-time 10 "http://127.0.0.1:$PORT/health" 2>/dev/null | grep -q ok || continue
    # An answer is not enough, it can be another server's: the process that listens has to be the one started here, on this
    # index. Where that cannot be told, its own log says whether it got the port.
    on="$(who_is_on "$PORT")"
    case "$on" in
      "ours $PID"|"search $PID"|"search $PID "*) return 0 ;;
      "ours -"|"search -"*) if grep -q "Uvicorn running on http://127.0.0.1:$PORT " "$GRAPHRAG_RUN/graphrag.log"; then return 0; fi ;;
    esac
  done
  echo "[$MODE] ⚠ server not responding after ${WAIT_S}s — check $GRAPHRAG_RUN/graphrag.log" >&2
  log_end
  # cleanup trap 안 spawned uvicorn kill (orphan 차단)
  exit 6
}
log_end() {
  echo "[apply] last 5 lines of graphrag.log:" >&2
  tail -n 5 "$GRAPHRAG_RUN/graphrag.log" 2>/dev/null >&2 || true
}

for _ in 1 2 3; do
  ON="$(who_is_on "$PORT")"; ON="${ON%% *}"
  if [ "$ON" != "free" ] && [ "$ON" != "ours" ]; then
    if [ "${GRAPHRAG_PORT_AUTO:-0}" != "1" ] || ! next_port; then not_started "$ON"; fi
    ON="$(who_is_on "$PORT")"; ON="${ON%% *}"
  fi
  case "$ON" in
    ours)
      # v2.3.2: post-lock health probe (concurrent install 안 두 번째 안 already healthy)
      echo "[apply] GraphRAG server already healthy on port $PORT — skip start"
      [ "$NEW_PORT" = 0 ] || keep_port
      exit 0 ;;
    free) ;;
    *) continue ;;
  esac
  if start_server; then
    trap - INT TERM EXIT  # from here on it stays, whatever happens to the files below
    echo "[$MODE] ✓ GraphRAG server running on port $PORT (pid=$PID)"
    echo "$PID" > "$PIDFILE"
    [ "$NEW_PORT" = 0 ] || keep_port
    exit 0
  fi
  case "$(who_is_on "$PORT")" in free*) break ;; esac
done

echo "[$MODE] ⚠ the server ended by itself — check $GRAPHRAG_RUN/graphrag.log" >&2
log_end
exit 6
