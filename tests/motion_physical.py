"""Explicit synthetic CPU acceptance. No cloud credentials, no production sources."""
import hashlib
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


def main():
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
