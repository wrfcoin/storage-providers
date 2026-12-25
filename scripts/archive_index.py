#!/usr/bin/env python3
"""Add one finished day of station files to the public station-day archive. Python standard library only.

  archive_index.py STORE DAY_FOLDER

This command adds a day of format 1, one file for each station, as the trials used. The daily run writes format 2
(`archive_days.py`) through the functions below. An index may hold days of both.

DAY_FOLDER is what `archive_station_job.py` made: station-day files and their manifest. Only that kind of file is
accepted, so nothing else can end up in the public index by mistake. STORE keeps every object ever added and
`index.json`, a manifest with one entry per day. The printed index address is the input for `archive_publish.py`.

A day is added once. Adding the same folder again changes nothing; a different version of a day already in the index
is refused, because archived copies are permanent.
"""
import argparse
import importlib.util
import json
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


station_day, days = _load("archive_station_day"), _load("archive_days")
keeper, av = station_day.keeper, station_day.av
README = "README.txt"


def read_day(folder: str) -> tuple:
    """(day, manifest bytes, {CID: file bytes}) after checking every file; nothing in the folder may be left over."""
    manifest = av.read_object(os.path.join(folder, "manifest.json"))
    value = keeper.manifest_of(manifest)
    if value is None or keeper.canonical(value) != manifest:
        raise ValueError("the day folder has no usable manifest")
    names = [entry["name"] for entry in value["entries"]]
    if sorted(os.listdir(folder)) != sorted([*names, "manifest.json"]):
        raise ValueError("the day folder and its manifest do not list the same files")
    days, files = set(), {}
    for entry in value["entries"]:
        data = av.read_object(os.path.join(folder, entry["name"]))
        if not av.verify(keeper.check_cid(entry["cid"]), data) or len(data) != entry["bytes"]:
            raise ValueError(f"{entry['name']} does not match the manifest")
        content = json.loads(data)
        if not isinstance(content, dict) or content.get("schema") != station_day.SCHEMA:
            raise ValueError(f"{entry['name']} is not a station day file")
        station_day.check_fields(content)
        station_day.day_edges(content["day"])
        if not station_day.STATION_RE.fullmatch(content["station"]) or keeper.canonical(content) != data \
                or entry["name"] != f"{content['station']}-{content['day']}.json":
            raise ValueError(f"{entry['name']} is not a station day file")
        days.add(content["day"])
        files[entry["cid"]] = data
    if len(days) != 1:
        raise ValueError("the folder must hold exactly one day")
    return days.pop(), manifest, files


def day_name(day: str) -> str:
    return f"station-days-{day}.json"


def entry_for(name: str, data: bytes) -> dict:
    cid = av.raw_cid_v1(data)
    return {"name": name, "cid": cid, "sha256": av.digest_from_cid(cid).hex(), "bytes": len(data)}


def read_index(root: str) -> list:
    """The entries of the store's index, after checking everything it names: a damaged store must not grow."""
    path = os.path.join(root, "index.json")
    if not os.path.lexists(path):
        return []
    data = av.read_object(path)
    index = keeper.manifest_of(data)
    if index is None:
        raise ValueError("the store's index.json is damaged")
    keeper.walk(av.raw_cid_v1(data), keeper.Store(root).read)
    return index["entries"]


def write_index(root: str, entries: list, objects: list) -> str:
    """Store the new objects and an index with these entries. Returns the index CID."""
    store = keeper.Store(root)
    data = keeper.canonical({"schema": av.MANIFEST_SCHEMA, "entries": sorted(entries, key=lambda entry: entry["name"])})
    if len(data) > av.MAX_BLOCK:
        raise ValueError("the index is larger than one archive object")
    cid = av.raw_cid_v1(data)
    for body in [*objects, data]:
        store.write(av.raw_cid_v1(body), body)
    keeper.write_file(os.path.join(root, "index.json"), data)  # last: a run cut off earlier leaves the old index in force
    return cid


def put(root: str, name: str, data: bytes, objects: list) -> tuple:
    """(index CID, whether anything was added). An entry that is there never changes."""
    entries = read_index(root)
    entry = entry_for(name, data)
    old = next((other for other in entries if other["name"] == name), None)
    if old:
        if old["cid"] != entry["cid"]:
            raise ValueError(f"{name} is already in the archive with other content; archived days never change")
        return av.raw_cid_v1(av.read_object(os.path.join(root, "index.json"))), False
    return write_index(root, [*entries, entry], [*objects, data]), True


def add_day(root: str, folder: str) -> tuple:
    """Add a day of format 1, as archive_station_job.py made it."""
    day, manifest, files = read_day(folder)
    return put(root, day_name(day), manifest, list(files.values()))


def add_list(root: str, day_list: bytes, files: dict) -> tuple:
    """Add a day of format 2. Every day of format 2 in one archive belongs to the same network."""
    head, _, _ = days.read_day(day_list, files.__getitem__)
    store = keeper.Store(root)
    for entry in read_index(root):
        other = store.read(entry["cid"])
        if keeper.day_list_files(other) and days.check_network(days.read_list(other)[1]) != days.check_network(head):
            raise ValueError("this archive belongs to another network; start a new one")
    return put(root, day_name(head["day"]), day_list, list(files.values()))


def set_readme(root: str, text: bytes) -> str:
    """The text that explains the archive. The only entry that may be replaced."""
    entries = [entry for entry in read_index(root) if entry["name"] != README]
    return write_index(root, [*entries, entry_for(README, text)], [text])


def main(argv) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("store")
    parser.add_argument("folder")
    args = parser.parse_args(argv)
    try:
        cid, added = add_day(args.store, args.folder)
        print(f"OK index {cid} ({'day added' if added else 'no change'})")
        return 0
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RecursionError) as error:
        print(f"FAIL {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
