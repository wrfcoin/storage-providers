#!/usr/bin/env python3
"""Tests for archive_verify.py:  python3 -I scripts/archive_verify_test.py"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import archive_verify as av  # noqa: E402

# Known answers from Kubo (ipfs add --cid-version=1 --raw-leaves) for these exact bytes.
EMPTY_CID = "bafkreihdwdcefgh4dqkjv67uzcmw7ojee6xedzdetojuzjevtenxquvyku"
# CIDv0 (dag-pb) of a UnixFS file: a valid CID, but not a plain digest of the bytes.
DAG_PB_CID = "QmbFMke1KXqnYyBBWxB74N4c5SBnJMVAiMNRcGu6x1AwQH"


class ArchiveVerifyTest(unittest.TestCase):
    def test_empty_known_answer(self):
        self.assertEqual(av.raw_cid_v1(b""), EMPTY_CID)

    def test_roundtrip_and_tamper(self):
        data = b'{"schema":"weather-temperature-daily/v1"}'
        cid = av.raw_cid_v1(data)
        self.assertTrue(cid.startswith("bafkrei"))
        self.assertTrue(av.verify(cid, data))
        self.assertFalse(av.verify(cid, data + b" "))

    def test_refuses_other_cid_shapes(self):
        for cid in (DAG_PB_CID, "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi", "b", "xyz"):
            with self.assertRaises(ValueError):
                av.digest_from_cid(cid)

    def test_manifest_is_deterministic_and_checks(self):
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for name, body in (("b.json", b"2"), ("a.json", b"1")):
                path = os.path.join(d, name)
                with open(path, "wb") as handle:
                    handle.write(body)
                paths.append(path)
            first = av.build_manifest(paths)
            self.assertEqual(first, av.build_manifest(list(reversed(paths))))
            manifest = os.path.join(d, "manifest.json")
            with open(manifest, "wb") as handle:
                handle.write(first)
            self.assertEqual(av.check_manifest(manifest, d), 0)
            with open(paths[0], "ab") as handle:
                handle.write(b"x")
            self.assertEqual(av.check_manifest(manifest, d), 1)

    def _check(self, manifest_obj, files):
        """Write files and a manifest (bytes as given) into a temp dir; return check_manifest's exit."""
        import json
        with tempfile.TemporaryDirectory() as d:
            for name, body in files.items():
                with open(os.path.join(d, name), "wb") as handle:
                    handle.write(body)
            path = os.path.join(d, "manifest.json")
            with open(path, "w") as handle:
                json.dump(manifest_obj, handle)
            try:
                return av.check_manifest(path, d)
            except (ValueError, KeyError, TypeError, AttributeError):
                return 1

    def _entry(self, name, body):
        import hashlib
        return {"name": name, "cid": av.raw_cid_v1(body), "sha256": hashlib.sha256(body).hexdigest(),
                "bytes": len(body)}

    def test_malformed_manifests_refused(self):
        good = self._entry("a.json", b"1")
        files = {"a.json": b"1", "b.json": b"2"}
        cases = {
            "entries is an object": {"schema": av.MANIFEST_SCHEMA, "entries": {}},
            "entries is empty": {"schema": av.MANIFEST_SCHEMA, "entries": []},
            "entries missing": {"schema": av.MANIFEST_SCHEMA},
            "duplicate names": {"schema": av.MANIFEST_SCHEMA, "entries": [good, dict(good)]},
            "bytes is a string": {"schema": av.MANIFEST_SCHEMA, "entries": [dict(good, bytes="1")]},
            "bytes is a bool": {"schema": av.MANIFEST_SCHEMA, "entries": [dict(good, bytes=True)]},
            "missing cid": {"schema": av.MANIFEST_SCHEMA, "entries": [{k: v for k, v in good.items() if k != "cid"}]},
            "extra field": {"schema": av.MANIFEST_SCHEMA, "entries": [dict(good, url="http://x")]},
            "sha256 disagrees with cid": {"schema": av.MANIFEST_SCHEMA,
                                          "entries": [dict(good, sha256=self._entry("a.json", b"2")["sha256"])]},
            "entry not an object": {"schema": av.MANIFEST_SCHEMA, "entries": ["a.json"]},
            "extra top-level key": {"schema": av.MANIFEST_SCHEMA, "entries": [good], "note": 1},
        }
        for label, manifest in cases.items():
            with self.subTest(label):
                self.assertEqual(self._check(manifest, files), 1, label)
        self.assertEqual(self._check({"schema": av.MANIFEST_SCHEMA, "entries": [good]}, files), 0)

    def test_oversize_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "big")
            with open(path, "wb") as handle:
                handle.write(b"\0" * (av.MAX_BLOCK + 1))
            with self.assertRaises(ValueError):
                av.read_object(path)

    def test_refuses_uppercase_or_padded_cid(self):
        with self.assertRaises(ValueError):
            av.digest_from_cid("b" + EMPTY_CID[1:].upper())
        with self.assertRaises(ValueError):
            av.digest_from_cid(EMPTY_CID + "=")

    def test_read_object_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "real")
            link = os.path.join(d, "link")
            with open(target, "wb") as handle:
                handle.write(b"ok")
            os.symlink(target, link)
            with self.assertRaises(OSError):
                av.read_object(link)


if __name__ == "__main__":
    unittest.main()
