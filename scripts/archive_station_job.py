#!/usr/bin/env python3
"""Prepare the station days that may go into a permanent archive. Opt-in per station owner; the default is nobody.

  archive_station_job.py --api URL --day YYYY-MM-DD [--approved FILE] [--station st_...] OUT_FOLDER

The approved list names the stations whose owners agreed to a permanent public copy:

  {"schema":"wrfcoin-station-day-approvals/v1","stations":[{"alias":"st_...","id":"mob-... or pws-..."}]}

Accepts only station ids in the form the apps create today: `mob-` and 32 hex digits (phone) or `pws-` and 16 hex
digits (website); an older station needs a new id first. The id must also give the approved alias. Keep the list
private: the id is used for these two checks only and never appears in a file, the manifest or a message.

A file is not anonymous: its station code can be linked to the station and its owner, and the readings match the
public station history.

Without a list no station is approved, so nothing is read and nothing is written. `--station` narrows the run to
one approved station; a station that is not on the list is refused before any request is made.

PERMANENT: once a file is archived anyone can copy it, and no copy can be recalled. An owner who changes their mind
can stop new days, not remove old ones. This script only fills OUT_FOLDER (new or empty) with the files and a
manifest. It archives nothing itself.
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


station_day = _load("archive_station_day")
keeper, av, chain = station_day.keeper, station_day.av, station_day.chain
APPROVALS_SCHEMA = "wrfcoin-station-day-approvals/v1"
# The two forms the apps create today: phone and website.
OPAQUE_ID_RE = re.compile(r"mob-[0-9a-f]{32}|pws-[0-9a-f]{16}")


def alias_of(station_id: str) -> str:
    """The public alias of a station id."""
    return "st_" + hashlib.sha256(b"wrfcoin-station-alias-v1:" + station_id.encode()).hexdigest()[:12]


def approved_stations(data: bytes) -> list:
    """The approved aliases. One bad entry refuses the whole list. Messages give the entry's number, never its id."""
    try:
        value = json.loads(data)
    except ValueError:
        raise ValueError("the approved station list is not valid JSON") from None
    if not isinstance(value, dict) or set(value) != {"schema", "stations"} \
            or value["schema"] != APPROVALS_SCHEMA or not isinstance(value["stations"], list):
        raise ValueError("not an approved station list")
    aliases = []
    for number, entry in enumerate(value["stations"], 1):
        if not isinstance(entry, dict) or set(entry) != {"alias", "id"} \
                or not all(isinstance(text, str) for text in entry.values()):
            raise ValueError(f"entry {number} of the approved list is malformed")
        if not OPAQUE_ID_RE.fullmatch(entry["id"]):
            raise ValueError(f"entry {number} of the approved list: this station needs a new id first")
        if alias_of(entry["id"]) != entry["alias"]:
            raise ValueError(f"entry {number} of the approved list: the id does not give this alias")
        if entry["alias"] in aliases:
            raise ValueError(f"entry {number} of the approved list is a duplicate")
        aliases.append(entry["alias"])
    return sorted(aliases)


def build_day(api, approved: list, day: str) -> tuple:
    """({alias: file bytes}, stations without readings). Writes nothing."""
    built, silent = {}, 0
    for name in approved:
        try:
            built[name] = station_day.build(api, name, day)
        except station_day.NoReadings:
            silent += 1
    return built, silent


def write_day(built: dict, day: str, folder: str) -> None:
    """The files and their manifest, in a new or empty folder."""
    os.makedirs(folder, exist_ok=True)
    if os.listdir(folder):
        raise ValueError("the output folder is not empty")
    paths = [os.path.join(folder, f"{name}-{day}.json") for name in built]
    for path, data in zip(paths, built.values()):
        keeper.write_file(path, data, public=False)
    keeper.write_file(os.path.join(folder, "manifest.json"), av.build_manifest(paths), public=False)


def prepare(api, approved: list, day: str, folder: str, station=None) -> tuple:
    """(files written, stations without readings). Every file is built before the first one is written."""
    if station is not None and station not in approved:
        raise ValueError("this station's owner has not approved a permanent archive")
    built, silent = build_day(api, approved if station is None else [station], day)
    if built:
        write_day(built, day, folder)
    return len(built), silent


def main(argv) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api", required=True)
    parser.add_argument("--day", required=True)
    parser.add_argument("--approved")
    parser.add_argument("--station")
    keeper.chain_limits(parser)
    parser.add_argument("folder")
    args = parser.parse_args(argv)
    try:
        approved = approved_stations(keeper.read_limited(args.approved, av.MAX_BLOCK)) if args.approved else []
        api = chain.ChainApi(args.api, per_minute=args.per_minute, max_reads=args.max_reads)
        written, silent = prepare(api, approved, args.day, args.folder, args.station)
        print(f"OK {len(approved)} stations approved, {written} files prepared, {silent} without readings")
        return 0
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RecursionError) as error:
        print(f"FAIL {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
