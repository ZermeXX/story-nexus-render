import io
import json
import stat
import unittest
import zipfile
from blomp_correlation_fixture import *

class CorrelationTests(unittest.TestCase):
    def setUp(self):
        self.args = dict(request_id="12345678-1234-4234-8234-123456789abc",
                         mode="read_only", head_sha="a"*40, approved_sha="a"*40, run_id=42)
        self.expected = identity(**self.args)
        self.data = fixture(**self.args)

    def test_read_roundtrip(self):
        self.assertEqual(unpack(pack(self.data), self.expected), self.data)
        self.assertFalse(self.data["report"]["write_verified"])
        self.assertTrue(artifact_name(self.data).startswith("synthetic-"))

    def test_write_roundtrip(self):
        args = dict(self.args, mode="write_probe")
        data = fixture(**args)
        self.assertEqual(unpack(pack(data), identity(**args)), data)
        self.assertIsNone(data["report"]["free_bytes"])

    def test_identity_rejected(self):
        for bad in [dict(request_id="private"), dict(mode="other"), dict(head_sha="b"*40),
                    dict(run_id=0), dict(run_id=True), dict(attempt=2), dict(attempt=True)]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                identity(**dict(self.args, **bad))

    def test_envelope_mismatch(self):
        for key, val in [("version", True), ("synthetic", False), ("run_id", 43),
                         ("run_attempt", 2), ("workflow_id", 1), ("head_sha", "b"*40),
                         ("repository", "other/repo"), ("branch", "main"),
                         ("workflow_path", "other.yml"), ("request_id", "other"),
                         ("mode", "write_probe"), ("secret", "FAKE_SECRET")]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                decode(encode(dict(self.data, **{key:val})), self.expected)

    def test_report_leak_and_false_write(self):
        for bad in [dict(write_verified=True), dict(object_read_verified=0),
                    dict(secret="FAKE_SECRET"), dict(capacity="sufficient")]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate(dict(self.data, report=dict(self.data["report"], **bad)), self.expected)

    def test_capacity(self):
        args = dict(self.args, mode="write_probe")
        data = fixture(**args)
        for free, cap in [(True,"sufficient"), (-1,"sufficient"), (1.5,"sufficient"),
                          (None,"sufficient"), (100,"unknown"), (2**53,"sufficient")]:
            with self.subTest(free=free), self.assertRaises(ValueError):
                validate(dict(data, report=dict(data["report"], free_bytes=free, capacity=cap)), identity(**args))
        data["report"].update(free_bytes=100, capacity="sufficient")
        self.assertEqual(validate(data, identity(**args)), data)

    def test_json_bounds_duplicates_and_invalid(self):
        for raw in [b"x"*4097,b'{"version":1,"version":1}',b'{"x":NaN}',b'\xff',b'[]']:
            with self.subTest(raw=raw[:40]), self.assertRaises(ValueError):
                decode(raw,self.expected)

    def archive(self, entries):
        stream=io.BytesIO()
        with zipfile.ZipFile(stream,"w",compression=zipfile.ZIP_DEFLATED) as z:
            for name, content in entries:
                z.writestr(name,content)
        return stream.getvalue()

    def test_zip_member_validation(self):
        raw=encode(self.data)
        link=zipfile.ZipInfo(MEMBER)
        link.create_system=3
        link.external_attr=(stat.S_IFLNK | 0o777)<<16
        for entries in [[("../"+MEMBER,raw)], [("/"+MEMBER,raw)],
                        [(MEMBER,raw),("extra",b"x")], [(link,raw)], [(MEMBER,b"x"*4097)]]:
            with self.subTest(entries=len(entries)), self.assertRaises(ValueError):
                unpack(self.archive(entries),self.expected)

    def test_zip_invalid_and_oversize(self):
        for raw in [b"not zip", b"x"*8193]:
            with self.assertRaises(ValueError):
                unpack(raw,self.expected)

if __name__ == "__main__":
    unittest.main()
