import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from blomp_read_only import diagnose, list_status, main

class ReadOnlyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / "rclone.conf"
        self.config.write_text("[blomp]\ntype = s3\naccess_key_id = SYNTHETIC_KEY\n")

    @patch("blomp_read_only.subprocess.run")
    def test_only_listing_no_output(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, None, "SYNTHETIC_SECRET")
        report = diagnose(self.config, "private-bucket/private-prefix")
        self.assertEqual(report["container_listing"], "LIST_OK")
        self.assertEqual(report["prefix_listing"], "LIST_OK")
        self.assertFalse(report["write_verified"])
        self.assertFalse(report["object_read_verified"])
        self.assertEqual(report["capacity"], "unknown")
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.args[0][:2], ["rclone", "lsjson"])
            self.assertEqual(call.kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(call.kwargs["timeout"], 35)
        self.assertNotIn("private", json.dumps(report))
        self.assertNotIn("SYNTHETIC", json.dumps(report))

    @patch("blomp_read_only.list_status", side_effect=["ACCESS_DENIED", "LIST_OK"])
    def test_prefix_only_access(self, listing):
        report = diagnose(self.config, "bucket/prefix")
        self.assertEqual(report["container_listing"], "ACCESS_DENIED")
        self.assertEqual(report["prefix_listing"], "LIST_OK")
        self.assertFalse(report["write_verified"])

    @patch("blomp_read_only.list_status", side_effect=["LIST_OK", "ACCESS_DENIED"])
    def test_prefix_denied(self, listing):
        report = diagnose(self.config, "bucket/prefix")
        self.assertEqual(report["prefix_listing"], "ACCESS_DENIED")

    @patch("blomp_read_only.list_status", return_value="AUTH_FAILED")
    def test_swift_root_only(self, listing):
        self.config.write_text("[blomp]\ntype = swift\n")
        report = diagnose(self.config, "private@example.invalid")
        self.assertEqual(report["backend"], "swift")
        self.assertEqual(report["container_listing"], "AUTH_FAILED")
        self.assertEqual(report["prefix_listing"], "AUTH_FAILED")
        self.assertEqual(listing.call_count, 1)

    @patch("blomp_read_only.subprocess.run")
    def test_classified_error_no_raw_text(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, None, "AccessDenied SYNTHETIC_SECRET")
        self.assertEqual(list_status("blomp:private"), "ACCESS_DENIED")

    @patch("blomp_read_only.subprocess.run", side_effect=subprocess.TimeoutExpired(["SYNTHETIC_SECRET"], 35))
    def test_timeout(self, run):
        self.assertEqual(list_status("blomp:private"), "TIMEOUT")

    @patch("blomp_read_only.subprocess.run", side_effect=OSError("SYNTHETIC_SECRET"))
    def test_local_failure(self, run):
        self.assertEqual(list_status("blomp:private"), "LOCAL_EXEC_ERROR")

    @patch("blomp_read_only.list_status")
    def test_invalid_path_no_network(self, listing):
        with self.assertRaises(ValueError):
            diagnose(self.config, "bucket/../secret")
        listing.assert_not_called()

    @patch("blomp_read_only.diagnose", side_effect=ValueError("SYNTHETIC_SECRET"))
    def test_main_safe_failure(self, diagnose_mock):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(), 2)
        self.assertEqual(out.getvalue(), "BLOMP_READ_ONLY_INVALID_OR_UNEXPECTED\n")

    @patch("blomp_read_only.diagnose", return_value={"prefix_listing":"ACCESS_DENIED","write_verified":False})
    def test_main_denied(self, diagnose_mock):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(), 1)

if __name__ == "__main__":
    unittest.main()
