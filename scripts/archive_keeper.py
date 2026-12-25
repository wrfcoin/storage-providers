#!/usr/bin/env python3
"""Copy the WRFCoin archive to your own disk, and answer random questions about it. Python standard library only.

  archive_keeper.py mirror --from URL --index CID STORE     download everything the index names
  archive_keeper.py holdings --index CID STORE OUT          list what a full copy holds (same for everyone)
  archive_keeper.py get-holdings --from URL --index CID OUT download that list instead of building it
  archive_keeper.py prove --api URL --keeper NAME --holdings FILE STORE OUT [--epoch N]
  archive_keeper.py check --api URL --keeper NAME --holdings FILE --epoch N PROOF

Use --node URL in place of --api URL to read block hashes from your own node.

Every download is checked against its address (CID), so the server need not be trusted. A proof answers
four random questions. The questions come from the hashes of eight recent blocks, so they cannot be known
in advance and anyone can work them out again. A proof is a file: no open port is needed.

What a passing proof means: whoever made it could produce those bytes after the epoch's last seed block.
It does NOT show a separate copy, that the bytes sat on their own disk, or who made it (proofs are not
signed). A keeper that fetches the bytes only when asked passes too. A block producer can influence the seed
by choosing among versions of its own block. That is acceptable only because nothing is paid: do not base pay
or penalties on this seed. Nothing is written to the chain.

The hashing matches core4 `keeper-proof/src/audit.rs`; the tests pin values made by that Rust code.
"""
import argparse
import base64
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile


def _load(name):
    # `python3 -I` leaves this folder off the import path, so load the neighbours by file.
    if name not in sys.modules:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py")
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module
    return sys.modules[name]


av = _load("archive_verify")
chain = _load("archive_chain")

CHUNK = 64 * 1024
AUDITS = 4
SEED_SPAN = 8
EPOCH_BLOCKS = 1024  # about 22 hours
CONFIRMATIONS = 100  # do not draw questions from blocks that could still be replaced
MAX_OBJECTS = 200_000
HOLDINGS_MAX = 64 * 1024 * 1024
HOLDINGS_SCHEMA = "wrfcoin-archive-holdings/v1"
PROOF_SCHEMA = "wrfcoin-archive-proof/v1"
NEWEST_SCHEMA = "wrfcoin-archive-newest/v1"
DAY_LIST_SCHEMA = "wrfcoin-station-day-list/v2"  # archive_days.py
LIMITS = """This does NOT show:
 - a separate copy, or that the bytes were stored by the keeper: fetching them on demand passes too
 - who made the proof: it is not signed"""
KEEPER_RE = re.compile(r"[A-Za-z0-9._:-]{1,64}")
LEAF, NODE = b"wrfcoin.archive_chunk.leaf.v1", b"wrfcoin.archive_chunk.node.v1"
CHALLENGE, SEED = b"wrfcoin.retrieval_audit.challenge.v1", b"wrfcoin.retrieval_audit.seed.v1"


def u64(value: int) -> bytes:
    return value.to_bytes(8, "little")


def digest(*parts: bytes) -> bytes:
    return hashlib.sha3_256(b"".join(u64(len(p)) + p for p in parts)).digest()


def tree(data: bytes):
    if not data:
        raise ValueError("an archived object must not be empty")
    level = [digest(LEAF, u64(i), data[at:at + CHUNK]) for i, at in enumerate(range(0, len(data), CHUNK))]
    levels = [level]
    while len(level) > 1:
        level = [digest(NODE, level[i], level[min(i + 1, len(level) - 1)]) for i in range(0, len(level), 2)]
        levels.append(level)
    return levels


def commitment(cid: str, data: bytes) -> dict:
    return {"cid": cid, "bytes": len(data), "root": tree(data)[-1][0].hex()}


def answer(data: bytes, index: int):
    levels, path, i = tree(data), [], index
    for level in levels[:-1]:
        path.append(level[min(i ^ 1, len(level) - 1)])
        i //= 2
    return data[index * CHUNK:(index + 1) * CHUNK], path


def chunk_count(size: int) -> int:
    return (size + CHUNK - 1) // CHUNK


def answer_ok(held: dict, index: int, chunk: bytes, path) -> bool:
    count = chunk_count(held["bytes"])
    if not 0 <= index < count or len(chunk) != min(CHUNK, held["bytes"] - index * CHUNK):
        return False
    accumulated, i, width = digest(LEAF, u64(index), chunk), index, count
    for sibling in path:
        pair = (sibling, accumulated) if i % 2 else (accumulated, sibling)
        accumulated, i, width = digest(NODE, *pair), i // 2, (width + 1) // 2
    return width == 1 and accumulated.hex() == held["root"]


def seed_heights(epoch: int):
    if type(epoch) is not int or not 1 <= epoch < 2 ** 40:
        raise ValueError("epoch must be a positive whole number")
    return range(epoch * EPOCH_BLOCKS, epoch * EPOCH_BLOCKS + SEED_SPAN)


def combine_seed(hashes) -> bytes:
    if len(hashes) != SEED_SPAN or any(len(h) != 32 for h in hashes):
        raise ValueError(f"a seed needs exactly {SEED_SPAN} block hashes")
    return digest(SEED, *hashes)


def draw_challenges(seed: bytes, epoch: int, keeper: str, commitments, count: int = AUDITS):
    held = sorted(commitments, key=lambda c: (c["cid"], c["root"]))

    def draw(ordinal, what, modulus):
        raw = digest(CHALLENGE, seed, keeper.encode(), u64(epoch), ordinal.to_bytes(4, "little"), what)
        return int.from_bytes(raw[:8], "little") % modulus

    out = []
    for ordinal in range(count):
        item = held[draw(ordinal, b"object", len(held))]
        out.append((item, draw(ordinal, b"chunk", chunk_count(item["bytes"]))))
    return out


def canonical(value) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def check_cid(cid) -> str:
    """Accept only the one spelling of a raw CIDv1. This also makes the CID safe to use as a file name."""
    if not isinstance(cid, str):
        raise ValueError("bad CID")
    raw = bytes([1, av.RAW_CODEC, av.SHA2_256, 0x20]) + av.digest_from_cid(cid)
    if "b" + base64.b32encode(raw).decode().lower().rstrip("=") != cid:
        raise ValueError(f"CID is not in its standard spelling: {cid[:80]}")
    return cid


def write_file(path: str, data: bytes, public: bool = True) -> None:
    folder = os.path.dirname(os.path.abspath(path))
    handle, temporary = tempfile.mkstemp(dir=folder, prefix=".part-")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if public:
            os.chmod(temporary, 0o644)  # let another program serve or back it up
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


class Store:
    def __init__(self, root: str):
        self.folder = os.path.join(root, "objects")

    def _check_folder(self) -> None:
        if os.path.islink(self.folder):
            raise ValueError("the objects folder must not be a symlink")

    def read(self, cid: str) -> bytes:
        self._check_folder()
        data = av.read_object(os.path.join(self.folder, check_cid(cid)))
        if not av.verify(cid, data):
            raise ValueError(f"the stored copy of {cid} is damaged")
        return data

    def has(self, cid: str) -> bool:
        try:
            self.read(cid)
            return True
        except (OSError, ValueError):
            return False

    def write(self, cid: str, data: bytes) -> None:
        self._check_folder()
        if not av.verify(check_cid(cid), data):
            raise ValueError(f"the bytes received for {cid} do not match that address")
        os.makedirs(self.folder, exist_ok=True)
        write_file(os.path.join(self.folder, cid), data)


def open_lock(path: str):
    """Open a lock file without following a symlink."""
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    return os.fdopen(fd, "w", encoding="ascii")


def manifest_of(data: bytes):
    """The parsed manifest, or None when the object is not one."""
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or value.get("schema") != av.MANIFEST_SCHEMA:
        return None
    av.validate_manifest(value)
    return value


def day_list_files(data: bytes) -> list:
    """The CIDs a day's list of format 2 names; empty for any other object."""
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        return []
    if not isinstance(value, dict) or value.get("schema") != DAY_LIST_SCHEMA:
        return []
    return [check_cid(entry["cid"]) for entry in value["files"]]


def walk(index: str, load):
    """Every CID under `index`: the index itself, the manifests and day lists it names, and the files those name."""
    seen, level = set(), [check_cid(index)]
    for depth in range(3):
        following = []
        for cid in level:
            if cid in seen:
                continue
            data = load(cid)
            seen.add(cid)
            if len(seen) > MAX_OBJECTS:
                raise ValueError("the archive names too many objects")
            manifest = manifest_of(data) if depth < 2 else None
            if depth == 0 and manifest is None:
                raise ValueError("the index is not an archive manifest")
            if manifest:
                following += [check_cid(entry["cid"]) for entry in manifest["entries"]]
            elif depth == 1:
                following += day_list_files(data)
        level = following
    return seen


def mirror(source: str, index: str, store: Store, per_minute: float, fetcher=None) -> tuple:
    fetcher, throttle = fetcher or chain.fetch, chain.Throttle(per_minute)
    downloaded = 0

    def load(cid):
        nonlocal downloaded
        if not store.has(cid):
            throttle.wait()
            store.write(cid, fetcher(f"{source.rstrip('/')}/ipfs/{cid}", av.MAX_BLOCK))
            downloaded += 1
        return store.read(cid)

    return len(walk(index, load)), downloaded


def build_holdings(index: str, store: Store) -> bytes:
    commitments = [commitment(cid, store.read(cid)) for cid in sorted(walk(index, store.read))]
    return canonical({"schema": HOLDINGS_SCHEMA, "index": index, "commitments": commitments})


def read_holdings(data: bytes) -> dict:
    value = json.loads(data)
    if not isinstance(value, dict) or set(value) != {"schema", "index", "commitments"} \
            or value["schema"] != HOLDINGS_SCHEMA:
        raise ValueError("not an archive holdings file")
    check_cid(value["index"])
    items = value["commitments"]
    if not isinstance(items, list) or not 0 < len(items) <= MAX_OBJECTS:
        raise ValueError("a holdings file must list at least one object")
    for item in items:
        if not isinstance(item, dict) or set(item) != {"cid", "bytes", "root"} \
                or type(item["bytes"]) is not int or not 0 < item["bytes"] <= av.MAX_BLOCK \
                or not isinstance(item["root"], str) or not re.fullmatch(r"[0-9a-f]{64}", item["root"]):
            raise ValueError("bad entry in the holdings file")
        check_cid(item["cid"])
    if len({item["cid"] for item in items}) != len(items):
        raise ValueError("an object is listed twice in the holdings file")
    return value


def get_holdings(source: str, index: str, per_minute: float, fetcher=None) -> bytes:
    """Join the published parts. The list is the site's word for what a full copy holds: a mirror can rebuild it."""
    fetcher, throttle, base = fetcher or chain.fetch, chain.Throttle(per_minute), f"{source.rstrip('/')}/ipfs/"
    throttle.wait()
    newest = json.loads(fetcher(base + "newest.json", 64 * 1024))
    if not isinstance(newest, dict) or newest.get("schema") != NEWEST_SCHEMA:
        raise ValueError("the site has no usable newest.json")
    if newest["index"] != check_cid(index):
        raise ValueError(f"the site now offers another index: {check_cid(newest['index'])}")
    listed = newest["holdings"]
    size, parts = listed["bytes"], listed["parts"]
    if type(size) is not int or not 0 < size <= HOLDINGS_MAX or not isinstance(parts, list) \
            or len(parts) != (size + av.MAX_BLOCK - 1) // av.MAX_BLOCK:
        raise ValueError("newest.json describes an impossible holdings file")
    pieces = []
    for cid in parts:
        throttle.wait()
        piece = fetcher(base + check_cid(cid), av.MAX_BLOCK)
        if not av.verify(cid, piece):
            raise ValueError(f"the bytes received for {cid} do not match that address")
        pieces.append(piece)
    data = b"".join(pieces)
    if len(data) != size or hashlib.sha256(data).hexdigest() != listed["sha256"]:
        raise ValueError("the parts do not join into the holdings file that was announced")
    if read_holdings(data)["index"] != index:
        raise ValueError("the holdings file belongs to another index")
    return data


def check_keeper(keeper) -> str:
    if not isinstance(keeper, str) or not KEEPER_RE.fullmatch(keeper):
        raise ValueError("a keeper name is 1 to 64 letters, digits or . _ : -")
    return keeper


def newest_epoch(tip: int) -> int:
    epoch = (tip - CONFIRMATIONS - SEED_SPAN + 1) // EPOCH_BLOCKS
    if epoch < 1:
        raise ValueError("the chain is too short for a first epoch")
    return epoch


def questions(api, epoch: int, keeper: str, holdings: dict):
    seed = combine_seed([api.block_hash(height) for height in seed_heights(epoch)])
    return draw_challenges(seed, epoch, check_keeper(keeper), holdings["commitments"])


def prove(api, epoch: int, keeper: str, holdings_bytes: bytes, store: Store) -> bytes:
    answers = []
    for item, index in questions(api, epoch, keeper, read_holdings(holdings_bytes)):
        chunk, path = answer(store.read(item["cid"]), index)
        if not answer_ok(item, index, chunk, path):
            raise ValueError(f"the holdings file does not match {item['cid']}")
        answers.append({"cid": item["cid"], "index": index, "chunk": base64.b64encode(chunk).decode(),
                        "path": [p.hex() for p in path]})
    return canonical({"schema": PROOF_SCHEMA, "keeper": keeper, "epoch": epoch,
                      "holdings_sha256": hashlib.sha256(holdings_bytes).hexdigest(), "answers": answers})


def check(api, epoch: int, keeper: str, holdings_bytes: bytes, proof_bytes: bytes) -> None:
    """Raise ValueError unless the proof answers this keeper's own questions for this epoch."""
    holdings, proof = read_holdings(holdings_bytes), json.loads(proof_bytes)
    if not isinstance(proof, dict) or set(proof) != {"schema", "keeper", "epoch", "holdings_sha256", "answers"} \
            or proof["schema"] != PROOF_SCHEMA:
        raise ValueError("not an archive proof")
    if proof["keeper"] != check_keeper(keeper):
        raise ValueError("the proof names another keeper")
    if type(proof["epoch"]) is not int or proof["epoch"] != epoch:
        raise ValueError("the proof is for another epoch")
    if proof["holdings_sha256"] != hashlib.sha256(holdings_bytes).hexdigest():
        raise ValueError("the proof was made for another holdings file")
    answers = proof["answers"]
    if not isinstance(answers, list) or len(answers) != AUDITS:
        raise ValueError(f"a proof needs exactly {AUDITS} answers")
    for number, ((item, index), given) in enumerate(zip(questions(api, epoch, keeper, holdings), answers), 1):
        if not isinstance(given, dict) or set(given) != {"cid", "index", "chunk", "path"} \
                or not isinstance(given["chunk"], str) or not isinstance(given["path"], list):
            raise ValueError(f"answer {number} is malformed")
        if given["cid"] != item["cid"] or type(given["index"]) is not int or given["index"] != index:
            raise ValueError(f"answer {number} is for another question")
        if not all(isinstance(p, str) and re.fullmatch(r"[0-9a-f]{64}", p) for p in given["path"]):
            raise ValueError(f"answer {number} is malformed")
        chunk = base64.b64decode(given["chunk"], validate=True)
        if not answer_ok(item, index, chunk, [bytes.fromhex(p) for p in given["path"]]):
            raise ValueError(f"answer {number} does not match the archive")


def read_limited(path: str, limit: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path} is too large")
    return data


def chain_limits(parser) -> None:
    parser.add_argument("--per-minute", type=float, default=25)
    parser.add_argument("--max-reads", type=int, default=1000)


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("mirror")
    one.add_argument("--from", dest="source", required=True)
    one.add_argument("--index", required=True)
    one.add_argument("--per-minute", type=float, default=25)
    one.add_argument("store")
    two = commands.add_parser("holdings")
    two.add_argument("--index", required=True)
    two.add_argument("store")
    two.add_argument("out")
    three = commands.add_parser("get-holdings")
    three.add_argument("--from", dest="source", required=True)
    three.add_argument("--index", required=True)
    three.add_argument("--per-minute", type=float, default=25)
    three.add_argument("out")
    for name in ("prove", "check"):
        sub = commands.add_parser(name)
        source = sub.add_mutually_exclusive_group(required=True)
        source.add_argument("--api")
        source.add_argument("--node")
        chain_limits(sub)
        sub.add_argument("--keeper", required=True)
        sub.add_argument("--holdings", required=True)
        sub.add_argument("--epoch", type=int, required=name == "check")
        if name == "prove":
            sub.add_argument("store")
            sub.add_argument("out")
        else:
            sub.add_argument("proof")
    return parser.parse_args(argv)


def main(argv) -> int:
    args = parse(argv)
    try:
        if args.command == "mirror":
            total, new = mirror(args.source, args.index, Store(args.store), args.per_minute)
            print(f"OK {total} objects held and checked, {new} downloaded")
        elif args.command in ("holdings", "get-holdings"):
            data = build_holdings(args.index, Store(args.store)) if args.command == "holdings" \
                else get_holdings(args.source, args.index, args.per_minute)
            write_file(args.out, data)
            print(f"OK holdings sha256 {hashlib.sha256(data).hexdigest()}")
        else:
            holdings, kind = read_limited(args.holdings, HOLDINGS_MAX), chain.NodeApi if args.node else chain.ChainApi
            api = kind(args.node or args.api, per_minute=args.per_minute, max_reads=args.max_reads)
            if args.command == "prove":
                epoch = newest_epoch(api.tip()) if args.epoch is None else args.epoch
                write_file(args.out, prove(api, epoch, args.keeper, holdings, Store(args.store)))
                print(f"OK proof for {args.keeper}, epoch {epoch}\n{LIMITS}")
            else:
                check(api, args.epoch, args.keeper, holdings, read_limited(args.proof, av.MAX_BLOCK))
                last = seed_heights(args.epoch)[-1]
                print(f"OK {args.keeper} could produce the archive bytes asked for, after block {last} "
                      f"({api.block(last).get('timestamp')})\n{LIMITS}")
        return 0
    except (ValueError, KeyError, TypeError, OSError, RecursionError) as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
