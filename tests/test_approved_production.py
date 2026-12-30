import copy
import hashlib
import json
import pathlib
import tempfile
import unittest
import wave
from fractions import Fraction
from unittest.mock import patch

import assemble_scenes as r


def manifest():
    rate = 48000
    bounds = [0, 24080, 48160, 72123]
    ids = ["S1", "S2", "S3"]
    rows, editorial = [], {}
    for sid, start, end in zip(ids, bounds, bounds[1:]):
        rows.append(dict(scene_id=sid, start_sec=start/rate, end_sec=end/rate,
                         duration_sec=(end-start)/rate, file_name=sid+".jpg",
                         source_audio_enabled=False, brand_identity_visible=False,
                         camera_movement="zoom_in", camera_zoom=1.03, transition="cut"))
        editorial[sid] = dict(boundary=dict(id=sid,start_sample=start,end_sample=end,
                                          spoken_start_sample=start,spoken_end_sample=end),
                              motion=dict(id=sid,start_sample=start,end_sample=end,mode="keep",status="unchanged"),
                              register=dict(working_file_name=sid+".jpg",
                                  working_file_binding_status="EXACT_USER_APPROVED_INPUT_MATERIALIZED",
                                  individual_decision_completeness="AVAILABLE_APPROVAL_DETAILS_RECORDED"),
                              frame_required=False,cinematic_without_logo=True)
    return dict(timeline=rows, scenes=copy.deepcopy(rows), total_scenes=3,
                total_duration_sec=bounds[-1]/rate,
                production_notes=dict(production_ready=True, editorial_by_scene=editorial,
                    invariants=dict(boundaries_unchanged=True, sample_rate=rate, master_samples=bounds[-1],
                                    shot_map_count=3)))


class ApprovedProductionTests(unittest.TestCase):
    def test_global_frames_and_no_mutation(self):
        m = manifest()
        original = copy.deepcopy(m)
        slots = r.read_approved_scene_boundaries(m, 30)
        self.assertEqual([s["frame_count"] for s in slots], [15,15,15])
        self.assertEqual(slots[-1]["end_sample"],72123)
        self.assertEqual(m,original)

    def test_conflicting_alias_and_gap_and_order(self):
        for mutate in (lambda m: m["scenes"][0].update(duration_sec=1),
                       lambda m: m["scenes"].reverse(),
                       lambda m: m["production_notes"]["editorial_by_scene"]["S2"]["boundary"].update(start_sample=1),
                       lambda m: m.update(total_duration_sec=2)):
            m=manifest(); mutate(m)
            with self.assertRaisesRegex(ValueError,"APPROVED TIMELINE"):
                r.read_approved_scene_boundaries(m,30)

    def test_unprotected(self):
        self.assertIsNone(r.read_approved_scene_boundaries({"timeline":[]},30))

    def test_master_real_pcm_and_hash(self):
        m=manifest(); slots=r.read_approved_scene_boundaries(m,30)
        with tempfile.TemporaryDirectory() as directory:
            p=pathlib.Path(directory)/"master.wav"
            with wave.open(str(p),"wb") as w:
                w.setparams((1,2,48000,0,"NONE","not compressed"))
                w.writeframes(bytes(72123*2))
            sha=hashlib.sha256(p.read_bytes()).hexdigest()
            m["production_notes"]["master_wav"]=dict(path=p.name,sha256=sha,sample_rate=48000,samples=72123)
            m["production_notes"]["invariants"]["master_sha256"]=sha
            m["master_audio"]=dict(file_name=p.name,duration_sec=72123/48000)
            self.assertEqual(r.verify_approved_master(m,slots,directory,""),p)
            m["master_audio"]["volume"]=.5
            with self.assertRaisesRegex(ValueError,"gain"):r.verify_approved_master(m,slots,directory,"")
            m["master_audio"]["volume"]=1
            with p.open("ab") as f:f.write(b"x")
            with self.assertRaisesRegex(ValueError,"SHA-256"):r.verify_approved_master(m,slots,directory,"")

    def test_native_motion_and_fixed_frame_guard(self):
        m=manifest(); slots=r.read_approved_scene_boundaries(m,30)
        entries=r.prepare_approved_motion(m,m["timeline"],slots)
        self.assertIn("zoompan",r.cinematic_camera_filter(entries[0],3840,2160,30,.5))
        self.assertNotIn("_approved_slot",m["timeline"][0])
        m["production_notes"]["editorial_by_scene"]["S1"]["frame_required"]=True
        with self.assertRaisesRegex(ValueError,"S1: fixed frame"):
            r.prepare_approved_motion(m,m["timeline"],slots)
        m["timeline"][1]["hyperframes"]={}
        with self.assertRaisesRegex(ValueError,"S2: HyperFrames BLOCKED"):
            r.prepare_approved_motion(m,m["timeline"],slots)

    def test_unsupported_parallax_reports_reason(self):
        m=manifest(); slots=r.read_approved_scene_boundaries(m,30)
        m["production_notes"]["editorial_by_scene"]["S2"]["motion"].update(mode="motion",status="blocked_missing_independent_layers",reason_ru="missing layers")
        with self.assertRaisesRegex(ValueError,"S2: Nexus Motion motion/blocked_missing_independent_layers: missing layers"):
            r.prepare_approved_motion(m,m["timeline"],slots)

    def test_physical_receipt_binding(self):
        m=manifest(); slots=r.read_approved_scene_boundaries(m,30)
        row=m["timeline"][0]; row.update(file_name="final.mp4",camera_movement="static")
        ed=m["production_notes"]["editorial_by_scene"]["S1"]; ed["frame_required"]=True
        ed["register"].update(montage_status="PHYSICAL_SEGMENT_PASS_SAVED",
            render_receipt=dict(id="S1",decode="PASS",ffprobe="PASS",visual_sample_checked=True,
                audio_streams=0,mp4_sha256="a"*64,start_sample=0,end_sample=24080,
                frame_start=0,frame_end_exclusive=15,video_frames=15))
        rows=r.prepare_approved_motion(m,m["timeline"],slots)
        self.assertEqual(rows[0]["_approved_asset_sha256"],"a"*64)
        row["file_name"]="working.jpg"
        with self.assertRaisesRegex(ValueError,"physically checked MP4"):
            r.prepare_approved_motion(m,m["timeline"],slots)

    def test_master_command_and_packet_grid(self):
        cmd=r.approved_master_command("list","master.wav","out.mp4",320,48000,30)
        self.assertIn("1:a:0",cmd); self.assertNotIn("0:a",cmd)
        for forbidden in ("-af","-shortest","-t","-ar","-ac"):self.assertNotIn(forbidden,cmd)
        slots=r.read_approved_scene_boundaries(manifest(),30)
        info=dict(video_frames=45,audio_samples=72123,audio_sample_rate=48000,
            audio_start_pts=0,video_start_pts=0,video_duration_exact=str(Fraction(45,30)))
        r.validate_approved_output(info,slots,30)
        info["audio_samples"]-=1
        with self.assertRaisesRegex(ValueError,"APPROVED OUTPUT"):r.validate_approved_output(info,slots,30)
        packets={"streams":[{"time_base":"1/30000"}],"packets":[{"pts":1000},{"pts":0},{"pts":2000}]}
        with patch.object(r,"run",return_value=type("R",(),{"stdout":json.dumps(packets)})()):
            r.validate_approved_video_pts("mock",3,30)
            with self.assertRaises(ValueError):r.validate_approved_video_pts("mock",4,30)

    def test_absolute_microseconds(self):
        timings=[dict(frame_start=i,frame_end_exclusive=i+1) for i in range(124)]
        text=r.approved_concat_text([pathlib.Path("x.mp4")]*124,timings,30)
        micros=sum(round(float(x.split()[1])*1e6) for x in text.splitlines() if x.startswith("duration"))
        self.assertEqual(micros,r._nearest(124*1000000,30))

    def test_approved_duration_no_roundup(self):
        m=manifest(); slots=r.read_approved_scene_boundaries(m,30)
        entry=r.prepare_approved_motion(m,m["timeline"],slots)[0]
        with patch.object(r,"probe",return_value={"video_duration":0,"duration":0}):
            duration, sync=r.scene_timing(entry,pathlib.Path("S1.jpg"),fps=30)
        self.assertEqual(duration,.5);self.assertEqual(sync["output_frames"],15)

    def test_existing_false_guard_still_blocks(self):
        m=manifest();m["production_notes"]["production_ready"]=False
        with self.assertRaisesRegex(SystemExit,"production_ready=false"):r.require_production_ready(m)

if __name__=="__main__":unittest.main()
