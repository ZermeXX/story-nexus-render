"""Targeted CPU-only tests; no FFmpeg encoding, no HyperFrames runtime."""
import copy
import hashlib
import pathlib
import tempfile
import unittest
from PIL import Image, ImageFont
import assemble_scenes as r
from test_approved_production import manifest


def approved_fixture(kind):
    m=manifest()
    row=m["timeline"][0];row.update(camera_movement="static",file_name="source.png")
    ed=m["production_notes"]["editorial_by_scene"]["S1"]
    ed.update(frame_required=True,original_candidate="A01")
    ed["motion"].update(mode=kind,status="unchanged",recipe_file="recipes/S1.json")
    slot=r.read_approved_scene_boundaries(m,30)[0]
    source={"file_name":"source.png","sha256":"a"*64}
    if kind=="evidence":
        cfg={"version":1,"source":source,"items":[{"region":[.1,.1,.4,.3],"start":2,"end":10,"caption":"Verified text"}]}
    else:
        cfg={"version":1,"source":source,"kind":"timeline","title":"Chronology","citation":"Source citation",
             "items":[{"date":"1912","label":"First item","frame":2,"status":"documented"},
                      {"date":"1969","label":"Second item","frame":8,"status":"hypothesis"}]}
    note=m["production_notes"]
    note["motion_reference_only"]={"activation":True,"header":{"production_activation":True,"fps_for_recipe_preflight":30,"sample_rate":48000},
        "recipes":{"recipes/S1.json":{"scene_id":"S1","file_name":"source.png","duration_sec":row["duration_sec"],
            "hyperframes":{"version":"0.10.75","frames":slot["frame_count"],"highlights":[],kind:cfg}}},
        "provenance":{"source.png":{"sha256":"a"*64,"release_allowed":True,
            "original":{"id":"A01","sha256":"a"*64,"production_release":True,"source_url":"https://example.org","license":"PD"}}}}
    files={n:{"path":n,"sha256":"b"*64} for n in ("Histoviva_Master_Frame.png","Histoviva_Logo_01_Dark_Gold_Transparent.png","Raleway_700Bold.ttf")}
    note["brand"]={"background":"#222222","graphics":"#CAA65C","font":"Raleway 700","files":files}
    note["invariants"]["brand"]={"frame_sha256":"b"*64,"font_sha256":"b"*64,"logo_sha256":"b"*64}
    return m,ed,slot,row


class NativeProductionTests(unittest.TestCase):
    def test_inactive_reference_or_source_rights_fail(self):
        for kind in ("evidence","infographic"):
            m,e,s,row=approved_fixture(kind)
            m["production_notes"]["motion_reference_only"]["activation"]=False
            with self.assertRaisesRegex(ValueError,"not approved"):r.approved_native_recipe(m,e,s,row)
            m["production_notes"]["motion_reference_only"]["activation"]=True
            m["production_notes"]["motion_reference_only"]["provenance"]["source.png"]["release_allowed"]=False
            with self.assertRaisesRegex(ValueError,"source release"):r.approved_native_recipe(m,e,s,row)

    def test_exact_recipe_frames_and_status(self):
        m,e,s,row=approved_fixture("evidence")
        e["motion"]["status"]="candidate_source_approval_required"
        with self.assertRaisesRegex(ValueError,"motion status"):r.approved_native_recipe(m,e,s,row)
        e["motion"]["status"]="unchanged"
        recipe=m["production_notes"]["motion_reference_only"]["recipes"]["recipes/S1.json"]
        recipe["hyperframes"]["frames"]+=1
        with self.assertRaisesRegex(ValueError,"frame count"):r.approved_native_recipe(m,e,s,row)

    def test_native_states_exact_intervals_and_fixed_brand(self):
        for kind in ("evidence","infographic"):
            m,e,s,row=approved_fixture(kind)
            job=r.approved_native_recipe(m,e,s,row)
            states=r.native_states(job,s["frame_count"])
            self.assertEqual(len(states),s["frame_count"])
            if kind=="evidence":
                self.assertEqual(states[1],(-1,0));self.assertEqual(states[2],(0,0))
                self.assertEqual(states[6],(0,4));self.assertEqual(states[10],(-1,0))
            else:
                self.assertEqual(states[1],());self.assertEqual(states[2],(0,));self.assertEqual(states[8],(0,1))
            source=Image.new("RGBA",(80,100),"#775533")
            frame=Image.new("RGBA",(3840,2160),(0,0,0,0))
            frame.putpixel((53,53),(202,166,92,255))
            logo=Image.new("RGBA",(30,30),"#CAA65C")
            font=ImageFont.truetype("DejaVuSans.ttf",40).path
            a=r.native_recipe_frame(job,source,frame,logo,font,states[0])
            b=r.native_recipe_frame(job,source,frame,logo,font,states[8])
            self.assertEqual(a.size,(3840,2160));self.assertEqual(a.getpixel((53,53)),(202,166,92))
            self.assertEqual(a.getpixel((53,53)),b.getpixel((53,53)))
            self.assertEqual(a.crop((185,115,355,285)).tobytes(),b.crop((185,115,355,285)).tobytes())
            self.assertNotEqual(a.tobytes(),b.tobytes())
            if kind=="evidence":
                self.assertEqual(a.getpixel((600,800)),b.getpixel((600,800)))
            a.close();b.close();source.close();frame.close();logo.close()

    def test_receipt_resolves_exports_not_arbitrary_image(self):
        m=manifest();s=r.read_approved_scene_boundaries(m,30)[0]
        row=m["timeline"][0];row["camera_movement"]="static"
        ed=m["production_notes"]["editorial_by_scene"]["S1"]
        ed["image"]={"path":"S1.jpg"}
        ed["register"].update(montage_status="PHYSICAL_SEGMENT_PASS_SAVED",
            render_receipt={"id":"S1","decode":"PASS","ffprobe":"PASS","visual_sample_checked":True,
                "audio_streams":0,"mp4_sha256":"a"*64,"start_sample":s["start_sample"],"end_sample":s["end_sample"],
                "frame_start":s["frame_start"],"frame_end_exclusive":s["frame_end_exclusive"],"video_frames":s["frame_count"],
                "files":{"mp4":{"path":"/confirmed/receipt/S1.mp4","library_file_id":"fixture-id"}}})
        original=copy.deepcopy(m)
        compiled=r.prepare_approved_motion(m,m["timeline"],r.read_approved_scene_boundaries(m,30))
        self.assertEqual(compiled[0]["file_name"],"05_Nexus_Montage/Exports/S1.mp4")
        self.assertEqual(compiled[0]["_approved_asset_sha256"],"a"*64)
        self.assertEqual(m,original)
        row["file_name"]="different.jpg"
        with self.assertRaisesRegex(ValueError,"receipt identity"):r.prepare_approved_motion(m,m["timeline"],r.read_approved_scene_boundaries(m,30))

    def test_sequence_pillow_and_hash_no_encoding(self):
        m,e,s,row=approved_fixture("infographic")
        job=r.approved_native_recipe(m,e,s,row)
        with tempfile.TemporaryDirectory() as tmp:
            root=pathlib.Path(tmp)
            source=root/"source.png";Image.new("RGB",(32,32),"#222222").save(source)
            job["config"]["source"]["sha256"]=hashlib.sha256(source.read_bytes()).hexdigest()
            for name,b in job["brand"].items():
                p=root/name
                if name.endswith(".ttf"):
                    p.write_bytes(pathlib.Path(ImageFont.truetype("DejaVuSans.ttf",40).path).read_bytes())
                else:Image.new("RGBA",(3840,2160) if "Frame" in name else (20,20),(0,0,0,0) if "Frame" in name else (202,166,92,255)).save(p)
                b["sha256"]=hashlib.sha256(p.read_bytes()).hexdigest()
            entry={"_approved_native_recipe":job,"_approved_slot":s}
            pattern=r.native_recipe_sequence(entry,source,root,"",root/"frames",30)
            files=sorted(pattern.parent.glob("frame_*.png"))
            self.assertEqual(len(files),s["frame_count"])
            self.assertTrue(files[0].samefile(files[1]))
            self.assertFalse(files[1].samefile(files[2]))
            (root/"Histoviva_Master_Frame.png").write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError,"SHA-256"):r.native_recipe_assets(job,source,root,"")

if __name__=="__main__":unittest.main()
