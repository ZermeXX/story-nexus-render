"""Read-only Blomp diagnostics. No object downloads, writes, or deletes."""
import configparser
import json
import os
import subprocess
from pathlib import Path
from cloud_output import target, classify_rclone_error

def list_status(dest):
    # Fixed command, bounded time/retries; listing contents are never printed or retained.
    try:
        result = subprocess.run(
            ["rclone", "lsjson", dest, "--max-depth", "1", "--retries", "1",
             "--low-level-retries", "1", "--contimeout", "10s", "--timeout", "20s"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, errors="replace", timeout=35,
        )
    except subprocess.TimeoutExpired:
        return "TIMEOUT"
    except OSError:
        return "LOCAL_EXEC_ERROR"
    if result.returncode == 0:
        return "LIST_OK"
    return classify_rclone_error(result.stderr, result.returncode)

def diagnose(config, path):
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string(Path(config).read_text(encoding="utf-8"))
    kind = cfg.get("blomp", "type")
    if kind not in ("swift", "s3"):
        raise ValueError()
    dest = target("blomp", path)
    container = target("blomp", path.split("/")[0])
    root_status = list_status(container)
    if dest == container:
        prefix_status = root_status
    else:
        # A prefix-scoped credential may deny root listing but permit a prefix.
        prefix_status = list_status(dest)
    return {
        "mode": "read_only",
        "backend": kind,
        "container_listing": root_status,
        "prefix_listing": prefix_status,
        "write_verified": False,
        "object_read_verified": False,
        "capacity": "unknown",
    }

def main():
    try:
        report = diagnose(Path.home() / ".config/rclone/rclone.conf",
                          os.environ.get("BLOMP_CHECK_PATH", ""))
    except Exception:
        print("BLOMP_READ_ONLY_INVALID_OR_UNEXPECTED")
        return 2
    print(json.dumps(report))
    return 0 if report["prefix_listing"] == "LIST_OK" else 1

if __name__ == "__main__":
    raise SystemExit(main())
