"""Explicit synthetic CPU acceptance. No cloud credentials, no production sources."""
import hashlib
import math
import json
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from PIL import Image, ImageDraw
from hyperframes_stage import prepare
from hyperframes.clip import probe_clip
import assemble_scenes as renderer


def run(*args):
    return subprocess.check_output([str(a) for a in args])


def centers(path):
    raw=run("ffmpeg","-v","error","-i",path,"-vf","select=eq(n\\,0)+eq(n\\,15)+eq(n\\,29),scale=320:180", "-fps_mode","passthrough","-pix_fmt","rgb24","-f","rawvideo","-")
    size=320*180*3
    assert len(raw)==size*3,len(raw)
    values=[]
    for n in range(3):
        im=Image.frombytes("RGB",(320,180),raw[n*size:(n+1)*size])
        red=[];green=[];yellow=[]
        for i,(r,g,b) in enumerate(im.getdata()):
            if r>150 and g<80 and b<80:red.append(i%320)
            if g>150 and r<80 and b<80:green.append(i%320)
            if r>150 and g>150 and b<80:yellow.append(i%320)
        assert len(red)>80 and len(green)>80 and len(yellow)>40,(len(red),len(green),len(yellow))
        values.append((sum(red)/len(red),sum(green)/len(green),sum(yellow)/len(yellow)))
    assert values[0][0]>values[1][0]+5>values[2][0]+10,values
    assert values[0][1]+5<values[1][1]<values[2][1]-5,values
    assert values[0][2]+2<values[1][2]<values[2][2]-2,values
    return values


def gear_scene(root):
    """Synthetic 2:1 train for Antikythera motion QA, not a historical reconstruction."""
    layers = []
    for i, (cx, teeth, phase) in enumerate([(0,0,0),(480,40,0),(840,20,9)]):
        path = root / f"train{i}.png"
        im = Image.new("RGBA",(1280,720), "#222222" if not i else (0,0,0,0))
        layer = {"file_name":path.name,"keyframes":[[0,0,0,1,1],[29,0,0,1,1]]}
        if i:
            draw = ImageDraw.Draw(im)
            points = []
            for j in range(teeth):
                for offset,delta in [(-.5,-8),(-.29,-8),(-.16,7),(.16,7),(.29,-8)]:
                    a = math.tau*(j+offset)/teeth
                    r = 6*teeth+delta
                    points.append((cx+r*math.cos(a),360+r*math.sin(a)))
            draw.polygon(points,fill="#CAA65C")
            for radius,color in [(5*teeth,"#493623"),(5*teeth-5,"#967543"),(24,"#222222")]:
                draw.ellipse((cx-radius,360-radius,cx+radius,360+radius),fill=color)
            x = cx+4*teeth
            draw.ellipse((x-12,348,x+12,372),fill="red" if i==1 else "#00ff00")
            layer.update(pivot=[cx/1280,.5],gear={"teeth":teeth,"phase":phase,
                                                "drive":{"rpm":20} if i==1 else 1})
        im.save(path)
        layer["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        layers.append(layer)
    return {"scene_id":"train","file_name":"train0.png","duration_sec":1,
            "hyperframes":{"version":"0.10.75","frames":30,"highlights":[],
                           "motion":{"version":2,"effects":[],"layers":layers}}}


def check_train(clip):
    probe_clip(clip,3840,2160,30,30)
    raw = run("ffmpeg","-v","error","-xerror","-i",clip,"-vf","scale=640:360",
              "-fps_mode","passthrough","-pix_fmt","rgb24","-f","rawvideo","-")
    size = 640*360*3
    assert len(raw)==30*size
    worst = 0
    for f in range(30):
        im = Image.frombytes("RGB",(640,360),raw[f*size:(f+1)*size])
        for channel,cx,r,angle in [(0,240,80,4*f),(1,420,40,9-8*f)]:
            a = math.radians(angle)
            x,y = cx+r*math.cos(a),180+r*math.sin(a)
            left,top = round(x)-12,round(y)-12
            crop = im.crop((left,top,left+25,top+25))
            markers = [(left+j%25+.5,top+j//25+.5) for j,p in enumerate(crop.getdata())
                       if p[channel]>175 and p[1-channel]<75 and p[2]<75]
            assert len(markers)>40,(f,channel,len(markers))
            u,v = [sum(col)/len(col) for col in zip(*markers)]
            worst = max(worst,math.hypot(u-x,v-y))
    assert worst < 2, worst
    return worst


def train_acceptance(root):
    # Linux process group RSS is sampled, with shared mappings counted per process.
    import os
    import threading
    stop = threading.Event()
    peak = 0
    def monitor():
        nonlocal peak
        while not stop.is_set():
            rss = 0
            for path in Path("/proc").glob("[0-9]*/statm"):
                try:
                    if os.getpgid(int(path.parent.name)) == os.getpgrp():
                        rss += int(path.read_text().split()[1])*os.sysconf("SC_PAGE_SIZE")
                except (OSError,IndexError,ValueError):
                    continue
            peak = max(peak,rss)
            stop.wait(.1)
    sampler = threading.Thread(target=monitor,daemon=True)
    sampler.start()
    try:
        entry = prepare([gear_scene(root)],root,"",30,"4k",lambda name,*_:root/name)[0]
        error = check_train(root/entry["file_name"])
    finally:
        stop.set()
        sampler.join()
        print("TRAIN_SAMPLED_GROUP_RSS_MIB",round(peak/2**20,1),flush=True)
    assert 0 < peak <= 4.7*2**30, peak
    print("TRAIN_UHD_PASS frames=30 max_error_at_640px=",error,flush=True)


def main():
    with tempfile.TemporaryDirectory(prefix="nexus-train-") as tmp:
        train_acceptance(Path(tmp))
    with tempfile.TemporaryDirectory(prefix="nexus-motion-physical-") as directory:
        root=Path(directory)
        bg=root/"bg.jpg";mid=root/"mid.png";fg=root/"fg.png"
        back=Image.new("RGB",(640,360),(24,35,90));ImageDraw.Draw(back).rectangle((90,250,150,300),fill=(255,255,0));back.save(bg)
        for path,box,color in [(mid,(120,80,200,160),(255,0,0,255)),(fg,(380,200,460,280),(0,255,0,255))]:
            im=Image.new("RGBA",(640,360));ImageDraw.Draw(im).rectangle(box,fill=color);im.save(path)
        digests={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in [bg,mid,fg]}
        keys=[[[0,0,0,1.12,1],[29,.04,0,1.12,1]],[[0,0,0,1,1],[29,-.10,0,1,1]],[[0,0,0,1,1],[29,.14,0,1,1]]]
        layers=[{"file_name":p.name,"sha256":digests[p.name],"keyframes":k} for p,k in zip([bg,mid,fg],keys)]
        source={"scene_id":"motion","file_name":"bg.jpg","duration_sec":1,"hyperframes":{"version":"0.10.75","frames":30,"highlights":[],"motion":{"version":1,"layers":layers}}}
        before=json.dumps(source,sort_keys=True)
        for resolution,w,h in [("720p",1280,720),("4k",3840,2160)]:
            entry=prepare([source],root,"",30,resolution,lambda name,*_:root/name)[0]
            clip=root/entry["file_name"]
            report=probe_clip(clip,w,h,30,30)
            visual=centers(clip)
            target=root/resolution;target.mkdir()
            with patch.object(renderer,"cache_get",return_value=None),patch.object(renderer,"cache_put"):
                segment,length,_,_=renderer.build_segment(entry,1,root,"",w,h,30,"ultrafast",24,0,0,{"enabled":False},target)
            assert length==1 and renderer.segment_is_valid(segment,(1,w,h,30)),length
            final=renderer.probe(segment)
            assert final["video_frames"]==30 and abs(final["video_duration"]-final["audio_duration"])<=1/30,final
            run("ffmpeg","-v","error","-xerror","-i",segment,"-f","null","-")
            final_visual=centers(segment)
            print("NEXUS_MOTION_PHYSICAL_PASS",json.dumps({"resolution":resolution,"clip":report,"clip_centers":visual,"segment_centers":final_visual,"segment_frames":final["video_frames"],"av_delta_ms":abs(final["video_duration"]-final["audio_duration"])*1000,"segment_sha256":hashlib.sha256(segment.read_bytes()).hexdigest()}),flush=True)
        assert json.dumps(source,sort_keys=True)==before
        assert all(hashlib.sha256((root/name).read_bytes()).hexdigest()==digest for name,digest in digests.items())
        print("NEXUS_MOTION_SOURCE_IMMUTABILITY_PASS",flush=True)

if __name__=="__main__":main()
