#!/usr/bin/env bash
# ThisCode 1.6.1: on Linux without an NVIDIA card install-graphrag.sh --apply puts in the CPU build of torch first.
# The programs it asks are fakes, HOME is a temporary folder, and the script under test is a copy whose /dev, /sys and /usr/lib/wsl
# are folders of this test: nothing is downloaded and nothing of this computer is looked at.
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL: $*"; exit 1; }
export T
VENV="$T/home/.cache/thiscode/graphrag/venv"
mkdir -p "$T/bin" "$VENV/bin" "$T/engine/vendor/graphrag/scripts" "$T/engine/scripts"
: > "$T/engine/vendor/graphrag/scripts/requirements.txt"
sed -e "s#/dev/nvidia0#$T/root/dev/nvidia0#; s#/sys/bus#$T/root/sys/bus#; s#/usr/lib/wsl#$T/root/wsl#" \
  "$REPO_ROOT/scripts/install-graphrag.sh" > "$T/engine/scripts/install-graphrag.sh"
[ "$(grep -c "$T/root" "$T/engine/scripts/install-graphrag.sh")" -eq 3 ] || fail "the three places a card is looked for were not found in the script"

# The python of the venv: says whether torch is there, writes down every pip call, and puts torch in unless the download "fails".
cat > "$VENV/bin/python" <<'EOF'
#!/bin/sh
case "$*" in
  "-c import importlib.util"*) [ -e "$T/torch" ]; exit ;;
  "-m pip install"*) echo "pip $*" >> "$T/calls"
    case "$*" in *whl/cpu*) [ -e "$T/no-cpu-build" ] && { echo "ERROR: No matching distribution found for torch>=2.2" >&2; exit 1; }
                            touch "$T/torch" ;; esac ;;
esac
exit 0
EOF
printf '#!/bin/sh\n' > "$VENV/bin/pip"
printf '#!/bin/sh\necho "Python 3.14.0"\n' > "$T/bin/python3"
printf '#!/bin/sh\ncat "$T/os"\n' > "$T/bin/uname"
printf '#!/bin/sh\necho 68719476736\n' > "$T/bin/sysctl"
printf '#!/bin/sh\nexit 1\n' > "$T/bin/nc"
printf '#!/bin/sh\nexit 7\n' > "$T/bin/curl"
printf '#!/bin/sh\necho "Filesystem 1024-blocks Used Available"\necho "x 1 1 99999999"\n' > "$T/bin/df"
printf '#!/bin/sh\n[ -e "$T/smi" ] || exit 9\ncat "$T/smi"\n' > "$T/bin/nvidia-smi"
chmod +x "$T/bin"/* "$VENV/bin"/*

apply() {  # apply <Linux|Darwin> → RC, $T/out (screen), $T/calls (pip calls)
  echo "$1" > "$T/os"; : > "$T/calls"
  HOME="$T/home" PATH="$T/bin:/usr/bin:/bin" CLAUDE_DISCODE_HOME="$T/engine" GRAPHRAG_PORT=8498 GRAPHRAG_FORCE=1 \
    GRAPHRAG_PREFETCH_KURE=0 GRAPHRAG_INDEX_DIR="" GRAPHRAG_DB_PATH="" bash "$T/engine/scripts/install-graphrag.sh" --apply > "$T/out" 2>&1
  RC=$?
  [ "$RC" -eq 0 ] && grep -q "engine installed" "$T/out" || fail "$1: rc=$RC $(cat "$T/out")"
  [ "$(grep -c -- "-r .*requirements.txt" "$T/calls")" -eq 1 ] || fail "the requirements step did not run once: $(cat "$T/calls")"
}
as_before() {  # neither a word nor another pip call
  ! grep -q "whl/cpu" "$T/calls" || fail "$1: the CPU build was installed"
  ! grep -qi "torch" "$T/out" || fail "$1: the screen changed: $(cat "$T/out")"
  [ "$(wc -l < "$T/calls")" -eq 2 ] || fail "$1: other pip calls: $(cat "$T/calls")"
}
fresh() { rm -rf "$T/torch" "$T/smi" "$T/no-cpu-build" "$T/root"; mkdir -p "$T/root"; }
pci() {  # pci <name> <vendor> <class>
  mkdir -p "$T/root/sys/bus/pci/devices/$1"; echo "$2" > "$T/root/sys/bus/pci/devices/$1/vendor"; echo "$3" > "$T/root/sys/bus/pci/devices/$1/class"
}

# 1) Linux, no card (an Intel display and an NVIDIA part that is not a display) → the CPU build, before the requirements
fresh; pci 0000:00:02.0 0x8086 0x030000; pci 0000:01:00.1 0x10de 0x040300; apply Linux
grep -q "no NVIDIA graphics card here" "$T/out" || fail "nothing is said: $(cat "$T/out")"
sed -n 2p "$T/calls" | grep -q -- "--no-deps --index-url https://download.pytorch.org/whl/cpu torch>=2.2" || fail "not the CPU build before the requirements: $(cat "$T/calls")"
[ "$(wc -l < "$T/calls")" -eq 3 ] || fail "other pip calls: $(cat "$T/calls")"

# 2) once more: torch is there → as before
apply Linux; as_before "second run"

# 3) the CPU build cannot be had → one line, and the usual way goes on
fresh; touch "$T/no-cpu-build"; apply Linux
grep -q "could not be installed — going on" "$T/out" || fail "the failure is not said: $(cat "$T/out")"

# 4) torch is already there (whichever build) → left alone
fresh; touch "$T/torch"; apply Linux; as_before "torch already there"

# 5) a card, seen in each of the four ways → as before
fresh; echo "GPU 0: NVIDIA GeForce RTX 4070 (UUID: x)" > "$T/smi"; apply Linux; as_before "nvidia-smi"
fresh; mkdir -p "$T/root/wsl/lib"; printf '#!/bin/sh\necho "GPU 0: NVIDIA RTX A2000 (UUID: x)"\n' > "$T/root/wsl/lib/nvidia-smi"
chmod +x "$T/root/wsl/lib/nvidia-smi"; apply Linux; as_before "nvidia-smi of WSL"
fresh; mkdir -p "$T/root/dev"; touch "$T/root/dev/nvidia0"; apply Linux; as_before "/dev/nvidia0"
fresh; pci 0000:01:00.0 0x10de 0x030200; apply Linux; as_before "a card without its driver"

# 6) nvidia-smi is there but sees no card → the CPU build
fresh; echo "No devices were found" > "$T/smi"; apply Linux
grep -q "whl/cpu" "$T/calls" || fail "a driver without a card was taken for a card"

# 7) a Mac → as before
fresh; apply Darwin; as_before "Mac"
echo PASS
