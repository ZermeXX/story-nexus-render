"""Offline metadata policy, not a GitHub client. All URLs and credentials in tests are synthetic."""
import hashlib
import hmac
import re
from urllib.parse import urlsplit
from blomp_correlation_fixture import REPO, BRANCH, WORKFLOW_ID, WORKFLOW_PATH, MAX_ZIP, identity, artifact_name, unpack

def require(ok):
    if not ok:
        raise ValueError("INVALID_MOCK_METADATA")

def select_run(rows, expected, started_ms, complete=True, receipt_id=None):
    require(type(complete) is bool and complete and type(rows) is list and len(rows) <= 100)
    require(type(started_ms) is int and started_ms > 0)
    require(receipt_id is None or (type(receipt_id) is int and receipt_id > 0))
    title = "Blomp diagnostic " + expected["request_id"]
    candidates = [x for x in rows if type(x) is dict and x.get("display_title") == title]
    require(len(candidates) <= 1)
    if not candidates:
        return None
    x = candidates[0]
    checks = dict(id=expected["run_id"], repository=REPO, workflow_id=WORKFLOW_ID,
                  path=WORKFLOW_PATH, head_branch=BRANCH, head_sha=expected["head_sha"],
                  event="workflow_dispatch", run_attempt=1)
    for k,v in checks.items():
        require(type(x.get(k)) is type(v) and x[k] == v)
    require(receipt_id is None or receipt_id == x["id"])
    require(type(x.get("created_ms")) is int and x["created_ms"] >= started_ms // 1000 * 1000)
    require(x.get("status") == "completed" and x.get("conclusion") == "success")
    return x["id"]

def select_artifact(rows, expected, now_ms, complete=True):
    require(type(complete) is bool and complete and type(rows) is list and len(rows) <= 100)
    require(type(now_ms) is int and now_ms > 0)
    candidates = [x for x in rows if type(x) is dict and x.get("name") == artifact_name(expected)]
    require(len(candidates) == 1)
    x = candidates[0]
    require(type(x.get("id")) is int and x["id"] > 0)
    require(type(x.get("run_id")) is int and x["run_id"] == expected["run_id"])
    require(x.get("expired") is False)
    require(type(x.get("created_ms")) is int and type(x.get("expires_ms")) is int)
    require(0 < x["created_ms"] <= now_ms < x["expires_ms"] <= x["created_ms"] + 86400000)
    require(type(x.get("size_in_bytes")) is int and 0 < x["size_in_bytes"] <= MAX_ZIP)
    require(type(x.get("digest")) is str and re.fullmatch(r"sha256:[0-9a-f]{64}", x["digest"]))
    return {k:x[k] for k in ("id","run_id","size_in_bytes","digest","expires_ms")}

def verify_bytes(raw, artifact, expected, now_ms):
    require(type(raw) is bytes and len(raw) == artifact["size_in_bytes"] <= MAX_ZIP)
    require(type(now_ms) is int and now_ms < artifact["expires_ms"])
    require(artifact["run_id"] == expected["run_id"])
    require(hmac.compare_digest("sha256:" + hashlib.sha256(raw).hexdigest(), artifact["digest"]))
    return unpack(raw, expected)

# Only a reserved synthetic hostname. No claim about real GitHub storage hosts.
MOCK_STORAGE = "artifact-storage.example.invalid"

def redirect_plan(location, status, hop):
    require(type(status) is int and status in (302,303,307,308) and type(hop) is int and hop == 0)
    require(type(location) is str and 0 < len(location) <= 2048)
    require(all(33 <= ord(c) <= 126 for c in location) and "\\" not in location)
    try:
        url = urlsplit(location)
        require(url.scheme == "https" and url.netloc == MOCK_STORAGE and
                url.hostname == MOCK_STORAGE and url.port is None and
                url.username is None and url.password is None and
                not url.fragment and url.path.startswith("/download/"))
    except ValueError:
        raise ValueError("INVALID_MOCK_METADATA") from None
    # Fresh allowlisted headers only; no inherited Authorization, Cookie or Referer.
    return {"url":location, "method":"GET", "headers":{"Accept":"application/zip"},
            "redirect":"error", "credentials":"omit"}
