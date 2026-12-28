"""CPU acceptance of all three infographic layouts; only synthetic data."""
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from PIL import Image
from test_nexus_infographic import fixture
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

def bright(p):
    r,g,b=p
    return r>135 and g>120 and b>95

def inspect(path,kind):
    raw=run("ffmpeg","-v","error","-i",path,"-vf","select=eq(n\\,0)+eq(n\\,11)+eq(n\\,29),scale=1280:720","-fps_mode","passthrough","-pix_fmt","rgb24","-f","rawvideo","-")
    size=1280*720*3
    assert len(raw)==size*3,len(raw)
    readings=[]
    for i in range(3):
        im=Image.frombytes("RGB",(1280,720),raw[i*size:(i+1)*size])
        citation=sum(bright(p) for p in im.crop((60,660,700,696)).getdata())
        if kind=="timeline":
            marks=[gold(im.getpixel((380,180))),cyan(im.getpixel((380,290)))]
            values=[sum(gold(p) for p in im.crop((65,145,345,199)).getdata()),sum(cyan(p) for p in im.crop((65,255,345,309)).getdata())]
        elif kind=="bars":
            marks=[gold(im.getpixel((550,195))),cyan(im.getpixel((550,301)))]
            values=[sum(gold(im.getpixel((x,195))) for x in range(468,1180)),sum(cyan(im.getpixel((x,301))) for x in range(468,1180))]
        else:
            marks=[gold(im.getpixel((64,220))),cyan(im.getpixel((674,220)))]
            values=[sum(gold(p) for p in im.crop((90,200,610,261)).getdata()),sum(cyan(p) for p in im.crop((700,200,1220,261)).getdata())]
        readings.append({"marks":marks,"values":values,"citation":citation})
    assert [r["marks"] for r in readings]==[[False,False],[True,False],[True,True]],readings
    assert readings[0]["values"]==[0,0] and readings[1]["values"][1]==0,readings
    assert all(r["citation"]>100 for r in readings),readings
    if kind=="bars":
        # Exactly 50% at frame 11, then final 100:50 comparison from a zero baseline.
        assert 340<=readings[1]["values"][0]<=370,readings
        assert 700<=readings[2]["values"][0]<=712 and 345<=readings[2]["values"][1]<=356,readings
    else:
        assert readings[1]["values"][0]>100 and readings[2]["values"][1]>100,readings
    return readings

def main():
    with tempfile.TemporaryDirectory(prefix="nexus-infographic-physical-") as directory:
        root=Path(directory)
        for kind in ("timeline","bars","metrics"):
            source=fixture(root,kind)
            for key in ("voiceover_file","voice_start","voice_end"):source.pop(key)
            original=json.dumps(source,sort_keys=True)
            digest=source["hyperframes"]["infographic"]["source"]["sha256"]
            for resolution,w,h in [("720p",1280,720),("4k",3840,2160)]:
                entry=prepare([source],root,"",30,resolution,lambda name,*_:root/name)[0]
                clip=root/entry["file_name"];report=probe_clip(clip,w,h,30,30)
                readings=inspect(clip,kind)
                target=root/(kind+"-"+resolution);target.mkdir()
                with patch.object(renderer,"cache_get",return_value=None),patch.object(renderer,"cache_put"):
                    segment,length,_,_=renderer.build_segment(entry,1,root,"",w,h,30,"ultrafast",24,0,0,{"enabled":False},target)
                assert length==1 and renderer.segment_is_valid(segment,(1,w,h,30)),length
                final=renderer.probe(segment)
                assert final["video_frames"]==30 and abs(final["video_duration"]-final["audio_duration"])<=1/30,final
                run("ffmpeg","-v","error","-xerror","-i",segment,"-f","null","-")
                print("NEXUS_INFO_PHYSICAL_PASS",json.dumps({"kind":kind,"resolution":resolution,"clip":report,"samples":readings,"segment_samples":inspect(segment,kind),"segment_frames":final["video_frames"],"av_delta_ms":abs(final["video_duration"]-final["audio_duration"])*1000,"segment_sha256":hashlib.sha256(segment.read_bytes()).hexdigest()}),flush=True)
            assert json.dumps(source,sort_keys=True)==original
            assert hashlib.sha256((root/"background.png").read_bytes()).hexdigest()==digest
        print("NEXUS_INFO_SOURCE_IMMUTABILITY_PASS",flush=True)
if __name__=="__main__":main()
