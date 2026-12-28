"""Fixed-layout, non-generative archival evidence from a verified raster."""
import hashlib
import html
import io
import math
from pathlib import Path
import re
from PIL import Image
from hyperframes.motion import MAX_BYTES


def read_evidence(value, frames):
    if (not isinstance(value,dict) or set(value)!={"version","source","items"} or type(value["version"]) is not int
            or value["version"]!=1 or type(frames) is not int or not 4<=frames<=3600
            or not isinstance(value["items"],list) or not 1<=len(value["items"])<=8):
        raise ValueError("Invalid Evidence recipe")
    source=value["source"]
    if not isinstance(source,dict) or set(source)!={"file_name","sha256"}:
        raise ValueError("Invalid Evidence source")
    name,digest=source["file_name"],source["sha256"]
    if (not isinstance(name,str) or name!=name.strip() or len(name)>255
            or any(c in name for c in "/\\:") or any(ord(c)<32 or ord(c)==127 for c in name)
            or not re.search(r"\.(png|jpe?g)$",name,re.I)
            or not isinstance(digest,str) or not re.fullmatch(r"[0-9a-f]{64}",digest)):
        raise ValueError("Invalid Evidence file name or SHA-256")
    prev=0
    for item in value["items"]:
        if not isinstance(item,dict) or set(item)!={"region","start","end","caption"}:
            raise ValueError("Invalid Evidence item")
        r,start,end,caption=(item[k] for k in ("region","start","end","caption"))
        if (not isinstance(r,list) or len(r)!=4 or any(type(v) not in (int,float) or not math.isfinite(v) for v in r)
                or type(start) is not int or type(end) is not int or not prev<=start<=end-4 or end>frames
                or not isinstance(caption,str) or caption!=caption.strip() or not re.fullmatch(r"[ -~]{1,84}",caption)):
            raise ValueError("Invalid Evidence interval or caption")
        x,y,w,h=r
        if min(x,y)<0 or min(w,h)<.01 or x+w>1 or y+h>1:
            raise ValueError("Invalid Evidence region")
        prev=end
    return value


def load_source(path, source):
    path=Path(path)
    if path.name!=source["file_name"] or path.stat().st_size>MAX_BYTES:
        raise ValueError("Evidence source name or size mismatch")
    with path.open("rb") as f:
        raw=f.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES or hashlib.sha256(raw).hexdigest()!=source["sha256"]:
        raise ValueError("Evidence SHA-256 mismatch")
    with Image.open(io.BytesIO(raw)) as image:
        if (image.format not in ("PNG","JPEG") or getattr(image,"n_frames",1)!=1
                or image.width*image.height>40_000_000 or image.getexif().get(274,1)!=1):
            raise ValueError("Unsupported Evidence raster")
        result=image.convert("RGBA")
        if image.info.get("icc_profile"):
            result.info["icc_profile"]=image.info["icc_profile"]
        return result


def pixel_box(region, iw, ih):
    x,y,w,h=region
    return (math.floor(x*iw),math.floor(y*ih),min(iw,math.ceil((x+w)*iw)),min(ih,math.ceil((y+h)*ih)))


def fitted(iw,ih,x,y,w,h):
    scale=min(w/iw,h/ih)
    return x+(w-iw*scale)/2,y+(h-ih*scale)/2,iw*scale,ih*scale


def evidence_composition(width,height,iw,ih,frames,fps,config):
    config=read_evidence(config,frames)
    fw,fh=width,height
    fx,fy,sw,sh=fitted(iw,ih,0,0,fw,fh)
    lx,ly,lw,lh=fitted(iw,ih,fw*.035,fh*.10,fw*.52,fh*.8)
    panel_x,panel_y,panel_w,panel_h=fw*.61,fh*.12,fw*.35,fh*.64
    def geom(x,y,w,h):
        return f"left:{x:.5f}px;top:{y:.5f}px;width:{w:.5f}px;height:{h:.5f}px"
    blocks,steps=[],[]
    for i,item in enumerate(config["items"]):
        x1,y1,x2,y2=pixel_box(item["region"],iw,ih)
        bx,by,bw,bh=lx+x1*lw/iw,ly+y1*lh/ih,(x2-x1)*lw/iw,(y2-y1)*lh/ih
        cx,cy,cw,ch=fitted(x2-x1,y2-y1,panel_x,panel_y,panel_w,panel_h)
        # Full source is always present and unobscured except for the non-destructive outline.
        blocks.append(f'''<div class="evidence" id="e{i}">
<img class="raster" src="source.png" style="{geom(lx,ly,lw,lh)}" alt="">
<div class="mark" style="{geom(bx,by,bw,bh)}"></div>
<svg class="pointer" width="{width}" height="{height}" viewBox="0 0 {width} {height}" aria-hidden="true"><path d="M {bx+bw:.5f} {by+bh/2:.5f} L {panel_x-0.025*fw:.5f} {panel_y+panel_h/2:.5f} L {panel_x:.5f} {panel_y+panel_h/2:.5f}" fill="none" stroke="#d6ad58" stroke-width="{max(2,fw//640)}"/><path d="M {panel_x:.5f} {panel_y+panel_h/2:.5f} l {-fw*.009:.5f} {-fw*.005:.5f} m {fw*.009:.5f} {fw*.005:.5f} l {-fw*.009:.5f} {fw*.005:.5f}" fill="none" stroke="#d6ad58" stroke-width="{max(2,fw//640)}"/></svg>
<div class="inset" style="{geom(panel_x,panel_y,panel_w,panel_h)}"></div>
<img class="raster" src="crop{i}.png" style="{geom(cx,cy,cw,ch)}" alt="">
<div id="cap{i}" class="caption">{html.escape(item["caption"],quote=True)}</div></div>''')
        start,end=item["start"],item["end"]
        fade=min(4,(end-start)//2)
        steps.append(f'tl.set("#e{i}",{{opacity:1}},{start/fps:.12f});tl.set("#cap{i}",{{opacity:0}},{start/fps:.12f});tl.to("#cap{i}",{{opacity:1,duration:{fade/fps:.12f},ease:"sine.out"}},{start/fps:.12f});tl.set("#e{i}",{{opacity:0}},{end/fps:.12f});')
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<style>*{{box-sizing:border-box}}html,body{{margin:0;background:#15120d;overflow:hidden}}#root{{position:relative;width:{width}px;height:{height}px;overflow:hidden}}.raster{{position:absolute;object-fit:contain}}.evidence{{position:absolute;inset:0;background:#15120d;opacity:0}}.mark{{position:absolute;border:{max(3,fw//480)}px solid #d6ad58;z-index:1}}.pointer{{position:absolute;inset:0;pointer-events:none;z-index:2}}.inset{{position:absolute;border:{max(2,fw//640)}px solid #d6ad58;background:#201b13}}.caption{{position:absolute;left:{panel_x:.5f}px;top:{fh*.79:.5f}px;width:{panel_w:.5f}px;height:{fh*.19:.5f}px;font-family:'DejaVu Sans',sans-serif;font-size:{fw*.018:.5f}px;line-height:1.25;overflow-wrap:anywhere;color:#f0dfb5;text-align:left;opacity:0}}</style></head>
<body><div id="root" data-composition-id="main" data-start="0" data-duration="{frames/fps:.12f}" data-width="{width}" data-height="{height}" data-fps="{fps}">
<img class="raster" src="source.png" style="{geom(fx,fy,sw,sh)}" alt="">{"".join(blocks)}</div><script src="gsap.min.js"></script><script>
window.__timelines=window.__timelines||{{}};const tl=gsap.timeline({{paused:true}});tl.to({{}},{{duration:{frames/fps:.12f}}},0);{"".join(steps)}window.__timelines.main=tl;
</script></body></html>"""


def prepare_evidence(path,work,width,height,frames,fps,config):
    if path.resolve()==(work/"source.png").resolve():
        raise ValueError("Evidence source must be separate from generated assets")
    config=read_evidence(config,frames)
    with load_source(path,config["source"]) as im:
        iw,ih=im.size
        im.save(work/"source.png",format="PNG",icc_profile=im.info.get("icc_profile"))
        for i,item in enumerate(config["items"]):
            with im.crop(pixel_box(item["region"],iw,ih)) as crop:
                crop.save(work/f"crop{i}.png",format="PNG",icc_profile=im.info.get("icc_profile"))
    return evidence_composition(width,height,iw,ih,frames,fps,config)
