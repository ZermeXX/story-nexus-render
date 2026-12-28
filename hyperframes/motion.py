"""Data-only Nexus Motion v1. No external HTML, scripts or assets."""
import hashlib
import io
import json
import math
from pathlib import Path
import re

from PIL import Image

MAX_BYTES = 80 * 1024 * 1024


def read_motion(value, frames):
    if (not isinstance(value, dict) or set(value) != {"version", "layers"}
            or type(value["version"]) is not int or value["version"] != 1
            or type(frames) is not int or not 2 <= frames <= 3600
            or not isinstance(value["layers"], list) or not 2 <= len(value["layers"]) <= 3):
        raise ValueError("Invalid Nexus Motion composition")
    names = set()
    for i, layer in enumerate(value["layers"]):
        if not isinstance(layer, dict) or set(layer) != {"file_name", "sha256", "keyframes"}:
            raise ValueError("Invalid Motion layer")
        name, digest, keys = layer["file_name"], layer["sha256"], layer["keyframes"]
        if (not isinstance(name, str) or name != name.strip() or len(name) > 255
                or any(c in name for c in "/\\:") or any(ord(c)<32 or ord(c)==127 for c in name)
                or not re.search(r"\.(png|jpe?g)$", name, re.I)
                or name.lower() in names or (i and not name.lower().endswith(".png"))
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError("Invalid Motion layer name or SHA-256")
        names.add(name.lower())
        if not isinstance(keys, list) or not 2 <= len(keys) <= 8:
            raise ValueError("Invalid Motion keyframe count")
        last = -1
        for key in keys:
            if (not isinstance(key, list) or len(key) != 5
                    or any(type(n) not in (int, float) or not math.isfinite(n) for n in key)):
                raise ValueError("Invalid Motion keyframe")
            f, x, y, scale, opacity = key
            if (int(f)!=f or not last < f < frames or abs(x)>.2 or abs(y)>.2
                    or not 1<=scale<=1.5 or not 0<=opacity<=1
                    or (i==0 and (opacity!=1 or abs(x)>(scale-1)/2+1e-9 or abs(y)>(scale-1)/2+1e-9))):
                raise ValueError("Invalid Motion keyframe bounds or background coverage")
            last = f
        if keys[0][0]!=0 or last!=frames-1:
            raise ValueError("Motion keyframes must span entire scene")
    return value


def load_layer(path, layer, index):
    path = Path(path)
    if path.name != layer["file_name"] or path.stat().st_size > MAX_BYTES:
        raise ValueError("Motion layer name or size mismatch")
    with path.open("rb") as f:
        raw = f.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES or hashlib.sha256(raw).hexdigest()!=layer["sha256"]:
        raise ValueError("Motion layer SHA-256 mismatch")
    with Image.open(io.BytesIO(raw)) as im:
        if (im.format not in ("PNG","JPEG") or (index and im.format!="PNG") or getattr(im,"n_frames",1)!=1
                or im.width*im.height>24_000_000 or im.width*9!=im.height*16 or im.getexif().get(274,1)!=1):
            raise ValueError("Motion layer must be a single 16:9 raster with normalized orientation")
        result=im.convert("RGBA")
        alpha=result.getchannel("A").getextrema()
        if (index==0 and alpha!=(255,255)) or (index>0 and (alpha[0]==255 or alpha[1]==0)):
            raise ValueError("Motion needs opaque background and nonempty transparent overlays")
        if im.info.get("icc_profile"):
            result.info["icc_profile"]=im.info["icc_profile"]
        return result


def motion_composition(width, height, frames, fps, config):
    config=read_motion(config,frames)
    tags, steps=[],[]
    for i,layer in enumerate(config["layers"]):
        selector=f"#layer{i}"
        tags.append(f'<img id="layer{i}" class="layer" src="layer{i}.png" alt="">')
        def transform(k):
            return {"x":k[1]*width,"y":k[2]*height,"scale":k[3],"opacity":k[4],"force3D":False}
        keys=layer["keyframes"]
        steps.append(f'tl.set("{selector}",{json.dumps(transform(keys[0]))},0);')
        for a,b in zip(keys, keys[1:]):
            props={**transform(b),"duration":(b[0]-a[0])/fps,"ease":"sine.inOut","immediateRender":False}
            steps.append(f'tl.to("{selector}",{json.dumps(props)},{a[0]/fps:.12f});')
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<style>*{{box-sizing:border-box}}html,body{{margin:0;background:#15120d;overflow:hidden}}#root{{position:relative;width:{width}px;height:{height}px;overflow:hidden}}.layer{{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;transform-origin:center center}}</style></head>
<body><div id="root" data-composition-id="main" data-start="0" data-duration="{frames/fps:.12f}" data-width="{width}" data-height="{height}" data-fps="{fps}">
{"".join(tags)}</div><script src="gsap.min.js"></script><script>
window.__timelines=window.__timelines||{{}};
const tl=gsap.timeline({{paused:true}});
tl.to({{}},{{duration:{frames/fps:.12f}}},0);
{"".join(steps)}
window.__timelines.main=tl;
</script></body></html>"""
