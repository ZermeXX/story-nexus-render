"""One native Blomp round-trip; no credentials, private root, media or signed links in evidence."""
import hashlib,json,os,subprocess,sys
from pathlib import Path
from urllib.parse import quote
BASE="http://127.0.0.1:3000"
fixture=Path("fixture")
evidence=Path("blomp-native-evidence");evidence.mkdir(exist_ok=True)
def digest(path):
    with path.open("rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()
headers=['-H','Origin: '+BASE,'-H','Sec-Fetch-Site: same-origin','-H','Content-Type: application/octet-stream']
folder="Nexus_Blomp_Acceptance_"+os.environ["GITHUB_RUN_ID"]+"_"+os.environ["GITHUB_RUN_ATTEMPT"]
report={"scope":"native Blomp S3 16 minute previously accepted synthetic fixture","production_ready":False,"uploads":[],"cloud_render":"PENDING"}
def save():
    (evidence/"receipt.json").write_text(json.dumps(report,indent=2)+"\n")
def post(route,additional,source,timeout):
    p=subprocess.run(["curl","--silent","--show-error","--fail-with-body","--max-time",str(timeout),*headers,*additional,"--data-binary","@"+str(source),BASE+route],capture_output=True,text=True,timeout=timeout+10)
    try:result=json.loads(p.stdout)
    except Exception:raise RuntimeError("Native API invalid response") from None
    if p.returncode or result.get("error"):raise RuntimeError("Native API rejected: "+str(result.get("error","HTTP_ERROR"))[:60])
    return result
try:
    project=json.loads((fixture/"project.json").read_text())
    pid=project["content"]["project"]["projectId"];rev=project["content"]["project"]["revision"]
    files=["project.json","boundaries.json","art.json","master.wav","motion-0.mp4","motion-1.mp4","motion-2.mp4"]
    assert all((fixture/n).is_file() for n in files)
    for name in files:
        path=fixture/name
        # Nested relative paths must survive native upload and native manifest read-back.
        rel=("meta/" if name.endswith(".json") else "sources/")+name
        expected={"path":rel,"bytes":path.stat().st_size,"sha256":digest(path)}
        got=post("/local/histoviva/blomp/upload",["-H","X-Nexus-Folder: "+quote(folder,safe=""),"-H","X-Nexus-Path: "+quote(rel,safe="")],path,1800)
        if got!=expected:raise RuntimeError("Native remote readback mismatch")
        report["uploads"].append(expected);save()
    payload_hash=subprocess.check_output(["bun","-e","const p=await Bun.file('fixture/project.json').json();console.log(new Bun.CryptoHasher('sha256').update(JSON.stringify(p.content.payload)).digest('hex'))"],text=True).strip()
    manifest={"format":"nexus-blomp-render","version":1,"project_id":pid,"revision":rev,"folder":folder,"parts":report["uploads"]}
    env=evidence/"envelope.json";env.write_text(json.dumps({"manifest":manifest,"payload_sha256":payload_hash}))
    result=post("/local/histoviva/uhd",["-H","X-Nexus-Blomp: 1"],env,14000)
    # Don't publish local absolute paths or remote path. Only relative run folder and hash.
    report["cloud_render"]={k:result.get(k) for k in ["technical","sha256","bytes","frames","blompStatus"]}
    report["cloud_render"]["output_relative_path"]=result.get("blompPath")
    report["cloud_render"]["input_objects_verified"]=len(report["uploads"])
    save()
    if result.get("blompStatus")!="VERIFIED" or not result.get("technical") or result.get("frames")!=28800:raise RuntimeError("Native technical/cloud gate not accepted")
    local=Path(result["path"])
    assert local.stat().st_size==result["bytes"] and digest(local)==result["sha256"],"Local output mismatch"
    qc=json.loads((local.parent/"report.json").read_text())
    assert qc["physical_mp4_verified"] and not qc["production_ready"] and qc["output_sha256"]==result["sha256"]
    report["physical_mp4_verified"]=True;report["accepted"]=True;save()
    print("NATIVE_BLOMP_UPLOAD_SOURCE_RENDER_OUTPUT_SHA256_PASS")
except BaseException as e:
    report["accepted"]=False;report["failure"]=str(e)[:100] if isinstance(e,RuntimeError) else type(e).__name__;save()
    print("NATIVE_BLOMP_ACCEPTANCE_BLOCKED",report["failure"]);sys.exit(1)
