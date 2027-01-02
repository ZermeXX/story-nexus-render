import copy
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from PIL import Image
from hyperframes.motion import motion_composition, read_motion
from hyperframes_stage import prepare, recipe


def fixture(root, frames=30):
    paths=[root/"bg.jpg",root/"mid.png",root/"fg.png"]
    Image.new("RGB",(320,180),"navy").save(paths[0])
    for path,color in zip(paths[1:],("red","green")):
        im=Image.new("RGBA",(320,180));im.paste(color,(80,50,130,100));im.save(path)
    keys=[[[0,0,0,1.12,1],[frames-1,.04,0,1.12,1]],[[0,0,0,1,1],[frames-1,-.10,0,1,1]],[[0,0,0,1,1],[frames-1,.14,0,1,1]]]
    layers=[{"file_name":p.name,"sha256":hashlib.sha256(p.read_bytes()).hexdigest(),"keyframes":k} for p,k in zip(paths,keys)]
    return {"scene_id":"synthetic","file_name":"bg.jpg","duration_sec":frames/30,"voiceover_file":"synthetic.wav","voice_start":0,"voice_end":frames/30,
            "hyperframes":{"version":"0.10.75","frames":frames,"highlights":[],"motion":{"version":1,"layers":layers}}}


class MotionTests(unittest.TestCase):
    def test_contract_and_template(self):
        with tempfile.TemporaryDirectory() as d:
            entry=fixture(Path(d));m=entry["hyperframes"]["motion"]
            self.assertEqual(recipe(entry,30)[1],30)
            html=motion_composition(1280,720,30,30,m)
            self.assertEqual(html.count('class="layer"'),3)
            self.assertEqual(html.count('"ease": "sine.inOut"'),3)
            self.assertNotIn("https://",html)
            for change in ("coverage","traversal","end","sha","duplicate","unknown","opacity"):
                bad=copy.deepcopy(m);base,mid,fg=bad["layers"]
                if change=="coverage":base["keyframes"][0][1]=.2
                if change=="traversal":mid["file_name"]="../mid.png"
                if change=="end":fg["keyframes"][-1][0]=28
                if change=="sha":mid["sha256"]="no"
                if change=="duplicate":fg["file_name"]=mid["file_name"]
                if change=="unknown":fg["html"]="<script>"
                if change=="opacity":base["keyframes"][0][-1]=.5
                with self.subTest(change=change),self.assertRaises(ValueError): read_motion(bad,30)

    def test_preflight_scoped_hash_and_handoff(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);e=fixture(root);original=copy.deepcopy(e)
            resolve=lambda name,*_:root/name
            with patch("hyperframes_stage.subprocess.run") as run:
                self.assertIs(prepare([e],root,"",30,"720p",resolve,preflight=True)[0],e)
                run.assert_not_called()
                result=prepare([e],root,"",30,"720p",resolve)[0]
                run.assert_called_once()
                self.assertIn("--motion-manifest",run.call_args.args[0])
                self.assertEqual(run.call_args.args[0].count("--motion-layer"),2)
            self.assertEqual(e,original)
            self.assertEqual(result["voiceover_file"],e["voiceover_file"])
            self.assertEqual(result["voice_end"],e["voice_end"])
            self.assertEqual(result["duration_sec"],e["duration_sec"])
            self.assertEqual(result["camera_policy"],"native")
            bad=copy.deepcopy(e);bad["hyperframes"]["motion"]["layers"][1]["sha256"]="0"*64
            with self.assertRaises(ValueError):prepare([bad],root,"",30,"720p",resolve,preflight=True)
            with tempfile.TemporaryDirectory() as outside:
                external=Path(outside)/"mid.png"
                external.write_bytes((root/"mid.png").read_bytes())
                with self.assertRaises(ValueError):prepare([e],root,"",30,"720p",lambda name,*_: external if name=="mid.png" else root/name,preflight=True)



class MotionExtensionTests(unittest.TestCase):
    def setUp(self):
        self.layers = [{"file_name": f"{i}.png", "sha256": "a"*64,
                        "keyframes": [[0,0,0,1,1],[30,0,0,1,1]]} for i in range(6)]
        self.cfg = {"version":2, "layers":self.layers, "effects":["waves","fog","light"]}
        for i, teeth, drive in [(1,40,{"rpm":30}),(2,20,1),(3,60,2)]:
            self.layers[i]["gear"] = {"phase":10,"teeth":teeth,"drive":drive}
        self.layers[4].update(pivot=[.25,.75],angles=[-15,45])

    def test_train_and_joint(self):
        from hyperframes.motion import _angles
        html = motion_composition(3840,2160,31,30,self.cfg)
        for i, end in enumerate([190,-350,130],1):
            self.assertEqual(_angles(self.layers[i],self.layers,i,30),[10,end])
        for token in ('25.0% 75.0%', '"rotation": 45', 'waves7','fog7','light0',
                      'data-duration="1.033333333333"', '"ease": "none"'):
            self.assertIn(token,html)
        self.assertEqual(html,motion_composition(3840,2160,31,30,self.cfg))

    def test_reject_invalid_extensions(self):
        for index, change in [(0,{"angles":[0,1]}),(1,{"angles":[0,2]}),
                              (4,{"pivot":[0,2]}),(4,{"angles":[float("nan"),1]}),
                              (2,{"gear":{"phase":0,"teeth":12,"drive":3}}),
                              (2,{"gear":{"phase":0,"teeth":4,"drive":1}})]:
            bad = copy.deepcopy(self.cfg)
            bad["layers"][index].update(change)
            with self.assertRaises(ValueError):
                read_motion(bad,31)
        for effects in [["fog","fog"],["<script>"],None]:
            with self.assertRaises(ValueError):
                read_motion(dict(self.cfg,effects=effects),31)
    def test_first_seek_matches_rewind(self):
        """Exercise real GSAP interpolation on plain targets, without DOM or video."""
        import shutil
        import subprocess
        gsap = Path(__file__).resolve().parents[1]/"hyperframes/node_modules/gsap/dist/gsap.min.js"
        if not gsap.is_file() or not shutil.which("node"):
            self.skipTest("Requires project GSAP and Node")
        script = motion_composition(3840,2160,31,30,self.cfg).split("<script>")[1].split("</script>")[0]
        harness = r"""
const gsap = require(process.argv[1]).gsap, targets = {};
global.window = {};
function obj(id) {
    return targets[id] ??= {rotation:0,x:0,y:0,transformOrigin:'',opacity:1,
                            scale:1,xPercent:0,yPercent:0,force3D:false};
}
"""
        import re
        harness += re.sub(r'"#(\w+)"', r'obj("\1")', script)
        harness += """
const assert = require('node:assert/strict');
function sample(frame) {
    window.__timelines.main.time(frame/30,true);
    return [1,2,3,4].map(i=>targets['layer'+i].rotation)
        .concat(targets.light0.opacity,targets.waves1.yPercent,targets.fog0.xPercent);
}
const start = sample(0);
assert.deepEqual(start,[10,10,10,-15,1,0,0]);
const mid = sample(15);
assert.deepEqual(mid,[100,-170,70,15,.675,-40,17.5]);
assert.deepEqual(sample(30),[190,-350,130,45,.35,-80,35]);
assert.deepEqual(sample(31),sample(30));
assert.deepEqual(sample(15),mid);
assert.deepEqual(sample(0),start);
"""
        subprocess.run(["node","-e",harness,str(gsap)],check=True,timeout=10)


if __name__=="__main__":unittest.main()
