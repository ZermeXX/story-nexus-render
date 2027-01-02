"""Data-only Nexus Motion v1/v2. No external HTML, scripts or assets."""
import hashlib
import io
import json
import math
from pathlib import Path
import re

from PIL import Image

MAX_BYTES = 80 * 1024 * 1024


def _number(x, lo, hi):
    return type(x) in (int, float) and lo <= x <= hi


def _angles(layer, layers, index, fps=1):
    """Pivot in canvas fractions. External gear pairs use fixed centres and linear time."""
    keys = layer["keyframes"]
    pivot = layer.get("pivot", [.5, .5])
    if not isinstance(pivot, list) or len(pivot) != 2 or not all(_number(v, 0, 1) for v in pivot):
        raise ValueError("Invalid joint pivot")
    if "gear" not in layer:
        angles = layer.get("angles", [0] * len(keys))
        if not isinstance(angles, list) or len(angles) != len(keys) or not all(_number(v,-3600,3600) for v in angles):
            raise ValueError("One angle per keyframe required")
        return angles
    rpm = _gear_speed(layers, index)
    return [layer["gear"]["phase"] + 6 * rpm * k[0] / fps for k in keys]


def _gear_speed(layers, index):
    layer = layers[index]
    keys = layer["keyframes"]
    gear = layer["gear"]
    if ("angles" in layer or not isinstance(gear, dict) or set(gear) != {"teeth","phase","drive"}
            or type(gear["teeth"]) is not int or not 4 <= gear["teeth"] <= 500
            or not _number(gear["phase"], -360, 360)
            or any(k[1:4] != [0,0,1] for k in keys)):
        raise ValueError("Invalid gear or moving axle")
    drive = gear["drive"]
    if isinstance(drive, dict) and set(drive) == {"rpm"} and _number(drive["rpm"], -120, 120):
        rpm = drive["rpm"]
    elif type(drive) is int and 0 < drive < index and "gear" in layers[drive]:
        rpm = -_gear_speed(layers, drive) * layers[drive]["gear"]["teeth"] / gear["teeth"]
    else:
        raise ValueError("Drive must specify rpm or an earlier gear index")
    if abs(rpm) > 120 + 1e-9:
        raise ValueError("Excessive gear speed")
    return rpm


def _atmosphere(effects, duration, tags, steps):
    # Fixed positions and timeline tweens keep frame seeking deterministic.
    for kind in effects:
        for i in range(1 if kind == "light" else 8):
            name = f"{kind}{i}"
            if kind == "waves":
                style = (f"left:-10%;top:{75+i*3}%;width:120%;height:2%;"
                         "border-top:2px solid #b6ecff88;border-radius:50%")
                props = {"yPercent": -80, "xPercent": 5}
            else:
                light = kind == "light"
                color = "#ffe7ab66" if light else "#e4f0ff30"
                style = (f"left:{-30 if light else (i*31)%110-40}%;top:{-40 if light else 30+i*6}%;"
                         f"width:80%;height:{120 if light else 35}%;"
                         f"background:radial-gradient(ellipse,{color},transparent 70%)")
                props = {"xPercent": 35, "opacity": .35}
            tags.append(f'<div id="{name}" style="position:absolute;{style}"></div>')
            period = {"waves": 1.4, "fog": 7, "light": 5}[kind] + i*.09
            cycles = max(1, math.ceil(duration / period))
            props.update(duration=duration/cycles, repeat=cycles-1, yoyo=True, ease="sine.inOut")
            steps.append(f'tl.to("#{name}",{json.dumps(props)},0);')


def read_motion(value, frames):
    extended = isinstance(value, dict) and value.get("version") == 2
    fields = {"version","layers"}
    if extended:
        fields.add("effects")
        fx = value.get("effects")
        if (not isinstance(fx,list) or len(fx)>3 or any(x not in ("fog","waves","light") for x in fx)
                or len(set(fx)) != len(fx)):
            raise ValueError("Invalid atmospheric effects")
    if (not isinstance(value, dict) or set(value) != fields
            or type(value["version"]) is not int or value["version"] not in (1,2)
            or type(frames) is not int or not 2 <= frames <= 3600
            or not isinstance(value["layers"], list) or not 2 <= len(value["layers"]) <= (6 if extended else 3)):
        raise ValueError("Invalid Nexus Motion composition")
    names = set()
    for i, layer in enumerate(value["layers"]):
        required = {"file_name", "sha256", "keyframes"}
        optional = {"angles","pivot","gear"} if extended and i else set()
        if not isinstance(layer, dict) or not required <= set(layer) <= required | optional:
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
                    or any(type(n) not in (int, float) or not _number(n,-10000,10000) for n in key)):
                raise ValueError("Invalid Motion keyframe")
            f, x, y, scale, opacity = key
            if (int(f)!=f or not last < f < frames or abs(x)>.2 or abs(y)>.2
                    or not 1<=scale<=1.5 or not 0<=opacity<=1
                    or (i==0 and (opacity!=1 or abs(x)>(scale-1)/2+1e-9 or abs(y)>(scale-1)/2+1e-9))):
                raise ValueError("Invalid Motion keyframe bounds or background coverage")
            last = f
        if keys[0][0]!=0 or last!=frames-1:
            raise ValueError("Motion keyframes must span entire scene")
        if extended and i:
            _angles(layer, value["layers"], i)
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
        keys=layer["keyframes"]
        rotations = {}
        if config["version"] == 2 and i:
            rotations = dict(zip((k[0] for k in keys), _angles(layer, config["layers"], i, fps)))
            x,y = layer.get("pivot",[.5,.5])
            steps.append(f'tl.set("{selector}",{{transformOrigin:"{100*x}% {100*y}%"}},0);')
        def transform(k):
            return {"x":k[1]*width,"y":k[2]*height,"scale":k[3],"opacity":k[4],"force3D":False, **({"rotation":rotations[k[0]]} if rotations else {})}
        steps.append(f'tl.set("{selector}",{json.dumps(transform(keys[0]))},0);')
        for a,b in zip(keys, keys[1:]):
            props={**transform(b),"duration":(b[0]-a[0])/fps,"ease":"none" if "gear" in layer else "sine.inOut","immediateRender":False}
            steps.append(f'tl.to("{selector}",{json.dumps(props)},{a[0]/fps:.12f});')
    _atmosphere(config.get("effects", []), (frames-1)/fps, tags, steps)
    if config["version"] == 2:
        # A paused timeline can skip time-zero sets on its first seek(0).
        steps.append("tl.render(0,true,true);")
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
