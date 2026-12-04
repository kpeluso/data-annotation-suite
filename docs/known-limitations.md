# Known limitations and deliberate deferrals

**Not deployed / not verified**
- Production runs without Docker (`scripts/prod.sh`) on the host's Tailscale name, port 8443, with a private
  certificate. `data.somuchflare.com`, a publicly trusted certificate and port 443 still need the owner (Cloudflare
  token; one root command). The Docker Compose stack has never been started.
- The Supabase project is in Sydney while the host is in New Jersey: about 230 ms per query, seconds per page.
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
