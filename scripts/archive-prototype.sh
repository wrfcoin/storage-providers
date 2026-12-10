#!/usr/bin/env bash
# Archive prototype: put a directory of small objects (receipts, daily summaries) into a disposable,
# OFFLINE Kubo as raw CIDv1 blocks, write a manifest, restart Kubo, read everything back and verify it
# with scripts/archive_verify.py (stdlib Python, no IPFS needed). Proves:
#   1. Kubo's CID for each object equals the CID computed locally from the bytes (CIDv1 raw sha2-256),
#   2. the manifest CID covers every object,
#   3. bytes read back after a daemon restart verify offline,
#   4. a tampered copy is refused.
# Starts ONE container (API bound to 127.0.0.1 only, --offline: no peers, nothing leaves the host) and
# removes exactly that container on exit. Never pushes images.
# All files go in a NEW directory this run creates under WORK_DIR (printed as "run dir"); nothing that
# was already in WORK_DIR is changed or removed. Bookkeeping (manifest, CID list, logs) and archive
# objects live in separate subdirectories, so an object may be called manifest.json or cids.txt.
#   bash scripts/archive-prototype.sh INPUT_DIR WORK_DIR
set -u
INPUT=${1:?usage: archive-prototype.sh INPUT_DIR WORK_DIR}
WORK=${2:?usage: archive-prototype.sh INPUT_DIR WORK_DIR}
IMAGE=${KUBO_IMAGE:-ipfs/kubo:v0.24.0}
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
NAME="sp-archive-proto-$STAMP-$$-$RANDOM"
PORT=${KUBO_HOST_PORT:-$((17000 + RANDOM % 2000))}
VERIFY="$(cd "$(dirname "$0")" && pwd)/archive_verify.py"
# One block per object: raw leaves, CIDv1, a chunk as large as the block cap.
ADD_PARAMS="cid-version=1&raw-leaves=true&chunker=size-1048576&pin=true"
fail() { echo "STOP: $*"; exit 1; }
mkdir -p "$WORK" || fail "mkdir $WORK"
RUN=$(mktemp -d "$WORK/run-$STAMP-XXXXXX") || fail "mktemp in $WORK"
META="$RUN/meta"          # manifest, CID list, tamper log
OBJECTS="$RUN/objects"    # objects read back from Kubo
TAMPERED="$RUN/tampered"  # copy of the objects with one byte changed
mkdir "$RUN/ipfs" "$META" "$OBJECTS" "$TAMPERED" || fail "mkdir in $RUN"
echo "== run dir $RUN"

echo "== start $NAME ($IMAGE) api=127.0.0.1:$PORT (offline)"
# Create, then start. Cleanup is armed only after `docker create` returned OUR container's id and
# removes by that id, so no failure path can remove a container that another run (or anyone) owns.
CONTAINER_ID=$(docker create --name "$NAME" -p "127.0.0.1:$PORT:5001" -v "$RUN/ipfs:/data/ipfs" \
  "$IMAGE" daemon --offline) || fail "docker create"
[ -n "$CONTAINER_ID" ] || fail "docker create returned no id"
cleanup() { docker rm -f "$CONTAINER_ID" > /dev/null 2>&1 && echo "removed container $NAME"; }
trap cleanup EXIT
docker start "$CONTAINER_ID" > /dev/null || fail "docker start"
wait_api() {
  for _ in $(seq 1 60); do
    curl -fsS -m 2 -X POST "http://127.0.0.1:$PORT/api/v0/version" > /dev/null 2>&1 && return 0
    sleep 1
  done
  docker logs "$CONTAINER_ID" 2>&1 | tail -20; fail "kubo API did not come up"
}
wait_api
API="http://127.0.0.1:$PORT/api/v0"

add() {  # add FILE -> prints Kubo's CID
  curl -fsS -m 30 -X POST -F "file=@$1" "$API/add?$ADD_PARAMS" \
    | python3 -I -c 'import json,sys; print(json.load(sys.stdin)["Hash"])'
}

echo "== add objects"
mapfile -t FILES < <(find "$INPUT" -maxdepth 1 -type f | sort)
[ "${#FILES[@]}" -gt 0 ] || fail "no input files"
mismatch=0
for f in "${FILES[@]}"; do
  local_cid=$(python3 -I "$VERIFY" cid "$f" | cut -d' ' -f1) || fail "local cid $f"
  kubo_cid=$(add "$f") || fail "kubo add $f"
  if [ "$local_cid" = "$kubo_cid" ]; then echo "ADD  $kubo_cid $(basename "$f")"
  else echo "CID MISMATCH $(basename "$f") local=$local_cid kubo=$kubo_cid"; mismatch=1; fi
done
[ "$mismatch" = 0 ] || fail "local and Kubo CIDs differ"

echo "== manifest"
manifest_cid=$(python3 -I "$VERIFY" manifest "$META/manifest.json" "${FILES[@]}" | cut -d' ' -f1) || fail manifest
kubo_manifest=$(add "$META/manifest.json") || fail "kubo add manifest"
[ "$manifest_cid" = "$kubo_manifest" ] || fail "manifest CID local=$manifest_cid kubo=$kubo_manifest"
echo "MANIFEST $manifest_cid (this 36-byte CID is what a chain anchor would carry)"

echo "== restart Kubo, then read back by CID only"
docker restart "$CONTAINER_ID" > /dev/null || fail restart
wait_api
curl -fsS -m 30 -X POST "$API/cat?arg=$manifest_cid" -o "$META/readback-manifest.json" || fail "cat manifest"
python3 -I "$VERIFY" verify "$manifest_cid" "$META/readback-manifest.json" || fail "manifest bytes"
python3 -I - "$META/readback-manifest.json" > "$META/cids.txt" <<'EOF' || fail "parse manifest"
import json, sys
for e in json.load(open(sys.argv[1]))["entries"]:
    print(e["cid"], e["name"])
EOF
while read -r cid name; do
  curl -fsS -m 30 -X POST "$API/cat?arg=$cid" -o "$OBJECTS/$name" || fail "cat $cid"
done < "$META/cids.txt"

echo "== offline verify (no Kubo involved)"
python3 -I "$VERIFY" check-manifest "$META/readback-manifest.json" "$OBJECTS" || fail "readback verify"

echo "== tamper check"
cp -a -- "$OBJECTS/." "$TAMPERED/" || fail "copy objects for the tamper check"
# Pick the first manifest entry by its full name (names may contain spaces), change one byte of
# exactly that file, and require the checker to fail on exactly that entry's CID. Flip a byte so the
# size stays the same (a 1 MiB object must stay within the size limit and fail on its digest);
# only an empty object gets a byte appended.
target=$(python3 -I - "$META/readback-manifest.json" "$TAMPERED" <<'EOF2'
import json, os, sys
entry = json.load(open(sys.argv[1]))["entries"][0]
path = os.path.join(sys.argv[2], entry["name"])
data = open(path, "rb").read()
open(path, "wb").write(bytes([data[0] ^ 0x01]) + data[1:] if data else b" ")
assert open(path, "rb").read() != data
print(entry["cid"] + " " + entry["name"])
EOF2
) || fail "could not tamper with the first object"
if python3 -I "$VERIFY" check-manifest "$META/readback-manifest.json" "$TAMPERED" > "$META/tamper.log" 2>&1; then
  fail "tampered object was accepted"
fi
grep -qxF "FAIL $target" "$META/tamper.log" || fail "checker did not reject the tampered entry ($target)"
echo "FAIL $target (refused, as expected)"
echo "ARCHIVE_PROTOTYPE_OK objects=${#FILES[@]} manifest=$manifest_cid"
