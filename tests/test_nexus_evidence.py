import copy
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from PIL import Image, ImageDraw
from hyperframes.evidence import read_evidence, prepare_evidence, pixel_box
from hyperframes_stage import prepare,recipe


def fixture(root):
    path=root/"source.png"
    im=Image.new("RGB",(400,300),(20,30,85))
    draw=ImageDraw.Draw(im)
    draw.rectangle((40,60,119,149), fill=(240,0,0))
    draw.rectangle((280,180,359,269), fill=(0,240,0))
    im.save(path)
    evidence={"version":1,"source":{"file_name":path.name,"sha256":hashlib.sha256(path.read_bytes()).hexdigest()},"items":[
        {"region":[.1,.2,.2,.3],"start":3,"end":13,"caption":"Red marker: approved synthetic detail"},
        {"region":[.7,.6,.2,.3],"start":17,"end":27,"caption":"Green marker: second synthetic detail"}]}
    return {"scene_id":"evidence","file_name":path.name,"duration_sec":1,"voiceover_file":"synthetic.wav","voice_start":0,"voice_end":1,"hyperframes":{"version":"0.10.75","frames":30,"highlights":[],"evidence":evidence}}


class EvidenceTests(unittest.TestCase):
    def test_crop_order_and_escaping(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);e=fixture(root);config=e["hyperframes"]["evidence"]
            config["items"][0]["caption"]="<script>alert(1)</script>"
            work=root/"work";work.mkdir()
            html=prepare_evidence(root/"source.png",work,1280,720,30,30,config)
            self.assertEqual(hashlib.sha256((root/"source.png").read_bytes()).hexdigest(),config["source"]["sha256"])
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;",html)
            self.assertNotIn("<script>alert",html)
            self.assertIn('tl.set("#e0",{opacity:1},0.100000000000)',html)
            self.assertIn('tl.set("#e1",{opacity:0},0.900000000000)',html)
            for i,color in enumerate([(240,0,0,255),(0,240,0,255)]):
                with Image.open(work/f"crop{i}.png") as im:
                    self.assertEqual(im.getpixel((20,20)),color)
                    x1,y1,x2,y2=pixel_box(config["items"][i]["region"],400,300)
                    self.assertEqual(im.size,(x2-x1,y2-y1))
            for mutation in ("overlap","bounds","caption","hash","path","unknown","short"):
                bad=copy.deepcopy(config);item=bad["items"][0]
                if mutation=="overlap":bad["items"][1]["start"]=10
                if mutation=="bounds":item["region"]=[.9,0,.2,.2]
                if mutation=="caption":item["caption"]="line\nbreak"
                if mutation=="hash":bad["source"]["sha256"]="bad"
                if mutation=="path":bad["source"]["file_name"]="../source.png"
                if mutation=="unknown":item["html"]="bad"
                if mutation=="short":item["end"]=4
                with self.subTest(mutation=mutation),self.assertRaises(ValueError):read_evidence(bad,30)

    def test_scoped_handoff_and_digest(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);e=fixture(root);before=copy.deepcopy(e)
            with patch("hyperframes_stage.subprocess.run") as run:
                self.assertIs(prepare([e],root,"",30,"720p",lambda name,*_:root/name,preflight=True)[0],e)
                run.assert_not_called()
                result=prepare([e],root,"",30,"720p",lambda name,*_:root/name)[0]
                self.assertIn("--evidence-manifest",run.call_args.args[0])
            self.assertEqual(e,before)
            self.assertEqual(result["duration_sec"],1)
            self.assertEqual(result["voiceover_file"],e["voiceover_file"])
            self.assertEqual(result["voice_end"],1)
            self.assertEqual(result["camera_policy"],"native")
            bad=copy.deepcopy(e);bad["hyperframes"]["evidence"]["source"]["sha256"]="0"*64
            with self.assertRaises(ValueError):prepare([bad],root,"",30,"720p",lambda name,*_:root/name,preflight=True)
            bad=copy.deepcopy(e);bad["hyperframes"]["highlights"]=[[0,0,.5,.5,0,20]]
            with self.assertRaises(ValueError):recipe(bad,30)

if __name__=="__main__":unittest.main()
