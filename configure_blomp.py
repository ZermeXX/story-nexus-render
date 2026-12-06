"""Attach a separate Swift-only secret to the runner's temporary rclone config."""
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
    if cfg.sections() != ["blomp"] or cfg.defaults() or cfg["blomp"].get("type") != "swift":
        raise ValueError("BLOMP_RCLONE_CONFIG must contain only [blomp] of type swift")
    auth = cfg["blomp"].get("auth", "").rstrip("/")
    if auth not in ("https://authenticate.blomp.com", "https://authenticate.blomp.com/v2.0", "https://authenticate.ain.net", "https://authenticate.ain.net/v2.0"):
        raise ValueError("Use a verified HTTPS Blomp Swift authentication endpoint")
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
