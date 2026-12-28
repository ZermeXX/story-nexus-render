"""Data-only map overlay: explicit coordinates on a verified local raster."""
import html
import math
import re
from pathlib import Path
from hyperframes.evidence import load_source, fitted

def _exact(v, keys):
    if not isinstance(v, dict) or set(v)!=set(keys):
        raise ValueError("Invalid Map fields")
    return v

def _point(v):
    if not isinstance(v,list) or len(v)!=2 or any(type(n) not in (int,float) or not math.isfinite(n) or not 0<=n<=1 for n in v):
        raise ValueError("Map coordinates must be normalized source pixels")
    return v

def _status(v):
    if v not in ("documented","hypothesis"):
        raise ValueError("Map classification required")

def read_map(value,frames):
    m=_exact(value,("version","source","routes","markers"))
    if (type(m["version"]) is not int or m["version"]!=1 or type(frames) is not int or not 1<=frames<=3600
            or not isinstance(m["routes"],list) or len(m["routes"])>4
            or not isinstance(m["markers"],list) or len(m["markers"])>12 or not (m["routes"] or m["markers"])):
        raise ValueError("Map requires 1–4 routes and/or 1–12 markers")
    source=_exact(m["source"],("file_name","sha256"))
    name,digest=source["file_name"],source["sha256"]
    if (not isinstance(name,str) or name!=name.strip() or len(name)>255 or any(c in name for c in "/\\:") or any(ord(c)<32 or ord(c)==127 for c in name)
            or not re.search(r"\.(png|jpe?g)$",name,re.I) or not isinstance(digest,str) or not re.fullmatch(r"[0-9a-f]{64}",digest)):
        raise ValueError("Invalid Map file name or SHA-256")
    for route in m["routes"]:
        r=_exact(route,("points","start","end","status"))
        if (not isinstance(r["points"],list) or not 2<=len(r["points"])<=32 or type(r["start"]) is not int or type(r["end"]) is not int
                or not 0<=r["start"]<=r["end"]-2 or r["end"]>frames):
            raise ValueError("Map route: 2–32 points and at least two frames")
        pts=[_point(p) for p in r["points"]]
        if any(math.dist(a,b)<.000001 for a,b in zip(pts,pts[1:])):
            raise ValueError("Map route has duplicate adjacent points")
        _status(r["status"])
    for marker in m["markers"]:
        a=_exact(marker,("point","frame","label","status"))
        _point(a["point"])
        if (type(a["frame"]) is not int or not 0<=a["frame"]<frames or not isinstance(a["label"],str)
                or a["label"]!=a["label"].strip() or not re.fullmatch(r"[ -~]{1,28}",a["label"])):
            raise ValueError("Map marker: valid frame and short English label required")
        _status(a["status"])
    return m

def map_composition(width,height,iw,ih,frames,fps,config):
    m=read_map(config,frames)
    left,top,w,h=fitted(iw,ih,0,0,width,height)
    def xy(p):
        return left+p[0]*w,top+p[1]*h
    scale=width/1280
    line=6*scale
    defs,objects,steps=[],[],[]
    colors={"documented":"#f2ba45","hypothesis":"#4edbe4"}
    for i,r in enumerate(m["routes"]):
        pts=[xy(p) for p in r["points"]]
        length=sum(math.dist(a,b) for a,b in zip(pts,pts[1:]))
        path="M "+" L ".join(f"{x:.6f} {y:.6f}" for x,y in pts)
        # A solid reveal mask preserves the dashed uncertainty style of the underlying path.
        defs.append(f'<mask id="mask{i}" maskUnits="userSpaceOnUse" x="0" y="0" width="{width}" height="{height}"><path id="reveal{i}" d="{path}" fill="none" stroke="white" stroke-width="{line*2.5:.6f}" stroke-linejoin="round" stroke-dasharray="{length:.9f} {length:.9f}" stroke-dashoffset="{length:.9f}"/></mask>')
        dash=f' stroke-dasharray="{line*2.4:.6f} {line*1.7:.6f}"' if r["status"]=="hypothesis" else ""
        objects.append(f'<g id="route{i}" opacity="0" mask="url(#mask{i})"><path d="{path}" fill="none" stroke="#15120d" stroke-width="{line*1.65:.6f}" stroke-linejoin="round"{dash}/><path d="{path}" fill="none" stroke="{colors[r["status"]]}" stroke-width="{line:.6f}" stroke-linejoin="round"{dash}/></g>')
        steps.append(f'tl.set("#route{i}",{{attr:{{opacity:1}}}},{r["start"]/fps:.12f});tl.to("#reveal{i}",{{attr:{{"stroke-dashoffset":0}},duration:{(r["end"]-r["start"]-1)/fps:.12f},ease:"none"}},{r["start"]/fps:.12f});')
    for i,a in enumerate(m["markers"]):
        x,y=xy(a["point"]);c=colors[a["status"]];radius=9*scale
        # Clamp label anchor to frame; coordinates of the actual pin remain exact.
        label=html.escape(a["label"],quote=True)
        label_x=max(8*scale,min(width-(len(a["label"])*15+16)*scale,x+15*scale))
        label_y=max(25*scale,min(height-10*scale,y-14*scale))
        shape=(f'<circle cx="{x:.6f}" cy="{y:.6f}" r="{radius:.6f}" fill="{c}" stroke="#15120d" stroke-width="{3*scale:.6f}"/>' if a["status"]=="documented" else
               f'<path d="M {x:.6f} {y-radius:.6f} L {x+radius:.6f} {y:.6f} L {x:.6f} {y+radius:.6f} L {x-radius:.6f} {y:.6f} Z" fill="{c}" stroke="#15120d" stroke-width="{3*scale:.6f}"/>')
        objects.append(f'<g id="pin{i}" opacity="0">{shape}<text x="{label_x:.6f}" y="{label_y:.6f}" fill="{c}" class="label">{label}</text></g>')
        steps.append(f'tl.set("#pin{i}",{{attr:{{opacity:1}}}},{a["frame"]/fps:.12f});')
    # Explicit legend protects the distinction between facts and hypotheses.
    statuses={r["status"] for r in m["routes"]+m["markers"]}
    legend=[]
    for i,status in enumerate(s for s in ("documented","hypothesis") if s in statuses):
        yy=(30+i*32)*scale
        dash=f' stroke-dasharray="{9*scale} {6*scale}"' if status=="hypothesis" else ""
        legend.append(f'<path d="M {18*scale} {yy-6*scale} h {32*scale}" stroke="{colors[status]}" stroke-width="{line}"{dash}/><text x="{60*scale}" y="{yy}" fill="{colors[status]}" class="label">{status.capitalize()}</text>')
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<style>*{{box-sizing:border-box}}html,body{{margin:0;background:#15120d;overflow:hidden}}#root{{position:relative;width:{width}px;height:{height}px;overflow:hidden}}#scan{{position:absolute;left:{left:.6f}px;top:{top:.6f}px;width:{w:.6f}px;height:{h:.6f}px;object-fit:contain}}svg{{position:absolute;inset:0}}.label{{font-family:'DejaVu Sans',sans-serif;font-size:{22*scale}px;font-weight:bold;paint-order:stroke;stroke:#15120d;stroke-width:{4*scale}px;stroke-linejoin:round}}</style></head>
<body><div id="root" data-composition-id="main" data-start="0" data-duration="{frames/fps:.12f}" data-width="{width}" data-height="{height}" data-fps="{fps}">
<img id="scan" src="source.png" alt="Map source"><svg width="{width}" height="{height}" viewBox="0 0 {width} {height}"><defs>{"".join(defs)}</defs>{"".join(objects)}{"".join(legend)}</svg></div>
<script src="gsap.min.js"></script><script>window.__timelines=window.__timelines||{{}};const tl=gsap.timeline({{paused:true}});tl.to({{}},{{duration:{frames/fps:.12f}}},0);{"".join(steps)}window.__timelines.main=tl;</script></body></html>"""

def prepare_map(path,work,width,height,frames,fps,config):
    if Path(path).resolve()==(work/"source.png").resolve():
        raise ValueError("Map source must be separate from generated assets")
    m=read_map(config,frames)
    with load_source(path,m["source"]) as image:
        iw,ih=image.size
        image.save(work/"source.png",format="PNG",icc_profile=image.info.get("icc_profile"))
    return map_composition(width,height,iw,ih,frames,fps,m)
