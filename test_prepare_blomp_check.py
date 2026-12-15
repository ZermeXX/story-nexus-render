import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from prepare_blomp_check import prepare_private_config, main

VALID = "[blomp]\ntype = swift\nauth = https://authenticate.blomp.com/v2.0\nuser = SYNTHETIC_USER\nkey = SYNTHETIC_PASSWORD\n"

class PrepareBlompCheckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / "config" / "rclone.conf"

    def test_missing_fragment(self):
        self.assertEqual(prepare_private_config(self.config, " ", "bucket/test"), "BLOMP_RCLONE_CONFIG_MISSING_OR_EMPTY")
        self.assertFalse(self.config.exists())

    def test_missing_path(self):
        self.assertEqual(prepare_private_config(self.config, VALID, ""), "BLOMP_CHECK_PATH_MISSING_OR_EMPTY")
        self.assertFalse(self.config.exists())

    def test_invalid_path(self):
        for path in ("bucket/../private", "bucket//test", "bucket:secret"):
            with self.subTest(path=path):
                self.assertEqual(prepare_private_config(self.config, VALID, path), "BLOMP_CHECK_PATH_INVALID")
        self.assertFalse(self.config.exists())

    def test_invalid_config(self):
        for fragment in ("SYNTHETIC_SECRET", "[other]\ntype = swift\n", "[blomp]\ntype = swift\nauth = https://example.invalid\n"):
            with self.subTest():
                self.assertEqual(prepare_private_config(self.config, fragment, "bucket/test"), "BLOMP_RCLONE_CONFIG_INVALID")
        self.assertFalse(self.config.exists())

    def test_existing_config_preserved(self):
        self.config.parent.mkdir()
        self.config.write_bytes(b"ORIGINAL_SYNTHETIC_BYTES")
        self.assertEqual(prepare_private_config(self.config, VALID, "bucket/test"), "BLOMP_LOCAL_CONFIG_EXISTS")
        self.assertEqual(self.config.read_bytes(), b"ORIGINAL_SYNTHETIC_BYTES")

    def test_dangling_symlink_rejected(self):
        self.config.parent.mkdir()
        self.config.symlink_to(Path(self.temp.name) / "absent")
        self.assertEqual(prepare_private_config(self.config, VALID, "bucket/test"), "BLOMP_LOCAL_CONFIG_EXISTS")
        self.assertTrue(self.config.is_symlink())

    @patch("prepare_blomp_check.append_blomp", side_effect=OSError("SYNTHETIC_PRIVATE_PATH"))
    def test_io_error(self, append):
        self.assertEqual(prepare_private_config(self.config, VALID, "bucket/test"), "BLOMP_LOCAL_CONFIG_IO_ERROR")

    @patch("prepare_blomp_check.append_blomp", side_effect=RuntimeError("SYNTHETIC_SECRET"))
    def test_unexpected_error(self, append):
        self.assertEqual(prepare_private_config(self.config, VALID, "bucket/test"), "BLOMP_PREPARE_UNEXPECTED_ERROR")

    def test_valid_config(self):
        self.assertEqual(prepare_private_config(self.config, VALID, "bucket/test"), "BLOMP_PRIVATE_CONFIG_READY")
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertIn(VALID.strip(), self.config.read_text())

    def test_main_fixed_output_and_exit(self):
        with patch("prepare_blomp_check.Path.home", return_value=Path(self.temp.name)), patch.dict(os.environ, {"BLOMP_FRAGMENT":"SYNTHETIC_SECRET", "BLOMP_CHECK_PATH":"bucket/test"}, clear=True):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = main()
            self.assertEqual(result, 1)
            self.assertEqual(output.getvalue(), "BLOMP_RCLONE_CONFIG_INVALID\n")

if __name__ == "__main__":
    unittest.main()
