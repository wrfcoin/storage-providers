#!/usr/bin/env python3
"""Lay out an archive as plain files for a read-only web server. Python standard library only.

  archive_publish.py --index CID --private-words FILE STORE OUT_FOLDER

STORE is a full copy made by `archive_keeper.py mirror`. OUT_FOLDER must be new or empty. It gets:

  ipfs/<cid>         one file for every address the index names, the index itself and the parts of the holdings file
  ipfs/newest.json   {"schema":"wrfcoin-archive-newest/v1","index":CID,"objects":N,"readme":CID,
                      "holdings":{"sha256":HEX,"bytes":N,"parts":[CID,...]}}

The holdings file grows with the archive and may pass the 1 MiB limit for one object, so it is cut into parts. Joined
in order they give the same holdings file everybody builds; `archive_keeper.py get-holdings` does that.

FILE is your own private list of words that must never become public, such as machine names:

  {"schema":"wrfcoin-archive-private-words/v1","words":["..."]}

Nothing is written if any object holds one of them, a home-network address or a home folder path. The check looks at
the raw bytes, at text inside JSON, and at bytes written as hex or as lists of numbers. It cannot see into other
encodings, and it never changes a file: signed content has to be left out, not edited.

Nothing else is copied, so a server that only reads this folder cannot serve other IPFS content. Every file is
checked against its address first. newest.json is the one file that cannot be checked that way: it only says which
index the site offers now, so keep the index address you used.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import re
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
WORDS_SCHEMA = "wrfcoin-archive-private-words/v1"
LONG = 5  # shorter words must stand alone, and are not looked for in decoded bytes, where they turn up by chance
HOST_DETAIL = re.compile(
    rb"(?<![0-9.])(?:10(?:\.[0-9]{1,3}){3}|192\.168(?:\.[0-9]{1,3}){2}|172\.(?:1[6-9]|2[0-9]|3[01])(?:\.[0-9]{1,3}){2}"
    rb"|100\.(?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])(?:\.[0-9]{1,3}){2})(?![0-9])|/(?:home|Users|root)/", re.I)


class Privacy:
    """Refuses objects that hold a private word. Messages give the word's number, never the word."""

    def __init__(self, data: bytes):
        try:
            value = json.loads(data)
        except ValueError:
            raise ValueError("the private word list is not valid JSON") from None
        if not isinstance(value, dict) or set(value) != {"schema", "words"} or value["schema"] != WORDS_SCHEMA:
            raise ValueError("not a private word list")
        words = value["words"]
        if not isinstance(words, list) or not words \
                or not all(isinstance(w, str) and len(w) > 1 and w.isascii() and w == w.strip() for w in words):
            raise ValueError("a private word list needs at least one word of two or more ASCII characters")
        self.words = []
        for word in words:
            exact, long = re.escape(word).encode(), len(word) >= LONG
            pattern = exact if long else rb"(?<![A-Za-z0-9])" + exact + rb"(?![A-Za-z0-9])"
            self.words.append((re.compile(pattern, re.I), long))

    def check(self, cid: str, data: bytes) -> None:
        texts, decoded = [data], []
        try:
            todo = [json.loads(data)]
        except (ValueError, RecursionError):
            todo = []
        while todo:
            value = todo.pop()
            if isinstance(value, dict):
                todo += [*value.keys(), *value.values()]
            elif isinstance(value, list):
                if value and all(type(v) is int and 0 <= v < 256 for v in value):
                    decoded.append(bytes(value))
                todo += [v for v in value if isinstance(v, (dict, list, str))]
            elif isinstance(value, str):
                texts.append(value.encode("utf-8", "surrogatepass"))
                if re.fullmatch(r"(?:0x)?(?:[0-9a-fA-F]{2})+", value):
                    decoded.append(bytes.fromhex(value.removeprefix("0x")))
        for text, everywhere in [(t, True) for t in texts] + [(d, False) for d in decoded]:
            for number, (word, long) in enumerate(self.words, 1):
                if (everywhere or long) and word.search(text):
                    raise ValueError(f"object {cid} holds private word number {number}; nothing was published")
            if HOST_DETAIL.search(text):
                raise ValueError(f"object {cid} holds a home-network address or folder path; nothing was published")


def publish(index: str, store, folder: str, privacy: Privacy) -> dict:
    cids = sorted(keeper.walk(index, store.read))  # reads and checks every object before anything is written
    for cid in cids:
        privacy.check(cid, store.read(cid))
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
    readme = [e["cid"] for e in keeper.manifest_of(store.read(index))["entries"] if e["name"] == "README.txt"]
    if readme:
        newest["readme"] = readme[0]
    keeper.write_file(os.path.join(target, "newest.json"), keeper.canonical(newest))  # last: marks a full folder
    return newest


def main(argv) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--index", required=True)
    parser.add_argument("--private-words", required=True)
    parser.add_argument("store")
    parser.add_argument("folder")
    args = parser.parse_args(argv)
    try:
        newest = publish(args.index, keeper.Store(args.store), args.folder,
                         Privacy(keeper.read_limited(args.private_words, av.MAX_BLOCK)))
        print(f"OK {newest['objects']} objects, index {newest['index']}, "
              f"holdings in {len(newest['holdings']['parts'])} part(s)")
        return 0
    except (ValueError, KeyError, TypeError, OSError, RecursionError) as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
