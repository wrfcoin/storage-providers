#!/usr/bin/env python3
"""Tests for the archive keeper and station-day tools:  python3 -I scripts/archive_keeper_test.py

No live service is used: a loopback HTTP server stands in for the public chain reads and the archive.
"""
import contextlib
import datetime
import hashlib
import http.server
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import archive_chain as chain  # noqa: E402
import archive_index  # noqa: E402
import archive_keeper as keeper  # noqa: E402
import archive_publish as publish  # noqa: E402
import archive_station_day as station_day  # noqa: E402
import archive_station_job as job  # noqa: E402
import archive_verify as av  # noqa: E402

# Invented, like every station and reading here. The aliases are known answers.
STATION_ID, STATION = "mob-" + "0123456789abcdef" * 2, "st_83e2024fd9bf"
WEB_ID, WEB_STATION = "pws-0123456789abcdef", "st_84834b6d03b3"
DAY = "2026-12-20"


def private_words(*words):
    return publish.Privacy(keeper.canonical({"schema": publish.WORDS_SCHEMA, "words": list(words)}))


PRIVACY = private_words("bigtower", "q7")  # made-up machine names
START = datetime.datetime(2026, 12, 19, 12, 0, 0, tzinfo=datetime.timezone.utc)
TIP = 3400


def block_moment(height):
    # Uneven spacing (60 to 94 s) so finding the day's edges cannot rely on a fixed pace.
    return START + datetime.timedelta(seconds=77 * (height - 1000) + (height * 7919) % 18)


class FakeSite:
    """The three public reads plus /ipfs/<cid>, with switches to misbehave."""

    def __init__(self):
        self.objects, self.reads, self.value, self.tip, self.extra = {}, [], 21.5, TIP, {}
        self.hidden = None
        self.salt = b""

    def answer(self, path):
        self.reads.append(path)
        url = urllib.parse.urlparse(path)
        if url.path.startswith("/ipfs/"):
            return self.objects.get(url.path[6:])
        if url.path == "/api/blockchain/blocks":
            return json.dumps({"blocks": [{"height": self.tip}, {"height": self.tip - 1}]}).encode()
        if url.path.startswith("/api/blockchain/blocks/"):
            height = int(url.path.rsplit("/", 1)[1])
            if height > self.tip:
                return None
            stamp = block_moment(height).strftime("%Y-%m-%dT%H:%M:%S") + ".123456789+00:00"
            digest = hashlib.sha256(self.salt + str(height).encode()).hexdigest()
            return json.dumps({"height": height, "hash": digest, "timestamp": stamp}).encode()
        if url.path == f"/api/public/station-history/{STATION}":
            query = {k: int(v[0]) for k, v in urllib.parse.parse_qs(url.query).items()}
            after = query.get("after", query["fromHeight"] - 1)
            top = min(query["toHeight"], after + 512, self.tip)
            rows = [self.reading(h) for h in range(after + 1, top + 1) if h % 5 == 0 and h != self.hidden]
            done = top >= query["toHeight"] or top == self.tip
            return json.dumps({"station": {"alias": STATION, "latitude": 1.2, "longitude": 3.4},
                               "observations": rows, "chainHeight": self.tip,
                               "next": None if done else {"after": top, "offset": 0}}).encode()
        return None

    def reading(self, height):
        return {"height": height, "observedAt": 1_797_000_000 + height, "temperatureC": self.value,
                "humidityPct": 72.0, "pressureHpa": 1013.0, "windSpeedMs": -0.0, "precipitationMm": 0,
                "dewpointC": 3.25, "provenanceClass": "real", "attestation": {"approvals": 2, "hasQuorum": True},
                **self.extra}


@contextlib.contextmanager
def serve(site):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = site.answer(self.path)
            self.send_response(404 if body is None else 200)
            self.end_headers()
            self.wfile.write(body or b"")

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def api_for(site):
    def fetcher(url, _limit):
        body = site.answer(url[len("http://fake"):])
        if body is None:
            raise OSError("HTTP 404")
        return body
    return chain.ChainApi("http://fake", per_minute=1e9, fetcher=fetcher)


def manifest_for(site, files):
    with tempfile.TemporaryDirectory() as folder:
        paths = []
        for name, body in files.items():
            paths.append(os.path.join(folder, name))
            with open(paths[-1], "wb") as handle:
                handle.write(body)
            site.objects[av.raw_cid_v1(body)] = body
        data = av.build_manifest(paths)
    site.objects[av.raw_cid_v1(data)] = data
    return data


def archive(site):
    big = bytes((i * 31) & 0xFF for i in range(200_000))
    first = manifest_for(site, {"a.json": b"alpha", "big.bin": big})
    second = manifest_for(site, {"b.json": b"beta"})
    return av.raw_cid_v1(manifest_for(site, {"one.json": first, "two.json": second}))


class Core4Vectors(unittest.TestCase):
    """Values printed by core4 keeper-proof (feature retrieval-audit) at 9ccd7827."""

    def test_same_hashes_seed_questions_and_path_as_the_rust_code(self):
        with open(os.path.join(HERE, "archive-fixtures", "core4-audit-vectors.json")) as handle:
            want = json.load(handle)
        held = []
        for item in want["commitments"]:
            data = bytes((i * 31 + item["salt"]) & 0xFF for i in range(item["len"]))
            held.append(keeper.commitment(item["cid"], data))
            self.assertEqual(held[-1]["root"], item["root"])
            self.assertEqual(keeper.chunk_count(len(data)), item["chunks"])
        seed = keeper.combine_seed([bytes([i + 1]) * 32 for i in range(8)])
        self.assertEqual(seed.hex(), want["seed"])
        drawn = keeper.draw_challenges(seed, want["epoch"], want["keeper"], reversed(held), 6)
        self.assertEqual([[item["cid"], index] for item, index in drawn], want["challenges"])
        _, path = keeper.answer(data, 6)
        self.assertEqual([p.hex() for p in path], want["path_salt5_chunk6"])


class KeeperTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.site, self.store = FakeSite(), keeper.Store(folder.name)
        self.index = archive(self.site)

    def fill(self):
        fetcher = lambda url, _limit: self.site.answer(url[len("http://fake"):])  # noqa: E731
        return keeper.mirror("http://fake", self.index, self.store, 1e9, fetcher)

    def proof(self, name="keeper-one", epoch=2):
        self.fill()
        holdings = keeper.build_holdings(self.index, self.store)
        return holdings, keeper.prove(api_for(self.site), epoch, name, holdings, self.store)

    def test_mirror_gets_everything_once_and_repairs_damage(self):
        self.assertEqual(self.fill(), (6, 6))
        self.assertEqual(self.fill(), (6, 0))
        with open(os.path.join(self.store.folder, av.raw_cid_v1(b"alpha")), "wb") as handle:
            handle.write(b"alphX")
        self.assertEqual(self.fill(), (6, 1))

    def test_mirror_refuses_wrong_bytes(self):
        self.site.objects[av.raw_cid_v1(b"alpha")] = b"alphX"
        with self.assertRaisesRegex(ValueError, "do not match"):
            self.fill()
        self.assertFalse(self.store.has(av.raw_cid_v1(b"alpha")))

    def test_cid_has_one_spelling_and_cannot_leave_the_folder(self):
        cid = av.raw_cid_v1(b"alpha")
        for bad in ("../" + cid, cid[0] + cid[1:].upper(), "b", None, cid + "/x"):
            with self.assertRaises(ValueError):
                keeper.check_cid(bad)

    def test_honest_proof_passes(self):
        holdings, proof = self.proof()
        keeper.check(api_for(self.site), 2, "keeper-one", holdings, proof)

    def test_proof_is_tied_to_keeper_epoch_holdings_and_chain(self):
        holdings, proof = self.proof()
        api = api_for(self.site)
        with self.assertRaisesRegex(ValueError, "another keeper"):
            keeper.check(api, 2, "keeper-two", holdings, proof)
        with self.assertRaisesRegex(ValueError, "another epoch"):
            keeper.check(api, 3, "keeper-one", holdings, proof)
        fewer = json.loads(holdings)
        fewer["commitments"].pop()
        with self.assertRaisesRegex(ValueError, "another holdings"):
            keeper.check(api, 2, "keeper-one", keeper.canonical(fewer), proof)
        relabelled = json.loads(proof)
        relabelled["keeper"] = "keeper-two"
        with self.assertRaisesRegex(ValueError, "another question"):
            keeper.check(api, 2, "keeper-two", holdings, keeper.canonical(relabelled))
        self.site.salt = b"other chain"
        with self.assertRaisesRegex(ValueError, "another question"):
            keeper.check(api_for(self.site), 2, "keeper-one", holdings, proof)

    def test_changed_chunk_path_or_missing_answer_is_refused(self):
        holdings, proof = self.proof()

        def refused(change, reason):
            value = json.loads(proof)
            change(value["answers"])
            with self.assertRaisesRegex(ValueError, reason):
                keeper.check(api_for(self.site), 2, "keeper-one", holdings, keeper.canonical(value))

        def flip(answers):
            raw = bytearray(keeper.base64.b64decode(answers[0]["chunk"]))
            raw[0] ^= 1
            answers[0]["chunk"] = keeper.base64.b64encode(raw).decode()

        refused(flip, "does not match the archive")
        refused(lambda a: a[0]["path"].append("00" * 32), "does not match the archive")
        refused(lambda a: a.pop(), "exactly 4 answers")

    def test_path_must_reach_the_top(self):
        data = b"x" * (keeper.CHUNK * 3 + 5)
        held = keeper.commitment("cid", data)
        chunk, path = keeper.answer(data, 3)
        self.assertTrue(keeper.answer_ok(held, 3, chunk, path))
        self.assertFalse(keeper.answer_ok(held, 3, chunk, path + path[:1]))
        inner = {**held, "root": keeper.tree(data)[1][1].hex()}  # a lower node must not pass as the root
        self.assertFalse(keeper.answer_ok(inner, 3, chunk, path[:1]))
        self.assertFalse(keeper.answer_ok(held, 4, b"", []))

    def test_missing_object_cannot_be_proved(self):
        holdings, _ = self.proof()
        api = api_for(self.site)
        item, _index = keeper.questions(api, 2, "keeper-one", keeper.read_holdings(holdings))[0]
        os.unlink(os.path.join(self.store.folder, item["cid"]))
        with self.assertRaises(OSError):
            keeper.prove(api, 2, "keeper-one", holdings, self.store)

    def test_fetching_on_demand_passes_and_is_never_called_storing(self):
        holdings, _ = self.proof()
        site = self.site

        class OnDemand:
            def read(self, cid):
                return site.objects[cid]

        proof = keeper.prove(api_for(site), 2, "keeper-one", holdings, OnDemand())
        with tempfile.TemporaryDirectory() as folder, serve(site) as url:
            files = [os.path.join(folder, name) for name in ("held", "proof")]
            for path, data in zip(files, (holdings, proof)):
                keeper.write_file(path, data)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = keeper.main(["check", "--api", url, "--per-minute", "1e9", "--keeper", "keeper-one",
                                    "--holdings", files[0], "--epoch", "2", files[1]])
        claim, limits = out.getvalue().split("This does NOT show:")
        self.assertEqual(code, 0)
        self.assertIn("could produce", claim)
        self.assertNotRegex(claim.lower(), r"stor|hold|held|keeps|kept|has a copy")
        for words in ("separate copy", "fetching them on demand passes too", "not signed"):
            self.assertIn(words, limits)

    def test_published_folder_has_exactly_the_named_objects(self):
        self.fill()
        stray = b"in the store but not in the index"
        self.store.write(av.raw_cid_v1(stray), stray)
        out = os.path.join(self.store.folder, "..", "public")
        newest = publish.publish(self.index, self.store, out, PRIVACY)
        files = set(os.listdir(os.path.join(out, "ipfs")))
        named = set(keeper.walk(self.index, self.store.read))
        self.assertEqual(files, named | {*newest["holdings"]["parts"], "newest.json"})
        self.assertEqual(len(newest["holdings"]["parts"]), 1)
        self.assertEqual((newest["index"], newest["objects"]), (self.index, 6))
        for name in files - {"newest.json"}:
            self.assertTrue(av.verify(name, av.read_object(os.path.join(out, "ipfs", name))))
        with open(os.path.join(out, "ipfs", newest["holdings"]["parts"][0]), "rb") as handle:
            self.assertEqual(handle.read(), keeper.build_holdings(self.index, self.store))
        with self.assertRaisesRegex(ValueError, "not empty"):
            publish.publish(self.index, self.store, out, PRIVACY)

    def big_archive(self):
        """7,000 tiny objects: enough for a holdings file above the 1 MiB limit of one object."""
        objects = {}

        def manifest(files):
            entries = [{"name": name, "cid": av.raw_cid_v1(body), "sha256": hashlib.sha256(body).hexdigest(),
                        "bytes": len(body)} for name, body in sorted(files.items())]
            objects.update({av.raw_cid_v1(body): body for body in files.values()})
            data = keeper.canonical({"schema": av.MANIFEST_SCHEMA, "entries": entries})
            objects[av.raw_cid_v1(data)] = data
            return data

        halves = {f"half-{half}.json": manifest({f"{i}.json": b"%d" % i for i in range(half * 3500, (half + 1) * 3500)})
                  for half in range(2)}
        index = av.raw_cid_v1(manifest(halves))
        return index, objects

    def test_holdings_past_one_object_are_split_and_join_again(self):
        index, objects = self.big_archive()

        class Memory:
            def read(self, cid):
                return objects[cid]

        whole = keeper.build_holdings(index, Memory())
        self.assertGreater(len(whole), av.MAX_BLOCK)
        written = {}
        original = keeper.write_file
        keeper.write_file = lambda path, data, public=True: written.__setitem__(os.path.basename(path), data)
        try:
            newest = publish.publish(index, Memory(), os.path.join(self.store.folder, "..", "public"), PRIVACY)
        finally:
            keeper.write_file = original
        parts = newest["holdings"]["parts"]
        self.assertEqual(len(parts), 2)
        self.assertLessEqual(max(map(len, written.values())), av.MAX_BLOCK)
        self.assertEqual(set(written), set(objects) | set(parts) | {"newest.json"})

        def get(change=None, wanted=index):
            files = dict(written)
            if change:
                change(files)
            return keeper.get_holdings("http://fake", wanted, 1e9, lambda url, _limit: files[url.rsplit("/", 1)[1]])

        self.assertEqual(get(), whole)
        keeper.check(api_for(self.site), 2, "me", get(),
                     keeper.prove(api_for(self.site), 2, "me", whole, Memory()))

        def edit(**changes):
            def change(files):
                value = json.loads(files["newest.json"])
                value.update({k: v for k, v in changes.items() if k in value})
                value["holdings"].update({k: v for k, v in changes.items() if k in value["holdings"]})
                files["newest.json"] = keeper.canonical(value)
            return change

        other = av.raw_cid_v1(b"other")
        relabelled = keeper.canonical({**json.loads(whole), "index": other})
        cut = [relabelled[:av.MAX_BLOCK], relabelled[av.MAX_BLOCK:]]

        def foreign(files):
            files.update({av.raw_cid_v1(piece): piece for piece in cut})
            edit(parts=[av.raw_cid_v1(piece) for piece in cut], sha256=hashlib.sha256(relabelled).hexdigest())(files)

        for change, reason in ((lambda f: f.update({parts[1]: f[parts[1]][:-1] + b"x"}), "do not match that address"),
                               (edit(parts=parts[::-1]), "do not join"), (edit(parts=parts[:1]), "impossible"),
                               (edit(bytes=len(whole) - 1), "do not join"), (edit(bytes=2 ** 40), "impossible"),
                               (edit(bytes=65 * av.MAX_BLOCK, parts=parts[:1] * 65), "impossible"),
                               (edit(index=other), "another index"), (foreign, "belongs to another index"),
                               (edit(schema="x"), "no usable newest.json")):
            with self.assertRaisesRegex(ValueError, reason):
                get(change)

    def test_nothing_is_published_when_a_private_word_appears(self):
        signed = {"receipt": {"server_id": "node-bigtower"}, "signature": "00"}
        hidden = {
            "file name in a manifest": {"bigtower-epoch-1.json": b"x"},
            "short name in a manifest": {"q7-epoch-1.json": b"x"},
            "signed content": {"a.json": json.dumps(signed).encode()},
            "other letter case": {"a.txt": b"from BigTower2"},
            "JSON escapes": {"a.json": b'{"id":"\\u0062igtower"}'},
            "JSON key": {"a.json": b'{"\\u0062igtower":1}'},
            "hex": {"a.json": json.dumps({"claim_hex": (b"\x07\x00node-bigtower\x01").hex()}).encode()},
            "list of numbers": {"a.json": json.dumps({"raw": list(b"node-bigtower")}).encode()},
            "home address": {"a.txt": b"addr /ip4/192.168.7.7/tcp/1"},
            "shared address": {"a.txt": b"http://100.90.1.2:80"},
            "folder path": {"a.txt": b"/home/someone/x"}}
        for name, files in hidden.items():
            with self.subTest(name):
                site, out = FakeSite(), os.path.join(self.store.folder, "..", "refused")
                index = av.raw_cid_v1(manifest_for(site, {"m.json": manifest_for(site, files)}))
                for cid, data in site.objects.items():
                    self.store.write(cid, data)
                with self.assertRaisesRegex(ValueError, "nothing was published") as caught:
                    publish.publish(index, self.store, out, PRIVACY)
                self.assertNotRegex(str(caught.exception).lower(), "bigtower|q7|someone|192|100")
                self.assertFalse(os.path.exists(out))

    def test_privacy_check_accepts_ordinary_objects(self):
        for data in (b'{"id":"node-1","note":"aq7b 1.10.0.0.1 110.1.2.3 172.15.0.1"}', bytes(range(256)),
                     json.dumps({"hex": b" q7 ".hex()}).encode()):  # two bytes turn up in binary by chance
            PRIVACY.check("cid", data)

    def test_word_list_is_required_and_strict(self):
        for bad in ({"words": []}, {"words": ["x"]}, {"words": [" ab"]}, {"words": [1]}, {"words": "bigtower"}, {}):
            with self.assertRaises(ValueError):
                publish.Privacy(keeper.canonical({"schema": publish.WORDS_SCHEMA, **bad}))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            publish.main(["--index", self.index, "store", "out"])

    def test_damaged_store_is_not_published(self):
        self.fill()
        with open(os.path.join(self.store.folder, av.raw_cid_v1(b"beta")), "wb") as handle:
            handle.write(b"betX")
        out = os.path.join(self.store.folder, "..", "public")
        with self.assertRaisesRegex(ValueError, "damaged"):
            publish.publish(self.index, self.store, out, PRIVACY)
        self.assertFalse(os.path.exists(out))

    def test_newest_epoch_waits_for_confirmations(self):
        ready = 2 * keeper.EPOCH_BLOCKS + keeper.SEED_SPAN - 1 + keeper.CONFIRMATIONS
        self.assertEqual(keeper.newest_epoch(ready), 2)
        self.assertEqual(keeper.newest_epoch(ready - 1), 1)
        with self.assertRaises(ValueError):
            keeper.newest_epoch(500)


class StationDayTest(unittest.TestCase):
    def setUp(self):
        self.site = FakeSite()
        self.data = station_day.build(api_for(self.site), STATION, DAY)

    def test_day_holds_exactly_its_blocks_and_no_position(self):
        value = json.loads(self.data)
        start, end = station_day.day_edges(DAY)
        inside = [h for h in range(1000, TIP) if start <= block_moment(h) < end]
        self.assertEqual((value["firstBlock"]["height"], value["lastBlock"]["height"]), (inside[0], inside[-1]))
        self.assertEqual([r["height"] for r in value["readings"]], [h for h in inside if h % 5 == 0])
        self.assertEqual(set(value["readings"][0]), {"height", "observedAt", *station_day.FIELDS})
        for word in (b"itude", b"provenance", b"attestation"):
            self.assertNotIn(word, self.data)
        self.assertLess(len(self.site.reads), 45)

    def test_rebuild_gives_the_same_bytes_later(self):
        self.site.tip += 500
        self.assertEqual(station_day.build(api_for(self.site), STATION, DAY), self.data)
        station_day.check(api_for(self.site), self.data)

    def test_outside_text_must_match_exactly(self):
        api = api_for(self.site)
        for bad in (STATION + "\n", STATION.upper()):
            with self.assertRaisesRegex(ValueError, "alias looks like"):
                station_day.build(api, bad, DAY)
        for bad in (DAY + "\n", "２０２６-12-20", "2026-12-2٠"):
            with self.assertRaisesRegex(ValueError, "a day looks like"):
                station_day.day_edges(bad)
        for bad in ("2026-12-2٠T00:00:00Z", "2026-12-20T00:00:00Z\n", "2026-12-20T00:00:00+01:00"):
            api.blocks[1] = {"height": 1, "timestamp": bad, "hash": "ab" * 32 + "\n"}
            with self.assertRaisesRegex(ValueError, "no UTC timestamp"):
                station_day.block_time(api, 1)
        with self.assertRaisesRegex(ValueError, "has no hash"):
            api.block_hash(1)
        with self.assertRaisesRegex(ValueError, "keeper name"):
            keeper.check_keeper("my-pc\n")

    def test_a_reading_the_server_leaves_out_is_not_noticed(self):
        # The documented limit, pinned so the docs and the behaviour stay in step.
        self.site.hidden = json.loads(self.data)["readings"][0]["height"]
        short = station_day.build(api_for(self.site), STATION, DAY)
        self.assertNotEqual(short, self.data)
        station_day.check(api_for(self.site), short)
        self.site.hidden = None  # a second server that does have the reading exposes it
        with self.assertRaisesRegex(ValueError, "does not match the chain"):
            station_day.check(api_for(self.site), short)

    def test_a_field_outside_the_allow_list_stops_the_build(self):
        for name in ("cellId", "referenceStation", "distanceKm", "latitude"):
            self.site.extra = {name: 1}
            with self.assertRaisesRegex(ValueError, "allow-list: " + name):
                station_day.build(api_for(self.site), STATION, DAY)

    def test_a_finished_file_has_only_allowed_fields_at_every_level(self):
        for place in (lambda v: v, lambda v: v["firstBlock"], lambda v: v["lastBlock"], lambda v: v["readings"][3]):
            value = json.loads(self.data)
            place(value)["cellId"] = 1
            with self.assertRaisesRegex(ValueError, "allow-list: cellId"):
                station_day.check_fields(value)

    def test_numbers_have_one_spelling(self):
        self.assertIn(b'"humidityPct":72,', self.data)
        self.assertIn(b'"windSpeedMs":0}', self.data)
        self.assertIn(b'"pressureHpa":1013,', self.data)

    def test_changed_reading_or_hash_is_refused(self):
        with self.assertRaisesRegex(ValueError, "does not match the chain"):
            station_day.check(api_for(self.site), self.data.replace(b"21.5", b"21.6", 1))
        self.site.salt = b"other chain"
        with self.assertRaisesRegex(ValueError, "does not match the chain"):
            station_day.check(api_for(self.site), self.data)

    def test_window_must_be_the_whole_day(self):
        for key, change, reason in (("firstBlock", 1, "too late"), ("firstBlock", -1, "not inside"),
                                    ("lastBlock", -1, "too early"), ("lastBlock", 1, "not inside")):
            value = json.loads(self.data)
            value[key]["height"] += change
            with self.assertRaisesRegex(ValueError, reason):
                station_day.check(api_for(self.site), keeper.canonical(value))

    def test_recent_day_and_lagging_server_are_refused(self):
        last = json.loads(self.data)["lastBlock"]["height"]
        self.site.tip = last + 50
        with self.assertRaisesRegex(ValueError, "too recent"):
            station_day.build(api_for(self.site), STATION, DAY)
        api = api_for(self.site)
        self.site.tip = last - 200
        with self.assertRaisesRegex(ValueError, "not read the whole day"):
            station_day.read_readings(api, STATION, last - 400, last)


class ArchiveJobTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.site, self.root, self.out = FakeSite(), folder.name, os.path.join(folder.name, "out")

    def test_nobody_is_approved_by_default(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = job.main(["--api", "http://127.0.0.1:1", "--day", DAY, self.out])
        self.assertEqual((code, out.getvalue()), (0, "OK 0 stations approved, 0 files prepared, 0 without readings\n"))
        self.assertFalse(os.path.exists(self.out))

    def test_other_stations_are_refused_before_any_request(self):
        for approved in ([], ["st_ba9876543210"]):
            with self.assertRaisesRegex(ValueError, "has not approved"):
                job.prepare(api_for(self.site), approved, DAY, self.out, STATION)
        self.assertEqual(self.site.reads, [])

    def test_approved_station_is_prepared_with_a_manifest(self):
        self.assertEqual(job.prepare(api_for(self.site), [STATION], DAY, self.out), (1, 0))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(av.check_manifest(os.path.join(self.out, "manifest.json"), self.out), 0)
        with self.assertRaisesRegex(ValueError, "not empty"):
            job.prepare(api_for(self.site), [STATION], DAY, self.out)

    @staticmethod
    def listed(*entries, **more):
        return keeper.canonical({"schema": job.APPROVALS_SCHEMA, "stations": list(entries), **more})

    def test_todays_phone_and_website_ids_are_accepted(self):
        both = self.listed({"alias": STATION, "id": STATION_ID}, {"alias": WEB_STATION, "id": WEB_ID})
        self.assertEqual(job.approved_stations(both), sorted([STATION, WEB_STATION]))
        self.assertEqual(job.approved_stations(self.listed()), [])

    def test_older_ids_are_refused(self):
        for old in ("OLD-STATION-01", "pws-old-station-a1b2c3", "pws-0123456789abcde", "mob-station",
                    WEB_ID + "0", WEB_ID.upper(), WEB_ID + "\n", "x" + WEB_ID, "mob-0123456789abcdef", ""):
            with self.assertRaisesRegex(ValueError, "this station needs a new id first"):
                job.approved_stations(self.listed({"alias": job.alias_of(old), "id": old}))

    def test_id_must_give_the_approved_alias(self):
        with self.assertRaisesRegex(ValueError, "does not give this alias"):
            job.approved_stations(self.listed({"alias": WEB_STATION, "id": STATION_ID}))

    def test_approval_list_is_strict(self):
        good = {"alias": STATION, "id": STATION_ID}
        for bad in (self.listed(good, good), self.listed(good, all=True), self.listed(STATION), self.listed({"id": 1}),
                    self.listed({**good, "id": None}), self.listed({**good, "note": "x"}), b"{", b"[]"):
            with self.assertRaises(ValueError):
                job.approved_stations(bad)

    def test_raw_id_never_leaves_the_list(self):
        old = "OLD-STATION-01"
        good, web = {"alias": STATION, "id": STATION_ID}, {"alias": WEB_STATION, "id": WEB_ID}
        cases = {  # list, extra arguments, exit code
            "works": (self.listed(good), [], 0),
            "old id": (self.listed({"alias": job.alias_of(old), "id": old}), [], 1),
            "wrong alias": (self.listed({**good, "alias": WEB_STATION}), [], 1),
            "duplicate": (self.listed(good, good), [], 1),
            "malformed": (self.listed({**good, "note": old}), [], 1),
            "cut off": (self.listed(good)[:-6], [], 1),
            "id given as station": (self.listed(good), ["--station", STATION_ID], 1),
            "server has no such station": (self.listed(web), [], 1)}
        with serve(self.site) as url:
            for name, (approved, extra, expected) in cases.items():
                with self.subTest(name):
                    path, folder = os.path.join(self.root, "list.json"), os.path.join(self.root, name)
                    keeper.write_file(path, approved, public=False)
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                        code = job.main(["--api", url, "--day", DAY, "--per-minute", "1e9", "--approved", path,
                                         *extra, folder])
                    self.assertEqual(code, expected, out.getvalue())
                    said = out.getvalue()
                    for file in os.listdir(folder) if os.path.isdir(folder) else []:
                        with open(os.path.join(folder, file)) as handle:
                            said += file + handle.read()
                    for raw in (STATION_ID, WEB_ID, old):
                        self.assertNotIn(raw, said)
                        self.assertNotIn(raw, "".join(self.site.reads))


class PublicIndexTest(unittest.TestCase):
    NEXT = "2026-12-21"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root, self.site = folder.name, FakeSite()
        self.site.tip = 4600  # far enough for two finished days
        self.store = os.path.join(self.root, "store")

    def day(self, day=DAY, stations=(STATION,)):
        folder = tempfile.mkdtemp(dir=self.root)
        self.assertEqual(job.prepare(api_for(self.site), list(stations), day, folder), (len(stations), 0))
        return folder

    def remake(self, folder, change):
        """Change the one station file, then make name, address and manifest fit again."""
        name = next(n for n in os.listdir(folder) if n != "manifest.json")
        with open(os.path.join(folder, name), "rb") as handle:
            data = change(handle.read())
        with open(os.path.join(folder, name), "wb") as handle:
            handle.write(data)
        with open(os.path.join(folder, "manifest.json"), "wb") as handle:
            handle.write(av.build_manifest([os.path.join(folder, name)]))
        return folder

    def test_days_add_up_and_the_whole_archive_can_be_published(self):
        first, added = archive_index.add_day(self.store, self.day())
        self.assertTrue(added)
        self.assertEqual(archive_index.add_day(self.store, self.day()), (first, False))
        second, _ = archive_index.add_day(self.store, self.day(self.NEXT))
        self.assertNotEqual(first, second)
        with open(os.path.join(self.store, "index.json")) as handle:
            self.assertEqual([e["name"] for e in json.load(handle)["entries"]],
                             [f"station-days-{DAY}.json", f"station-days-{self.NEXT}.json"])
        store = keeper.Store(self.store)
        self.assertEqual(len(keeper.walk(second, store.read)), 5)
        self.assertEqual(len(keeper.walk(first, store.read)), 3)  # an older index still works
        newest = publish.publish(second, store, os.path.join(self.root, "public"), PRIVACY)
        self.assertEqual((newest["index"], newest["objects"]), (second, 5))

    def test_order_of_days_does_not_matter(self):
        archive_index.add_day(self.store, self.day())
        one, _ = archive_index.add_day(self.store, self.day(self.NEXT))
        other = os.path.join(self.root, "other")
        archive_index.add_day(other, self.day(self.NEXT))
        self.assertEqual(archive_index.add_day(other, self.day())[0], one)

    def test_an_archived_day_never_changes(self):
        index, _ = archive_index.add_day(self.store, self.day())
        self.site.value = 30
        with self.assertRaisesRegex(ValueError, "archived days never change"):
            archive_index.add_day(self.store, self.day())
        with open(os.path.join(self.store, "index.json"), "rb") as handle:
            self.assertEqual(av.raw_cid_v1(handle.read()), index)

    def test_only_station_day_files_are_accepted(self):
        receipt = b'{"receipt_id":"00","claim_hex":"00","included":false}'
        spaced = lambda data: data.replace(b'{"day"', b'{ "day"', 1)  # noqa: E731
        extra = lambda data: keeper.canonical({**json.loads(data), "cellId": 1})  # noqa: E731
        other_day = lambda data: data.replace(DAY.encode(), self.NEXT.encode())  # noqa: E731
        for change, reason in ((lambda _: receipt, "not a station day"), (spaced, "not a station day"),
                               (extra, "allow-list"), (other_day, "not a station day")):
            with self.assertRaisesRegex(ValueError, reason):
                archive_index.add_day(self.store, self.remake(self.day(), change))
        self.assertFalse(os.path.exists(self.store))

    def test_folder_and_manifest_must_agree(self):
        folder = self.day()
        with open(os.path.join(folder, "notes.txt"), "w") as handle:
            handle.write("left over")
        with self.assertRaisesRegex(ValueError, "do not list the same files"):
            archive_index.add_day(self.store, folder)
        folder = self.day()
        with open(os.path.join(folder, f"{STATION}-{DAY}.json"), "ab") as handle:
            handle.write(b" ")
        with self.assertRaisesRegex(ValueError, "does not match the manifest"):
            archive_index.add_day(self.store, folder)
        mixed, later = self.day(), self.day(self.NEXT)
        name = f"{STATION}-{self.NEXT}.json"
        os.rename(os.path.join(later, name), os.path.join(mixed, name))
        files = [os.path.join(mixed, n) for n in os.listdir(mixed) if n != "manifest.json"]
        with open(os.path.join(mixed, "manifest.json"), "wb") as handle:
            handle.write(av.build_manifest(files))
        with self.assertRaisesRegex(ValueError, "exactly one day"):
            archive_index.add_day(self.store, mixed)

    def test_alias_day_and_manifest_must_be_well_formed(self):
        with open(os.path.join(self.day(), f"{STATION}-{DAY}.json")) as handle:
            good = json.load(handle)
        for change, reason in (({"station": "Station One"}, "not a station day"), ({"day": "20-12-2026"}, "a day looks")):
            folder, value = tempfile.mkdtemp(dir=self.root), {**good, **change}
            path = os.path.join(folder, f"{value['station']}-{value['day']}.json")
            keeper.write_file(path, keeper.canonical(value))
            keeper.write_file(os.path.join(folder, "manifest.json"), av.build_manifest([path]))
            with self.assertRaisesRegex(ValueError, reason):
                archive_index.add_day(self.store, folder)
        folder = self.day()
        with open(os.path.join(folder, "manifest.json"), "ab") as handle:
            handle.write(b" ")  # same content, another address
        with self.assertRaisesRegex(ValueError, "no usable manifest"):
            archive_index.add_day(self.store, folder)

    def test_damaged_store_does_not_grow(self):
        archive_index.add_day(self.store, self.day())
        objects = os.path.join(self.store, "objects")
        os.unlink(os.path.join(objects, sorted(os.listdir(objects))[0]))
        with self.assertRaises(OSError):
            archive_index.add_day(self.store, self.day(self.NEXT))


class CommandLine(unittest.TestCase):
    def test_a_stranger_can_do_the_whole_round_over_http(self):
        site = FakeSite()
        day_file = station_day.build(api_for(site), STATION, DAY)
        index = av.raw_cid_v1(manifest_for(site, {
            "weather.json": manifest_for(site, {f"{STATION}-{DAY}.json": day_file}), }))
        throttle = chain.Throttle.wait
        chain.Throttle.wait = lambda self: None
        self.addCleanup(setattr, chain.Throttle, "wait", throttle)

        def run(tool, *args):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = tool.main(list(args))
            return code, out.getvalue() + err.getvalue()

        with tempfile.TemporaryDirectory() as folder, serve(site) as url:
            store, held, proof = (os.path.join(folder, n) for n in ("store", "held.json", "proof.json"))
            self.assertEqual(run(keeper, "mirror", "--from", url, "--index", index, store)[0], 0)
            self.assertEqual(run(keeper, "holdings", "--index", index, store, held)[0], 0)
            common = ("--api", url, "--keeper", "my-pc", "--holdings", held)
            self.assertEqual(run(keeper, "prove", *common, store, proof),
                             (0, "OK proof for my-pc, epoch 3\n" + keeper.LIMITS + "\n"))
            code, text = run(keeper, "check", *common, "--epoch", "3", proof)
            self.assertEqual((code, text[:28]), (0, "OK my-pc could produce the a"))
            self.assertEqual(run(keeper, "check", *common, "--epoch", "2", proof)[0], 1)
            kept = os.path.join(store, "objects", av.raw_cid_v1(day_file))
            self.assertEqual(run(station_day, "check", "--api", url, kept)[0], 0)
            site.value = 30
            self.assertEqual(run(station_day, "check", "--api", url, kept)[0], 1)

    def test_own_node_gives_the_same_hashes(self):
        site = FakeSite()

        def fetcher(url, _limit):
            path = url[len("http://fake"):]
            path = "/api/blockchain/blocks" + (path[12:] if path.startswith("/chain/block/") else "")
            return json.dumps({"ok": True, "data": json.loads(site.answer(path))}).encode()

        node = chain.NodeApi("http://fake", per_minute=1e9, fetcher=fetcher)
        self.assertEqual((node.tip(), node.block_hash(7)), (TIP, api_for(site).block_hash(7)))
        node.fetcher = lambda url, _limit: b'{"ok":false,"data":{}}'
        with self.assertRaisesRegex(ValueError, "unexpected answer"):
            node.block_hash(8)

    def test_read_limit_stops_and_counts_failures(self):
        calls = []

        def fetcher(url, _limit):
            calls.append(url)
            raise OSError("HTTP 429")

        api = chain.ChainApi("http://fake", per_minute=1e9, fetcher=fetcher, max_reads=2)
        for _ in range(2):
            with self.assertRaises(OSError):
                api.block(1)
        with self.assertRaisesRegex(ValueError, "limit of 2 reads"):
            api.block(1)
        self.assertEqual(len(calls), 2)

    def test_throttle_spaces_calls(self):
        now, naps = [0.0], []

        def sleep(seconds):
            naps.append(seconds)
            now[0] += seconds

        throttle = chain.Throttle(30, clock=lambda: now[0], sleep=sleep)
        for _ in range(3):
            throttle.wait()
        self.assertEqual(naps, [2.0, 2.0])


if __name__ == "__main__":
    unittest.main()
