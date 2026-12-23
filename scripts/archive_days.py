#!/usr/bin/env python3
"""Archive format 2: one UTC day of many stations. Read it, or check one station against the chain.

  archive_days.py read  --index CID STORE DAY STATION              one station's readings, one row a line
  archive_days.py check --index CID --api URL STORE DAY STATION    the same rows, read from the chain again

STORE is a copy made by `archive_keeper.py mirror`. Both commands also understand days in format 1.

A day is a list and as many files as it needs, each at most 1 MiB:

  list  {"schema":"wrfcoin-station-day-list/v2", HEAD, "files":[{"cid","bytes","stations":["st_...",...]}]}
  file  {"schema":"wrfcoin-station-days/v2", HEAD, "fields":[...], "stations":[{"station":"st_...","readings":[[...],...]}]}
  HEAD  "chainId","networkId","genesisHash","day","firstBlock":{"height","hash"},"lastBlock":{"height","hash"}

`genesisHash` is the hash of block 1. A test network that starts again may keep its chain id, so the ids alone would not
say which chain it was.

Stations are sorted by code and fill the files in that order. A station that no longer fits starts the next file. Only a
station that is larger than a whole file is cut, after the last row that fits, and goes on in the next one. So the same
readings always give the same bytes, and `read_day` accepts no other way of writing them.
"""
import argparse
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

FILE_SCHEMA, LIST_SCHEMA = "wrfcoin-station-days/v2", keeper.DAY_LIST_SCHEMA
FIELDS = ["height", "observedAt", *station_day.FIELDS]
NETWORK = ("chainId", "networkId", "genesisHash")
HEAD = (*NETWORK, "day", "firstBlock", "lastBlock")


def check_network(value: dict) -> dict:
    """The three fields that say which chain this is."""
    network = {key: value.get(key) for key in NETWORK}
    if not all(isinstance(text, str) for text in network.values()) \
            or not re.fullmatch(r"[0-9]{1,20}", network["chainId"]) or not re.fullmatch(r"[a-z0-9-]{1,32}", network["networkId"]) \
            or not re.fullmatch(r"[0-9a-f]{64}", network["genesisHash"]):
        raise ValueError("the network needs a chain id, a network id and the hash of block 1")
    return network


def make_head(network: dict, day: str, first: dict, last: dict) -> dict:
    head = {**check_network(network), "day": day, "firstBlock": first, "lastBlock": last}
    station_day.day_edges(day)
    for block in (first, last):
        if not isinstance(block, dict) or set(block) != {"height", "hash"} or type(block["height"]) is not int \
                or not isinstance(block["hash"], str) or not re.fullmatch(r"[0-9a-f]{64}", block["hash"]):
            raise ValueError("a block needs a height and a hash")
    if not 1 <= first["height"] <= last["height"]:
        raise ValueError("the day's blocks are in the wrong order")
    return head


def check_rows(rows, head: dict) -> None:
    if not isinstance(rows, list) or not rows:
        raise ValueError("a station needs at least one reading")
    height = head["firstBlock"]["height"]
    for row in rows:
        if not isinstance(row, list) or len(row) != len(FIELDS) or type(row[0]) is not int \
                or not height <= row[0] <= head["lastBlock"]["height"] or not (row[1] is None or type(row[1]) is int):
            raise ValueError("a reading is malformed or out of place")
        height = row[0]
        for value in row[2:]:
            if type(station_day.number(value)) is not type(value):  # 72.0 is written as 72
                raise ValueError("a number is not in its standard spelling")


def size(value) -> int:
    return len(keeper.canonical(value)) - 1


def build(head: dict, stations: dict) -> tuple:
    """(list bytes, {CID: file bytes}). `stations` is {code: rows}, all with at least one row."""
    if not stations:
        raise ValueError("a day without readings has no files")
    empty = size({"schema": FILE_SCHEMA, **head, "fields": FIELDS, "stations": []}) + 1  # with the line end
    room = av.MAX_BLOCK - empty
    files, current, used = [], [], 0

    def close():
        nonlocal current, used
        files.append(current)
        current, used = [], 0
    for code in sorted(stations):
        rows = stations[code]
        if not station_day.STATION_RE.fullmatch(code):
            raise ValueError("a station code looks like st_ and 12 hex digits")
        check_rows(rows, head)
        while rows:
            entry = {"station": code, "readings": rows}
            need = size(entry) + (1 if current else 0)
            if used + need <= room:
                current.append(entry)
                used += need
                break
            if current:
                close()
                continue
            fits, total = 0, size({"station": code, "readings": []})
            for row in rows:
                total += size(row) + (1 if fits else 0)
                if total > room:
                    break
                fits += 1
            current.append({"station": code, "readings": rows[:fits]})
            close()
            rows = rows[fits:]
    if current:
        close()
    listed, objects = [], {}
    for entries in files:
        data = keeper.canonical({"schema": FILE_SCHEMA, **head, "fields": FIELDS, "stations": entries})
        cid = av.raw_cid_v1(data)
        objects[cid] = data
        listed.append({"cid": cid, "bytes": len(data), "stations": [entry["station"] for entry in entries]})
    day_list = keeper.canonical({"schema": LIST_SCHEMA, **head, "files": listed})
    if len(day_list) > av.MAX_BLOCK:
        raise ValueError("the day's list is larger than one archive object")
    return day_list, objects


def strict(data: bytes, schema: str, rest: set) -> tuple:
    """(value, head) of a list or a file: exactly the known keys, in the one accepted spelling."""
    value = json.loads(data)
    if not isinstance(value, dict) or value.get("schema") != schema or set(value) != {"schema", *HEAD, *rest}:
        raise ValueError("not a station day list or file of format 2")
    if keeper.canonical(value) != data:
        raise ValueError("a list or file is not in its standard spelling")
    return value, make_head(value, value["day"], value["firstBlock"], value["lastBlock"])


def read_list(data: bytes) -> tuple:
    """(value, head). Which file holds which station, checked as far as the list alone allows."""
    value, head = strict(data, LIST_SCHEMA, {"files"})
    if not isinstance(value["files"], list) or not value["files"]:
        raise ValueError("a day's list names no file")
    before = ""
    for number, entry in enumerate(value["files"]):
        if not isinstance(entry, dict) or set(entry) != {"cid", "bytes", "stations"} or type(entry["bytes"]) is not int \
                or not 0 < entry["bytes"] <= av.MAX_BLOCK or not isinstance(entry["stations"], list) or not entry["stations"]:
            raise ValueError("an entry of the day's list is malformed")
        keeper.check_cid(entry["cid"])
        for place, code in enumerate(entry["stations"]):
            # Only a station that was cut stands in two files: last in one, first in the next.
            again = number > 0 and place == 0 and code == before
            if not isinstance(code, str) or not station_day.STATION_RE.fullmatch(code) or not (code > before or again):
                raise ValueError("the stations of the day's list are malformed or not sorted")
            before = code
    return value, head


def read_file(entry: dict, head: dict, load) -> list:
    """The stations of one file, after checking it against the list that names it."""
    data = load(entry["cid"])
    if not av.verify(entry["cid"], data) or len(data) != entry["bytes"]:
        raise ValueError("a file does not match its address")
    value, own = strict(data, FILE_SCHEMA, {"fields", "stations"})
    if {key: own[key] for key in NETWORK} != {key: head[key] for key in NETWORK}:
        raise ValueError("a file belongs to another network than its list")
    if own != head or value["fields"] != FIELDS:
        raise ValueError("a file belongs to another day than its list")
    stations = value["stations"]
    if not isinstance(stations, list) or not all(isinstance(s, dict) and set(s) == {"station", "readings"} for s in stations) \
            or [s["station"] for s in stations] != entry["stations"]:
        raise ValueError("a file does not hold the stations its list names")
    for station in stations:
        check_rows(station["readings"], head)
    return stations


def read_day(data: bytes, load) -> tuple:
    """(head, {code: rows}, {CID: file bytes}) after checking the list and every file."""
    value, head = read_list(data)
    rows = {}
    for entry in value["files"]:
        for station in read_file(entry, head, load):
            rows.setdefault(station["station"], []).extend(station["readings"])
    again, files = build(head, rows)
    if again != data:
        raise ValueError("the day is not divided into files in the standard way")
    return head, rows, files


def read_station(data: bytes, code: str, load) -> tuple:
    """(head, rows) of one station. Loads only the file that holds it, or the files if it was cut."""
    value, head = read_list(data)
    wanted = [entry for entry in value["files"] if code in entry["stations"]]
    if not wanted:
        raise ValueError("this station is not in that day")
    return head, [row for entry in wanted for s in read_file(entry, head, load) if s["station"] == code for row in s["readings"]]


def as_rows(readings: list) -> list:
    return [[reading[field] for field in FIELDS] for reading in readings]


def day_head(api, network: dict, day: str) -> dict:
    """The head of a finished day, after making sure that `api` answers for this network."""
    if api.block_hash(1).hex() != check_network(network)["genesisHash"]:
        raise ValueError("the server answers for another network: block 1 is not the expected one")
    first, last = station_day.window(api, day)
    station_day.check_window(api, day, first, last)
    return make_head(network, day, *({"height": h, "hash": api.block_hash(h).hex()} for h in (first, last)))


def chain_rows(api, code: str, head: dict) -> list:
    return as_rows(station_day.read_readings(api, code, head["firstBlock"]["height"], head["lastBlock"]["height"]))


def find_day(index: str, day: str, load) -> bytes:
    """The list of one day: format 2, or the manifest of format 1."""
    manifest = keeper.manifest_of(load(keeper.check_cid(index)))
    found = [entry["cid"] for entry in manifest["entries"] if entry["name"] == f"station-days-{day}.json"] if manifest else []
    if not found:
        raise ValueError("this day is not in the archive")
    return load(found[0])


def station_rows(index: str, day: str, code: str, load, api=None) -> list:
    """One station's rows from either format. With `api` they are also compared with the chain."""
    data = find_day(index, day, load)
    old = keeper.manifest_of(data)
    if old is None:
        head, rows = read_station(data, code, load)
        if head["day"] != day:
            raise ValueError("the index names another day than the list")
        if api is not None and (day_head(api, head, day) != head or chain_rows(api, code, head) != rows):
            raise ValueError("the archive does not match the chain")
        return rows
    found = [entry["cid"] for entry in old["entries"] if entry["name"] == f"{code}-{day}.json"]
    if not found:
        raise ValueError("this station is not in that day")
    file = load(found[0])
    value = json.loads(file)
    station_day.check_fields(value)
    if (value["schema"], value["station"], value["day"]) != (station_day.SCHEMA, code, day):
        raise ValueError("the file belongs to another station or day")
    if api is not None:
        station_day.check(api, file)
    return as_rows(value["readings"])


def main(argv) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("read", "check"):
        command = commands.add_parser(name)
        command.add_argument("--index", required=True)
        if name == "check":
            command.add_argument("--api", required=True)
            keeper.chain_limits(command)
        for argument in ("store", "day", "station"):
            command.add_argument(argument)
    args = parser.parse_args(argv)
    try:
        api = chain.ChainApi(args.api, per_minute=args.per_minute, max_reads=args.max_reads) if args.command == "check" else None
        rows = station_rows(args.index, args.day, args.station, keeper.Store(args.store).read, api)
        if api is None:
            print(json.dumps(FIELDS))
            for row in rows:
                print(json.dumps(row))
        else:
            print(f"OK {args.station} {args.day}: {len(rows)} readings, the same as on the chain according to {args.api}")
        return 0
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RecursionError) as error:
        print(f"FAIL {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
