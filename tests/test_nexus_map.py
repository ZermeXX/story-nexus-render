import copy
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image, ImageDraw
from hyperframes.geo_map import read_map, prepare_map
from hyperframes_stage import prepare, recipe

def fixture(root):
    path=root/"map.png"
    im=Image.new("RGB",(800,600),(20,30,85))
    draw=ImageDraw.Draw(im)
    draw.polygon([(70,70),(250,90),(320,170),(190,210),(70,150)],fill=(70,85,71))
    draw.polygon([(550,45),(735,95),(730,190),(590,210),(510,120)],fill=(70,85,71))
    im.save(path)
    geo={"version":1,"source":{"file_name":path.name,"sha256":hashlib.sha256(path.read_bytes()).hexdigest()},
         "routes":[{"points":[[.1,.4],[.9,.4]],"start":3,"end":20,"status":"documented"},
                   {"points":[[.6,.6],[.6,.85]],"start":14,"end":25,"status":"hypothesis"}],
         "markers":[{"point":[.18,.75],"frame":7,"label":"Start","status":"documented"},
                    {"point":[.84,.75],"frame":24,"label":"Possible destination","status":"hypothesis"}]}
    return {"scene_id":"synthetic-map","file_name":path.name,"duration_sec":1,"voiceover_file":"synthetic.wav","voice_start":5,"voice_end":6,
            "hyperframes":{"version":"0.10.75","frames":30,"highlights":[],"map":geo}}

class MapTests(unittest.TestCase):
    def test_source_geometry_status_and_escape(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);e=fixture(root);m=e["hyperframes"]["map"]
            work=root/"work";work.mkdir()
            m["markers"][0]["label"]="<script>alert(1)</script>"
            result=prepare_map(root/"map.png",work,1280,720,30,30,m)
            self.assertIn("M 256.000000 288.000000 L 1024.000000 288.000000",result)
            self.assertIn('mask="url(#mask1)"',result)
            self.assertIn("Hypothesis",result)
            self.assertIn("Documented",result)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;",result)
            self.assertNotIn("<script>alert",result)
            self.assertIn('tl.set("#pin1",{attr:{opacity:1}},0.800000000000)',result)
            self.assertEqual(hashlib.sha256((root/"map.png").read_bytes()).hexdigest(),m["source"]["sha256"])

    def test_schema_and_handoff(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);e=fixture(root);m=e["hyperframes"]["map"];before=copy.deepcopy(e)
            for mutation in ("bounds","duplicate","time","boolean","status","label","hash","path","extra","empty","many"):
                bad=copy.deepcopy(m)
                if mutation=="bounds":bad["routes"][0]["points"][0]=[-.1,.4]
                if mutation=="duplicate":bad["routes"][0]["points"][1]=bad["routes"][0]["points"][0]
                if mutation=="time":bad["routes"][0]["end"]=31
                if mutation=="boolean":bad["markers"][0]["frame"]=True
                if mutation=="status":bad["routes"][0]["status"]="unknown"
                if mutation=="label":bad["markers"][0]["label"]="a\nb"
                if mutation=="hash":bad["source"]["sha256"]="wrong"
                if mutation=="path":bad["source"]["file_name"]="../map.png"
                if mutation=="extra":bad["markers"][0]["html"]="evil"
                if mutation=="empty":bad["routes"]=[];bad["markers"]=[]
                if mutation=="many":bad["markers"]*=7
                with self.subTest(mutation=mutation),self.assertRaises(ValueError):read_map(bad,30)
            with patch("hyperframes_stage.subprocess.run") as run:
                self.assertIs(prepare([e],root,"",30,"720p",lambda name,*_:root/name,preflight=True)[0],e)
                run.assert_not_called()
                result=prepare([e],root,"",30,"720p",lambda name,*_:root/name)[0]
                self.assertIn("--map-manifest",run.call_args.args[0])
            self.assertEqual(e,before)
            for k in ("duration_sec","voiceover_file","voice_start","voice_end"):
                self.assertEqual(result[k],e[k])
            self.assertEqual(result["camera_policy"],"native")
            for mutation in ("hash","highlights","mixed","name"):
                bad=copy.deepcopy(e)
                if mutation=="hash":bad["hyperframes"]["map"]["source"]["sha256"]="0"*64
                if mutation=="highlights":bad["hyperframes"]["highlights"]=[[0,0,.5,.5,0,10]]
                if mutation=="mixed":bad["hyperframes"]["evidence"]={}
                if mutation=="name":bad["hyperframes"]["map"]["source"]["file_name"]="else.png"
                with self.subTest(mutation=mutation),self.assertRaises(ValueError):prepare([bad],root,"",30,"720p",lambda name,*_:root/name,preflight=True)

if __name__=="__main__":unittest.main()
