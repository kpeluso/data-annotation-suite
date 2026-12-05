"""Episodes, uploads, ingestion, assignment, work queues and the authenticated media gateway."""
import posixpath
import re
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import agents as agent_svc
from .. import storage, svc_media, svc_review
from ..audit import Actor, audit
from ..db import get_db
from ..errors import conflict, invalid, not_found
from ..models import (Adjudication, AgentRun, AnnotationAssignment, Batch, Episode, MediaArtifact, MediaAsset, MediaStream, Project,
                      ProjectMembership, ReviewAssignment, SensorStream, User, WorkflowTransition)
from ..statemachine import transition_episode
from .auth import user_json
from .deps import Principal, current_principal, get_batch, get_episode, is_god_in_org, org_role, project_roles

router = APIRouter(prefix="/api", tags=["episodes"])


def actor(p: Principal) -> Actor:
    return Actor("user", p.id)


class EpisodeBody(BaseModel):
    name: str = Field(min_length=1, max_length=300)
    task_instruction: str = ""
    meta: dict = {}


def episode_json(ep: Episode) -> dict:
    return {"id": str(ep.id), "batch_id": str(ep.batch_id), "project_id": str(ep.project_id), "name": ep.name, "state": ep.state,
            "task_instruction": ep.task_instruction, "duration_s": ep.duration_s, "meta": ep.meta, "ingest_errors": ep.ingest_errors,
            "rework_count": ep.rework_count, "approved_revision_id": str(ep.approved_revision_id) if ep.approved_revision_id else None,
            "correlation_id": ep.correlation_id, "created_at": ep.created_at, "updated_at": ep.updated_at}


@router.post("/batches/{batch_id}/episodes", status_code=201)
def create_episode(batch_id: uuid.UUID, body: EpisodeBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    b, _ = get_batch(db, p, batch_id, "admin")
    if b.status not in ("open", "rework"):
        raise conflict(f"batch is '{b.status}'; episodes can no longer be added")
    ep = Episode(id=uuid.uuid4(), project_id=b.project_id, batch_id=b.id, name=body.name.strip(), task_instruction=body.task_instruction,
                 meta=body.meta, correlation_id=uuid.uuid4().hex, created_by=p.id)
    db.add(ep)
    db.flush()
    audit(db, actor(p), "episode.created", "episode", ep.id, episode=ep, data={"name": ep.name})
    return episode_json(ep)


@router.get("/batches/{batch_id}/episodes")
def list_episodes(batch_id: uuid.UUID, state: str | None = None, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """Admins see every episode with its assignees. Other roles use /me/queue; customers see accepted results."""
    b, roles = get_batch(db, p, batch_id)
    q = select(Episode).where(Episode.batch_id == b.id).order_by(Episode.created_at, Episode.id)
    if state:
        q = q.where(Episode.state == state)
    if "admin" not in roles:
        if "customer" in roles and b.shared_with_customers:
            q = q.where(Episode.state.in_(("accepted", "exported")))
        else:
            return []
    eps = list(db.scalars(q))
    ids = [e.id for e in eps] or [uuid.uuid4()]
    out = [episode_json(e) for e in eps]
    if "admin" in roles:
        ann = {a.episode_id: a.annotator_id for a in db.scalars(select(AnnotationAssignment).where(
            AnnotationAssignment.episode_id.in_(ids), AnnotationAssignment.status == "active"))}
        rev = {a.episode_id: a.reviewer_id for a in db.scalars(select(ReviewAssignment).where(
            ReviewAssignment.episode_id.in_(ids), ReviewAssignment.status != "cancelled").order_by(ReviewAssignment.created_at))}
        adj = {e.id: e.adjudicator_id for e in eps if e.adjudicator_id}
        users = {u.id: user_json(u) for u in db.scalars(select(User).where(User.id.in_(set(ann.values()) | set(rev.values()) | set(adj.values()) or {uuid.uuid4()})))}
        # the most recent agent run per episode, so the list shows what the pipeline is doing (and why it stopped)
        runs: dict = {}
        for r in db.scalars(select(AgentRun).where(AgentRun.episode_id.in_(ids)).order_by(AgentRun.created_at.desc())):
            runs.setdefault(r.episode_id, r)
        for e, o in zip(eps, out):
            o["annotator"] = users.get(ann.get(e.id))
            o["reviewer"] = users.get(rev.get(e.id))
            o["adjudicator"] = users.get(adj.get(e.id))
            r = runs.get(e.id)
            o["agent_run"] = {"id": str(r.id), "role": r.role, "status": r.status, "error_code": r.error_code, "error": r.error,
                              "summary": r.summary, "at": r.finished_at or r.started_at or r.created_at} if r else None
    return out


@router.get("/episodes/{episode_id}")
def get_episode_detail(episode_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    ep, caps = get_episode(db, p, episode_id)
    out = episode_json(ep)
    out["capabilities"] = sorted(caps)
    out["streams"] = [stream_json(s) for s in db.scalars(select(MediaStream).where(MediaStream.episode_id == ep.id).order_by(MediaStream.position))]
    out["sensor_streams"] = [{"id": str(s.id), "name": s.name, "kind": s.kind, "shape": s.shape, "rate_hz": s.rate_hz, "sample_count": s.sample_count}
                             for s in db.scalars(select(SensorStream).where(SensorStream.episode_id == ep.id).order_by(SensorStream.name))]
    b = db.get(Batch, ep.batch_id)
    out["batch"] = {"id": str(b.id), "name": b.name, "status": b.status}
    if "customer" in caps and len(caps) == 1:
        out.pop("ingest_errors")
        out.pop("correlation_id")
        return out
    if caps & {"admin", "adjudicate"}:
        out["assets"] = [{"id": str(a.id), "kind": a.kind, "filename": a.filename, "size_bytes": a.size_bytes, "status": a.status, "sha256": a.sha256}
                         for a in db.scalars(select(MediaAsset).where(MediaAsset.episode_id == ep.id).order_by(MediaAsset.created_at))]
        users = {}
        def uj(uid):
            if uid and uid not in users:
                u = db.get(User, uid)
                users[uid] = user_json(u) if u else None
            return users.get(uid)
        ann = db.scalar(select(AnnotationAssignment).where(AnnotationAssignment.episode_id == ep.id, AnnotationAssignment.status == "active"))
        rev = db.scalar(select(ReviewAssignment).where(ReviewAssignment.episode_id == ep.id, ReviewAssignment.status != "cancelled")
                        .order_by(ReviewAssignment.created_at.desc()))
        out["annotator"] = uj(ann.annotator_id) if ann else None
        out["reviewer"] = uj(rev.reviewer_id) if rev else None
        out["adjudicator"] = uj(ep.adjudicator_id)
        out["review_status"] = rev.status if rev else None
        out["transitions"] = [{"from": t.from_state, "to": t.to_state, "at": t.created_at, "actor_type": t.actor_type, "actor": uj(t.actor_id),
                               "reason": t.reason, "context": t.context}
                              for t in db.scalars(select(WorkflowTransition).where(WorkflowTransition.entity_type == "episode",
                                                                                   WorkflowTransition.entity_id == ep.id).order_by(WorkflowTransition.created_at))]
    return out


def stream_json(s: MediaStream) -> dict:
    base = f"/api/episodes/{s.episode_id}/streams/{s.id}"
    done = s.transcode_status == "done"
    return {"id": str(s.id), "camera": s.camera, "position": s.position, "start_offset_s": s.start_offset_s, "duration_s": s.duration_s,
            "fps": s.fps, "width": s.width, "height": s.height, "codec": s.codec, "frame_count": s.frame_count,
            "transcode_status": s.transcode_status, "transcode_error": s.transcode_error,
            "hls_url": f"{base}/hls/master.m3u8" if done else None, "poster_url": f"{base}/hls/poster.jpg" if done else None}


# ----------------------------------------------------------------------------- uploads & ingestion
class UploadBody(BaseModel):
    filename: str = Field(min_length=1, max_length=400)
    kind: str = Field(pattern="^(video|telemetry|metadata|other)$")
    content_type: str = "application/octet-stream"
    size_bytes: int
    camera: str | None = Field(default=None, max_length=120, pattern=r"^[A-Za-z0-9._-]+$")
    start_offset_s: float = 0.0


@router.post("/episodes/{episode_id}/uploads", status_code=201)
def begin_upload(episode_id: uuid.UUID, body: UploadBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    ep, _ = get_episode(db, p, episode_id, "admin", lock=True)
    return svc_media.begin_upload(db, ep, p.id, body.filename, body.kind, body.content_type, body.size_bytes, body.camera, body.start_offset_s)


def _asset(db, p, asset_id) -> tuple[MediaAsset, Episode]:
    asset = db.get(MediaAsset, asset_id)
    if asset is None:
        raise not_found("upload")
    ep, _ = get_episode(db, p, asset.episode_id, "admin")
    return asset, ep


@router.get("/uploads/{asset_id}/part-url")
def upload_part_url(asset_id: uuid.UUID, part_number: int, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    asset, _ = _asset(db, p, asset_id)
    if not 1 <= part_number <= 10000:
        raise invalid("part_number must be between 1 and 10000")
    return svc_media.part_url(db, asset, part_number)


@router.post("/uploads/{asset_id}/complete")
def complete_upload(asset_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    asset, ep = _asset(db, p, asset_id)
    a = svc_media.complete_upload(db, ep, asset, p.id)
    return {"asset_id": str(a.id), "status": a.status, "size_bytes": a.size_bytes}


@router.post("/uploads/{asset_id}/discard")
def discard_upload(asset_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    asset, _ = _asset(db, p, asset_id)
    ep, _ = get_episode(db, p, asset.episode_id, "admin", lock=True)
    svc_media.discard_asset(db, ep, asset, p.id)
    return {"asset_id": str(asset.id), "status": asset.status}


@router.post("/episodes/{episode_id}/ingest", status_code=202)
def finalize_ingest(episode_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    ep, _ = get_episode(db, p, episode_id, "admin", lock=True)
    svc_media.finalize_ingest(db, ep, actor(p))
    return {"state": ep.state, "message": "ingestion started; the episode becomes 'ready' when media processing finishes"}


# ----------------------------------------------------------------------------- assignment
class AssignBody(BaseModel):
    annotator_id: uuid.UUID | None = None
    reviewer_id: uuid.UUID | None = None
    adjudicator_id: uuid.UUID | None = None   # optional; when it is an AI agent, the agent decides disputes on this episode


def _has_role(db: Session, user_id, project_id, role: str) -> bool:
    pr = db.get(Project, project_id)
    u = db.get(User, user_id)
    if u is not None and u.is_agent:   # an agent can be picked only while it is switched on and the project allows its provider
        a = agent_svc.agent_for_user(db, user_id, project_id)
        if a is None or a.role != role:
            return False
        if not a.enabled:
            raise invalid(f"the agent “{a.name}” is switched off; enable it on the Agents tab first", code="agent_disabled")
        if a.provider != "mock" and not agent_svc.external_ai_allowed(pr):
            raise invalid("this project does not allow its media to be sent to outside AI providers (Project settings → External AI)",
                          code="external_ai_not_allowed")
        return True
    if pr is not None and is_god_in_org(db, user_id, pr.org_id):
        return True  # a god can be given any work; who-may-review-whom is still enforced below
    return db.scalar(select(ProjectMembership.id).where(ProjectMembership.project_id == project_id, ProjectMembership.user_id == user_id,
                                                        ProjectMembership.role == role)) is not None


def assign_episode(db: Session, ep: Episode, body: AssignBody, act: Actor) -> None:
    if body.annotator_id:
        if not _has_role(db, body.annotator_id, ep.project_id, "annotator"):
            raise invalid("that user does not have the annotator role in this project")
        if ep.state not in ("ready", "assigned", "annotating", "rework"):
            raise conflict(f"an annotator cannot be (re)assigned while the episode is '{ep.state}'")
        reviewers = set(db.scalars(select(ReviewAssignment.reviewer_id).where(ReviewAssignment.episode_id == ep.id, ReviewAssignment.status != "cancelled")))
        if (body.annotator_id in reviewers or body.annotator_id == body.reviewer_id) and not svc_review.is_god(db, body.annotator_id):
            raise invalid("annotator and reviewer must be different people", code="reviewer_not_independent")
        cur = db.scalar(select(AnnotationAssignment).where(AnnotationAssignment.episode_id == ep.id, AnnotationAssignment.status == "active"))
        if cur is None or cur.annotator_id != body.annotator_id:
            if cur is not None:
                cur.status = "cancelled"
            db.add(AnnotationAssignment(episode_id=ep.id, annotator_id=body.annotator_id, assigned_by=act.id))
            audit(db, act, "annotation.assigned", "episode", ep.id, episode=ep,
                  data={"annotator_id": str(body.annotator_id), "replaced": str(cur.annotator_id) if cur else None})
            db.flush()
        if ep.state == "ready":
            transition_episode(db, ep, "assigned", act, "annotator assigned", {"annotator_id": str(body.annotator_id)})
    if body.reviewer_id:
        if not _has_role(db, body.reviewer_id, ep.project_id, "reviewer"):
            raise invalid("that user does not have the reviewer role in this project")
        if ep.state in ("episode_approved", "batch_qa", "accepted", "rejected", "exported", "indeterminate", "adjudication"):
            raise conflict(f"a reviewer cannot be assigned while the episode is '{ep.state}'")
        cur = db.scalar(select(ReviewAssignment).where(ReviewAssignment.episode_id == ep.id, ReviewAssignment.status.in_(("pending", "active", "blind_submitted"))))
        if cur is None or cur.reviewer_id != body.reviewer_id:
            svc_review.assign_reviewer(db, ep, body.reviewer_id, act)
    if body.adjudicator_id and body.adjudicator_id != ep.adjudicator_id:
        if not _has_role(db, body.adjudicator_id, ep.project_id, "adjudicator"):
            raise invalid("that user does not have the adjudicator role in this project")
        if ep.state in ("episode_approved", "batch_qa", "accepted", "rejected", "exported", "indeterminate"):
            raise conflict(f"an adjudicator cannot be assigned while the episode is '{ep.state}'")
        db.flush()
        involved = set(db.scalars(select(AnnotationAssignment.annotator_id).where(AnnotationAssignment.episode_id == ep.id, AnnotationAssignment.status == "active"))) \
            | set(db.scalars(select(ReviewAssignment.reviewer_id).where(ReviewAssignment.episode_id == ep.id, ReviewAssignment.status != "cancelled")))
        if body.adjudicator_id in involved and not svc_review.is_god(db, body.adjudicator_id):
            raise invalid("the adjudicator must be someone other than the annotator and the reviewer", code="adjudicator_not_independent")
        audit(db, act, "adjudication.assigned", "episode", ep.id, episode=ep,
              data={"adjudicator_id": str(body.adjudicator_id), "replaced": str(ep.adjudicator_id) if ep.adjudicator_id else None})
        ep.adjudicator_id = body.adjudicator_id
    # if the person now responsible for the episode's current step is an AI agent, start it
    agent_svc.kick(db, ep, "assigned")


@router.post("/episodes/{episode_id}/assign")
def assign(episode_id: uuid.UUID, body: AssignBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    ep, _ = get_episode(db, p, episode_id, "admin", lock=True)
    assign_episode(db, ep, body, actor(p))
    return {"state": ep.state}


class BulkAssignBody(BaseModel):
    annotator_ids: list[uuid.UUID] = []
    reviewer_ids: list[uuid.UUID] = []
    adjudicator_ids: list[uuid.UUID] = []
    only_unassigned: bool = True


@router.post("/batches/{batch_id}/assign")
def bulk_assign(batch_id: uuid.UUID, body: BulkAssignBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """Round-robin assignment. A reviewer is never paired with an episode they annotate."""
    b, _ = get_batch(db, p, batch_id, "admin")
    eps = list(db.scalars(select(Episode).where(Episode.batch_id == b.id, Episode.state.in_(("ready", "assigned"))).order_by(Episode.created_at, Episode.id).with_for_update()))
    done, skipped = 0, []
    for i, ep in enumerate(eps):
        has_ann = db.scalar(select(AnnotationAssignment.annotator_id).where(AnnotationAssignment.episode_id == ep.id, AnnotationAssignment.status == "active"))
        has_rev_user = db.scalar(select(ReviewAssignment.reviewer_id).where(ReviewAssignment.episode_id == ep.id, ReviewAssignment.status != "cancelled")
                                 .order_by(ReviewAssignment.created_at.desc()))
        has_rev = has_rev_user is not None
        ann = None if (has_ann and body.only_unassigned) or not body.annotator_ids else body.annotator_ids[i % len(body.annotator_ids)]
        eff_ann = ann or has_ann
        rev = None
        if body.reviewer_ids and not (has_rev and body.only_unassigned):
            cands = [r for r in body.reviewer_ids[i % len(body.reviewer_ids):] + body.reviewer_ids[:i % len(body.reviewer_ids)] if r != eff_ann]
            rev = cands[0] if cands else None
            if rev is None:
                skipped.append({"episode_id": str(ep.id), "reason": "no independent reviewer available"})
        adj = None
        if body.adjudicator_ids and not (ep.adjudicator_id and body.only_unassigned):
            taken = {eff_ann, rev or has_rev_user}
            cands = [a for a in body.adjudicator_ids[i % len(body.adjudicator_ids):] + body.adjudicator_ids[:i % len(body.adjudicator_ids)] if a not in taken]
            adj = cands[0] if cands else None
            if adj is None:
                skipped.append({"episode_id": str(ep.id), "reason": "no independent adjudicator available"})
        if ann or rev or adj:
            assign_episode(db, ep, AssignBody(annotator_id=ann, reviewer_id=rev, adjudicator_id=adj), actor(p))
            done += 1
    return {"assigned": done, "considered": len(eps), "skipped": skipped}


@router.get("/me/queue")
def my_queue(p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """Everything waiting for the signed-in user, grouped by role."""
    def rows(eps):
        eps = list(eps)
        batches = {b.id: b for b in db.scalars(select(Batch).where(Batch.id.in_({e.batch_id for e in eps} or {uuid.uuid4()})))}
        projects = {x.id: x for x in db.scalars(select(Project).where(Project.id.in_({e.project_id for e in eps} or {uuid.uuid4()})))}
        return [{"id": str(e.id), "name": e.name, "state": e.state, "duration_s": e.duration_s, "rework_count": e.rework_count,
                 "batch": {"id": str(e.batch_id), "name": batches[e.batch_id].name},
                 "project": {"id": str(e.project_id), "name": projects[e.project_id].name}, "updated_at": e.updated_at} for e in eps]
    annotate = db.scalars(select(Episode).join(AnnotationAssignment, AnnotationAssignment.episode_id == Episode.id).where(
        AnnotationAssignment.annotator_id == p.id, AnnotationAssignment.status == "active",
        Episode.state.in_(("assigned", "annotating", "rework"))).order_by(Episode.updated_at))
    review = db.scalars(select(Episode).join(ReviewAssignment, ReviewAssignment.episode_id == Episode.id).where(
        ReviewAssignment.reviewer_id == p.id, ReviewAssignment.status.in_(("active", "blind_submitted")),
        Episode.state == "independent_review").order_by(Episode.updated_at))
    mine = {pr.id: project_roles(db, p.id, pr) for pr in db.scalars(select(Project).where(Project.archived_at.is_(None)))}
    adj_projects = [pid for pid, r in mine.items() if "adjudicator" in r]
    adjudicate = db.scalars(select(Episode).where(Episode.project_id.in_(adj_projects or [uuid.uuid4()]), Episode.state == "adjudication").order_by(Episode.updated_at))
    out = {"annotate": rows(annotate), "review": rows(review), "adjudicate": rows(adjudicate)}
    # work assigned in a project where the caller does not (currently) hold the role is not theirs to open
    for key, role in (("annotate", "annotator"), ("review", "reviewer")):
        out[key] = [r for r in out[key] if role in mine.get(uuid.UUID(r["project"]["id"]), set())]
    return out


@router.get("/episodes/{episode_id}/telemetry")
def telemetry(episode_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    ep, _ = get_episode(db, p, episode_id)
    return [{"id": str(s.id), "name": s.name, "kind": s.kind, "shape": s.shape, "rate_hz": s.rate_hz, "channels": s.channels,
             "preview": s.preview, "stats": s.stats} for s in db.scalars(select(SensorStream).where(SensorStream.episode_id == ep.id).order_by(SensorStream.name))]


# ----------------------------------------------------------------------------- media gateway
SAFE_PATH = re.compile(r"^(master\.m3u8|poster\.jpg|\d{2,4}p/(index\.m3u8|seg_\d{5}\.ts)|thumbs/t_\d{5}\.jpg)$")


@router.get("/episodes/{episode_id}/streams/{stream_id}/hls/{path:path}")
def media_gateway(episode_id: uuid.UUID, stream_id: uuid.UUID, path: str, request: Request,
                  p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """Authenticated, authorized streaming of derived media. The bucket is never public and object keys are
    built server-side from ids the caller is authorized for - a guessed URL for another project returns 404."""
    ep, _ = get_episode(db, p, episode_id)
    st = db.get(MediaStream, stream_id)
    if st is None or st.episode_id != ep.id or st.transcode_status != "done":
        raise not_found("stream")
    path = posixpath.normpath(path)
    if not SAFE_PATH.match(path):
        raise not_found("media")
    key = svc_media.derived_prefix(ep, st.id) + path
    try:
        body, headers, status, ctype = storage.open_stream(key, request.headers.get("range"))
    except Exception:
        raise not_found("media")
    headers["Cache-Control"] = "private, max-age=300"
    return StreamingResponse(body, status_code=status, headers=headers, media_type=ctype or "application/octet-stream")


__all__ = ["router", "func", "MediaArtifact", "Adjudication", "org_role", "project_roles"]
