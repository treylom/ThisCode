#!/usr/bin/env bash
# ThisCode 1.6.1: inside WSL the preflight warns when little is left on Windows C: — never a stop, and no word when there is room.
# python3, uname, df, nc and sysctl are fakes: nothing of this computer is looked at.
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL: $*"; exit 1; }
export T
mkdir -p "$T/bin" "$T/home" "$T/engine/vendor/graphrag/scripts"
printf '#!/bin/sh\nexit 0\n' > "$T/bin/python3"
printf '#!/bin/sh\nexit 1\n' > "$T/bin/nc"
printf '#!/bin/sh\necho 68719476736\n' > "$T/bin/sysctl"
cat > "$T/bin/uname" <<'EOF'
#!/bin/sh
[ "${1:-}" = -r ] && cat "$T/release" || echo Darwin
EOF
cat > "$T/bin/df" <<'EOF'
#!/bin/sh
for a in "$@"; do last="$a"; done
echo "Filesystem 1024-blocks Used Available Capacity Mounted on"
if [ "$last" = /mnt/c ]; then echo asked >> "$T/asked"; cat "$T/c"; else cat "$T/linux"; fi
EOF
chmod +x "$T/bin"/*
echo '/dev/sdd 1055762868 1 985661440 1% /' > "$T/linux"      # 940GB on the virtual disk

look() {  # look <kernel release> <df line of /mnt/c> → RC, OUT
  echo "$1" > "$T/release"; printf '%s\n' "$2" > "$T/c"; rm -f "$T/asked"
  OUT="$(HOME="$T/home" PATH="$T/bin:/usr/bin:/bin" CLAUDE_DISCODE_HOME="$T/engine" GRAPHRAG_PORT=8498 \
         bash "$REPO_ROOT/scripts/install-graphrag.sh" --preflight 2>&1)"; RC=$?
}
says() { case "$OUT" in *"$1"*) ;; *) fail "$2: $OUT" ;; esac; }
WSL="6.6.87.2-microsoft-standard-WSL2"

look "$WSL" 'C:\ 498000000 446619776 51380224 90% /mnt/c'
[ "$RC" -eq 0 ] || fail "enough room stopped: $OUT"
case "$OUT" in *WSL*) fail "a word about C: although there is room: $OUT" ;; esac
[ -e "$T/asked" ] || fail "C: was not looked at"

look "$WSL" 'C:\ 498000000 495902848 2097152 99% /mnt/c'
says "⚠ WSL: only 2GB free on Windows C:" "a full C: is not said"
[ "$RC" -eq 0 ] || fail "a full C: must warn, not stop: $OUT"

look "$WSL" '/dev/sdd 1055762868 1 985661440 1% /'      # nothing mounted on /mnt/c: df answers for the Linux disk
says "could not be read" "the Linux disk was taken for C:"
[ "$RC" -eq 0 ] || fail "an unread C: must not stop: $OUT"

look "$WSL" ''
says "could not be read" "no answer of df is not said"
[ "$RC" -eq 0 ] || fail "an unread C: must not stop: $OUT"

look "7.0.0-14-generic" 'C:\ 1 1 1 99% /mnt/c'
case "$OUT" in *WSL*) fail "WSL is mentioned outside WSL: $OUT" ;; esac
[ ! -e "$T/asked" ] || fail "/mnt/c was looked at outside WSL"
says "✓ 940GB free" "the usual line changed"
echo PASS
