#!/usr/bin/env bash
# ThisCode 1.6.1: install-graphrag.sh --apply on a python3 without ensurepip (Ubuntu without python3-venv).
# python3, curl, nc and df are fakes and HOME is a temporary folder: nothing is downloaded and nothing of this computer is used.
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL: $*"; exit 1; }
export T
VENV="$T/home/.cache/thiscode/graphrag/venv"
mkdir -p "$T/bin" "$T/home" "$T/engine/vendor/graphrag/scripts"
: > "$T/engine/vendor/graphrag/scripts/requirements.txt"

# The python inside a venv: runs the installer it is given and answers pip only once pip is there.
cat > "$T/venv-python" <<'EOF'
#!/bin/sh
here="$(cd "$(dirname "$0")" && pwd)"
case "$1" in
  *get-pip.py) echo "ran $(cat "$1")" >> "$T/calls"
               [ "$(cat "$1")" = good ] || exit 1
               printf '#!/bin/sh\n' > "$here/pip"; chmod +x "$here/pip" ;;
  -m) [ -x "$here/pip" ] || { echo "No module named pip" >&2; exit 1; }
      echo "pip $*" >> "$T/calls" ;;
esac
exit 0
EOF
cat > "$T/bin/python3" <<'EOF'
#!/bin/sh
make() { mkdir -p "$1/bin"; cp "$T/venv-python" "$1/bin/python"; chmod +x "$1/bin/python"; }
case "$*" in
  "-c import ensurepip") [ -e "$T/ensurepip" ] ;;
  "-c "*) exit 0 ;;
  --version) echo "Python 3.14.0" ;;
  "-m venv --without-pip "*) echo "venv --without-pip" >> "$T/calls"; make "$4" ;;
  "-m venv "*) echo "venv" >> "$T/calls"; make "$3"
    if [ -e "$T/ensurepip" ]; then printf '#!/bin/sh\n' > "$3/bin/pip"; chmod +x "$3/bin/pip"
    else echo "ensurepip is not available. apt install python3.14-venv"; exit 1; fi ;;
esac
EOF
cat > "$T/bin/curl" <<'EOF'
#!/bin/sh
url=""; out=""; prev=""
for a in "$@"; do [ "$prev" = -o ] && out="$a"; case "$a" in http*) url="$a" ;; esac; prev="$a"; done
case "$url" in *get-pip*) ;; *) exit 7 ;; esac
echo "curl $*" >> "$T/calls"
grep -qF "$url" "$T/out" && echo "said first" >> "$T/calls"
[ -e "$T/payload" ] || { printf 'half' > "$out"; exit 22; }
cp "$T/payload" "$out"
EOF
printf '#!/bin/sh\nexit 1\n' > "$T/bin/nc"
printf '#!/bin/sh\necho "Filesystem 1024-blocks Used Available"\necho "x 1 1 99999999"\n' > "$T/bin/df"
chmod +x "$T/bin"/*

apply() {  # → RC, $T/out (screen), $T/calls (what the fakes were asked)
  : > "$T/calls"
  HOME="$T/home" PATH="$T/bin:/usr/bin:/bin:/usr/sbin:/sbin" CLAUDE_DISCODE_HOME="$T/engine" GRAPHRAG_PORT=8498 GRAPHRAG_FORCE=1 \
    GRAPHRAG_PREFETCH_KURE=0 GRAPHRAG_INDEX_DIR="" GRAPHRAG_DB_PATH="" bash "$REPO_ROOT/scripts/install-graphrag.sh" --apply > "$T/out" 2>&1
  RC=$?
}
seen() { grep -qF -- "$1" "$T/calls" || fail "$2: $(cat "$T/calls" "$T/out")"; }
not_seen() { ! grep -qF -- "$1" "$T/calls" || fail "$2: $(cat "$T/calls" "$T/out")"; }
installed() { [ "$RC" -eq 0 ] && grep -q "engine installed" "$T/out" && [ -x "$VENV/bin/pip" ] || fail "$1: rc=$RC $(cat "$T/out")"; }
nothing_left() {
  [ "$RC" -ne 0 ] || fail "$1: rc=0"
  grep -q "apt install python3.14-venv" "$T/out" || fail "$1: what to install is not said: $(cat "$T/out")"
  [ ! -e "$VENV" ] || fail "$1: a half-made venv was left"
  [ ! -e "$T/home/.cache/thiscode/graphrag/engine.env" ] || fail "$1: engine.env written for an engine that is not there"
  not_seen "pip -m pip" "$1: went on to pip"
}

# 1) no ensurepip, the download fails → python3 says what to install, no half-made venv
rm -f "$T/payload"; apply; nothing_left "download failed"
seen "curl" "nothing was tried"

# 2) the file arrives but does not install pip → the same
echo "<html>" > "$T/payload"; apply; nothing_left "a wrong file"
seen "ran <html>" "the file was not run"

# 3) it works: said before the download, https only (redirects too), nothing of the installer left behind
echo good > "$T/payload"; apply; installed "no ensurepip"
seen "venv --without-pip" "venv was not made without pip"
seen "https://bootstrap.pypa.io/get-pip.py" "another address"
seen "--proto =https --proto-redir =https" "https is not enforced"
seen "said first" "the address was not shown before the download"
[ ! -e "$VENV/get-pip.py" ] || fail "get-pip.py left in the venv"
[ -f "$T/home/.cache/thiscode/graphrag/engine.env" ] || fail "no engine.env"

# 4) a venv that is already whole is used as it is
apply; installed "second run"
not_seen "venv" "a whole venv was made again"
not_seen "curl" "downloaded again"

# 5) stopped halfway last time (a python without pip) → made again
rm "$VENV/bin/pip"; echo old > "$VENV/get-pip.py"; apply; installed "after a stopped install"
seen "venv --without-pip" "the half-made venv was kept"

# 6) ensurepip is there → the old way, nothing is downloaded
rm -rf "$VENV"; touch "$T/ensurepip"; apply; installed "with ensurepip"
not_seen "without-pip" "the other way was taken with ensurepip"
not_seen "curl" "something was downloaded with ensurepip"
! grep -q "get-pip" "$T/out" || fail "get-pip is mentioned with ensurepip: $(cat "$T/out")"
echo PASS
