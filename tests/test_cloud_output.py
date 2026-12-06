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

class BlompSecretTests(unittest.TestCase):
    def test_preserves_drive(self):
        from configure_blomp import append_blomp
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as tmp:
            file=Path(tmp)/"rclone.conf"
            drive="[gdrive]\ntype = drive\ntoken = example\n"
            fragment="[blomp]\ntype = swift\nauth = https://authenticate.blomp.com/v2.0/\nuser = fixture\nkey = fixture\n"
            file.write_text(drive)
            self.assertFalse(append_blomp(file,""))
            self.assertEqual(file.read_text(),drive)
            self.assertTrue(append_blomp(file,fragment))
            self.assertEqual(file.read_text(),drive+"\n"+fragment)
            before=file.read_text()
            with self.assertRaises(ValueError):append_blomp(file,fragment)
            self.assertEqual(file.read_text(),before)
            self.assertEqual(file.stat().st_mode & 0o777,0o600)
    def test_s3_preserves_drive_and_restricts_endpoint(self):
        from configure_blomp import append_blomp
        from tempfile import TemporaryDirectory
        from pathlib import Path
        fragment = "[blomp]\ntype = s3\nprovider = Other\nenv_auth = false\naccess_key_id = fixture-id\nsecret_access_key = fixture-secret\nendpoint = https://storage.blomp.com\nregion = us-east-1\nforce_path_style = true\nno_check_bucket = true\n"
        drive = "[gdrive]\ntype = drive\ntoken = example\n"
        with TemporaryDirectory() as tmp:
            file = Path(tmp)/"rclone.conf"
            file.write_text(drive)
            for invalid in (fragment.replace("storage.blomp.com","example.org"), fragment.replace("force_path_style = true","force_path_style = false"), fragment.replace("fixture-secret","YOUR_SECRET_ACCESS_KEY"), fragment+"disable_checksum = true\n"):
                with self.subTest(invalid=invalid),self.assertRaises(ValueError):
                    append_blomp(file,invalid)
                self.assertEqual(file.read_text(),drive)
            self.assertTrue(append_blomp(file,fragment))
            self.assertEqual(file.read_text(),drive+"\n"+fragment)
            self.assertEqual(file.stat().st_mode & 0o777,0o600)
    def test_rejects_other_sections_and_insecure_auth(self):
        from configure_blomp import append_blomp
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as tmp:
            file=Path(tmp)/"rclone.conf"
            file.write_text("[gdrive]\ntype = drive\n")
            for fragment in ("[gdrive]\ntype = drive", "[blomp]\ntype = s3", "[blomp]\ntype = swift\nauth = http://authenticate.blomp.com", "[blomp]\ntype = swift\nauth = https://authenticate.blomp.com\n[gdrive]\ntype=drive"):
                with self.subTest(fragment=fragment),self.assertRaises(ValueError):
                    append_blomp(file,fragment)
            self.assertEqual(file.read_text(),"[gdrive]\ntype = drive\n")

if __name__=="__main__":unittest.main()
