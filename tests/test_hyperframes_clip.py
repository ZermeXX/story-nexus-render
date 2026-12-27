import importlib.util
from pathlib import Path
import unittest

# Works both in renderer CI and the isolated development directory.
root = Path(__file__).resolve().parent.parent
script = root / "hyperframes" / "clip.py"
if not script.exists():
    script = root / "clip.py"
spec = importlib.util.spec_from_file_location("nexus_hf_clip", script)
clip = importlib.util.module_from_spec(spec)
spec.loader.exec_module(clip)


class HyperFramesClipTests(unittest.TestCase):
    def test_frame_bounds(self):
        self.assertEqual(clip.highlight("0.1,0.2,0.3,0.4,0,60", 60), (.1,.2,.3,.4,0,60))
        for value in ("0,0,1,1,0,61", "0,0,1,1,0,0", "0,0,1,1,0.5,2",
                      "-0.1,0,1,1,0,2", "0.8,0,0.3,1,0,2", "nan,0,1,1,0,2",
                      "0,0,0,1,0,2", "invalid"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                clip.highlight(value,60)

    def test_aspect_fit_and_exact_timeline(self):
        result = clip.composition(3840,2160,1000,1000,60,30,[(0,0,1,1,10,20)])
        self.assertIn("data-width=\"3840\"",result)
        self.assertIn("data-duration=\"2.000000000000\"",result)
        self.assertIn("left:840.00000px;top:0.00000px;width:2160.00000px;height:2160.00000px",result)
        self.assertIn('tl.set("#mark0",{opacity:1},0.333333333333)',result)
        self.assertIn('tl.set("#mark0",{opacity:0},0.666666666667)',result)
        self.assertNotIn("https://",result)
        self.assertIn('src="source.png"',result)

if __name__ == "__main__":
    unittest.main()
