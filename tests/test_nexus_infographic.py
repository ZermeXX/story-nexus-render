import copy
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image
from hyperframes.infographic import read_infographic,prepare_infographic,display_number
from hyperframes_stage import prepare,recipe

def fixture(root,kind):
    path=root/"background.png"
    if not path.exists():Image.new("RGB",(800,600),(25,40,85)).save(path)
    g={"version":1,"source":{"file_name":path.name,"sha256":hashlib.sha256(path.read_bytes()).hexdigest()},"title":"Synthetic comparison","citation":"Synthetic data only","kind":kind}
    base=[{"label":"Example A","frame":3,"status":"documented"},{"label":"Example B","frame":17,"status":"hypothesis"}]
    if kind=="timeline":
        g["items"]=[{**base[0],"date":"100 BCE"},{**base[1],"date":"50 BCE"}]
    elif kind=="bars":
        g.update(unit="items",items=[{**base[0],"value":100,"end":20},{**base[1],"value":50,"end":28}])
    else:
        g.update(unit="items",items=[{**base[0],"value":1234.125},{**base[1],"value":50}])
    return {"scene_id":"synthetic-infographic","file_name":path.name,"duration_sec":1,"voiceover_file":"synthetic.wav","voice_start":5,"voice_end":6,
            "hyperframes":{"version":"0.10.75","frames":30,"highlights":[],"infographic":g}}

class InfographicTests(unittest.TestCase):
    def test_layout_values_status_and_source(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            for kind in ("timeline","bars","metrics"):
                e=fixture(root,kind);g=e["hyperframes"]["infographic"];work=root/kind;work.mkdir()
                g["title"]="<script>alert(1)</script>"
                result=prepare_infographic(root/"background.png",work,1280,720,30,30,g)
                self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;",result)
                self.assertNotIn("<script>alert",result)
                self.assertIn("Source: Synthetic data only",result)
                self.assertIn("Hypothesis",result)
                self.assertIn('tl.set("#item1",{attr:{opacity:1}},0.566666666667)',result)
                if kind=="bars":
                    self.assertIn("width:712.000000000",result);self.assertIn("width:356.000000000",result)
                    self.assertIn("zero baseline",result)
                if kind=="timeline":self.assertIn("100 BCE",result)
                if kind=="metrics":self.assertIn("1,234.125",result)
                self.assertEqual(hashlib.sha256((root/"background.png").read_bytes()).hexdigest(),g["source"]["sha256"])
            self.assertEqual(display_number(0),"0");self.assertEqual(display_number(1e12),"1,000,000,000,000")

    def test_schema_and_handoff(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);entry=fixture(root,"bars");g=entry["hyperframes"]["infographic"];before=copy.deepcopy(entry)
            for mutation in ("negative","huge","precision","bool","allzero","time","status","malformedstatus","newline","hash","path","extra","empty","missingcitation","unit"):
                bad=copy.deepcopy(g)
                if mutation=="negative":bad["items"][0]["value"]=-1
                if mutation=="huge":bad["items"][0]["value"]=10**400
                if mutation=="precision":bad["items"][0]["value"]=1.0001
                if mutation=="bool":bad["items"][0]["value"]=True
                if mutation=="allzero":
                    for i in bad["items"]:i["value"]=0
                if mutation=="time":bad["items"][0]["end"]=4
                if mutation=="status":bad["items"][0]["status"]="unknown"
                if mutation=="malformedstatus":bad["items"][0]["status"]=[]
                if mutation=="newline":bad["items"][0]["label"]="a\nb"
                if mutation=="hash":bad["source"]["sha256"]="bad"
                if mutation=="path":bad["source"]["file_name"]="../background.png"
                if mutation=="extra":bad["items"][0]["html"]="evil"
                if mutation=="empty":bad["items"]=[]
                if mutation=="missingcitation":bad.pop("citation")
                if mutation=="unit":bad["unit"]=""
                with self.subTest(mutation=mutation),self.assertRaises(ValueError):read_infographic(bad,30)
            bad=fixture(root,"timeline")["hyperframes"]["infographic"];bad["items"][1]["frame"]=3
            with self.assertRaises(ValueError):read_infographic(bad,30)
            with patch("hyperframes_stage.subprocess.run") as run:
                self.assertIs(prepare([entry],root,"",30,"720p",lambda name,*_:root/name,preflight=True)[0],entry)
                run.assert_not_called()
                result=prepare([entry],root,"",30,"720p",lambda name,*_:root/name)[0]
                self.assertIn("--infographic-manifest",run.call_args.args[0])
            self.assertEqual(entry,before)
            for k in ("duration_sec","voiceover_file","voice_start","voice_end"):self.assertEqual(result[k],entry[k])
            self.assertEqual(result["camera_policy"],"native")
            for mutation in ("hash","highlights","mixed","name"):
                bad=copy.deepcopy(entry)
                if mutation=="hash":bad["hyperframes"]["infographic"]["source"]["sha256"]="0"*64
                if mutation=="highlights":bad["hyperframes"]["highlights"]=[[0,0,.5,.5,0,10]]
                if mutation=="mixed":bad["hyperframes"]["map"]={}
                if mutation=="name":bad["hyperframes"]["infographic"]["source"]["file_name"]="other.png"
                with self.subTest(mutation=mutation),self.assertRaises(ValueError):prepare([bad],root,"",30,"720p",lambda name,*_:root/name,preflight=True)

if __name__=="__main__":unittest.main()
