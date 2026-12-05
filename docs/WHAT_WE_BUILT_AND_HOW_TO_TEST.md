# What we built and how to test it

For the product owner or tester. No engineering background needed beyond running a few commands.
Last updated 2026-12-02.

**Contents:** [1 What it is](#1-what-it-is) · [2 What works](#2-what-works-and-what-does-not) ·
[3 Diagrams](#3-how-it-fits-together) · [4 Data types](#4-the-data-you-work-with) · [5 Getting in](#5-getting-in) ·
[6 Role walkthroughs](#6-role-walkthroughs) · [7 Test scenarios](#7-test-scenarios) ·
[8 Security checklist](#8-security-checklist) · [9 Troubleshooting](#9-troubleshooting) ·
[10 Acceptance checklist](#10-final-acceptance-checklist)

---

## 1. What it is

A private web application for labelling recordings of robots doing tasks ("episodes": one or more camera videos
plus robot sensor data) and for **proving the labels are good** before they are delivered.

Each episode passes through four hands:

1. **Annotator** - watches the episode and labels it (outcome, action segments, events, captions, boxes).
2. **Independent reviewer** - first labels the key facts *without seeing the annotator's work* (blind pass), then
   compares, records findings, and gives a verdict. Automated reviewers check the same submission in parallel.
3. **Senior adjudicator** - only when there is a disagreement, a critical finding, or uncertainty: sees both sides
   and decides.
4. **Batch quality gate** - an admin runs a recorded, repeatable quality calculation over the whole batch and
   explicitly accepts, rejects, or sends it back for rework. Accepted batches can be exported.

Nothing is ever overwritten: every submission, review, decision and status change is kept and attributed.

| Workspace | Who | Purpose |
|---|---|---|
| **My work** | everyone | Your queues: Annotate / Review / Adjudicate |
| **Annotate** workspace | annotator | Synchronized cameras, timeline, label editor, autosave, submit |
| **Review** workspace | reviewer | Blind pass, then compare + machine findings + your findings + verdict |
| **Adjudicate** workspace | adjudicator | Both versions side by side, dispute list, decision with rationale |
| **Batch page** | admin | Episodes & uploads, assignment, QA dashboard, exports, sharing, audit |
| **Project admin** | admin | Members & roles, task schemas, QA policies, settings, integration status |
| **Reports** | customer | Read-only results of batches shared with them |

## 2. What works and what does not

**Working, and tested by automated tests and/or a real browser session on the build machine**

- Sign-in by e-mailed one-time link (in development the "e-mail" lands in a local dev mailbox), invitations, roles.
- Upload of camera videos and a telemetry file; automatic validation and conversion to streaming video (HLS).
- Annotation workspace: synchronized multi-camera playback, timeline, segments, events, captions, frame labels,
  bounding boxes, episode fields, autosave, validation, submit.
- Blind independent review, comparison, findings with time ranges, verdict; automatic routing.
- Automated reviewers: **deterministic rule checks** and a **mock vision-language-model reviewer** (a stand-in that
  behaves predictably for testing).
- Adjudication with five decisions; rework loop.
- Batch quality gate with thresholds, per-episode / per-person / per-model tables, reproducibility check, explicit
  decision with override rationale.
- Export archive (JSON + Parquet + LeRobot-style side-car + audit trail); customer read-only reports.
- Import of small samples from four public robotics datasets (see the
  [dataset validation report](dataset-validation-report.md)).
- Audit trail and database-enforced immutability of submitted work.

**Built but only tested against stand-ins (no real account was available)**

| Feature | State |
|---|---|
| Sending real e-mail through Resend | Code path exists; never sent a real e-mail (the existing Resend configuration on the server is not readable by the build user) |
| Real vision-language-model reviewer | Adapter exists (Anthropic or OpenAI-compatible); tested with a fake provider only - no paid model call was made |
| Argus reviewer | Adapter + mock; the real Argus interface is an assumption |
| CVAT | File conversion of CVAT video XML only; no live CVAT connection |
| Snowflake / dbt | Local Parquet extracts work; loading into Snowflake and the dbt models were never run |

**Partially implemented**

- Polygons, keypoints, masks, object tracks, trajectories, 3D/point-cloud references, force/tactile/gaze ranges:
  stored, validated, imported, exported and listed read-only. **No drawing tools** for them.
- Large resumable uploads: written, tested only with small files.
- A handful of UI buttons were built but never clicked in the browser test pass: bulk "Assign round-robin",
  "Withdraw from gate", the *Rework* and *Reject* batch decisions, saving a new schema/policy version, and
  submitting a *Corrected* adjudication. The server side of each of these **is** covered by automated tests.

**Not done / blocked**

- **Nothing is deployed.** `https://data.somuchflare.com` does not exist yet. Deployment files are prepared but have
  never been started (no Docker or admin rights on the build machine). See [deployment](deployment.md).
- The GitHub repository was not created (no GitHub credentials on the build machine).
- Poseidon/PSDN dataset samples (gated) and RH20T (privacy/licence decision needed) were not imported.

More detail: [known limitations](known-limitations.md).

## 3. How it fits together

```mermaid
flowchart LR
  subgraph T["Your private Tailscale network - not reachable from the internet"]
    U[Your browser]
    subgraph H["Server"]
      I[Ingress<br/>listens on the Tailscale address only]
      APP[Web app + API<br/>sign-in, permissions, workflow rules]
      WK[Background workers<br/>DBOS workflows, FFmpeg transcoding,<br/>deterministic + AI reviewers]
      Q[(NATS JetStream<br/>event queue)]
      RD[(Redis<br/>rate limits)]
      S3[(MinIO<br/>videos, HLS, exports)]
      OBS[Prometheus, Grafana,<br/>Loki, Tempo]
    end
  end
  subgraph X["Managed providers outside the tailnet"]
    DB[(Supabase PostgreSQL<br/>the single source of truth)]
    RS[Resend<br/>sign-in e-mail]
    AI[VLM provider / Argus<br/>optional]
    SF[(Snowflake + dbt<br/>optional reporting)]
  end
  U --> I --> APP
  APP --> DB
  APP --> RD
  APP --> S3
  APP --> RS
  WK --> DB
  WK <--> Q
  WK --> S3
  WK -.-> AI
  WK -.-> SF
  APP -.-> OBS
  WK -.-> OBS
```

```mermaid
flowchart TD
  A[Upload videos + telemetry] --> B{Valid media?}
  B -- no --> B2[Ingest failed<br/>fix or discard upload, retry] --> A
  B -- yes --> C[Ready -> assigned to an annotator and a reviewer]
  C --> D[Annotator labels and submits]
  D --> E[Automated reviewers run<br/>deterministic + mock/real VLM]
  E --> F[Reviewer: blind pass, then compare and verdict]
  F -- agree, nothing critical --> G[Episode approved]
  F -- reviewer rejects --> R[Rework by annotator] --> D
  F -- disagreement / critical finding /<br/>uncertain / human vs machine conflict --> J[Adjudicator decides]
  J -- accept or correct --> G
  J -- return --> R
  J -- cannot tell --> K[Indeterminate]
  G --> L[Batch quality gate<br/>recorded metrics vs policy thresholds]
  K --> L
  L -- accept --> M[Accepted -> export]
  L -- rework --> R
  L -- reject --> N[Rejected]
```

Engineering view: [architecture](architecture.md).

## 4. The data you work with

| Data | What you can do with it today |
|---|---|
| **Episode fields** (e.g. outcome, usable for training, notes) | Fill in a form; reviewer answers the same fields blind; differences trigger adjudication |
| **Temporal segments** (actions, sub-goals, errors) | Draw/resize on the timeline, pick a label, add a description; compared between annotator and reviewer by overlap |
| **Events and frame labels** (e.g. contact) | Place at a time point |
| **Captions** | Free text tied to a time range |
| **Bounding boxes** | Draw on a chosen camera at the current time |
| **Other geometry** (polygons, keypoints, masks, tracks, trajectories, poses, point clouds, sensor ranges) | Import, store, export, view as a read-only list. No editor |
| **Robot telemetry** (joint/end-effector state, actions, gripper, force/torque...) | Uploaded as JSON, CSV, Parquet or HDF5; summarized and drawn as lanes under the timeline; checked for gaps, non-finite values and jumps |
| **Media** | Original files are kept untouched; streaming copies and a poster image are derived from them |
| **Exports** | One archive per batch: manifest, episode list, annotations as Parquet, a LeRobot-style side-car, the audit trail ([format](export-format.md)) |

## 5. Getting in

### Development copy on the build machine (demo accounts)

Preconditions: shell access to the machine, the project folder.

1. `scripts/dev.sh up` - starts everything on `127.0.0.1` and creates demo data.
2. From your laptop, forward the two ports: `ssh -L 3000:127.0.0.1:3000 -L 8000:127.0.0.1:8000 <user>@<server>`.
3. Open <http://localhost:3000>. Enter `owner@demo.test`, press **Email me a sign-in link**.
4. Open <http://localhost:8000/api/dev/mailbox?email=owner@demo.test>, copy the newest link into the browser, press
   **Sign in** on the *Confirm sign-in* page.

Expected: you land on **My work** with your name top-right. Demo accounts: `owner`, `annotator`, `annotator2`,
`reviewer`, `reviewer2`, `adjudicator`, `customer` - all `@demo.test`. Use a separate private window per role.

> The demo project has already been driven through a full cycle during testing (*Demo batch A* is accepted and
> exported; a batch *UI upload test* exists; four *Dataset validation* projects are accepted). For a clean run of
> the scenarios below, create a **New batch** in the demo project and upload fresh episodes, or wipe `./dev-data`
> (deletes only this project's local dev data) and run `scripts/dev.sh up` again.

### Production (live on the tailnet, no Docker)

1. Install Tailscale on your device and join the tailnet.
2. On the server, once: `scripts/prod.sh cli first-run --email <you> --org "<name>"` (owner account + a sample
   project with three generated episodes).
3. Open the address printed by `scripts/prod.sh up` (see [deployment](deployment.md)).
4. Enter your e-mail, press **Email me a sign-in link**, open the e-mail, press **Sign in**. Links work once and
   expire after 15 minutes. Other people must be invited by an admin first.

There are no `@demo.test` accounts and no dev mailbox in production: each role needs a real address (plus-addresses
work). A tickable version of the scenarios in section 7, written for production, is `docs/manual-test-paths.html`.

Tested: everything except the e-mail itself (`scripts/prod.sh smoke` signs in with a session created on the server).
**Sending a real sign-in e-mail has not been tested.**

## 6. Role walkthroughs

"Automated" = covered by `backend/tests`. "Browser" = performed once in a real (headless) browser during the build,
screenshots in `frontend/.screenshots/` on the build machine. "Manual" = you still need to try it.

### 6.1 Admin / Owner

Preconditions: signed in as `owner@demo.test`.

| # | Do | Expect | Verified |
|---|---|---|---|
| 1 | **Projects** -> open the demo project -> **New batch**, name it, **Create batch** | Batch appears with status *Open* | Browser |
| 2 | Open the batch -> **Episodes** tab -> upload: drop two MP4 files, name the cameras, optionally a telemetry file -> **Create, upload and ingest** | Progress bars, then the episode row shows *Validating* and within about a minute *Ready* | Browser |
| 3 | **Assign** on the row: pick an annotator and a different reviewer | State *Assigned*; picking the same person for both is refused | Browser + Automated |
| 4 | **Admin** (left menu) -> **Members & roles** -> **Invite by email**, choose roles, **Send invitation** | Invitation listed under *Pending invitations*; can be **Revoke**d | Browser |
| 5 | **Admin** -> **Task schemas** / **QA policies** -> **New version…** | Invalid definitions are rejected with reasons; a valid one becomes the current version, old versions stay | Rejection: Browser; saving a valid version: Automated only |
| 6 | **Admin** -> **Integrations** | Shows e-mail mode and which reviewers are available, with the reason when not | Browser |
| 7 | Batch -> **QA dashboard** | See 7.4 | Browser |
| 8 | Batch -> **Audit** | Every action on the batch, newest first, with who and when | Browser |

### 6.2 Annotator

Preconditions: an episode assigned to `annotator@demo.test`.

| # | Do | Expect | Verified |
|---|---|---|---|
| 1 | **My work** -> *Annotate* queue -> open the episode -> **Annotate** | Workspace opens; state chip *Annotating* | Browser |
| 2 | Press **Space** | All cameras play in step; the `sync` read-out stays within a few tens of ms | Browser |
| 3 | Drag on the **Actions** lane to create a segment; choose a label in the panel; drag its edges | Segment appears; header shows *Saving…* then *Saved hh:mm:ss* | Browser |
| 4 | **Episode** tab: set *Task outcome* and *Usable for training* | Saved automatically | Browser |
| 5 | Open the **Validation** tab | Lists what is missing or wrong; clicking an issue jumps to it | Browser |
| 6 | **Submit for review**, confirm | Success only after the server confirms; episode leaves your queue. If something is invalid you get the list instead and nothing is submitted | Browser + Automated |

Keys: Space play/pause · ←/→ frame step (Shift = 1 s) · J/K/L · I/O set start/end · N new segment · 1-9 label ·
Delete · Ctrl/Cmd+S save · ? help.

Evidence: episode page -> **Revisions** shows revision 1 as *submitted* with a content hash; **State timeline**
shows `annotating -> submitted -> independent_review`.

### 6.3 Reviewer

Preconditions: the annotator has submitted; you are the assigned reviewer.

| # | Do | Expect | Verified |
|---|---|---|---|
| 1 | **My work** -> *Review* queue -> open -> **Review** | *Blind* phase: video and telemetry only. A notice explains the annotation is hidden | Browser |
| 2 | Answer the episode fields (and optionally draw your own action segments), submit the independent pass | Confirmation dialog; then the *final* phase opens | Browser |
| 3 | Look at **Compare**, **Annotation**, **Machine** tabs | Differences between your pass and the annotation; automated reviewers' findings with provider/model/version | Browser |
| 4 | **Findings & verdict**: select an item, **Add finding**, choose kind/severity/category, write a rationale | Finding listed with its time range | Browser |
| 5 | Choose a verdict, **Submit review** | Message that the episode is being routed, then where it went (*Approved*, *Rework*, or *Adjudication*) | Browser |

Evidence: an admin sees the review under episode -> **Reviews**. Before step 2, the server itself refuses to send
annotation content to the reviewer (automated test), so the blind pass cannot be bypassed from the browser.

### 6.4 Senior adjudicator

Preconditions: an episode in *Adjudication* (scenario 7.1 creates one).

| # | Do | Expect | Verified |
|---|---|---|---|
| 1 | **My work** -> *Adjudicate* queue -> open -> **Adjudicate** | **Dispute** tab: why it is here, list of differences; two stacked timelines (annotator / reviewer proposal) with one playhead | Browser |
| 2 | Click a difference | Video seeks to it | Browser |
| 3 | **Reviews** tab | Human and machine reviews with provenance | Browser |
| 4 | **Decision** tab: *Accept annotator*, *Accept reviewer*, *Corrected…*, *Indeterminate* or *Return for rework*; write a rationale (at least 10 characters); confirm | Episode moves to *Approved*, *Indeterminate* or *Rework* | Accept annotator / reviewer: Browser. Indeterminate / rework: Automated. Submitting *Corrected*: Automated only |

Evidence: **History** tab; episode **State timeline**; batch **Audit** (`adjudication.resolved`).

### 6.5 Customer / read-only

Preconditions: an accepted batch with **Sharing -> Share this batch with customers** turned on; signed in as
`customer@demo.test`.

| # | Do | Expect | Verified |
|---|---|---|---|
| 1 | **Reports** | Cards for shared batches with outcome and headline metrics | Browser |
| 2 | Open a report | Recorded gate result only - no per-annotator or per-reviewer detail | Browser + Automated |
| 3 | Open an episode | Video with the approved annotation, read-only | Browser |
| 4 | Download export | Only when *Allow customers to download exports* is on; otherwise no button and the server refuses | Automated |
| 5 | Try a batch URL that is not shared | "Not found" | Browser + Automated |

### 6.6 God mode (one account, every role)

Accounts flagged as gods see a gold **View as** switch in the top bar, on every page and in every perspective.

1. Pick **Annotator**, **Reviewer**, **Adjudicator**, **Customer**, **Project admin**, **Organization admin** or
   **Organization owner**. The page reloads at *My work* and the whole site (menus, queues, permissions) is that role's.
2. Pick **Myself (real roles)** to go back.
3. To run the whole loop alone: switch to *Project admin*, open a batch, and assign an episode to yourself as both
   annotator and reviewer (gods are listed in both pickers). Switch to *Annotator* and submit; switch to *Reviewer*
   and review it (the blind pass still comes first); if it goes to adjudication, switch to *Adjudicator* and decide.
4. Only gods may review or adjudicate their own work. Each time it happens it is written to the audit trail
   (`independence.waived_for_god`).

Grant or remove the flag on the server: `scripts/prod.sh cli set-god --email someone@example.com` (add `--off`).

### 6.7 AI agents (automatic annotation, review, adjudication)

Free to try: the steps below use the built-in mock, which calls no model.

1. *Project admin -> AI agents -> New agent*. Create three agents, one per role, each with provider **Built-in mock**
   and model `mock/agree`. (The wizard pre-fills the suggested real models and limits; switch the provider to the mock.)
2. Open a batch with episodes in state *ready* -> **Bulk assign**. Tick the AI annotator, the AI reviewer and the AI
   adjudicator -> *Assign round-robin*. Nothing else is needed.
3. Watch the Episodes list: each row shows "AI annotator working", then "AI reviewer working", and ends *Approved*.
4. *Project admin -> AI agents -> Activity log*: one run per step. Open a reviewer run: the first prompt (independent
   pass) does not contain the annotation, the second does. Search for an episode name or a word such as "validation".
5. Failures with reasons: create an annotator on `mock/invalid-output` (fails validation after the repair rounds), one on
   `mock/unavailable` (provider down: 3 attempts, then fails), or give an agent a $0 spend limit. Assign an episode to
   each. The batch row shows the reason in red; the log has the detail; *Retry this work* re-queues it after you fix the cause.
6. Disputes: a reviewer on `mock/disagree` sends the episode to adjudication, where the AI adjudicator decides;
   an adjudicator on `mock/low-confidence` declines and leaves it to a person.
7. With a real model: create the agent with OpenRouter (server key or your own), press **Test** (one tiny call),
   then assign a single episode before a whole batch. Sampled frames are sent to the provider.

Note: the default QA policy requires human review of every episode, so a batch reviewed only by agents is recommended
for *rework* at the gate. Change the `human_review_coverage` threshold in the policy, or override the gate with a reason.

## 7. Test scenarios

### 7.1 Disagreement -> adjudication -> reflected everywhere

Preconditions: a batch with at least one *Ready* episode; annotator, reviewer, adjudicator accounts.

1. Admin assigns annotator + reviewer.
2. Annotator labels the episode with *Task outcome = success* and submits.
3. Reviewer, in the blind pass, sets *Task outcome = partial*; submits; then gives verdict **approve**.
4. Expected: episode goes to **Adjudication** (not Approved) with reason *Label disagreement*.
5. Adjudicator opens it, chooses **Accept annotator**, rationale "Object ends in the bowl; outcome is success."
6. Expected: episode *Approved*.
7. Admin: **QA dashboard** -> **Run quality gate** -> result appears -> **Accept / Rework / Reject…** -> Accept.
8. Admin: **Exports** -> **Request export** -> download when *done*.

Evidence to inspect
- Episode **State timeline**: `independent_review -> adjudication -> episode_approved -> batch_qa -> accepted`.
- QA dashboard: *Adjudication rate* and *Reviewer disagreement rate* above 0; the episode row says *Adjudicated: yes*.
- Batch **Audit**: `review.blind_recorded`, `review.final_recorded`, `episode.transition` to *adjudication*,
  `adjudication.resolved` (with your rationale), `batch.qa_computed`, `batch.qa_decided`.
- Export: `episodes.jsonl` has the adjudication summary for that episode; `annotations/episode_labels.parquet` has
  `outcome = success`; `audit.jsonl` contains the same events.

Status: **automated** (`test_e2e_workflow.py`), performed in the **browser** once, and executed on 4 real-data
batches by `scripts/validate_datasets.py`.

### 7.2 Machine review, provenance, and missing credentials

Preconditions: default configuration (`deterministic` + `mock_vlm` enabled, no VLM key).

1. Annotator adds a caption whose text ends with `[mock:critical]` and submits.
2. Reviewer does the blind pass with the same answers as the annotator, then opens the **Machine** tab.
3. Expected: two machine reviews. *deterministic* (provider `das`): approve, or findings such as telemetry jumps.
   *vlm* (provider `mock`): **reject** with one critical finding pointing at that caption, showing model, version,
   rubric and the evidence marker.
4. Reviewer approves anyway.
5. Expected: episode goes to **Adjudication**, reason *Human-machine conflict*. The annotator's submission is
   unchanged - machine output is advice, never an edit.
6. **Admin -> Integrations**: *VLM reviewer* shows "not available - VLM_PROVIDER / VLM_API_KEY not configured".
   If `vlm` is also listed in `MACHINE_REVIEWERS` without credentials, each submission adds a
   `review.machine_skipped` audit entry with that reason. Nothing else is affected.

Other markers: `[mock:major]`, `[mock:uncertain]`. Status: **automated** (`test_qa_gate.py`); Machine tab seen in the
**browser**. A real VLM has never been called.

### 7.3 Media: upload, processing, playback, sync

Preconditions: two short MP4 files and (optional) a telemetry file. `backend/das/fixtures.py` can generate them, or
use your own.

1. Admin: batch -> **Episodes** -> upload both videos as cameras `front` and `wrist`, plus telemetry ->
   **Create, upload and ingest**.
2. Expected: *Validating* -> *Ready* (seconds for small clips; about 75 s for three 20-second 720p cameras on this
   server). Episode page **Media & metadata** lists each camera with resolution, frame rate, duration, and the
   original file with its SHA-256.
3. Open the annotate workspace: both cameras play together; drag the scrubber - both jump; telemetry lanes sit under
   the timeline and the playhead crosses them.
4. Failure test: upload a text file renamed to `.mp4`. Expected: *Ingest failed* with "not a readable video …
   Discard this upload, add a valid video file and retry ingestion". Press **Discard this upload**, add a good
   file with **Add media**, **Retry ingestion** -> *Ready*.

Common symptoms

| Symptom | Likely cause |
|---|---|
| Stuck in *Validating* for minutes | Worker not running or busy (one transcode at a time by design) |
| Video area black, spinner | Stream still processing, or the session expired (reload) |
| Cameras drift apart | Files have different lengths/frame rates - a sync warning is shown on the episode page |
| Telemetry lanes missing | File format not recognized - see the warning on the episode page |

Status: upload -> HLS -> playback **automated** and seen in the **browser** (two cameras, playback advancing).
Broken-file -> discard -> retry is **automated**; the **Discard this upload** button was added after the browser
pass and is **manual**. Frame-exact seeking is approximate. Multi-GB uploads: **manual**.

### 7.4 Batch quality gate: a pass and a fail

Default example thresholds (edit under **Admin -> QA policies**): schema completeness = 100 %, episode pass rate
>= 90 %, residual critical defects = 0, residual major defects <= 5 %, indeterminate <= 10 %, human review coverage = 100 %.

**Passing batch**
1. All episodes approved (as in 7.1). **QA dashboard** -> *Blockers* says nothing blocks the gate.
2. **Run quality gate**. Expected: every check *pass*, recommendation **Accept**.
3. **Verify reproducibility** -> *reproduced*. Then **Accept**. Batch status *Accepted*.

**Failing batch**
1. Batch of two episodes. Approve one normally. For the other, the reviewer chooses verdict *uncertain* and the
   adjudicator decides **Indeterminate**.
2. **Run quality gate**. Expected: *Episode pass rate* 50 % (fails >= 90 %) and *Indeterminate rate* 50 % (fails
   <= 10 %); recommendation **Rework**.
3. Try **Accept** without a rationale -> refused ("override rationale required").
4. Choose **Rework**, tick the episode(s) to redo, give a rationale. Expected: batch *Rework*; ticked episodes
   return to the annotator's queue with the reviewer's feedback; the failed result stays in *Result history* and
   still reproduces.

Also: running the gate while an episode is still in progress is refused and the blocker is named.

Status: both paths **automated** (`test_qa_gate.py`, `test_e2e_workflow.py`). Browser: pass path and opening the
Rework dialog; **confirming Rework/Reject in the UI is manual**.

### 7.5 Import and export

Formats actually exercised with **real** data: LeRobot v2.1 (RoboInter, including its own annotations), raw DROID
(HDF5 + 3 MP4), raw BridgeData V2 (JPEG frames), robomimic HDF5 (low-dim; a proxy video is rendered because the
file has no images). With synthetic data only: MP4 + JSON folder, telemetry JSON/CSV, CVAT XML.

1. `scripts/dev.sh up`
2. `cd backend && .venv/bin/python -m das.cli import-dataset --format mp4_json --path <folder with .mp4 files> --project "Import test"`
3. Expected: JSON listing each episode and any warnings; in the UI a new project with the episodes going *Ready*.
4. Run them through 7.1, then **Exports -> Request export**, download, unpack.
5. Expected in the archive: `manifest.json` (schema, policy, gate result, file hashes), `episodes.jsonl`,
   `annotations/items.parquet`, `annotations/episode_labels.parquet`, `lerobot/…`, `audit.jsonl`.

A complete run over 7 real episodes is recorded in the [dataset validation report](dataset-validation-report.md)
(exports were 9-25 KB each). The real samples are not in the repository; the report shows how to re-fetch them
within the download budget.

## 8. Security checklist

| Check | How to test | Status |
|---|---|---|
| Not signed in -> no data | Private window: open `/api/auth/me` or any batch URL -> 401 / login page | Automated |
| Sign-in link works once | Use a link, then use it again -> "invalid or expired" | Automated |
| Expired link fails | Wait 15+ minutes | Automated (by expiring it in the database) |
| No account discovery | Request a link for an unknown address -> same message as for a known one, no e-mail | Automated |
| Sign-in attempts are limited | 6+ requests for one address in an hour -> no more e-mails | Automated |
| Sign out really ends the session | Sign out, press Back | Automated |
| Roles enforced by the server | As annotator open `/projects/<id>/admin` -> permission denied; an unassigned annotator opening another episode's URL -> not found | Automated + Browser |
| No access across organizations/projects, including video URLs | As a user of another organization, paste an episode or `.m3u8` URL -> not found | Automated |
| Storage is private | Open a MinIO object URL directly -> access denied | Automated |
| History cannot be rewritten | Direct SQL `UPDATE`/`DELETE` on submitted work, reviews, audit -> database error | Automated |
| Secrets not shown | **Admin -> Integrations** shows only "configured / not configured" | Automated |
| **Reachable only over Tailscale** | From a device *off* the tailnet: `curl -m 10 https://data.somuchflare.com` must fail; on the server `ss -tlnp` shows ports 443/9443 only on the `100.x` address | **Manual - after deployment** |
| Admin/infra endpoints closed | On the tailnet: `/metrics`, `/api/docs`, `/api/dev/mailbox` -> 404; MinIO console unreachable | **Manual - after deployment** |
| Logs carry no secrets | `docker compose logs api worker \| grep -i -E "token=\|api_key\|secret"` -> nothing | **Manual - after deployment** |

Details: [security](security.md).

## 9. Troubleshooting

| Problem | What to do |
|---|---|
| No sign-in e-mail (production) | `RESEND_API_KEY` / `EMAIL_FROM` missing or the sender domain is not verified in Resend. `/readyz` shows `email_mode`. Without a key, production sign-in is impossible by design |
| No sign-in e-mail (development) | Expected: open `/api/dev/mailbox?email=…` |
| "Too many requests" on sign-in | Rate limit; wait, or in development it is raised by `scripts/dev.sh` |
| Every button fails with "cross-origin request refused" | The address in the browser differs from `APP_BASE_URL` |
| `/readyz` not ready | It names the failing dependency (postgres / redis / object_storage). `scripts/dev.sh status` or `docker compose ps` |
| Nothing progresses after submit / upload | Worker down or NATS unreachable: `dev-data/logs/worker.log` or `docker compose logs worker`. Work is not lost - pending events wait in the database and are delivered when the worker returns |
| Upload fails immediately | The browser cannot reach object storage: check `S3_PUBLIC_ENDPOINT_URL` (production: port 9443 on the same host) |
| *Ingest failed* | Read the message on the episode row; discard the bad upload, add a good file, **Retry ingestion** |
| "unsupported telemetry format" / dataset format | Supported: JSON, CSV, Parquet, HDF5; dataset adapters `mp4_json`, `lerobot_v21`, `robomimic`, `droid_raw`, `bridge_raw`. Pickle/LMDB sources are refused on purpose |
| VLM reviewer "not available" | Expected without `VLM_PROVIDER` + `VLM_API_KEY`. Human and deterministic review continue |
| Snowflake sync says not configured | Expected unless `SNOWFLAKE_ENABLED=true` and credentials are set; local Parquet extracts are still written |
| Gate will not run | The dashboard's *Blockers* box lists unresolved episodes |
| Export refused | Batch is not *Accepted* |

More: [operations](operations.md).

## 10. Final acceptance checklist

Local (possible today)

- [ ] `scripts/dev.sh up` ends with the sign-in hint; `scripts/dev.sh status` shows everything *up*
- [ ] `cd backend && .venv/bin/pytest` -> 17 passed
- [ ] Sign in as owner via the dev mailbox
- [ ] Create a batch; upload a two-camera episode; it becomes *Ready*
- [ ] Assign annotator and reviewer; same person for both is refused
- [ ] Annotate: playback in sync, segment + box created, autosave shows *Saved*, submit succeeds
- [ ] Reviewer cannot see the annotation before the blind pass; can after
- [ ] Disagreement sends the episode to adjudication; decision moves it on (7.1)
- [ ] `[mock:critical]` caption produces a machine finding with provenance and a human-machine conflict (7.2)
- [ ] Broken video -> *Ingest failed* -> discard -> retry -> *Ready* (7.3)
- [ ] Passing gate: accept, reproducibility verified; failing gate: recommendation *Rework*, override needs rationale (7.4)
- [ ] Export downloads and contains the six kinds of files (7.5)
- [ ] Customer sees only shared, accepted batches
- [ ] Audit tab shows who did what for all of the above

Production (after the owner's checklist)

- [ ] `docker compose ps` all healthy; `python -m das.cli check` clean
- [ ] Sign-in e-mail arrives through Resend; link works once
- [ ] Site loads on the tailnet with a valid certificate
- [ ] Site does **not** load off the tailnet; only the `100.x` address listens
- [ ] Upload from the browser works through port 9443
- [ ] Backup script runs; a restore drill has been done once
- [ ] Grafana shows the *DAS overview* dashboard (if the observability profile is on)
