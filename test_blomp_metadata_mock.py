import hashlib
import unittest
from blomp_correlation_fixture import identity, fixture, pack, artifact_name
from blomp_metadata_mock import select_run, select_artifact, verify_bytes, redirect_plan, MOCK_STORAGE

class MetadataTests(unittest.TestCase):
    def setUp(self):
        self.args=dict(request_id="12345678-1234-4234-8234-123456789abc",mode="read_only",head_sha="a"*40,approved_sha="a"*40,run_id=42)
        self.e=identity(**self.args)
        self.now=1797346401500
        self.run=dict(id=42,repository=self.e["repository"],workflow_id=self.e["workflow_id"],path=self.e["workflow_path"],head_branch=self.e["branch"],head_sha=self.e["head_sha"],event="workflow_dispatch",run_attempt=1,display_title="Blomp diagnostic "+self.e["request_id"],created_ms=1797346401000,status="completed",conclusion="success")
        self.raw=pack(fixture(**self.args))
        self.a=dict(id=55,run_id=42,name=artifact_name(self.e),expired=False,created_ms=self.now-100,expires_ms=self.now+1000,size_in_bytes=len(self.raw),digest="sha256:"+hashlib.sha256(self.raw).hexdigest())
    def test_unique_run_and_receipt(self):
        self.assertEqual(select_run([self.run],self.e,self.now,receipt_id=42),42)
        self.assertEqual(select_run([self.run],self.e,self.now),42)
        self.assertIsNone(select_run([],self.e,self.now))
        with self.assertRaises(ValueError):
            select_run([self.run],self.e,self.now,receipt_id=43)
    def test_ambiguity_and_incomplete_page(self):
        for rows,complete in [([self.run,self.run],True),([self.run],False),([self.run]*101,True)]:
            with self.assertRaises(ValueError):
                select_run(rows,self.e,self.now,complete)
    def test_wrong_run_metadata(self):
        for k,v in [("id",43),("repository","other"),("workflow_id",1),("path","other"),("head_branch","main"),("head_sha","b"*40),("event","push"),("run_attempt",2),("created_ms",self.now-1000),("status","queued"),("conclusion","failure")]:
            with self.subTest(k=k),self.assertRaises(ValueError):
                select_run([dict(self.run,**{k:v})],self.e,self.now)
        self.assertIsNone(select_run([dict(self.run,display_title="other")],self.e,self.now))
    def test_artifact_roundtrip(self):
        a=select_artifact([self.a],self.e,self.now)
        self.assertEqual(verify_bytes(self.raw,a,self.e,self.now),fixture(**self.args))
    def test_artifact_selection(self):
        for rows,complete in [([],True),([self.a,self.a],True),([self.a],False)]:
            with self.assertRaises(ValueError):
                select_artifact(rows,self.e,self.now,complete)
    def test_artifact_metadata(self):
        for k,v in [("run_id",43),("expired",True),("expires_ms",self.now),("expires_ms",self.now+86400001),("created_ms",self.now+1),("size_in_bytes",8193),("size_in_bytes",True),("digest",None),("digest","sha256:wrong"),("name","other")]:
            with self.subTest(k=k),self.assertRaises(ValueError):
                select_artifact([dict(self.a,**{k:v})],self.e,self.now)
    def test_digest_size_and_expiry(self):
        a=select_artifact([self.a],self.e,self.now)
        for raw,now in [(self.raw[:-1],self.now),(bytes([self.raw[0]^1])+self.raw[1:],self.now),(self.raw,self.a["expires_ms"])]:
            with self.assertRaises(ValueError):
                verify_bytes(raw,a,self.e,now)
    def test_redirect_fresh_headers(self):
        # Synthetic source credentials must never be copied into the target plan.
        source_headers={"Authorization":"Bearer FAKE_PAT","Cookie":"FAKE_COOKIE","Referer":"FAKE_SOURCE"}
        plan=redirect_plan("https://"+MOCK_STORAGE+"/download/file?signature=fixture",302,0)
        self.assertEqual(plan["headers"],{"Accept":"application/zip"})
        self.assertEqual(plan["credentials"],"omit")
        self.assertEqual(plan["redirect"],"error")
        for value in source_headers.values():
            self.assertNotIn(value,str(plan))
    def test_redirect_rejections(self):
        host=MOCK_STORAGE
        for url in ["http://"+host+"/download/a","https://"+host+".evil.invalid/download/a","https://"+host+"@evil.invalid/download/a","https://user@"+host+"/download/a","https://"+host+":443/download/a","https://"+host+"/download/a#x","//"+host+"/download/a","https://"+host+"/download/a\n","https://"+host+"/other","https://127.0.0.1/download/a","https://"+host+"\\evil/download/a"]:
            with self.subTest(url=url),self.assertRaises(ValueError):
                redirect_plan(url,302,0)
        for status,hop in [(200,0),(302,1)]:
            with self.assertRaises(ValueError):
                redirect_plan("https://"+host+"/download/a",status,hop)
