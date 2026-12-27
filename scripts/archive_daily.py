#!/usr/bin/env python3
"""The daily archive run: every finished day of the last 7 that is not archived yet, oldest first.

  archive_daily.py SETTINGS

Runs on the backend's own host, as root because it asks Docker. Python standard library only. SETTINGS is a file:

  {"schema":"wrfcoin-archive-daily/v1",
   "publish":false,                          false = rehearsal: everything is made, checked and deleted again
   "firstDay":"2027-01-20",                  the first day of the archive; null is allowed in a rehearsal only
   "chainId":"888","networkId":"testnet",    the network, and the hash of its block 1. The run stops when the backend
   "genesisHash":"<64 hex digits>",          answers for another one, or when the archive belongs to another one
   "api":"http://127.0.0.1:8080",            the backend on this host, never the public website
   "container":"wrfcoin-backend",            the backend's container, which makes the private list
   "archive":"/var/lib/wrfcoin-archive",     public: releases/<name>/ipfs/... and the link `current`
   "state":"/var/lib/wrfcoin-archive-run",   private: the lock, the record of empty days and work in progress
   "privateWords":"/etc/wrfcoin-archive-words.json",
   "metrics":"/var/lib/node_exporter/textfile_collector/wrfcoin_station_archive.prom"}

One day is one step, and nothing is kept for later:
  1. The backend makes the private list of stations whose owners said yes. It comes through a pipe and is never on a
     disk. A station whose owner said no since that day is not on it.
  2. The day's readings are read, in memory only.
  3. The list is made again, and a station that is no longer on it is dropped. Then the day is written in format 2
     (`archive_days.py`) and added to a private copy of the published index.
  4. The new archive is written beside the old one and the link `current` is switched. Only now is the day archived.
Whatever fails before the switch is thrown away, and the next run starts the day again with a new list. A day without
any reading is written down as finished with 0 stations.

Real publishing also waits until `archive_readme.txt`, which goes into the archive, names the licence of the data.

It is gentle with the live site: at most 10 reads a minute and 1,200 a run (two hours). When the backend answers 429 or
5xx, or not at all, twice in a row, the run ends there and the next one goes on. The service unit adds a low priority and a time limit.

Messages and metrics hold counts and days, never a station.
"""
import argparse
import contextlib
import datetime
import fcntl
import importlib.util
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time


def _load(name):
    # `python3 -I` leaves this folder off the import path, so load the neighbours by file.
    if name not in sys.modules:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py")
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module
    return sys.modules[name]


job = _load("archive_station_job")
index_tool, publisher, days_tool = _load("archive_index"), _load("archive_publish"), _load("archive_days")
station_day, keeper, av, chain = job.station_day, job.keeper, job.av, job.chain

SETTINGS_SCHEMA, RECORD_SCHEMA = "wrfcoin-archive-daily/v1", "wrfcoin-archive-daily-record/v1"
DAYS_BACK = 7  # the backend's ARCHIVE_DAYS_BACK
PER_MINUTE, MAX_READS, RETRY_SECONDS = 10, 1200, 60
LIST_SECONDS = 300
LICENCE_OPEN = b"NOT DECIDED YET"
TEXT_KEYS = ("chainId", "networkId", "genesisHash", "api", "container", "archive", "state", "privateWords", "metrics")
RELEASE_RE = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}")
METRIC = "wrfcoin_station_archive_"


class StopRun(Exception):
    """This run cannot go on; the next one may."""


def read_settings(path: str) -> dict:
    value = json.loads(keeper.read_limited(path, av.MAX_BLOCK))
    if not isinstance(value, dict) or value.get("schema") != SETTINGS_SCHEMA \
            or set(value) != {"schema", "publish", "firstDay", *TEXT_KEYS} or type(value["publish"]) is not bool:
        raise ValueError("not a settings file for the daily archive run")
    if not all(isinstance(value[key], str) and value[key] for key in TEXT_KEYS):
        raise ValueError("a setting is empty or not text")
    if not all(os.path.isabs(value[key]) for key in ("archive", "state", "privateWords", "metrics")):
        raise ValueError("every path in the settings must be absolute")
    if not re.fullmatch(r"http://(127\.0\.0\.1|localhost)(:[0-9]{1,5})?", value["api"]):
        raise ValueError("the api setting must be the backend on this host")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value["container"]):
        raise ValueError("the container setting is not a container name")
    if value["publish"] or value["firstDay"] is not None:
        station_day.day_edges(value["firstDay"])
    days_tool.check_network(value)
    return value


def read_readme() -> bytes:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "archive_readme.txt"), "rb") as handle:
        return handle.read()


def make_list(container: str, day: str) -> list:
    """The approved aliases. The raw ids stay in this process and in the backend's container."""
    command = ["docker", "exec", "-w", "/app/backend", container, "timeout", str(LIST_SECONDS), "nice", "-n", "19",
               "node_modules/.bin/tsx", "scripts/export-station-archive-approvals.ts", "--day", day, "--out", "-"]
    try:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=LIST_SECONDS + 30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise StopRun("the backend did not make the private list") from None
    if done.returncode != 0:
        raise StopRun("the backend did not make the private list")
    try:
        return job.approved_stations(done.stdout)
    except ValueError as error:
        raise StopRun(str(error)) from None


class GentleApi(chain.ChainApi):
    """One set of reads for the whole run. Stops the run when the backend is busy or gone twice in a row."""

    def __init__(self, base: str, fetcher=chain.fetch, sleep=time.sleep):
        super().__init__(base, fetcher=self.once_more, max_reads=MAX_READS, throttle=chain.Throttle(PER_MINUTE, sleep=sleep))
        self.ask, self.sleep, self.tip_read = fetcher, sleep, None

    def once_more(self, url: str, limit: int) -> bytes:
        for last in (False, True):
            try:
                return self.ask(url, limit)
            except OSError as error:  # HTTP errors, refused connections and time-outs
                code = re.match(r"HTTP ([0-9]{3}) ", str(error))
                if code and not (code[1] == "429" or code[1].startswith("5")):
                    raise
                if last:
                    raise StopRun("the backend is busy or not answering") from None
                if self.reads >= self.max_reads:
                    raise StopRun("the reads for one run are used up") from None
                self.reads += 1
                self.sleep(RETRY_SECONDS)
        raise AssertionError

    def get(self, path: str):
        if self.reads >= self.max_reads:
            raise StopRun("the reads for one run are used up")
        return super().get(path)

    def tip(self) -> int:
        # Read once: an older tip only makes the check for finished blocks stricter.
        if self.tip_read is None:
            self.tip_read = super().tip()
        return self.tip_read


class Archive:
    """The published folder. It is the only record of what is archived; `current` is switched in one step."""

    def __init__(self, root: str):
        self.root, self.releases, self.link = root, os.path.join(root, "releases"), os.path.join(root, "current")

    def current(self):
        """The name of the published release, or None before the first one."""
        if not os.path.lexists(self.link):
            return None
        target = os.readlink(self.link)
        name = os.path.basename(target)
        if target != os.path.join("releases", name) or not RELEASE_RE.fullmatch(name):
            raise ValueError("the link to the published archive is not one of ours")
        return name

    def index(self):
        """(CID, manifest) of the published index, or (None, None)."""
        name = self.current()
        if name is None:
            return None, None
        folder = os.path.join(self.releases, name, "ipfs")
        newest = json.loads(av.read_object(os.path.join(folder, "newest.json")))
        cid = keeper.check_cid(newest["index"])
        data = av.read_object(os.path.join(folder, cid))
        manifest = keeper.manifest_of(data)
        if newest.get("schema") != keeper.NEWEST_SCHEMA or not av.verify(cid, data) or manifest is None:
            raise ValueError("the published archive is damaged")
        return cid, manifest

    def days(self) -> dict:
        """{day: number of stations} of everything that is published."""
        _, manifest = self.index()
        found = {}
        for entry in manifest["entries"] if manifest else []:
            if entry["name"] == index_tool.README:
                continue
            name = re.fullmatch(r"station-days-([0-9]{4}-[0-9]{2}-[0-9]{2})\.json", entry["name"])
            if name is None:
                raise ValueError("the published index holds something that is not a station day")
            data = av.read_object(os.path.join(self.releases, self.current(), "ipfs", entry["cid"]))
            old = keeper.manifest_of(data)  # format 1: one file for each station
            if old:
                found[name[1]] = len(old["entries"])
            else:
                listed, head = days_tool.read_list(data)
                if head["day"] != name[1]:
                    raise ValueError("the published index names another day than a list")
                found[name[1]] = len({code for file in listed["files"] for code in file["stations"]})
        return found

    def copy_to(self, store_root: str) -> None:
        """A private working copy with every published object checked."""
        cid, _ = self.index()
        if cid is None:
            os.makedirs(store_root)
            return
        folder = os.path.join(self.releases, self.current(), "ipfs")

        def load(wanted):
            data = av.read_object(os.path.join(folder, wanted))
            store.write(wanted, data)  # refuses bytes that do not match the address
            return data
        store = keeper.Store(store_root)
        keeper.walk(cid, load)
        keeper.write_file(os.path.join(store_root, "index.json"), store.read(cid))

    def clean(self) -> None:
        """Remove what an interrupted run left: a release that never became the published one."""
        names = [n for n in os.listdir(self.releases) if RELEASE_RE.fullmatch(n)] if os.path.isdir(self.releases) else []
        now = self.current()
        if now is None and names:
            # Either the first run was cut off, or the link was lost. The second must never end in deleting the archive.
            raise ValueError("there are releases but no published one; somebody has to look before anything is removed")
        for name in names:
            if name != now:
                shutil.rmtree(os.path.join(self.releases, name))

    def new_release(self) -> str:
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        os.makedirs(self.releases, exist_ok=True)
        os.chmod(self.releases, 0o755)
        return f"{stamp}-{secrets.token_hex(4)}"

    def switch(self, name: str) -> None:
        temporary = f"{self.link}.new"
        if os.path.lexists(temporary):  # from a run that was cut off
            os.unlink(temporary)
        os.symlink(os.path.join("releases", name), temporary)
        os.replace(temporary, self.link)


class Record:
    """Days that are finished, with their counts. The published index decides; this adds the days with no file."""

    def __init__(self, state: str):
        self.path = os.path.join(state, "days.json")
        self.days, self.rehearsed = {}, None
        if os.path.lexists(self.path):
            value = json.loads(av.read_object(self.path))
            if not isinstance(value, dict) or value.get("schema") != RECORD_SCHEMA \
                    or not isinstance(value.get("days"), dict):
                raise ValueError("the record of finished days is damaged")
            self.days, self.rehearsed = value["days"], value.get("rehearsed")

    def save(self) -> None:
        keeper.write_file(self.path, keeper.canonical(
            {"schema": RECORD_SCHEMA, "days": self.days, "rehearsed": self.rehearsed}), public=False)

    def finished(self, archive: Archive) -> set:
        published = archive.days()  # may hold a day that was published just before a run was cut off
        # A lost or replaced archive must not be started again from nothing without anybody noticing.
        if any(count > 0 and day not in published for day, count in self.days.items()):
            raise ValueError("the published archive has lost a day that was in it; nothing is added until that is repaired")
        self.days.update(published)
        return set(self.days)


def make_day(settings: dict, api, day: str, archive: Archive, work: str, lister) -> tuple:
    """(stations approved, stations with readings, name of a ready but unpublished release or None)."""
    approved = lister(settings["container"], day)
    built = {}
    if approved:
        head = days_tool.day_head(api, settings, day)
        built = {code: days_tool.chain_rows(api, code, head) for code in approved}
    # Building may take a while. Whoever stopped in the meantime is dropped here.
    still = lister(settings["container"], day)
    built = {code: rows for code, rows in built.items() if rows and code in still}
    if not built:
        return len(still), 0, None
    store = os.path.join(work, "store")
    archive.copy_to(store)
    index_tool.add_list(store, *days_tool.build(head, built))
    cid = index_tool.set_readme(store, read_readme())
    privacy = publisher.Privacy(keeper.read_limited(settings["privateWords"], av.MAX_BLOCK))
    if not settings["publish"]:
        publisher.publish(cid, keeper.Store(store), os.path.join(work, "release"), privacy)
        return len(still), len(built), None
    name = archive.new_release()
    try:
        publisher.publish(cid, keeper.Store(store), os.path.join(archive.releases, name), privacy)
    except BaseException:
        shutil.rmtree(os.path.join(archive.releases, name), ignore_errors=True)
        raise
    return len(still), len(built), name


def day_end(day: str) -> int:
    return int(station_day.day_edges(day)[1].timestamp())


def wanted_days(settings: dict, today: datetime.date) -> list:
    """The finished days that can still be made, oldest first."""
    days = [(today - datetime.timedelta(days=back)).isoformat() for back in range(DAYS_BACK, 0, -1)]
    return [day for day in days if day >= settings["firstDay"]] if settings["publish"] else days[-1:]


def lost_day(settings: dict, today: datetime.date, finished: set):
    """The newest day that was never archived and can no longer be."""
    day = today - datetime.timedelta(days=DAYS_BACK + 1)
    while day.isoformat() >= settings["firstDay"]:
        if day.isoformat() not in finished:
            return day.isoformat()
        day -= datetime.timedelta(days=1)
    return None


def write_metrics(path: str, values: dict) -> None:
    lines = []
    for name, (text, value) in values.items():
        if value is not None:
            lines += [f"# HELP {METRIC}{name} {text}", f"# TYPE {METRIC}{name} gauge", f"{METRIC}{name} {int(value)}"]
    keeper.write_file(path, ("\n".join(lines) + "\n").encode())


def hide(error) -> str:
    return re.sub(r"st_[0-9a-f]{12}", "st_...", f"{error}")


def run(settings: dict, say=print, lister=make_list, api=None, clock=time.time) -> bool:
    """One pass. True when every day that can be made is finished."""
    now = clock()
    today = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()
    live, state = settings["publish"], settings["state"]
    os.makedirs(state, exist_ok=True)
    os.chmod(state, 0o700)
    with keeper.open_lock(os.path.join(state, "lock")) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            say("SKIPPED another run is going on")
            return True
        archive, missing, lost, rehearsed_at, good = Archive(settings["archive"]), [], None, None, False
        try:
            for name in os.listdir(state):  # an interrupted run may have left readings here
                if name.startswith("work-"):
                    shutil.rmtree(os.path.join(state, name))
            record = Record(state)
            finished = record.finished(archive)  # also refuses to go on when a published day is gone
            archive.clean()
            if live and LICENCE_OPEN in read_readme():
                raise ValueError("archive_readme.txt does not name the licence of the data yet; nothing is published")
            if not live:
                say("REHEARSAL nothing is archived: everything made here is deleted again")
            rehearsed_at = None if live or record.rehearsed is None else record.rehearsed["at"]
            days = wanted_days(settings, today)
            if live:
                lost = lost_day(settings, today, finished)
            else:
                finished = {record.rehearsed["day"]} if record.rehearsed else set()
            missing = [day for day in days if day not in finished]
            api = api or GentleApi(settings["api"])
            for day in list(missing):
                work = tempfile.mkdtemp(prefix="work-", dir=state)
                name = None
                try:
                    stations, archived, name = make_day(settings, api, day, archive, work, lister)
                    if name is not None:
                        before = archive.current()
                        archive.switch(name)
                        if before is not None:
                            shutil.rmtree(os.path.join(archive.releases, before), ignore_errors=True)
                    if live:
                        record.days[day] = archived
                    else:
                        record.rehearsed = {"day": day, "at": int(now)}
                        rehearsed_at = int(now)
                    record.save()
                    missing.remove(day)
                    word = "REHEARSED, NOT ARCHIVED" if not live else "ARCHIVED" if archived else "NOTHING TO ARCHIVE"
                    say(f"{word} {day}: {stations} stations approved, {archived} with readings")
                except (ValueError, KeyError, TypeError, AttributeError, OSError, RecursionError) as error:
                    say(f"FAIL {day}: {hide(error)}")  # one bad day must not hold up the others
                finally:
                    shutil.rmtree(work, ignore_errors=True)
                    # Ask the link, not this code: a stop signal may come right after the switch.
                    if name is not None and archive.current() != name:
                        shutil.rmtree(os.path.join(archive.releases, name), ignore_errors=True)
            good = not missing
        except StopRun as stop:
            say(f"STOPPED {hide(stop)}; the next run goes on from here")
        except (ValueError, KeyError, TypeError, AttributeError, OSError, RecursionError) as error:
            say(f"FAIL {hide(error)}")
        finally:
            write_metrics(settings["metrics"], {
                "last_run_timestamp_seconds": ("When the daily archive run last ended.", clock()),
                "last_run_success": ("1 when the last run left no day open that can still be made.", good),
                "publishing": ("1 = days are archived. 0 = rehearsal: NOTHING is archived.", live),
                "rehearsal_timestamp_seconds": ("When a rehearsal last succeeded. Nothing was archived.", rehearsed_at),
                "oldest_missing_day_end_timestamp_seconds": (
                    "End of the oldest finished day that is not archived and still can be.",
                    day_end(missing[0]) if live and missing else None),
                "lost_day_end_timestamp_seconds": (
                    "End of the newest day that was not archived in time and never can be.",
                    day_end(lost) if lost else None),
            })
        return good


def main(argv) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("settings")
    args = parser.parse_args(argv)

    def stop(*_):  # the time limit of the service unit: clean up, write the metrics, end
        raise StopRun("the time for one run is used up")
    signal.signal(signal.SIGTERM, stop)
    try:
        return 0 if run(read_settings(args.settings), say=lambda line: print(line, flush=True)) else 1
    except (ValueError, KeyError, TypeError, OSError, StopRun) as error:
        print(f"FAIL {hide(error)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(main(sys.argv[1:]))
