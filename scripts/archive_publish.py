#!/usr/bin/env python3
"""Lay out an archive as plain files for a read-only web server. Python standard library only.

  archive_publish.py --index CID STORE OUT_FOLDER

STORE is a full copy made by `archive_keeper.py mirror`. OUT_FOLDER must be new or empty. It gets:

  ipfs/<cid>         one file for every address the index names, the index itself and the parts of the holdings file
  ipfs/newest.json   {"schema":"wrfcoin-archive-newest/v1","index":CID,"objects":N,
                      "holdings":{"sha256":HEX,"bytes":N,"parts":[CID,...]}}

The holdings file grows with the archive and may pass the 1 MiB limit for one object, so it is cut into parts. Joined
in order they give the same holdings file everybody builds; `archive_keeper.py get-holdings` does that.

Nothing else is copied, so a server that only reads this folder cannot serve other IPFS content. Every file is
checked against its address first. newest.json is the one file that cannot be checked that way: it only says which
index the site offers now, so keep the index address you used.
"""
import argparse
import hashlib
import importlib.util
import os
import sys


def _load(name):
    # `python3 -I` leaves this folder off the import path, so load the neighbours by file.
    if name not in sys.modules:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py")
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module
    return sys.modules[name]


keeper = _load("archive_keeper")
av = keeper.av


def publish(index: str, store, folder: str) -> dict:
    cids = sorted(keeper.walk(index, store.read))  # reads and checks every object before anything is written
    holdings = keeper.build_holdings(index, store)
    if len(holdings) > keeper.HOLDINGS_MAX:
        raise ValueError("the holdings file is larger than the keeper tool accepts")
    pieces = [holdings[at:at + av.MAX_BLOCK] for at in range(0, len(holdings), av.MAX_BLOCK)]
    parts = [av.raw_cid_v1(piece) for piece in pieces]
    target = os.path.join(folder, "ipfs")
    os.makedirs(folder, exist_ok=True)
    if os.listdir(folder):
        raise ValueError("the output folder is not empty")
    os.mkdir(target)
    for path in (folder, target):
        os.chmod(path, 0o755)
    for cid in cids:
        keeper.write_file(os.path.join(target, cid), store.read(cid))
    for cid, piece in zip(parts, pieces):
        keeper.write_file(os.path.join(target, cid), piece)
    newest = {"schema": keeper.NEWEST_SCHEMA, "index": index, "objects": len(cids), "holdings": {
        "sha256": hashlib.sha256(holdings).hexdigest(), "bytes": len(holdings), "parts": parts}}
    keeper.write_file(os.path.join(target, "newest.json"), keeper.canonical(newest))  # last: marks a full folder
    return newest


def main(argv) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--index", required=True)
    parser.add_argument("store")
    parser.add_argument("folder")
    args = parser.parse_args(argv)
    try:
        newest = publish(args.index, keeper.Store(args.store), args.folder)
        print(f"OK {newest['objects']} objects, index {newest['index']}, "
              f"holdings in {len(newest['holdings']['parts'])} part(s)")
        return 0
    except (ValueError, KeyError, TypeError, OSError, RecursionError) as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
