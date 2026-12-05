# Known limitations and deliberate deferrals

**Not deployed / not verified**
- Production runs without Docker (`scripts/prod.sh`) at `https://das.somuchflare.com` (port 443, Let's Encrypt
  certificate). The Docker Compose stack has never been started.
- The Supabase project is in US West while the host is in New Jersey: about 67 ms per query (East US would be ~10 ms).
- SAM 3.1: suggested boxes ran through the real workflow on one DROID episode (191 boxes, $0.09) and the reviewer was
  checked live against that episode outside the workflow; a reviewer run triggered by a real submission is still to
  be seen. Masks are ignored (boxes only). Prompts need tuning per project. The spend ledger is a local file.
- The Poseidon preview clips may not be sent to model providers (their terms); SAM and VLM are off for those projects.
- The VLM reviewer (OpenRouter) is switched off; it was exercised with one direct call only.
- A real Resend e-mail has not been sent yet (the key is send-only and accepted by the API; first sign-in is the test).
- Process supervision is a shell restart loop plus an `@reboot` crontab entry; a reboot has not been tested.
- Backups go to `~/das-backups` on the same disk; nothing is copied off the host.
- The mock VLM reviewer is enabled in production (it only reacts to `[mock:...]` markers in captions).
- Real VLM, Argus, CVAT server, Snowflake and dbt were not exercised.

**Product**
- Editing tools exist for episode fields, segments, events, captions, frame labels and boxes. Polygons, keypoints,
  masks, object tracks, 3D/point-cloud, trajectories and tactile/gaze ranges are stored/validated/imported/exported
  and shown read-only - there are no drawing tools for them.
- One annotator and one human reviewer per episode (plus machine reviewers). No consensus of N annotators, no
  sampling-based review (every episode is reviewed), no gold/honeypot tasks.
- Telemetry is summarized (statistics + downsampled preview) for display and validation; the full-resolution file
  stays in object storage. Synchronization between video and telemetry assumes a shared start time unless the
  importer supplies offsets; there is no manual sync tool.
- HLS is produced at 1-2 renditions, H.264 only; no audio handling beyond pass-through; no DRM. Frame stepping in
  the browser is approximate (HLS seeks land on decoded frames, not guaranteed source-frame exact).
- Exports reference media by hash rather than embedding it (an untested `include_media` option exists). The LeRobot output is a side-car, not a full dataset.
- "Agreement" metrics measure reviewer-annotator agreement, not correctness against ground truth.
- No bulk upload from a bucket/URL in the UI (CLI importers only); no resumable upload across browser restarts
  (parts already uploaded are reused only while the page stays open).
- No notification e-mails other than sign-in and invitations.
- Single API process and single worker by default; scaling out is possible (stateless API, competing consumers)
  but untested.

**Dataset coverage** - see `dataset-validation-report.md`: PSDN samples were gated and skipped; RH20T was not
downloaded; pickle-based annotation stores are intentionally unsupported.

**AI agents**
- Verified end to end with the built-in mock provider, and once with real models through OpenRouter on one DROID
  episode (Gemini 3.8 Flash, GLM 5.4, Kimi K3.1 Pro). That shows the plumbing works; it says little about label quality:
  nobody has compared agent output with expert labels. The direct Anthropic path has not been exercised.
- On a rework round, boxes kept from pre-annotation stay as they are: an agent does not move a box a reviewer flagged.
- Agents see sampled still frames of (by default) one camera: no audio, no telemetry values, no motion between frames.
  Segment boundaries are therefore only as precise as the frame spacing (episode length / frames per call).
- Agents cannot produce mask, keypoint or polygon items; such tracks are left empty (pre-annotation suggestions on them are kept).
- The suggested models are a price-tier and model-family judgement, not the result of a benchmark on your data.
- The spend limit reserves a worst-case cost before each call from token estimates; for providers that do not report
  cost, the recorded cost is tokens x list price and can differ slightly from the invoice. Set a limit in the provider console too.
- One model call at a time per run; a batch of N episodes runs through the single worker's workflow queue, not in bulk/batch API mode.
- The default QA policy still demands human review coverage (see integrations.md).
