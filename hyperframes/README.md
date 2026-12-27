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
- Existing FFmpeg asset preflight: PASS. Native segment assembly: FAIL on the local FFmpeg 7.1.6 environment, with remote cache disabled. Both HyperFrames input and a control generated directly by FFmpeg yield 60 frames but FFprobe reports video 1.966667 s (1800/59 fps) and audio 1.962 s; existing segment QC correctly rejects both. This is not a HyperFrames-specific failure. Until the target runner passes the native segment check, production handoff remains BLOCKED. The existing renderer is unchanged.
- Unit tests cover rectangle bounds, timing and aspect fit.

No full documentary, private asset, archive scan, or actual master WAV was processed; no real cloud upload. No new Studio UI, manifest schema, automatic cloud dispatch or production renderer replacement. A successful target-runner native segment check and separate production acceptance are required before using this for a real scene. Clip duration is capped at 60 s, individual render timeout is 600 s. A 4K long scene or full movie has not been benchmarked on the user's machine; failure leaves the existing renderer available. Use only approved assets with documented rights.
