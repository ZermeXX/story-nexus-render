import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from PIL import Image
from hyperframes_stage import prepare, recipe


class StageTests(unittest.TestCase):
    def entry(self):
        return {"scene_id":"A","file_name":"scan.png","duration_sec":2,"voiceover_file":"voice.wav",
                "hyperframes":{"version":"0.10.75","frames":60,"highlights":[[0,0,.5,.5,5,10]]}}

    def test_recipe_and_legacy(self):
        e=self.entry()
        self.assertEqual(recipe(e,30)[1],60)
        for f in (59,61,True):
            bad=copy.deepcopy(e);bad["hyperframes"]["frames"]=f
            with self.assertRaises(ValueError): recipe(bad,30)
        legacy=[{"file_name":"a.mp4"}]
        self.assertIs(prepare(legacy,"","",30,"720p",None),legacy)

    def test_scoped_preparation_and_immutable_input(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);src=root/"scan.png"
            Image.new("RGB",(32,24)).save(src)
            e=self.entry();original=copy.deepcopy(e)
            with patch("hyperframes_stage.subprocess.run") as run:
                self.assertIs(prepare([e],root,"",30,"720p",lambda *a:src,preflight=True)[0],e)
                run.assert_not_called()
                result=prepare([e],root,"",30,"720p",lambda *a:src)[0]
                run.assert_called_once()
            self.assertEqual(e,original)
            self.assertEqual(result["voiceover_file"],"voice.wav")
            self.assertEqual(result["duration_sec"],2)
            self.assertEqual(result["camera_policy"],"native")
            self.assertFalse(result["source_audio_enabled"])
            self.assertTrue(result["file_name"].endswith(".mp4"))
            with self.assertRaises(ValueError):
                prepare([e],root/"nested","",30,"720p",lambda *a:src,preflight=True)

if __name__=="__main__":
    unittest.main()
