"""Output-only cloud routing. Credentials live exclusively in the runner rclone config."""
import json
import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path

REMOTES = {"mega": "mega", "koofr": "koofr", "blomp": "blomp", "webdav": "webdav"}

def target(provider, path):
    if provider == "drive":
        return ""
    if provider not in REMOTES:
        raise ValueError("Unsupported output provider")
    if not isinstance(path, str) or len(path) > 240 or not re.fullmatch(r"[A-Za-z0-9 _./@+-]+" if provider == "blomp" else r"[A-Za-z0-9 _./-]+", path):
        raise ValueError("Output path must contain only letters, digits, spaces, underscores, dots, dashes and slashes")
    if any(p in ("", ".", "..") or p.strip() != p for p in path.split("/")):
        raise ValueError("Invalid output path segment")
    return REMOTES[provider] + ":" + path

def classify_rclone_error(stderr, returncode):
    """Return fixed labels only; never interpolate remote text into an exception."""
    message = (stderr or "").lower()
    rules = (
        ("AUTH_FAILED", r"\b(invalidaccesskeyid|signaturedoesnotmatch|expiredtoken|invalidtoken|unauthorized|authentication failed|can't find authversion)\b|(?:status(?: code)?[:= ]+|http[/0-9. ]+|response code[:= ]+)401\b"),
        ("QUOTA_EXCEEDED", r"\b(quotaexceeded|storagequotaexceeded|insufficientstorage|quota exceeded|storage limit exceeded|insufficient storage)\b|(?:status(?: code)?[:= ]+|http[/0-9. ]+|response code[:= ]+)507\b"),
        ("CONTAINER_NOT_FOUND", r"\b(nosuchbucket|container not found|bucket not found)\b"),
        ("ACCESS_DENIED", r"\b(accessdenied|access denied|forbidden|permission denied)\b|(?:status(?: code)?[:= ]+|http[/0-9. ]+|response code[:= ]+)403\b"),
        ("ENDPOINT_ERROR", r"\b(no such host|connection refused|connection reset|i/o timeout|tls handshake timeout|certificate verify failed|network is unreachable|dial tcp|x509:)\b"),
        ("CONFIG_ERROR", r"\b(didn't find section in config file|failed to read config file|unknown backend|unknown flag)\b"),
    )
    for category, pattern in rules:
        if re.search(pattern, message):
            return category
    return {2: "CONFIG_OR_USAGE_ERROR", 3: "DIRECTORY_NOT_FOUND", 4: "FILE_NOT_FOUND", 5: "TEMPORARY_ERROR", 8: "TRANSFER_LIMIT", 10: "TIME_LIMIT"}.get(returncode, "UNKNOWN_ERROR")

def rclone(*args, timeout=120):
    # Never publish raw stdout/stderr, arguments, paths or remote credentials on failure.
    operation = args[0] if args and args[0] in {"listremotes", "copyto", "cat", "deletefile", "about"} else "other"
    try:
        result = subprocess.run(["rclone", *args], capture_output=True, text=True, timeout=timeout, errors="replace")
    except subprocess.TimeoutExpired:
        raise RuntimeError("rclone operation failed: " + operation + " [TIMEOUT]") from None
    except OSError:
        raise RuntimeError("rclone operation failed: " + operation + " [LOCAL_EXEC_ERROR]") from None
    if result.returncode:
        category = classify_rclone_error(result.stderr, result.returncode)
        raise RuntimeError(f"rclone operation failed: {operation} [{category}; exit={result.returncode}]")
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
