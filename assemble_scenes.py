#!/usr/bin/env python3
"""
assemble_scenes.py — повествовательный монтаж N сцен (documentary pipeline).
v7: потолок битрейта (maxrate/bufsize) + normalize ключей + stereo-аудио
    + валидация loudnorm + retry финала + probe-валидация кэша + бюджетный guard.
Вызов: python3 assemble_scenes.py manifest.json [--assets-dir assets] [--preflight]
"""
import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import wave
from fractions import Fraction
from pathlib import Path

NL = chr(10)
VERSION_BANNER = "[ASSEMBLE] v8: asset verification + recursive Drive index + preflight report"
AUDIO_NORM = "aformat=sample_rates=48000:channel_layouts=stereo"

SECRET_KEYS = {
    "bot_token", "chat_id", "service_account", "sa_json", "pat", "github_token",
    "access_token", "refresh_token", "client_secret", "api_key", "token",
    "telegram_bot_token", "telegram_chat_id"
}
SEG_CACHE_DIR = Path("seg_cache")
SEG_CACHE_REMOTE = "gdrive:_aether_segcache"
CACHE_SCHEMA = 23

try:
    from lower_third_overlay import apply_lower_third_to_clip
    HAS_LT = True
except Exception:
    HAS_LT = False


def scrub(o):
    if isinstance(o, dict):
        return {k: scrub(v) for k, v in o.items() if k.lower() not in SECRET_KEYS}
    if isinstance(o, list):
        return [scrub(v) for v in o]
    return o


def normalize(o):
    if isinstance(o, dict):
        return {(k.strip() if isinstance(k, str) else k): normalize(v) for k, v in o.items()}
    if isinstance(o, list):
        return [normalize(v) for v in o]
    if isinstance(o, str):
        return o.strip()
    return o



def require_production_ready(manifest):
    """Do not silently render a manifest explicitly marked as unfinished."""
    notes = manifest.get("production_notes")
    if not isinstance(notes, dict) or notes.get("production_ready") is not False:
        return
    reasons = notes.get("unsupported_or_manual")
    details = ""
    if isinstance(reasons, list):
        details = "\n" + "\n".join(f"- {reason}" for reason in reasons if isinstance(reason, str))
    raise SystemExit(
        "[P0-GUARD] production_notes.production_ready=false: "
        "finish the approved production instructions before rendering." + details
    )


def _record(value):
    return value if isinstance(value, dict) else {}


def _sample_integer(value):
    return type(value) is int and 0 <= value <= 2**53-1


def _nearest(numerator, denominator):
    return (2 * numerator + denominator) // (2 * denominator)


def _matches_samples(value, samples, rate):
    return (type(value) in (int, float) and math.isfinite(value)
            and math.floor(value * rate + .5) == samples)


def read_approved_scene_boundaries(manifest, fps):
    """Port of Studio manifestV21.readApprovedSceneBoundaries; no timing mutation."""
    notes = _record(manifest.get("production_notes"))
    inv = _record(notes.get("invariants"))
    if inv.get("boundaries_unchanged") is not True:
        return None
    def fail(reason):
        raise ValueError("[APPROVED TIMELINE] " + reason)
    rate, total, count = (inv.get(k) for k in ("sample_rate", "master_samples", "shot_map_count"))
    editorial = _record(notes.get("editorial_by_scene"))
    if not all(_sample_integer(x) and x > 0 for x in (rate, total, count, fps)):
        fail("invalid sample rate, sample count, shot count or fps")
    if rate != 48000:
        fail("existing master audio pipeline requires 48000 Hz")
    if len(editorial) != count:
        fail("editorial registry count mismatch")
    rows = manifest.get("timeline", manifest.get("scenes"))
    if not isinstance(rows, list) or len(rows) != count:
        fail("timeline count mismatch")
    slots, seen, cursor = [], set(), 0
    for row in rows:
        sid = _record(row).get("scene_id")
        if not isinstance(sid, str) or sid in seen or sid not in editorial:
            fail("unknown or duplicate scene: " + str(sid))
        b = _record(_record(editorial[sid]).get("boundary"))
        start, end, spoken_start, spoken_end = (b.get(k) for k in
            ("start_sample", "end_sample", "spoken_start_sample", "spoken_end_sample"))
        if (b.get("id") != sid or not all(_sample_integer(x) for x in
                (start, end, spoken_start, spoken_end)) or start != cursor
                or end <= start or spoken_end < spoken_start or spoken_end > total):
            fail(sid + ": inconsistent sample boundary")
        fs, fe = _nearest(start * fps, rate), _nearest(end * fps, rate)
        if fe <= fs:
            fail(sid + ": slot is shorter than one output frame")
        slots.append(dict(scene_id=sid, sample_rate=rate, start_sample=start, end_sample=end,
                          spoken_start_sample=spoken_start, spoken_end_sample=spoken_end,
                          frame_start=fs, frame_end_exclusive=fe, frame_count=fe-fs))
        seen.add(sid)
        cursor = end
    if cursor != total:
        fail("last sample differs from master sample count")
    for key in ("timeline", "scenes"):
        if key not in manifest:
            continue
        arr = manifest[key]
        if not isinstance(arr, list) or len(arr) != count:
            fail(key + ": scene count mismatch")
        for row, slot in zip(arr, slots):
            sid, start, end = (slot[k] for k in ("scene_id", "start_sample", "end_sample"))
            if _record(row).get("scene_id") != sid:
                fail(key + ": scene order mismatch")
            aliases = {"start_sec": start, "end_sec": end, "duration_sec": end-start,
                       "duration": end-start, "start_time": start}
            for alias, samples in aliases.items():
                if alias in row and not _matches_samples(row[alias], samples, rate):
                    fail(sid + ": " + key + "." + alias + " conflicts with approved samples")
            if "duration" not in row and "duration_sec" not in row:
                fail(sid + ": missing duration alias")
    for mapping, key in ((manifest, "total_duration_sec"), (inv, "master_duration_s")):
        if key in mapping and not _matches_samples(mapping[key], total, rate):
            fail(key + " conflicts with master samples")
    if "total_scenes" in manifest and manifest["total_scenes"] != count:
        fail("total_scenes mismatch")
    if fps == 30 and "30fps_total_frames" in inv and inv["30fps_total_frames"] != slots[-1]["frame_end_exclusive"]:
        fail("30fps_total_frames mismatch")
    return slots


def verify_approved_master(manifest, slots, assets_dir, folder_id):
    """Read the existing master once; no resampling, gain, fades, or segment slicing."""
    notes = manifest["production_notes"]
    inv, declared, audio = notes["invariants"], _record(notes.get("master_wav")), _record(manifest.get("master_audio"))
    rate, samples = slots[-1]["sample_rate"], slots[-1]["end_sample"]
    name, sha = declared.get("path"), declared.get("sha256")
    if (not isinstance(name, str) or Path(name).suffix.lower() != ".wav"
            or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha)
            or sha.lower() != str(inv.get("master_sha256", "")).lower()
            or declared.get("sample_rate") != rate or declared.get("samples") != samples
            or audio.get("file_name") != name or not _matches_samples(audio.get("duration_sec"), samples, rate)):
        raise ValueError("[MASTER WAV] missing or conflicting original path, SHA-256, rate, samples or duration")
    if (audio.get("start_timecode", "00:00:00") != "00:00:00"
            or audio.get("volume", 1) != 1 or audio.get("fade_in_sec", 0) != 0
            or audio.get("fade_out_sec", 0) != 0):
        raise ValueError("[MASTER WAV] offset, gain and fades are prohibited on the approved master")
    path = resolve_asset(name, assets_dir, folder_id)
    if path is None or file_fingerprint(path)["sha256"] != sha.lower():
        raise ValueError("[MASTER WAV] original file missing or SHA-256 mismatch: " + name)
    with wave.open(str(path), "rb") as wav:
        if wav.getframerate() != rate or wav.getnframes() != samples or wav.getcomptype() != "NONE":
            raise ValueError("[MASTER WAV] PCM header does not match approved sample count/rate")
        remaining = samples
        while remaining:
            n = min(remaining, 65536)
            if len(wav.readframes(n)) != n * wav.getsampwidth() * wav.getnchannels():
                raise ValueError("[MASTER WAV] truncated PCM data")
            remaining -= n
    return path


def _entry_asset(entry):
    a = _record(entry.get("assets"))
    return entry.get("file_name") or entry.get("video_file") or a.get("video_file") or a.get("image_reference")


def _approved_receipt_binding(entry, ed, slot):
    """Use the existing Exports transport for the recorded physical MP4, never
    replace arbitrary user-selected media by name. Hash/stream checks follow."""
    reg = _record(ed.get("register"))
    receipt = _record(reg.get("render_receipt"))
    sha = receipt.get("mp4_sha256")
    file = _record(_record(receipt.get("files")).get("mp4"))
    path = file.get("path")
    sid = slot["scene_id"]
    if (reg.get("montage_status") != "PHYSICAL_SEGMENT_PASS_SAVED"
            or receipt.get("id") != sid or receipt.get("decode") != "PASS"
            or receipt.get("ffprobe") != "PASS" or receipt.get("visual_sample_checked") is not True
            or receipt.get("audio_streams") != 0 or not isinstance(sha, str)
            or not re.fullmatch(r"[0-9a-fA-F]{64}", sha)
            or any(receipt.get(k) != slot[k] for k in
                   ("start_sample", "end_sample", "frame_start", "frame_end_exclusive"))
            or receipt.get("video_frames") != slot["frame_count"]):
        raise ValueError("physically checked MP4 receipt does not match global frames")
    selected = _entry_asset(entry)
    # Older manifests explicitly select an MP4; its hash is still verified.
    if isinstance(selected, str) and Path(selected).suffix.lower() == ".mp4":
        return selected, sha.lower()
    if (selected != _record(ed.get("image")).get("path") or not isinstance(path, str)
            or Path(path).name != sid + ".mp4" or not file.get("library_file_id")):
        raise ValueError("select the exact physically checked MP4; working image or receipt identity conflicts")
    return "05_Nexus_Montage/Exports/" + Path(path).name, sha.lower()


def approved_native_recipe(manifest, ed, slot, entry, *, report_only=False):
    """Reuse the stored Nexus Motion data contract, not the HyperFrames engine.
    Reference-only or unverified source records may never execute."""
    notes = manifest["production_notes"]
    motion = ed["motion"]
    kind = motion["mode"]
    refs = _record(notes.get("motion_reference_only"))
    header = _record(refs.get("header"))
    if refs.get("activation") is not True or header.get("production_activation") is not True:
        raise ValueError("reference recipe is not approved for production activation")
    if not report_only and notes.get("production_ready") is not True:
        raise ValueError("production_ready is not true")
    if motion.get("status") not in ("unchanged","keep_existing_reference"):
        raise ValueError("motion status still preflight/candidate/blocked or reserved for existing video")
    recipe = _record(_record(refs.get("recipes")).get(motion.get("recipe_file")))
    data = _record(recipe.get("hyperframes"))
    cfg = _record(data.get(kind))
    # Existing envelope is treated exclusively as versioned data. No engine,
    # browser, Node, GSAP, or HyperFrames stage is invoked.
    if (recipe.get("scene_id") != slot["scene_id"] or data.get("version") != "0.10.75"
            or set(data) != {"version", "frames", "highlights", kind} or data.get("highlights") != []
            or data.get("frames") != slot["frame_count"]
            or header.get("fps_for_recipe_preflight") != 30
            or header.get("sample_rate") != slot["sample_rate"]
            or not _matches_samples(recipe.get("duration_sec"),slot["end_sample"]-slot["start_sample"],slot["sample_rate"])):
        raise ValueError("recipe identity, frame count or timing conflicts with global slot; no implicit retiming")
    if ed.get("frame_required") is not True:
        raise ValueError("native Evidence/Infographic requires original branded frame")
    if entry.get("camera_movement","static") not in ("static","none") or entry.get("transition","cut") not in ("cut","none","hard_cut"):
        raise ValueError("native recipe cannot also animate or fade the fixed brand layer")
    if kind == "evidence":
        from hyperframes.evidence import read_evidence
        read_evidence(cfg,slot["frame_count"])
    elif kind == "map":
        from hyperframes.geo_map import read_map
        read_map(cfg,slot["frame_count"])
        if _record(ed.get("programmatic_instruction")).get("clean_unframed_base") is not True:
            raise ValueError("map requires verified unframed source")
    elif kind == "infographic":
        from hyperframes.infographic import read_infographic
        read_infographic(cfg,slot["frame_count"])
        if cfg["kind"] != "timeline":
            raise ValueError("native Infographic supports timeline only; bars/metrics need approved native layout")
    else:
        raise ValueError("native recipe kind not supported")
    source = cfg["source"]
    provenance = _record(_record(refs.get("provenance")).get(source["file_name"]))
    if (provenance.get("release_allowed") is not True or provenance.get("sha256") != source["sha256"]
            or recipe.get("file_name") != source["file_name"]
            or Path(str(_entry_asset(entry) or "")).name != source["file_name"]):
        raise ValueError("recipe source release, SHA-256 or selected source path not confirmed")
    if kind == "evidence":
        original = _record(provenance.get("original"))
        if (original.get("production_release") is not True or not original.get("license")
                or not original.get("source_url") or original.get("sha256") != source["sha256"]
                or not ed.get("original_candidate") or original.get("id") != ed.get("original_candidate")):
            raise ValueError("archival source rights, provenance or candidate identity not confirmed")
    brand = native_brand_bindings(manifest)
    if report_only:
        return None  # Diagnostics must never return an executable recipe.
    return {"kind":kind,"config":cfg,"brand":brand}


def native_brand_bindings(manifest):
    notes=manifest["production_notes"]
    brand = _record(notes.get("brand"))
    invariants = _record(_record(notes.get("invariants")).get("brand"))
    if brand.get("background") != "#222222" or brand.get("graphics") != "#CAA65C" or brand.get("font") != "Raleway 700":
        raise ValueError("original Histoviva palette and typeface required")
    files = _record(brand.get("files"))
    bindings={}
    for name,key in (("Histoviva_Master_Frame.png","frame_sha256"),("Raleway_700Bold.ttf","font_sha256"),
                     ("Histoviva_Logo_01_Dark_Gold_Transparent.png","logo_sha256")):
        b = _record(files.get(name))
        if (not isinstance(b.get("path"),str) or Path(b["path"]).name != name
                or not isinstance(b.get("sha256"),str) or not re.fullmatch(r"[0-9a-f]{64}",b["sha256"])
                or b["sha256"] != invariants.get(key)):
            raise ValueError("missing verified original Brand Kit asset: "+name)
        bindings[name]=b
    return bindings


def read_bound_scan(path, ref):
    """Use reduced JPEG decoding for large foldouts, retaining all edges."""
    from PIL import Image
    if (path is None or Path(path).name != ref["file_name"]
            or file_fingerprint(path)["sha256"] != ref["sha256"]):
        raise ValueError("archive scan binding mismatch")
    with Image.open(path) as im:
        if im.format != "JPEG" or list(im.size) != ref["size"] or im.getexif().get(274, 1) != 1:
            raise ValueError("unexpected archive scan geometry")
        if im.width*im.height > 40000000:
            im.draft("RGB", (3000, 3000))
        if im.width*im.height > 40000000:
            raise ValueError("archive decode exceeds CPU budget")
        return im.convert("RGB")


def native_recipe_assets(job, source, assets_dir, folder_id):
    from PIL import Image, ImageFont
    from hyperframes.evidence import load_source
    cfg=job["config"]
    if job["kind"]=="parallax":
        from hyperframes.motion import load_layer
        paths={}
        for i,(name,layer) in enumerate(zip(job["paths"],cfg["layers"])):
            p=resolve_asset(name,assets_dir,folder_id)
            if p is None or (i==0 and p.resolve()!=Path(source).resolve()):
                raise ValueError("parallax layer missing or base mismatch")
            load_layer(p,layer,i).close()
            paths[name]=p
        return paths
    with load_source(source,cfg["source"]) as raster:
        if "embedded_final" in cfg and raster.size not in ((2752,1536),(3840,2160)):
            raise ValueError("unexpected embedded finale raster")
        if job["kind"] in ("card_focus","panel_focus","branded_focus"):
            if raster.size not in (tuple(cfg["size"]), (3840,2160)):
                raise ValueError("card focus source size mismatch")
            if job["kind"]=="card_focus" and "brand_d" not in cfg:
                return {}
        if "split_pan" in cfg:
            if raster.size!=(3840,2160):
                raise ValueError("split pan requires original UHD raster")
            # Confirm that translation and bicubic sampling only displace blank margins.
            bg=raster.getpixel((0,0))
            for x in (0,1804,1984,3788):
                if raster.crop((x,0,x+52,2160)).getextrema()!=tuple((v,v) for v in bg):
                    raise ValueError("split pan would clip content or expose a seam")
    paths={}
    for name,b in job["brand"].items():
        p=resolve_asset(b["path"],assets_dir,folder_id)
        if p is None or file_fingerprint(p)["sha256"] != b["sha256"]:
            raise ValueError("Brand Kit SHA-256 mismatch or missing: "+name)
        paths[name]=p
    if "brand_d" in cfg:
        with Image.open(paths["Histoviva_Logo_01_Dark_Gold_Transparent.png"]) as im:
            if im.format!="PNG" or im.mode!="RGBA" or im.size!=(1024,1024):
                raise ValueError("original transparent logo required")
        return paths
    if "embedded_final" not in cfg:
        with Image.open(paths["Histoviva_Master_Frame.png"]) as im:
            if im.size!=(3840,2160) or im.mode!="RGBA" or im.format!="PNG":
                raise ValueError("original UHD alpha frame required")
            # Frame must not occlude the protected interior.
            if im.getchannel("A").crop((185,115,3655,2005)).getextrema() != (0,0):
                raise ValueError("original frame occludes safe interior; verify composition")
        if job["kind"] == "reviewed_layout":
            if "archive" in cfg:
                asset = cfg["archive"]
                path = resolve_asset(asset["path"], assets_dir, folder_id)
                if path is None:
                    raise ValueError("missing reviewed archive")
                load_source(path, asset).close()
                paths["archive"] = path
            return paths
        with Image.open(paths["Histoviva_Logo_01_Dark_Gold_Transparent.png"]) as im:
            if im.format!="PNG" or im.mode!="RGBA":
                raise ValueError("original transparent logo required")
        if job["kind"]!="panel_focus" or "captions" in cfg:
            ImageFont.truetype(str(paths["Raleway_700Bold.ttf"]),54)
    if job["kind"] == "scan_layout":
        for ref in cfg["scan"]["scans"]:
            path = resolve_asset(ref["path"], assets_dir, folder_id)
            read_bound_scan(path, ref).close()
            paths[ref["path"]] = path
    for layer in cfg.get("layers",[]):
        p=resolve_asset(layer["path"],assets_dir,folder_id)
        if p is None or file_fingerprint(p)["sha256"] != layer["sha256"]:
            raise ValueError("original PNG layer missing or hash mismatch")
        with Image.open(p) as im:
            if im.format!="PNG" or im.mode!="RGBA" or im.size!=(3840,2160):
                raise ValueError("original UHD transparent PNG layer required")
            alpha=im.getchannel("A")
            if alpha.getextrema()[0] != 0 or alpha.getbbox() is None:
                raise ValueError("PNG layer must contain nonempty transparent graphics")
            x,y,x2,y2=alpha.getbbox()
            if x<185 or y<300 or x2>3655 or y2>2005:
                raise ValueError("PNG layer overlaps fixed brand safe area")
        paths[layer["path"]]=p
    if cfg.get("subscribe"):
        sub=cfg["subscribe"]; binding=sub["binding"]
        p=resolve_asset(binding["path"],assets_dir,folder_id)
        if p is None or file_fingerprint(p)["sha256"]!=binding["sha256"]:
            raise ValueError("original Golden Subscribe MOV missing or SHA-256 mismatch")
        meta=json.loads(subprocess.check_output(["ffprobe","-v","error","-select_streams","v:0",
            "-show_streams","-of","json",str(p)]))["streams"][0]
        pix=meta.get("pix_fmt","")
        if (Fraction(meta["avg_frame_rate"])!=30 or not pix.startswith(("yuva","rgba","argb","bgra","abgr","gbrap"))
                or int(meta.get("nb_frames",0))<sub["source_start_frame"]+sub["frame_count"]):
            raise ValueError("Golden Subscribe needs verified native 30 FPS alpha frames; no implicit retiming")
        paths[binding["path"]]=p
    return paths


def native_states(job, frames):
    """Frame-indexed finite state changes. No local duration rounding."""
    if job["kind"] == "scan_layout":
        if frames != job["config"]["scan"]["frames"]:
            raise ValueError("archive slot mismatch")
        if job["config"]["scan"]["mode"] == "dated_panel":
            items = job["config"]["scan"]["timeline"]["items"]
            return [tuple(min(12, max(0, k-item["frame"]+1)) for item in items)
                    for k in range(frames)]
        if job["config"]["scan"]["mode"] in ("evidence_crop", "archive_detail"):
            return native_states({"kind":"evidence","config":job["config"]["scan"]["evidence"]}, frames)
        if job["config"]["scan"]["mode"] == "labels":
            return [0]*frames
        if job["config"]["scan"]["mode"] == "eva_excerpt":
            edges = job["config"]["scan"]["edges"]
            # Hold one cached state per group with neutral margins.
            return [a+12 if 12 <= k-a < b-a-12 else 0
                    for a,b in zip(edges,edges[1:]) for k in range(a,b)]
        return list(range(frames))
    if job["kind"] == "diagram_focus":
        spec = job["config"]["diagram"]
        if frames != spec["frames"]:
            raise ValueError("diagram duration mismatch")
        if spec.get("pullback_percent"):
            return [(-1, k) for k in range(frames)]
        states = []
        for i, (start, stop) in enumerate(zip(spec["edges"], spec["edges"][1:])):
            for k in range(start, stop):
                t = min(k-start, stop-1-k, 10)/10
                gain = round(12*t*t*(3-2*t))
                states.append((i if gain else -1, gain))
        return states
    if job["kind"] == "reviewed_layout":
        if frames != job["config"]["frames"]:
            raise ValueError("reviewed slot mismatch")
        cfg = job["config"]
        motion = cfg.get("layout_motion", {})

        def ease(t):
            t = min(1.0, max(0.0, t))
            return t*t*(3-2*t)

        def layout_state(k):
            zoom = 1.0
            if motion.get("mode") == "macro":
                zoom += 0.03 * ease(k / motion["last_motion_frame"])
            visible = []
            for i, layer in enumerate(cfg["layers"]):
                start = layer["first_frame"]
                if start <= k < layer["end_frame_exclusive"]:
                    opacity = 255
                    if start and motion.get("mode") == "reveal":
                        opacity = round(255 * ease((k-start+1) / motion["fade_frames"]))
                    visible.append((i, opacity))
            return zoom, tuple(visible)

        return [layout_state(k) for k in range(frames)]
    if job["kind"] in ("card_focus","panel_focus","branded_focus"):
        if frames!=job["config"]["frames"]:
            raise ValueError("card focus slot mismatch")
        if "speech_windows" in job["config"]:
            states=[(-1,0)]*frames
            for i,(start,end) in enumerate(job["config"]["speech_windows"]):
                for k in range(start,end):
                    t=min(k-start+1,end-k,6)/6
                    states[k]=(i,round(15*t*t*(3-2*t)))
            return states
        states=[]
        count=len(job["config"]["boxes"])
        for i in range(count):
            length=(i+1)*frames//count-i*frames//count
            for k in range(length):
                t=min(k,length-1-k,12)/12
                gain=round(15*t*t*(3-2*t))
                states.append((i,gain) if gain else (-1,0))
        return states
    if job["kind"] in ("map","parallax"):
        return list(range(frames))
    if job["kind"]=="framed_layers":
        if "embedded_final" in job["config"]:
            cfg=job["config"]
            if frames!=cfg["frames"]:
                raise ValueError("finale slot mismatch")
            if cfg["embedded_final"]=="folio_fade":
                return [max(0,n-164) for n in range(frames)]
            if cfg["embedded_final"]=="full_subscribe":
                sub=cfg["subscribe"]
                if (sub["source_start_frame"],sub["start_frame"],sub["frame_count"])!=(0,150,150):
                    raise ValueError("invalid full subscribe timing")
                return [max(-1,n-150) for n in range(frames)]
            return [-1]*frames
        results=[tuple(i for i,x in enumerate(job["config"]["layers"]) if x["start"]<=n<x["end"]) for n in range(frames)]
        if "split_pan" in job["config"]:
            if frames!=job["config"]["split_pan"]["frames"]:
                raise ValueError("split pan slot mismatch")
            return [(state,n) for n,state in enumerate(results)]
        if "base_motion" in job["config"]:
            if frames != job["config"]["base_motion"]["frames"]:
                raise ValueError("base motion slot mismatch")
            return [(state,n) for n,state in enumerate(results)]
        sub=job["config"].get("subscribe")
        if sub:
            return [(state,n-sub["start_frame"] if sub["start_frame"]<=n<sub["start_frame"]+sub["frame_count"] else -1)
                    for n,state in enumerate(results)]
        return results
    items=job["config"]["items"]
    if job["kind"]=="evidence":
        states=[]
        for n in range(frames):
            state=next(((i,min(n-item["start"],min(4,(item["end"]-item["start"])//2)))
                        for i,item in enumerate(items) if item["start"]<=n<item["end"]),(-1,0))
            states.append(state)
        return states
    return [tuple(i for i,item in enumerate(items) if item["frame"]<=n) for n in range(frames)]


def native_recipe_frame(job, source, frame, logo, font_path, state, paths=None):
    """Non-generative, fixed UHD brand layer; source pixels only for Evidence.
    Timeline text is exactly recipe data. Old working raster is not overlaid."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    from hyperframes.evidence import pixel_box
    cfg=job["config"]
    if job["kind"] == "reviewed_layout":
        canvas = Image.new("RGBA", (3840, 2160), "#222222")
        zoom, visible = state
        for i, opacity in visible:
            z = cfg["layers"][i]
            raster = source if z["drive_id"] == cfg["source"]["drive_id"] else paths["archive_image"]
            x, y, w, h = z["xywh"]
            left, top, width, height = z["target_xywh"]
            if x+w > raster.width or y+h > raster.height:
                raise ValueError("reviewed crop outside raster")
            with raster.crop((x, y, x+w, y+h)) as crop:
                if zoom > 1:
                    # Fractional sampling keeps the frame fixed and avoids rounded crop steps.
                    dx, dy = w*(1-1/zoom)/2, h*(1-1/zoom)/2
                    with crop.resize((width, height), Image.Resampling.LANCZOS,
                                     box=(dx, dy, w-dx, h-dy)) as tile:
                        canvas.alpha_composite(tile, (left, top))
                else:
                    with ImageOps.contain(crop, (width, height), Image.Resampling.LANCZOS) as tile:
                        if opacity < 255:
                            tile.putalpha(tile.getchannel("A").point(lambda v: round(v*opacity/255)))
                        canvas.alpha_composite(tile, (left, top))
        canvas.alpha_composite(frame)
        return canvas.convert("RGB")
    if job["kind"] in ("card_focus","panel_focus"):
        # Keep the audited template in its original coordinate system. UHD
        # derivatives have a centered, aspect-preserving content rectangle.
        tw, th = cfg["size"]
        ratio = min(source.width/tw, source.height/th)
        ox = (source.width-round(tw*ratio))//2
        oy = (source.height-round(th*ratio))//2
        def point(x, y):
            return ox+round(x*ratio), oy+round(y*ratio)
        def rect(box):
            return point(*box[:2])+point(*box[2:])
        # Apply gain before fitting, without moving the source or branding.
        i,gain=state
        rgb=source.convert("RGB")
        if gain:
            box=tuple(cfg["boxes"][i])
            regions=[box]
            if cfg.get("symbol_pairs"):
                # Leave the middle arrow and the surrounding grid stationary.
                x,y,right,bottom=box
                regions=[(x,y,620,bottom),(2068,y,right,bottom)]
            for region in regions:
                region = rect(region)
                if cfg.get("gold_focus"):
                    from PIL import ImageFilter, ImageChops
                    tile=rgb.crop(region)
                    # Suppress the construction grid around the paired symbols.
                    threshold=100 if cfg.get("symbol_pairs") else 54
                    mask=tile.convert("L").point(lambda v: min(255,max(0,(v-threshold)*6)))
                    mask=mask.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.GaussianBlur(0.6))
                    mask=mask.point(lambda v:round(v*gain/15))
                    tint=Image.new("RGB",tile.size,"#CAA65C")
                    rgb.paste(ImageChops.lighter(tile,tint),region,mask)
                else:
                    rgb.paste(rgb.crop(region).point(lambda v: min(255,round(v*(1+gain/100))) if v>55 else v),region)
        if job["kind"]=="card_focus":
            if "brand_d" in cfg:
                # Copy approved blank strips from the untouched JPG before UHD fit.
                strips=[(102,205,390,74,92)]
                if cfg["brand_d"]=="checklist":
                    strips.extend([(100,198,2552,18,177),(865,468,1020,62,390),
                                   (1110,1210,530,48,1272)])
                for x,y,w,h,dest in strips:
                    rgb.paste(source.crop(rect((x,y,x+w,y+h))).convert("RGB"),point(x,dest))
                with logo.resize((round(156*ratio),)*2,Image.Resampling.LANCZOS) as mark:
                    rgb.paste(mark,point(86,66),mark)
            return ImageOps.pad(rgb,(3840,2160),method=Image.Resampling.LANCZOS,color="#222222")
        source=rgb.convert("RGBA")
    canvas=Image.new("RGBA",(3840,2160),"#222222")
    d=ImageDraw.Draw(canvas)
    gold="#CAA65C"
    def label(text, x,y,width,height,size=62,color=gold,opacity=255,centered=False):
        # Wrap and reduce only within the reserved text box; no clipping.
        while size>=32:
            font=ImageFont.truetype(str(font_path),size)
            lines=[];line=""
            for word in text.split():
                proposed=(line+" "+word).strip()
                if d.textlength(proposed,font=font)>width and line:
                    lines.append(line);line=word
                else:line=proposed
            if line:lines.append(line)
            h=len(lines)*int(size*1.3)
            if h<=height and all(d.textlength(x,font=font)<=width for x in lines):
                if centered and len(lines)==2:
                    words = text.split()
                    options = [(" ".join(words[:p]), " ".join(words[p:])) for p in range(1,len(words))]
                    lines = min(options, key=lambda pair: max(d.textlength(v,font=font) for v in pair))
                for i,line in enumerate(lines):
                    fill=(*ImageColor.getrgb(color),opacity)
                    if opacity<255: # blend on solid backdrop, never fade the frame or logo
                        fill=tuple(round(c*opacity/255+34*(1-opacity/255)) for c in fill[:3])+(255,)
                    if centered:
                        cy = y + height/2 + (i-(len(lines)-1)/2)*int(size*1.3)
                        d.text((x+width/2,cy),line,font=font,anchor="mm",fill=fill)
                    else:
                        d.text((x,y+i*int(size*1.3)),line,font=font,fill=fill)
                return
            size-=2
        raise ValueError("approved text exceeds safe layout")
    from PIL import ImageColor
    def paste(im, box):
        x,y,w,h=box
        fit=ImageOps.contain(im,(w,h),Image.Resampling.LANCZOS)
        pos=(x+(w-fit.width)//2,y+(h-fit.height)//2)
        canvas.alpha_composite(fit,pos)
        return (*pos,fit.width,fit.height)
    if job["kind"] == "scan_layout":
        spec = cfg["scan"]
        scans = paths["scan_images"]
        mode = spec["mode"]
        if mode == "dated_panel":
            timeline = spec["timeline"]
            box = (216, 118, source.width-216, source.height-118)
            with source.crop(box) as panel:
                left, top, width, height = paste(panel, (250, 330, 3340, 1540))
            def caption(text, cx, cy, size, limit, colour):
                font = ImageFont.truetype(str(font_path), size)
                if d.textlength(text, font=font) > limit:
                    raise ValueError("timeline label outside panel")
                d.text((cx, cy), text, font=font, anchor="mm", fill=colour)
            caption(timeline["title"],1920,233,84,2600,gold)
            for item, pos, gain in zip(timeline["items"], spec["centres"], state):
                if not gain:
                    continue
                # The pinned marker coordinates refer to the full JPG, before inset cropping.
                anchors = {"V02-072": (1337,4039), "V03-031": (2688,), "V03-032": (1084,4132)}
                marker = anchors[spec["scene_id"]][spec["centres"].index(pos)]
                cx = left + round(width*(marker-box[0])/(box[2]-box[0]))
                ink = Image.new("RGBA", (1480, 900))
                layer = ImageDraw.Draw(ink)
                date_y = 270 if spec["scene_id"] == "V02-072" else 62
                for text, y, size, colour in ((item["date"],date_y,86,gold),(item["label"],752 if date_y==270 else 520,61,gold)):
                    font = ImageFont.truetype(str(font_path), size)
                    if layer.textlength(text,font=font)>1400:
                        raise ValueError("timeline caption overflow")
                    x0,y0,x1,y1 = layer.textbbox((0,0),text,font=font)
                    layer.text((740-round((x0+x1)/2),y-round((y0+y1)/2)),text,font=font,fill=colour)
                ink.putalpha(ink.getchannel("A").point(lambda v: round(v*gain/12)))
                canvas.alpha_composite(ink,(cx-740,top+height//2-270))
            paste(logo,(185,115,170,170))
            canvas.alpha_composite(frame)
            return canvas.convert("RGB")
        if mode in ("evidence_crop", "archive_detail"):
            # Reuse the reviewed Evidence layout with the hash-bound scan, never the working JPG.
            with scans[0].convert("RGBA") as leaf:
                return native_recipe_frame({"kind":"evidence","config":spec["evidence"]},
                                           leaf, frame, logo, font_path, state)
        t = state / (spec["frames"]-1)
        ease = t*t*(3-2*t)

        def centered(text, cx, cy, width, size, color):
            font = ImageFont.truetype(str(font_path), size)
            if d.textlength(text, font=font) > width:
                raise ValueError("scan label exceeds reserved width")
            d.text((cx, cy), text, anchor="mm", font=font, fill=color)

        def fit_scan(im, cx, cy, width, height, scale, shift=0):
            inv = max(im.width/width, im.height/height)/scale
            left = (im.width-width*inv)/2 - shift*inv
            top = (im.height-height*inv)/2
            with im.transform((width,height), Image.Transform.AFFINE,
                              (inv,0,left,0,inv,top), resample=Image.Resampling.BICUBIC,
                              fillcolor=(34,34,34)) as fitted:
                canvas.paste(fitted, (cx-width//2,cy-height//2))

        centered("HISTOVIVA", 593, 198, 465, 56, gold)
        centered(spec["badge"], 3100, 198, 1040, 54, gold)
        centered(spec["title"], 1920, 323, 3240, 78, gold)
        if mode == "eva_excerpt":
            from PIL import ImageEnhance
            leaf = scans[0]
            for idx, cx in enumerate((1120,2720)):
                left = 538+1600*idx
                with source.crop((left,302,left+1164,1856)) as panel:
                    paste(ImageEnhance.Contrast(panel).enhance(1.14), (cx-504,420,1008,1346))
                centered(spec["labels"][idx],cx,1830,1400,62,gold)
            fit_scan(leaf,1120,1093,840,1160,1)
            with leaf.crop(tuple(spec["crop"])) as excerpt:
                paste(excerpt.convert("RGBA"),(2300,739,840,354))
            centered("EVA",2720,1280,800,56,gold)
            edges = spec["edges"]
            for idx, word in enumerate(spec["words"]):
                start, stop = edges[idx:idx+2]
                selected = state != 0 and start <= state < stop
                a,b = [2300+round(840*v/spec["cuts"][-1]) for v in spec["cuts"][idx:idx+2]]
                centered(word,(a+b)//2,1410,b-a,76,gold)
                if selected:
                    for y in (1112,1482):
                        d.line((a+8,y,b-8,y),fill=gold,width=8)
        side = mode in ("labels","stars","leaves","pools","rosettes","line_pan")
        def smooth(v):
            v = max(0, min(1, v))
            return v*v*(3-2*v)
        reveal = smooth(min(t,1-t)/0.17) if mode == "leaves" else 1
        count = len(scans)
        cell = 3340//count
        for idx, im in enumerate(scans if mode != "eva_excerpt" else ()):
            if mode == "six_categories":
                cx = 840 + 1080*(idx%3)
                cy = 718 + 780*(idx//3)
                scale = (1+0.035*ease)/1.035
                if idx == 3:
                    bounds = tuple(round(v*(im.width if k%2 == 0 else im.height))
                                   for k,v in enumerate(spec["detail"]))
                    with im.crop(bounds) as excerpt:
                        fit_scan(excerpt,cx,cy,970,608,scale)
                else:
                    fit_scan(im,cx,cy,970,608,scale)
                centered(spec["labels"][idx],cx,cy+370,1020,56,gold)
                continue
            cx = round(1920-780*reveal) if side else 250+(idx*2+1)*cell//2
            scale = (1+0.03*ease)/1.03
            shift = 0
            if mode == "labels":
                scale = 1
            elif mode in ("pan","triptych"):
                shift = (2*ease-1)*min(48,max(0,(cell-80-1360*im.width/im.height)/2))
                scale = 1
            fit_scan(im,cx,1090,1590 if side else cell-80,1360,scale,shift)
            if not side and spec["labels"]:
                centered(spec["labels"][idx],cx,1835,cell-40,49,gold)
        if mode == "labels":
            for k, text in enumerate(spec["labels"]):
                centered(text,2760,800+280*k,1570,60,gold)
        elif side:
            im = scans[0]
            if mode == "leaves":
                boxes = [(0.16,0.13,0.84,0.55),(0.12,0.08,0.88,0.71)]
                box = tuple(a+(b-a)*smooth((t-0.43)/0.14) for a,b in zip(*boxes))
            elif mode == "line_pan":
                left = 0.085 + 0.285*ease
                box = (left, 0.285, left+0.48, 0.515)
            elif mode == "rosettes":
                # Keep the complete foldout visible beside the middle-row detail.
                left = 0.12 + 0.40*ease
                box = (left, 0.345, left+0.46, 0.685)
            elif mode == "stars":
                y = 0.05 + 0.55*ease
                box = (0.02,y,0.48,y+0.31)
            else:
                box = (0.41,0.28,0.92,0.93)
            if reveal > 0:
                centered(spec["labels"][0],2760,545,1650,58,
                         tuple(round(34+(v-34)*reveal) for v in (202,166,92)))
            if reveal > 0:
                region = tuple(round(v*(im.width if k%2==0 else im.height)) for k,v in enumerate(box))
                with im.crop(region) as detail:
                    fit_scan(detail,2760,1170,1450,1010,(0.96+0.04*ease)*max(0.01,reveal))
        if spec["footer"]:
            centered(spec["footer"],1920,1945,3000,49,gold)
    elif job["kind"] == "diagram_focus":
        from PIL import ImageEnhance
        spec = cfg["diagram"]
        active, gain = state

        def pixels(box):
            return tuple(round(v*(source.width if k%2 == 0 else source.height)/100)
                         for k, v in enumerate(box))

        box = pixels(spec["box"])
        if spec.get("line_contrast"):
            # Lift faint linework without changing the neutral background or alpha.
            lut = [round(v+0.45*max(0, min(v-44, 210-v))) for v in range(256)]
            source = source.point(lut*3+list(range(256)))
        with source.crop(box) as diagram:
            refinement = spec.get("refinement")
            if refinement == "decay":
                # Use the source margin as a neutral field under the analytic plot.
                field = source.crop((20, 400, 240, 2300)).resize((1, 1)).getpixel((0, 0))
                diagram.paste(field, (0, 0, *diagram.size))
                plot = ImageDraw.Draw(diagram)
                face = ImageFont.truetype(str(font_path), 88)
                x0, y0, step, height = 580, 2150, 840, 1880
                for k in range(5):
                    x = x0 + k*step
                    plot.line((x, y0-height, x, y0), fill="#454545", width=5)
                    plot.text((x, y0+110), str(k), font=face, anchor="mm", fill=gold)
                for pct in (0, 25, 50, 75, 100):
                    y = y0 - height*pct//100
                    plot.line((x0, y, x0+4*step, y), fill="#555555", width=5)
                    plot.text((x0-60, y), str(pct)+"%", font=face, anchor="rm", fill=gold)
                curve = [(x0+k, y0-round(height*2**(-k/step))) for k in range(4*step+1)]
                plot.line(curve, fill=gold, width=16, joint="curve")
            elif refinement == "paper":
                # Intersect row and column extents of the paper, retaining dark folds.
                from PIL import ImageFilter
                small = diagram.convert("L").resize((diagram.width//2, diagram.height//2))
                binary = small.point(lambda v: 255 if v > 165 else 0)
                # Shadows between sheets can be darker than the outer guides.
                core = (round(small.width*.19), round(small.height*.29),
                        round(small.width*.81), round(small.height*.84))
                binary.paste(small.crop(core).point(lambda v: 255 if v > 58 else 0), core)
                masks = []
                for plane in (binary, binary.transpose(Image.Transpose.TRANSPOSE)):
                    matte = Image.new("L", plane.size)
                    brush = ImageDraw.Draw(matte)
                    for y in range(plane.height):
                        span = plane.crop((0,y,plane.width,y+1)).getbbox()
                        if span:
                            brush.line((span[0],y,span[2]-1,y), fill=255)
                    masks.append(matte)
                from PIL import ImageChops
                matte = ImageChops.darker(masks[0], masks[1].transpose(Image.Transpose.TRANSPOSE))
                # Suppress only the leader strokes crossing the paper in this pinned JPG.
                # Coordinates are relative to a 480 x 363 inspection window.
                scale = diagram.height / 363
                def paper_xy(x, y):
                    return (round(diagram.width/2 + (x-240)*scale), round(y*scale))
                for ax, ay, bx, by in ((84,59,108,59),(335,61,396,61),
                                       (78,211,88,221),(74,284,129,284),
                                       (352,284,407,284),(280,274,319,313),(305,274,344,313)):
                    p, q = paper_xy(ax, ay), paper_xy(bx, by)
                    bounds = (p[0]-26,p[1]-26,q[0]+26,q[1]+26)
                    strip = diagram.crop(bounds)
                    # Lift dark strokes only where both adjacent samples are lighter.
                    dx, dy = (18,-18) if by != ay else (0,22)
                    lo = ImageChops.offset(strip, dx, dy)
                    hi = ImageChops.offset(strip, -dx, -dy)
                    filtered = ImageChops.lighter(strip, ImageChops.darker(lo, hi))
                    stroke = Image.new("L", strip.size)
                    ImageDraw.Draw(stroke).line((26,26,strip.width-26,strip.height-26),fill=255,width=39)
                    diagram.paste(filtered, bounds, stroke)
                matte = matte.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.MinFilter(9))
                diagram.putalpha(matte.resize(diagram.size).filter(ImageFilter.GaussianBlur(1.6)))
            if spec.get("pullback_percent"):
                t = gain / (spec["frames"] - 1)
                scale = (1 + spec["pullback_percent"] / 100 * (1-t*t*(3-2*t))) ** -1
                dx, dy = (v*(1-scale)/2 for v in diagram.size)
                diagram = diagram.resize(diagram.size, Image.Resampling.LANCZOS,
                                         box=(dx, dy, diagram.width-dx, diagram.height-dy))
            if spec.get("checklist"):
                ink = ImageDraw.Draw(diagram)
                for idx, caption in enumerate(spec["checklist"]):
                    ink.text((round(source.width*.13), round(source.height*(.11+.20*idx))),
                             caption, anchor="lm", fill=gold,
                             font=ImageFont.truetype(str(font_path), 86))
                left = round(source.width*.70)
                botanical = diagram.crop((left, 0, diagram.width, diagram.height))
                diagram.paste(ImageEnhance.Contrast(botanical).enhance(.62), (left, 0))
            if gain and active >= 0:
                region = pixels(spec["regions"][active])
                tile = source.crop(region) if not (refinement or spec.get("checklist")) else diagram.crop(
                    (region[0]-box[0], region[1]-box[1], region[2]-box[0], region[3]-box[1]))
                with tile:
                    bright = ImageEnhance.Brightness(tile).enhance(1+gain/40)
                    mask = tile.convert("L").point(lambda v: max(0, min(255, (v-52)*6, (228-v)*4)))
                    diagram.paste(bright, (region[0]-box[0], region[1]-box[1]), mask)
            # Replace baked lettering only on the two pinned working diagrams.
            # Paint after the highlight so the type retains the brand colour.
            if spec["scene_id"] in ("V06-102", "V07-021"):
                ink = ImageDraw.Draw(diagram)
                def panel_text(cx, cy, text, size, limit):
                    face = ImageFont.truetype(str(font_path), size)
                    if ink.textlength(text, font=face) > limit:
                        raise ValueError("diagram text overflow")
                    ink.text((cx-box[0],cy-box[1]), text, font=face, anchor="mm", fill=gold)
                if spec["scene_id"] == "V06-102":
                    cards = (("PROPOSED","METHOD"), ("INDEPENDENT","TESTING"),
                             ("COMPARE","RESULTS"), ("ASSESS","REPRODUCIBILITY"))
                    for cx, lines in zip((578,1472,2366,3261), cards):
                        ink.rectangle((cx-337-box[0],961-box[1],cx+337-box[0],1268-box[1]),fill="#222222")
                        for cy, line in zip((1062,1168),lines):
                            panel_text(cx,cy,line,65,594)
                else:
                    for top, bottom in ((715,978),(1160,1530)):
                        ink.rectangle((0,top-box[1],diagram.width,bottom-box[1]),fill="#222222")
                    dates = (("1404–1438","PARCHMENT","RADIOCARBON","DATING"),
                             ("1912","ACQUIRED BY","WILFRID","VOYNICH"),
                             ("1969","DONATED TO","YALE","UNIVERSITY"))
                    for cx, lines in zip((824,1920,3060), dates):
                        panel_text(cx,878,lines[0],112,980)
                        for cy,line in zip((1220,1315,1410),lines[1:]):
                            panel_text(cx,cy,line,70,980)
            paste(diagram, (230, 390, 3380, 1360))
        titles = spec["titles"]
        width = 3000//len(titles)
        for k, text in enumerate(titles):
            font = ImageFont.truetype(str(font_path), 80)
            center = 420+(k+0.5)*width if len(titles)>1 else 1920
            d.text((center, 292), text, anchor="mm", fill=gold, font=font)
        if spec["badge"]:
            label(spec["badge"], 2730, 125, 900, 95, 56, gold)
        if spec["footer"]:
            label(spec["footer"], 300, 1760, 3240, 120, 66, gold, centered=True)
        if spec["note"]:
            label(spec["note"], 300, 1890, 3240, 95, 52, gold, centered=True)
    elif "embedded_final" in cfg:
        # The verified JPG already contains its frame, lettering and logo.
        canvas=ImageOps.pad(source.convert("RGBA"),(3840,2160),
                            method=Image.Resampling.LANCZOS,color="#222222")
        if cfg["embedded_final"]=="folio_fade" and state:
            box=(1380,456,2460,1792)
            with canvas.crop(box) as folio:
                canvas.paste(Image.blend(folio,Image.new("RGBA",folio.size,"#222222"),state/90),box)
        elif cfg["embedded_final"]=="full_subscribe" and state>=0:
            with Image.open(paths["subscribe_frames"]/f"frame_{state:06d}.png") as overlay:
                paste(overlay.convert("RGBA"),tuple(cfg["subscribe"]["box"]))
        return canvas.convert("RGB")
    elif job["kind"]=="branded_focus":
        # The verified JPG is a reference only. Never composite its baked type.
        layout=cfg["typeset"]
        active,gain=state
        def line(text,x,y,size,w,h,emphasis=0):
            font=ImageFont.truetype(str(font_path),size)
            l,t,r,b=font.getbbox(text)
            if r-l+4>w or b-t+4>h:
                raise ValueError("typeset line exceeds reserved area")
            pos=(1100-l if x is None else x-(r+l)//2,y-(b+t)//2)
            if emphasis:
                # Fade only the extra stroke, preserving the original gold fill.
                tone=tuple(round(34+(v-34)*emphasis/15) for v in (202,166,92))
                d.text(pos,text,font=font,fill=gold,stroke_width=2,stroke_fill=tone)
            else:
                d.text(pos,text,font=font,fill=gold)
        line(layout["section"],3090,200,56,1100,98)
        if cfg["checklist"]:
            line(layout["title"],1920,440,120,3200,180)
            for k,text in enumerate(layout["items"]):
                y=810+190*k
                d.rectangle((875,y-61,997,y+61),outline=gold,width=5)
                line(text,None,y,110,1940,146,gain if active==k else 0)
            line(layout["footer"],1920,1920,84,2800,120)
        else:
            line(layout["title"],1920,500,126,3200,190)
            for k,item in enumerate(layout["items"]):
                x=600+k*880
                strength=gain if active==k else 0
                d.rectangle((x-360,835,x+360,1840),outline=gold,width=4)
                line(item[0],x,1000,78,660,120,strength)
                line("?",x,1320,340,460,390,strength)
                for y,text in zip((1660,) if len(item)==2 else (1615,1705),item[1:]):
                    line(text,x,y,68,660,84,strength)
    elif job["kind"]=="panel_focus":
        if "captions" in cfg:
            left,_,width,_=paste(source,(185,300,3470,1560))
            def centered(text,cx,cy,size,limit):
                font=ImageFont.truetype(str(font_path),size)
                if cfg["symbol_pairs"]:
                    _,top,_,bottom=d.textbbox((0,0),text,font=font,anchor="mm")
                    cy-=round((top+bottom)/2)
                bounds=d.textbbox((cx,cy),text,font=font,anchor="mm")
                if (bounds[0]<cx-limit or bounds[2]>cx+limit or
                        bounds[1]<cy-55 or bounds[3]>cy+55):
                    raise ValueError("panel caption exceeds safe area")
                d.text((cx,cy),text,font=font,anchor="mm",fill=gold)
            centered(cfg["heading"],1920,200,66,1350)
            if cfg["symbol_pairs"]:
                # Both labels describe the complete diagram, not individual rows.
                centered(cfg["captions"][0],1920,1894,54,1350)
                centered(cfg["captions"][1],1920,1962,50,1350)
            else:
                for text,(x,_,right,_) in zip(cfg["captions"],cfg["boxes"]):
                    cx=left+round(width*(ox+(x+right)*ratio/2)/source.width)
                    if cfg.get("compact"):
                        first,second=text.split(" ",1)
                        centered(first,cx,1894,50,265)
                        centered(second,cx,1962,50,265)
                    else:
                        centered(text,cx,1925,56,430)
        else:
            paste(source,(185,300,3470,1705))
    elif job["kind"]=="framed_layers":
        motion=cfg.get("base_motion")
        if "split_pan" in cfg:
            state,n=state
            t=n/(cfg["split_pan"]["frames"]-1)
            dx=48*(2*t*t*(3-2*t)-1)
            # Keep the original central band intact. Fit once after both translations.
            with source.copy() as composite:
                if dx:
                    for box in ((0,0,1856,2160),(1984,0,3840,2160)):
                        with source.crop(box) as panel:
                            with panel.transform(panel.size,Image.Transform.AFFINE,(1,0,-dx,0,1,0),
                                                 resample=Image.Resampling.BICUBIC,
                                                 fillcolor=source.getpixel((0,0))) as shifted:
                                composite.paste(shifted,box)
                paste(composite,(185,300,3470,1705))
        elif motion:
            state,n=state
            # Inverse affine sampling keeps fractional positions on long, slow moves.
            # The full raster fits even at the last frame. Brand is composited later.
            t=n/(motion["frames"]-1)
            ease=t*t*(3-2*t)
            pan=motion["type"]=="pan_within_fit"
            scale=1 if pan else motion["start_scale"]+(1-motion["start_scale"])*ease
            w,h=3470,1705
            inv=max(source.width/w,source.height/h)/scale
            left=(source.width-w*inv)/2
            if pan:
                # Travel only through spare horizontal space, preserving both edges.
                if left>=0:
                    raise ValueError("no horizontal margin for archival pan")
                left*=1+motion["travel_fraction"]*(2*ease-1)
            matrix=(inv,0,left,0,inv,(source.height-h*inv)/2)
            with source.transform((w,h),Image.Transform.AFFINE,matrix,
                                  resample=Image.Resampling.BICUBIC,fillcolor=(0,0,0,0)) as base:
                canvas.alpha_composite(base,(185,300))
        else:
            paste(source,(185,300,3470,1705))
        sub=cfg.get("subscribe")
        if sub:
            state,mov_index=state
        for i in state:
            with Image.open(paths[cfg["layers"][i]["path"]]) as layer:
                canvas.alpha_composite(layer)
        if sub and mov_index>=0:
            with Image.open(paths["subscribe_frames"]/f"frame_{mov_index:06d}.png") as overlay:
                paste(overlay.convert("RGBA"),tuple(sub["box"]))
    elif job["kind"]=="map":
        left,top,w,h=paste(source,(205,335,3430,1500))
        def xy(p):
            return (left+p[0]*w,top+p[1]*h)
        def route_segment(a,b,limit,dashed,offset):
            length=math.dist(a,b)
            if length<=0 or limit<=0:return
            end=min(length,limit)
            if not dashed:
                d.line((a,(a[0]+(b[0]-a[0])*end/length,a[1]+(b[1]-a[1])*end/length)),fill=gold,width=7)
                return
            x=0
            while x<end:
                phase=(offset+x)%36
                step=min(end-x,(22-phase) if phase<22 else (36-phase))
                if phase<22:
                    def at(t):return (a[0]+(b[0]-a[0])*t/length,a[1]+(b[1]-a[1])*t/length)
                    d.line((at(x),at(x+step)),fill=gold,width=7)
                x+=step
        for r in cfg["routes"]:
            if state<r["start"]:continue
            pts=[xy(p) for p in r["points"]]
            lengths=[math.dist(a,b) for a,b in zip(pts,pts[1:])]
            remaining=sum(lengths)*min(1,(state-r["start"])/(r["end"]-r["start"]-1))
            offset=0
            for a,b,length in zip(pts,pts[1:],lengths):
                route_segment(a,b,remaining,r["status"]=="hypothesis",offset)
                remaining-=length;offset+=length
                if remaining<=0:break
        for marker in cfg["markers"]:
            if state<marker["frame"]:continue
            x,y=xy(marker["point"])
            if marker["status"]=="documented":
                d.ellipse((x-14,y-14,x+14,y+14),fill=gold,outline="#222222",width=3)
            else:
                d.polygon([(x,y-17),(x+17,y),(x,y+17),(x-17,y)],fill=gold)
            label(marker["label"],max(205,min(3110,x+24)),max(335,min(1770,y-60)),500,100,46,gold)
        label("Documented — solid / circle",205,1870,1700,90,50,gold)
        label("Hypothesis — dashed / diamond",1930,1870,1700,90,50,gold)
    elif job["kind"]=="evidence":
        # Keep equal outer margins for the pinned portrait and its narrow detail.
        inset = 35 if cfg["source"]["file_name"] == "A04_Voynich_Manuscript_(135).jpg" else 0
        label("ARCHIVAL IMAGE",2150-inset,135,1475,100,62,gold,centered=True)
        lx,ly,lw,lh=paste(source,(205-inset,340,1710,1500))
        i,phase=state
        if i>=0:
            item=cfg["items"][i]
            x1,y1,x2,y2=pixel_box(item["region"],source.width,source.height)
            bx,by,bw,bh=lx+x1*lw/source.width,ly+y1*lh/source.height,(x2-x1)*lw/source.width,(y2-y1)*lh/source.height
            d.rectangle((bx,by,bx+bw,by+bh),outline=gold,width=6)
            dx,dy,dw,dh=paste(source.crop((x1,y1,x2,y2)),(2150-inset,360,1475,1270))
            d.line((bx+bw,by+bh/2,2050,dy+dh/2,dx,dy+dh/2),fill=gold,width=5)
            fade=min(4,(item["end"]-item["start"])//2)
            label(item["caption"],dx,dy+dh+20,dw,210,62,gold,round(255*math.sin(math.pi*phase/(2*fade))),centered=True)
    else:
        label(cfg["title"],410,135,3200,180,76,gold)
        label("Source: "+cfg["citation"],205,1840,3420,145,46)
        items=cfg["items"]
        d.line((1100,455,1100,455+290*(len(items)-1)),fill=gold,width=4)
        for i in state:
            item=items[i];y=455+290*i
            d.ellipse((1083,y-17,1117,y+17),fill=gold)
            label(item["date"],245,y-40,770,175,68,gold)
            label(item["label"],1200,y-48,1770,215,66)
            label(item["status"].capitalize(),3030,y-40,570,175,48,gold)
    paste(logo,(185,115,170,170))
    canvas.alpha_composite(frame)
    return canvas.convert("RGB")


def native_recipe_sequence(entry, source, assets_dir, folder_id, work, fps):
    """Produce only finite state rasters, then feed exact frame sequence into
    the existing CPU assembly encoder. No per-frame AI or separate renderer."""
    from PIL import Image
    from hyperframes.evidence import load_source
    job=entry["_approved_native_recipe"]
    if fps!=30:
        raise ValueError("native recipes require the approved 30 FPS timebase")
    paths=native_recipe_assets(job,source,assets_dir,folder_id)
    work.mkdir(parents=True,exist_ok=False)
    states=native_states(job,entry["_approved_slot"]["frame_count"])
    saved={}
    sub=job["config"].get("subscribe")
    if sub:
        directory=work/"subscribe";directory.mkdir()
        a=sub["source_start_frame"];end=a+sub["frame_count"]
        subprocess.run(["ffmpeg","-v","error","-i",str(paths[sub["binding"]["path"]]),"-map","0:v:0",
            "-vf",f"trim=start_frame={a}:end_frame={end},setpts=PTS-STARTPTS,format=rgba",
            "-an","-fps_mode","passthrough","-start_number","0",str(directory/"frame_%06d.png")],check=True)
        if len(list(directory.glob("frame_*.png")))!=sub["frame_count"]:
            raise ValueError("Golden Subscribe decoded frame count mismatch")
        paths["subscribe_frames"]=directory
    if job["kind"]=="parallax":
        from hyperframes.motion import load_layer
        images=[]
        try:
            for i,(name,layer) in enumerate(zip(job["paths"],job["config"]["layers"])):
                images.append(load_layer(paths[name],layer,i))
            for n in states:
                with native_parallax_frame(images,job["config"],n) as im:
                    im.save(work/f"frame_{n:06d}.png",format="PNG",compress_level=1)
        finally:
            for im in images: im.close()
        return work/"frame_%06d.png"
    from contextlib import ExitStack
    with ExitStack() as stack:
        im=stack.enter_context(load_source(source,job["config"]["source"]))
        frame=logo=None
        if job["kind"]!="card_focus" and "embedded_final" not in job["config"]:
            frame=stack.enter_context(Image.open(paths["Histoviva_Master_Frame.png"]))
        if job["kind"] == "reviewed_layout":
            if "archive" in paths:
                paths["archive_image"] = stack.enter_context(load_source(paths["archive"], job["config"]["archive"]))
        elif "embedded_final" not in job["config"] and (job["kind"]!="card_focus" or "brand_d" in job["config"]):
            logo=stack.enter_context(Image.open(paths["Histoviva_Logo_01_Dark_Gold_Transparent.png"]))
        if job["kind"] == "scan_layout":
            paths["scan_images"] = [
                stack.enter_context(read_bound_scan(paths[ref["path"]], ref))
                for ref in job["config"]["scan"]["scans"]]
        # Finish lazy decoding before sharing read-only inputs. Each worker
        # owns its output raster and writes only the first frame of a state.
        from concurrent.futures import ThreadPoolExecutor
        for raster in (im, frame, logo, paths.get("archive_image"), *paths.get("scan_images", [])):
            if raster is not None:
                raster.load()
        links = []
        for n, state in enumerate(states):
            dst = work / f"frame_{n:06d}.png"
            if state in saved:
                links.append((saved[state], dst))
            else:
                saved[state] = dst

        def write_state(item):
            state, dst = item
            with native_recipe_frame(job, im, frame, logo, paths.get("Raleway_700Bold.ttf"), state, paths) as tile:
                tile.save(dst, format="PNG", compress_level=1)

        workers = min(3, os.cpu_count() or 1, len(saved))
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for _ in pool.map(write_state, saved.items()):
                    pass
        else:
            for item in saved.items():
                write_state(item)
        for original, duplicate in links:
            os.link(original, duplicate)
    return work/"frame_%06d.png"


PROGRAMMATIC_POLICY = "static_sources_v1"


def planned_static_drift(slots, fps=30):
    """Planned frame-clock drift only; never evidence of a rendered film."""
    if not slots or fps != 30:
        raise ValueError("static drift requires approved 30 FPS slots")
    video = Fraction(slots[-1]["frame_end_exclusive"], fps)
    audio = Fraction(slots[-1]["end_sample"], slots[-1]["sample_rate"])
    delta = abs(video - audio)
    return {"video_duration_sec": float(video), "audio_duration_sec": float(audio),
            "diff_sec": float(delta), "within_tolerance": delta <= Fraction(1, 2*fps)}


def verify_planned_static_drift(manifest, slots):
    if "drift_guard" not in manifest:
        return
    expected = planned_static_drift(slots)
    actual = _record(manifest["drift_guard"])
    if (actual.get("basis") != "planned_approved_frame_clock_not_rendered"
            or actual.get("within_tolerance") is not expected["within_tolerance"]
            or any(type(actual.get(k)) not in (int, float)
                   or not math.isclose(actual[k], expected[k], rel_tol=0, abs_tol=1e-9)
                   for k in ("video_duration_sec", "audio_duration_sec", "diff_sec"))):
        raise ValueError("static drift_guard conflicts with approved frame clock; do not retime source")


def reviewed_layout(notes, slot, job):
    """Compile reviewed crops without treating visual acceptance as a release."""
    sid = slot["scene_id"]
    group = notes["hold_composition_proposals_v34"]
    spec = group["scenes"][sid]
    layers = spec["layers"]
    frame = group["static_overlay"]
    src = job["source"]
    archive = notes["archive"]["112r.jpg"] if sid == "V06-021" else None
    # Bind both crops and destinations to the reviewed source fingerprints.
    pins = {
        "V03-011": "0e52dcf39028f42611da4b63dc254226f06074ff73ce536471acafe1ad3c138c",
        "V06-021": "d0b38ce005124304325048c832156d206a1a2ddbd3264c253543055d83ca4e3b",
    }
    payload = [sid, job["operation"], layers, frame, src["path"], archive]
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    name = "Histoviva_Master_Frame.png"
    # The UHD title strips have a separate digest including their scaled coordinates.
    if sid == "V06-021" and digest == "72832e3e247e11667505a4a38acd1f1768208c5c3475cdd7b1e9a023db79b1a8":
        pins[sid] = digest
    if (digest != pins[sid] or frame != notes["brand"]["files"][name]
            or group["canvas"] != [3840, 2160] or group["background"] != "#222222"
            or group["fit"] != "contain_top_left" or spec["status"] != "USER_ACCEPTED_VISUAL_ONLY"
            or spec["frame_count"] != slot["frame_count"] or job["frame_required"] is not True
            or any(z["end_frame_exclusive"] != slot["frame_count"] for z in layers)):
        raise ValueError("reviewed layout, frame or timing mismatch")
    primary = layers[1 if archive else 0]
    if (primary["drive_id"], primary["sha256"]) != (src["drive_id"], src["sha256"]):
        raise ValueError("reviewed JPG binding mismatch")
    cfg = {"source": dict(src, file_name=Path(src["path"]).name),
           "layers": layers, "frames": slot["frame_count"]}
    if "layout_motion" in spec:
        expected = ({"mode": "reveal", "fade_frames": 12, "curve": "smoothstep"} if archive else
                    {"mode": "macro", "last_motion_frame": 145, "end_zoom": 1.03, "curve": "smoothstep"})
        if spec["layout_motion"] != expected:
            raise ValueError("unexpected reviewed motion or timing")
        cfg["layout_motion"] = expected
    elif spec.get("motion_approved") is True:
        raise ValueError("missing reviewed motion")
    if archive:
        cfg["archive"] = dict(archive, file_name=Path(archive["path"]).name, sha256=layers[0]["sha256"])
    return {"kind": "reviewed_layout", "config": cfg, "brand": {name: frame}}


def programmatic_plan(manifest, entries, slots, *, report_only=False):
    """Voynich opt-in, fail closed. Historical receipts are never executable assets.
    Report mode validates every slot without opening media or enabling production.
    """
    notes = manifest["production_notes"]
    policy = _record(notes.get("programmatic_policy"))
    registry = notes["editorial_by_scene"]
    if (policy.get("mode") != PROGRAMMATIC_POLICY or policy.get("hyperframes") != "BLOCKED"
            or policy.get("fps") != 30 or policy.get("resolution") != [3840, 2160]
            or policy.get("cpu_only") is not True or policy.get("free_only") is not True):
        raise ValueError("invalid static-only policy")
    brand = _record(notes.get("brand"))
    original_mov = _record(_record(brand.get("files")).get("Histoviva_Golden_Subscribe_4K.mov"))
    if (policy.get("branding_video_exception") != original_mov
            or Path(str(original_mov.get("path", ""))).name != "Histoviva_Golden_Subscribe_4K.mov"
            or not re.fullmatch(r"[0-9a-f]{64}", str(original_mov.get("sha256", "")))):
        raise ValueError("original Golden Subscribe exception required")
    if len(entries) != len(slots):
        raise ValueError("static-only slot count mismatch")
    verify_planned_static_drift(manifest, slots)
    planned, report = [], {}
    for row, slot in zip(entries, slots):
        sid = slot["scene_id"]
        ed = registry[sid]
        job = _record(ed.get("programmatic_instruction"))
        reason = []
        selected = _entry_asset(row)
        source = _record(job.get("source"))
        # Reject every alternate input alias, even if file_name has precedence.
        if (not isinstance(selected, str) or Path(selected).suffix.lower() not in (".jpg", ".jpeg", ".png")
                or any(x and x != selected for x in (row.get("video_file"),
                    _record(row.get("assets")).get("video_file"), _record(row.get("assets")).get("image_reference")))
                or "hyperframes" in row or any(k.startswith("_approved_") for k in row)
                or row.get("cta_config")):
            reason.append("only the selected static JPG/PNG is allowed; no video aliases, runtime or synthetic CTA")
        if (job.get("scene_id") != sid or source.get("path") != selected
                or any(job.get(k) != slot[k] for k in ("start_sample", "end_sample", "frame_count"))
                or job.get("frame_required") is not ed.get("frame_required")
                or row.get("scene_id") != sid):
            reason.append("instruction identity, source, frame or boundary mismatch")
        if (row.get("source_audio_enabled") is not False or row.get("brand_identity_visible") is not False
                or any(row.get(k) or _record(row.get("assets")).get(k) for k in
                       ("voiceover_file", "audio_file", "ambient_audio"))
                or any(row.get(k) for k in ("text_overlay", "lower_third", "location", "date_era"))):
            reason.append("continuous master and scene-local composition only")
        if job.get("status") != "approved":
            blockers=job.get("blockers")
            reason.extend(blockers if isinstance(blockers,list) and blockers and all(isinstance(b,str) for b in blockers)
                          else ["individual programmatic instructions not approved"])
        elif job.get("blockers"):
            reason.append("approved instruction still declares unresolved blockers")
        if not re.fullmatch(r"[0-9a-f]{64}", str(source.get("sha256", ""))) or source.get("release_allowed") is not True:
            reason.append("static source identity/release not verified")
        if _record(ed.get("register")).get("archive_release_status") == "REQUIRES_ITEM_PROVENANCE_AND_RIGHTS_BEFORE_FINAL_RELEASE":
            reason.append("archive provenance and rights pending")
        compiled = dict(row, _approved_slot=slot, video_duration_mode="freeze")
        op = job.get("operation")
        if sid in ("V03-011", "V06-021") and "hold_composition_proposals_v34" in notes:
            try:
                compiled["_approved_native_recipe"] = reviewed_layout(notes, slot, job)
                compiled["camera_policy"] = "native"
                group = notes["hold_composition_proposals_v34"]
                spec = group["scenes"][sid]
                if spec["active"] is not True or group["release_allowed"] is not True:
                    reason.append("reviewed layout inactive or release pending")
                if spec["review_pending"]:
                    reason.append("reviewed layout editorial review pending")
                if spec.get("motion_approved") is not True:
                    reason.append("reviewed layout motion approval pending")
                if spec.get("rights_cleared") is not True:
                    reason.append("reviewed layout rights clearance pending")
            except (ValueError, TypeError, KeyError) as exc:
                reason.append("invalid reviewed layout: " + str(exc))
        elif op == "cinematic_camera":
            if ed.get("frame_required") is not False or ed.get("cinematic_without_logo") is not True:
                reason.append("cinematic source must be explicitly unframed")
            if (row.get("camera_movement") != job.get("camera_movement")
                    or row.get("camera_zoom") != job.get("camera_zoom")
                    or row.get("transition") not in ("cut", "none", "hard_cut")):
                reason.append("camera or transition does not match approved instruction")
            try:
                if "camera_zoom" not in row:
                    raise ValueError("explicit camera zoom required")
                cinematic_camera_filter(compiled,3840,2160,30,slot["frame_count"]/30)
            except (ValueError,TypeError) as exc:
                reason.append(str(exc))
            compiled["camera_policy"] = "cinematic"
            if sid in UHD_LAYOUTS or job.get("approved_uhd_layout"):
                try:
                    compiled["_approved_reconstruction_label"] = approved_uhd_layout(notes, slot, job)
                    if notes["camera_alternatives_v46"].get("release_allowed") is not True:
                        reason.append("UHD layout editorial release pending")
                except (KeyError, TypeError, ValueError) as exc:
                    reason.append("invalid UHD layout: " + str(exc))
            elif "reconstruction_label" in job:
                try:
                    compiled["_approved_reconstruction_label"] = reconstruction_label(job, slot, brand)
                    if job["reconstruction_label"].get("approved") is not True:
                        reason.append("reconstruction label approval pending")
                except (KeyError, TypeError, ValueError) as exc:
                    reason.append("invalid reconstruction label: " + str(exc))
        elif op in ("evidence", "infographic", "map"):
            try:
                if op != _record(ed.get("motion")).get("mode"):
                    raise ValueError("operation differs from registered recipe")
                if report_only:
                    approved_native_recipe(manifest, ed, slot, row, report_only=True)
                else:
                    compiled["_approved_native_recipe"] = approved_native_recipe(manifest, ed, slot, row)
                    compiled["camera_policy"] = "native"
            except (ValueError,TypeError,KeyError) as exc:
                reason.append(str(exc))
        elif op == "parallax":
            try:
                compiled["_approved_native_recipe"] = approved_parallax(ed,slot,row,job)
                compiled["camera_policy"] = "native"
            except (ValueError,TypeError,KeyError) as exc:
                reason.append(str(exc))
        elif op in ("framed_layers","branding"):
            try:
                recipe=approved_static_layers(manifest, ed, slot, row, job)
                if recipe["kind"] == "scan_layout" and job.get("scan_layout_approved") is not True:
                    reason.append("archive layout pending visual approval")
                if recipe["kind"] == "diagram_focus" and job.get("diagram_focus_approved") is not True:
                    reason.append("diagram focus pending visual approval")
                if op=="branding":
                    recipe["config"]["subscribe"]=approved_subscribe(brand,slot,job)
                compiled["_approved_native_recipe"] = recipe
                compiled["camera_policy"] = "native"
            except (ValueError,TypeError,KeyError) as exc:
                reason.append(str(exc))
        else:
            reason.append("individual executable recipe missing or unsupported: " + str(op))
        if sid == brand.get("subscribe_scene"):
            if op!="branding" or "subscribe" not in _record(_record(compiled.get("_approved_native_recipe")).get("config")):
                reason.append("Golden Subscribe timing/composition unresolved; original MOV remains reserved")
        elif op=="branding":
            reason.append("Golden Subscribe is reserved for its original designated scene")
        if reason:
            report[sid] = list(dict.fromkeys(reason))
        compiled["_approved_static_source"] = source
        planned.append(compiled)
    if report_only:
        return report
    if notes.get("production_ready") is not True:
        raise ValueError("[STATIC SOURCES] production_ready=false")
    if report:
        raise ValueError("[STATIC SOURCES] Unsupported or unapproved instructions:\n" +
                         "\n".join(f"{sid}: {'; '.join(r)}" for sid,r in report.items()))
    return planned


def approved_parallax(ed, slot, row, job):
    from hyperframes.motion import read_motion
    if (ed.get("frame_required") is not False or ed.get("cinematic_without_logo") is not True
            or row.get("camera_movement") not in ("static","none")
            or row.get("transition") not in ("cut","none","hard_cut")):
        raise ValueError("parallax requires unframed composition with explicit independent layers")
    cfg=read_motion(job.get("parallax"),slot["frame_count"])
    paths=job.get("layer_paths")
    if (not isinstance(paths,list) or len(paths)!=len(cfg["layers"])
            or paths[0]!=job["source"]["path"]
            or any(not isinstance(p,str) or Path(p).name!=x["file_name"] for p,x in zip(paths,cfg["layers"]))):
        raise ValueError("parallax paths must bind exact approved static layers")
    if cfg["layers"][0]["sha256"]!=job["source"]["sha256"]:
        raise ValueError("parallax base hash differs from approved source")
    return {"kind":"parallax","config":cfg,"paths":paths}


def native_parallax_frame(images, config, n):
    from PIL import Image
    canvas=Image.new("RGBA",(3840,2160),"#222222")
    for im,layer in zip(images,config["layers"]):
        keys=layer["keyframes"]
        a,b=next(((a,b) for a,b in zip(keys,keys[1:]) if a[0]<=n<=b[0]))
        t=(1-math.cos(math.pi*(n-a[0])/(b[0]-a[0])))/2
        x,y,z,opacity=(a[i]+(b[i]-a[i])*t for i in range(1,5))
        w,h=round(3840*z),round(2160*z)
        # Resample only existing source pixels; full foreground alpha retained.
        raster=im.resize((w,h),Image.Resampling.LANCZOS)
        if opacity<1:
            raster.putalpha(raster.getchannel("A").point(lambda v:round(v*opacity)))
        canvas.alpha_composite(raster,(round((3840-w)/2+x*3840),round((2160-h)/2+y*2160)))
    return canvas.convert("RGB")


def approved_subscribe(brand,slot,job):
    """Explicit approved excerpt of the original alpha MOV; never retime the scene."""
    if slot["scene_id"]!=brand.get("subscribe_scene"):
        raise ValueError("Golden Subscribe is reserved for its original designated scene")
    binding=_record(_record(brand.get("files")).get("Histoviva_Golden_Subscribe_4K.mov"))
    cfg=job.get("subscribe")
    if (not isinstance(cfg,dict) or set(cfg)!={"source_start_frame","start_frame","frame_count","box"}
            or brand.get("subscribe_timing_unresolved") is not False):
        raise ValueError("Golden Subscribe explicit trim, timing and placement approval required")
    a,b,n=(cfg[k] for k in ("source_start_frame","start_frame","frame_count"))
    box=cfg["box"]
    if (any(type(v) is not int for v in (a,b,n)) or not 0<=a or not 0<=b or n<=0
            or b+n>slot["frame_count"] or a+n>brand.get("subscribe_source_seconds",0)*30
            or not isinstance(box,list) or len(box)!=4 or any(type(v) is not int for v in box)):
        raise ValueError("Golden Subscribe window conflicts with exact slot")
    x,y,w,h=box
    if x<185 or y<300 or w<=0 or h<=0 or x+w>3655 or y+h>2005:
        raise ValueError("Golden Subscribe placement overlaps fixed branding")
    return {**cfg,"binding":binding}


def approved_static_layers(manifest, ed, slot, row, job):
    """Explicit clean base with timed original PNG overlays; no flattening or inferred masks."""
    if "scan_layout" in job:
        spec = job["scan_layout"]
        pins = {
            "V02-072": "05333b6b073f2604e4056745bee6da8cc4e6dce98d1ab67fea810dd0ee302a3c",
            "V03-031": "dbaa359889f13050df2e5218b5f1cd2bb97e8abae90a422a089387320c772dfd",
            "V03-032": "93195b1ba8a122b2d586f1b6b200866112ac89f5184a4d32f231625f30f3eb5d",
            "V06-072": "f98e47cae5b0eac5b39b0811193eaf05d2533277794b899c3ad413b5a68bb892",
            "V06-062": "25143f0c45c4b6e2eb5ed6f98b823e36e797f4fb46d5f33570190920cdbcb84d",
            "V06-092": "0b0217ba50641688fe53b414d6ce6e2492c2f973ca4582c179f3f7cb08edc3b3",
            "V06-131": "1eca91379e975af7770143454d45d08b587f9348c01624d82f256d23641a10ff",
            "V07-022": "260be422df11eb58cb90fcc6a29e78b8a23f407404844b9be7bd78e501d213a8",
            "V07-032": "05e19e2724a351eba66319f02e604404df4ccc6f26d0be6d1f3b049802cf9c71",
            "V07-061": "625334a4057ce6a8cd58c32b8abe4b4bf57f674d42077913fe17b88374b9c1bc",
            "V05-091": "b52fd51f4684aa75d26e7b1ca46ef3619b9bae7d4e8f1862733dd22219a1a9ac",
            "V04-102": "0588613a6c3a28f9685bc7240e96d81f128e2c37aa9bb693f68c292b692a696d",
            "V05-081": "3a1a79e90df198ae7bd46efc1b6b778590a908572810e18e9fcd45db6fe6160b",
            "V05-082": "53c961deb7f18abd1fb416fcb54ed35a6dded2845c143b2623dda45076d65e22",
            "V04-021": "8317f68ee20740a094fa6139a9c51a9b02c22387f032c5b46912cda6d52a722d",
            "V01-012": "0bb94d308a9d308fb53eb185710a99f914fa6b10c12b20505db94fbb2747cdc3",
            "V02-082": "cb79a9d88680f7cea2dd76f0a2464df88906bb0189049667482032abd2e67b51",
            "V05-071": "02b44f8e655f5e22baa2f966e120cef0379139580ca3a26482dd59a95e72c86d",
            "V04-051": "c9daafd56ed696464757bf63eb27ab72af006e03234af023b32243face98dce7",
            "V05-011": "d3dc090d8191f2ed5a5dd509943efe2db56dc5f476acb4feda8393e3dc775ec5",
            "V05-022": "de59179dd06de054bbd9e3d9e4a08272028d736571572aabf229aebff0aa86e3",
            "V05-041": "e6582eb09c606812dd82f2cfd45e13cb582b57825dddfb1be1ca261d930a6b3a",
            "V05-051": "34670f27b2f26962df4f6ad84e368350c5603b36dc9e6d1b3289db524740baf5",
            "V05-072": "8bf8426347df6005236004a774b849d65ca026d5722feff14ae22b5a366ccbbd",
            "V05-092": "07958094a76b2e5591a208e43de04a95cdfe829fd258d802bf7ba8bebc9e353a",
            "V05-101": "beb15562af0c7fca186c7ec84c4126a2b9f03fc4a2dcb0a97b996e64c9e57bec",
            "V05-102": "d7f146555b18d375ed1513a2085fe37aa18948cb58ce6bad5049c96cfd5f7a0d",
            "V06-111": "a0ff63bebf548188fda3f6be26cf72cef4302dc5b37e78ad86ced07b26b32e27",
            "V07-011": "f5c46b92e9d35178ead38c474d0a5695b7e01fa66dc0f784decc812b75fe6180",
            "V07-012": "3662589dfbebd4a36b8aba6d4ec4485f32e197fe108bfacf2391b3ee6f3ae76c",
        }
        src = job["source"]
        digest = hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if (digest != pins.get(slot["scene_id"]) or spec["frames"] != slot["frame_count"]
                or spec["source_sha256"] != src["sha256"] or job["operation"] != "framed_layers"
                or ed.get("frame_required") is not True or row.get("camera_movement") != "static"
                or row.get("transition") != "cut" or job.get("layers")
                or any(k in job for k in ("diagram_focus","base_motion","embedded_final","subscribe","card_focus"))):
            raise ValueError("archive layout mismatch")
        if spec["mode"] == "dated_panel":
            from hyperframes.infographic import read_infographic
            read_infographic(spec["timeline"], spec["frames"])
        if spec["mode"] in ("evidence_crop", "archive_detail"):
            from hyperframes.evidence import read_evidence, pixel_box
            ref = spec["scans"][0]
            cfg = spec["evidence"]
            read_evidence(cfg, spec["frames"])
            box = pixel_box(cfg["items"][0]["region"], *ref["size"])
            if ((spec["mode"] == "evidence_crop" and job.get("scan_layout_approved") is not True) or list(box) != spec["crop"]
                    or cfg["source"]["sha256"] != ref["sha256"]
                    or cfg["source"]["file_name"] != ref["file_name"]
                    or box[2]-box[0] < 1475 or ref["size"][1] < 1500):
                raise ValueError("unapproved or undersized Evidence crop")
        return {"kind":"scan_layout", "brand":native_brand_bindings(manifest),
                "config":{"scan":spec, "source":{"file_name":Path(src["path"]).name,
                                                "sha256":src["sha256"]}}}
    if "diagram_focus" in job:
        spec = job["diagram_focus"]
        pins = {
            "V07-021": "52182f2e775f6f01fe53264ade05106c0e7005ded2b001384c58500f2485c806",
            "V03-022": "43d4c06add948e77856061a5e09b2a53b1b9867b82e71d2814488bdd86c563ca",
            "V03-072": "c72df679e9468bb2f5c6707b57b7ed8d7e661cbb159e3b518759822699271a1c",
            "V01-051": "32bf25496be6e1a662addbe210f4d00441cbb740c9f54fd2952cac35e907348a",
            "V04-052": "bdefb43c9db5d614b689d904dcf9f87dd9d68b470900b5c5f38f09da2623e434",
            "V04-071": "18d61fdcd8e3f600a2b5d1e63db9e9fb4a85171a6a041ef912d70359c82d5cee",
            "V05-032": "6cbe3ff5314c3f2da5889fa8fa666a5ce9ec38baa510db984cd97d0d5fb724ee",
            "V06-012": "6e138b7d8b1e2ad37f0b4099694d1157a33578cfe320cd92d96b701c39b647ee",
            "V06-061": "ca9843d9910ac5ce201ba95a6343f71db9a1c42c8d2db6aa25c2106bdc678880",
            "V06-071": "46f9f6147b4d9eb7e9c4c98cbf3753d8db02d116de3d1eacb49f5447ca72650e",
            "V06-082": "e9f72890ef1fb748c18f500d2c31215d53b1ab78c8eac94ad22d6e1d80d6142c",
            "V06-102": "abdb979dafadb05cc4f654f2a79f7457f3398704a3eddc0a9a525c98ca8355f8",
            "V06-121": "1af7cda5a5c098b0cfc96753964d3bd041990c895bf45b793d14766d3eab5e25",
            "V06-122": "dec63726fba6afa42f875c1cedbfe455a000ad5b4c6e58db75ea3bc02ae7343d",
            "V06-132": "9e890f4161cc8e45491b8b9c5ddd2037c275798e58b3d491a389c97cc050eeba",
            "V07-042": "f343220add7d105787f5800092145e6e74660e3e26f19271ab7860693cad3f10",
            "V01-032": "28f2707c946bb8617d1a960e6e225556224a2317e8eae272ba639299d9423c8d",
            "V01-041": "e78182d9c7d232b9d8a6c471a7a43c7135c77f07217ed22d6ca900766d61a81b",
            "V02-022": "0c2d0d4992ce7cf01b16430f1a1345971b6db1a1ca31c3cff04661bd9176a4ea",
            "V02-062": "0bad55b8a5ca35800400eb471991f8ed241d0a27291d05656c49290ffcfcdbe2",
            "V03-042": "afb7ec637926b9f12439b6a1205904b3e77557b71e92ad42b33837491c52a302",
            "V04-031": "9f4756e0d9faf17ef1b4faca0739ea152acd7ba7cc6968a5e10eb63059080340",
            "V04-042": "c5d564e42d49be3f5c254ca15155460a72c8bdb808d278c0f5898d3a3eb84874",
            "V06-042": "e43cb6c535b9375fe5b52605d308a32d2dd92d1cf0b0257a514205c55c860c7f",
            "V06-051": "f4526881975287b8b2bd093f3056a76e07d9bf42366e8897619d81fba198b8c8",
            "V06-052": "9ee466a6522b55ce68c2b1765f2cb9198bce268dae327e05822e4f5b15c4a1ca",
            "V06-091": "355674f75f2b062414fbd367b74e9c12077299523047ffe204ff68e7dbd83f39",
            "V06-112": "6a4996a96e660a4c6bc66ac307b6e960040eba65d5a22abbe145eccb9a8d6a14",
            "V07-062": "729042a5d8cac911a907a8889ab091b2dc482ba83aa3b8b94c47494c3a837e47",
            "V03-061": "a38fde7f4f5882fd4f83c2c897d0cb6eace564a046b4164cadf9a13a234f97dc",
            "V03-082": "2ca91f32a8152d7f592a2fd4fdf77237807cecfd79bd55e10ab5d35ac781a02d",
            "V04-041": "ef6bbedfe868a25442c730da45199283f57e4425fb8535ff7f9f170f0e9f842d",
            "V04-062": "0b6e3fc90d0d62caff34a81f073b4f061918a9469c91299c680d24490844b8e9",
            "V04-082": "e365312a3c6ba5b3ecaed6b982a23f825d913af7edc51f34d88c7f3e8c4bcafc",
            "V04-091": "2604b92f63c4ebe7602adbca89a10b489fe1448cdce32fe08a7e9b22ac3cbc67",
            "V04-101": "aa9d708c8494b7362715a68e1a0ed3398e5821e22e4d8b39e90a426c766f66c3",
            "V06-022": "69bfbe28761e0703a8cd49f921cf1423f3e897e45175ee9938d893eea8ecb8d2",
            "V06-032": "331329b94a57b1b9c12a4ab815605f433e5a1978c987918eb486b14b88e04d17",
        }
        src = job["source"]
        digest = hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if (digest != pins.get(slot["scene_id"]) or spec["frames"] != slot["frame_count"]
                or spec["source_sha256"] != src["sha256"] or job["operation"] != "framed_layers"
                or ed.get("frame_required") is not True or row.get("camera_movement") != "static"
                or row.get("transition") != "cut" or job.get("layers")
                or any(k in job for k in ("base_motion", "embedded_final", "subscribe", "card_focus"))):
            raise ValueError("diagram profile mismatch")
        return {"kind":"diagram_focus", "brand":native_brand_bindings(manifest),
                "config":{"diagram":spec, "source":{"file_name":Path(src["path"]).name,
                                                   "sha256":src["sha256"]}}}
    if "embedded_final" in job:
        spec=_record(job["embedded_final"])
        mode=spec.get("mode")
        src=job["source"]
        expected={"folio_fade":255,"full_subscribe":300,"clean_end":128}
        sub=mode=="full_subscribe"
        if (not isinstance(mode,str) or mode not in expected or slot["frame_count"]!=expected[mode]
                or spec.get("source_sha256")!=src["sha256"] or spec.get("scene_id")!=slot["scene_id"]
                or spec.get("approved_by")!="user" or ed.get("frame_required") is not True
                or job.get("operation")!=("branding" if sub else "framed_layers")
                or job.get("clean_unframed_base") is not False or job.get("layers")!=[]
                or any(k in job for k in ("card_focus","split_pan","base_motion"))
                or row.get("camera_movement")!="static" or row.get("transition")!="cut"
                or row.get("transition_duration")!=0 or ("subscribe" in job)!=sub):
            raise ValueError("invalid embedded finale")
        if sub:
            brand=manifest["production_notes"]["brand"]
            decision=_record(brand.get("subscribe_decision"))
            anchor=decision.get("anchor_sample")
            if (decision.get("scene_id")!=slot["scene_id"] or decision.get("audio") is not False
                    or decision.get("approved_by")!="user" or type(anchor)!=int
                    or _nearest(anchor*30,slot["sample_rate"])!=slot["frame_start"]+150
                    or slot["end_sample"]-anchor!=5*slot["sample_rate"]):
                raise ValueError("invalid subscribe speech anchor")
        if sub and job["subscribe"]!={"start_frame":150,"source_start_frame":0,
                "frame_count":150,"box":[677,300,2760,1553]}:
            raise ValueError("unverified subscribe placement")
        if mode=="folio_fade" and (spec.get("hold_frames"),spec.get("fade_frames"))!=(165,90):
            raise ValueError("invalid folio fade")
        return {"kind":"framed_layers","brand":{},"config":{"embedded_final":mode,
                "frames":expected[mode],"layers":[],"source":{"file_name":Path(src["path"]).name,
                "sha256":src["sha256"]}}}
    if "card_focus" in job:
        spec=_record(job["card_focus"])
        src=job["source"]
        size=spec.get("size")
        boxes=spec.get("boxes")
        external=spec.get("embedded_brand") is False
        checklist=spec.get("layout")=="checklist"
        pairs=spec.get("layout")=="symbol_pairs"
        compact=spec.get("layout")=="compact_panels"
        captioned=(compact or spec.get("layout")=="captioned_panels"
                   or (pairs and "captions" in spec))
        if captioned:
            texts=spec.get("captions")
            heading=spec.get("heading")
            if compact:
                if size!=[2688,1512] or boxes!=[[616,454,966,1058],[1168,454,1519,1058],[1721,454,2072,1058]]:
                    raise ValueError("invalid compact panel geometry")
            elif not pairs and (size!=[2752,1536] or boxes!=[[x,178,x+700,1218] for x in (150,1026,1902)]):
                raise ValueError("invalid captioned panel geometry")
            if (not external or not isinstance(texts,list) or len(texts)!=(2 if pairs else 3)
                    or any(not isinstance(t,str) or not t.strip() or "\n" in t for t in texts+[heading])
                    or (compact and any(len(t.split(" "))!=2 for t in texts))
                    or "; ".join(texts+[heading])+"." not in job.get("individual_instruction","")):
                raise ValueError("unverified panel layout or captions")
        elif "captions" in spec or "heading" in spec:
            raise ValueError("unexpected panel text")
        if pairs and (not external or size!=[2688,1512]):
            raise ValueError("symbol pairs require the unframed template")
        if checklist and (external or size!=[2752,1536]):
            raise ValueError("checklist requires the embedded template")
        if (job.get("operation")!="framed_layers" or job.get("layers")!=[]
                or any(k in job for k in ("split_pan","base_motion","subscribe"))
                or job.get("clean_unframed_base") is not external or ed.get("frame_required") is not True
                or row.get("camera_movement")!="static" or row.get("transition")!="cut"
                or type(spec.get("embedded_brand")) is not bool or spec.get("frames")!=slot["frame_count"]
                or slot["frame_count"]<100 or spec.get("source_sha256")!=src["sha256"]
                or not re.fullmatch(r"[0-9a-f]{64}",str(src["sha256"]))
                or not isinstance(size,list) or len(size)!=2 or any(type(v)!=int or v<=0 for v in size)
                or not isinstance(boxes,list) or len(boxes)!=(5 if checklist else 3 if external else 4)):
            raise ValueError("invalid embedded card focus")
        w,h=size
        previous=0
        for index,box in enumerate(boxes):
            if (not isinstance(box,list) or len(box)!=4 or any(type(v)!=int for v in box)
                    or not max(0 if checklist or pairs else previous,w*.04)<=box[0]<box[2]<=w*.96
                    or not h*(.10 if pairs or captioned else .25 if external else .35)<=box[1]<box[3]<=h*.9):
                raise ValueError("unsafe card focus bounds")
            if pairs:
                top=160+396*index
                if not (box[0]==230 and box[2]==2458 and top<=box[1]<box[3]<=top+390):
                    raise ValueError("unsafe symbol pair bounds")
            if checklist:
                # Protect checkbox column, header, footer and adjacent criteria.
                top=530+137*index
                if not (770<=box[0]<box[2]<=2180 and top<=box[1]<box[3]<=top+120):
                    raise ValueError("focus outside checklist text row")
            previous=box[2]
        config={"source":{"file_name":Path(src["path"]).name,"sha256":src["sha256"]},
                "size":size,"boxes":boxes,"frames":slot["frame_count"]}
        if "speech_sync" in spec:
            sync=_record(spec["speech_sync"])
            marks=sync.get("sample_ranges")
            master=manifest["production_notes"]["master_wav"]
            rate=slot["sample_rate"]
            embedded=spec.get("layout") in ("cards","checklist")
            inactive=sync.get("inactive_panels",[])
            if (not isinstance(inactive,list) or (inactive and not checklist)
                    or (embedded and (spec.get("brand_d") is not True or external))
                    or (not embedded and spec.get("layout") not in ("captioned_panels","compact_panels","symbol_pairs"))
                    or rate!=master["sample_rate"]
                    or sync.get("master_sha256")!=master["sha256"]
                    or not isinstance(marks,list) or not marks or len(marks)+len(inactive)!=len(boxes)):
                raise ValueError("invalid panel speech binding")
            windows=[]
            cursor=slot["start_sample"]
            # Quantize absolute sample positions once, then subtract the slot origin.
            for mark in marks:
                if (not isinstance(mark,list) or len(mark)!=2 or any(type(v)!=int for v in mark)
                        or not cursor<=mark[0]<mark[1]<=slot["end_sample"]):
                    raise ValueError("invalid panel speech samples")
                start,end=(_nearest(v*30,rate)-slot["frame_start"] for v in mark)
                if not 0<=start<end<=slot["frame_count"]:
                    raise ValueError("invalid panel speech frames")
                windows.append((start,end))
                cursor=mark[1]
            # Map chronological speech cues to the original fixed visual regions.
            order=sync.get("panel_order",list(range(1,len(boxes)+1)))
            if (not isinstance(order,list) or len(order)!=len(windows)
                    or any(type(k)!=int for k in order+inactive)
                    or sorted(order+inactive)!=list(range(1,len(boxes)+1))):
                raise ValueError("invalid speech panel order")
            # Empty intervals keep explicitly inactive rows visible without emphasis.
            by_panel=[(0,0)]*len(boxes)
            for panel,window in zip(order,windows):
                by_panel[panel-1]=window
            config["speech_windows"]=by_panel
        if "focus_variant" in spec:
            if (spec["focus_variant"]!="B" or not (compact or pairs)
                    or "speech_windows" not in config or not captioned
                    or ed.get("focus_approval")!={"variant":"B","approved_by":"user",
                        "scene_id":slot["scene_id"],"source_sha256":src["sha256"]}):
                raise ValueError("invalid gold focus approval")
            config["gold_focus"]=True
        if "brand_d" in spec:
            decision=_record(ed.get("branding_decision"))
            name="Histoviva_Logo_01_Dark_Gold_Transparent.png"
            binding=native_brand_bindings(manifest)[name]
            if (spec["brand_d"] is not True or external or "typeset" in spec
                    or size!=[2752,1536] or spec.get("layout") not in ("cards","checklist")
                    or decision!={"variant":"D","approved_by":"user","scope":"static_branding",
                                  "layout":spec["layout"],"source_sha256":src["sha256"],
                                  "logo_sha256":binding["sha256"],"scene_id":slot["scene_id"]}):
                raise ValueError("unapproved embedded branding change")
            config["brand_d"]=spec["layout"]
            return {"kind":"card_focus","config":config,"brand":{name:binding}}
        if "typeset" in spec:
            layout=_record(spec["typeset"])
            items=layout.get("items")
            keys={"title","section","items"}
            if checklist:
                keys.add("footer")
            if (external or size!=[2752,1536] or set(layout)!=keys
                    or spec.get("layout") not in ("checklist","cards")
                    or not isinstance(items,list) or len(items)!=len(boxes)
                    or (not checklist and any(not isinstance(item,list) or len(item) not in (2,3)
                                               for item in items))):
                raise ValueError("invalid typeset layout")
            lines=[layout[k] for k in keys-{"items"}]
            lines.extend(items if checklist else [v for item in items for v in item])
            if any(not isinstance(v,str) or not v.strip() or not v.isprintable() for v in lines):
                raise ValueError("invalid typeset copy")
            config.update(typeset=layout,checklist=checklist)
            return {"kind":"branded_focus","config":config,"brand":native_brand_bindings(manifest)}
        if external:
            config["symbol_pairs"]=pairs
            brand=native_brand_bindings(manifest)
            if captioned:
                config.update(captions=texts,heading=heading,compact=compact)
            else:
                brand.pop("Raleway_700Bold.ttf")
            return {"kind":"panel_focus","config":config,"brand":brand}
        return {"kind":"card_focus","config":config}
    split="split_pan" in job
    if split:
        spec=job["split_pan"]
        if (job.get("operation")!="framed_layers" or job.get("layers")!=[]
                or "subscribe" in job or "base_motion" in job
                or job.get("clean_unframed_base") is not False
                or not isinstance(spec,dict) or spec!={"fixed_band":[1856,1984],"offset_px":48,
                    "source_sha256":job["source"]["sha256"],"external_frame_absent":True}
                or spec["external_frame_absent"] is not True or slot["frame_count"]<2
                or not re.fullmatch(r"[0-9a-f]{64}",str(spec["source_sha256"]))):
            raise ValueError("invalid fixed-divider pan")
    if ed.get("frame_required") is not True or (not split and job.get("clean_unframed_base") is not True):
        raise ValueError("clean unframed base required; never overlay onto a baked frame")
    if row.get("camera_movement") not in ("static", "none") or row.get("transition") not in ("cut","none","hard_cut"):
        raise ValueError("fixed brand cannot be transformed")
    layers = job.get("layers")
    if not isinstance(layers,list) or len(layers)>32:
        raise ValueError("explicit PNG layer list required")
    seen=set()
    for x in layers:
        if not isinstance(x,dict) or set(x)!={"path","sha256","start","end"}:
            raise ValueError("invalid original PNG layer")
        if (not isinstance(x["path"],str) or Path(x["path"]).suffix.lower()!=".png"
                or Path(x["path"]).name in ("Histoviva_Master_Frame.png","Histoviva_Logo_01_Dark_Gold_Transparent.png")
                or x["path"] in seen or not re.fullmatch(r"[0-9a-f]{64}",str(x["sha256"]))
                or type(x["start"]) is not int or type(x["end"]) is not int
                or not 0<=x["start"]<x["end"]<=slot["frame_count"]):
            raise ValueError("invalid PNG layer identity or interval")
        seen.add(x["path"])
    source={"file_name":Path(job["source"]["path"]).name,"sha256":job["source"]["sha256"]}
    config={"source":source,"layers":layers}
    if split:
        config["split_pan"]=dict(spec,frames=slot["frame_count"])
    if "base_motion" in job:
        motion=job["base_motion"]
        key="travel_fraction" if _record(motion).get("type")=="pan_within_fit" else "start_scale"
        if (job.get("operation")!="framed_layers" or "subscribe" in job
                or slot["frame_count"]<2 or not isinstance(motion,dict)
                or set(motion)!={"type",key} or motion["type"] not in ("push_in_to_fit","pan_within_fit")
                or type(motion[key]) not in (int,float)
                or not 0 < motion[key] < 1):
            raise ValueError("invalid fixed-brand base motion")
        config["base_motion"]=dict(motion,frames=slot["frame_count"])
    return {"kind":"framed_layers","config":config,
            "brand":native_brand_bindings(manifest)}


def verify_static_source(entry, path):
    from hyperframes.evidence import load_source
    binding=entry.get("_approved_static_source")
    if binding:
        load_source(path,{"file_name":Path(binding["path"]).name,"sha256":binding["sha256"]}).close()


def prepare_approved_motion(manifest, entries, slots):
    """Compile supported existing V8.1 operations. Never activate an unapproved reference recipe.
    A physical receipt binds an already composed clip; working JPGs are not final layouts.
    Return reasons per scene rather than approximating unsupported editorial instructions.
    """
    notes=manifest["production_notes"]
    if "programmatic_policy" in notes or any("programmatic_instruction" in _record(e)
            for e in _record(notes.get("editorial_by_scene")).values()):
        return programmatic_plan(manifest, entries, slots)
    editorial = manifest["production_notes"]["editorial_by_scene"]
    errors, planned = [], []
    for entry, slot in zip(entries, slots):
        sid = slot["scene_id"]
        ed = _record(editorial[sid])
        motion, reg = _record(ed.get("motion")), _record(ed.get("register"))
        receipt = _record(reg.get("render_receipt"))
        mode, status = motion.get("mode"), motion.get("status")
        a = _record(entry.get("assets"))
        reasons = []
        if any(k in entry for k in ("_approved_slot","_approved_asset_sha256","_approved_native_recipe","_approved_static_source")):
            reasons.append("reserved internal renderer field")
        if "hyperframes" in entry:
            reasons.append("HyperFrames BLOCKED")
        if (entry.get("source_audio_enabled") is not False or any(entry.get(k) or a.get(k) for k in
                ("voiceover_file", "audio_file", "ambient_audio"))):
            reasons.append("approved continuous master requires muted source and no per-scene audio")
        if entry.get("cta_config") or entry.get("brand_identity_visible") is not False or any(entry.get(k) for k in
                ("text_overlay", "lower_third", "location", "date_era")):
            reasons.append("additional CTA/branding/text requires verified composition; no duplicate overlays")
        if motion.get("id") != sid or any(motion.get(k) != slot[k] for k in ("start_sample", "end_sample")):
            reasons.append("motion registry differs from approved boundary")
        source = _entry_asset(entry)
        suffix = Path(str(source or "")).suffix.lower()
        camera = entry.get("camera_movement", "static")
        framed = ed.get("frame_required") is not False
        if suffix not in (".jpg", ".jpeg", ".png", ".mp4", ".mov"):
            reasons.append("approved source must be JPG/PNG or existing video")
        if mode not in ("keep", "evidence", "map", "infographic", "motion"):
            reasons.append("unknown Nexus Motion mode: " + str(mode))
        if not receipt and not (mode in ("evidence","infographic") and motion.get("recipe_file")) and status not in ("unchanged", "keep_accepted_existing", "alternate_only_keep_existing_mp4", "keep_existing_reference"):
            reasons.append(f"Nexus Motion {mode}/{status}: {motion.get('reason_ru') or 'no approved executable recipe'}")
        compiled = dict(entry)
        # An existing pre-composed, physically checked MP4 can execute its individual motion
        # as-is, but only when the manifest selects that exact file and the hash matches.
        if receipt:
            try:
                name,sha=_approved_receipt_binding(entry,ed,slot)
                compiled.update(file_name=name,video_file=name,_approved_asset_sha256=sha)
                compiled["assets"]={**a,"video_file":name}
            except ValueError as exc:
                reasons.append(str(exc))
            if camera not in ("static", "none") or entry.get("transition", "cut") not in ("cut", "none", "hard_cut"):
                reasons.append("do not reanimate or alter a physically composed clip")
            compiled["video_duration_mode"] = "native"
        elif mode in ("evidence","infographic") and motion.get("recipe_file"):
            try:
                compiled["_approved_native_recipe"]=approved_native_recipe(manifest,ed,slot,entry)
                compiled["video_duration_mode"]="freeze"
                compiled["camera_policy"]="native"
            except (ValueError,TypeError) as exc:
                reasons.append(f"Nexus Motion {mode}/{status}: {exc}")
        else:
            # Only explicit, native V8.1 fullscreen operations on an identified approved
            # unframed source are executable; never interpret Russian free-form decisions.
            if framed or mode not in ("keep", "map"):
                reasons.append("fixed frame/text, archive or element animation needs a composed approved asset")
            if ed.get("cinematic_without_logo") is not True:
                reasons.append("no explicit unframed composition approval")
            if reg.get("individual_decision_completeness") != "AVAILABLE_APPROVAL_DETAILS_RECORDED":
                reasons.append("individual decision not fully reconstructed")
            if reg.get("working_file_binding_status") != "EXACT_USER_APPROVED_INPUT_MATERIALIZED":
                reasons.append("exact approved source binding incomplete")
            if Path(str(source or "")).name != reg.get("working_file_name"):
                reasons.append("selected source differs from approved working file")
            if mode == "map" and suffix not in (".mp4", ".mov"):
                reasons.append("map requires existing accepted animated video")
            if camera not in ("static", "none"):
                if "camera_zoom" not in entry:
                    reasons.append("explicit approved camera_zoom is required; no default zoom")
                if framed or suffix not in (".jpg", ".jpeg", ".png") or entry.get("camera_policy", "cinematic") != "cinematic":
                    reasons.append("native camera motion only on approved unframed still")
                else:
                    try:
                        cinematic_camera_filter(entry, 3840, 2160, 30, 1)
                    except (ValueError, TypeError) as exc:
                        reasons.append(str(exc))
            if suffix in (".mp4", ".mov") and entry.get("video_duration_mode", "native") not in ("native", "hybrid"):
                reasons.append("video stretch/loop/freeze cannot be inferred from editorial instructions")
            compiled.setdefault("video_duration_mode", "native" if suffix in (".mp4", ".mov") else "freeze")
        if reg.get("archive_release_status") == "REQUIRES_ITEM_PROVENANCE_AND_RIGHTS_BEFORE_FINAL_RELEASE":
            reasons.append("archive provenance and rights still pending")
        if reasons:
            errors.extend(f"{sid}: {r}" for r in reasons)
        compiled["_approved_slot"] = slot
        planned.append(compiled)
    for i,e in enumerate(planned):
        if i and ("_approved_native_recipe" in e or "_approved_asset_sha256" in e):
            if planned[i-1].get("transition","cut") not in ("cut","none","hard_cut"):
                errors.append(f"{e['scene_id']}: incoming transition would alter fixed brand or accepted MP4")
    if errors:
        raise ValueError("[NEXUS MOTION] Unsupported or unapproved instructions:\n" + "\n".join(errors))
    return planned


def approved_concat_text(segments, timings, fps):
    # FFconcat uses integer microseconds. Quantize absolute starts, then subtract,
    # not independently rounded durations, to avoid cumulative timestamp drift.
    lines = []
    for path, t in zip(segments, timings):
        start = _nearest(t["frame_start"] * 1000000, fps)
        end = _nearest(t["frame_end_exclusive"] * 1000000, fps)
        escaped = str(path.resolve()).replace("'", "'\\''")
        lines.append(f"file '{escaped}'\nduration {(end-start)/1000000:.6f}\n")
    return "".join(lines)


def approved_master_command(concat_list, master, output, bitrate, rate, fps):
    # AAC delivery encoding only. Never loudnorm, pad, trim, split, or mix the master.
    return ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
            "-i", str(master), "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "aac", "-b:a", f"{bitrate}k",
            "-movie_timescale", str(rate), "-video_track_timescale", str(fps*1000),
            "-movflags", "+faststart", str(output)]


def validate_approved_output(info, slots, fps):
    last = slots[-1]
    total_frames, samples, rate = (last[k] for k in ("frame_end_exclusive", "end_sample", "sample_rate"))
    if (info.get("video_frames") != total_frames or info.get("audio_sample_rate") != rate
            or info.get("audio_samples") != samples or info.get("audio_start_pts") != 0
            or info.get("video_start_pts") != 0 or info.get("video_duration_exact") != str(Fraction(total_frames, fps))):
        raise ValueError(f"[APPROVED OUTPUT] expected {total_frames} frames and {samples} audio samples; got {info}")


def validate_approved_video_pts(path, frames, fps):
    # Packet PTS validation does not decode or re-encode film frames.
    result = run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                  "-show_packets", "-show_streams", "-show_entries",
                  "packet=pts:stream=time_base", "-of", "json", str(path)], capture=True)
    data = json.loads(result.stdout)
    tick = Fraction(data["streams"][0]["time_base"])
    pts = sorted(int(packet["pts"]) for packet in data["packets"])
    if len(pts) != frames or any(p*tick != Fraction(i, fps) for i, p in enumerate(pts)):
        raise ValueError("[APPROVED OUTPUT] video packet timestamps do not match global frame grid")


def run(cmd, capture=False):
    print(f"{NL}[EXEC]: " + (" ".join(str(c) for c in cmd) if isinstance(cmd, list) else str(cmd)), flush=True)
    if capture:
        return subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return subprocess.run(cmd, check=True)


def try_run(cmd):
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


def probe(path):
    res = run(["ffprobe", "-v", "error", "-print_format", "json",
               "-show_format", "-show_streams", str(path)], capture=True)
    data = json.loads(res.stdout)
    dur = float(data.get("format", {}).get("duration", 0) or 0)
    a = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    try:
        video_duration = float(v.get("duration") or dur)
    except (TypeError, ValueError):
        video_duration = dur
    def stream_duration(stream):
        try:
            value = float((stream or {}).get("duration", "nan"))
            return value if math.isfinite(value) else None
        except (ValueError, TypeError):
            return None
    def exact_duration(stream):
        try:
            return Fraction(stream["time_base"]) * int(stream["duration_ts"])
        except (KeyError, ValueError, TypeError, ZeroDivisionError):
            return None
    audio_exact, video_exact = exact_duration(a or {}), exact_duration(v)
    audio_rate = int((a or {}).get("sample_rate") or 0)
    return {"audio_sample_rate": audio_rate, "audio_samples": int(audio_exact * audio_rate)
            if audio_exact is not None and (audio_exact * audio_rate).denominator == 1 else None,
            "audio_start_pts": (a or {}).get("start_pts"), "video_start_pts": v.get("start_pts"),
            "video_duration_exact": str(video_exact) if video_exact is not None else None,
            "duration": dur, "video_duration": video_duration, "audio_duration": stream_duration(a),
            "video_frames": int(v["nb_frames"]) if str(v.get("nb_frames", "")).isdigit() else None, "has_audio": a is not None, "has_video": bool(v),
            "width": v.get("width"), "height": v.get("height"),
            "fps": v.get("avg_frame_rate"),
            "bit_rate": int(v.get("bit_rate") or (data.get("format") or {}).get("bit_rate") or 0)}


def segment_timing_error(info, frames, fps):
    if info.get("video_frames") != frames:
        return "FRAME_COUNT"
    if info.get("video_duration_exact") != str(Fraction(frames, fps)):
        return "DURATION"
    if info.get("video_start_pts") != 0:
        return "START_PTS"
    return None


def require_segment_timing(info, frames, fps, index):
    reason = segment_timing_error(info, frames, fps)
    if reason:
        raise ValueError(f"exact segment frame validation failed: index={index} reason={reason}")


def segment_is_valid(path, expected=None):
    try:
        info = probe(path)
        if not (info["duration"] > 0 and info["has_audio"] and info["has_video"]):
            return False
        if expected is None:
            return True
        dur, w, h, fps = expected[:4]
        if len(expected) == 5 and segment_timing_error(info, expected[4], fps):
            return False
        num, den = map(int, info["fps"].split("/"))
        return (abs(info["video_duration"] - dur) <= 0.5 / fps
                and (info["video_frames"] is None or info["video_frames"] == round(dur * fps))
                and info["audio_duration"] is not None and abs(info["audio_duration"] - dur) <= 1 / fps
                and (info["width"], info["height"]) == (w, h)
                and den > 0 and abs(num / den - fps) < 0.05)
    except Exception:
        return False


def fmt_clock(sec):
    s = int(round(max(0.0, sec)))
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    return f"{h}:{m:02d}:{ss:02d}" if h else f"{m}:{ss:02d}"


def fmt_srt(sec):
    ms = int(round(max(0.0, sec) * 1000))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


DRIVE_INDEX = {}

def resolve_asset(name, assets_dir, folder_id):
    clean = str(name or "").strip()
    if not clean:
        return None
    relative = Path(clean)
    if relative.is_absolute() or ".." in relative.parts or "\\" in clean:
        raise ValueError("Unsafe asset path: " + clean)
    for c in (Path(assets_dir) / clean, Path(clean)):
        if c.is_file():
            return c
    ad = Path(assets_dir)
    local = [f for f in ad.rglob("*") if f.is_file() and
             (f.relative_to(ad).as_posix().casefold() == clean.casefold()
              if "/" in clean else f.name.casefold() == clean.casefold())]
    if len(local) > 1:
        raise ValueError("Ambiguous local asset: " + clean)
    if local:
        return local[0]
    if folder_id:
        root = ["--drive-root-folder-id", folder_id]
        if folder_id not in DRIVE_INDEX:
            result = subprocess.run(["rclone", "lsjson", "gdrive:", "--recursive", "--files-only"] + root,
                                    check=True, capture_output=True, text=True)
            DRIVE_INDEX[folder_id] = [x["Path"] for x in json.loads(result.stdout)]
        paths = DRIVE_INDEX[folder_id]
        matches = [p for p in paths if (p.casefold() == clean.casefold()
                   if "/" in clean else Path(p).name.casefold() == clean.casefold())]
        if len(matches) > 1:
            raise ValueError("Ambiguous Drive asset: " + clean + " -> " + ", ".join(matches))
        if matches:
            dst = ad / clean
            dst.parent.mkdir(parents=True, exist_ok=True)
            partial = dst.with_name(dst.name + ".partial")
            try:
                if try_run(["rclone", "copyto", "gdrive:" + matches[0], str(partial)] + root):
                    if partial.is_file():
                        os.replace(partial, dst)
                        print(f"[DOWNLOAD] {clean} <- Google Drive ({matches[0]})", flush=True)
                        return dst
            finally:
                partial.unlink(missing_ok=True)
    return None


def verify_assets(entries, assets_dir, folder_id, lt_cfg, sentence_pad, strict=False, fps=24):
    report = {"status": "FAIL", "scenes": [], "errors": [], "warnings": [],
              "planned_duration_sec": 0.0, "estimated_effective_duration_sec": None}
    errors = report["errors"]
    cache = {}
    def check(name, kind, required=True):
        if not name:
            if required:
                errors.append(f"Missing {kind} reference")
            return None
        key = (str(name), kind)
        if key in cache:
            return cache[key]
        try:
            path = resolve_asset(name, assets_dir, folder_id)
            if path is None:
                raise ValueError("file not found")
            if kind == "emblem":
                from PIL import Image
                with Image.open(path) as im:
                    im.verify()
                info = {"file": str(name)}
            else:
                info = probe(path)
                if not info["has_video" if kind == "video" else "has_audio"]:
                    raise ValueError("required stream missing")
                if kind != "video" or path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
                    if not math.isfinite(info["duration"]) or info["duration"] <= 0:
                        raise ValueError("invalid media duration")
                info["file"] = str(name)
                info["path"] = str(path.resolve())
            cache[key] = info
            return info
        except Exception as exc:
            errors.append(f"{kind}: {name}: {exc}")
            cache[key] = None
            return None
    effective = 0.0
    seen_video = {}
    for i, e in enumerate(entries, 1):
        assets = e.get("assets") or {}
        video = check(e.get("file_name") or e.get("video_file") or assets.get("video_file") or assets.get("image_reference"), "video")
        voice_name = e.get("voiceover_file") or e.get("audio_file") or assets.get("voiceover_file")
        voice = check(voice_name, "voice", False)
        ambient = e.get("ambient_audio") or assets.get("ambient_audio")
        if isinstance(ambient, dict):
            ambient = ambient.get("file_name")
        ambient_info = check(ambient, "ambient", False)
        planned = float(e.get("duration_sec") or e.get("duration") or (video or {}).get("duration") or 6)
        duration = planned
        sync = {}
        if video:
            try:
                verify_static_source(e,Path(video["path"]))
                fingerprint = file_fingerprint(video["path"])["sha256"]
                if fingerprint in seen_video and e.get("allow_video_reuse") is not True and "_approved_native_recipe" not in e:
                    errors.append(f"Scene {i}: duplicate video content from scene {seen_video[fingerprint]}")
                seen_video.setdefault(fingerprint, i)
                duration, sync = scene_timing(e, Path(video["path"]), Path(voice["path"]) if voice else None, sentence_pad, fps)
                sync["camera_policy"] = camera_policy(e, video["path"])
                if "_approved_native_recipe" in e:
                    native_recipe_assets(e["_approved_native_recipe"],Path(video["path"]),assets_dir,folder_id)
                if sync.get("extension_sec", 0) > 0:
                    warning = f"Scene {i} ({video['file']}): {sync['extension_strategy']} +{sync['extension_sec']:.3f}s"
                    report["warnings"].append(warning)
                    print("[SYNC EXTENSION] " + warning, flush=True)
            except Exception as exc:
                errors.append(f"Scene {i}: {exc}")
        report["planned_duration_sec"] += planned
        effective += duration
        report["scenes"].append({"scene_index": i, "scene_id": e.get("scene_id"), "video": video,
                                 "voice": voice, "ambient": ambient_info, "planned_duration_sec": planned,
                                 "estimated_duration_sec": duration, "sync": sync})
    if (lt_cfg.get("brand_identity") or {}).get("enabled") or (lt_cfg.get("enabled", True) and any(
            e.get("text_overlay") or e.get("lower_third") or e.get("location") or e.get("date_era") for e in entries)):
        before = len(errors)
        report["emblem"] = check(lt_cfg.get("emblem_path") or "histoviva_emblem_gold_v2.png", "emblem")
        if not strict and len(errors) > before:
            report["warnings"].extend(errors[before:])
            del errors[before:]
    report["status"] = "FAIL" if errors else "PASS"
    if not errors:
        report["estimated_effective_duration_sec"] = round(effective, 3)
    Path("preflight_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if errors:
        for error in errors:
            print("[PREFLIGHT] " + error, file=sys.stderr)
        raise SystemExit(1)
    return effective


def scene_timing(entry, vid_path, voice_path=None, sentence_pad=0.35, fps=24):
    still = vid_path.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".bmp")
    mode = str(entry.get("video_duration_mode") or ("freeze" if still else "hybrid")).lower()
    if mode not in ("native", "hybrid", "stretch", "freeze", "loop"):
        raise ValueError("Unsupported video_duration_mode: " + mode)
    info = probe(vid_path)
    source = info["video_duration"] or info["duration"]
    slot = entry.get("_approved_slot")
    if slot is not None:
        dur = slot["frame_count"] / fps
        if voice_path:
            raise ValueError("approved master cannot be used as scene voiceover")
        sha = entry.get("_approved_asset_sha256")
        if sha and (file_fingerprint(vid_path)["sha256"] != sha or info["video_frames"] != slot["frame_count"]
                    or info["has_audio"] or (info["width"], info["height"]) != (3840, 2160)
                    or info["video_duration_exact"] != str(Fraction(slot["frame_count"], fps))
                    or info["video_start_pts"] != 0):
            raise ValueError("physically checked MP4 hash, frame count, audio or UHD mismatch")
        if not still:
            if not math.isfinite(source) or source <= 0:
                raise ValueError("invalid approved source duration")
            # Never trim approved motion or extend it without the existing explicit hybrid policy.
            extension = dur - source
            limit = float(entry.get("max_extension_sec", 2.0))
            if not math.isfinite(limit) or not 0 <= limit <= 2:
                raise ValueError("invalid approved hybrid limit")
            if extension < -1/fps or extension > (limit if mode == "hybrid" else 1/fps) + 1e-6:
                raise ValueError("approved video duration conflicts with global frame slot; no implicit long hold")
        return dur, {"mode": mode, "source_duration_sec": source, "voice_start_sec": 0.0,
                     "output_frames": slot["frame_count"]}
    if mode in ("native", "hybrid") and not still:
        if not math.isfinite(source) or source <= 0:
            raise ValueError("Invalid native video duration")
        active_end = None
        decoded = None
        if voice_path:
            # Decode to PCM: container duration can include MP3 encoder padding.
            import array
            raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(voice_path),
                                           "-map", "0:a:0", "-ac", "1", "-ar", "48000",
                                           "-f", "f32le", "-"])
            samples = array.array("f")
            samples.frombytes(raw)
            if sys.byteorder != "little":
                samples.byteswap()
            decoded = len(samples) / 48000
            # Conservative -60 dBFS peak threshold, 10 ms blocks.
            # Keep a 50 ms tail after the last detected signal where available.
            threshold = 10 ** (-60 / 20)
            last = len(samples)
            while last > 0:
                first = max(0, last - 480)
                if any(abs(x) >= threshold for x in samples[first:last]):
                    break
                last = first
            if last == 0:
                raise ValueError("Voiceover appears silent")
            active_end = min(decoded, last / 48000 + 0.05)
            if active_end > source and mode == "native":
                raise ValueError(f"Voice exceeds native video after PCM analysis: {active_end:.3f}s > {source:.3f}s")
        if fps <= 0:
            raise ValueError("Invalid output fps")
        dur = math.ceil(max(source, active_end or 0) * fps - 1e-5) / fps
        extension = max(0.0, dur - source)
        limit = float(entry.get("max_extension_sec", 2.0))
        if not math.isfinite(limit) or not 0 <= limit <= 2:
            raise ValueError("max_extension_sec must be between 0 and 2")
        if mode == "hybrid" and extension > limit + 1e-5:
            raise ValueError(f"Hybrid extension {extension:.3f}s exceeds limit {limit:.3f}s")
        strategy = "none" if extension < 1e-5 else "micro_hold" if extension <= .15 else "short_hold" if extension <= .8 else "long_hold_review"
        return dur, {"mode": mode, "source_duration_sec": source, "voice_active_end_sec": active_end,
                        "extension_sec": extension, "extension_strategy": strategy, "output_frames": round(dur*fps),
                        "voice_decoded_duration_sec": decoded, "voice_start_sec": 0.0,
                        "silence_threshold_db": -60, "voice_tail_guard_sec": 0.05}
    dur = float(entry.get("duration_sec") or entry.get("duration") or source or 6.0)
    if voice_path:
        dur = max(dur, probe(voice_path)["duration"] + float(entry.get("voice_start", 0.2)) + sentence_pad)
    return dur, {"mode": mode, "source_duration_sec": source,
                 "voice_start_sec": float(entry.get("voice_start", 0.2))}


def entry_duration(entry, vid_path, voice_path=None, sentence_pad=0.35):
    return scene_timing(entry, vid_path, voice_path, sentence_pad)[0]


def file_fingerprint(path):
    if not path:
        return None
    path = Path(path)
    if not path.is_file():
        return {"missing": str(path)}
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return {"size": path.stat().st_size, "sha256": digest.hexdigest()}


def seg_cache_key(entry, vid, voice, ambient, w, h, fps, preset, crf, lt_on, dur, maxrate, lt_cfg, bufsize):
    payload = {
        "ver": CACHE_SCHEMA,
        "renderer": file_fingerprint(__file__),
        "native_recipe": entry.get("_approved_native_recipe"),
        "reconstruction_label": entry.get("_approved_reconstruction_label"),
        "vid": file_fingerprint(vid),
        "voice": file_fingerprint(voice),
        "ambient": file_fingerprint(ambient),
        "dur": dur,
        "vs": entry.get("voice_start", 0.2),
        "camera_policy": camera_policy(entry, vid),
        "camera_movement": entry.get("camera_movement", "static"),
        "camera_zoom": entry.get("camera_zoom", 1.12),
        "w": w, "h": h, "fps": fps, "preset": preset, "crf": crf,
        "maxrate": maxrate, "bufsize": bufsize,
        "lt": bool(lt_on),
        "overlay": entry.get("text_overlay"),
        "lower_third": entry.get("lower_third"),
        "lt_cfg": lt_cfg if lt_on else None,
        "emblem": file_fingerprint(lt_cfg.get("emblem_path")) if lt_on else None,
        "overlay_engine": file_fingerprint(Path(__file__).with_name("lower_third_overlay.py")) if lt_on else None,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def cache_get(key, expected):
    local = SEG_CACHE_DIR / f"{key}.mp4"
    SEG_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if local.is_file():
        if segment_is_valid(local, expected):
            print(f"[CACHE HIT] seg {key[:10]} (local)", flush=True)
            return local
        local.unlink()
        print(f"[CACHE INVALID] {key[:10]} (local)", flush=True)
    partial = local.with_suffix(f".{os.getpid()}.download")
    try:
        if try_run(["rclone", "copyto", f"{SEG_CACHE_REMOTE}/{key}.mp4", str(partial), "--transfers", "2"]):
            if partial.is_file() and segment_is_valid(partial, expected):
                os.replace(partial, local)
                print(f"[CACHE HIT] seg {key[:10]} (Google Drive)", flush=True)
                return local
            print(f"[CACHE INVALID] {key[:10]} (Google Drive)", flush=True)
    finally:
        partial.unlink(missing_ok=True)
    return None


def cache_put(key, path):
    dst = SEG_CACHE_DIR / f"{key}.mp4"
    partial = dst.with_suffix(f".{os.getpid()}.tmp")
    try:
        SEG_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, partial)
        os.replace(partial, dst)
        if not try_run(["rclone", "copyto", str(dst), f"{SEG_CACHE_REMOTE}/{key}.mp4", "--transfers", "2"]):
            print(f"[CACHE WARN] remote upload failed: {key[:10]}", flush=True)
    except Exception as exc:
        print(f"[CACHE WARN] {exc}", flush=True)
    finally:
        partial.unlink(missing_ok=True)


def camera_policy(entry, path):
    still = Path(path).suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".bmp")
    policy = str(entry.get("camera_policy") or ("cinematic" if still else "native")).lower()
    if policy not in ("native", "cinematic"):
        raise ValueError("Unsupported camera_policy: " + policy)
    return policy


# Pin approved geometry, source hashes, captions and adjustments together.
UHD_LAYOUTS = {
    "V04-032": "4b848bd9954fe49eaec6c72e9dc139d811b34fa67dded73c09dc98197fe16155",
    "V05-031": "14e0072f3795699d731bcf37d7b8679e5675066df845ed82271d2fc803f4d104",
    "V06-081": "2719fa6cd86360ff868b5ad92a2acc62be40c3628b985dffd38b2a5458361b26",
    "V07-041": "65c5b3301e90a0e5b0f8888c252ed04fddabe56e246d76114102f5660fc3b0dc",
    "V07-051": "7a00dee4575afcac2a99d59ea27335c2d10694ffe737d6bfa3409a5595f8731e",
}


def approved_uhd_layout(notes, slot, job):
    sid = slot["scene_id"]
    group = notes["camera_alternatives_v46"]
    spec = group["scenes"][sid]
    font = group["font"]
    payload = json.dumps([sid, spec], sort_keys=True, separators=(",", ":"))
    if (hashlib.sha256(payload.encode()).hexdigest() != UHD_LAYOUTS[sid]
            or group["status"] != "USER_APPROVED_UHD_CAMERA_AND_LABELS"
            or group["output_size"] != [3840, 2160] or group["fps"] != 30
            or job.get("approved_uhd_layout") is not True
            or spec["frame_count"] != slot["frame_count"]
            or spec["source_sha256"] != job["source"]["sha256"]
            or any(spec[k] != job[k] for k in ("camera_movement", "camera_zoom"))
            or font != notes["brand"]["files"]["Raleway_700Bold.ttf"]
            or font["sha256"] != "dc26a12a68cb78a83d13dcea38848af687b6d0260fa2df7ace13381508516ae1"):
        raise ValueError("UHD layout binding mismatch")
    return dict(spec, font=font, font_sha256=font["sha256"])


def uhd_adjustment(layout):
    adjustment = layout["adjustment"]
    if not adjustment:
        return ""
    if "blur_sigma" in adjustment:
        return ("split[paper][detail];[detail]crop=320:84:954:764,gblur=sigma=6[soft];"
                "[paper][soft]overlay=954:764,")
    return ("split[plant][roots];[roots]eq=gamma=1.26[light];"
            "[plant][light]blend=all_expr='A+(B-A)*clip((Y-790)/85,0,1)*clip((1160-Y)/95,0,1)',")


def reconstruction_label(job, slot, brand):
    label = job["reconstruction_label"]
    font = brand["files"]["Raleway_700Bold.ttf"]
    if (job["frame_required"] is not False or label["frames"] != slot["frame_count"]
            or label["font_sha256"] != font["sha256"]
            or font["sha256"] != "dc26a12a68cb78a83d13dcea38848af687b6d0260fa2df7ace13381508516ae1"
            or not re.fullmatch(r"Illustrative (?:historical )?reconstruction", label["caption"])
            or label["caption"] not in job["individual_instruction"]
            or (label["title"] and (not re.fullmatch(r"[A-Za-z ]{1,32}", label["title"])
                                     or label["title"] not in job["individual_instruction"]))):
        raise ValueError("unverified caption, slot or font")
    return dict(label, font=font)


def reconstruction_filter(label, assets_dir, folder_id):
    font = label["font"]
    path = resolve_asset(font["path"], assets_dir, folder_id)
    if (not path or file_fingerprint(path)["sha256"] != label["font_sha256"]
            or not re.fullmatch(r"[A-Za-z0-9_./ -]+", str(path))):
        raise ValueError("original reconstruction font unavailable")
    if "labels" in label:
        return ",".join(
            f"drawtext=fontfile={path}:text='{line['text']}':expansion=none:fontsize={line['size']}:"
            f"fontcolor=0xCAA65C:x=222:y={line['y']}:box=1:boxcolor=0x222222@0.94:boxborderw=18"
            for line in label["labels"])
    lines = [(label["caption"], 54, 180)]
    if label["title"]:
        lines = [(label["title"], 70, 180), (label["caption"], 54, 288)]
    return ",".join(
        f"drawtext=fontfile='{path}':text='{text}':expansion=none:fontsize={size}:"
        f"fontcolor=0xCAA65C:x=222:y={y}:box=1:boxcolor=0x222222@0.94:boxborderw=22"
        for text, size, y in lines)


def cinematic_camera_filter(entry, w, h, fps, dur):
    """Apply explicitly requested camera motion, including image-derived MP4s."""
    mode = str(entry.get("camera_movement") or "static").lower()
    if mode in ("static", "none"):
        return None
    if mode not in ("zoom_in", "zoom_out", "pan_left", "pan_right", "pan_up", "pan_down"):
        raise ValueError(f"Unsupported camera_movement: {mode}")
    zoom = float(entry.get("camera_zoom", 1.12))
    if not math.isfinite(zoom) or not 1.0 <= zoom <= 1.5:
        raise ValueError("camera_zoom must be between 1.0 and 1.5")
    frames = max(1, (entry["_approved_slot"]["frame_count"] if "_approved_slot" in entry else math.ceil(dur * fps)) - 1)
    p = f"(0.5-0.5*cos(PI*min(on/{frames},1)))"
    z = str(zoom)
    x, y = "(iw-iw/zoom)/2", "(ih-ih/zoom)/2"
    if mode == "zoom_in":
        z = f"1+{zoom-1}*{p}"
    elif mode == "zoom_out":
        z = f"{zoom}-{zoom-1}*{p}"
    elif mode == "pan_left":
        x = f"(iw-iw/zoom)*(1-{p})"
    elif mode == "pan_right":
        x = f"(iw-iw/zoom)*{p}"
    elif mode == "pan_up":
        y = f"(ih-ih/zoom)*(1-{p})"
    elif mode == "pan_down":
        y = f"(ih-ih/zoom)*{p}"
    # Oversample to reduce integer crop-position jitter; d=1 preserves video motion.
    sw, sh = w * 2, h * 2
    return (f"scale={sw}:{sh}:force_original_aspect_ratio=increase,"
            f"crop={sw}:{sh},setsar=1,fps={fps},"
            f"zoompan=z='{z}':x='{x}':y='{y}':d=1:s={w}x{h}:fps={fps},"
            "format=yuv420p")


def transition_filter(incoming, outgoing, dur):
    """Non-overlapping dip transitions; audio and timeline remain untouched."""
    def half(entry):
        if not entry:
            return 0.0, "black"
        mode = str(entry.get("transition") or "cut").lower()
        if mode in ("cut", "none", "hard_cut"):
            return 0.0, "black"
        if mode not in ("fade", "dip_to_black", "fade_black", "dip_to_white", "fade_white"):
            raise ValueError(f"Unsupported transition: {mode}")
        seconds = float(entry.get("transition_duration", 0.5))
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("transition_duration must be finite and non-negative")
        return seconds / 2, "white" if "white" in mode else "black"
    a, ac = half(incoming)
    b, bc = half(outgoing)
    a, b = min(a, dur / 2), min(b, dur / 2)
    filters = []
    if a:
        filters.append(f"fade=t=in:st=0:d={a}:color={ac}")
    if b:
        filters.append(f"fade=t=out:st={dur-b}:d={b}:color={bc}")
    return ",".join(filters)


def track_loudness(path, duration):
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-map", "0:a:0",
         "-t", str(duration), "-af", AUDIO_NORM + ",loudnorm=I=-16:TP=-1:LRA=11:print_format=json",
         "-f", "null", "-"], capture_output=True, text=True, check=True)
    matches = re.findall(r'\{[^{}]*"input_i"[^{}]*\}', result.stderr)
    if not matches:
        return None
    value = float(json.loads(matches[-1])["input_i"])
    return value if math.isfinite(value) and value > -70 else None


def adaptive_gain(path, duration, target, manual):
    if manual == 0:
        return 0.0
    measured = track_loudness(path, duration)
    if measured is None:
        return manual
    db = max(-24.0, min(18.0, target - measured))
    return manual * 10 ** (db / 20)


def cta_assets(cfg, dur, w, h, fps, folder, emblem):
    from PIL import Image, ImageDraw, ImageFont
    import wave
    import array
    import random
    start, end = map(float, cfg.get("show_sec", [1.0, min(8.2, dur)]))
    click = float(cfg.get("click_sec", start + (end-start)*0.35))
    bell = float(cfg.get("bell_sec", start + (end-start)*0.65))
    if not 0 <= start < click < bell < end <= dur:
        raise ValueError("CTA timing must fit native scene")
    # Quantize visual and audio events to the same output frame clock.
    start, click, bell, end = (math.ceil(t*fps-1e-8)/fps for t in (start, click, bell, end))
    end = min(end, dur)
    if not 0 <= start < click < bell < end <= dur:
        raise ValueError("CTA events must occupy distinct output frames")
    print(f"[CTA SYNC] start={start:.6f} click={click:.6f} bell={bell:.6f} end={end:.6f} fps={fps}", flush=True)
    folder.mkdir(parents=True, exist_ok=True)
    pw, ph = int(w*.76)//2*2, int(h*.15)//2*2
    def font(size):
        return ImageFont.truetype("DejaVuSans-Bold.ttf", max(10,int(size)))
    logo = None
    if emblem:
        logo = Image.open(emblem).convert("RGBA")
        logo.thumbnail((int(ph*.78),int(ph*.78)))
    for i in range(math.ceil(dur*fps)):
        t = i/fps
        im = Image.new("RGBA",(pw,ph))
        if start <= t < end:
            d = ImageDraw.Draw(im)
            d.rounded_rectangle((1,1,pw-2,ph-2),radius=int(ph*.15),fill=(18,20,22,235),outline="#CAA65C",width=max(2,ph//65))
            if logo:
                im.alpha_composite(logo,(int(ph*.12),(ph-logo.height)//2))
            d.text((int(ph*1.05),int(ph*.17)),"HISTOVIVA",font=font(ph*.32),fill="white")
            d.text((int(ph*1.05),int(ph*.60)),"DISCOVER HIDDEN HISTORY",font=font(ph*.13),fill="#CAA65C")
            x=int(pw*.56); y=int(ph*.20); bw=int(pw*.30)
            pulse = math.sin(math.pi*min(1,max(0,(t-click)/.22))) if t>=click else 0
            inset = int(ph*.045*pulse)
            d.rounded_rectangle((x+inset,y+inset,x+bw-inset,ph-y-inset),radius=int(ph*.10),fill="#B91C1C" if t<click else "#276749")
            d.text((x+bw//2,ph//2),"SUBSCRIBE" if t<click else "SUBSCRIBED",font=font(ph*.23),fill="white",anchor="mm")
            bx=int(pw*.93); by=int(ph*.48); rad=int(ph*.19)
            icon=Image.new("RGBA",(ph,ph)); q=ImageDraw.Draw(icon)
            c="#EBC66C" if t>=bell else "#AAAAAA"
            q.ellipse((ph//2-rad,ph//2-rad,ph//2+rad,ph//2+rad),fill=c)
            q.rectangle((ph//2-rad,ph//2,ph//2+rad,ph//2+rad),fill=c)
            q.rounded_rectangle((ph//2-rad-int(ph*.06),ph//2+rad-int(ph*.04),ph//2+rad+int(ph*.06),ph//2+rad+int(ph*.04)),radius=max(2,ph//30),fill=c)
            q.ellipse((ph//2-ph//18,ph//2+rad+ph//18,ph//2+ph//18,ph//2+rad+ph//6),fill=c)
            angle=15*math.sin((t-bell)*35)*math.exp(-5*(t-bell)) if bell<=t<bell+1 else 0
            im.alpha_composite(icon.rotate(angle,resample=Image.Resampling.BICUBIC),(bx-ph//2,by-ph//2))
            if bell <= t < bell+.65:
                ring = (t-bell)/.65
                rr = int(rad*(1.5+ring*.65))
                ring_layer = Image.new("RGBA", (pw,ph))
                rd = ImageDraw.Draw(ring_layer)
                for a0,a1 in ((-50,50),(130,230)):
                    rd.arc((bx-rr,by-rr,bx+rr,by+rr),a0,a1,fill=(235,198,108,int(220*(1-ring))),width=max(2,ph//45))
                im.alpha_composite(ring_layer)
            progress=max(0,min(1,(t-start)/.30,(end-t)/.30))
            opacity=progress*progress*(3-2*progress)
            im.putalpha(im.getchannel("A").point(lambda a: int(a*opacity)))
            shifted=Image.new("RGBA",(pw,ph))
            shifted.alpha_composite(im,(0,int(ph*.18*(1-opacity))))
            im=shifted
        im.save(folder / f"cta_{i:06d}.png")
    wav=folder/"cta.wav"
    rng=random.Random(81)
    samples=array.array("h")
    gain=float(cfg.get("sfx_volume",0.5)) if cfg.get("sfx_enabled", True) else 0.0
    if not math.isfinite(gain) or not 0<=gain<=1:
        raise ValueError("CTA sfx_volume must be 0..1")
    for i in range(round(dur*48000)):
        t=i/48000
        a=t-start; b=t-click; c=t-bell
        v=0.0
        if 0<=a<.3:
            v+=.09*math.sin(math.pi*a/.3)**2*(rng.uniform(-1,1)*.4+math.sin(2*math.pi*(180*a+900*a*a))*.6)
        if 0<=b<.12:
            v+=.18*math.exp(-40*b)*math.sin(2*math.pi*1200*b)
        if 0<=c<1.2:
            v+=.15*min(1,c/.008)*math.exp(-4*c)*(math.sin(2*math.pi*880*c)+.4*math.sin(2*math.pi*1760*c)+.15*math.sin(2*math.pi*2640*c))
        v *= max(0,min(1,(end-t)/.08))
        samples.append(int(max(-1,min(1,v*gain))*32767))
    with wave.open(str(wav),"wb") as f:
        f.setnchannels(1); f.setsampwidth(2); f.setframerate(48000); f.writeframes(samples.tobytes())
    return folder/"cta_%06d.png", wav


def build_segment(entry, idx, assets_dir, folder_id, w, h, fps, preset, crf,
                  maxrate_mbps, bufsize_mbps, lt_cfg, tmp_dir, incoming=None, outgoing=None,
                  audio_bitrate=192, sentence_pad=0.35):
    fn = (entry.get("file_name") or entry.get("video_file")
          or (entry.get("assets") or {}).get("video_file")
          or (entry.get("assets") or {}).get("image_reference"))
    vid = resolve_asset(fn, assets_dir, folder_id)
    if vid is None:
        raise SystemExit(f"[P0-GUARD] Сцена #{idx}: не удалось найти {fn}")
    voice_name = (entry.get("voiceover_file") or entry.get("audio_file")
                  or (entry.get("assets") or {}).get("voiceover_file"))
    voice = resolve_asset(voice_name, assets_dir, folder_id) if str(voice_name or "").strip() else None
    ambient_name = entry.get("ambient_audio") or (entry.get("assets") or {}).get("ambient_audio")
    ambient_cfg = ambient_name if isinstance(ambient_name, dict) else {}
    ambient_name = ambient_cfg.get("file_name") if ambient_cfg else ambient_name
    ambient = resolve_asset(ambient_name, assets_dir, folder_id) if str(ambient_name or "").strip() else None
    if voice_name and voice is None:
        raise SystemExit(f"[AUDIO] Scene {idx}: missing voiceover {voice_name}")
    if ambient_name and ambient is None:
        raise SystemExit(f"[AUDIO] Scene {idx}: missing ambient {ambient_name}")
    source = probe(vid)
    source_enabled = entry.get("source_audio_enabled", True)
    if not isinstance(source_enabled, bool):
        raise ValueError("source_audio_enabled must be boolean")
    source_gain = float(entry.get("source_audio_volume", 1.0))
    if not math.isfinite(source_gain) or not 0 <= source_gain <= 4:
        raise ValueError("source_audio_volume must be finite and between 0 and 4")
    source_on = source_enabled and source["has_audio"] and source_gain > 0
    voice_gain = float(entry.get("voiceover_volume", 1.0))
    ambient_gain = float(ambient_cfg.get("volume", entry.get("ambient_volume", 0.35)))
    if not all(math.isfinite(g) and 0 <= g <= 4 for g in (voice_gain, ambient_gain)):
        raise ValueError("Audio volume must be finite and between 0 and 4")
    dur, sync = scene_timing(entry, vid, voice, sentence_pad, fps)
    slot = entry.get("_approved_slot")
    frame_count = slot["frame_count"] if slot is not None else math.ceil(dur * fps - 1e-5)
    dur = frame_count / fps
    sample_count = round(frame_count * 48000 / fps)
    adaptive = entry.get("adaptive_audio", True)
    ducking = entry.get("audio_ducking", True)
    if not isinstance(adaptive, bool) or not isinstance(ducking, bool):
        raise ValueError("adaptive_audio and audio_ducking must be boolean")
    text_overlay = str(entry.get("text_overlay") or "").strip()
    lower = entry.get("lower_third") or {}
    if isinstance(lower, dict) and not text_overlay:
        location = str(lower.get("location") or entry.get("location") or "").strip()
        era = str(lower.get("era") or entry.get("date_era") or "").strip()
        title = str(lower.get("title") or "").strip()
        text_overlay = location + "\n" + " • ".join(x for x in (era, title) if x)
        text_overlay = text_overlay.strip()
    lt_cfg = dict(lt_cfg)
    brand_cfg = dict(lt_cfg.get("brand_identity") or {})
    brand_visible = entry.get("brand_identity_visible", Path(vid).stem.casefold() != "histoviva_bumper")
    if not isinstance(brand_visible, bool):
        raise ValueError("brand_identity_visible must be boolean")
    brand_cfg["enabled"] = bool(brand_cfg.get("enabled", False)) and brand_visible
    lt_cfg["brand_identity"] = brand_cfg
    lt_on = (bool(lt_cfg.get("enabled", True)) and bool(text_overlay)) or bool((lt_cfg.get("brand_identity") or {}).get("enabled", False))
    if lt_on and not HAS_LT:
        raise SystemExit("[BRANDING] lower_third_overlay unavailable")
    lt_cfg = dict(lt_cfg)
    if lt_on:
        emblem = resolve_asset(lt_cfg.get("emblem_path") or "histoviva_emblem_gold_v2.png", assets_dir, folder_id)
        if emblem is None:
            emblem = resolve_asset("histoviva_emblem_gold_v2.png", assets_dir, folder_id)
        if emblem is None:
            print("[BRANDING WARN] emblem missing; rendering text panel only", flush=True)
        lt_cfg["emblem_path"] = str(emblem) if emblem else ""

    verify_static_source(entry,vid)
    if "_approved_native_recipe" in entry and "_approved_static_source" in entry:
        native_recipe_assets(entry["_approved_native_recipe"],vid,assets_dir,folder_id)
    label_filter = None
    if "_approved_reconstruction_label" in entry:
        if ("_approved_static_source" not in entry or (w,h,fps) != (3840,2160,30)
                or camera_policy(entry, vid) != "cinematic"):
            raise ValueError("invalid reconstruction context")
        label_filter = reconstruction_filter(entry["_approved_reconstruction_label"], assets_dir, folder_id)
    key = seg_cache_key(entry, vid, voice, ambient, w, h, fps, preset, crf, lt_on, dur, maxrate_mbps, lt_cfg, bufsize_mbps)
    cta = entry.get("cta_config") or {}
    cta_on = cta.get("enabled") is True and cta.get("style") == "subscribe_bell"
    transition = transition_filter(incoming, outgoing, dur)
    key = hashlib.sha256(f'{key}|{transition}|{voice_gain}|{ambient_gain}|{audio_bitrate}|{sentence_pad}|{sync["mode"]}|{source_on}|{source_gain}|{adaptive}|{ducking}|{json.dumps(cta,sort_keys=True)}'.encode()).hexdigest()
    expected = (dur, w, h, fps) + ((frame_count,) if slot is not None else ())
    # Measure source tracks even on cache hits, so QC is reproducible.
    audio_qc = {"scene_index": idx, "scene_id": entry.get("scene_id"),
                "adaptive_audio": adaptive, "audio_ducking": ducking, "tracks": {}}
    def prepare_track(label, path, enabled, manual, target):
        measured = track_loudness(path, dur) if enabled and path is not None else None
        gain = manual
        if adaptive and measured is not None and manual > 0:
            gain *= 10 ** (max(-24.0, min(18.0, target - measured)) / 20)
        audio_qc["tracks"][label] = {
            "enabled": bool(enabled), "input_lufs": measured, "target_lufs": target,
            "manual_gain": manual, "applied_gain": gain if enabled else 0.0,
            "estimated_pre_duck_lufs": measured + 20 * math.log10(gain)
                if enabled and measured is not None and gain > 0 else None}
        return gain
    voice_gain = prepare_track("voice", voice, voice is not None and voice_gain > 0, voice_gain, -16.0)
    source_gain = prepare_track("source_environment", vid, source_on, source_gain,
                                -22.0 if ambient is None else -25.0)
    ambient_gain = prepare_track("external_ambient", ambient, ambient is not None and ambient_gain > 0,
                                 ambient_gain, -22.0 if not source_on else -25.0)
    audio_qc["cta"] = {"enabled": cta_on and bool(cta.get("sfx_enabled", True)),
                       "sfx_volume": cta.get("sfx_volume", 0.5) if cta_on else 0.0,
                       "show_sec": cta.get("show_sec"), "click_sec": cta.get("click_sec"),
                       "bell_sec": cta.get("bell_sec")}
    vox_level = audio_qc["tracks"]["voice"]["estimated_pre_duck_lufs"]
    audio_qc["warnings"] = []
    for label in ("source_environment", "external_ambient"):
        level = audio_qc["tracks"][label]["estimated_pre_duck_lufs"]
        if level is not None and vox_level is not None:
            if level > vox_level - 3:
                audio_qc["warnings"].append(label + ": close to narration before ducking")
            elif level < vox_level - 18:
                audio_qc["warnings"].append(label + ": potentially too quiet before ducking")
    hit = cache_get(key, expected)
    if hit:
        audio_qc["mixed_segment_lufs"] = None if slot is not None else track_loudness(hit, dur)
        return hit, dur, sync["voice_start_sec"], audio_qc
    print(f"[ADAPTIVE AUDIO] Scene {idx}: voice={voice_gain:.3f} source={source_gain:.3f} ambient={ambient_gain:.3f} ducking={ducking}", flush=True)
    voice_start = sync["voice_start_sec"]
    delay_ms = max(0, int(round(voice_start * 1000)))
    out = tmp_dir / f"seg_{idx:03d}.mp4"
    scale = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
             f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p")

    if "_approved_native_recipe" in entry:
        sequence=native_recipe_sequence(entry,vid,assets_dir,folder_id,tmp_dir/f"native_{idx:03d}",fps)
        inputs=["-framerate",str(fps),"-start_number","0","-i",str(sequence)]
    else:
        inputs = ["-i", str(vid)]
    if voice is not None:
        inputs += ["-i", str(voice)]
    if ambient is not None:
        inputs += ["-stream_loop", "-1", "-i", str(ambient)]

    policy = camera_policy(entry, vid)
    camera = cinematic_camera_filter(entry, w, h, fps, dur) if policy == "cinematic" else None
    if label_filter:
        if not camera:
            raise ValueError("missing approved camera")
        layout = entry["_approved_reconstruction_label"]
        if "labels" in layout:
            camera = uhd_adjustment(layout) + camera
        camera += "," + label_filter
    print(f"[CAMERA] Scene {idx}: {policy}; filter={'cinematic' if camera else 'fit without crop'}", flush=True)
    # Never repeat source motion unless explicitly requested.
    mode = sync["mode"]
    source_dur = source.get("video_duration") or source["duration"]
    still = vid.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".bmp")
    timing = "setpts=PTS-STARTPTS,"
    if mode == "loop" and not still:
        inputs = ["-stream_loop", "-1"] + inputs
    elif still and "_approved_native_recipe" not in entry:
        timing += f"tpad=stop_mode=clone:stop_duration={dur},"
    elif not still and (not math.isfinite(source_dur) or source_dur <= 0):
        raise ValueError("Invalid source video duration: " + str(vid))
    elif source_dur < dur and mode == "stretch":
        timing += f"setpts={dur/source_dur:.9f}*PTS,"
    # Clone the final frame to cover rounding or an early stream end.
    print(f"[VIDEO FIT] Scene {idx}: {source_dur:.3f}s -> {dur:.3f}s ({mode})", flush=True)
    v_chain = (f"[0:v]{timing}{camera or scale},tpad=stop_mode=clone:stop_duration={dur},trim=duration={dur},setpts=PTS-STARTPTS"
               + (f",{transition}" if transition else "") + "[v]")
    a_parts, mix_inputs = [], []
    if voice is not None:
        a_parts.append(
            f"[1:a]{AUDIO_NORM},volume={voice_gain},adelay={delay_ms}:all=1,apad,atrim=0:{dur},"
            f"asetpts=PTS-STARTPTS,{AUDIO_NORM}[vox]"
        )
        mix_inputs.append("[vox]")
    if ambient is not None:
        aidx = 2 if voice is not None else 1
        a_parts.append(
            f"[{aidx}:a]volume={ambient_gain},aresample=48000,apad,atrim=0:{dur},"
            f"asetpts=PTS-STARTPTS,{AUDIO_NORM}[amb]"
        )
        mix_inputs.append("[amb]")
    if source_on:
        # Preserve source audio timestamps relative to the video. Explicit stretch
        # modes need matching audio tempo; native mode never changes tempo.
        tempo = ""
        if mode == "stretch" and not still and source_dur < dur:
            ratio = source_dur / dur
            factors = []
            while ratio < 0.5:
                factors.append("atempo=0.5")
                ratio *= 2
            factors.append(f"atempo={ratio:.9f}")
            tempo = "," + ",".join(factors)
        tail_fade = ""
        if mode == "hybrid" and dur - source_dur > .04:
            fade = min(.25, source_dur / 2)
            tail_fade = f",afade=t=out:st={source_dur-fade}:d={fade}"
        a_parts.append(
            f"[0:a:0]aresample=48000:async=1:first_pts=0,{AUDIO_NORM}{tempo}{tail_fade},"
            f"volume={source_gain},apad,atrim=0:{dur},asetpts=PTS-STARTPTS[srcenv]"
        )
        mix_inputs.append("[srcenv]")
    print(f"[SOURCE AUDIO] Scene {idx}: present={source['has_audio']} enabled={source_on} gain={source_gain}", flush=True)
    if cta_on:
        emblem = resolve_asset(lt_cfg.get("emblem_path") or "histoviva_emblem_gold_v2.png", assets_dir, folder_id)
        frames, fx = cta_assets(cta, dur, w, h, fps, tmp_dir / f"cta_{idx:03d}", emblem)
        cidx = 1 + int(voice is not None) + int(ambient is not None)
        inputs += ["-framerate", str(fps), "-i", str(frames), "-i", str(fx)]
        v_chain = v_chain[:-3] + "[base];" + f"[base][{cidx}:v]overlay=x=(W-w)/2:y=H-h-H*0.08:eof_action=pass[v]"
        if cta.get("sfx_enabled", True):
            a_parts.append(f"[{cidx+1}:a]{AUDIO_NORM},apad,atrim=0:{dur}[ctafx]")
            mix_inputs.append("[ctafx]")
    if ducking and "[vox]" in mix_inputs and voice_gain > 0 and len(mix_inputs) > 1:
        beds = [label for label in mix_inputs if label != "[vox]"]
        a_parts.append("[vox]asplit=2[voice_main][voice_key]")
        if len(beds) > 1:
            a_parts.append(f"{''.join(beds)}amix=inputs={len(beds)}:duration=first:normalize=0[bed]")
            bed = "[bed]"
        else:
            bed = beds[0]
        a_parts.append(
            f"{bed}[voice_key]sidechaincompress=threshold=0.025:ratio=2.5:"
            "attack=25:release=450:knee=2.5:detection=rms[ducked]"
        )
        mix_inputs = ["[voice_main]", "[ducked]"]
    if not mix_inputs:
        a_parts.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{dur},{AUDIO_NORM}[aout]")
        amix = "[aout]"
    elif len(mix_inputs) == 1:
        a_parts.append(f"{mix_inputs[0]}alimiter=limit=0.95:level=0:latency=1,{AUDIO_NORM}[aout]")
        amix = "[aout]"
    else:
        a_parts.append(
            f"{''.join(mix_inputs)}amix=inputs={len(mix_inputs)}:duration=first:"
            f"dropout_transition=0:normalize=0,alimiter=limit=0.95:level=0:latency=1,{AUDIO_NORM}[aout]"
        )
        amix = "[aout]"

    a_parts.append(f"{amix}apad,atrim=end_sample={sample_count},asetpts=N/SR/TB[exactaudio]")
    amix = "[exactaudio]"
    fc = v_chain + ";" + ";".join(a_parts)
    t_seg = time.monotonic()
    # CRF управляет качеством, maxrate/bufsize срезают пики битрейта от зерна.
    rate_args = []
    if maxrate_mbps > 0:
        rate_args = ["-maxrate", f"{maxrate_mbps}M", "-bufsize", f"{bufsize_mbps}M"]
    run(["ffmpeg", "-y"] + inputs + ["-filter_complex", fc, "-map", "[v]", "-map", amix,
         "-c:v", "libx264", "-preset", preset, "-crf", str(crf)] + rate_args +
        ["-pix_fmt", "yuv420p", "-r", str(fps), "-g", str(fps * 2), "-keyint_min", str(fps * 2),
         "-c:a", "aac", "-b:a", f"{audio_bitrate}k", "-ar", "48000", "-ac", "2", "-frames:v", str(frame_count), "-t", f"{dur:.9f}",
         "-movflags", "+faststart"] + (["-movie_timescale", "48000", "-video_track_timescale", str(fps*1000)] if slot is not None else []) + [str(out)])
    wall = (time.monotonic() - t_seg) / 60.0

    final_out = out
    if lt_on:
        ov = tmp_dir / f"seg_{idx:03d}_ov.mp4"
        show = lt_cfg.get("show_sec", [0.5, 5.5])
        apply_lower_third_to_clip(
            input_video_path=str(out), output_video_path=str(ov),
            text_overlay=text_overlay, fps=fps,
            emblem_path=str(lt_cfg.get("emblem_path", "")) or None,
            show_start=float(show[0]), show_end=float(show[1]),
            anim_dur=float(lt_cfg.get("anim_sec", 0.55)),
            work_dir=str(tmp_dir / f"lt_{idx:03d}"), config=lt_cfg,
            crf=crf, preset=preset, maxrate=maxrate_mbps, bufsize=bufsize_mbps,
        )
        final_out = ov
    if slot is not None:
        require_segment_timing(probe(final_out), frame_count, fps, idx)
    if not segment_is_valid(final_out, expected):
        raise SystemExit(f"[P0-GUARD] Сегмент сцены #{idx} собран невалидно (нет видео/аудио).")
    mb = final_out.stat().st_size / (1024 * 1024)
    print(f"[SEG {idx}] {dur:.1f}s контента за {wall:.1f} мин wall • {mb:.1f} MB "
          f"(speed {dur / 60.0 / max(wall, 0.01):.2f}x)", flush=True)
    cache_put(key, final_out)
    if slot is not None and "_approved_native_recipe" in entry:
        # Created exclusively for this cache miss, never a source asset.
        shutil.rmtree(tmp_dir / f"native_{idx:03d}")
    audio_qc["mixed_segment_lufs"] = None if slot is not None else track_loudness(final_out, dur)
    return final_out, dur, voice_start, audio_qc


def _is_finite(value):
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def measure_loudness(concat_list):
    """Первый проход loudnorm. None, если измерения невалидны или вырождены."""
    res = subprocess.run(
        ["ffmpeg", "-f", "concat", "-safe", "0", "-i", str(concat_list),
         "-map", "0:a", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    m = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", res.stderr)
    if not m:
        return None
    try:
        data = json.loads(m[-1])
    except Exception:
        return None
    keys = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
    if not all(_is_finite(data.get(k)) for k in keys):
        print("[LOUDNORM] Измерения содержат inf/NaN — переход на однопроходный режим.", flush=True)
        return None
    if float(data["input_i"]) <= -70.0 or float(data["input_lra"]) <= 0.0:
        print("[LOUDNORM] Измерения вырождены (тишина/сбой чтения) — переход на однопроходный режим.", flush=True)
        return None
    return data


def should_pause_assembly(elapsed, projected, budget, finalize, completed, count,
                          resumable, longest_segment):
    if not resumable:
        return projected > budget
    # Cached segments survive this runner. Reserve time for one more segment
    # and finalization instead of aborting on a full-film extrapolation.
    reserve = max(5.0, longest_segment * 1.25) if completed < count else 0.0
    return elapsed + reserve + finalize >= budget


def main():
    print(VERSION_BANNER, flush=True)
    ap = argparse.ArgumentParser()
    ap.add_argument("manifest", nargs="?", default="manifest.json")
    ap.add_argument("--assets-dir", default="assets")
    ap.add_argument("--preflight", action="store_true")
    ap.add_argument("--programmatic-check", action="store_true", help="Validate static-source plan metadata only; never render or open assets")
    ap.add_argument("--preview-only", action="store_true", help="Render full timeline directly at 720p")
    args = ap.parse_args()

    path = Path(args.manifest)
    if not path.is_file():
        path = Path("current_manifest.json")
    manifest = normalize(scrub(json.loads(path.read_text(encoding="utf-8"))))
    if args.programmatic_check:
        slots=read_approved_scene_boundaries(manifest,30)
        if slots is None:
            raise ValueError("static-source plan requires approved boundaries")
        report=programmatic_plan(manifest,manifest.get("timeline") or manifest.get("scenes"),slots,report_only=True)
        print(json.dumps({"scenes":len(slots),"blocked":len(report),"reasons":report},ensure_ascii=False,indent=2))
        if report: raise SystemExit(1)
        return
    require_production_ready(manifest)

    entries = manifest.get("timeline") or manifest.get("scenes") or []
    if not entries:
        raise SystemExit("[P0-GUARD] Манифест не содержит сцен (timeline/scenes пусты).")

    export = dict(manifest.get("export_settings") or {})
    if args.preview_only:
        export.update(resolution="720p", preset="ultrafast", crf=24, bitrate_mbps=6, bitrate_cap="on", preview_duration_sec=0)
        print("[PREVIEW] Direct full timeline 720p; no 4K master", flush=True)
    res_mode = str(export.get("resolution", "4k")).lower()
    dims = {"720p": (1280, 720), "1080p": (1920, 1080), "2k": (2560, 1440), "4k": (3840, 2160)}
    w, h = dims.get(res_mode, (3840, 2160))
    fps = int(export.get("fps", 24))
    preset = str(export.get("preset", "ultrafast" if res_mode == "720p" else "veryfast"))
    crf = int(export.get("crf", 23 if preset == "ultrafast" else 20))
    lt_cfg = dict(export.get("lower_third_config") or {})
    brand = dict(export.get("brand_identity") or lt_cfg.get("brand_identity") or {})
    project = str(manifest.get("project_name", ""))
    if "enabled" not in brand:
        brand["enabled"] = project.lower().startswith("histoviva")
    if brand["enabled"] and not brand.get("episode_label"):
        match = re.match(r"histoviva_(EP\d+)_(.+)", project, re.I)
        brand["episode_label"] = (match.group(1) + " | " + match.group(2).replace("_", " ")) if match else project
    lt_cfg["brand_identity"] = brand
    audio_bitrate = int(export.get("audio_bitrate_kbps", 192))
    sentence_pad = float((manifest.get("anti_desync_locks") or {}).get("voiceover_sentence_pad_sec", 0.35))
    if not 64 <= audio_bitrate <= 320 or not math.isfinite(sentence_pad) or sentence_pad < 0:
        raise ValueError("Invalid audio bitrate or sentence padding")

    # Потолок битрейта: берём bitrate_mbps из манифеста с запасом x1.3 (по умолчанию 45M для 4K).
    default_cap = {3840: 45, 2560: 25, 1920: 16, 1280: 8}.get(w, 45)
    declared = float(export.get("bitrate_mbps") or 0)
    maxrate_mbps = int(round(declared * 1.3)) if declared > 0 else default_cap
    if str(export.get("bitrate_cap", "on")).lower() in ("off", "false", "0", "none"):
        maxrate_mbps = 0
    bufsize_mbps = max(2, maxrate_mbps * 2)

    folder_id = str(
        manifest.get("gdrive_folder_id")
        or (manifest.get("cloud_export") or {}).get("target_folder_id")
        or os.environ.get("GDRIVE_FOLDER_ID", "")
    ).strip()

    if any(any(k in e for k in ("_approved_reconstruction_label","_approved_slot","_approved_asset_sha256","_approved_native_recipe","_approved_static_source")) for e in entries):
        raise ValueError("[APPROVED TIMELINE] reserved internal renderer field")
    slots = read_approved_scene_boundaries(manifest, fps)
    if "programmatic_policy" in _record(manifest.get("production_notes")) and (slots is None or fps != 30):
        raise ValueError("static-only production requires approved UHD 30 FPS boundaries")
    if slots is None and _record(manifest.get("production_notes")).get("master_wav"):
        raise ValueError("[MASTER WAV] approved master requires the Studio boundary contract")
    master = None
    if slots is not None:
        if manifest["production_notes"].get("production_ready") is not True:
            raise ValueError("[P0-GUARD] protected production requires explicit production_ready=true")
        if args.preview_only or (w, h) != (3840, 2160) or export.get("video_codec", "libx264") != "libx264":
            raise ValueError("[APPROVED TIMELINE] accepted production requires UHD")
        if manifest.get("overlays") or sentence_pad != 0 or lt_cfg.get("enabled") is not False or brand.get("enabled") is not False:
            raise ValueError("[APPROVED TIMELINE] disable global overlays/branding and sentence padding")
        entries = prepare_approved_motion(manifest, entries, slots)
        if fps != 30 and any("_approved_native_recipe" in e for e in entries):
            raise ValueError("native recipe requires 30 FPS")
    assets_dir = Path(args.assets_dir)
    assets_dir.mkdir(parents=True, exist_ok=True)
    if slots is not None:
        master = verify_approved_master(manifest, slots, assets_dir, folder_id)
    if any("hyperframes" in entry for entry in entries):
        from hyperframes_stage import prepare
        entries = prepare(entries, assets_dir, folder_id, fps, res_mode, resolve_asset, preflight=args.preflight)
    total_content = verify_assets(entries, assets_dir, folder_id, lt_cfg, sentence_pad,
                                  strict=str(manifest.get("manifest_version")) == "8.0", fps=fps)
    if args.preflight:
        print(f"[PREFLIGHT] OK: {len(entries)} сцен, все ассеты найдены.", flush=True)
        return

    project_name = manifest.get("project_name", "output")
    out_dir = Path("output")
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = out_dir / f"_build_{project_name}{'_preview' if args.preview_only else ''}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    SEG_CACHE_DIR.mkdir(parents=True, exist_ok=True)

    budget_min = float(os.environ.get("AETHER_BUDGET_MINUTES", "330"))
    cap_label = f"{maxrate_mbps}M" if maxrate_mbps > 0 else "без потолка"
    est_gb = (maxrate_mbps or 200) * 1e6 / 8 * total_content / 1e9
    print(f"[PLAN] Контента: {total_content / 60:.1f} мин • {w}x{h} {fps}fps "
          f"{preset} crf{crf} • maxrate {cap_label} • ожидание ~{est_gb:.2f} GB • бюджет {budget_min:.0f} мин",
          flush=True)

    t0 = time.monotonic()
    resumable = slots is not None and all("_approved_static_source" in row for row in entries)
    longest_segment = 0.0
    content_done = 0.0
    segments, actual_timings, audio_scene_qc = [], [], []
    cursor = 0.0
    try:
        for i, entry in enumerate(entries, 1):
            segment_started = time.monotonic()
            seg_path, dur, actual_voice_start, scene_audio_qc = build_segment(entry, i, assets_dir, folder_id, w, h, fps,
                                          preset, crf, maxrate_mbps, bufsize_mbps, lt_cfg, tmp_dir,
                                          incoming=entries[i-2] if i > 1 else None,
                                          outgoing=entry if i < len(entries) else None,
                                          audio_bitrate=audio_bitrate, sentence_pad=sentence_pad)
            if slots is not None:
                slot = slots[i-1]
                info = probe(seg_path)
                require_segment_timing(info, slot["frame_count"], fps, i)
            audio_scene_qc.append(scene_audio_qc)
            actual_timings.append({
                "scene_index": i,
                "scene_start": round(cursor, 3),
                "voice_start": round(cursor + actual_voice_start, 3),
                "scene_end": round(cursor + dur, 3),
                "duration": round(dur, 3),
            })
            if slots is not None:
                slot = slots[i-1]
                actual_timings[-1].update(slot,
                    scene_start=slot["frame_start"]/fps,
                    scene_end=slot["frame_end_exclusive"]/fps,
                    duration=slot["frame_count"]/fps,
                    voice_start=slot["spoken_start_sample"]/slot["sample_rate"])
            cursor += dur
            content_done += dur
            segments.append(seg_path)

            elapsed = (time.monotonic() - t0) / 60.0
            longest_segment = max(longest_segment, (time.monotonic() - segment_started) / 60.0)
            if (i >= 3 and elapsed > 0.5) or (resumable and elapsed > 0):
                speed = (content_done / 60.0) / elapsed
                finalize_est = max(5.0, (total_content / 60.0) * 0.12)
                projected = elapsed + ((total_content - content_done) / 60.0) / max(speed, 0.01) + finalize_est
                print(f"[BUDGET] готово {content_done / 60:.1f}/{total_content / 60:.1f} мин контента, "
                      f"speed {speed:.2f}x, проекция {projected:.0f} мин", flush=True)
                if should_pause_assembly(elapsed, projected, budget_min, finalize_est,
                                         i, len(entries), resumable, longest_segment):
                    print(f"[BUDGET-ABORT] completed={i} elapsed={elapsed:.1f} "
                          f"budget={budget_min:.1f}", file=sys.stderr, flush=True)
                    raise SystemExit(2)

        bad = [p for p in segments if not p.is_file() or not segment_is_valid(p)]
        if bad:
            raise SystemExit(f"[P0-GUARD] Невалидные сегменты для concat: {[str(p) for p in bad]}")

        Path("build").mkdir(exist_ok=True)
        Path("build/actual_timings.json").write_text(
            json.dumps(actual_timings, ensure_ascii=False, indent=2), encoding="utf-8")

        concat_list = tmp_dir / "concat.txt"
        if slots is None:
            concat_list.write_text(
                "".join(f"file '{p.resolve().as_posix()}'{NL}duration {round(t['duration'] * fps) / fps:.9f}{NL}"
                        for p, t in zip(segments, actual_timings)), encoding="utf-8")
        else:
            concat_list.write_text(approved_concat_text(segments, actual_timings, fps), encoding="utf-8")
        total_frames = (slots[-1]["frame_end_exclusive"] if slots is not None
                        else sum(round(t["duration"] * fps) for t in actual_timings))
        total = total_frames / fps
        final_samples = round(total_frames * 48000 / fps)
        exact_tail = f",aresample=48000,apad,atrim=end_sample={final_samples},asetpts=N/SR/TB"

        measured = None if master is not None else measure_loudness(concat_list)
        ln = "loudnorm=I=-14:TP=-1.5:LRA=11"
        if measured:
            ln += (f":measured_I={measured['input_i']}:measured_TP={measured['input_tp']}"
                   f":measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}"
                   f":offset={measured['target_offset']}:linear=true")

        final_out = out_dir / (f"{project_name}_720p_preview.mp4" if args.preview_only else f"{project_name}.mp4")
        final_cmd = ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
                     "-map", "0:v", "-map", "0:a", "-c:v", "copy", "-c:a", "aac", "-b:a", f"{audio_bitrate}k",
                     "-ar", "48000", "-ac", "2", "-af", ln + exact_tail, "-movflags", "+faststart", str(final_out)]
        loudnorm_mode = "two-pass" if measured else "single-pass"
        if master is not None:
            loudnorm_mode = "approved_master_no_processing"
            final_cmd = approved_master_command(concat_list, master, final_out, audio_bitrate, slots[-1]["sample_rate"], fps)
        try:
            run(final_cmd)
        except subprocess.CalledProcessError:
            if master is not None:
                raise
            loudnorm_mode = "single-pass"
            print("[WARN] Двухпроходный loudnorm отклонён FFmpeg — повторяю финал в однопроходном режиме.",
                  flush=True)
            run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
                 "-map", "0:v", "-map", "0:a", "-c:v", "copy", "-c:a", "aac", "-b:a", f"{audio_bitrate}k",
                 "-ar", "48000", "-ac", "2", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11" + exact_tail,
                 "-movflags", "+faststart", str(final_out)])

        final_info = probe(final_out)
        if slots is not None:
            validate_approved_output(final_info, slots, fps)
            validate_approved_video_pts(final_out, slots[-1]["frame_end_exclusive"], fps)
        av_delta = (final_info["audio_duration"] - final_info["video_duration"]
                    if final_info["audio_duration"] is not None else None)
        if (av_delta is None or abs(av_delta) > 1 / fps or
                abs(final_info["video_duration"] - total) > 1 / fps or
                (final_info["video_frames"] is not None and final_info["video_frames"] != total_frames)):
            raise SystemExit(f"[AV SYNC] Output outside frame tolerance: {final_info}, expected {total_frames} frames")
        size_mb = round(final_out.stat().st_size / (1024 * 1024), 2)
        print(f"[DONE] {final_out} | {fmt_clock(total)} | {len(segments)} сцен | {size_mb} MB | "
              f"wall {(time.monotonic() - t0) / 60:.1f} мин", flush=True)
        (out_dir / "final_output_name.txt").write_text(final_out.name, encoding="utf-8")

        chapters = []
        for t in actual_timings:
            label = (entries[t["scene_index"] - 1].get("title")
                     or entries[t["scene_index"] - 1].get("name")
                     or f"Scene {t['scene_index']}")
            chapters.append(f"{fmt_clock(t['scene_start'])} {label}")
        (out_dir / "output_chapters.txt").write_text(NL.join(chapters) + NL, encoding="utf-8")

        for lang in ("en", "ru"):
            lines, n = [], 1
            for t in actual_timings:
                subs = entries[t["scene_index"] - 1].get("subtitles") or {}
                text = str(subs.get(lang) or subs.get(lang.upper()) or "").strip()
                if text and t["scene_end"] > t["voice_start"]:
                    lines.append(f"{n}{NL}{fmt_srt(t['voice_start'])} --> {fmt_srt(t['scene_end'])}{NL}{text}{NL}")
                    n += 1
            if lines:
                (out_dir / f"{project_name}_{lang.upper()}.srt").write_text(NL.join(lines), encoding="utf-8")

        card = [f"# Release Card: {manifest.get('video_title', project_name)}", "",
                f"- **Project:** `{project_name}`",
                f"- **Duration:** `{total:.2f}s` (`{fmt_clock(total)}`)",
                f"- **File Size:** `{size_mb} MB`",
                f"- **Resolution:** `{w}x{h} @ {fps}fps`",
                f"- **Bitrate cap:** `{cap_label}`",
                f"- **Scenes:** `{len(segments)}`",
                (f"- **Audio:** approved master, no normalization" if master is not None else f"- **Loudness target:** `-14 LUFS / -1.5 dBTP`"), "",
                "## Chapters", "", *chapters, ""]
        (out_dir / "RELEASE_CARD.md").write_text(NL.join(card), encoding="utf-8")

        preview = out_dir / f"{project_name}_720p_preview.mp4"
        preview_limit = export.get("preview_duration_sec")
        preview_args = []
        if preview_limit is not None:
            try:
                limit = float(preview_limit)
                if not math.isfinite(limit) or limit < 0:
                    raise ValueError("expected a finite non-negative duration")
                if limit > 0:
                    preview_args = ["-t", str(limit)]
            except (TypeError, ValueError) as exc:
                raise SystemExit(f"[PREVIEW] Invalid preview_duration_sec: {exc}") from exc
        if not args.preview_only:
            run(["ffmpeg", "-y", "-i", str(final_out)] + preview_args +
                ["-vf", "scale=1280:720", "-c:v", "libx264", "-crf", "24",
                 "-preset", "veryfast", "-c:a", "copy", "-movflags", "+faststart", str(preview)])

        final_measure = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(final_out),
                                        "-map", "0:a:0", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json",
                                        "-f", "null", "-"], capture_output=True, text=True, check=True)
        final_matches = re.findall(r'\{[^{}]*"input_i"[^{}]*\}', final_measure.stderr)
        final_levels = json.loads(final_matches[-1]) if final_matches else {}
        def finite_level(key):
            value = float(final_levels.get(key, "nan"))
            return value if math.isfinite(value) else None
        qc = {"render_mode": "preview" if args.preview_only else "master", "duration_sec": round(total, 3), "duration_formatted": fmt_clock(total),
              "integrated_lufs": finite_level("input_i"), "true_peak_dbtp": finite_level("input_tp"),
              "loudness_range_lu": finite_level("input_lra"), "target_lufs": -14.0, "target_true_peak_dbtp": -1.5,
              "scene_audio_qc": audio_scene_qc,
              "audio_qc_note": "Source measurements and estimated pre-duck levels; mixed segment measured before master normalization.",
              "expected_video_frames": total_frames, "actual_video_frames": final_info["video_frames"],
              "video_duration_sec": final_info["video_duration"], "audio_duration_sec": final_info["audio_duration"],
              "av_delta_ms": round(av_delta * 1000, 3), "av_tolerance_ms": 1000 / fps,
              "scenes": len(segments),
              "resolution": f"{w}x{h}", "fps": fps, "file_size_mb": size_mb,
              "bitrate_cap_mbps": maxrate_mbps,
              "loudnorm_mode": loudnorm_mode,
              "encode_speed_x": round((content_done / 60.0) / max((time.monotonic() - t0) / 60.0, 0.01), 3)}
        if slots is not None:
            qc.update(master_sample_rate=slots[-1]["sample_rate"], master_samples=slots[-1]["end_sample"],
                      master_sha256=manifest["production_notes"]["master_wav"]["sha256"],
                      actual_audio_samples=final_info["audio_samples"], target_lufs=None, target_true_peak_dbtp=None,
                      audio_qc_note="Continuous original master; AAC delivery encoding only; no audio filters or scene mixing.")
        Path("qc_report.json").write_text(json.dumps(qc, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)  # seg_cache/ НЕ удаляем — это резюм


if __name__ == "__main__":
    main()
