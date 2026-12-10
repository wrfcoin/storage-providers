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

    def test_oversize_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "big")
            with open(path, "wb") as handle:
                handle.write(b"\0" * (av.MAX_BLOCK + 1))
            with self.assertRaises(ValueError):
                av.read_object(path)


if __name__ == "__main__":
    unittest.main()
