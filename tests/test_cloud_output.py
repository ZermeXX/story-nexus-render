import unittest
from unittest.mock import patch
import cloud_output

class OutputCloudTests(unittest.TestCase):
    def test_routes(self):
        self.assertEqual(cloud_output.target("drive",""), "")
        for provider in ("mega","koofr","blomp","webdav"):
            self.assertEqual(cloud_output.target(provider,"histoviva/Exports"),provider+":histoviva/Exports")
        self.assertEqual(cloud_output.target("blomp","user+alias@example.com/Exports"),"blomp:user+alias@example.com/Exports")
    def test_invalid(self):
        for provider,path in [("unknown","x"),("mega","../x"),("mega","/x"),("mega","x//y"),("mega","x:y"),("mega","x\n"),("r2","bucket/x"),("deepcloud","Exports"),("blomp","../x")]:
            with self.subTest(provider=provider,path=path),self.assertRaises(ValueError):
                cloud_output.target(provider,path)
    @patch("cloud_output.rclone")
    def test_quota(self,run):
        def fixture(*args,**kwargs):
            if args[0]=="listremotes":return "koofr:\n"
            if args[0]=="cat":return "Story Nexus connection probe"
            if args[0]=="about":return '{"free": 1234}'
            return ""
        run.side_effect=fixture
        self.assertEqual(cloud_output.check("koofr","Exports",1234)["capacity"],"sufficient")
        self.assertIn("deletefile",[c.args[0] for c in run.call_args_list])
        with self.assertRaises(RuntimeError):cloud_output.check("koofr","Exports",1235)
    @patch("cloud_output.rclone")
    def test_unknown_capacity(self,run):
        def fixture(*args,**kwargs):
            if args[0]=="listremotes":return "blomp:\n"
            if args[0]=="cat":return "Story Nexus connection probe"
            if args[0]=="about":raise RuntimeError("unsupported")
            return ""
        run.side_effect=fixture
        result=cloud_output.check("blomp","container/Exports",100)
        self.assertIsNone(result["free_bytes"])
        self.assertEqual(result["capacity"],"unknown")

if __name__=="__main__":unittest.main()
