#!/usr/bin/env python3
"""Tests for archive format 2, its README and the removal of one station:  python3 -I scripts/archive_days_test.py

No live service and no real station: everything is made up.
"""
import base64
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import archive_daily as daily  # noqa: E402
import archive_daily_test as runs  # noqa: E402
import archive_days as days  # noqa: E402
import archive_index  # noqa: E402
import archive_keeper as keeper  # noqa: E402
import archive_keeper_test as fixtures  # noqa: E402
import archive_publish as publish  # noqa: E402
import archive_remove as remover  # noqa: E402
import archive_verify as av  # noqa: E402

DAY, STATION, WEB = fixtures.DAY, fixtures.STATION, fixtures.WEB_STATION
NETWORK = {"chainId": "888", "networkId": "testnet", "genesisHash": "ab" * 32}
HEAD = days.make_head(NETWORK, DAY, {"height": 1000, "hash": "01" * 32}, {"height": 2121, "hash": "02" * 32})


class StationHistoryWindows(unittest.TestCase):
    def test_inclusive_windows_with_independent_cursors(self):
        for size, lengths in [(33600, [33600]), (33601, [33600, 1]), (86400, [33600, 33600, 19200])]:
            with self.subTest(size=size):
                calls = []

                def get(path):
                    query = parse_qs(urlsplit(path).query)
                    lo, hi = (int(query[k][0]) for k in ("fromHeight", "toHeight"))
                    if "after" in query:
                        self.assertEqual((query["after"], query["offset"]), ([str(lo)], ["1"]))
                        height, following = hi, None
                    else:
                        calls.append((lo, hi))
                        height = lo
                        following = {"after": lo, "offset": 1} if hi > lo else None
                    row = dict.fromkeys(days.station_day.FIELDS)
                    row.update(height=height, observedAt=None)
                    return {"observations": [row], "station": {"alias": STATION},
                            "chainHeight": size + 99, "next": following}

                api = mock.Mock()
                api.get.side_effect = get
                result = days.station_day.read_readings(api, STATION, 100, size + 99)
                expected, heights, start = [], [], 100
                for length in lengths:
                    end = start + length - 1
                    expected.append((start, end))
                    heights.extend([start, end] if end > start else [start])
                    start = end + 1
                self.assertEqual(calls, expected)
                self.assertEqual([r["height"] for r in result], heights)

    def test_page_budget_is_shared_across_windows(self):
        api = mock.Mock()
        api.get.return_value = {"station": {"alias": STATION}, "observations": [], "chainHeight": 33601}
        with mock.patch.object(days.station_day, "MAX_PAGES", 1):
            with self.assertRaisesRegex(ValueError, "too many pages"):
                days.station_day.read_readings(api, STATION, 1, 33601)
        self.assertEqual(api.get.call_count, 1)

    def test_incomplete_last_window_fails_the_day(self):
        api = mock.Mock()
        api.get.return_value = {"station": {"alias": STATION}, "observations": [], "chainHeight": 33600}
        with self.assertRaisesRegex(ValueError, "whole day"):
            days.station_day.read_readings(api, STATION, 1, 33601)


def code(number):
    return f"st_{number:012x}"


def rows(count, seed=0, each=1):
    """`count` readings, `each` of them in every block."""
    return [[1000 + i // each, 1_797_000_000 + i, 21.53 + seed, None, 1013.25, 0, 0.25, -3.5] for i in range(count)]


class FormatTest(unittest.TestCase):
    def test_the_same_readings_always_give_the_same_bytes(self):
        stations = {code(i): rows(96, i) for i in range(5)}
        first = days.build(HEAD, stations)
        self.assertEqual(days.build(dict(reversed(HEAD.items())), dict(reversed(stations.items()))), first)
        self.assertEqual(json.loads(first[0])["files"][0]["stations"], [code(i) for i in range(5)])
        self.assertEqual(days.read_day(first[0], first[1].__getitem__)[1], stations)
        # Known answer: a change here would change the address of every archived day.
        self.assertEqual(av.raw_cid_v1(first[0]), "bafkreia5mq5ahuhmogfetksqdmcp7hmfe5bdobmnj73hf4ahnfap5tcqge")

    def test_a_day_with_no_station_and_with_one(self):
        with self.assertRaisesRegex(ValueError, "without readings"):
            days.build(HEAD, {})
        with self.assertRaisesRegex(ValueError, "at least one reading"):
            days.build(HEAD, {code(1): []})
        day_list, files = days.build(HEAD, {code(1): rows(1)})
        self.assertEqual(len(files), 1)
        self.assertEqual(days.read_station(day_list, code(1), files.__getitem__), (HEAD, rows(1)))

    def test_files_are_full_but_never_too_large(self):
        stations = {code(i): rows(1122, i) for i in range(40)}
        day_list, files = days.build(HEAD, stations)
        listed = json.loads(day_list)["files"]
        self.assertGreater(len(listed), 1)
        self.assertEqual([len(files[entry["cid"]]) for entry in listed], [entry["bytes"] for entry in listed])
        for entry, following in zip(listed, listed[1:]):
            self.assertLessEqual(entry["bytes"], av.MAX_BLOCK)
            next_one = days.size({"station": following["stations"][0], "readings": stations[following["stations"][0]]}) + 1
            self.assertGreater(entry["bytes"] + next_one, av.MAX_BLOCK)  # the next station would not have fitted
        self.assertEqual([s for entry in listed for s in entry["stations"]], sorted(stations))  # nobody was cut
        self.assertEqual(days.read_day(day_list, files.__getitem__)[1], stations)

    def test_a_file_can_be_exactly_full(self):
        one, two = rows(1), rows(1)
        for spare, count in ((0, 1), (-1, 2)):
            with mock.patch.object(av, "MAX_BLOCK", 10 ** 6):
                full = max(len(data) for data in days.build(HEAD, {code(1): one, code(2): two})[1].values())
            with mock.patch.object(av, "MAX_BLOCK", full + spare):
                self.assertEqual(len(days.build(HEAD, {code(1): one, code(2): two})[1]), count)

    def test_a_station_larger_than_a_file_is_cut_and_joins_again(self):
        stations = {code(1): rows(10), code(2): rows(30_000, each=30), code(3): rows(10)}
        day_list, files = days.build(HEAD, stations)
        listed = [entry["stations"] for entry in json.loads(day_list)["files"]]
        self.assertEqual(listed, [[code(1)], [code(2)], [code(2), code(3)]])
        self.assertTrue(all(len(data) <= av.MAX_BLOCK for data in files.values()))
        self.assertEqual(days.read_day(day_list, files.__getitem__)[1], stations)
        loaded = []
        head, found = days.read_station(day_list, code(2), lambda cid: loaded.append(cid) or files[cid])
        self.assertEqual((head, found, len(loaded)), (HEAD, stations[code(2)], 2))

    def test_one_station_needs_only_its_own_file(self):
        day_list, files = days.build(HEAD, {code(i): rows(1122, i) for i in range(40)})
        listed = json.loads(day_list)["files"]
        wanted = listed[1]["stations"][3]
        only = {listed[1]["cid"]: files[listed[1]["cid"]]}
        self.assertEqual(days.read_station(day_list, wanted, only.__getitem__)[1], rows(1122, int(wanted[3:], 16)))
        with self.assertRaisesRegex(ValueError, "not in that day"):
            days.read_station(day_list, code(99), only.__getitem__)

    def change(self, where, edit):
        """A day whose list or file was edited, with every address made to fit again."""
        day_list, files = days.build(HEAD, {code(1): rows(3), code(2): rows(3)})
        value, file = json.loads(day_list), json.loads(next(iter(files.values())))
        edit(value if where == "list" else file)
        data = keeper.canonical(file)
        value["files"][0].update({"cid": av.raw_cid_v1(data), "bytes": len(data)}) if where == "file" else None
        return keeper.canonical(value), {av.raw_cid_v1(data): data}

    def test_wrong_networks_and_days_are_refused(self):
        for where in ("list", "file"):
            for key, value in (("chainId", "111"), ("networkId", "mainnet"), ("genesisHash", "cd" * 32)):
                day_list, files = self.change(where, lambda v, k=key, x=value: v.update({k: x}))
                for read in (lambda a, b: days.read_day(a, b), lambda a, b: days.read_station(a, code(1), b)):
                    with self.assertRaisesRegex(ValueError, "another network"):
                        read(day_list, files.__getitem__)
            day_list, files = self.change(where, lambda v: v.update({"day": "2026-12-21"}))
            with self.assertRaisesRegex(ValueError, "another day"):
                days.read_day(day_list, files.__getitem__)

    def test_a_damaged_or_missing_file_is_refused(self):
        day_list, files = days.build(HEAD, {code(1): rows(3)})
        cid, data = next(iter(files.items()))
        for bad in (data[:-1], data + b" ", data.replace(b"21.53", b"21.54", 1)):
            with self.assertRaisesRegex(ValueError, "does not match its address"):
                days.read_station(day_list, code(1), lambda _: bad)
        with self.assertRaises(KeyError):
            days.read_day(day_list, {}.__getitem__)

    def test_only_one_way_of_writing_a_day_is_accepted(self):
        def swap(v): v["stations"].reverse()
        def lose(v): v["stations"].pop()
        def extra(v): v["owner"] = "somebody"
        def inside(v): v["stations"][0]["cell"] = 1
        def fields(v): v["fields"].reverse()
        def number(v): v["stations"][0]["readings"][0][2] = 72.0
        def short(v): v["stations"][0]["readings"][0].pop()
        def early(v): v["stations"][0]["readings"][0][0] = 999
        def order(v): v["stations"][0]["readings"].reverse()
        def empty(v): v["stations"][0]["readings"] = []
        for edit in (swap, lose, extra, inside, fields, number, short, early, order, empty):
            day_list, files = self.change("file", edit)
            with self.assertRaises(ValueError, msg=edit.__name__):
                days.read_day(day_list, files.__getitem__)
            with self.assertRaises(ValueError, msg=edit.__name__):  # also when only one station is read
                days.read_station(day_list, code(1), files.__getitem__)
        def unsorted(v): v["files"][0]["stations"].reverse()
        def twice(v): v["files"][0]["stations"].insert(0, code(1))
        def nobody(v): v["files"][0]["stations"] = []
        def none(v): v["files"] = []
        def raw(v): v["files"][0]["stations"][0] = fixtures.STATION_ID
        for edit in (unsorted, twice, nobody, none, raw, extra):
            with self.assertRaises(ValueError, msg=edit.__name__):
                days.read_list(self.change("list", edit)[0])
        day_list, files = days.build(HEAD, {code(1): rows(3)})
        with self.assertRaisesRegex(ValueError, "standard spelling"):
            days.read_list(day_list.replace(b'{"chainId"', b'{ "chainId"'))
        # Two files where one is enough: each is sound, but the same day would then have two addresses.
        halves = [days.build(HEAD, {code(i): rows(3)}) for i in (1, 2)]
        split = json.loads(halves[0][0])
        split["files"] += json.loads(halves[1][0])["files"]
        with self.assertRaisesRegex(ValueError, "standard way"):
            days.read_day(keeper.canonical(split), {**halves[0][1], **halves[1][1]}.__getitem__)

    def test_networks_are_well_formed(self):
        for change in ({"chainId": 888}, {"chainId": ""}, {"networkId": "Test net"}, {"genesisHash": "0x" + "ab" * 32}, {"genesisHash": None}):
            with self.assertRaisesRegex(ValueError, "network needs"):
                days.check_network({**NETWORK, **change})


class ArchiveTest(unittest.TestCase):
    NEXT = "2026-12-21"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root, self.site = folder.name, runs.Site()
        self.store = os.path.join(self.root, "store")
        self.network = {**NETWORK, "genesisHash": self.api().block_hash(1).hex()}

    def api(self):
        return fixtures.chain.ChainApi("http://127.0.0.1:8080", per_minute=1e9, fetcher=self.site.fetch)

    def two(self, day, network=None):
        head = days.make_head(network or self.network, day, *(days.day_head(self.api(), self.network, day)[k] for k in ("firstBlock", "lastBlock")))
        return days.build(head, {name: days.chain_rows(self.api(), name, head) for name in (STATION, WEB)})

    def old(self, day):
        folder = tempfile.mkdtemp(dir=self.root)
        fixtures.job.prepare(fixtures.api_for(self.site), [STATION], day, folder)
        return folder

    def test_an_index_holds_both_formats_and_both_can_be_read(self):
        archive_index.add_day(self.store, self.old(DAY))
        index, added = archive_index.add_list(self.store, *self.two(self.NEXT))
        self.assertTrue(added)
        self.assertEqual(archive_index.add_list(self.store, *self.two(self.NEXT)), (index, False))
        load = keeper.Store(self.store).read
        self.assertEqual(len(keeper.walk(index, load)), 5)
        for day in (DAY, self.NEXT):
            found = days.station_rows(index, day, STATION, load)
            self.assertEqual(found, days.station_rows(index, day, STATION, load, self.api()))
            self.assertGreater(len(found), 200)
            self.assertEqual(found[0][2], self.site.value)
        copied = keeper.Store(os.path.join(self.root, "copy"))  # a keeper copies both kinds
        self.assertEqual(keeper.mirror("http://x", index, copied, 1e9, lambda url, _: load(url.rsplit("/", 1)[1])), (5, 5))
        self.site.value = 30  # the chain says something else
        for day in (DAY, self.NEXT):
            with self.assertRaisesRegex(ValueError, "does not match"):
                days.station_rows(index, day, STATION, load, self.api())

    def test_another_network_cannot_be_added(self):
        archive_index.add_list(self.store, *self.two(DAY))
        for change in ({"chainId": "111"}, {"genesisHash": "cd" * 32}):
            with self.assertRaisesRegex(ValueError, "another network"):
                archive_index.add_list(self.store, *self.two(self.NEXT, {**self.network, **change}))
        with self.assertRaisesRegex(ValueError, "answers for another network"):
            days.day_head(self.api(), NETWORK, DAY)

    def test_an_archived_day_never_changes(self):
        archive_index.add_list(self.store, *self.two(DAY))
        self.site.value = 30
        with self.assertRaisesRegex(ValueError, "never change"):
            archive_index.add_list(self.store, *self.two(DAY))

    def test_the_two_commands(self):
        index, _ = archive_index.add_list(self.store, *self.two(DAY))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(days.main(["read", "--index", index, self.store, DAY, WEB]), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(json.loads(lines[0]), days.FIELDS)
        self.assertEqual(len(lines), 1 + len(days.station_rows(index, DAY, WEB, keeper.Store(self.store).read)))
        with fixtures.serve(self.site) as url, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(days.main(["check", "--index", index, "--api", url, "--per-minute", "1e9", self.store, DAY, STATION]), 0)
        self.assertRegex(out.getvalue(), f"^OK {STATION} {DAY}: 2[0-9][0-9] readings")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(days.main(["read", "--index", index, self.store, self.NEXT, WEB]), 1)


class ReadmeTest(unittest.TestCase):
    TEXT = daily.read_readme()

    def test_it_explains_every_field_and_name(self):
        text = self.TEXT.decode("ascii")
        for word in (*days.FIELDS, *days.HEAD[:3], "firstBlock", "lastBlock", "README.txt", "newest.json", "UTC", "Licence", "null"):
            self.assertIn(word, text)
        self.assertLessEqual(max(map(len, text.splitlines())), 120)

    def test_its_recipe_gives_the_address(self):
        text = self.TEXT.decode("ascii")
        prefix = bytes.fromhex(re.search(r"four bytes ((?:[0-9a-f]{2} ?){4})\(hexadecimal\)", text)[1])
        for data in (self.TEXT, b"x"):
            by_hand = "b" + base64.b32encode(prefix + hashlib.sha256(data).digest()).decode().lower().rstrip("=")
            self.assertEqual(by_hand, av.raw_cid_v1(data))

    def test_it_is_in_the_archive_and_only_it_may_be_replaced(self):
        with tempfile.TemporaryDirectory() as root:
            archive_index.add_list(root, *days.build(HEAD, {code(1): rows(3)}))
            first = archive_index.set_readme(root, b"one\n")
            second = archive_index.set_readme(root, b"two\n")
            self.assertNotEqual(first, second)
            store = keeper.Store(root)
            entries = {e["name"]: e["cid"] for e in keeper.manifest_of(store.read(second))["entries"]}
            self.assertEqual(sorted(entries), ["README.txt", f"station-days-{DAY}.json"])
            self.assertEqual(store.read(entries["README.txt"]), b"two\n")
            newest = publish.publish(second, store, os.path.join(root, "public"), fixtures.PRIVACY)
            self.assertEqual(newest["readme"], entries["README.txt"])
            self.assertTrue(os.path.exists(os.path.join(root, "public", "ipfs", newest["readme"])))


class LicenceTest(runs.DailyTest):
    """Uses the daily run's own test host; its tests are not repeated here."""

    def test_nothing_is_published_before_the_licence_is_decided(self):
        self.readme.stop()
        with mock.patch.object(daily, "read_readme", lambda: b"Licence\n  " + daily.LICENCE_OPEN + b".\n"):
            self.assertFalse(self.go())
            self.assertRegex(self.said[0], "licence")
            self.assertEqual((self.lists, os.listdir(self.settings["archive"])), ([], []))
            self.assertTrue(self.go(publish=False, firstDay=None))
        self.readme.start()

    def test_the_run_stops_for_another_network(self):
        self.assertFalse(self.go(genesisHash="cd" * 32))
        self.assertRegex(self.said[0], "another network")
        self.assertEqual(self.published(), {})

    def test_the_run_does_not_add_to_another_networks_archive(self):
        self.assertTrue(self.go())
        self.assertFalse(self.go("2026-12-22T03:30:00", chainId="111"))
        self.assertRegex(self.said[0], "another network")
        self.assertEqual(self.published(), {"2026-12-20": 1})

    def test_the_readme_is_published(self):
        self.go()
        folder = os.path.join(self.settings["archive"], "current", "ipfs")
        with open(os.path.join(folder, "newest.json"), "rb") as handle:
            readme = json.load(handle)["readme"]
        with open(os.path.join(folder, readme), "rb") as handle:
            self.assertEqual(handle.read(), daily.read_readme())


class RemoveTest(runs.DailyTest):
    def setUp(self):
        super().setUp()
        self.approved = lambda day: [STATION, WEB] if day != "2026-12-21" else [STATION]
        self.assertTrue(self.go("2026-12-23T03:30:00"))
        self.folder = os.path.join(self.settings["archive"], "current", "ipfs")
        self.index = daily.Archive(self.settings["archive"]).index()[0]
        self.said.clear()

    def files(self):
        out = {}
        for name in os.listdir(self.folder):
            with open(os.path.join(self.folder, name), "rb") as handle:
                out[name] = handle.read()
        return out

    def take(self, station=STATION, apply=True):
        return remover.remove(self.settings, station, apply, self.said.append)

    def rows(self, day, station):
        index = daily.Archive(self.settings["archive"]).index()[0]
        return days.station_rows(index, day, station, self.files().__getitem__)

    def test_first_it_only_says_what_would_change(self):
        before = self.files()
        self.assertEqual(self.take(apply=False), 3)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.said[-1], "nothing was changed; run it again with --apply")
        self.assert_nothing_left()

    def test_the_station_goes_and_its_neighbours_stay(self):
        before, kept = self.files(), self.rows("2026-12-20", WEB)
        self.assertEqual(self.take(), 3)
        after = self.files()
        for name, data in after.items():
            self.assertNotIn(STATION.encode(), data, name)
        self.assertEqual(self.published(), {"2026-12-20": 1, "2026-12-22": 1})
        self.assertEqual(self.rows("2026-12-20", WEB), kept)
        old = {line.strip() for line in self.said if line.startswith("  ")}
        self.assertIn(self.index, old)
        self.assertEqual(old & set(after), set())
        self.assertTrue(all(STATION.encode() not in data for name, data in before.items() if name not in old and name in after))
        self.assert_nothing_left()

    def test_the_result_is_what_the_day_would_have_been_without_it(self):
        self.take()
        alone = daily.Archive(self.settings["archive"]).index()[1]["entries"]
        self.settings["archive"], self.settings["state"] = self.root + "/other", self.root + "/other-state"
        os.mkdir(self.settings["archive"])
        self.approved = lambda day: [WEB] if day != "2026-12-21" else []
        self.assertTrue(self.go())
        self.assertEqual(daily.Archive(self.settings["archive"]).index()[1]["entries"], alone)

    def test_the_daily_run_goes_on_and_does_not_bring_it_back(self):
        self.take()
        self.approved = lambda day: [WEB]
        self.assertTrue(self.go("2026-12-24T03:30:00"))
        self.assertEqual(set(self.lists), {"2026-12-23"})  # the emptied day is not made again
        self.assertEqual(self.published(), {"2026-12-20": 1, "2026-12-22": 1, "2026-12-23": 1})

    def test_a_cut_off_removal_can_be_repeated(self):
        before = self.files()
        for step in ("switch", "new_release"):
            with mock.patch.object(daily.Archive, step, side_effect=OSError("disk full")), self.assertRaises(OSError):
                self.take()
            self.assertEqual(self.files(), before)
            self.assert_nothing_left()
        self.assertTrue(self.go())  # nothing looks lost
        self.assertEqual(self.take(), 3)

    def test_days_of_format_1_lose_only_that_file(self):
        folder = tempfile.mkdtemp(dir=self.root)
        site = fixtures.FakeSite()
        site.tip = 4600
        fixtures.job.prepare(fixtures.api_for(site), [STATION], DAY, folder)
        other = os.path.join(folder, f"{WEB}-{DAY}.json")
        with open(os.path.join(folder, f"{STATION}-{DAY}.json"), "rb") as handle:
            keeper.write_file(other, handle.read().replace(STATION.encode(), WEB.encode()))
        old = av.build_manifest([other, os.path.join(folder, f"{STATION}-{DAY}.json")])
        new, files, left = remover.without(old, DAY, STATION, None)
        self.assertEqual((new, files, left), (av.build_manifest([other]), [], 1))
        self.assertIsNone(remover.without(new, DAY, STATION, None))

    def test_what_it_refuses(self):
        self.assertEqual(self.take(code(7)), 0)
        self.assertEqual(self.said, ["this station is in no archived day"])
        with self.assertRaisesRegex(ValueError, "station code"):
            self.take(fixtures.STATION_ID)
        with open(os.path.join(self.settings["state"], "lock"), "w", encoding="ascii") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError, "going on"):
                self.take()
        self.words(self.settings["privateWords"], "firstBlock")
        before = self.files()
        with self.assertRaisesRegex(ValueError, "private word"):
            self.take()
        self.assertEqual(self.files(), before)


def load_tests(loader, _tests, _pattern):
    """Only the tests written in this file: two classes borrow the daily run's host, not its tests."""
    suite = unittest.TestSuite()
    for case in (FormatTest, ArchiveTest, ReadmeTest, LicenceTest, RemoveTest):
        suite.addTests(case(name) for name in sorted(vars(case)) if name.startswith("test_"))
    return suite


if __name__ == "__main__":
    unittest.main()
