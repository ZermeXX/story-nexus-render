"""Opt-in, silent HyperFrames scene asset generator for Nexus Montage."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys
from fractions import Fraction

from PIL import Image

ROOT = Path(__file__).resolve().parent
if not __package__:
    sys.path.insert(0, str(ROOT.parent))
from hyperframes.motion import read_motion, load_layer, motion_composition, MAX_BYTES
from hyperframes.evidence import read_evidence, prepare_evidence
from hyperframes.geo_map import read_map, prepare_map
from hyperframes.infographic import read_infographic, prepare_infographic
SIZES = {"720p": (1280, 720), "1080p": (1920, 1080), "4k": (3840, 2160)}
VERSION = "0.10.75"


def highlight(value, frames):
    try:
        x, y, w, h, start, end = map(float, value.split(","))
    except ValueError as exc:
        raise ValueError("Highlight must be x,y,w,h,start_frame,end_frame") from exc
    if (not all(map(math.isfinite, (x, y, w, h, start, end)))
            or min(x, y) < 0 or min(w, h) <= 0 or x+w > 1 or y+h > 1
            or not start.is_integer() or not end.is_integer()
            or not 0 <= start < end <= frames):
        raise ValueError("Highlight outside source image or frame interval")
    return x, y, w, h, int(start), int(end)


def composition(width, height, iw, ih, frames, fps, regions):
    scale = min(width / iw, height / ih)
    fitted_w, fitted_h = iw * scale, ih * scale
    left, top = (width - fitted_w)/2, (height - fitted_h)/2
    boxes, steps = [], []
    for i, (x, y, w, h, start, end) in enumerate(regions):
        boxes.append(f'<div id="mark{i}" class="mark" style="left:{left+x*fitted_w:.5f}px;top:{top+y*fitted_h:.5f}px;width:{w*fitted_w:.5f}px;height:{h*fitted_h:.5f}px"></div>')
        steps.append(f'tl.set("#mark{i}",{{opacity:1}},{start/fps:.12f});tl.set("#mark{i}",{{opacity:0}},{end/fps:.12f});')
    # Fixed trusted HTML; source image is a local raster, never code.
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<style>*{{box-sizing:border-box}}html,body{{margin:0;background:#15120d;overflow:hidden}}#root{{position:relative;width:{width}px;height:{height}px;overflow:hidden}}#scan{{position:absolute;left:{left:.5f}px;top:{top:.5f}px;width:{fitted_w:.5f}px;height:{fitted_h:.5f}px;object-fit:contain}}.mark{{position:absolute;border:{max(3, width//640)}px solid #d6ad58;border-radius:4px;opacity:0;box-shadow:0 0 15px #15120d}}</style></head>
<body><div id="root" data-composition-id="main" data-start="0" data-duration="{frames/fps:.12f}" data-width="{width}" data-height="{height}" data-fps="{fps}">
<img id="scan" src="source.png" alt="Source image">{"".join(boxes)}
</div><script src="gsap.min.js"></script><script>
window.__timelines=window.__timelines||{{}};
const tl=gsap.timeline({{paused:true}});
tl.to({{}},{{duration:{frames/fps:.12f}}},0);
{"".join(steps)}
window.__timelines.main=tl;
</script></body></html>"""


def run(args, **kwargs):
    return subprocess.run([str(a) for a in args], check=True, timeout=kwargs.pop("timeout", 300), **kwargs)


def probe_clip(path, width, height, frames, fps):
    data = json.loads(run(["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-of", "json", path],
                          capture_output=True, text=True).stdout)
    streams = data["streams"]
    if len(streams) != 1 or streams[0]["codec_type"] != "video":
        raise ValueError("Expected exactly one video stream and no audio")
    v = streams[0]
    if ((v["width"], v["height"]) != (width, height) or v["codec_name"] != "h264"
            or v["pix_fmt"] != "yuv420p" or int(v["nb_read_frames"]) != frames
            or Fraction(v["avg_frame_rate"]) != fps or Fraction(v["r_frame_rate"]) != fps
            or abs(float(v["duration"]) - frames/fps) > 0.5/fps):
        raise ValueError("Output does not meet Nexus frame/resolution/codec contract")
    run(["ffmpeg", "-v", "error", "-xerror", "-i", path, "-f", "null", "-"])
    return {"width": width, "height": height, "frames": frames, "fps": fps,
            "duration_sec": frames/fps, "codec": "h264", "audio": False}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", type=Path, help="Approved local PNG/JPEG image")
    p.add_argument("output", type=Path, help="New MP4 asset (must not exist)")
    p.add_argument("--frames", type=int, required=True)
    p.add_argument("--fps", type=int, choices=(24, 30, 60), default=30)
    p.add_argument("--resolution", choices=SIZES, default="4k")
    p.add_argument("--highlight", action="append", default=[], metavar="X,Y,W,H,START,END",
                   help="Normalized source rectangle; start inclusive/end exclusive in frames")
    p.add_argument("--motion-manifest", type=Path, help="Validated data-only Nexus Motion recipe")
    p.add_argument("--motion-layer", type=Path, action="append", default=[], help="Extra approved layer in order")
    p.add_argument("--evidence-manifest", type=Path, help="Validated archival Evidence recipe")
    p.add_argument("--map-manifest", type=Path, help="Validated historical Map recipe")
    p.add_argument("--infographic-manifest", type=Path, help="Validated historical Infographic recipe")
    a = p.parse_args()
    if not 1 <= a.frames <= a.fps*60:
        p.error("Only individual clips up to 60 seconds are supported")
    if len(a.highlight) > 32:
        p.error("At most 32 highlights")
    if a.output.suffix.lower() != ".mp4" or a.output.exists() or not a.output.parent.is_dir():
        p.error("Output must be a new MP4 in an existing directory")
    if a.source.stat().st_size > 80*1024*1024:
        p.error("Source exceeds 80 MiB")
    regions = [highlight(v, a.frames) for v in a.highlight]
    graphic=None
    if a.infographic_manifest is not None:
        if regions or a.motion_manifest is not None or a.motion_layer or a.evidence_manifest is not None or a.map_manifest is not None or a.infographic_manifest.stat().st_size>64*1024:
            p.error("Infographic is a separate bounded recipe")
        graphic=read_infographic(json.loads(a.infographic_manifest.read_text(encoding="utf-8")),a.frames)
    geo=None
    if a.map_manifest is not None:
        if regions or a.motion_manifest is not None or a.motion_layer or a.evidence_manifest is not None or a.map_manifest.stat().st_size>64*1024:
            p.error("Map is a separate bounded recipe")
        geo=read_map(json.loads(a.map_manifest.read_text(encoding="utf-8")),a.frames)
    evidence=None
    if a.evidence_manifest is not None:
        if regions or a.motion_manifest is not None or a.motion_layer or a.evidence_manifest.stat().st_size>64*1024:
            p.error("Evidence is a separate bounded recipe")
        evidence=read_evidence(json.loads(a.evidence_manifest.read_text(encoding="utf-8")),a.frames)
    motion = None
    if a.motion_manifest is not None:
        if regions or a.motion_manifest.stat().st_size>64*1024:
            p.error("Motion and highlights are separate bounded recipes")
        motion=read_motion(json.loads(a.motion_manifest.read_text(encoding="utf-8")),a.frames)
        if len(a.motion_layer)!=len(motion["layers"])-1 or sum(p.stat().st_size for p in [a.source,*a.motion_layer])>MAX_BYTES:
            p.error("Invalid Motion input count or byte budget")
    elif a.motion_layer:
        p.error("Motion layers require a recipe")
    bin_path = ROOT/"node_modules"/".bin"/"hyperframes"
    gsap = ROOT/"node_modules"/"gsap"/"dist"/"gsap.min.js"
    if not bin_path.is_file() or not gsap.is_file():
        p.error("Run npm ci --prefix hyperframes first")
    if json.loads((ROOT/"node_modules/hyperframes/package.json").read_text())["version"] != VERSION:
        p.error("Unpinned HyperFrames version; run npm ci")
    width, height = SIZES[a.resolution]
    env = {k:v for k,v in os.environ.items() if k in {
        "PATH","HOME","TMPDIR","TEMP","TMP","LANG","LC_ALL","XDG_CACHE_HOME",
        "PRODUCER_HEADLESS_SHELL_PATH","HYPERFRAMES_BROWSER_PATH"}}
    env.update(HYPERFRAMES_NO_TELEMETRY="1", DO_NOT_TRACK="1")
    with tempfile.TemporaryDirectory(prefix=".nexus-hf-", dir=a.output.parent) as td:
        work = Path(td).resolve()
        if graphic is not None:
            (work/"index.html").write_text(prepare_infographic(a.source,work,width,height,a.frames,a.fps,graphic),encoding="utf-8")
        elif geo is not None:
            (work/"index.html").write_text(prepare_map(a.source,work,width,height,a.frames,a.fps,geo),encoding="utf-8")
        elif evidence is not None:
            (work/"index.html").write_text(prepare_evidence(a.source,work,width,height,a.frames,a.fps,evidence),encoding="utf-8")
        elif motion is not None:
            for i,(path,layer) in enumerate(zip([a.source,*a.motion_layer],motion["layers"])):
                image=load_layer(path,layer,i)
                image.save(work/f"layer{i}.png",format="PNG",icc_profile=image.info.get("icc_profile"))
                image.close()
            (work/"index.html").write_text(motion_composition(width,height,a.frames,a.fps,motion),encoding="utf-8")
        else:
            with Image.open(a.source) as image:
                if image.format not in ("PNG", "JPEG") or getattr(image,"n_frames",1) != 1 or image.width*image.height > 40_000_000:
                    p.error("Only single-frame local PNG/JPEG images up to 40 MP")
                if image.getexif().get(274, 1) != 1:
                    p.error("Normalize EXIF orientation before use")
                iw, ih = image.size
                # Lossless pixel transfer after source decode; no generative modification.
                image.convert("RGB").save(work/"source.png", format="PNG", icc_profile=image.info.get("icc_profile"))
            (work/"index.html").write_text(composition(width,height,iw,ih,a.frames,a.fps,regions), encoding="utf-8")
        shutil.copyfile(gsap, work/"gsap.min.js")
        raw = work/"raw.mp4"
        ready = work/"verified.mp4"
        run([bin_path,"render",work,"-o",raw,"--fps",a.fps,"--workers","1","--low-memory-mode",
             "--no-browser-gpu","--no-best-effort","--strict","--refuse-outside-files",
             "--quality","high","--format","mp4"], env=env, timeout=600)
        run(["ffmpeg","-v","error","-xerror","-i",raw,"-map","0:v:0","-c","copy","-movflags","+faststart",ready])
        report = probe_clip(ready,width,height,a.frames,a.fps)
        with ready.open("rb") as f:
            report["sha256"] = hashlib.file_digest(f, "sha256").hexdigest()
        report["hyperframes_version"] = VERSION
        # Atomic publish without overwriting an accepted asset.
        os.link(ready,a.output)
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
