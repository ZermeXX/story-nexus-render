"""Attach a separate Blomp-only Swift or S3 secret to the runner's temporary rclone config."""
import configparser
import os
from pathlib import Path

def append_blomp(path, fragment):
    if not fragment.strip():
        return False
    cfg = configparser.ConfigParser(interpolation=None)
    try:
        cfg.read_string(fragment)
    except configparser.Error:
        raise ValueError("Invalid BLOMP_RCLONE_CONFIG") from None
    if cfg.sections() != ["blomp"] or cfg.defaults():
        raise ValueError("BLOMP_RCLONE_CONFIG must contain only [blomp]")
    remote = cfg["blomp"]
    kind = remote.get("type")
    if kind == "swift":
        auth = remote.get("auth", "").rstrip("/")
        if auth not in ("https://authenticate.blomp.com", "https://authenticate.blomp.com/v2.0", "https://authenticate.ain.net", "https://authenticate.ain.net/v2.0"):
            raise ValueError("Use a verified HTTPS Blomp Swift authentication endpoint")
    elif kind == "s3":
        expected = {
            "type": "s3", "provider": "Other", "env_auth": "false",
            "endpoint": "https://storage.blomp.com", "region": "us-east-1",
            "force_path_style": "true", "no_check_bucket": "true",
        }
        allowed = set(expected) | {"access_key_id", "secret_access_key"}
        if set(remote) != allowed or any(remote.get(k) != v for k, v in expected.items()):
            raise ValueError("Use the documented Blomp S3 configuration")
        if any(not remote.get(k, "").strip() or "\n" in remote[k] or "\r" in remote[k] or remote[k].startswith("YOUR_") for k in ("access_key_id", "secret_access_key")):
            raise ValueError("Set both Blomp S3 credentials")
    else:
        raise ValueError("Blomp remote must use swift or s3")
    base = Path(path)
    original = base.read_text(encoding="utf-8") if base.exists() else ""
    # Preserve all existing bytes; fail rather than silently replace an existing remote.
    import re
    if re.search(r"^\s*\[blomp\]\s*$", original, re.M | re.I):
        raise ValueError("Duplicate Blomp remote: use either RCLONE_CONFIG or BLOMP_RCLONE_CONFIG, not both")
    base.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(base, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a", encoding="utf-8") as f:
        f.write("\n" + fragment.strip() + "\n")
    base.chmod(0o600)
    return True

if __name__ == "__main__":
    append_blomp(Path.home() / ".config/rclone/rclone.conf", os.environ.get("BLOMP_FRAGMENT", ""))
