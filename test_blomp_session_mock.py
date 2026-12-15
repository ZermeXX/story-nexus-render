import hashlib
import unittest
from concurrent.futures import ThreadPoolExecutor
from blomp_correlation_fixture import identity, fixture, pack, artifact_name
from blomp_session_mock import MockSession

class SessionTests(unittest.TestCase):
    def setUp(self):
        self.start=1797346400500
        self.now=self.start+1500
        self.uuid="12345678-1234-4234-8234-123456789abc"
        self.sha="a"*40
        self.scope="synthetic-project-A"
        self.args=dict(request_id=self.uuid,mode="read_only",head_sha=self.sha,approved_sha=self.sha,run_id=42)
        self.e=identity(**self.args)
        self.run=dict(id=42,repository=self.e["repository"],workflow_id=self.e["workflow_id"],path=self.e["workflow_path"],head_branch=self.e["branch"],head_sha=self.sha,event="workflow_dispatch",run_attempt=1,display_title="Blomp diagnostic "+self.uuid,created_ms=self.start//1000*1000,status="completed",conclusion="success")
        self.raw=pack(fixture(**self.args))
        self.art=dict(id=55,run_id=42,name=artifact_name(self.e),expired=False,created_ms=self.now-100,expires_ms=self.now+1000,size_in_bytes=len(self.raw),digest="sha256:"+hashlib.sha256(self.raw).hexdigest())
    def session(self):
        return MockSession(self.uuid,"read_only",self.sha,self.start,self.scope)
    def bound(self):
        s=self.session()
        self.assertEqual(s.discover([self.run],self.now,self.scope),42)
        return s
    def accept(self,s,**kw):
        args=dict(artifacts=[self.art],raw=self.raw,refreshed_runs=[self.run],now_ms=self.now,scope=self.scope)
        return s.accept(**dict(args,**kw))
    def test_discovery_without_id(self):
        s=self.session()
        self.assertIsNone(s.discover([],self.now,self.scope))
        self.assertIsNone(s.discover([dict(self.run,status="in_progress",conclusion=None)],self.now,self.scope))
        self.assertEqual(s.discover([self.run],self.now,self.scope),42)
        self.assertEqual(self.accept(s),fixture(**self.args))
    def test_discovery_rejects_ambiguity_incomplete_and_receipt(self):
        for rows,complete,receipt in [([self.run,self.run],True,None),([self.run],False,None),([self.run],True,43)]:
            with self.assertRaises(ValueError):
                self.session().discover(rows,self.now,self.scope,complete,receipt)
    def test_discovery_rejects_bad_identity_even_pending(self):
        for k,v in [("head_sha","b"*40),("workflow_id",1),("run_attempt",2),("id",True),("created_ms",self.now+1)]:
            with self.subTest(k=k),self.assertRaises(ValueError):
                self.session().discover([dict(self.run,status="queued",conclusion=None,**{k:v})],self.now,self.scope)
    def test_recheck_rejects_changed_run(self):
        for k,v in [("head_sha","b"*40),("id",43),("run_attempt",2),("created_ms",self.run["created_ms"]+1000),("conclusion","failure")]:
            with self.subTest(k=k),self.assertRaises(ValueError):
                self.accept(self.bound(),refreshed_runs=[dict(self.run,**{k:v})])
        for rows in [[],[self.run,self.run]]:
            with self.assertRaises(ValueError):
                self.accept(self.bound(),refreshed_runs=rows)
    def test_scope_close_timeout(self):
        s=self.bound()
        with self.assertRaises(ValueError):
            self.accept(s,scope="synthetic-project-B")
        with self.assertRaises(ValueError):
            self.accept(s,now_ms=self.start+300001)
        s.close()
        with self.assertRaises(ValueError):
            self.accept(s)
    def test_consumed_and_concurrent(self):
        s=self.bound()
        def attempt():
            try:
                self.accept(s)
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(lambda _:attempt(),range(2))),1)
        with self.assertRaises(ValueError):
            self.accept(s)
    def test_invalid_artifact_and_unbound(self):
        with self.assertRaises(ValueError):
            self.accept(self.session())
        for bad in [dict(self.art,created_ms=self.run["created_ms"]-1),dict(self.art,digest="sha256:"+"0"*64)]:
            with self.assertRaises(ValueError):
                self.accept(self.bound(),artifacts=[bad])
    def test_rebind_refused(self):
        s=self.bound()
        with self.assertRaises(ValueError):
            s.discover([self.run],self.now,self.scope)
