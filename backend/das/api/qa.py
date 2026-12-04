"""Batch quality gate, exports and customer reporting."""
import uuid

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import storage, svc_export, svc_qa
from ..audit import Actor, audit
from ..db import get_db
from ..errors import forbidden, not_found
from ..models import (AuditEvent, Batch, BatchQualityResult, Episode, EpisodeQualityResult, ExportArtifact, ExportJob, Project,
                      QAPolicy, User)
from ..svc_review import policy_for
from .admin import audit_json, batch_json
from .auth import user_json
from .deps import Principal, current_principal, get_batch, project_roles

router = APIRouter(prefix="/api", tags=["qa"])


def result_json(db: Session, r: BatchQualityResult, episodes: bool = False, internal: bool = True) -> dict:
    metrics = {k: v for k, v in r.metrics.items() if k != "_inputs"}
    if not internal:  # customers do not see per-person breakdowns
        for k in ("per_annotator", "per_reviewer", "per_model"):
            metrics.pop(k, None)
    out = {"id": str(r.id), "batch_id": str(r.batch_id), "status": r.status, "created_at": r.created_at, "metrics": metrics, "checks": r.checks,
           "blockers": r.blockers, "recommended_outcome": r.recommended_outcome, "outcome": r.outcome, "is_override": r.is_override,
           "decision_rationale": r.decision_rationale, "decided_at": r.decided_at, "inputs_sha256": r.inputs_sha256,
           "policy_version_id": str(r.policy_version_id) if r.policy_version_id else None, "policy": r.policy_snapshot,
           "as_of": r.metrics.get("_inputs", {}).get("as_of"),
           "decided_by": user_json(db.get(User, r.decided_by)) if (r.decided_by and internal) else None}
    if episodes:
        out["episodes"] = [e.metrics for e in db.scalars(select(EpisodeQualityResult).where(EpisodeQualityResult.batch_result_id == r.id))]
    return out


@router.get("/batches/{batch_id}/dashboard")
def dashboard(batch_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    b, roles = get_batch(db, p, batch_id)
    internal = "admin" in roles
    if not internal and "customer" not in roles:
        raise forbidden("the batch dashboard is available to project admins and customers with shared access")
    pv, policy = policy_for(db, b)
    results = list(db.scalars(select(BatchQualityResult).where(BatchQualityResult.batch_id == b.id).order_by(BatchQualityResult.created_at.desc())))
    out = {"batch": batch_json(db, b, counts=internal), "roles": sorted(roles)}
    if not internal:
        decided = next((r for r in results if r.status == "decided"), None)
        out["result"] = result_json(db, decided, episodes=False, internal=False) if decided else None
        out["exports_allowed"] = b.customer_exports_allowed and b.status in ("accepted", "exported")
        return out
    metrics, per_episode, _ = svc_qa.compute(db, b, policy)
    checks, rec = svc_qa.evaluate(policy, metrics)
    pol = db.get(QAPolicy, b.qa_policy_id) if b.qa_policy_id else None
    current = next((r for r in results if r.status == "computed"), None)
    out.update({
        "policy": {"id": str(pol.id) if pol else None, "name": pol.name if pol else "Built-in example defaults", "version": pv.version if pv else None,
                   "version_id": str(pv.id) if pv else None, "definition": policy},
        "blockers": svc_qa.blockers(db, b, policy),
        "live": {"metrics": metrics, "checks": checks, "would_recommend": rec, "episodes": per_episode,
                 "note": "Live preview - not recorded. Run the quality gate to record a reproducible result."},
        "pending_result": result_json(db, current, episodes=True) if current else None,
        "history": [result_json(db, r) for r in results if r.status != "computed"][:20],
        "audit": audit_json(db, db.scalars(select(AuditEvent).where(AuditEvent.batch_id == b.id, AuditEvent.action.like("batch.%"))
                                           .order_by(AuditEvent.seq.desc()).limit(50))),
    })
    return out


@router.post("/batches/{batch_id}/qa/run", status_code=202)
def qa_run(batch_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    b, _ = get_batch(db, p, batch_id, "admin")
    svc_qa.request_run(db, b, p.id)
    return {"message": "quality gate started"}


class DecideBody(BaseModel):
    outcome: str
    rationale: str | None = None
    rework_episode_ids: list[uuid.UUID] = []


@router.post("/batches/{batch_id}/qa/decide")
def qa_decide(batch_id: uuid.UUID, body: DecideBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    get_batch(db, p, batch_id, "admin")
    b = db.execute(select(Batch).where(Batch.id == batch_id).with_for_update()).scalar_one()
    res = db.scalar(select(BatchQualityResult).where(BatchQualityResult.batch_id == b.id, BatchQualityResult.status == "computed")
                    .order_by(BatchQualityResult.created_at.desc()))
    if res is None:
        raise not_found("computed quality result")
    res = svc_qa.decide(db, b, res, p.id, body.outcome, body.rationale, body.rework_episode_ids)
    return {"batch_status": b.status, "result": result_json(db, res)}


@router.post("/batches/{batch_id}/qa/withdraw")
def qa_withdraw(batch_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    get_batch(db, p, batch_id, "admin")
    b = db.execute(select(Batch).where(Batch.id == batch_id).with_for_update()).scalar_one()
    svc_qa.withdraw(db, b, p.id)
    return {"batch_status": b.status}


def _result(db, p, result_id) -> BatchQualityResult:
    r = db.get(BatchQualityResult, result_id)
    if r is None:
        raise not_found("result")
    get_batch(db, p, r.batch_id, "admin")
    return r


@router.get("/qa/results/{result_id}")
def qa_result(result_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    return result_json(db, _result(db, p, result_id), episodes=True)


@router.get("/qa/results/{result_id}/verify")
def qa_verify(result_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """Recompute the recorded result from the recorded inputs and report whether it reproduces."""
    return svc_qa.verify(db, _result(db, p, result_id))


# ----------------------------------------------------------------------------- exports
class ExportBody(BaseModel):
    include_media: bool = False
    lerobot: bool = True
    allow_provisional: bool = False


def export_json(db: Session, j: ExportJob) -> dict:
    arts = list(db.scalars(select(ExportArtifact).where(ExportArtifact.export_job_id == j.id)))
    return {"id": str(j.id), "batch_id": str(j.batch_id), "format": j.format, "status": j.status, "error": j.error, "options": j.options,
            "summary": j.summary, "created_at": j.created_at, "finished_at": j.finished_at,
            "artifacts": [{"id": str(a.id), "filename": a.filename, "size_bytes": a.size_bytes, "sha256": a.sha256,
                           "download_url": f"/api/exports/{j.id}/download"} for a in arts]}


def _can_export(b: Batch, roles: set[str]) -> bool:
    return "admin" in roles or ("customer" in roles and b.shared_with_customers and b.customer_exports_allowed and b.status in ("accepted", "exported"))


@router.post("/batches/{batch_id}/exports", status_code=202)
def create_export(batch_id: uuid.UUID, body: ExportBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    b, _ = get_batch(db, p, batch_id, "admin")
    return export_json(db, svc_export.request_export(db, b, p.id, body.model_dump()))


@router.get("/batches/{batch_id}/exports")
def list_exports(batch_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    b, roles = get_batch(db, p, batch_id)
    if not _can_export(b, roles):
        raise forbidden("exports are not shared with you for this batch")
    q = select(ExportJob).where(ExportJob.batch_id == b.id).order_by(ExportJob.created_at.desc())
    jobs = list(db.scalars(q))
    if "admin" not in roles:  # customers only see finished, final (non-provisional) exports
        jobs = [j for j in jobs if j.status == "done" and not j.options.get("provisional")]
    return [export_json(db, j) for j in jobs]


@router.get("/exports/{job_id}/download")
def download_export(job_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    j = db.get(ExportJob, job_id)
    if j is None:
        raise not_found("export")
    b, roles = get_batch(db, p, j.batch_id)
    if not _can_export(b, roles) or ("admin" not in roles and j.options.get("provisional")):
        raise not_found("export")
    art = db.scalar(select(ExportArtifact).where(ExportArtifact.export_job_id == j.id))
    if j.status != "done" or art is None:
        raise not_found("export file")
    body, headers, status, _ = storage.open_stream(art.object_key)
    headers["Content-Disposition"] = f'attachment; filename="{art.filename}"'
    audit(db, Actor("user", p.id), "export.downloaded", "export_job", j.id, project_id=b.project_id, batch_id=b.id,
          data={"sha256": art.sha256, "as": sorted(roles)})
    return StreamingResponse(body, status_code=status, headers=headers, media_type="application/gzip")


# ----------------------------------------------------------------------------- customer reporting
@router.get("/reports/batches")
def shared_reports(p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """Batches explicitly shared with the caller as a customer, with their decided quality summary."""
    out = []
    for pr in db.scalars(select(Project).where(Project.archived_at.is_(None))):
        roles = project_roles(db, p.id, pr)
        if "customer" not in roles and "admin" not in roles:
            continue
        for b in db.scalars(select(Batch).where(Batch.project_id == pr.id, Batch.shared_with_customers.is_(True)).order_by(Batch.created_at.desc())):
            r = db.get(BatchQualityResult, b.decided_result_id) if b.decided_result_id else None
            m = r.metrics if r else {}
            out.append({"project": {"id": str(pr.id), "name": pr.name}, "batch": {"id": str(b.id), "name": b.name, "status": b.status},
                        "outcome": r.outcome if r else None, "decided_at": r.decided_at if r else None,
                        "summary": {k: m.get(k) for k in ("episodes_total", "episodes_approved", "episode_pass_rate", "schema_completeness",
                                                          "residual_critical_defect_rate", "residual_major_defect_rate", "indeterminate_rate")} if r else None,
                        "exports_allowed": b.customer_exports_allowed and b.status in ("accepted", "exported"),
                        "accepted_episodes": db.scalar(select(__import__("sqlalchemy").func.count()).select_from(Episode).where(
                            Episode.batch_id == b.id, Episode.state.in_(("accepted", "exported"))))})
    return out
