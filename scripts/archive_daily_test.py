#!/usr/bin/env python3
"""Tests for the daily archive run:  python3 -I scripts/archive_daily_test.py

No live service, no Docker and no real station: the chain reads and the private list are made up.
"""
import datetime
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import archive_daily as daily  # noqa: E402
import archive_days as days  # noqa: E402
import archive_index  # noqa: E402
import archive_keeper as keeper  # noqa: E402
import archive_keeper_test as fixtures  # noqa: E402
import archive_publish as publish  # noqa: E402
import archive_remove  # noqa: E402

STATION, WEB = fixtures.STATION, fixtures.WEB_STATION
UTC = datetime.timezone.utc


def at(text):
    return datetime.datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


class Site(fixtures.FakeSite):
    """Two stations, 12 days of blocks, and answers that can go wrong."""

    def __init__(self):
        super().__init__()
        self.tip = 1000 + 12 * 1122
        self.errors, self.on_read = [], None

    def fetch(self, url, _limit):
        path = url[len("http://127.0.0.1:8080"):]
        if self.on_read:
            self.on_read(path)
        if self.errors:
            code = self.errors.pop(0)
            if code:
                raise OSError(f"HTTP {code} from {url}" if isinstance(code, int) else code)
        body = self.answer(path.replace(WEB, STATION))
        if body is None:
            raise OSError(f"HTTP 404 from {url}")
        return body.replace(STATION.encode(), WEB.encode()) if WEB in path else body


class DailyTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        words = os.path.join(self.root, "words.json")
        self.words(words, "bigtower")
        self.settings = {
            "schema": daily.SETTINGS_SCHEMA, "publish": True, "firstDay": "2026-12-20", "api": "http://127.0.0.1:8080",
            "chainId": "888", "networkId": "testnet", "genesisHash": fixtures.api_for(fixtures.FakeSite()).block_hash(1).hex(),
            "container": "backend", "archive": os.path.join(self.root, "public"), "state": os.path.join(self.root, "state"),
            "privateWords": words, "metrics": os.path.join(self.root, "archive.prom")}
        os.mkdir(self.settings["archive"])
        self.site, self.said, self.lists, self.waits = Site(), [], [], []
        licensed = daily.read_readme().replace(daily.LICENCE_OPEN, b"MADE UP FOR THIS TEST")
        self.readme = mock.patch.object(daily, "read_readme", lambda: licensed)
        self.readme.start()
        self.addCleanup(self.readme.stop)
        self.approved = lambda day: [STATION]
        self.now = at("2026-12-21T03:30:00")

    @staticmethod
    def words(path, *words):
        with open(path, "wb") as handle:
            handle.write(keeper.canonical({"schema": publish.WORDS_SCHEMA, "words": list(words)}))

    def lister(self, container, day):
        self.assertEqual(container, "backend")
        self.lists.append(day)
        return self.approved(day)

    def go(self, now=None, **changes):
        self.settings.update(changes)
        self.now = at(now) if now else self.now
        self.said.clear()
        self.lists.clear()
        self.site.reads.clear()
        self.api = daily.GentleApi(self.settings["api"], fetcher=self.site.fetch, sleep=self.waits.append)
        return daily.run(self.settings, say=self.said.append, lister=self.lister, api=self.api, clock=lambda: self.now)

    def published(self):
        archive = daily.Archive(self.settings["archive"])
        return archive.days()

    def metrics(self):
        with open(self.settings["metrics"], encoding="ascii") as handle:
            lines = [line.split() for line in handle if not line.startswith("#")]
        return {name.removeprefix(daily.METRIC): int(value) for name, value in lines}

    def assert_nothing_left(self):
        self.assertEqual([n for n in os.listdir(self.settings["state"]) if n not in ("lock", "days.json")], [])
        releases = os.path.join(self.settings["archive"], "releases")
        current = daily.Archive(self.settings["archive"]).current()
        self.assertEqual(os.listdir(releases) if os.path.isdir(releases) else [], [current] if current else [])

    def test_a_day_is_archived_once_and_can_be_served(self):
        self.assertTrue(self.go())
        self.assertEqual(self.published(), {"2026-12-20": 1})
        self.assertEqual(self.said, ["ARCHIVED 2026-12-20: 1 stations approved, 1 with readings"])
        self.assertEqual(self.lists, ["2026-12-20"] * 2)
        served = os.path.join(self.settings["archive"], "current", "ipfs")
        self.assertIn("newest.json", os.listdir(served))
        for path in (os.path.join(self.settings["archive"], "releases"), os.path.join(self.settings["archive"], "current"), served):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(os.stat(self.settings["state"]).st_mode), 0o700)
        self.assert_nothing_left()
        self.assertTrue(self.go("2026-12-21T09:30:00"))
        self.assertEqual((self.lists, self.site.reads, self.said), ([], [], []))

    def test_missed_days_are_made_up_for_oldest_first(self):
        self.assertTrue(self.go("2026-12-24T03:30:00"))
        self.assertEqual(self.lists[::2], ["2026-12-20", "2026-12-21", "2026-12-22", "2026-12-23"])
        self.assertEqual(sorted(self.published()), self.lists[::2])
        self.assertLess(self.api.reads, daily.MAX_READS)
        self.assert_nothing_left()

    def test_a_day_before_the_first_one_or_older_than_seven_is_not_made(self):
        self.go("2026-12-28T03:30:00", firstDay="2026-12-19")
        self.assertEqual(sorted(set(self.lists)), [f"2026-12-{day}" for day in range(21, 28)])
        self.assertEqual(self.metrics()["lost_day_end_timestamp_seconds"], at("2026-12-21T00:00:00"))
        self.settings["archive"], self.settings["state"] = self.root + "/public2", self.root + "/state2"
        os.mkdir(self.settings["archive"])
        self.go("2026-12-28T03:30:00", firstDay="2026-12-27")
        self.assertEqual(set(self.lists), {"2026-12-27"})
        self.assertNotIn("lost_day_end_timestamp_seconds", self.metrics())

    def test_a_day_without_stations_is_finished_and_not_missing(self):
        self.approved = lambda day: []
        self.assertTrue(self.go())
        self.assertEqual(self.published(), {})
        self.assertEqual(self.said, ["NOTHING TO ARCHIVE 2026-12-20: 0 stations approved, 0 with readings"])
        self.assertNotIn("oldest_missing_day_end_timestamp_seconds", self.metrics())
        self.assertTrue(self.go())
        self.assertEqual(self.lists, [])

    def test_whoever_stops_while_the_day_is_built_is_left_out(self):
        self.approved = lambda day: [STATION, WEB] if len(self.lists) == 1 else [WEB]
        self.assertTrue(self.go())
        release = os.path.join(self.settings["archive"], "current", "ipfs")
        for name in os.listdir(release):
            with open(os.path.join(release, name), "rb") as handle:
                self.assertNotIn(STATION.encode(), handle.read(), name)
        self.assertEqual(self.published(), {"2026-12-20": 1})

    def test_a_retry_makes_a_new_list(self):
        self.words(self.settings["privateWords"], "firstBlock")  # stands for any failure while publishing
        self.assertFalse(self.go())
        self.assertRegex(self.said[0], "^FAIL 2026-12-20: .*private word number 1")
        self.assertEqual(self.published(), {})
        self.assert_nothing_left()
        self.words(self.settings["privateWords"], "bigtower")
        self.approved = lambda day: []
        self.assertTrue(self.go("2026-12-21T09:30:00"))
        self.assertEqual(self.published(), {})

    def test_whoever_stops_between_two_runs_gets_no_more_days(self):
        self.approved = lambda day: [STATION, WEB]
        self.assertTrue(self.go())
        first = daily.Archive(self.settings["archive"]).index()[1]["entries"]
        self.approved = lambda day: [WEB]
        self.assertTrue(self.go("2026-12-23T03:30:00"))
        self.assertEqual(self.published(), {"2026-12-20": 2, "2026-12-21": 1, "2026-12-22": 1})
        self.assertIn(first[0], daily.Archive(self.settings["archive"]).index()[1]["entries"])  # an archived day never changes

    def test_failure_or_stop_while_publishing_leaves_nothing_behind(self):
        real = publish.publish

        def half(index, store, folder, privacy):
            real(index, store, folder, privacy)
            raise self.trouble
        for self.trouble in (OSError("disk full"), daily.StopRun("the time for one run is used up")):
            with mock.patch.object(daily.publisher, "publish", half):
                self.assertFalse(self.go())
            self.assertEqual(self.published(), {})
            self.assert_nothing_left()
        self.assertTrue(self.go())

    def test_a_stop_right_after_the_switch_keeps_what_is_published(self):
        real = daily.Archive.switch

        def switch(archive, name):
            real(archive, name)
            raise daily.StopRun("the time for one run is used up")
        with mock.patch.object(daily.Archive, "switch", switch):
            self.assertFalse(self.go())
        self.assertEqual(self.published(), {"2026-12-20": 1})
        self.assertTrue(self.go())
        self.assertEqual(self.lists, [])  # the published index says that the day is finished

    def test_one_bad_day_does_not_hold_up_the_next(self):
        def bad(day):
            if day == "2026-12-20":
                self.site.extra = {"cell": 1}
            else:
                self.site.extra = {}
            return [STATION]
        self.approved = bad
        self.assertFalse(self.go("2026-12-22T03:30:00"))
        self.assertEqual(self.published(), {"2026-12-21": 1})
        self.assertEqual(self.metrics()["oldest_missing_day_end_timestamp_seconds"], at("2026-12-21T00:00:00"))
        self.assertEqual(self.metrics()["last_run_success"], 0)
        self.approved = lambda day: [STATION]
        self.site.extra = {}
        self.assertTrue(self.go())
        self.assertEqual(self.published(), {"2026-12-20": 1, "2026-12-21": 1})

    def test_a_busy_backend_ends_the_run(self):
        for trouble in ([503, 503], [429, 502], ["timed out", 500]):
            self.site.errors, self.waits[:] = list(trouble), []
            self.assertFalse(self.go("2026-12-22T03:30:00"))
            self.assertEqual(self.said, ["STOPPED the backend is busy or not answering; the next run goes on from here"])
            self.assertEqual(self.lists, ["2026-12-20"])  # no second day either
            self.assertEqual((self.api.reads, self.waits.count(daily.RETRY_SECONDS)), (2, 1))
            self.assertEqual(self.published(), {})
            self.assert_nothing_left()
        self.site.errors = [503, None, None, 429]
        self.assertTrue(self.go())  # one at a time is waited out

    def test_another_refusal_is_not_repeated(self):
        self.site.errors, self.waits[:] = [404], []
        self.assertFalse(self.go())
        self.assertEqual((self.api.reads, self.waits), (1, []))

    def test_reads_are_limited_and_spaced(self):
        self.assertEqual((self.go(), daily.MAX_READS, daily.PER_MINUTE), (True, 1200, 10))
        self.assertEqual(self.api.throttle.gap, 6)
        used = self.api.reads
        self.setUp()
        with mock.patch.object(daily, "MAX_READS", used - 1):
            self.assertFalse(self.go())
        self.assertEqual(self.api.reads, used - 1)
        self.assertRegex(self.said[0], "^STOPPED the reads for one run are used up")
        self.assertEqual(self.published(), {})

    def test_a_rehearsal_archives_nothing_and_says_so(self):
        self.assertTrue(self.go(publish=False, firstDay=None))
        self.assertEqual(self.said, ["REHEARSAL nothing is archived: everything made here is deleted again",
                                     "REHEARSED, NOT ARCHIVED 2026-12-20: 1 stations approved, 1 with readings"])
        self.assertEqual(os.listdir(self.settings["archive"]), [])
        self.assert_nothing_left()
        self.assertEqual(self.metrics(), {"last_run_timestamp_seconds": self.now, "last_run_success": 1, "publishing": 0,
                                          "rehearsal_timestamp_seconds": self.now})
        self.go()
        self.assertEqual(self.lists, [])  # once per day
        self.assertTrue(self.go(publish=True, firstDay="2026-12-20"))  # a rehearsed day still has to be archived
        self.assertEqual(self.published(), {"2026-12-20": 1})
        self.assertEqual(self.metrics(), {"last_run_timestamp_seconds": self.now, "last_run_success": 1, "publishing": 1})

    def test_a_rehearsal_finds_the_same_faults(self):
        self.words(self.settings["privateWords"], "firstBlock")
        self.assertFalse(self.go(publish=False, firstDay=None))
        self.assertRegex(self.said[1], "private word number 1")
        self.assertEqual(self.metrics()["last_run_success"], 0)

    def test_a_lost_archive_is_not_started_again(self):
        self.go()
        link = os.path.join(self.settings["archive"], "current")
        target = os.readlink(link)
        os.unlink(link)
        for state in ("state", "a-new-state"):  # with and without the record of finished days
            self.settings["state"] = os.path.join(self.root, state)
            self.assertFalse(self.go("2026-12-22T03:30:00"))
            self.assertRegex(self.said[0], "lost a day|somebody has to look")
            self.assertTrue(os.path.exists(os.path.join(self.settings["archive"], target, "ipfs", "newest.json")))
        os.symlink(target, link)
        self.assertTrue(self.go())
        self.assertEqual(len(self.published()), 2)

    def test_a_wiped_archive_is_not_started_again(self):
        self.go()
        os.rename(self.settings["archive"], self.root + "/elsewhere")
        os.mkdir(self.settings["archive"])
        self.assertFalse(self.go("2026-12-22T03:30:00"))
        self.assertRegex(self.said[0], "lost a day")
        self.assertEqual(os.listdir(self.settings["archive"]), [])

    def test_a_damaged_archive_does_not_grow(self):
        self.go()
        folder = os.path.join(self.settings["archive"], "current", "ipfs")
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            with open(path, "rb") as handle:
                if b"wrfcoin-station-days/v2" not in handle.read():
                    continue
            with open(path, "ab") as handle:
                handle.write(b" ")
        self.assertFalse(self.go("2026-12-22T03:30:00"))
        self.assertRegex(self.said[0], "do not match that address")
        self.assertEqual(self.published(), {"2026-12-20": 1})

    def test_only_one_run_at_a_time(self):
        seen = []

        def approved(_day):
            other = []
            daily.run(self.settings, say=other.append, lister=None, api=None, clock=lambda: self.now)
            seen.extend(other)
            return [STATION]
        self.approved = approved
        self.assertTrue(self.go())
        self.assertEqual(set(seen), {"SKIPPED another run is going on"})

    def test_messages_never_name_a_station(self):
        self.site.on_read = lambda path: self.site.errors.append(404) if "station-history" in path else None
        self.assertFalse(self.go())
        self.assertRegex(self.said[0], "^FAIL 2026-12-20: HTTP 404")
        self.assertNotRegex("\n".join(self.said), "st_[0-9a-f]{12}")

    def test_the_list_is_asked_for_in_the_container_and_checked(self):
        good = json.dumps({"schema": daily.job.APPROVALS_SCHEMA, "stations": [{"alias": STATION, "id": fixtures.STATION_ID}]})
        for output, code, wanted in ((good, 0, [STATION]), (good, 1, None), ("", 0, None), ("noise\n" + good, 0, None)):
            done = subprocess.CompletedProcess([], code, output.encode())
            with mock.patch.object(daily.subprocess, "run", return_value=done) as called:
                if wanted is None:
                    with self.assertRaises(daily.StopRun) as caught:
                        daily.make_list("backend", "2026-12-20")
                    self.assertNotIn("mob-", str(caught.exception))
                else:
                    self.assertEqual(daily.make_list("backend", "2026-12-20"), wanted)
            command = called.call_args.args[0]
            self.assertEqual(command[:5], ["docker", "exec", "-w", "/app/backend", "backend"])
            self.assertEqual(command[-4:], ["--day", "2026-12-20", "--out", "-"])

    def test_settings_are_strict(self):
        path = os.path.join(self.root, "settings.json")

        def read(**changes):
            with open(path, "w", encoding="ascii") as handle:
                json.dump({**self.settings, **changes}, handle)
            return daily.read_settings(path)
        self.assertEqual(read(), self.settings)
        self.assertIsNone(read(publish=False, firstDay=None)["firstDay"])
        for changes in ({"publish": "false"}, {"publish": 1}, {"firstDay": None}, {"firstDay": "soon"}, {"api": "https://example.org"},
                        {"api": "http://127.0.0.1:8080@example.org"}, {"container": "-it"}, {"state": "here"}, {"metrics": ""},
                        {"more": 1}, {"schema": "other"}):
            with self.assertRaises(ValueError, msg=str(changes)):
                read(**changes)

    def test_the_time_limit_cleans_up_and_writes_the_metrics(self):
        path = os.path.join(self.root, "settings.json")
        with open(path, "w", encoding="ascii") as handle:
            json.dump(self.settings, handle)
        before = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, before)

        def slow(_container, _day):
            os.kill(os.getpid(), signal.SIGTERM)
            return [STATION]
        with mock.patch.object(daily, "make_list", slow), \
                mock.patch.object(daily.run, "__defaults__", (print, slow, self.site, lambda: self.now)), \
                mock.patch("builtins.print") as said:
            self.assertEqual(daily.main([path]), 1)
        self.assertIn("STOPPED the time for one run is used up", str(said.call_args_list))
        self.assertEqual(self.metrics()["last_run_success"], 0)
        self.assert_nothing_left()

    def test_metrics_are_readable_by_prometheus(self):
        self.go()
        with open(self.settings["metrics"], encoding="ascii") as handle:
            for line in handle.read().splitlines():
                self.assertTrue(re.fullmatch(r"# (HELP|TYPE) wrfcoin_\w+ .+|wrfcoin_\w+ -?[0-9]+", line), line)

    def test_refuses_symlink_lock_and_record(self):
        os.makedirs(self.settings["state"], exist_ok=True)
        outside = os.path.join(self.root, "outside")
        with open(outside, "wb") as handle:
            handle.write(b"keep")
        lock_path = os.path.join(self.settings["state"], "lock")
        os.symlink(outside, lock_path)
        with self.assertRaises(OSError):
            self.go()
        with open(outside, "rb") as handle:
            self.assertEqual(handle.read(), b"keep")
        os.unlink(lock_path)

        record_path = os.path.join(self.settings["state"], "days.json")
        os.symlink(os.path.join(self.root, "missing-days.json"), record_path)
        self.assertFalse(self.go())
        self.assertEqual(self.published(), {})


if __name__ == "__main__":
    unittest.main()
