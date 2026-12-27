# Nexus Montage · HyperFrames visual assets (opt-in)

A pre-render asset generator, not a replacement for the accepted FFmpeg narrative/ambient pipeline. HyperFrames 0.10.75 (Apache-2.0) and GSAP 3.15.0 (no-charge standard license) are pinned in the isolated npm lockfile. No paid API, no external media URL, no automatic publishing, no cloud credentials in this tool. The CLI requests telemetry opt-out and uses one worker, software browser capture and low-memory mode. Browser installation requires network access.

## Install (renderer repository root)

Requires Node >=22.19, Python >=3.10, Pillow, FFmpeg/FFprobe, and browser dependencies supported by upstream.

```sh
npm ci --prefix hyperframes
HYPERFRAMES_NO_TELEMETRY=1 DO_NOT_TRACK=1 hyperframes/node_modules/.bin/hyperframes browser ensure
python -m unittest discover -s tests -p test_hyperframes_clip.py -v
```

## Generate an approved scene asset

Use a rights-cleared raster source; only local single-frame PNG/JPEG is accepted. Input files remain unchanged. The composition fits the whole image without aspect-ratio distortion and adds timed gold rectangles, no generative modification, sound, captions or visual reinterpretation. No arbitrary HTML or remote scripts are accepted. Highlights use normalized image coordinates (not canvas coordinates) and exact frame intervals, start inclusive, end exclusive.

Example only (60 frames = 2 seconds at 30 fps; rectangles are illustrative, not archival annotations):

```sh
python hyperframes/clip.py assets/approved_scan.jpg assets/scene_hf.mp4 \
  --resolution 4k --fps 30 --frames 60 \
  --highlight 0.15,0.20,0.30,0.25,5,28 \
  --highlight 0.55,0.30,0.20,0.30,30,55
```

The duration must come from the already approved frame boundaries. Never round each text timestamp independently or modify master WAV/boundaries to fit a clip. Select the resulting MP4 as the visual source in Nexus Montage like any other accepted clip. In V8.1, use the existing source path field (`file_name`), `camera_policy: "native"`, `video_duration_mode: "native"` and `source_audio_enabled: false`. Keep approved narration, subtitles, transitions and branding in the existing pipeline. Do not double-apply overlays.

The CLI requires a new output filename and an existing directory. It rejects invalid regions, unsupported inputs, overwrite attempts or invalid output. It fully decodes the rendered video, verifies dimensions, H.264/yuv420p, exact frame count, FPS and duration, checks that no audio stream remains, prints SHA-256, then atomically makes the output available. A failed render does not publish a final asset.

## Acceptance boundary

Local synthetic fixture on Linux CPU/software capture:
- 720p / 30 FPS / 60 frames / 2.0 s: physical decoded MP4 PASS; selected frames checked for highlight order and removal.
- UHD 3840x2160 / 30 FPS / 30 frames / 1.0 s: physical decoded MP4 PASS; SHA-256 recorded by the CLI.
- Resolved FFmpeg 7.1.6 local mux issue: explicit output `-r <fps>` restores exact duration and FPS for both HyperFrames and ordinary silent MP4. Existing segment QC and frame limits are unchanged.
- Physical integrated stage: 720p, 60 frames/2 s, and UHD, 30 frames/1 s, at 30 FPS; native FFmpeg segment QC PASS and UHD fully decoded. Remote cache disabled; no source manifest modified.
- Unit tests cover rectangle bounds, timing and aspect fit.

No full documentary, private asset, archive scan, or actual master WAV was processed; no real cloud upload. No automatic dispatch or production renderer replacement. A separate real-scene acceptance is required before using this for a production film. Clip duration is capped at 60 s, individual render timeout is 600 s. A 4K long scene or full movie has not been benchmarked on the user's machine; failure leaves the existing renderer available. Use only approved assets with documented rights.

## Montage manifest bridge (main)

Opt-in only: preserve the existing approved raster asset name and scene duration, and add the following scene metadata (example only):

```json
"hyperframes": {"version":"0.10.75","frames":60,"highlights":[[0.15,0.20,0.30,0.25,5,28]]}
```

The existing main `render_scenes.yml` installs pinned dependencies only when a non-preflight render contains opt-in scenes. Preflight validates the recipe and source scope without generating a clip. `assemble_scenes.py` creates uniquely named, validated MP4s inside the scoped assets directory, replacing only in-memory visual references and selecting native silent source policy. No mutation of source manifest, audio or boundary fields. Other scenes use the existing path. The older pinned preflight-only candidate does not implement this contract. Use the main workflow explicitly; do not bypass isolation or any authorization gate. Local rendering requires the separate install above. No real private cloud run has been performed.
