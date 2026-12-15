"""In-memory synthetic correlation session; no transport or live acceptance."""
from threading import Lock
from blomp_correlation_fixture import identity, integer, UUID, SHA
from blomp_metadata_mock import select_run, select_artifact, verify_bytes, require

class MockSession:
    def __init__(self, request_id, mode, approved_sha, started_ms, scope):
        identity(request_id, mode, approved_sha, 1, approved_sha)
        require(integer(started_ms, 1) and type(scope) is str and bool(scope))
        self._request = (request_id, mode, approved_sha, started_ms, scope)
        self._lock = Lock()
        self._bound = None
        self._consumed = False
        self._closed = False

    def _active(self, scope):
        require(not self._closed and not self._consumed and scope == self._request[4])

    def close(self):
        with self._lock:
            self._closed = True

    def discover(self, rows, now_ms, scope, complete=True, receipt_id=None):
        with self._lock:
            self._active(scope)
            require(self._bound is None)
            request_id, mode, sha, start, _ = self._request
            require(integer(now_ms, start) and now_ms - start <= 300000)
            require(type(complete) is bool and complete and type(rows) is list and len(rows) <= 100)
            require(receipt_id is None or integer(receipt_id, 1))
            matches = [x for x in rows if type(x) is dict and x.get("display_title") == "Blomp diagnostic " + request_id]
            require(len(matches) <= 1)
            if not matches:
                return None
            x = matches[0]
            expected = identity(request_id, mode, sha, x.get("id"), sha)
            require(integer(x.get("created_ms"), 1) and x["created_ms"] <= now_ms)
            # Validate identity even while pending, without treating pending as success.
            shadow = dict(x, status="completed", conclusion="success")
            select_run([shadow], expected, start, receipt_id=receipt_id)
            if x.get("status") in ("queued", "in_progress", "requested", "waiting", "pending"):
                require(x.get("conclusion") is None)
                return None
            select_run([x], expected, start, receipt_id=receipt_id)
            self._bound = (expected, x["created_ms"])
            return expected["run_id"]

    def accept(self, artifacts, raw, refreshed_runs, now_ms, scope, complete=True):
        with self._lock:
            self._active(scope)
            require(self._bound is not None)
            expected, created = self._bound
            start = self._request[3]
            require(integer(now_ms, start) and now_ms - start <= 300000)
            artifact = select_artifact(artifacts, expected, now_ms, complete)
            # Reject an artifact timestamp predating its run.
            require(all(x["created_ms"] >= created for x in artifacts
                        if type(x) is dict and x.get("id") == artifact["id"]))
            result = verify_bytes(raw, artifact, expected, now_ms)
            # Fresh metadata must be supplied by the mock caller after report retrieval.
            select_run(refreshed_runs, expected, start, complete, expected["run_id"])
            matches = [x for x in refreshed_runs if type(x) is dict and x.get("id") == expected["run_id"]]
            require(len(matches) == 1 and matches[0].get("created_ms") == created)
            self._consumed = True
            return result
