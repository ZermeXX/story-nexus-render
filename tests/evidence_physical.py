"""Synthetic evidence: verified crops, ordered intervals, full decoded native handoff."""
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from PIL import Image
from test_nexus_evidence import fixture
from hyperframes_stage import prepare
from hyperframes.clip import probe_clip
import assemble_scenes as renderer

def run(*args):
    return subprocess.check_output([str(a) for a in args])

def inspect_frames(path):
    raw=run("ffmpeg","-v","error","-i",path,"-vf","select=eq(n\\,0)+eq(n\\,8)+eq(n\\,15)+eq(n\\,22)+eq(n\\,29),scale=1280:720","-fps_mode","passthrough","-pix_fmt","rgb24","-f","rawvideo","-")
    size=1280*720*3
    assert len(raw)==size*5,len(raw)
    readings=[]
    for i in range(5):
        im=Image.frombytes("RGB",(1280,720),raw[i*size:(i+1)*size])
        inset=im.getpixel((1004,316))
        caption=sum(1 for r,g,b in im.crop((784,572,1220,716)).getdata() if r>140 and g>120 and b>65)
        readings.append((inset,caption))
    for i in (0,2,4):
        r,g,b=readings[i][0]
        assert b>r+30 and b>g+30,readings
    r,g,b=readings[1][0];assert r>150 and g<60 and b<60,readings
    r,g,b=readings[3][0];assert g>150 and r<60 and b<60,readings
    assert readings[1][1]>640 and readings[3][1]>640,readings
    assert all(readings[i][1]<40 for i in (0,2,4)),readings
    return readings

def main():
    with tempfile.TemporaryDirectory(prefix="nexus-evidence-physical-") as directory:
        root=Path(directory)
        source=fixture(root);source.pop("voiceover_file");source.pop("voice_start");source.pop("voice_end")
        original=json.dumps(source,sort_keys=True)
        digest=source["hyperframes"]["evidence"]["source"]["sha256"]
        for resolution,w,h in [("720p",1280,720),("4k",3840,2160)]:
            entry=prepare([source],root,"",30,resolution,lambda name,*_:root/name)[0]
            clip=root/entry["file_name"];report=probe_clip(clip,w,h,30,30)
            readings=inspect_frames(clip)
            target=root/resolution;target.mkdir()
            with patch.object(renderer,"cache_get",return_value=None),patch.object(renderer,"cache_put"):
                segment,length,_,_=renderer.build_segment(entry,1,root,"",w,h,30,"ultrafast",24,0,0,{"enabled":False},target)
            assert length==1 and renderer.segment_is_valid(segment,(1,w,h,30)),length
            final=renderer.probe(segment)
            assert final["video_frames"]==30 and abs(final["video_duration"]-final["audio_duration"])<=1/30,final
            run("ffmpeg","-v","error","-xerror","-i",segment,"-f","null","-")
            print("NEXUS_EVIDENCE_PHYSICAL_PASS",json.dumps({"resolution":resolution,"clip":report,"samples":readings,"segment_samples":inspect_frames(segment),"segment_frames":final["video_frames"],"av_delta_ms":abs(final["video_duration"]-final["audio_duration"])*1000,"segment_sha256":hashlib.sha256(segment.read_bytes()).hexdigest()}),flush=True)
        assert json.dumps(source,sort_keys=True)==original
        assert hashlib.sha256((root/"source.png").read_bytes()).hexdigest()==digest
        print("NEXUS_EVIDENCE_SOURCE_IMMUTABILITY_PASS",flush=True)
if __name__=="__main__":main()
