"""Annotation drafts, autosave, immutable submission."""
import copy
import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import anno
from .audit import Actor, audit, emit
from .errors import conflict, forbidden, invalid
from .models import (Annotation, AnnotationAssignment, AnnotationItem, AnnotationRevision, AnnotationSchema, Batch,
                     Episode, MediaStream)
from .statemachine import transition_episode


def schema_for(db: Session, ep: Episode) -> AnnotationSchema:
    batch = db.get(Batch, ep.batch_id)
    return db.get(AnnotationSchema, batch.schema_id)


def stream_names(db: Session, ep: Episode) -> list[str]:
    return list(db.scalars(select(MediaStream.camera).where(MediaStream.episode_id == ep.id).order_by(MediaStream.position)))


def ensure_annotation(db: Session, ep: Episode) -> Annotation:
    a = db.scalar(select(Annotation).where(Annotation.episode_id == ep.id))
    if a is None:
        a = Annotation(id=uuid.uuid4(), episode_id=ep.id, schema_id=schema_for(db, ep).id)
        db.add(a)
        db.flush()
    return a


def next_revision_no(db: Session, annotation_id) -> int:
    return (db.scalar(select(func.max(AnnotationRevision.revision_no)).where(AnnotationRevision.annotation_id == annotation_id)) or 0) + 1


def active_assignment(db: Session, ep: Episode) -> AnnotationAssignment | None:
    return db.scalar(select(AnnotationAssignment).where(AnnotationAssignment.episode_id == ep.id,
                                                        AnnotationAssignment.status == "active"))


def require_assignee(db: Session, ep: Episode, user_id) -> AnnotationAssignment:
    asg = active_assignment(db, ep)
    if asg is None or asg.annotator_id != user_id:
        raise forbidden("this episode is not assigned to you")
    return asg


def start_work(db: Session, ep: Episode, user_id) -> AnnotationRevision:
    """assigned|rework -> annotating; creates the editable draft (cloned from the last submission on rework,
    or from a pre-annotation/import draft if one exists)."""
    require_assignee(db, ep, user_id)
    a = ensure_annotation(db, ep)
    actor = Actor("user", user_id)
    if ep.state in ("assigned", "rework"):
        transition_episode(db, ep, "annotating", actor, "annotator started work")
    elif ep.state != "annotating":
        raise conflict(f"episode is in state '{ep.state}' and cannot be annotated")
    draft = db.get(AnnotationRevision, a.draft_revision_id) if a.draft_revision_id else None
    if draft is None:
        parent = db.get(AnnotationRevision, a.latest_submitted_revision_id) if a.latest_submitted_revision_id else None
        if parent is None:  # an imported / pre-annotated proposal may exist as an unsubmitted seed
            parent = db.scalar(select(AnnotationRevision).where(
                AnnotationRevision.annotation_id == a.id, AnnotationRevision.origin.in_(("import", "preannotation")))
                .order_by(AnnotationRevision.revision_no.desc()))
        draft = AnnotationRevision(
            id=uuid.uuid4(), annotation_id=a.id, episode_id=ep.id, revision_no=next_revision_no(db, a.id), status="draft",
            origin="annotator", author_id=user_id, parent_revision_id=parent.id if parent else None,
            payload=copy.deepcopy(parent.payload) if parent else anno.empty_payload(),
            provenance={"seeded_from": {"revision_id": str(parent.id), "origin": parent.origin, **(parent.provenance or {})}} if parent else {})
        db.add(draft)
        db.flush()
        a.draft_revision_id = draft.id
        audit(db, actor, "annotation.draft_created", "annotation_revision", draft.id, episode=ep,
              data={"revision_no": draft.revision_no, "parent_revision_id": str(parent.id) if parent else None})
    return draft


def save_draft(db: Session, ep: Episode, user_id, payload: dict, base_seq: int) -> tuple[AnnotationRevision, list[dict]]:
    require_assignee(db, ep, user_id)
    if ep.state != "annotating":
        raise conflict(f"episode is in state '{ep.state}'; drafts can only be saved while annotating")
    a = ensure_annotation(db, ep)
    draft = db.execute(select(AnnotationRevision).where(AnnotationRevision.id == a.draft_revision_id).with_for_update()).scalar_one_or_none()
    if draft is None or draft.status != "draft":
        raise conflict("there is no editable draft for this episode")
    if base_seq != draft.autosave_seq:
        raise conflict("the draft was changed elsewhere (another tab?). Reload to continue.", "stale_draft",
                       {"server_seq": draft.autosave_seq})
    payload = {"format": anno.ANNOTATION_FORMAT, "episode_labels": payload.get("episode_labels") or {}, "items": payload.get("items") or []}
    issues = anno.validate_payload(schema_for(db, ep).definition, payload, ep.duration_s, stream_names(db, ep), final=False)
    draft.payload = payload
    draft.autosave_seq += 1
    draft.validation = {"issues": issues}
    return draft, issues


def project_items(db: Session, rev: AnnotationRevision) -> None:
    for it in rev.payload.get("items", []):
        db.add(AnnotationItem(revision_id=rev.id, episode_id=rev.episode_id, item_key=str(it.get("id")), type=it.get("type", ""),
                              track=it.get("track", ""), label=it.get("label"), start_s=it.get("start", it.get("t")),
                              end_s=it.get("end", it.get("t")), stream=it.get("stream"), confidence=it.get("confidence"),
                              data={k: v for k, v in it.items() if k in ("text", "geometry", "attrs")}))


def finalize_revision(db: Session, rev: AnnotationRevision) -> None:
    rev.status = "submitted"
    rev.payload_sha256 = anno.canonical_sha256(rev.payload)
    rev.submitted_at = datetime.now(timezone.utc)
    db.flush()
    project_items(db, rev)


def submit(db: Session, ep: Episode, user_id) -> AnnotationRevision:
    require_assignee(db, ep, user_id)
    if ep.state != "annotating":
        raise conflict(f"episode is in state '{ep.state}' and cannot be submitted")
    a = ensure_annotation(db, ep)
    draft = db.execute(select(AnnotationRevision).where(AnnotationRevision.id == a.draft_revision_id).with_for_update()).scalar_one_or_none()
    if draft is None or draft.status != "draft":
        raise conflict("there is no draft to submit")
    issues = anno.validate_payload(schema_for(db, ep).definition, draft.payload, ep.duration_s, stream_names(db, ep), final=True)
    errors = [i for i in issues if i["severity"] == "error"]
    if errors:
        raise invalid("the annotation has validation errors and cannot be submitted", {"issues": issues}, "validation_failed")
    draft.validation = {"issues": issues}
    finalize_revision(db, draft)
    a.latest_submitted_revision_id = draft.id
    a.draft_revision_id = None
    actor = Actor("user", user_id)
    audit(db, actor, "annotation.submitted", "annotation_revision", draft.id, episode=ep,
          data={"revision_no": draft.revision_no, "payload_sha256": draft.payload_sha256, "item_count": len(draft.payload["items"])})
    transition_episode(db, ep, "submitted", actor, "annotation submitted", {"revision_id": str(draft.id)})
    emit(db, "annotation.submitted", {"episode_id": str(ep.id), "revision_id": str(draft.id)}, ep.correlation_id)
    return draft


def create_system_revision(db: Session, ep: Episode, payload: dict, origin: str, author_id, parent_id, provenance: dict | None = None,
                           submitted: bool = True) -> AnnotationRevision:
    """Used by adjudication (origin=adjudicator, submitted) and importers / pre-annotation (unsubmitted seeds)."""
    a = ensure_annotation(db, ep)
    rev = AnnotationRevision(id=uuid.uuid4(), annotation_id=a.id, episode_id=ep.id, revision_no=next_revision_no(db, a.id),
                             status="draft", origin=origin, author_id=author_id, parent_revision_id=parent_id,
                             payload=payload, provenance=provenance or {})
    db.add(rev)
    db.flush()
    if submitted:
        finalize_revision(db, rev)
    else:
        rev.payload_sha256 = anno.canonical_sha256(payload)
    return rev
