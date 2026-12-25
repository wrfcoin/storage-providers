#!/usr/bin/env python3
"""Tests for our own second copy of the archive:  python3 -I scripts/archive_mirror_test.py   (made-up data, no network)"""
import contextlib
import fcntl
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import archive_days as days  # noqa: E402
import archive_index  # noqa: E402
import archive_keeper as keeper  # noqa: E402
import archive_keeper_test as fixtures  # noqa: E402
import archive_mirror as mirror  # noqa: E402
import archive_publish as publish  # noqa: E402
import archive_remove as remover  # noqa: E402
import archive_verify as av  # noqa: E402
from archive_days_test import NETWORK, code, rows  # noqa: E402

DAYS = ("2026-12-20", "2026-12-21", "2026-12-22")


class MirrorTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        self.settings = {"schema": mirror.SETTINGS_SCHEMA, "from": "https://archive.example", "minFreeGiB": 30, **NETWORK,
                         "folder": os.path.join(self.root, "copy")}
        self.free, self.said, self.asked = [100 * mirror.GIB], [], []
        self.site = os.path.join(self.root, "site")
        for day in DAYS[:2]:
            self.add(day)

    def add(self, day, stations=(1, 2), site=None, network=NETWORK):
        head = days.make_head(network, day, {"height": 1000, "hash": "01" * 32}, {"height": 2121, "hash": "02" * 32})
        archive_index.add_list(site or self.site, *days.build(head, {code(n): rows(5, n) for n in stations}))
        self.index = archive_index.set_readme(site or self.site, b"about\n")

    def fetch(self, url, _limit):
        name = url.removeprefix("https://archive.example/ipfs/")
        self.asked.append(name)
        if name == "newest.json":
            return keeper.canonical({"schema": keeper.NEWEST_SCHEMA, "index": self.index})
        return self.answer(name)

    def answer(self, name):
        return keeper.Store(self.site).read(name)

    def go(self, *allowed):
        self.said.clear()
        self.asked.clear()
        mirror.mirror(self.settings, allowed, self.said.append, self.fetch, fixtures.chain.Throttle(1e9), lambda: self.free[0])

    def files(self):
        out = {}
        for folder, _, names in os.walk(self.settings["folder"]):
            for name in names:
                with open(os.path.join(folder, name), "rb") as handle:
                    out[name] = handle.read()
        return out

    def refused(self, reason, *allowed):
        before = self.files()
        with self.assertRaisesRegex((ValueError, OSError), reason):
            self.go(*allowed)
        after = self.files()
        self.assertEqual({name: after.get(name) for name in before}, before)  # nothing deleted, nothing changed
        return set(after) - set(before)

    def without(self, station, day=DAYS[0]):
        """The site after archive_remove.py took one station out of one day."""
        store = keeper.Store(self.site)
        entries = keeper.manifest_of(store.read(self.index))["entries"]
        name = archive_index.day_name(day)
        old = next(entry for entry in entries if entry["name"] == name)
        new, files, left = remover.without(store.read(old["cid"]), day, code(station), store.read)
        kept = [entry for entry in entries if entry["name"] != name]
        self.index = archive_index.write_index(self.site, kept + ([archive_index.entry_for(name, new)] if left else []),
                                               [*files, new] if left else [])
        return old["cid"]

    def test_it_copies_everything_once_and_then_only_what_is_new(self):
        self.go()
        self.assertEqual(self.said, ["OK: 2 days, 6 files, all checked; 6 new"])
        self.go()
        self.assertEqual((self.said, self.asked), (["OK: 2 days, 6 files, all checked; 0 new"], ["newest.json"]))
        self.add(DAYS[2])
        self.go()
        self.assertEqual(self.said, ["OK: 3 days, 8 files, all checked; 3 new"])
        publish.publish(self.index, keeper.Store(self.settings["folder"]), os.path.join(self.root, "again"), fixtures.PRIVACY)

    def test_a_lost_day_an_emptied_and_an_older_archive_are_refused(self):
        self.add(DAYS[2])
        self.go()
        good = self.index
        for stations in ((), DAYS[:1], DAYS[:2]):
            site = tempfile.mkdtemp(dir=self.root)
            self.index = archive_index.set_readme(site, b"about\n")
            for day in stations:
                self.add(day, site=site)
            self.site, kept = site, self.site
            self.assertLessEqual(len(self.refused("must not change")), 1)  # at most the refused index is kept
            self.assertIn("on the site, 2026-12-22 is gone", self.said)
            self.site = kept
        self.index = good
        self.go()

    def test_a_changed_day_needs_a_person_and_exactly_that_day(self):
        self.go()
        old = self.without(1)
        self.refused("must not change")
        self.assertEqual(self.said, [f"on the site, {DAYS[0]} has other content"])
        self.refused("must not change", DAYS[1])
        self.refused("2026-12-21 has not changed", DAYS[0], DAYS[1])
        before = self.files()
        self.go(DAYS[0])
        self.assertIn(f"kept, though the site no longer names it: {old}", self.said)
        self.assertEqual(len(self.said), 3)  # the old list, its file, and OK
        self.assertTrue(set(before) <= set(self.files()))
        self.go()  # from now on this is the day we hold
        self.assertRegex(self.said[0], "^OK: 2 days")
        self.refused("has not changed", DAYS[0])  # a leave is good for one change only

    def test_a_day_that_goes_completely_is_also_named(self):
        self.go()
        self.without(1)
        self.without(2)
        self.refused("must not change")
        self.assertEqual(self.said, [f"on the site, {DAYS[0]} is gone"])
        self.go(DAYS[0])
        self.assertRegex(self.said[-1], "^OK: 1 days")

    def test_it_stops_before_the_disk_is_full(self):
        self.go()
        self.add(DAYS[2])
        self.free[0] = 30 * mirror.GIB + av.MAX_BLOCK - 1
        self.assertEqual(self.refused("less than 30 GiB free"), set())
        self.free[0] += 1
        self.go()
        self.free[0] = 0
        self.go()  # nothing new needs no room
        self.add("2026-12-23")
        values = iter([10 ** 12] * 2 + [0] * 9)  # it fills up on the way: asked before every file
        with self.assertRaisesRegex(ValueError, "free"):
            mirror.mirror(self.settings, (), self.said.append, self.fetch, fixtures.chain.Throttle(1e9), lambda: next(values))
        self.free[0] = 10 ** 12
        self.go()

    def test_unchanged_index_at_disk_floor_does_not_rewrite_index(self):
        self.go()
        self.free[0] = 30 * mirror.GIB
        with mock.patch.object(keeper, "write_file", side_effect=AssertionError("must not rewrite unchanged index.json")):
            self.go()
        self.assertRegex(self.said[-1], "^OK: 2 days, 6 files, all checked; 0 new$")

    def test_a_wrong_answer_or_a_damaged_copy_is_noticed(self):
        self.go()
        self.add(DAYS[2])
        self.answer = lambda _: b"something else"
        self.assertEqual(self.refused("do not match that address"), set())
        del self.answer
        self.go()
        objects = os.path.join(self.settings["folder"], "objects")
        for name in os.listdir(objects):
            path = os.path.join(objects, name)
            with open(path, "rb") as handle:
                data = handle.read()
            with open(path, "ab") as handle:
                handle.write(b" ")
            self.refused("damaged")
            self.assertNotIn(name, self.asked)
            with open(path, "wb") as handle:
                handle.write(data)
        self.go()

    def test_a_lost_index_is_not_taken_for_a_first_run(self):
        self.go()
        os.unlink(os.path.join(self.settings["folder"], "index.json"))
        self.refused("somebody has to look")

    def test_a_first_run_that_was_cut_off_goes_on(self):
        real, self.answer = self.answer, None
        count = iter(range(99))
        self.answer = lambda name: real(name) if next(count) < 3 else (_ for _ in ()).throw(OSError("gone"))
        with self.assertRaises(OSError):
            self.go()
        self.answer = real
        self.go()
        self.assertEqual(self.said, ["OK: 2 days, 6 files, all checked; 3 new"])

    def test_another_network_is_refused(self):
        self.settings["genesisHash"] = "cd" * 32
        with self.assertRaisesRegex(ValueError, "another network"):
            self.go()
        self.assertFalse(os.path.exists(os.path.join(self.settings["folder"], "index.json")))

    def test_one_run_at_a_time(self):
        self.go()
        with open(os.path.join(self.settings["folder"], "lock"), "w", encoding="ascii") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.refused("another run")

    def test_settings_and_the_command(self):
        path = os.path.join(self.root, "settings.json")

        def read(**changes):
            with open(path, "w", encoding="ascii") as handle:
                json.dump({**self.settings, **changes}, handle)
            return mirror.read_settings(path)
        self.assertEqual(read(), self.settings)
        for changes in ({"from": "https://x/ipfs"}, {"from": "file:///x"}, {"folder": "here"}, {"minFreeGiB": 0}, {"minFreeGiB": "30"},
                        {"chainId": 888}, {"more": 1}, {"schema": "x"}):
            with self.assertRaises(ValueError, msg=str(changes)):
                read(**changes)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(mirror.main([path]), 1)
        self.assertRegex(out.getvalue().splitlines()[-1], "^PROBLEM: ")

    def test_refuses_invalid_allowed_day_name(self):
        self.go()
        for bad in ("../2026-12-20", "2026-99-99", "not-a-day"):
            self.refused("day|time data", bad)

    def test_refuses_symlink_in_index_objects_and_lock(self):
        self.go()
        # Symlinked lock file must not clobber target.
        outside = os.path.join(self.root, "outside")
        with open(outside, "wb") as handle:
            handle.write(b"keep")
        lock_path = os.path.join(self.settings["folder"], "lock")
        os.unlink(lock_path)
        os.symlink(outside, lock_path)
        with self.assertRaises(OSError):
            self.go()
        with open(outside, "rb") as handle:
            self.assertEqual(handle.read(), b"keep")
        os.unlink(lock_path)

        # Symlinked index.json (including dangling) must be refused.
        idx_path = os.path.join(self.settings["folder"], "index.json")
        with open(idx_path, "rb") as handle:
            saved_index = handle.read()
        os.unlink(idx_path)
        os.symlink(os.path.join(self.root, "missing"), idx_path)
        with self.assertRaises(OSError):
            self.go()
        os.unlink(idx_path)
        with open(idx_path, "wb") as handle:
            handle.write(saved_index)

        # Symlinked objects/ directory must be refused.
        real_objects = os.path.join(self.settings["folder"], "objects")
        moved_objects = os.path.join(self.root, "moved-objects")
        os.rename(real_objects, moved_objects)
        os.symlink(moved_objects, real_objects)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.go()

    def test_refuses_format2_chunk_with_mismatched_declared_size(self):
        self.go()
        head = days.make_head(NETWORK, DAYS[2], {"height": 1000, "hash": "01" * 32}, {"height": 2121, "hash": "02" * 32})
        day_list, files = days.build(head, {code(1): rows(5, 1)})
        tampered = json.loads(day_list)
        tampered["files"][0]["bytes"] = 1  # wrong declared byte length for a valid CID
        tampered_bytes = keeper.canonical(tampered)
        store = keeper.Store(self.site)
        for cid, body in files.items():
            store.write(cid, body)
        store.write(av.raw_cid_v1(tampered_bytes), tampered_bytes)
        entries = keeper.manifest_of(store.read(self.index))["entries"]
        entries.append(archive_index.entry_for(archive_index.day_name(DAYS[2]), tampered_bytes))
        self.index = archive_index.write_index(self.site, entries, [])
        self.refused("does not match its address")


if __name__ == "__main__":
    unittest.main()
