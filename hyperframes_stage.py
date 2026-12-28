"""Explicit HyperFrames scene-to-native MP4 bridge; legacy entries are untouched."""
import copy
import math
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image
from hyperframes.motion import read_motion, load_layer, MAX_BYTES
from hyperframes.evidence import read_evidence, load_source
from hyperframes.geo_map import read_map
from hyperframes.infographic import read_infographic

VERSION = "0.10.75"
CLIP = Path(__file__).resolve().parent / "hyperframes" / "clip.py"
SIZES = {"720p", "1080p", "4k"}


def source_name(entry):
    a = entry.get("assets") or {}
    return entry.get("file_name") or entry.get("video_file") or a.get("video_file") or a.get("image_reference")


def recipe(entry, fps):
    cfg = entry.get("hyperframes")
    if not isinstance(cfg, dict) or set(cfg) not in ({"version", "frames", "highlights"},{"version", "frames", "highlights","motion"},{"version","frames","highlights","evidence"},{"version","frames","highlights","map"},{"version","frames","highlights","infographic"}) or cfg["version"] != VERSION:
        raise ValueError("Invalid HyperFrames recipe")
    frames = cfg["frames"]
    duration = entry.get("duration_sec", entry.get("duration"))
    if (type(frames) is not int or not 1 <= frames <= fps*60
            or type(duration) not in (int,float) or not math.isfinite(duration)
            or abs(frames - duration*fps) > .500001):
        raise ValueError("HyperFrames frame count must match approved scene duration")
    name = source_name(entry)
    if not isinstance(name,str) or not name or Path(name).suffix.lower() not in (".jpg",".jpeg",".png"):
        raise ValueError("HyperFrames requires an approved PNG/JPEG visual source")
    rows = cfg["highlights"]
    if not isinstance(rows,list) or len(rows)>32:
        raise ValueError("Invalid highlights")
    for row in rows:
        if not isinstance(row,list) or len(row)!=6 or any(type(n) not in (int,float) or not math.isfinite(n) for n in row):
            raise ValueError("Invalid highlight")
        x,y,w,h,start,end=row
        if min(x,y)<0 or min(w,h)<=0 or x+w>1 or y+h>1 or int(start)!=start or int(end)!=end or not 0<=start<end<=frames:
            raise ValueError("Invalid highlight bounds")
    if "motion" in cfg:
        motion=read_motion(cfg["motion"],frames)
        if rows or motion["layers"][0]["file_name"]!=name:
            raise ValueError("Motion first layer must match original scene source; highlights separate")
    if "evidence" in cfg:
        evidence=read_evidence(cfg["evidence"],frames)
        if rows or evidence["source"]["file_name"]!=name:
            raise ValueError("Evidence source must match scene source; highlights separate")
    if "map" in cfg:
        geo=read_map(cfg["map"],frames)
        if rows or geo["source"]["file_name"]!=name:
            raise ValueError("Map source must match scene source; highlights separate")
    if "infographic" in cfg:
        graphic=read_infographic(cfg["infographic"],frames)
        if rows or graphic["source"]["file_name"]!=name:
            raise ValueError("Infographic source must match scene source; highlights separate")
    return name,frames,rows


def prepare(entries, assets_dir, folder_id, fps, resolution, resolve_asset, *, preflight=False):
    if not any("hyperframes" in e for e in entries):
        return entries
    if resolution not in SIZES or fps not in (24,30,60):
        raise ValueError("Unsupported HyperFrames renderer resolution/FPS")
    jobs = []
    root = Path(assets_dir).resolve()
    for index, entry in enumerate(entries):
        if "hyperframes" not in entry:
            continue
        name,frames,rows=recipe(entry,fps)
        path=resolve_asset(name,assets_dir,folder_id)
        if path is None or not Path(path).resolve().is_relative_to(root):
            raise ValueError("HyperFrames source must be inside the scoped assets directory")
        path=Path(path).resolve()
        if path.stat().st_size>80*1024*1024:
            raise ValueError("Source exceeds 80 MiB")
        with Image.open(path) as image:
            if image.format not in ("PNG","JPEG") or getattr(image,"n_frames",1)!=1 or image.width*image.height>40_000_000 or image.getexif().get(274,1)!=1:
                raise ValueError("Unsupported source raster")
            image.load()
        motion=entry["hyperframes"].get("motion")
        extras=[]
        if motion is not None:
            paths=[path]
            for layer in motion["layers"][1:]:
                p=resolve_asset(layer["file_name"],assets_dir,folder_id)
                if p is None or not Path(p).resolve().is_relative_to(root):
                    raise ValueError("Motion layer must be inside the scoped assets directory")
                paths.append(Path(p).resolve())
            if sum(p.stat().st_size for p in paths)>MAX_BYTES:
                raise ValueError("Motion layer budget exceeded")
            for i,(p,layer) in enumerate(zip(paths,motion["layers"])):
                load_layer(p,layer,i).close()
            extras=paths[1:]
        evidence=entry["hyperframes"].get("evidence")
        if evidence is not None:
            load_source(path,evidence["source"]).close()
        geo=entry["hyperframes"].get("map")
        if geo is not None:
            load_source(path,geo["source"]).close()
        graphic=entry["hyperframes"].get("infographic")
        if graphic is not None:
            load_source(path,graphic["source"]).close()
        jobs.append((index,path,frames,rows,motion,extras,evidence,geo,graphic))
    if preflight:
        return entries
    # Unique run-local asset paths. Never update the source manifest or source images.
    work=Path(tempfile.mkdtemp(prefix="nexus-hf-",dir=root))
    result=copy.deepcopy(entries)
    for index,path,frames,rows,motion,extras,evidence,geo,graphic in jobs:
        output=work/f"scene_{index+1:04d}.mp4"
        command=[sys.executable,str(CLIP),str(path),str(output),"--resolution",resolution,"--fps",str(fps),"--frames",str(frames)]
        for row in rows:
            command+=["--highlight",",".join(str(x) for x in row)]
        if motion is not None:
            manifest=work/f"motion_{index+1:04d}.json"
            manifest.write_text(json.dumps(motion),encoding="utf-8")
            command+=["--motion-manifest",str(manifest)]
            for p in extras:
                command+=["--motion-layer",str(p)]
        if evidence is not None:
            manifest=work/f"evidence_{index+1:04d}.json"
            manifest.write_text(json.dumps(evidence),encoding="utf-8")
            command+=["--evidence-manifest",str(manifest)]
        if geo is not None:
            manifest=work/f"map_{index+1:04d}.json"
            manifest.write_text(json.dumps(geo),encoding="utf-8")
            command+=["--map-manifest",str(manifest)]
        if graphic is not None:
            manifest=work/f"infographic_{index+1:04d}.json"
            manifest.write_text(json.dumps(graphic),encoding="utf-8")
            command+=["--infographic-manifest",str(manifest)]
        subprocess.run(command,check=True,timeout=920)
        e=result[index]
        relative=output.relative_to(root).as_posix()
        e.update(file_name=relative,video_file=relative,camera_policy="native",video_duration_mode="native",source_audio_enabled=False)
        e["assets"]={**(e.get("assets") or {}),"video_file":relative}
    return result
