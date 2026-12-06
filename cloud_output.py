"""Output-only cloud routing. Credentials live exclusively in the runner rclone config."""
import json
import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path

REMOTES = {"mega": "mega", "koofr": "koofr", "r2": "r2", "webdav": "webdav"}

def target(provider, path):
    if provider == "drive":
        return ""
    if provider not in REMOTES:
        raise ValueError("Unsupported output provider")
    if not isinstance(path, str) or len(path) > 240 or not re.fullmatch(r"[A-Za-z0-9 _./-]+", path):
        raise ValueError("Output path must contain only letters, digits, spaces, underscores, dots, dashes and slashes")
    if any(p in ("", ".", "..") or p.strip() != p for p in path.split("/")):
        raise ValueError("Invalid output path segment")
    if provider == "r2" and not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", path.split("/")[0]):
        raise ValueError("R2 path must start with a valid bucket name")
    return REMOTES[provider] + ":" + path

def rclone(*args, timeout=120):
    # Do not print credentials or raw remote errors into public CI logs.
    result = subprocess.run(["rclone", *args], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError("rclone operation failed: " + args[0])
    return result.stdout

def check(provider, path, required=0):
    dest = target(provider, path)
    if not dest:
        raise ValueError("Use existing Google Drive preflight for Drive")
    if dest.split(":")[0] + ":" not in rclone("listremotes").splitlines():
        raise ValueError("Configure the named remote in RCLONE_CONFIG")
    probe = dest + "/.nexus-check-" + uuid.uuid4().hex
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / "probe"
        local.write_bytes(b"Story Nexus connection probe")
        uploaded = False
        try:
            rclone("copyto", str(local), probe)
            uploaded = True
            if rclone("cat", probe) != "Story Nexus connection probe":
                raise RuntimeError("Probe contents differ")
        finally:
            if uploaded:
                rclone("deletefile", probe)
    try:
        raw = json.loads(rclone("about", dest, "--json"))
        free = raw.get("free")
        if not isinstance(free, int) or isinstance(free, bool) or free < 0:
            free = None
    except (RuntimeError, ValueError, subprocess.TimeoutExpired):
        free = None
    report = {"provider": provider, "connection": "verified", "free_bytes": free,
              "required_bytes": required, "capacity": "unknown" if free is None else ("insufficient" if free < required else "sufficient")}
    print(json.dumps(report))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### Cloud output preflight\n\n`" + json.dumps(report) + "`\n")
    if free is not None and free < required:
        raise RuntimeError("Insufficient reported cloud space")
    return report

def prepare():
    provider = os.environ.get("OUTPUT_PROVIDER", "drive")
    path = os.environ.get("OUTPUT_PATH", "")
    dest = target(provider, path)
    if dest:
        check(provider, path, int(os.environ.get("OUTPUT_REQUIRED_BYTES") or "0"))
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as f:
        f.write("NEXUS_OUTPUT_DEST=" + dest + "\n")

if __name__ == "__main__":
    prepare()
