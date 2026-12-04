# Dataset validation report

Run date: 2026-12-02. Everything below was actually executed on the build machine unless a line says otherwise.

## Summary

| Dataset | Result | Episodes run through the full workflow | Bytes downloaded |
|---|---|---|---|
| RoboInter-Data (DROID-derived LeRobot v2.1 subset) | **Tested** - video, telemetry and the dataset's own annotations imported | 2 | 2,349,121 |
| DROID (raw 1.0.1) | **Tested** - 3 cameras + robot telemetry | 1 | 86,695,121 |
| BridgeData V2 (raw) | **Tested** - image frames + language instruction | 1 | 2,330,113 |
| robomimic (Lift, PH, low-dim) | **Tested** - telemetry only; a proxy video had to be rendered | 3 | 21,084,088 |
| Poseidon / PSDN preview samples (4 sets) | **Imported for private review** after the owner accepted the terms (2026-12-04): video only | 11 | 252,369,206 |
| RH20T | **Metadata only**, as planned - nothing downloaded | 0 | 0 (web pages only) |
| Research overhead (dataset cards, file listings, HEAD requests, all datasets) | | | 1,277,096 |
| **Total** | | **18 episodes** | **366,104,745 B = 30.5 % of the 1,200,000,000 B ceiling** |

- Largest single dataset: DROID, 86.7 MB (limit 500 MB). No dataset exceeded 3 episodes.
- No paid access, no GPU, no model training, no paid inference. Automated review used only the deterministic
  reviewer and the mock VLM.
- Every byte fetched from a dataset host went through `scripts/fetch_sample.py`, which refuses a request *before*
  sending it if the aggregate or per-dataset cap would be exceeded. The ledger is `dataset-samples/LEDGER.tsv`
  (1,554 entries; most are 512-byte tar headers, see RoboInter below).
- Source files are stored read-only under `dataset-samples/` (git-ignored, never committed). Imports copy them into
  object storage as immutable originals; nothing modifies the samples.

**"Full workflow" means**, for each of the 7 episodes, over the live HTTP API (`scripts/validate_datasets.py`):
import -> ffprobe + HLS transcode -> HLS master/variant playlists, first segment and poster fetched through the
authenticated gateway -> telemetry summaries fetched -> assignment -> annotator draft (seeded from imported
annotations where they exist) -> validation -> submit -> deterministic + mock-VLM review -> blind human review ->
final review -> (first episode of each batch: deliberate outcome disagreement -> adjudication -> resolved) ->
batch quality gate -> accept -> reproducibility check -> export -> download and open the archive.
All four batches ended `accepted`, all gate results reproduced, all exports were produced. The machine-readable
result of the run is `dataset-samples/validation-run.json`.

What this run does **not** show: that a human can comfortably annotate these episodes in the browser (the run used
API calls, with scripted placeholder labels for datasets that have no annotations of their own), or anything
about annotation quality on real data.

## Per-dataset detail

### 1. RoboInter-Data

| | |
|---|---|
| Source | `huggingface.co/datasets/InternRobotics/RoboInter-Data`, revision `0208b79c34eca4d214cdb5d07f5ae0f7cc634340`, folder `Annotation_with_action_lerobotv21/lerobot_droid_anno` |
| Licence | **CC BY-NC-SA 4.0** (stated in the dataset's access prompt); underlying data from DROID and RH20T keep their own terms. **Non-commercial evaluation only.** The import marked the project "not cleared for commercial use" and stamped the licence on every episode and in the export manifest. |
| Access | The API reports the repository as not gated and files download anonymously, although the dataset card shows an access form. We did not submit the form. |
| Sample | Episodes `000119` (401 frames, 40.1 s) and `000586` (121 frames, 12.1 s) of chunk 000: 2 Parquet files + 4 MP4s (cameras `primary`, `wrist`, 320x180, 10 fps) + `meta/info.json` |
| Adapter | `lerobot_v21` |

How a 2-episode sample was obtained: the dataset ships each 1,000-episode chunk as one uncompressed `.tar`
(230 MB for tables, 846 MB for videos), so "download 3 episodes" is not directly possible. The fetcher walked the
tar headers with 512-byte HTTP Range requests (1,502 requests) and then range-fetched only the six members needed.
Total 2.35 MB instead of ~1.08 GB.

Results
- Ingest/transcode: 3-5 s per episode. One 180p HLS rendition per camera (never upscaled).
- Telemetry: 15 numeric streams per episode (state, action, joint/TCP poses, gripper...). The file's `timestamp`
  column agreed with frame index / fps.
- **The dataset's own annotations were imported** as an *import proposal* that seeds the annotator's draft
  (155 and 54 items): primitive-skill segments with sub-task text, the contact event, object / gripper / placement /
  affordance boxes, and gripper traces. Segments derived from the per-frame skill labels matched the dataset's own
  `annotation.time_clip` exactly. All imported items passed the platform validators against the transcoded media.
- Deterministic reviewer: 12 *minor* findings on episode 000119 (sample-to-sample jumps > 13 sigma in
  `action_cartesian_velocity`) - plausible teleoperation jerks, correctly non-blocking.

Gaps found
- Boxes and traces exist for **every frame** in the source; the importer samples every 10th frame (boxes) / 30th
  frame (traces) to keep the annotation document usable. That is lossy; dense per-frame geometry needs a table-shaped
  store rather than JSON items.
- Trajectories (traces) are stored and exported but only listed read-only in the UI.
- `annotation.segmentation` was empty in both sampled episodes; mask import is unexercised.
- The dataset's richer annotation store is LMDB with **pickled** values. Not supported on purpose: unpickling
  third-party files can execute code. A safe converter (run in a sandbox, emitting Parquet) would be needed.
- RH20T-derived half of the dataset was not sampled (privacy caution from the RH20T publishers; see below).

### 2. DROID (raw)

| | |
|---|---|
| Source | `storage.googleapis.com/gresearch/robotics/droid_raw/1.0.1/RAIL/success/2023-10-01/Sun_Oct__1_11:57:11_2023/` |
| Licence | CC BY 4.0, as stated in the DROID paper (arXiv 2403.12945); the project site itself carries no licence text. Hugging Face mirrors under other licences were not used. |
| Sample | 1 episode: `trajectory.h5` (6.2 MB), 3 MP4s (1280x720, 24-29 MB each), metadata JSON |
| Adapter | `droid_raw` |

Results
- 3 cameras (`wrist`, `ext1`, `ext2`) transcoded to 360p + 720p HLS in 74 s total on 2 shared vCPUs (FFmpeg limited
  to one thread). Derivatives 21 MB for 77 MB of originals.
- 10 telemetry streams (commanded/observed Cartesian and joint positions, velocities, torques, gripper).
- Deterministic reviewer: 4 minor velocity-jump findings.

Gaps found
- **Time base mismatch (important).** Each MP4 has 1,170 frames - exactly one per control step - but is written at
  a nominal 60 fps, so it plays for 19.5 s while the robot clock spans 83.2 s (~14 Hz control). The importer detects
  this, warns, and rescales the telemetry clock onto the video clock (factor 0.2345) so the two stay aligned in the
  workspace. Annotations are therefore in *video seconds*, not real seconds; the factor is stored in the episode
  metadata. A proper fix is a per-stream frame-to-time map; the platform currently assumes constant frame rate.
- Per-camera capture offsets are computed and stored in metadata but not applied to playback.
- Stereo (SVO) recordings and depth are not used. Camera extrinsics are not imported.
- The source metadata contains the data collector's personal name. The importer drops it and keeps only the
  pseudonymous collector id.

### 3. BridgeData V2 (raw)

| | |
|---|---|
| Source | `rail.eecs.berkeley.edu/datasets/bridge_release/raw/bridge_data_v2/datacol1_toykitchen1/many_skills/0/2023-03-15_14-35-28/` (no versioning on the host; files dated 2023) |
| Licence | CC BY 4.0 (stated on rail-berkeley.github.io/bridgedata) |
| Sample | 1 trajectory: 26 JPEG frames (640x480) of camera `images0`, `lang.txt`, collection metadata |
| Adapter | `bridge_raw` |

Results
- Frames assembled into an MP4 at 5 fps (the dataset's collection rate) -> 5.2 s episode, 360p HLS.
- Task instruction taken from `lang.txt` ("move the green object in the silver bowl").

Gaps found
- The dataset stores frames, not video; the stored "original" is the assembled MP4 (flagged in episode metadata),
  not the JPEGs.
- Actions/proprioception in this dataset are Python pickles (`obs_dict.pkl`, `policy_out.pkl`). They were neither
  downloaded nor read, so this episode has no telemetry. Use the TFDS/RLDS release for actions; an RLDS adapter does
  not exist yet.
- Very short episodes (26 frames) make the default 4-way action segmentation awkward at 5 fps; frame stepping works
  but each step is 200 ms.

### 4. robomimic

| | |
|---|---|
| Source | `huggingface.co/datasets/robomimic/robomimic_datasets`, revision `74fa018461f479cd9fd15b924a16103012096203`, `v1.5/lift/ph/low_dim_v15.hdf5` (sha256 `2067777c...13eb540`) |
| Licence | MIT per the dataset card (simulated data, no privacy concerns) |
| Sample | The smallest official file still contains 200 demonstrations; the whole 21 MB file was downloaded and only **3 demos** (`demo_0..2`, 57-59 steps) were imported |
| Adapter | `robomimic` |

Results
- 13 telemetry streams per demo (actions, end-effector pose, joints, gripper, object state, rewards, dones) at 20 Hz.

Gaps found
- **Low-dim robomimic files have no images, and the platform requires at least one video per episode.** The importer
  renders a clearly labelled *proxy* video (end-effector trace, gripper bar) and sets `video_is_proxy` in metadata.
  That is enough to exercise the workflow, not to annotate meaningfully. Image-observation files (`image_v15.hdf5`,
  much larger) are handled by the same adapter code path but were **not** downloaded or tested.
- Simulator state (`states`, `model_file`) is ignored.

### 5. Poseidon / PSDN preview samples - imported for private review

The owner accepted the terms on Hugging Face and supplied a read token. `scripts/fetch_psdn_samples.py` took the three
smallest clips of each set (two where only two exist) plus the small text files, checking the listed size against the
budget before each request. `scripts/import_psdn_samples.py` loaded them through the `mp4_json` adapter: one project
per set, one episode per clip, the clip's title as the task instruction.

| Set (`psdn-ai/...`) | Clips | Format | Bytes |
|---|---|---|---|
| `first-person-task-video-samples` | 3 | 960x544 to 1280x720, 30 fps, 14-40 s | 35.5 MB |
| `egocentric-activity-video-samples` | 2 | 1920x1080, 30 fps, 40 s | 117.5 MB |
| `behavioral-multimodal-video-samples` | 3 | 720x720, 30 fps, 40-62 s | 14.2 MB |
| `humanoid-robot-manipulation-samples` | 3 | 1920x1080, 60 fps, 30-43 s | 85.1 MB |

- **Terms (TERMS.md, identical in all four):** "private review of dataset structure and media quality"; redistribution,
  model training, benchmarking or production use need a written agreement with Poseidon. Each project is marked
  not-for-commercial-use with this text. Because of these terms the clips are **not sent to any model provider**: the
  SAM 3.1 and VLM reviewers are not enabled on these projects. They are included in the owner's private backup bucket.
- Video only: no telemetry, depth or labels are in the preview files, although the tags mention them.
- No adapter changes were needed. All clips transcoded to HLS.

### 6. RH20T - metadata only

Not downloaded. Licence is split by scene (CC BY-SA 4.0 for scenes 1-5; non-commercial for scenes 6-10) and the
publishers warn that recordings may contain volunteers' faces and voices. Importing it needs a privacy decision
first. The RoboInter LeRobot export of RH20T would use the same `lerobot_v21` adapter.

## Formats exercised vs. not

| Format / adapter | Exercised with real data | Exercised with synthetic fixtures | Not exercised |
|---|---|---|---|
| MP4 upload (browser path, presigned PUT) | | yes (tests) | multipart upload of a multi-GB file |
| `mp4_json` directory | | yes (unit test) | PSDN samples |
| LeRobot v2.1 (+ RoboInter annotation columns) | yes | yes | LeRobot v3, image-in-Parquet datasets |
| robomimic HDF5 | yes (low-dim) | | image HDF5 |
| DROID raw (HDF5 + MP4) | yes | | SVO/stereo/depth |
| BridgeData raw (frames) | yes | | pickled actions (unsupported by design) |
| Telemetry JSON / CSV | | yes | |
| RLDS / TFDS | | | no adapter |
| LMDB annotation stores | | | unsupported by design (pickle) |
| CVAT video XML | | yes (unit test) | live CVAT |

## What the validation changed in the product

- Importer now reports (not silently repairs) malformed or out-of-frame source boxes.
- Time-base detection and telemetry rescaling were added because of DROID.
- A discard-upload action was added so an episode with a broken video can be recovered.
- NATS subject names are now namespaced per stream after test and dev streams collided.

## Re-running

```bash
scripts/dev.sh up
python3 scripts/fetch_sample.py total                       # shows the byte ledger
cd backend && .venv/bin/python -m das.cli import-dataset --format droid_raw \
   --path ../dataset-samples/droid/episode_RAIL_2023-10-01-11h-57m-11s --project "Dataset validation: DROID" \
   --license "CC BY 4.0 (stated in the DROID paper)"
cd .. && backend/.venv/bin/python scripts/validate_datasets.py
```

The samples are not in the repository. Re-downloading them costs the same ~114 MB again; the ledger keeps counting.
