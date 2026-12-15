# Blomp S3 — Studio integration audit (read-only source review)

Date 2026-12-15. Studio repository ZermeXX/story-nexus-studio, recovery/v11-integrity-ae47fd3 at f532db7c0ce2c8ba52389ba4f606d4517bed381b. Renderer main b956c8a0250f13ef43db085768deb03787fe36c3; experimental tested commit 1f356ff2bb6d4832423d39ac424c1d39fefe3f4c. Scope: static contract audit only, no Studio edits, no renderer invocation.

## Confirmed source findings
- Studio src/lib/cloudOutput.ts lines 14–18 accepts alternative cloud providers only with renderer main; sends output_provider, output_path and output_required_bytes. Experimental branch is rejected by existing validator.
- Studio src/components/CloudOutputSettings.tsx lines 22–37 dispatches ref main explicitly and searches main runs by title Cloud check + requestId. Experimental workflow requires its own branch, literal private path, zero required bytes and check_mode (default read_only); title is fixed Experimental Blomp connection check. Direct substitution of branch would not solve dispatch or correlation.
- Studio refresh reads a successful job step named Cloud free bytes: unknown or a number. It then claims read/write/delete on any successful matched run even without that step. Experimental read_only SUCCESS must not be interpreted as write acceptance. Experimental report is emitted in logs/summary, not the expected step-name contract.
- Renderer main cloud_check.yml loads base RCLONE_CONFIG and appends BLOMP_RCLONE_CONFIG; accepts path from dispatch input and reports capacity by step name. Experimental workflow uses only Blomp fragment and private BLOMP_CHECK_PATH. Sending the actual account bucket in workflow inputs discloses it to run metadata viewers; avoid this in diagnostic integration.
- Studio src/components/CloudOutputSettings.tsx uses browser GitHub PAT for direct API calls, credentials omit and redirect error. Scope/persistence of PAT outside this component not audited. Existing UI historical MP4 claim cites run 47701100660; not revalidated, not evidence for current connection.
- tests/blomp-s3-output.test.ts covers Drive unchanged, S3 path/size and rejection of malformed path/wrong repository; not evidence of experimental mode integration.
- Unknown capacity is not sufficient for any positive minimum requirement. No merge or production readiness established.

## Minimal next-stage proposal (not implemented)
Keep stable main/V1.0 untouched. First design an isolated Studio candidate with an explicit Blomp diagnostic action distinct from production export. Use private path marker, allowlisted experimental ref, explicit mode, unique request correlation verified by branch/SHA/workflow/run ID, and structured result which distinguishes listing, verified probe, and unknown capacity. Preserve Drive and all existing providers. Do not transmit cloud keys to browser. Validate with mocked dispatch/poll, ambiguous or stale run rejection, read-only success not misreported, unknown capacity, failure handling and no actual remote calls. Review whether a durable structured result can be supplied without changing production workflow; no functional code change authorized in this audit. Production transfer size and cleanup/failure recovery need separate acceptance before any merge.

No secrets, account container names or raw logs included. FREE ONLY. No new dependencies, no renderer execution, no Studio writes.
