#!/usr/bin/env python3
"""Turn one station's chain readings for one UTC day into an archive file that anyone can rebuild.

  archive_station_day.py build --api URL --station st_... --day YYYY-MM-DD OUT
  archive_station_day.py check --api URL FILE

This tool writes and checks local files. It archives nothing. Putting station days into an archive is a separate
step (`archive_station_job.py`) that handles only stations whose owners said yes, because archived copies are
PERMANENT: anyone can copy them and nobody can recall them.

The file names the station by its public alias and carries no position, owner or raw station id. A file is not
anonymous: its station code can be linked to the station and its owner, and the readings match the public station
history.

The file holds the readings in every block whose timestamp falls in that UTC day. `check` reads the same blocks
again through URL and requires the very same bytes. It is as trustworthy as the server behind URL: use your own
node's backend to trust nobody else.

Missing readings are not detectable from one server. If the server leaves a reading out, `build` cannot know, and
`check` against the same server still passes. Checking against a second, independent server would show it.

Attestation counts and provenance are left out because the chain can still change them after the day ends.
"""
import argparse
import datetime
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
av, chain = keeper.av, keeper.chain

SCHEMA = "wrfcoin-station-day/v1"
STATION_RE = re.compile(r"st_[0-9a-f]{12}")
FIELDS = ("temperatureC", "humidityPct", "pressureHpa", "windSpeedMs", "precipitationMm", "dewpointC")
# The only fields a file may have, and the only ones the server may send. Anything new stops the build, so a
# later server change (a cell id, a distance, a reference station) cannot slip into a permanent file.
FILE_KEYS = {"schema", "station", "day", "readings", "firstBlock", "lastBlock"}
READING_KEYS = {"height", "observedAt", *FIELDS}
DROPPED_READING_KEYS = {"provenanceClass", "attestation"}
PAGE_KEYS = {"station", "window", "observations", "next", "chainHeight"}
STATION_KEYS = {"alias", "latitude", "longitude"}
PAGE = 500
MAX_PAGES = 200
HISTORY_WINDOW = 33_600  # backend public-station-history-routes.ts, inclusive
BLOCK_SECONDS = 77  # only a first guess when looking for the day's edges
UTC = datetime.timezone.utc


def day_edges(day: str):
    if not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        raise ValueError("a day looks like 2026-12-20")
    start = datetime.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC)
    return start, start + datetime.timedelta(days=1)


def block_time(api, height: int) -> datetime.datetime:
    text = api.block(height).get("timestamp")
    # Nanosecond timestamps: keep six digits, which older Python versions can read. Cutting never crosses midnight.
    match = re.fullmatch(r"([0-9]{4}(?:-[0-9]{2}){2}T[0-9]{2}(?::[0-9]{2}){2})(?:\.([0-9]+))?(?:Z|\+00:00)", str(text))
    if not match:
        raise ValueError(f"block {height} has no UTC timestamp")
    fraction = (match.group(2) or "0")[:6].ljust(6, "0")
    return datetime.datetime.strptime(f"{match.group(1)}.{fraction}", "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=UTC)


def first_block_from(api, moment, tip: int) -> int:
    """The first height at or after `moment`, by widening from a guess and then halving."""
    if block_time(api, tip) < moment:
        raise ValueError("the chain has not reached the end of that day")
    high, step = tip, max(1, int((block_time(api, tip) - moment).total_seconds() / BLOCK_SECONDS) + 20)
    while True:
        low = max(1, high - step)
        if block_time(api, low) < moment:
            break
        if low == 1:
            return 1
        high, step = low, step * 2 if low == high else max(40, step // 4)
    while high - low > 1:
        gap = (block_time(api, high) - block_time(api, low)).total_seconds()
        share = (moment - block_time(api, low)).total_seconds() / gap if gap > 0 else 0.5
        middle = min(high - 1, max(low + 1, low + round((high - low) * share)))
        if block_time(api, middle) < moment:
            low = middle
        else:
            high = middle
        if high - low > 1:  # one plain halving per round keeps uneven block times from making this slow
            middle = (low + high) // 2
            if block_time(api, middle) < moment:
                low = middle
            else:
                high = middle
    return high


def check_window(api, day: str, first: int, last: int) -> None:
    start, end = day_edges(day)
    if first > 1 and block_time(api, first - 1) >= start:
        raise ValueError("the file starts too late: an earlier block belongs to this day")
    if not start <= block_time(api, first) < end or not start <= block_time(api, last) < end:
        raise ValueError("the file's blocks are not inside its day")
    if block_time(api, last + 1) < end:
        raise ValueError("the file ends too early: a later block belongs to this day")


class NoReadings(ValueError):
    """The day was read in full and the server listed nothing for this station."""


def only(value, allowed, what: str) -> None:
    extra = set(value) - set(allowed)
    if extra:
        raise ValueError(f"{what} has a field that is not on the allow-list: {sorted(extra)[0]}")


def check_fields(value: dict) -> None:
    only(value, FILE_KEYS, "the file")
    only(value["firstBlock"], {"height", "hash"}, "a block")
    only(value["lastBlock"], {"height", "hash"}, "a block")
    for row in value["readings"]:
        only(row, READING_KEYS, "a reading")


def number(value):
    if value is None:
        return None
    if type(value) not in (int, float) or value != value or value in (float("inf"), float("-inf")):
        raise ValueError("a reading is not a number")
    # One spelling per value, whichever server answered: 72.0 becomes 72, and -0.0 becomes 0.
    return int(value) if value == int(value) else value


def read_readings(api, station: str, first: int, last: int):
    """Read one UTC day, resetting the API cursor at each inclusive height boundary."""
    if first < 1 or last < first:
        raise ValueError("invalid station history range")
    out = []
    pages = iter(range(MAX_PAGES))  # Preserve the request budget across the entire day.
    for start in range(first, last + 1, HISTORY_WINDOW):
        stop = min(last, start + HISTORY_WINDOW - 1)
        out.extend(_read_window(api, station, start, stop, pages))
    return out


def _read_window(api, station: str, first: int, last: int, pages):
    out, cursor, seen = [], "", set()
    for _ in pages:
        page = api.get(f"/api/public/station-history/{station}?fromHeight={first}&toHeight={last}{cursor}&limit={PAGE}")
        rows, tip = page.get("observations"), page.get("chainHeight")
        if not isinstance(rows, list) or page.get("station", {}).get("alias") != station:
            raise ValueError("unexpected answer from the station history read")
        only(page, PAGE_KEYS, "the server's answer")
        only(page["station"], STATION_KEYS, "the server's answer")
        for row in rows:
            only(row, READING_KEYS | DROPPED_READING_KEYS, "a reading")
            height, observed = row["height"], row["observedAt"]
            if type(height) is not int or not first <= height <= last or (out and height < out[-1]["height"]):
                raise ValueError("the station history read returned a reading out of place")
            if observed is not None and type(observed) is not int:
                raise ValueError("a reading has a bad time")
            out.append({"height": height, "observedAt": observed, **{f: number(row[f]) for f in FIELDS}})
        following = page.get("next")
        if following is None:
            if type(tip) is not int or tip < last:
                raise ValueError("the server has not read the whole day")
            return out
        position = (following["after"], following["offset"])
        if any(type(p) is not int or p < 0 for p in position) or position in seen:
            raise ValueError("the station history read does not advance")
        seen.add(position)
        cursor = f"&after={position[0]}&offset={position[1]}"
    raise ValueError("the station history read has too many pages")


def encode(api, station: str, day: str, first: int, last: int) -> bytes:
    check_window(api, day, first, last)
    readings = read_readings(api, station, first, last)
    if not readings:
        raise NoReadings("this station has no readings on that day")
    value = {
        "schema": SCHEMA, "station": station, "day": day, "readings": readings,
        "firstBlock": {"height": first, "hash": api.block_hash(first).hex()},
        "lastBlock": {"height": last, "hash": api.block_hash(last).hex()}}
    check_fields(value)
    data = keeper.canonical(value)
    if len(data) > av.MAX_BLOCK:
        raise ValueError("the day is larger than one archive object")
    return data


def window(api, day: str) -> tuple:
    """The first and last block of a finished day."""
    start, end = day_edges(day)
    tip = api.tip()
    stop = first_block_from(api, end, tip)
    if tip - stop < keeper.CONFIRMATIONS:
        raise ValueError("that day is too recent; its last blocks could still be replaced")
    return first_block_from(api, start, stop), stop - 1


def build(api, station: str, day: str) -> bytes:
    if not STATION_RE.fullmatch(station):
        raise ValueError("a station alias looks like st_ and 12 hex digits")
    return encode(api, station, day, *window(api, day))


def check(api, data: bytes) -> dict:
    value = json.loads(data)
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        raise ValueError("not a station day file")
    check_fields(value)
    station, first, last = value["station"], value["firstBlock"]["height"], value["lastBlock"]["height"]
    if not isinstance(station, str) or not STATION_RE.fullmatch(station) \
            or type(first) is not int or type(last) is not int or not 1 <= first <= last:
        raise ValueError("the file's header is malformed")
    if encode(api, station, value["day"], first, last) != data:
        raise ValueError("the file does not match the chain readings")
    return value


def main(argv) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("build")
    one.add_argument("--api", required=True)
    keeper.chain_limits(one)
    one.add_argument("--station", required=True)
    one.add_argument("--day", required=True)
    one.add_argument("out")
    two = commands.add_parser("check")
    two.add_argument("--api", required=True)
    keeper.chain_limits(two)
    two.add_argument("file")
    args = parser.parse_args(argv)
    try:
        api = chain.ChainApi(args.api, per_minute=args.per_minute, max_reads=args.max_reads)
        if args.command == "build":
            data = build(api, args.station, args.day)
            keeper.write_file(args.out, data, public=False)
        else:
            data = av.read_object(args.file)
            check(api, data)
        value = json.loads(data)
        print(f"OK {av.raw_cid_v1(data)} {value['station']} {value['day']} "
              f"{len(value['readings'])} readings")
        if args.command == "build":
            print("Not archived: this is a local file. Archived copies are permanent and cannot be recalled.")
        return 0
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RecursionError) as error:
        print(f"FAIL {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
