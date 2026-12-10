#!/usr/bin/env bash
# Tests for archive-prototype.sh with stand-in `docker` and `curl` on PATH (no Docker, no network).
# The stand-in Kubo stores objects by the CID archive_verify.py computes, so the round trip is real
# apart from the daemon. Checks:
#   1. a normal run passes (a name with a space included) and nothing that was already in WORK_DIR is
#      changed or removed; objects named manifest.json / cids.txt also pass, and the tamper check
#      works when the first object is exactly 1 MiB or empty;
#   2. a failed `docker create` (e.g. the name is taken) removes no container at all;
#   3. a failed `docker start` (e.g. the port is taken) removes only the container this run created.
#   bash scripts/archive_prototype_test.sh
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
PROTO="$HERE/archive-prototype.sh"
VERIFY="$HERE/archive_verify.py"
T=$(mktemp -d)
trap 'rm -rf -- "$T"' EXIT
failures=0
check() {  # check DESCRIPTION COMMAND...
  if "${@:2}"; then echo "ok   $1"; else echo "FAIL $1"; failures=$((failures + 1)); fi
}

mkdir -p "$T/bin"
cat > "$T/bin/docker" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$STUB_DIR/docker.log"
case "$1" in
  create|run)
    if [ "${STUB_FAIL:-}" = create ]; then
      echo "Conflict. The container name is already in use by another container." >&2; exit 125
    fi
    id="stubid$RANDOM$RANDOM"; echo "$id" >> "$STUB_DIR/created"
    if [ "$1" = run ] && [ "${STUB_FAIL:-}" = start ]; then echo "port is already allocated" >&2; exit 125; fi
    echo "$id" ;;
  start)
    if [ "${STUB_FAIL:-}" = start ]; then echo "port is already allocated" >&2; exit 1; fi
    echo "$2" ;;
  rm) shift; [ "$1" = -f ] && shift; echo "$1" >> "$STUB_DIR/removed" ;;
  restart|logs) : ;;
  *) echo "stub docker: unexpected $*" >&2; exit 2 ;;
esac
EOF
cat > "$T/bin/curl" <<'EOF'
#!/usr/bin/env bash
out=""; file=""; url=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out=$2; shift ;;
    -F) file=${2#file=@}; shift ;;
    -m|-X) shift ;;
    http*) url=$1 ;;
  esac
  shift
done
mkdir -p "$STUB_DIR/store"
case "$url" in
  */api/v0/version) echo '{"Version":"stub"}' ;;
  */api/v0/add\?*)
    cid=$(python3 -I "$STUB_VERIFY" cid "$file" | cut -d' ' -f1) || exit 22
    cp -- "$file" "$STUB_DIR/store/$cid" && printf '{"Hash":"%s"}\n' "$cid" ;;
  */api/v0/cat\?arg=*)
    cid=${url##*arg=}; [ -f "$STUB_DIR/store/$cid" ] || exit 22
    if [ -n "$out" ]; then cp -- "$STUB_DIR/store/$cid" "$out"; else cat -- "$STUB_DIR/store/$cid"; fi ;;
  *) echo "stub curl: unexpected $url" >&2; exit 22 ;;
esac
EOF
chmod +x "$T/bin/docker" "$T/bin/curl"
export PATH="$T/bin:$PATH" STUB_VERIFY="$VERIFY"

run_case() {  # run_case NAME [STUB_FAIL] -> sets RC, OUT, STUB_DIR
  export STUB_DIR="$T/$1"; mkdir -p "$STUB_DIR"; : > "$STUB_DIR/docker.log"
  OUT=$(STUB_FAIL=${2:-} bash "$PROTO" "${INPUT_DIR:-$T/input}" "$T/$1/work" 2>&1); RC=$?
}

mkdir -p "$T/input" "$T/input_names"
printf '{"epoch":1}' > "$T/input/a b.json"
printf '{"epoch":2}' > "$T/input/receipt-2.json"
printf 'object called manifest.json' > "$T/input_names/manifest.json"
printf 'object called cids.txt\n' > "$T/input_names/cids.txt"
printf '{"epoch":3}' > "$T/input_names/receipt-3.json"

# 1. Normal run; WORK_DIR already holds files under the names an earlier version of the script used.
mkdir -p "$T/ok/work/tampered" "$T/ok/work/readback" "$T/ok/work/ipfs"
for f in tampered/caller-only.txt readback/keep.txt readback/manifest.json manifest.json tamper.log ipfs/keep; do
  printf 'caller data %s\n' "$f" > "$T/ok/work/$f"
done
( cd "$T/ok/work" && find . -type f -exec sha256sum {} + | sort ) > "$T/ok/before"
run_case ok
check "normal run passes" grep -q '^ARCHIVE_PROTOTYPE_OK objects=2 ' <<< "$OUT"
check "normal run exit 0" test "$RC" = 0
check "existing WORK_DIR/tampered is kept" test -f "$T/ok/work/tampered/caller-only.txt"
( cd "$T/ok/work" && find . -path './run-*' -prune -o -type f -exec sha256sum {} + | sort ) > "$T/ok/after"
check "existing WORK_DIR files untouched" cmp -s "$T/ok/before" "$T/ok/after"
check "removes the container it created" cmp -s "$T/ok/created" "$T/ok/removed"
[ "$RC" = 0 ] || printf '%s\n' "$OUT"

# 1b. Objects may be called manifest.json or cids.txt (bookkeeping lives elsewhere).
INPUT_DIR="$T/input_names" run_case names
check "objects named like bookkeeping files pass" grep -q '^ARCHIVE_PROTOTYPE_OK objects=3 ' <<< "$OUT"
[ "$RC" = 0 ] || printf '%s\n' "$OUT"

# 1c. The tamper check works when the first object is exactly the 1 MiB limit, or empty.
mkdir -p "$T/input_limit" "$T/input_empty"
head -c 1048576 /dev/zero | tr '\0' 'x' > "$T/input_limit/0-at-limit.bin"
printf '{"epoch":4}' > "$T/input_limit/receipt-4.json"
: > "$T/input_empty/0-empty.bin"
printf '{"epoch":5}' > "$T/input_empty/receipt-5.json"
INPUT_DIR="$T/input_limit" run_case limit
check "first object of exactly 1 MiB passes the tamper check" grep -q '^ARCHIVE_PROTOTYPE_OK objects=2 ' <<< "$OUT"
[ "$RC" = 0 ] || printf '%s\n' "$OUT"
INPUT_DIR="$T/input_empty" run_case empty
check "empty first object passes the tamper check" grep -q '^ARCHIVE_PROTOTYPE_OK objects=2 ' <<< "$OUT"
[ "$RC" = 0 ] || printf '%s\n' "$OUT"

# 2. `docker create` fails (name already in use): nothing may be removed.
run_case create_fails create
check "create failure stops" test "$RC" != 0
check "create failure removes no container" test ! -s "$T/create_fails/removed"

# 3. `docker start` fails (port in use): only the container this run created is removed.
run_case start_fails start
check "start failure stops" test "$RC" != 0
check "start failure removes exactly its own container" cmp -s "$T/start_fails/created" "$T/start_fails/removed"

if [ "$failures" = 0 ]; then echo "ARCHIVE_PROTOTYPE_TEST_OK"; else echo "ARCHIVE_PROTOTYPE_TEST_FAIL $failures"; exit 1; fi
