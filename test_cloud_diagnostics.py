import subprocess
import unittest
from unittest.mock import patch
from cloud_output import rclone, classify_rclone_error, check

class SafeDiagnostics(unittest.TestCase):
    def test_categories(self):
        for message, rc, expected in [
            ("InvalidAccessKeyId", 1, "AUTH_FAILED"),
            ("SignatureDoesNotMatch", 1, "AUTH_FAILED"),
            ("status code: 401", 1, "AUTH_FAILED"),
            ("Can't find AuthVersion in AuthUrl", 1, "AUTH_FAILED"),
            ("AccessDenied", 1, "ACCESS_DENIED"),
            ("status code: 403", 1, "ACCESS_DENIED"),
            ("NoSuchBucket", 1, "CONTAINER_NOT_FOUND"),
            ("container not found", 1, "CONTAINER_NOT_FOUND"),
            ("dial tcp: no such host", 1, "ENDPOINT_ERROR"),
            ("QuotaExceeded", 1, "QUOTA_EXCEEDED"),
            ("status code: 507", 1, "QUOTA_EXCEEDED"),
            ("unknown flag", 1, "CONFIG_ERROR"),
            ("unrecognized error", 3, "DIRECTORY_NOT_FOUND"),
            ("unrecognized error", 4, "FILE_NOT_FOUND"),
            ("unrecognized error", 5, "TEMPORARY_ERROR"),
            ("unrecognized error", 8, "TRANSFER_LIMIT"),
            ("unrecognized error", 1, "UNKNOWN_ERROR"),
        ]:
            with self.subTest(expected=expected):
                self.assertEqual(classify_rclone_error(message, rc), expected)

    @patch("cloud_output.subprocess.run")
    def test_secret_never_in_error(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, "SECRET_STDOUT", "AccessDenied SECRET_STDERR https://user:password@example.invalid")
        with self.assertRaises(RuntimeError) as ctx:
            rclone("copyto", "SECRET_PATH", "SECRET_DEST")
        self.assertEqual(str(ctx.exception), "rclone operation failed: copyto [ACCESS_DENIED; exit=1]")

    @patch("cloud_output.subprocess.run")
    def test_timeout_no_secret(self, run):
        run.side_effect = subprocess.TimeoutExpired(["SECRET_ARG"], 1, stderr=b"SECRET_STDERR")
        with self.assertRaisesRegex(RuntimeError, r"^rclone operation failed: copyto \[TIMEOUT\]$") as ctx:
            rclone("copyto", "SECRET_PATH")
        self.assertTrue(ctx.exception.__suppress_context__)

    @patch("cloud_output.subprocess.run")
    def test_local_exec_failure(self, run):
        run.side_effect = OSError("SECRET_PATH")
        with self.assertRaisesRegex(RuntimeError, r"^rclone operation failed: copyto \[LOCAL_EXEC_ERROR\]$"):
            rclone("copyto")

    @patch("cloud_output.subprocess.run")
    def test_success_unchanged(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "expected", "")
        self.assertEqual(rclone("cat", "private"), "expected")

    @patch("cloud_output.rclone")
    def test_failed_write_never_verified(self, run):
        run.side_effect = ["blomp:\n", RuntimeError("rclone operation failed: copyto [ACCESS_DENIED; exit=1]")]
        with self.assertRaisesRegex(RuntimeError, "ACCESS_DENIED"):
            check("blomp", "bucket/test")
        self.assertEqual([call.args[0] for call in run.call_args_list], ["listremotes", "copyto"])

if __name__ == "__main__":
    unittest.main()
