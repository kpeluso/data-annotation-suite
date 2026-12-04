# Data model

PostgreSQL, 40 tables (`backend/das/models.py`, migrations in `backend/migrations/versions`). Foreign keys
everywhere (deferred to commit time). Timestamps are UTC.

| Area | Tables | Notes |
|---|---|---|
| Tenancy & people | `organizations`, `users`, `org_memberships`, `project_memberships`, `invitations` | project roles: admin, annotator, reviewer, adjudicator, customer |
| Auth | `magic_link_tokens` (hash only), `auth_sessions`, `dev_mailbox` (dev only) | |
| Work definition | `projects`, `task_definitions`, `annotation_schemas` (versioned, immutable), `qa_policies`, `qa_policy_versions` (immutable) | a batch pins one schema version and one policy |
| Data | `batches`, `episodes`, `media_assets` (immutable originals, sha256), `media_streams` (one per camera), `media_artifacts` (HLS, posters), `sensor_streams` (telemetry summaries + downsampled preview) | |
| Annotation | `annotations` (one per episode), `annotation_revisions` (draft -> submitted, immutable once submitted; origin annotator/adjudicator/import/preannotation), `annotation_items` (query projection of the payload), `annotation_assignments` | payload format `das.annotation/v1` |
| Review | `review_assignments`, `reviewer_provenance` (human or model: provider, model, version, rubric, prompt hash, inputs), `review_submissions` (phase blind/final/machine), `review_findings` | append-only |
| Adjudication | `adjudications`, `adjudication_findings` | resolved rows are frozen |
| Workflow & audit | `workflow_transitions`, `audit_events` (sequence-numbered), `outbox_events`, `processed_events` | append-only |
| Quality | `episode_quality_results`, `batch_quality_results` (policy snapshot, metrics, checks, inputs hash, decision) | decided rows are frozen |
| Export & integration | `export_jobs`, `export_artifacts`, `integration_configs` (non-secret), `warehouse_cursors` | |

## Annotation payload (`das.annotation/v1`)

```json
{"format": "das.annotation/v1",
 "episode_labels": {"outcome": "success", "usable": true, "notes": ""},
 "items": [
  {"id": "a1", "track": "actions", "type": "segment", "label": "grasp", "start": 2.0, "end": 3.4},
  {"id": "e1", "track": "events",  "type": "event",   "label": "contact", "t": 2.1},
  {"id": "c1", "track": "captions","type": "caption", "start": 0, "end": 3.4, "text": "The arm grasps the block."},
  {"id": "b1", "track": "objects", "type": "bbox", "label": "target_object", "t": 2.5, "stream": "front",
   "geometry": {"kind": "bbox", "x": 0.4, "y": 0.45, "w": 0.15, "h": 0.2}}]}
```

Times are seconds on the episode clock; image coordinates are normalized 0..1 on the named camera.

### Item types and how complete each is

| Type | Status |
|---|---|
| segment, event, caption, frame_label, bbox | **Full**: editor, validation, review, export |
| polygon, keypoints, mask, object_track, gripper_state, trajectory, pose, point_cloud_ref, sensor_range | **Stored**: validated, imported/exported, listed read-only in the UI; no drawing tools yet |

## What is immutable (database triggers, migration `0002`)

Submitted `annotation_revisions`; all `review_submissions`, `review_findings`, `reviewer_provenance`;
`audit_events`; `workflow_transitions`; `annotation_schemas`; `qa_policy_versions`; `episode_quality_results`;
resolved `adjudications`; decided `batch_quality_results`. Corrections are always new rows that point at what they
supersede.
