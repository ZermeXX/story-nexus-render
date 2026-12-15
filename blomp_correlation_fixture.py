"""Synthetic-only correlation fixture. No cloud calls, secrets or live evidence."""
import io
import json
import re
import stat
import zipfile

REPO = "ZermeXX/story-nexus-render"
BRANCH = "experiment/blomp-safe-diagnostics"
WORKFLOW_ID = 443292694
WORKFLOW_PATH = ".github/workflows/cloud_check.yml"
MAX_JSON = 4096
MAX_ZIP = 8192
MAX_INT = 2**53 - 1
MEMBER = "blomp-diagnostic.json"
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
SHA = re.compile(r"[0-9a-f]{40}")
FIELDS = {"version", "synthetic", "request_id", "mode", "repository", "workflow_id",
          "workflow_path", "branch", "head_sha", "run_id", "run_attempt", "report"}

def require(ok):
    if not ok:
        raise ValueError("INVALID_SYNTHETIC_EVIDENCE")

def integer(x, minimum=0):
    return type(x) is int and minimum <= x <= MAX_INT

def identity(request_id, mode, head_sha, run_id, approved_sha, attempt=1):
    require(type(request_id) is str and UUID.fullmatch(request_id))
    require(mode in ("read_only", "write_probe"))
    require(type(head_sha) is str and SHA.fullmatch(head_sha) and head_sha == approved_sha)
    require(integer(run_id, 1) and type(attempt) is int and attempt == 1)
    return dict(version=1, synthetic=True, request_id=request_id, mode=mode,
                repository=REPO, workflow_id=WORKFLOW_ID, workflow_path=WORKFLOW_PATH,
                branch=BRANCH, head_sha=head_sha, run_id=run_id, run_attempt=attempt)

def report(mode):
    if mode == "read_only":
        return dict(mode=mode, backend="s3", container_listing="LIST_OK", prefix_listing="LIST_OK",
                    write_verified=False, object_read_verified=False, capacity="unknown")
    require(mode == "write_probe")
    return dict(provider="blomp", connection="verified", required_bytes=0,
                free_bytes=None, capacity="unknown")

def fixture(**kwargs):
    envelope = identity(**kwargs)
    envelope["report"] = report(envelope["mode"])
    return envelope

def artifact_name(envelope):
    return "synthetic-blomp-diagnostic-v1-{}-{}-{}".format(
        envelope["request_id"], envelope["run_id"], envelope["run_attempt"])

def validate(envelope, expected):
    require(type(envelope) is dict and set(envelope) == FIELDS)
    require(type(expected) is dict and set(expected) == FIELDS - {"report"})
    for k, v in expected.items():
        require(type(envelope[k]) is type(v) and envelope[k] == v)
    require(envelope["synthetic"] is True)
    p = envelope["report"]
    require(type(p) is dict)
    template = report(expected["mode"])
    require(set(p) == set(template))
    for k, v in template.items():
        if expected["mode"] == "write_probe" and k in ("free_bytes", "capacity"):
            continue
        require(type(p[k]) is type(v) and p[k] == v)
    if expected["mode"] == "write_probe":
        free = p["free_bytes"]
        require((free is None and p["capacity"] == "unknown") or
                (integer(free) and p["capacity"] == "sufficient"))
    return envelope

def no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result

def reject_constant(_):
    raise ValueError("INVALID_SYNTHETIC_EVIDENCE")

def encode(envelope):
    raw = json.dumps(envelope, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    require(len(raw) <= MAX_JSON)
    return raw

def decode(raw, expected):
    require(type(raw) is bytes and len(raw) <= MAX_JSON)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=no_duplicates,
                          parse_constant=reject_constant)
    except (UnicodeError, ValueError, RecursionError):
        raise ValueError("INVALID_SYNTHETIC_EVIDENCE") from None
    return validate(data, expected)

def pack(envelope):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(MEMBER, encode(envelope))
    raw = stream.getvalue()
    require(len(raw) <= MAX_ZIP)
    return raw

def unpack(raw, expected):
    require(type(raw) is bytes and len(raw) <= MAX_ZIP)
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            members = archive.infolist()
            require(len(members) == 1)
            info = members[0]
            mode = (info.external_attr >> 16) & 0xffff
            require(info.filename == MEMBER and not info.is_dir() and
                    stat.S_IFMT(mode) in (0, stat.S_IFREG) and not info.flag_bits & 1 and
                    info.file_size <= MAX_JSON and info.compress_size <= MAX_ZIP)
            with archive.open(info) as stream:
                content = stream.read(MAX_JSON + 1)
            return decode(content, expected)
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile, NotImplementedError):
        raise ValueError("INVALID_SYNTHETIC_EVIDENCE") from None
