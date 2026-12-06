"""Manual, bounded Blomp S3 media round-trip. Does not read or write Drive."""
import configparser
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from cloud_output import target, rclone
from configure_blomp import append_blomp

def command(*args, timeout=60):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=timeout).stdout

def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def verify_video(path):
    data = json.loads(command("ffprobe", "-v", "error", "-show_entries",
        "format=duration,size:stream=codec_type,codec_name,width,height", "-of", "json", str(path)))
    video = [s for s in data["streams"] if s["codec_type"] == "video"]
    audio = [s for s in data["streams"] if s["codec_type"] == "audio"]
    duration = float(data["format"]["duration"])
    if len(video) != 1 or len(audio) != 1 or video[0]["codec_name"] != "h264" or audio[0]["codec_name"] != "aac" or (video[0]["width"], video[0]["height"]) != (1280, 720) or not 4.9 <= duration <= 5.1:
        raise RuntimeError("Unexpected video format")
    command("ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-")
    return {"duration_sec": duration, "bytes": path.stat().st_size, "video": "h264", "audio": "aac", "resolution": "1280x720"}

def main():
    dest = target("blomp", os.environ["OUTPUT_PATH"])
    run_id = os.environ["GITHUB_RUN_ID"]
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    if not re.fullmatch(r"[0-9]+", run_id) or not re.fullmatch(r"[0-9]+", attempt):
        raise ValueError("Invalid run identifier")
    name = f"nexus-blomp-test-{run_id}-{attempt}.mp4"
    fragment = os.environ.pop("BLOMP_FRAGMENT", "")
    cfg = configparser.ConfigParser(interpolation=None)
    try:
        cfg.read_string(fragment)
    except configparser.Error:
        raise ValueError("Invalid Blomp configuration") from None
    if cfg.sections() != ["blomp"] or cfg["blomp"].get("type") != "s3":
        raise ValueError("This smoke test requires the isolated Blomp S3 secret")
    out = Path("blomp-smoke-result")
    out.mkdir(exist_ok=False)
    downloaded = out / name
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "rclone.conf"
        append_blomp(config, fragment)
        del fragment, cfg
        os.environ["RCLONE_CONFIG"] = str(config)
        source = Path(tmp) / "source.mp4"
        command("ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "5", "-c:v", "libx264", "-threads", "2", "-preset", "fast",
            "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart", str(source))
        verify_video(source)
        if source.stat().st_size > 5_000_000:
            raise RuntimeError("Smoke video exceeds size limit")
        remote = dest.rstrip("/") + "/" + name
        # Unique run+attempt name, and immutable prevents accidental overwrite.
        rclone("copyto", str(source), remote, "--immutable", "--retries", "1", timeout=90)
        rclone("copyto", remote, str(downloaded), "--retries", "1", timeout=90)
        original_hash, downloaded_hash = digest(source), digest(downloaded)
        if original_hash != downloaded_hash:
            raise RuntimeError("Downloaded SHA-256 differs")
        report = {"provider":"blomp", "protocol":"s3", "file":name,
                  "upload":"verified", "download":"verified", "sha256":downloaded_hash,
                  "sha256_match":True, "full_decode":True, **verify_video(downloaded)}
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
        f.write("### Blomp S3 MP4 round-trip\n\n```json\n" + json.dumps(report, indent=2) + "\n```\n")
    # Retain the unique remote file so the operator can play/download it in Blomp.

if __name__ == "__main__":
    main()
