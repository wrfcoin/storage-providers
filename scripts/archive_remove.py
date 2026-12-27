#!/usr/bin/env python3
"""Take one station's days off this server, without its neighbours. Rarely needed, for example after a legal order.

  archive_remove.py SETTINGS STATION            says what would change; changes nothing
  archive_remove.py SETTINGS STATION --apply    does it

SETTINGS is the file of the daily run (`archive_daily.py`); run this on the same host.

What it does: every day that holds the station is built again without it, from the files on this server. The day gets
new files, a new list and a new entry in the index. The other stations' readings stay available, under new addresses.
The new archive is switched on in one step, and the files with the old addresses are deleted here.

What it cannot do: copies that other people hold stay as they are, and nobody can recall them. Whoever has the lists of
before and after can see which station was taken out.

THE WHOLE PROCEDURE
  1. Stop the station first, or the next day brings it back: its owner says no, or an operator runs
     `scripts/hold-station-archive.ts --station STATION` in the backend.
  2. Run this without --apply and read what it says. Then run it with --apply.
  3. Ask from outside for one of the printed old addresses: the answer must be 404. If a cache in front of the server
     still has it, empty that cache for these addresses.
  4. Our own second copy (`archive_mirror.py`) now stops and names the changed days. Allow exactly those days there, and
     if the old files have to go too, delete the addresses it prints.
"""
import argparse
import fcntl
import importlib.util
import os
import re
import shutil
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


daily = _load("archive_daily")
index_tool, days_tool, publisher = daily.index_tool, daily.days_tool, daily.publisher
keeper, av = daily.keeper, daily.av


def without(data: bytes, day: str, code: str, load):
    """(new list, its new files, stations left) of one day; None when the station is not in it."""
    old = keeper.manifest_of(data)
    if old is not None:  # format 1: one file for each station
        entries = [entry for entry in old["entries"] if entry["name"] != f"{code}-{day}.json"]
        if len(entries) == len(old["entries"]):
            return None
        return keeper.canonical({**old, "entries": entries}), [], len(entries)
    if not any(code in file["stations"] for file in days_tool.read_list(data)[0]["files"]):
        return None
    head, rows, _ = days_tool.read_day(data, load)
    del rows[code]
    if not rows:
        return b"", [], 0
    new, files = days_tool.build(head, rows)
    return new, list(files.values()), len(rows)


def remove(settings: dict, code: str, apply: bool, say=print) -> int:
    """The number of days that change. Under the lock of the daily run."""
    if not daily.station_day.STATION_RE.fullmatch(code):
        raise ValueError("a station code looks like st_ and 12 hex digits")
    state, archive = settings["state"], daily.Archive(settings["archive"])
    with keeper.open_lock(os.path.join(state, "lock")) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("the daily run is going on; try again when it has ended") from None
        record = daily.Record(state)
        record.finished(archive)  # refuses when a published day is gone
        before, manifest = archive.index()
        if before is None:
            raise ValueError("nothing is published here")
        work, name = tempfile.mkdtemp(prefix="work-", dir=state), None
        try:
            root = os.path.join(work, "store")
            archive.copy_to(root)
            store = keeper.Store(root)
            entries, objects, changed = [], [], 0
            for entry in manifest["entries"]:
                if entry["name"] == index_tool.README:
                    entries.append(entry)
                    continue
                matched = re.fullmatch(r"station-days-([0-9]{4}-[0-9]{2}-[0-9]{2})\.json", entry["name"])
                if matched is None:
                    raise ValueError("the published index holds something that is not a station day")
                day = matched[1]
                new = without(store.read(entry["cid"]), day, code, store.read)
                if new is None:
                    entries.append(entry)
                    continue
                data, files, left = new
                changed += 1
                record.days[day] = left
                say(f"{day}: built again with {left} other stations" if left else f"{day}: no other station, the day goes")
                if left:
                    entries.append(index_tool.entry_for(entry["name"], data))
                    objects += [*files, data]
            if not changed:
                say("this station is in no archived day")
                return 0
            if not entries:
                raise ValueError("nothing would be left in the archive; take the whole archive offline by hand instead")
            after = index_tool.write_index(root, entries, objects)
            gone = sorted(keeper.walk(before, store.read) - keeper.walk(after, store.read))
            say("addresses that end on this server:" if apply else "addresses that would end on this server:")
            for cid in gone:
                say(f"  {cid}")
            privacy = publisher.Privacy(keeper.read_limited(settings["privateWords"], av.MAX_BLOCK))
            if not apply:
                publisher.publish(after, store, os.path.join(work, "release"), privacy)
                say("nothing was changed; run it again with --apply")
                return changed
            old, name = archive.current(), archive.new_release()
            publisher.publish(after, store, os.path.join(archive.releases, name), privacy)
            record.save()  # before the switch: a day that is empty now must not look lost, or be made again
            archive.switch(name)
            shutil.rmtree(os.path.join(archive.releases, old))
            say(f"done. The index is now {after}. Copies held by others stay as they are.")
            return changed
        finally:
            shutil.rmtree(work, ignore_errors=True)
            if name is not None and archive.current() != name:
                shutil.rmtree(os.path.join(archive.releases, name), ignore_errors=True)


def main(argv) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("settings")
    parser.add_argument("station")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        remove(daily.read_settings(args.settings), args.station, args.apply)
        return 0
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RecursionError) as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
