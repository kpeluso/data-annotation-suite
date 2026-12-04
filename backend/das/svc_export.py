"""Versioned exports.

`das.export/v1` - a .tar.gz with:
  manifest.json                 what/when/who, schema, policy version, the decided quality result, file hashes
  episodes.jsonl                one line per episode: metadata, streams, final annotation, full lineage
                                (revisions, human + machine reviews with provenance, adjudications)
  annotations/items.parquet     flat table of final annotation items (segments, events, captions, geometry)
  annotations/episode_labels.parquet
  lerobot/...                   optional `das-lerobot-annotations/v1` mapping (see docs/export-format.md)
  audit.jsonl                   audit trail for the batch and its episodes
Media is referenced (object key + sha256 + size), not copied, unless options.include_media is true.
Only accepted batches produce a final export; anything else is marked "provisional": true.
"""
import hashlib
import io
import json
import os
import tarfile
import uuid
from datetime import datetime, timezone

import pyarrow as pa
import pyarrow.parquet as pq
from sqlalchemy import or_, select

from . import media, obs, storage
from .audit import Actor, audit, emit
from .db import session_scope
from .errors import conflict, invalid
from .models import (Adjudication, AnnotationRevision, AnnotationSchema, AuditEvent, Batch, BatchQualityResult, Episode,
                     ExportArtifact, ExportJob, MediaAsset, MediaStream, Project, ReviewerProvenance, ReviewFinding,
                     ReviewSubmission, SensorStream, TaskDefinition)
from .statemachine import transition_batch, transition_episode

EXPORT_FORMAT = "das.export/v1"
LEROBOT_MAPPING = "das-lerobot-annotations/v1"
FORMATS = (EXPORT_FORMAT,)


def request_export(db, batch: Batch, user_id, options: dict) -> ExportJob:
    provisional = batch.status not in ("accepted", "exported")
    if provisional and not options.get("allow_provisional"):
        raise conflict("only accepted batches can be exported (pass allow_provisional to export work in progress, clearly marked)",
                       "batch_not_accepted")
    job = ExportJob(id=uuid.uuid4(), project_id=batch.project_id, batch_id=batch.id, format=EXPORT_FORMAT, requested_by=user_id,
                    options={"include_media": bool(options.get("include_media")), "lerobot": options.get("lerobot", True),
                             "provisional": provisional})
    db.add(job)
    audit(db, Actor("user", user_id), "export.requested", "export_job", job.id, project_id=batch.project_id, batch_id=batch.id,
          data=job.options)
    emit(db, "export.requested", {"export_job_id": str(job.id), "batch_id": str(batch.id)})
    return job


def _j(o):
    return json.dumps(o, sort_keys=True, default=str)


def _episode_record(db, ep: Episode, final_rev: AnnotationRevision | None) -> dict:
    streams = []
    for st in db.scalars(select(MediaStream).where(MediaStream.episode_id == ep.id).order_by(MediaStream.position)):
        a = db.get(MediaAsset, st.asset_id)
        streams.append({"camera": st.camera, "start_offset_s": st.start_offset_s, "duration_s": st.duration_s, "fps": st.fps,
                        "width": st.width, "height": st.height, "codec": st.codec, "frame_count": st.frame_count,
                        "original": {"filename": a.filename, "object_key": a.object_key, "size_bytes": a.size_bytes, "sha256": a.sha256}})
    sensors = [{"name": s.name, "kind": s.kind, "shape": s.shape, "rate_hz": s.rate_hz, "channels": s.channels, "stats": s.stats,
                "source_asset_id": str(s.asset_id) if s.asset_id else None}
               for s in db.scalars(select(SensorStream).where(SensorStream.episode_id == ep.id).order_by(SensorStream.name))]
    revisions = [{"revision_id": str(r.id), "revision_no": r.revision_no, "origin": r.origin, "status": r.status,
                  "author_id": str(r.author_id) if r.author_id else None, "parent_revision_id": str(r.parent_revision_id) if r.parent_revision_id else None,
                  "payload_sha256": r.payload_sha256, "submitted_at": r.submitted_at, "provenance": r.provenance}
                 for r in db.scalars(select(AnnotationRevision).where(AnnotationRevision.episode_id == ep.id).order_by(AnnotationRevision.revision_no))]
    reviews = []
    for s in db.scalars(select(ReviewSubmission).where(ReviewSubmission.episode_id == ep.id).order_by(ReviewSubmission.created_at)):
        p = db.get(ReviewerProvenance, s.provenance_id)
        reviews.append({
            "review_id": str(s.id), "revision_id": str(s.revision_id), "reviewer_type": s.reviewer_type, "phase": s.phase,
            "verdict": s.verdict, "confidence": s.confidence, "summary": s.summary, "created_at": s.created_at,
            "independent_payload": s.independent_payload if s.phase == "blind" else None,
            "provenance": {"user_id": str(p.user_id) if p.user_id else None, "provider": p.provider, "model": p.model,
                           "model_version": p.model_version, "rubric_version": p.rubric_version, "executed_at": p.executed_at,
                           "duration_ms": p.duration_ms, "inputs": p.inputs},
            "findings": [{"kind": f.kind, "severity": f.severity, "category": f.category, "target_type": f.target_type, "target_ref": f.target_ref,
                          "start_s": f.start_s, "end_s": f.end_s, "stream": f.stream, "rationale": f.rationale, "confidence": f.confidence,
                          "correction": f.correction, "evidence": f.evidence}
                         for f in db.scalars(select(ReviewFinding).where(ReviewFinding.submission_id == s.id))]})
    adjs = [{"adjudication_id": str(a.id), "disputed_revision_id": str(a.revision_id), "reasons": a.reasons, "decision": a.decision,
             "rationale": a.rationale, "adjudicator_id": str(a.adjudicator_id) if a.adjudicator_id else None,
             "result_revision_id": str(a.result_revision_id) if a.result_revision_id else None, "resolved_at": a.resolved_at,
             "disagreement": a.disagreement}
            for a in db.scalars(select(Adjudication).where(Adjudication.episode_id == ep.id).order_by(Adjudication.created_at))]
    return {"episode_id": str(ep.id), "name": ep.name, "state": ep.state, "task_instruction": ep.task_instruction,
            "duration_s": ep.duration_s, "meta": ep.meta, "correlation_id": ep.correlation_id, "streams": streams, "sensor_streams": sensors,
            "annotation": None if final_rev is None else {"revision_id": str(final_rev.id), "revision_no": final_rev.revision_no,
                                                          "origin": final_rev.origin, "payload_sha256": final_rev.payload_sha256,
                                                          "payload": final_rev.payload},
            "lineage": {"revisions": revisions, "reviews": reviews, "adjudications": adjs}}


def _parquet_bytes(rows: list[dict], schema: pa.Schema) -> bytes:
    buf = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), buf)
    return buf.getvalue()


ITEMS_SCHEMA = pa.schema([("episode_id", pa.string()), ("episode_index", pa.int32()), ("item_id", pa.string()), ("track", pa.string()),
                          ("type", pa.string()), ("label", pa.string()), ("start_s", pa.float64()), ("end_s", pa.float64()),
                          ("text", pa.string()), ("confidence", pa.float64()), ("stream", pa.string()), ("geometry_json", pa.string())])
LABELS_SCHEMA = pa.schema([("episode_id", pa.string()), ("episode_index", pa.int32()), ("field", pa.string()), ("value_json", pa.string())])
FRAMES_SCHEMA = pa.schema([("episode_index", pa.int32()), ("frame_index", pa.int32()), ("timestamp", pa.float64()),
                           ("track", pa.string()), ("label", pa.string()), ("item_id", pa.string())])


def build_archive(db, job: ExportJob, out_path: str) -> dict:
    batch = db.get(Batch, job.batch_id)
    project = db.get(Project, batch.project_id)
    task = db.get(TaskDefinition, batch.task_definition_id)
    schema = db.get(AnnotationSchema, batch.schema_id)
    result = db.get(BatchQualityResult, batch.decided_result_id) if batch.decided_result_id else None
    provisional = job.options.get("provisional", False)
    states = ("accepted", "exported") if not provisional else ("accepted", "exported", "episode_approved", "batch_qa")
    eps = list(db.scalars(select(Episode).where(Episode.batch_id == batch.id, Episode.state.in_(states)).order_by(Episode.created_at, Episode.id)))
    files: dict[str, bytes] = {}
    ep_lines, items, labels, frames, le_eps = [], [], [], [], []
    for idx, ep in enumerate(eps):
        rev = db.get(AnnotationRevision, ep.approved_revision_id) if ep.approved_revision_id else None
        rec = _episode_record(db, ep, rev)
        rec["episode_index"] = idx
        ep_lines.append(_j(rec))
        if rev is None:
            continue
        for k, v in (rev.payload.get("episode_labels") or {}).items():
            labels.append({"episode_id": str(ep.id), "episode_index": idx, "field": k, "value_json": json.dumps(v)})
        fps = next((s["fps"] for s in rec["streams"] if s["fps"]), None)
        for it in rev.payload.get("items", []):
            s, e = it.get("start", it.get("t")), it.get("end", it.get("t"))
            items.append({"episode_id": str(ep.id), "episode_index": idx, "item_id": str(it.get("id")), "track": it.get("track"),
                          "type": it.get("type"), "label": it.get("label"), "start_s": s, "end_s": e, "text": it.get("text"),
                          "confidence": it.get("confidence"), "stream": it.get("stream"),
                          "geometry_json": json.dumps(it["geometry"]) if it.get("geometry") else None})
            if job.options.get("lerobot") and fps and it.get("type") == "segment" and s is not None and e is not None:
                for fi in range(int(round(s * fps)), int(round(e * fps))):
                    frames.append({"episode_index": idx, "frame_index": fi, "timestamp": round(fi / fps, 6), "track": it.get("track"),
                                   "label": it.get("label"), "item_id": str(it.get("id"))})
        le_eps.append({"episode_index": idx, "das_episode_id": str(ep.id), "source_episode_index": ep.meta.get("source_episode_index"),
                       "tasks": [ep.task_instruction] if ep.task_instruction else [], "length": int(round((ep.duration_s or 0) * fps)) if fps else None,
                       "episode_labels": rev.payload.get("episode_labels") or {}})
        if job.options.get("include_media"):
            for st in rec["streams"]:
                files[f"media/{idx:06d}/{st['camera']}/{st['original']['filename']}"] = storage.get_bytes(st["original"]["object_key"])
    files["episodes.jsonl"] = ("\n".join(ep_lines) + ("\n" if ep_lines else "")).encode()
    files["annotations/items.parquet"] = _parquet_bytes(items, ITEMS_SCHEMA)
    files["annotations/episode_labels.parquet"] = _parquet_bytes(labels, LABELS_SCHEMA)
    if job.options.get("lerobot"):
        files["lerobot/meta/das_annotations_info.json"] = _j({
            "mapping": LEROBOT_MAPPING, "codebase_version_targeted": "v2.1",
            "description": "Annotation side-car for a LeRobot v2.1 dataset: join on episode_index (and frame_index for frame labels). "
                           "It does not contain or rewrite the dataset's data/ or videos/ files.",
            "total_episodes": len(le_eps), "tracks": [t["key"] for t in schema.definition.get("tracks", [])]}).encode()
        files["lerobot/meta/das_episodes.jsonl"] = ("\n".join(_j(e) for e in le_eps) + ("\n" if le_eps else "")).encode()
        files["lerobot/annotations/frame_labels.parquet"] = _parquet_bytes(frames, FRAMES_SCHEMA)
    ep_ids = [e.id for e in eps]
    audit_rows = db.scalars(select(AuditEvent).where(or_(AuditEvent.batch_id == batch.id, AuditEvent.episode_id.in_(ep_ids or [uuid.uuid4()])))
                            .order_by(AuditEvent.seq))
    files["audit.jsonl"] = "".join(_j({"seq": a.seq, "at": a.at, "actor_type": a.actor_type, "actor_id": str(a.actor_id) if a.actor_id else None,
                                       "action": a.action, "entity_type": a.entity_type, "entity_id": str(a.entity_id) if a.entity_id else None,
                                       "episode_id": str(a.episode_id) if a.episode_id else None, "rationale": a.rationale, "data": a.data}) + "\n"
                               for a in audit_rows).encode()
    manifest = {
        "format": EXPORT_FORMAT, "generated_at": datetime.now(timezone.utc).isoformat(), "export_job_id": str(job.id), "provisional": provisional,
        "project": {"id": str(project.id), "name": project.name, "settings": project.settings},
        "batch": {"id": str(batch.id), "name": batch.name, "status": batch.status},
        "task": {"id": str(task.id), "name": task.name, "instructions": task.instructions},
        "schema": {"id": str(schema.id), "version": schema.version, "definition": schema.definition},
        "quality_result": None if result is None else {
            "id": str(result.id), "outcome": result.outcome, "recommended_outcome": result.recommended_outcome, "is_override": result.is_override,
            "decision_rationale": result.decision_rationale, "decided_at": result.decided_at, "policy_version_id": str(result.policy_version_id) if result.policy_version_id else None,
            "policy": result.policy_snapshot, "checks": result.checks, "inputs_sha256": result.inputs_sha256,
            "metrics": {k: v for k, v in result.metrics.items() if k != "_inputs"}},
        "counts": {"episodes": len(eps), "items": len(items)},
        "lerobot_mapping": LEROBOT_MAPPING if job.options.get("lerobot") else None,
        "media": "embedded under media/" if job.options.get("include_media") else "referenced by object key + sha256 (not embedded)",
        "files": {name: {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)} for name, data in sorted(files.items())},
    }
    files["manifest.json"] = json.dumps(manifest, indent=2, sort_keys=True, default=str).encode()
    with tarfile.open(out_path, "w:gz") as tar:
        for name in ["manifest.json"] + sorted(n for n in files if n != "manifest.json"):
            ti = tarfile.TarInfo(name)
            ti.size = len(files[name])
            ti.mtime = int(datetime.now(timezone.utc).timestamp())
            tar.addfile(ti, io.BytesIO(files[name]))
    return {"episodes": len(eps), "items": len(items), "files": sorted(files), "provisional": provisional}


def run(job_id: str) -> dict:
    with session_scope() as db:
        job = db.execute(select(ExportJob).where(ExportJob.id == uuid.UUID(job_id)).with_for_update()).scalar_one()
        if job.status == "done":
            return {"status": "noop"}
        job.status = "running"
    work = media.job_dir("export-")
    try:
        with session_scope() as db:
            job = db.get(ExportJob, uuid.UUID(job_id))
            batch = db.execute(select(Batch).where(Batch.id == job.batch_id).with_for_update()).scalar_one()
            out = os.path.join(work, "export.tar.gz")
            summary = build_archive(db, job, out)
            data_sha = hashlib.sha256(open(out, "rb").read()).hexdigest()
            fname = f"{batch.name.replace(' ', '_')[:60]}-{str(job.id)[:8]}.tar.gz"
            key = f"projects/{batch.project_id}/exports/{job.id}/{fname}"
            storage.put_file(key, out, "application/gzip")
            db.add(ExportArtifact(export_job_id=job.id, object_key=key, filename=fname, size_bytes=os.path.getsize(out), sha256=data_sha))
            job.status, job.summary, job.finished_at = "done", summary, datetime.now(timezone.utc)
            system = Actor.system()
            if batch.status == "accepted" and not summary["provisional"]:
                for ep in db.scalars(select(Episode).where(Episode.batch_id == batch.id, Episode.state == "accepted").with_for_update()):
                    transition_episode(db, ep, "exported", system, "included in export", {"export_job_id": job_id})
                transition_batch(db, batch, "exported", system, "batch exported", {"export_job_id": job_id})
            audit(db, system, "export.completed", "export_job", job.id, project_id=batch.project_id, batch_id=batch.id,
                  data={**summary, "sha256": data_sha})
            emit(db, "export.completed", {"export_job_id": job_id, "batch_id": str(batch.id)})
            obs.EXPORT_JOBS.labels(job.format, "ok").inc()
            return {"status": "done", **summary}
    finally:
        media.cleanup(work)


def mark_failed(job_id: str, error: str) -> None:
    with session_scope() as db:
        job = db.get(ExportJob, uuid.UUID(job_id))
        if job and job.status != "done":
            job.status, job.error, job.finished_at = "failed", error, datetime.now(timezone.utc)
            obs.EXPORT_JOBS.labels(job.format, "error").inc()
            audit(db, Actor.system(), "export.failed", "export_job", job.id, project_id=job.project_id, batch_id=job.batch_id, data={"error": error})


__all__ = ["request_export", "run", "mark_failed", "invalid"]
