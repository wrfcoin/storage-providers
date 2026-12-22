#!/usr/bin/env python3
"""Add one finished day of station files to the public station-day archive. Python standard library only.

  archive_index.py STORE DAY_FOLDER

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


station_day = _load("archive_station_day")
keeper, av = station_day.keeper, station_day.av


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


def add_day(root: str, folder: str) -> tuple:
    """(index CID, whether anything was added)."""
    day, manifest, files = read_day(folder)
    store, path = keeper.Store(root), os.path.join(root, "index.json")
    entries = []
    if os.path.exists(path):
        index = keeper.manifest_of(av.read_object(path))
        if index is None:
            raise ValueError("the store's index.json is damaged")
        entries = index["entries"]
        keeper.walk(av.raw_cid_v1(av.read_object(path)), store.read)  # a damaged store must not grow
    name, cid = f"station-days-{day}.json", av.raw_cid_v1(manifest)
    old = next((entry for entry in entries if entry["name"] == name), None)
    if old:
        if old["cid"] != cid:
            raise ValueError(f"{day} is already in the archive with other content; archived days never change")
        return av.raw_cid_v1(av.read_object(path)), False
    entries = sorted([*entries, {"name": name, "cid": cid, "sha256": av.digest_from_cid(cid).hex(),
                                 "bytes": len(manifest)}], key=lambda entry: entry["name"])
    data = keeper.canonical({"schema": av.MANIFEST_SCHEMA, "entries": entries})
    if len(data) > av.MAX_BLOCK:
        raise ValueError("the index is larger than one archive object")
    index_cid = av.raw_cid_v1(data)
    for object_cid, body in [*files.items(), (cid, manifest), (index_cid, data)]:
        store.write(object_cid, body)
    keeper.write_file(path, data)  # last: a run cut off earlier leaves the old index in force
    return index_cid, True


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
