"""Synthetic map CPU acceptance; inspect decoded native segments, timing and source digest."""
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from PIL import Image
from test_nexus_map import fixture
from hyperframes_stage import prepare
from hyperframes.clip import probe_clip
import assemble_scenes as renderer

def run(*args):
    return subprocess.check_output([str(a) for a in args])

def gold(p):
    r,g,b=p
    return r>160 and g>100 and r>g+20 and b<115

def cyan(p):
    r,g,b=p
    return r<125 and g>150 and b>150

def inspect(path):
    raw=run("ffmpeg","-v","error","-i",path,"-vf","select=eq(n\\,0)+eq(n\\,11)+eq(n\\,29),scale=1280:720","-fps_mode","passthrough","-pix_fmt","rgb24","-f","rawvideo","-")
    size=1280*720*3
    assert len(raw)==size*3,len(raw)
    readings=[]
    for i in range(3):
        im=Image.frombytes("RGB",(1280,720),raw[i*size:(i+1)*size])
        # 4:3 raster fitted into 16:9: x=160+960*x, y=720*y.
        route=[gold(im.getpixel((x,288))) for x in (350,900)]
        pins=[gold(im.getpixel((333,540))),cyan(im.getpixel((966,540)))]
        dash=[cyan(im.getpixel((736,y))) for y in range(444,599)]
        legend=sum(cyan(p) for p in im.crop((12,36,260,68)).getdata())
        readings.append({"route":route,"pins":pins,"dash_on":sum(dash),"dash_off":len(dash)-sum(dash),"legend":legend})
    assert readings[0]["route"]==[False,False] and readings[0]["pins"]==[False,False] and readings[0]["dash_on"]==0,readings
    assert readings[1]["route"]==[True,False] and readings[1]["pins"]==[True,False] and readings[1]["dash_on"]==0,readings
    assert readings[2]["route"]==[True,True] and readings[2]["pins"]==[True,True],readings
    assert readings[2]["dash_on"]>35 and readings[2]["dash_off"]>25,readings
    assert all(r["legend"]>100 for r in readings),readings
    return readings

def main():
    with tempfile.TemporaryDirectory(prefix="nexus-map-physical-") as directory:
        root=Path(directory)
        source=fixture(root)
        for key in ("voiceover_file","voice_start","voice_end"):source.pop(key)
        original=json.dumps(source,sort_keys=True)
        digest=source["hyperframes"]["map"]["source"]["sha256"]
        for resolution,w,h in [("720p",1280,720),("4k",3840,2160)]:
            entry=prepare([source],root,"",30,resolution,lambda name,*_:root/name)[0]
            clip=root/entry["file_name"];report=probe_clip(clip,w,h,30,30)
            readings=inspect(clip)
            target=root/resolution;target.mkdir()
            with patch.object(renderer,"cache_get",return_value=None),patch.object(renderer,"cache_put"):
                segment,length,_,_=renderer.build_segment(entry,1,root,"",w,h,30,"ultrafast",24,0,0,{"enabled":False},target)
            assert length==1 and renderer.segment_is_valid(segment,(1,w,h,30)),length
            final=renderer.probe(segment)
            assert final["video_frames"]==30 and abs(final["video_duration"]-final["audio_duration"])<=1/30,final
            run("ffmpeg","-v","error","-xerror","-i",segment,"-f","null","-")
            print("NEXUS_MAP_PHYSICAL_PASS",json.dumps({"resolution":resolution,"clip":report,"samples":readings,"segment_samples":inspect(segment),"segment_frames":final["video_frames"],"av_delta_ms":abs(final["video_duration"]-final["audio_duration"])*1000,"segment_sha256":hashlib.sha256(segment.read_bytes()).hexdigest()}),flush=True)
        assert json.dumps(source,sort_keys=True)==original
        assert hashlib.sha256((root/"map.png").read_bytes()).hexdigest()==digest
        print("NEXUS_MAP_SOURCE_IMMUTABILITY_PASS",flush=True)
if __name__=="__main__":main()
