#!/usr/bin/env python3
"""Verify a WRFCoin archive object against its CID with nothing but Python's standard library.

Archive objects are single IPFS blocks addressed by CIDv1, raw codec (0x55), SHA-256 multihash,
base32 multibase ("bafkrei..."). For such a CID the address IS the SHA-256 of the bytes, so anyone
holding the bytes (from any gateway, peer, mirror or a USB stick) can check them offline. No IPFS
node, no trust in whoever served the file.

  archive_verify.py cid FILE...              print the raw CIDv1 of each file
  archive_verify.py verify CID FILE          exit 0 if FILE hashes to CID, 1 otherwise
  archive_verify.py manifest OUT FILE...     write a manifest (name, cid, sha256, bytes) for FILEs
  archive_verify.py check-manifest MANIFEST DIR
                                             verify every entry of MANIFEST against DIR/<name>

Objects larger than MAX_BLOCK are refused: they would be split into a multi-block DAG whose root
CID is no longer a plain digest of the bytes.
"""
import base64
import hashlib
import json
import os
import sys

MAX_BLOCK = 1024 * 1024  # bytes; Kubo/bitswap block limit and our per-object cap
RAW_CODEC = 0x55
SHA2_256 = 0x12
MANIFEST_SCHEMA = "wrfcoin-archive-manifest/v1"


def raw_cid_v1(data: bytes) -> str:
    digest = hashlib.sha256(data).digest()
    binary = bytes([0x01, RAW_CODEC, SHA2_256, 0x20]) + digest
    return "b" + base64.b32encode(binary).decode("ascii").lower().rstrip("=")


def digest_from_cid(cid: str) -> bytes:
    """Return the SHA-256 digest inside a raw CIDv1; raise ValueError for any other CID shape."""
    if not isinstance(cid, str) or not cid.startswith("b") or cid != cid.lower() or "=" in cid:
        raise ValueError("not a canonical lowercase unpadded base32 CIDv1 (expected 'b' prefix)")
    body = cid[1:].upper()
    body += "=" * (-len(body) % 8)
    binary = base64.b32decode(body)
    if len(binary) != 36 or binary[:4] != bytes([0x01, RAW_CODEC, SHA2_256, 0x20]):
        raise ValueError("not a CIDv1 raw/sha2-256 CID")
    return binary[4:]


def read_object(path: str) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(MAX_BLOCK + 1)
    if len(data) > MAX_BLOCK:
        raise ValueError(f"{path}: larger than {MAX_BLOCK} bytes; split it before archiving")
    return data


def verify(cid: str, data: bytes) -> bool:
    return hashlib.sha256(data).digest() == digest_from_cid(cid)


def build_manifest(paths):
    entries = []
    for path in sorted(paths, key=os.path.basename):
        data = read_object(path)
        entries.append({
            "name": os.path.basename(path),
            "cid": raw_cid_v1(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data),
        })
    names = [entry["name"] for entry in entries]
    if len(set(names)) != len(names):
        raise ValueError("duplicate object names in one manifest")
    manifest = {"schema": MANIFEST_SCHEMA, "entries": entries}
    # Canonical bytes: sorted keys, no whitespace, trailing newline. Same input, same manifest CID.
    return (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


ENTRY_KEYS = {"name", "cid", "sha256", "bytes"}


def validate_manifest(manifest) -> None:
    """Raise ValueError unless `manifest` has exactly the shape build_manifest writes."""
    if not isinstance(manifest, dict) or set(manifest) != {"schema", "entries"}:
        raise ValueError("manifest must be an object with exactly 'schema' and 'entries'")
    if manifest["schema"] != MANIFEST_SCHEMA:
        raise ValueError("unknown manifest schema")
    entries = manifest["entries"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("'entries' must be a non-empty array")
    names = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or set(entry) != ENTRY_KEYS:
            raise ValueError(f"entry {index}: must have exactly {sorted(ENTRY_KEYS)}")
        name, cid, sha, size = entry["name"], entry["cid"], entry["sha256"], entry["bytes"]
        if not isinstance(name, str) or not name or os.path.basename(name) != name or name in (".", ".."):
            raise ValueError(f"entry {index}: bad name")
        if name in names:
            raise ValueError(f"entry {index}: duplicate name {name}")
        names.add(name)
        if not isinstance(cid, str) or not isinstance(sha, str) or len(sha) != 64:
            raise ValueError(f"entry {index}: bad cid or sha256")
        if digest_from_cid(cid).hex() != sha:
            raise ValueError(f"entry {index}: sha256 does not match cid")
        if type(size) is not int or not 0 <= size <= MAX_BLOCK:
            raise ValueError(f"entry {index}: bad byte count")


def check_manifest(manifest_path: str, directory: str) -> int:
    manifest = json.loads(read_object(manifest_path))
    try:
        validate_manifest(manifest)
    except ValueError as error:
        print(f"FAIL manifest: {error}", file=sys.stderr)
        return 1
    bad = 0
    for entry in manifest["entries"]:
        name = entry["name"]
        try:
            data = read_object(os.path.join(directory, name))
        except (OSError, ValueError) as error:
            print(f"FAIL {name}: {error}", file=sys.stderr)
            bad += 1
            continue
        ok = (verify(entry["cid"], data) and len(data) == entry["bytes"]
              and hashlib.sha256(data).hexdigest() == entry["sha256"])
        print(f"{'OK  ' if ok else 'FAIL'} {entry['cid']} {name}")
        bad += 0 if ok else 1
    print(f"manifest {raw_cid_v1(read_object(manifest_path))}: "
          f"{len(manifest['entries']) - bad} ok, {bad} failed")
    return 0 if bad == 0 else 1


def main(argv) -> int:
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    command, args = argv[1], argv[2:]
    try:
        if command == "cid" and args:
            for path in args:
                print(raw_cid_v1(read_object(path)), path)
            return 0
        if command == "verify" and len(args) == 2:
            ok = verify(args[0], read_object(args[1]))
            print("OK" if ok else "MISMATCH", args[0], args[1])
            return 0 if ok else 1
        if command == "manifest" and len(args) >= 2:
            data = build_manifest(args[1:])
            with open(args[0], "wb") as handle:
                handle.write(data)
            print(raw_cid_v1(data), args[0])
            return 0
        if command == "check-manifest" and len(args) == 2:
            return check_manifest(args[0], args[1])
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as error:
        # Malformed manifests and unreadable files are refusals, never tracebacks or passes.
        print(f"error: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
