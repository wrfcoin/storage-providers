#!/usr/bin/env python3
"""Our own second copy of the public archive, on another machine. Python standard library only.

  archive_mirror.py SETTINGS                              get what is new, then check the whole copy
  archive_mirror.py SETTINGS --allow-changed-day DAY      the same, but accept that this one day has changed or is gone

SETTINGS is a file:

  {"schema":"wrfcoin-archive-mirror/v1",
   "from":"https://wrfcoin.com",                     the site that serves the archive
   "folder":"/var/lib/wrfcoin-second-copies/archive",
   "chainId":"888","networkId":"testnet","genesisHash":"<64 hex digits>",
   "minFreeGiB":30}                                  nothing is fetched when this disk would have less free

The last line is `OK: ...` with exit code 0, or `PROBLEM: ...` with exit code 1. OK means: this copy holds everything the
site's newest index names, and every file here matches its address.

THE RULES
  - Nothing is ever deleted or overwritten.
  - An archived day never changes. If the site's index has lost a day that is here, or holds it with other content, the
    run stops, names the day and keeps the copy as it is. So a damaged or emptied server cannot spread to the copy.
  - The one good reason for a changed day is `archive_remove.py`, which takes a station off the server. Then a person
    makes sure of that and allows exactly that day by name, once. It never happens by itself.
  - The old files of such a day stay here, and their addresses are printed. If they have to go too, a person deletes
    exactly those files from the folder `objects`.
"""
import argparse
import fcntl
import importlib.util
import json
import os
import re
import shutil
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


days = _load("archive_days")
keeper, av, chain = days.keeper, days.av, days.chain
SETTINGS_SCHEMA = "wrfcoin-archive-mirror/v1"
README = "README.txt"
PER_MINUTE = 25
GIB = 1024 ** 3


def read_settings(path: str) -> dict:
    value = json.loads(keeper.read_limited(path, av.MAX_BLOCK))
    if not isinstance(value, dict) or value.get("schema") != SETTINGS_SCHEMA \
            or set(value) != {"schema", "from", "folder", "minFreeGiB", *days.NETWORK}:
        raise ValueError("not a settings file for the archive mirror")
    if not isinstance(value["from"], str) or not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?", value["from"]):
        raise ValueError("the from setting must be a site without a path")
    if not isinstance(value["folder"], str) or not os.path.isabs(value["folder"]):
        raise ValueError("the folder setting must be an absolute path")
    if type(value["minFreeGiB"]) is not int or not 1 <= value["minFreeGiB"] <= 100_000:
        raise ValueError("the minFreeGiB setting must be a whole number of at least 1")
    days.check_network(value)
    return value


def day_entries(index: bytes) -> dict:
    """{day: CID} of an index."""
    manifest = keeper.manifest_of(index)
    if manifest is None:
        raise ValueError("the index is not an archive index")
    found = {}
    for entry in manifest["entries"]:
        name = re.fullmatch(r"station-days-([0-9]{4}-[0-9]{2}-[0-9]{2})\.json", entry["name"])
        if name:
            found[name[1]] = keeper.check_cid(entry["cid"])
        elif entry["name"] != README:
            raise ValueError("the index holds something that is not a station day")
    return found


def mirror(settings: dict, allowed=(), say=print, fetcher=chain.fetch, throttle=None, free=None) -> None:
    folder, spare = settings["folder"], settings["minFreeGiB"] * GIB
    for day in allowed:
        days.station_day.day_edges(day)
    throttle, free = throttle or chain.Throttle(PER_MINUTE), free or (lambda: shutil.disk_usage(folder).free)
    os.makedirs(folder, exist_ok=True)
    store, held_path = keeper.Store(folder), os.path.join(folder, "index.json")

    def fetch(name: str, limit: int) -> bytes:
        throttle.wait()
        return fetcher(f"{settings['from']}/ipfs/{name}", limit)

    fetched = 0

    def load(cid: str) -> bytes:
        nonlocal fetched
        if os.path.lexists(os.path.join(store.folder, cid)):
            return store.read(cid)  # a damaged file or symlink here stops the run; it is never replaced silently
        if free() - av.MAX_BLOCK < spare:
            raise ValueError(f"stopped before this disk has less than {settings['minFreeGiB']} GiB free")
        store.write(cid, fetch(cid, av.MAX_BLOCK))
        fetched += 1
        return store.read(cid)

    with keeper.open_lock(os.path.join(folder, "lock")) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("another run is going on") from None
        held = av.read_object(held_path) if os.path.lexists(held_path) else None
        if held is None and os.path.isdir(store.folder) and os.listdir(store.folder) and not os.path.exists(os.path.join(folder, "first-run")):
            raise ValueError("index.json is missing beside the files of this copy; somebody has to look")
        if held is None:
            keeper.write_file(os.path.join(folder, "first-run"), b"the first run has not ended yet\n")
        newest = json.loads(fetch("newest.json", 64 * 1024))
        if not isinstance(newest, dict) or newest.get("schema") != keeper.NEWEST_SCHEMA:
            raise ValueError("the site has no usable newest.json")
        cid = keeper.check_cid(newest["index"])
        # The index itself is small and is needed for the comparison, so it is the one file kept from a refused run.
        index = load(cid)
        ours, theirs = day_entries(held) if held else {}, day_entries(index)
        changed = [day for day in sorted(ours) if theirs.get(day) != ours[day]]
        for day in changed:
            if day not in allowed:
                what = "has other content" if day in theirs else "is gone"
                say(f"on the site, {day} {what}")
        if any(day not in allowed for day in changed):
            raise ValueError("an archived day must not change; nothing was accepted. If a station was taken off the server on "
                             "purpose, run this again with --allow-changed-day for each of these days")
        useless = [day for day in allowed if day not in changed]
        if useless:
            raise ValueError(f"{useless[0]} has not changed; nothing was accepted")
        network = days.check_network(settings)
        for day, address in theirs.items():
            data = load(address)
            if keeper.day_list_files(data):
                listed, head = days.read_list(data)
                if days.check_network(head) != network:
                    raise ValueError("the site's archive belongs to another network")
                if head["day"] != day:
                    raise ValueError("the index names another day than a list")
                for entry in listed["files"]:
                    days.read_file(entry, head, load)
            elif keeper.manifest_of(data) is None:
                raise ValueError("the index names something that is not a day")
        named = keeper.walk(cid, load)
        for other in sorted(set(os.listdir(store.folder)) - named):
            if not other.startswith(".part-"):  # left by a run that was cut off
                store.read(other)  # earlier files that the newest index no longer names
        old = set()
        for day in changed:
            old |= {ours[day], *names_of(store.read(ours[day]))}
        if index != held:
            if free() - len(index) < spare:
                raise ValueError(f"stopped before this disk has less than {settings['minFreeGiB']} GiB free")
            keeper.write_file(held_path, index)  # last: only a whole copy becomes the one we compare with
        if os.path.exists(os.path.join(folder, "first-run")):
            os.unlink(os.path.join(folder, "first-run"))
        for address in sorted(old - named):
            say(f"kept, though the site no longer names it: {address}")
        say(f"OK: {len(theirs)} days, {len(named)} files, all checked; {fetched} new")


def names_of(day_list: bytes) -> list:
    old = keeper.manifest_of(day_list)
    return [entry["cid"] for entry in old["entries"]] if old else keeper.day_list_files(day_list)


def main(argv) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("settings")
    parser.add_argument("--allow-changed-day", action="append", default=[], metavar="DAY")
    args = parser.parse_args(argv)
    try:
        mirror(read_settings(args.settings), args.allow_changed_day, say=lambda line: print(line, flush=True))
        return 0
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RecursionError) as error:
        print(f"PROBLEM: {error}", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
