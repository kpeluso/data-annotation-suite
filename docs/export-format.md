# Export format (`das.export/v1`)

An export is a `.tar.gz` created by the worker for one batch and stored in object storage. Only **accepted**
batches can be exported (an admin may explicitly request a *provisional* export of a non-accepted batch; the
manifest then says `"provisional": true`).

| File | Content |
|---|---|
| `manifest.json` | format, batch/project ids and names, schema version + definition, QA policy version, the accepted gate result (metrics, checks, decision, who/when), data-license note of the project, file list with sha256 |
| `episodes.jsonl` | one line per episode: ids, name, final state, task instruction, metadata, cameras (codec, fps, size, duration, sha256 of the original), telemetry stream summaries, approved revision id + hash, review/adjudication summary |
| `annotations/episode_labels.parquet` | episode_id, field, value |
| `annotations/items.parquet` | one row per annotation item: ids, track, type, label, start/end/t, text, confidence, stream, geometry (JSON), attrs (JSON), revision id, origin |
| `lerobot/annotations/frame_labels.parquet` | per-frame expansion of temporal items (`episode_index`, `frame_index`, `timestamp`, track -> label) at the episode's frame rate, to join onto LeRobot episode tables |
| `lerobot/meta/das_episodes.jsonl`, `lerobot/meta/das_annotations_info.json` | side-car metadata (`das-lerobot-annotations/v1`) |
| `audit.jsonl` | the audit trail of the batch and its episodes |

Notes

- Media is **not** copied into the export by default (it would duplicate large, possibly licence-restricted files);
  episodes carry the object key, size and sha256 of each original so the export can be matched to source media.
  The API accepts `include_media: true` to embed originals under `media/`; that option exists in code but was not
  exercised in testing.
- The LeRobot output is an annotation side-car, not a complete LeRobot dataset; it has not been loaded with the
  `lerobot` library.
- Indeterminate episodes are listed with their state and no approved annotation.
