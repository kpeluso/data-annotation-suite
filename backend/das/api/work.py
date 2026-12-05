"""Annotator, reviewer and adjudicator workspaces."""
import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import svc_annotation, svc_review
from ..db import get_db
from ..errors import conflict, forbidden, not_found
from ..models import (Adjudication, AdjudicationFinding, Annotation, AnnotationRevision, Episode, ReviewerProvenance,
                      ReviewFinding, ReviewSubmission, User)
from ..reviewers import Finding
from .auth import user_json
from .deps import Principal, current_principal, get_episode

router = APIRouter(prefix="/api", tags=["work"])


def rev_json(r: AnnotationRevision | None, payload: bool = True) -> dict | None:
    if r is None:
        return None
    out = {"id": str(r.id), "revision_no": r.revision_no, "status": r.status, "origin": r.origin, "author_id": str(r.author_id) if r.author_id else None,
           "parent_revision_id": str(r.parent_revision_id) if r.parent_revision_id else None, "payload_sha256": r.payload_sha256,
           "autosave_seq": r.autosave_seq, "validation": r.validation, "provenance": r.provenance, "created_at": r.created_at,
           "updated_at": r.updated_at, "submitted_at": r.submitted_at}
    if payload:
        out["payload"] = r.payload
    return out


def review_json(db: Session, s: ReviewSubmission, with_identity: bool = True) -> dict:
    p = db.get(ReviewerProvenance, s.provenance_id)
    u = db.get(User, p.user_id) if (p.user_id and with_identity) else None
    return {"id": str(s.id), "revision_id": str(s.revision_id), "reviewer_type": s.reviewer_type, "phase": s.phase, "verdict": s.verdict,
            "confidence": s.confidence, "summary": s.summary, "created_at": s.created_at,
            "independent_payload": s.independent_payload if s.phase == "blind" else None,
            "provenance": {"reviewer": user_json(u) if u else None, "provider": p.provider, "model": p.model, "model_version": p.model_version,
                           "rubric_version": p.rubric_version, "executed_at": p.executed_at, "duration_ms": p.duration_ms, "inputs": p.inputs},
            "findings": [{"id": str(f.id), "kind": f.kind, "severity": f.severity, "category": f.category, "target_type": f.target_type,
                          "target_ref": f.target_ref, "start_s": f.start_s, "end_s": f.end_s, "stream": f.stream, "rationale": f.rationale,
                          "confidence": f.confidence, "correction": f.correction, "evidence": f.evidence}
                         for f in db.scalars(select(ReviewFinding).where(ReviewFinding.submission_id == s.id))]}


def reviews_for(db: Session, revision_id, *, human: bool = True, machine: bool = True, final_only: bool = False, identity: bool = True) -> list[dict]:
    q = select(ReviewSubmission).where(ReviewSubmission.revision_id == revision_id).order_by(ReviewSubmission.created_at)
    out = []
    for s in db.scalars(q):
        assigned = s.reviewer_type in svc_review.ASSIGNED_REVIEWER_TYPES   # a person or an AI agent holding the reviewer assignment
        if (assigned and not human) or (not assigned and not machine) or (final_only and s.phase != "final"):
            continue
        out.append(review_json(db, s, identity))
    return out


# ----------------------------------------------------------------------------- annotator
@router.post("/episodes/{episode_id}/annotation/start")
def start(episode_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    ep, _ = get_episode(db, p, episode_id, "annotate", lock=True)
    draft = svc_annotation.start_work(db, ep, p.id)
    return {"state": ep.state, "draft": rev_json(draft)}


@router.get("/episodes/{episode_id}/annotation")
def get_annotation(episode_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """What is returned depends on the caller's role. A reviewer who has not yet submitted their independent
    pass gets no annotation content at all (blind review is enforced here, not in the UI)."""
    ep, caps = get_episode(db, p, episode_id)
    schema = svc_annotation.schema_for(db, ep)
    out = {"episode_state": ep.state, "schema": schema.definition, "schema_version": schema.version}
    a = db.scalar(select(Annotation).where(Annotation.episode_id == ep.id))
    if caps == {"customer"}:
        out["approved"] = rev_json(db.get(AnnotationRevision, ep.approved_revision_id)) if ep.approved_revision_id else None
        return out
    if "review" in caps and not caps & {"admin", "adjudicate", "annotate"} and svc_review.is_blinded(db, ep, p.id):
        return {**out, "blinded": True}
    if "review" in caps and svc_review.is_blinded(db, ep, p.id):
        # the same person also holds another role here; blind review still applies to their review assignment
        return {**out, "blinded": True}
    latest = db.get(AnnotationRevision, a.latest_submitted_revision_id) if a and a.latest_submitted_revision_id else None
    out["latest_submitted"] = rev_json(latest)
    out["approved"] = rev_json(db.get(AnnotationRevision, ep.approved_revision_id)) if ep.approved_revision_id else None
    if "annotate" in caps:
        out["draft"] = rev_json(db.get(AnnotationRevision, a.draft_revision_id)) if a and a.draft_revision_id else None
        # feedback for rework: the reviewer's final findings on the last submission (not machine internals)
        if latest is not None and ep.state in ("rework", "annotating") and ep.rework_count:
            out["feedback"] = {"reviews": reviews_for(db, latest.id, machine=False, final_only=True, identity=False),
                               "adjudications": [{"decision": x.decision, "rationale": x.rationale, "resolved_at": x.resolved_at}
                                                 for x in db.scalars(select(Adjudication).where(Adjudication.episode_id == ep.id, Adjudication.status == "resolved")
                                                                     .order_by(Adjudication.created_at))]}
    if caps & {"admin", "adjudicate"} and latest is not None:
        out["reviews"] = reviews_for(db, latest.id)
    return out


class DraftBody(BaseModel):
    payload: dict
    base_seq: int


@router.put("/episodes/{episode_id}/annotation/draft")
def save_draft(episode_id: uuid.UUID, body: DraftBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    ep, _ = get_episode(db, p, episode_id, "annotate")
    draft, issues = svc_annotation.save_draft(db, ep, p.id, body.payload, body.base_seq)
    return {"autosave_seq": draft.autosave_seq, "saved_at": draft.updated_at, "issues": issues}


@router.post("/episodes/{episode_id}/annotation/submit")
def submit(episode_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    ep, _ = get_episode(db, p, episode_id, "annotate", lock=True)
    rev = svc_annotation.submit(db, ep, p.id)
    return {"state": ep.state, "revision": rev_json(rev, payload=False)}


@router.get("/episodes/{episode_id}/revisions")
def revisions(episode_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """Full revision history (every submission is preserved)."""
    ep, caps = get_episode(db, p, episode_id, "admin", "adjudicate", "annotate")
    if "review" in caps and svc_review.is_blinded(db, ep, p.id):
        raise forbidden("blind review in progress")
    return [rev_json(r) for r in db.scalars(select(AnnotationRevision).where(AnnotationRevision.episode_id == ep.id).order_by(AnnotationRevision.revision_no))]


# ----------------------------------------------------------------------------- reviewer
@router.get("/episodes/{episode_id}/review")
def review_workspace(episode_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    ep, _ = get_episode(db, p, episode_id, "review")
    asg = svc_review.my_review_assignment(db, ep, p.id)
    schema = svc_annotation.schema_for(db, ep)
    _, policy = svc_review.policy_for(db, ep)
    out = {"episode_state": ep.state, "schema": schema.definition, "task_instruction": ep.task_instruction,
           "compare_tracks": policy["routing"].get("compare_tracks", []), "phase": "closed", "annotation": None, "machine_reviews": [], "blind": None}
    if asg is None or ep.state != "independent_review":
        if asg is not None and asg.status == "pending":
            out["phase"] = "waiting_for_submission"
        return out
    if asg.status == "active":
        out["phase"] = "blind"  # nothing about the annotation or other reviews is disclosed
        return out
    rev = db.get(AnnotationRevision, asg.revision_id)
    blind = db.scalar(select(ReviewSubmission).where(ReviewSubmission.assignment_id == asg.id, ReviewSubmission.phase == "blind"))
    out.update(phase="final", annotation=rev_json(rev), machine_reviews=reviews_for(db, rev.id, human=False),
               blind=blind.independent_payload if blind else None)
    if blind:
        out["comparison"] = svc_review.compare_payloads(schema.definition, rev.payload, blind.independent_payload,
                                                        policy["routing"].get("compare_tracks", []),
                                                        float(policy["routing"].get("segment_iou_threshold", 0.5)))
    return out


class BlindBody(BaseModel):
    payload: dict


@router.post("/episodes/{episode_id}/review/blind")
def review_blind(episode_id: uuid.UUID, body: BlindBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    ep, _ = get_episode(db, p, episode_id, "review", lock=True)
    sub = svc_review.submit_blind(db, ep, p.id, body.payload)
    return {"submission_id": str(sub.id), "phase": "final"}


class FinalBody(BaseModel):
    verdict: str = Field(pattern="^(approve|reject|uncertain)$")
    summary: str = ""
    confidence: float | None = Field(default=None, ge=0, le=1)
    findings: list[Finding] = []


@router.post("/episodes/{episode_id}/review/final", status_code=202)
def review_final(episode_id: uuid.UUID, body: FinalBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    ep, _ = get_episode(db, p, episode_id, "review", lock=True)
    sub = svc_review.submit_final(db, ep, p.id, body.verdict, body.summary, body.findings, body.confidence)
    return {"submission_id": str(sub.id), "message": "review recorded; the episode is being routed"}


@router.get("/episodes/{episode_id}/reviews")
def all_reviews(episode_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    ep, _ = get_episode(db, p, episode_id, "admin", "adjudicate")
    return [review_json(db, s) for s in db.scalars(select(ReviewSubmission).where(ReviewSubmission.episode_id == ep.id).order_by(ReviewSubmission.created_at))]


# ----------------------------------------------------------------------------- adjudicator
def adjudication_json(db: Session, ep: Episode, adj: Adjudication, full: bool = True) -> dict:
    out = {"id": str(adj.id), "status": adj.status, "reasons": adj.reasons, "disagreement": adj.disagreement, "decision": adj.decision,
           "rationale": adj.rationale, "created_at": adj.created_at, "resolved_at": adj.resolved_at,
           "result_revision_id": str(adj.result_revision_id) if adj.result_revision_id else None,
           "adjudicator": user_json(db.get(User, adj.adjudicator_id)) if adj.adjudicator_id else None,
           "findings": [{"target_type": f.target_type, "target_ref": f.target_ref, "resolution": f.resolution, "severity": f.severity,
                         "category": f.category, "note": f.note} for f in db.scalars(select(AdjudicationFinding).where(AdjudicationFinding.adjudication_id == adj.id))]}
    if full:
        rev = db.get(AnnotationRevision, adj.revision_id)
        out["annotator_revision"] = rev_json(rev)
        out["reviewer_proposal"] = svc_review.reviewer_proposal(db, ep, adj)
        out["reviews"] = reviews_for(db, rev.id)
    return out


@router.get("/episodes/{episode_id}/adjudication")
def adjudication_workspace(episode_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    ep, _ = get_episode(db, p, episode_id, "adjudicate", "admin")
    adjs = list(db.scalars(select(Adjudication).where(Adjudication.episode_id == ep.id).order_by(Adjudication.created_at.desc())))
    open_adj = next((a for a in adjs if a.status == "open"), None)
    schema = svc_annotation.schema_for(db, ep)
    return {"episode_state": ep.state, "schema": schema.definition, "task_instruction": ep.task_instruction,
            "open": adjudication_json(db, ep, open_adj) if open_adj else None,
            "history": [adjudication_json(db, ep, a, full=False) for a in adjs if a.status == "resolved"]}


class ResolveBody(BaseModel):
    decision: str
    rationale: str
    corrected_payload: dict | None = None
    findings: list[dict] = []


@router.post("/episodes/{episode_id}/adjudication/resolve")
def resolve(episode_id: uuid.UUID, body: ResolveBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    ep, _ = get_episode(db, p, episode_id, "adjudicate", lock=True)
    adj = db.scalar(select(Adjudication).where(Adjudication.episode_id == ep.id, Adjudication.status == "open").with_for_update())
    if adj is None:
        raise not_found("open adjudication")
    adj = svc_review.resolve_adjudication(db, ep, adj, p.id, body.decision, body.rationale, body.corrected_payload, body.findings)
    return {"state": ep.state, "adjudication": adjudication_json(db, ep, adj, full=False)}


__all__ = ["router", "conflict"]
