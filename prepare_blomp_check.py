"""Offline preparation for the experimental Blomp connectivity check."""
import os
from pathlib import Path
from configure_blomp import append_blomp
from cloud_output import target

def prepare_private_config(config, fragment, path):
    """Only fixed status codes leave this function; no raw input or error text."""
    if not fragment.strip():
        return "BLOMP_RCLONE_CONFIG_MISSING_OR_EMPTY"
    if not path.strip():
        return "BLOMP_CHECK_PATH_MISSING_OR_EMPTY"
    try:
        target("blomp", path)
    except ValueError:
        return "BLOMP_CHECK_PATH_INVALID"
    except Exception:
        return "BLOMP_PREPARE_UNEXPECTED_ERROR"
    try:
        if os.path.lexists(config):
            return "BLOMP_LOCAL_CONFIG_EXISTS"
        if not append_blomp(config, fragment):
            return "BLOMP_RCLONE_CONFIG_INVALID"
    except ValueError:
        return "BLOMP_RCLONE_CONFIG_INVALID"
    except OSError:
        return "BLOMP_LOCAL_CONFIG_IO_ERROR"
    except Exception:
        return "BLOMP_PREPARE_UNEXPECTED_ERROR"
    return "BLOMP_PRIVATE_CONFIG_READY"

def main():
    try:
        status = prepare_private_config(
            Path.home() / ".config/rclone/rclone.conf",
            os.environ.get("BLOMP_FRAGMENT", ""),
            os.environ.get("BLOMP_CHECK_PATH", ""),
        )
    except Exception:
        status = "BLOMP_PREPARE_UNEXPECTED_ERROR"
    print(status)
    return 0 if status == "BLOMP_PRIVATE_CONFIG_READY" else 1

if __name__ == "__main__":
    raise SystemExit(main())
