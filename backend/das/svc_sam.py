"""SAM 3.1 pre-annotation: suggested bounding boxes that seed the annotator's first draft.

A project opts in with  settings["sam"] = {"concepts": {"<box label>": "<what to look for>"}, "track": "<bbox track key>",
"cameras": ["front"] or "all" (optional, default: first camera), "preannotate": true}.
The result is an unsubmitted revision with origin "preannotation" and full provenance. It is a proposal: the annotator's
draft starts from it, can change or delete every box, and only what the annotator submits counts.
"""
import logging
import os
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import anno, media, storage, svc_annotation
from .audit import Actor, audit
from .config import get_settings
from .integrations import sam
from .models import AnnotationRevision, AnnotationSchema, Batch, Episode, MediaAsset, MediaStream, Project

log = logging.getLogger("das.sam")


def preannotate(db: Session, episode_id: uuid.UUID, force: bool = False) -> dict:
    ep = db.get(Episode, episode_id)
    if ep is None:
        return {"status": "not_found"}
    cfg = (db.get(Project, ep.project_id).settings or {}).get("sam") or {}
    concepts = {str(k): str(v) for k, v in (cfg.get("concepts") or {}).items() if k and v}
    if not concepts or not (cfg.get("preannotate", True) or force):
        return {"status": "not_enabled"}
    if not sam.configured():
        return {"status": "skipped", "reason": "META_API_KEY not configured"}
    if ep.state not in ("ready", "assigned"):
        return {"status": "skipped", "reason": f"episode is {ep.state}"}
    if db.scalar(select(AnnotationRevision.id).where(AnnotationRevision.episode_id == ep.id).limit(1)):
        return {"status": "skipped", "reason": "the episode already has annotation work"}
    schema = db.get(AnnotationSchema, db.get(Batch, ep.batch_id).schema_id).definition
    track = next((t for t in schema.get("tracks", []) if t.get("type") == "bbox" and t["key"] == cfg.get("track", t["key"])), None)
    if track is None:
        return {"status": "skipped", "reason": "the task schema has no box track"}
    allowed = track.get("labels") or []
    concepts = {k: v for k, v in concepts.items() if not allowed or k in allowed}
    streams = list(db.scalars(select(MediaStream).where(MediaStream.episode_id == ep.id).order_by(MediaStream.position)))
    if not streams:
        return {"status": "skipped", "reason": "no cameras"}
    wanted = [st.camera for st in streams] if cfg.get("cameras") == "all" else (cfg.get("cameras") or [streams[0].camera])
    streams = [st for st in streams if st.camera in wanted]
    if not concepts or not streams:
        return {"status": "skipped", "reason": "no matching labels or cameras"}
    work = media.job_dir("sam-")
    items, runs = [], []
    try:
        for st in streams:
            asset = db.get(MediaAsset, st.asset_id)
            src = os.path.join(work, f"{st.id}{os.path.splitext(asset.filename)[1]}")
            storage.download_file(asset.object_key, src)
            got, run = sam.suggest_items(src, st.camera, st.start_offset_s or 0, concepts, track["key"], work, str(ep.id))
            items += got
            runs.append(run)
            os.remove(src)
    except sam.SamUnavailable as e:
        audit(db, Actor.system(), "preannotation.skipped", "episode", ep.id, episode=ep, data={"provider": "meta", "reason": str(e)})
        return {"status": "skipped", "reason": str(e)}
    finally:
        media.cleanup(work)
    usd = round(sum(c["usd"] for r in runs for c in r["calls"]), 4)
    if not items:
        audit(db, Actor.system(), "preannotation.empty", "episode", ep.id, episode=ep, data={"provider": "meta", "runs": runs, "usd": usd})
        return {"status": "empty", "usd": usd}
    payload = {**anno.empty_payload(), "items": items}
    errors = [i for i in anno.validate_payload(schema, payload, ep.duration_s, [st.camera for st in streams], final=False) if i["severity"] == "error"]
    if errors:
        return {"status": "invalid", "reason": errors[0]["message"], "usd": usd}
    s = get_settings()
    rev = svc_annotation.create_system_revision(db, ep, payload, "preannotation", None, None, submitted=False,
                                                provenance={"provider": "meta", "model": s.sam_model, "concepts": concepts, "runs": runs, "usd": usd})
    audit(db, Actor.system(), "preannotation.created", "annotation_revision", rev.id, episode=ep,
          data={"provider": "meta", "model": s.sam_model, "items": len(items), "usd": usd})
    return {"status": "created", "items": len(items), "usd": usd, "revision_id": str(rev.id)}
