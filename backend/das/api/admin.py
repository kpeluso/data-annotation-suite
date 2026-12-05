"""Organizations, invitations, members, projects, task schemas, QA policies, batches, integrations, audit."""
import re
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import anno
from ..audit import Actor, audit
from ..config import get_settings
from ..db import get_db
from ..emailer import EmailNotConfigured, email_mode
from ..errors import ServiceError, conflict, forbidden, invalid, not_found
from ..models import (ORG_ROLES, PROJECT_ROLES, AnnotationSchema, AuditEvent, Batch, Episode, IntegrationConfig, Invitation,
                      OrgMembership, Project, ProjectMembership, QAPolicy, QAPolicyVersion, TaskDefinition, User)
from ..reviewers import REGISTRY
from ..security import normalize_email
from .auth import client_ip, issue_magic_link, send_link_email, user_json
from .deps import Principal, current_principal, get_batch, get_project, org_role, require_org_admin

router = APIRouter(prefix="/api", tags=["admin"])


def actor(p: Principal) -> Actor:
    return Actor("user", p.id)


# ----------------------------------------------------------------------------- invitations & members
class InviteBody(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=320)
    org_role: str = "member"
    project_id: uuid.UUID | None = None
    project_roles: list[str] = []


@router.post("/orgs/{org_id}/invitations", status_code=201)
def invite(org_id: uuid.UUID, body: InviteBody, request: Request, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    my_role = require_org_admin(db, p, org_id)
    if body.org_role not in ORG_ROLES or any(r not in PROJECT_ROLES for r in body.project_roles):
        raise invalid("unknown role")
    if body.org_role == "owner" and my_role != "owner":
        raise forbidden("only an owner can invite another owner")
    if body.project_id:
        pr = db.get(Project, body.project_id)
        if pr is None or pr.org_id != org_id:
            raise invalid("project does not belong to this organization")
    s = get_settings()
    email = normalize_email(body.email)
    for old in db.scalars(select(Invitation).where(Invitation.org_id == org_id, Invitation.email == email, Invitation.accepted_at.is_(None),
                                                   Invitation.revoked_at.is_(None))):
        old.revoked_at = datetime.now(timezone.utc)  # a new invitation replaces a pending one
    inv = Invitation(id=uuid.uuid4(), org_id=org_id, email=email, org_role=body.org_role, project_id=body.project_id,
                     project_roles=sorted(set(body.project_roles)), invited_by=p.id,
                     expires_at=datetime.now(timezone.utc) + timedelta(hours=s.invitation_ttl_hours))
    db.add(inv)
    db.flush()
    audit(db, actor(p), "invitation.created", "invitation", inv.id, org_id=org_id, project_id=body.project_id,
          data={"email": email, "org_role": body.org_role, "project_roles": inv.project_roles})
    from ..models import Organization
    org = db.get(Organization, org_id)
    delivered, note = True, None
    try:
        url = issue_magic_link(db, email, "invite", client_ip(request), inv.id, ttl_minutes=s.invitation_ttl_hours * 60)
        send_link_email(db, email, url, s.invitation_ttl_hours * 60, invited_to=org.name)
    except (EmailNotConfigured, RuntimeError) as e:
        delivered, note = False, f"invitation saved but the email was not sent ({e}). The person can still use 'Sign in' once email works."
    return {"id": str(inv.id), "email": email, "expires_at": inv.expires_at, "email_delivered": delivered, "email_mode": email_mode(), "note": note}


@router.get("/orgs/{org_id}/invitations")
def list_invitations(org_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    require_org_admin(db, p, org_id)
    now = datetime.now(timezone.utc)
    return [{"id": str(i.id), "email": i.email, "org_role": i.org_role, "project_id": str(i.project_id) if i.project_id else None,
             "project_roles": i.project_roles, "expires_at": i.expires_at, "created_at": i.created_at,
             "status": "accepted" if i.accepted_at else "revoked" if i.revoked_at else "expired" if i.expires_at <= now else "pending"}
            for i in db.scalars(select(Invitation).where(Invitation.org_id == org_id).order_by(Invitation.created_at.desc()).limit(200))]


@router.delete("/orgs/{org_id}/invitations/{inv_id}", status_code=204)
def revoke_invitation(org_id: uuid.UUID, inv_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    require_org_admin(db, p, org_id)
    inv = db.get(Invitation, inv_id)
    if inv is None or inv.org_id != org_id:
        raise not_found("invitation")
    if inv.accepted_at is None and inv.revoked_at is None:
        inv.revoked_at = datetime.now(timezone.utc)
        audit(db, actor(p), "invitation.revoked", "invitation", inv.id, org_id=org_id, data={"email": inv.email})


@router.get("/orgs/{org_id}/members")
def org_members(org_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    require_org_admin(db, p, org_id)
    return [{**user_json(u), "org_role": m.role, "is_active": u.is_active, "last_login_at": u.last_login_at}
            for u, m in db.execute(select(User, OrgMembership).join(OrgMembership, OrgMembership.user_id == User.id)
                                   .where(OrgMembership.org_id == org_id, User.is_agent.is_(False)).order_by(User.email))]


class OrgMemberUpdate(BaseModel):
    org_role: str | None = None
    is_active: bool | None = None


@router.patch("/orgs/{org_id}/members/{user_id}")
def update_org_member(org_id: uuid.UUID, user_id: uuid.UUID, body: OrgMemberUpdate, p: Principal = Depends(current_principal),
                      db: Session = Depends(get_db, scope="function")):
    my_role = require_org_admin(db, p, org_id)
    m = db.scalar(select(OrgMembership).where(OrgMembership.org_id == org_id, OrgMembership.user_id == user_id))
    if m is None:
        raise not_found("member")
    if (m.role == "owner" or body.org_role == "owner") and my_role != "owner":
        raise forbidden("only an owner can change owner roles")
    if body.org_role:
        if body.org_role not in ORG_ROLES:
            raise invalid("unknown role")
        owners = db.scalar(select(func.count()).select_from(OrgMembership).where(OrgMembership.org_id == org_id, OrgMembership.role == "owner"))
        if m.role == "owner" and body.org_role != "owner" and owners <= 1:
            raise conflict("the organization must keep at least one owner")
        audit(db, actor(p), "member.org_role_changed", "user", user_id, org_id=org_id, data={"from": m.role, "to": body.org_role})
        m.role = body.org_role
    if body.is_active is not None:
        if user_id == p.id:
            raise conflict("you cannot deactivate yourself")
        u = db.get(User, user_id)
        u.is_active = body.is_active
        audit(db, actor(p), "member.activation_changed", "user", user_id, org_id=org_id, data={"is_active": body.is_active})
    return {"ok": True}


# ----------------------------------------------------------------------------- projects
class ProjectBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    settings: dict = {}


def project_json(pr: Project, roles: set[str]) -> dict:
    return {"id": str(pr.id), "org_id": str(pr.org_id), "name": pr.name, "description": pr.description, "settings": pr.settings,
            "roles": sorted(roles), "created_at": pr.created_at}


@router.post("/orgs/{org_id}/projects", status_code=201)
def create_project(org_id: uuid.UUID, body: ProjectBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    require_org_admin(db, p, org_id)
    pr = Project(id=uuid.uuid4(), org_id=org_id, name=body.name.strip(), description=body.description, settings=body.settings)
    db.add(pr)
    db.flush()
    # every project starts with an example task schema and an example QA policy (clearly labelled defaults)
    task = TaskDefinition(id=uuid.uuid4(), project_id=pr.id, name="Manipulation episode (example)", instructions="Label the outcome and segment the actions.")
    db.add(task)
    sch = AnnotationSchema(id=uuid.uuid4(), task_definition_id=task.id, version=1, definition=anno.DEFAULT_SCHEMA, created_by=p.id)
    db.add(sch)
    task.current_schema_id = sch.id
    pol = QAPolicy(id=uuid.uuid4(), project_id=pr.id, name="Example policy (defaults - tune before use)")
    db.add(pol)
    pv = QAPolicyVersion(id=uuid.uuid4(), policy_id=pol.id, version=1, definition=anno.DEFAULT_POLICY, created_by=p.id)
    db.add(pv)
    pol.current_version_id = pv.id
    audit(db, actor(p), "project.created", "project", pr.id, org_id=org_id, project_id=pr.id, data={"name": pr.name})
    return project_json(pr, {"admin"})


@router.get("/projects/{project_id}")
def get_project_detail(project_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pr, roles = get_project(db, p, project_id)
    return project_json(pr, roles)


@router.patch("/projects/{project_id}")
def update_project(project_id: uuid.UUID, body: ProjectBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pr, roles = get_project(db, p, project_id, "admin")
    audit(db, actor(p), "project.updated", "project", pr.id, project_id=pr.id,
          data={"before": {"name": pr.name, "settings": pr.settings}, "after": {"name": body.name, "settings": body.settings}})
    pr.name, pr.description, pr.settings = body.name.strip(), body.description, body.settings
    return project_json(pr, roles)


@router.get("/projects/{project_id}/members")
def project_members(project_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pr, _ = get_project(db, p, project_id, "admin")
    out: dict[str, dict] = {}
    for u, m in db.execute(select(User, OrgMembership).join(OrgMembership, OrgMembership.user_id == User.id).where(OrgMembership.org_id == pr.org_id)):
        out[str(u.id)] = {**user_json(u), "org_role": m.role, "roles": [], "is_active": u.is_active, "is_god": u.is_god}
    for m in db.scalars(select(ProjectMembership).where(ProjectMembership.project_id == pr.id)):
        if str(m.user_id) in out:
            out[str(m.user_id)]["roles"].append(m.role)
    # AI agents are listed with the people (they are assigned work the same way) and carry their configuration summary
    from ..models import Agent
    for a in db.scalars(select(Agent).where(Agent.project_id == pr.id, Agent.archived_at.is_(None))):
        if str(a.user_id) in out:
            out[str(a.user_id)]["agent"] = {"id": str(a.id), "role": a.role, "provider": a.provider, "model": a.model, "enabled": a.enabled}
    for v in out.values():
        v["roles"].sort()
    # agents of other projects (and archived ones) are not offered here
    return sorted((v for v in out.values() if not v.get("is_agent") or "agent" in v), key=lambda x: (bool(x.get("is_agent")), x["email"]))


class RolesBody(BaseModel):
    roles: list[str]


@router.put("/projects/{project_id}/members/{user_id}")
def set_project_roles(project_id: uuid.UUID, user_id: uuid.UUID, body: RolesBody, p: Principal = Depends(current_principal),
                      db: Session = Depends(get_db, scope="function")):
    pr, _ = get_project(db, p, project_id, "admin")
    if any(r not in PROJECT_ROLES for r in body.roles):
        raise invalid("unknown role")
    if org_role(db, user_id, pr.org_id) is None:
        raise invalid("the user is not a member of this organization; invite them first")
    target = db.get(User, user_id)
    if target is not None and target.is_agent:
        raise invalid("an AI agent's role is fixed when it is created; manage agents on the Agents tab")
    want = set(body.roles)
    have = {m.role: m for m in db.scalars(select(ProjectMembership).where(ProjectMembership.project_id == pr.id, ProjectMembership.user_id == user_id))}
    for r in want - set(have):
        db.add(ProjectMembership(project_id=pr.id, user_id=user_id, role=r))
    for r in set(have) - want:
        db.delete(have[r])
    audit(db, actor(p), "member.project_roles_changed", "user", user_id, project_id=pr.id, data={"from": sorted(have), "to": sorted(want)})
    return {"roles": sorted(want)}


# ----------------------------------------------------------------------------- task definitions & schemas
class TaskBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    instructions: str = ""
    definition: dict | None = None


def task_json(db: Session, t: TaskDefinition) -> dict:
    versions = list(db.scalars(select(AnnotationSchema).where(AnnotationSchema.task_definition_id == t.id).order_by(AnnotationSchema.version.desc())))
    return {"id": str(t.id), "project_id": str(t.project_id), "name": t.name, "instructions": t.instructions,
            "current_schema_id": str(t.current_schema_id) if t.current_schema_id else None,
            "schemas": [{"id": str(v.id), "version": v.version, "created_at": v.created_at, "definition": v.definition} for v in versions],
            "item_types": anno.ITEM_TYPES}


@router.get("/projects/{project_id}/tasks")
def list_tasks(project_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pr, _ = get_project(db, p, project_id, "admin")
    return [task_json(db, t) for t in db.scalars(select(TaskDefinition).where(TaskDefinition.project_id == pr.id).order_by(TaskDefinition.created_at))]


@router.post("/projects/{project_id}/tasks", status_code=201)
def create_task(project_id: uuid.UUID, body: TaskBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pr, _ = get_project(db, p, project_id, "admin")
    definition = body.definition or anno.DEFAULT_SCHEMA
    errs = anno.validate_schema_definition(definition)
    if errs:
        raise invalid("the schema definition is invalid", {"errors": errs})
    t = TaskDefinition(id=uuid.uuid4(), project_id=pr.id, name=body.name.strip(), instructions=body.instructions)
    db.add(t)
    sch = AnnotationSchema(id=uuid.uuid4(), task_definition_id=t.id, version=1, definition={**definition, "format": anno.SCHEMA_FORMAT}, created_by=p.id)
    db.add(sch)
    t.current_schema_id = sch.id
    db.flush()
    audit(db, actor(p), "task.created", "task_definition", t.id, project_id=pr.id, data={"name": t.name})
    return task_json(db, t)


@router.post("/tasks/{task_id}/schemas", status_code=201)
def new_schema_version(task_id: uuid.UUID, body: TaskBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """Schemas are immutable: editing creates a new version. Existing batches keep the version they were created with."""
    t = db.get(TaskDefinition, task_id)
    if t is None:
        raise not_found("task")
    get_project(db, p, t.project_id, "admin")
    errs = anno.validate_schema_definition(body.definition or {})
    if errs or not body.definition:
        raise invalid("the schema definition is invalid", {"errors": errs or ["definition is required"]})
    v = (db.scalar(select(func.max(AnnotationSchema.version)).where(AnnotationSchema.task_definition_id == t.id)) or 0) + 1
    sch = AnnotationSchema(id=uuid.uuid4(), task_definition_id=t.id, version=v, definition={**body.definition, "format": anno.SCHEMA_FORMAT}, created_by=p.id)
    db.add(sch)
    t.current_schema_id, t.name, t.instructions = sch.id, body.name.strip(), body.instructions
    db.flush()
    audit(db, actor(p), "task.schema_version_created", "annotation_schema", sch.id, project_id=t.project_id, data={"version": v})
    return task_json(db, t)


# ----------------------------------------------------------------------------- QA policies
class PolicyBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    definition: dict | None = None


def policy_json(db: Session, pol: QAPolicy) -> dict:
    versions = list(db.scalars(select(QAPolicyVersion).where(QAPolicyVersion.policy_id == pol.id).order_by(QAPolicyVersion.version.desc())))
    return {"id": str(pol.id), "project_id": str(pol.project_id), "name": pol.name,
            "current_version_id": str(pol.current_version_id) if pol.current_version_id else None,
            "versions": [{"id": str(v.id), "version": v.version, "created_at": v.created_at, "definition": v.definition} for v in versions]}


@router.get("/projects/{project_id}/policies")
def list_policies(project_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pr, _ = get_project(db, p, project_id, "admin")
    return [policy_json(db, x) for x in db.scalars(select(QAPolicy).where(QAPolicy.project_id == pr.id).order_by(QAPolicy.created_at))]


@router.post("/projects/{project_id}/policies", status_code=201)
def create_policy(project_id: uuid.UUID, body: PolicyBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pr, _ = get_project(db, p, project_id, "admin")
    definition = body.definition or anno.DEFAULT_POLICY
    errs = anno.validate_policy_definition(definition)
    if errs:
        raise invalid("the policy definition is invalid", {"errors": errs})
    pol = QAPolicy(id=uuid.uuid4(), project_id=pr.id, name=body.name.strip())
    db.add(pol)
    pv = QAPolicyVersion(id=uuid.uuid4(), policy_id=pol.id, version=1, definition=definition, created_by=p.id)
    db.add(pv)
    pol.current_version_id = pv.id
    db.flush()
    audit(db, actor(p), "policy.created", "qa_policy", pol.id, project_id=pr.id, data={"name": pol.name})
    return policy_json(db, pol)


@router.post("/policies/{policy_id}/versions", status_code=201)
def new_policy_version(policy_id: uuid.UUID, body: PolicyBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pol = db.get(QAPolicy, policy_id)
    if pol is None:
        raise not_found("policy")
    get_project(db, p, pol.project_id, "admin")
    errs = anno.validate_policy_definition(body.definition or {})
    if errs:
        raise invalid("the policy definition is invalid", {"errors": errs})
    v = (db.scalar(select(func.max(QAPolicyVersion.version)).where(QAPolicyVersion.policy_id == pol.id)) or 0) + 1
    pv = QAPolicyVersion(id=uuid.uuid4(), policy_id=pol.id, version=v, definition=body.definition, created_by=p.id)
    db.add(pv)
    pol.current_version_id, pol.name = pv.id, body.name.strip()
    db.flush()
    audit(db, actor(p), "policy.version_created", "qa_policy_version", pv.id, project_id=pol.project_id, data={"version": v})
    return policy_json(db, pol)


# ----------------------------------------------------------------------------- batches
class BatchBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    task_definition_id: uuid.UUID
    qa_policy_id: uuid.UUID | None = None


class BatchPatch(BaseModel):
    name: str | None = None
    qa_policy_id: uuid.UUID | None = None
    shared_with_customers: bool | None = None
    customer_exports_allowed: bool | None = None


def batch_json(db: Session, b: Batch, counts: bool = True) -> dict:
    out = {"id": str(b.id), "project_id": str(b.project_id), "name": b.name, "status": b.status, "task_definition_id": str(b.task_definition_id),
           "schema_id": str(b.schema_id), "qa_policy_id": str(b.qa_policy_id) if b.qa_policy_id else None,
           "shared_with_customers": b.shared_with_customers, "customer_exports_allowed": b.customer_exports_allowed, "created_at": b.created_at}
    if counts:
        out["episode_counts"] = dict(db.execute(select(Episode.state, func.count()).where(Episode.batch_id == b.id).group_by(Episode.state)).all())
    return out


@router.get("/projects/{project_id}/batches")
def list_batches(project_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pr, roles = get_project(db, p, project_id)
    q = select(Batch).where(Batch.project_id == pr.id).order_by(Batch.created_at.desc())
    if roles == {"customer"}:
        q = q.where(Batch.shared_with_customers.is_(True))
    return [batch_json(db, b, counts=roles != {"customer"}) for b in db.scalars(q)]


@router.post("/projects/{project_id}/batches", status_code=201)
def create_batch(project_id: uuid.UUID, body: BatchBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pr, _ = get_project(db, p, project_id, "admin")
    task = db.get(TaskDefinition, body.task_definition_id)
    if task is None or task.project_id != pr.id or not task.current_schema_id:
        raise invalid("task definition not found in this project")
    if body.qa_policy_id:
        pol = db.get(QAPolicy, body.qa_policy_id)
        if pol is None or pol.project_id != pr.id:
            raise invalid("QA policy not found in this project")
    b = Batch(id=uuid.uuid4(), project_id=pr.id, task_definition_id=task.id, schema_id=task.current_schema_id, qa_policy_id=body.qa_policy_id,
              name=body.name.strip())
    db.add(b)
    db.flush()
    audit(db, actor(p), "batch.created", "batch", b.id, project_id=pr.id, batch_id=b.id,
          data={"name": b.name, "schema_id": str(b.schema_id), "qa_policy_id": str(b.qa_policy_id) if b.qa_policy_id else None})
    return batch_json(db, b)


@router.get("/batches/{batch_id}")
def get_batch_detail(batch_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    b, roles = get_batch(db, p, batch_id)
    out = batch_json(db, b, counts=roles != {"customer"})
    out["roles"] = sorted(roles)
    out["schema"] = db.get(AnnotationSchema, b.schema_id).definition
    return out


@router.patch("/batches/{batch_id}")
def patch_batch(batch_id: uuid.UUID, body: BatchPatch, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    b, _ = get_batch(db, p, batch_id, "admin")
    changes = body.model_dump(exclude_unset=True)
    if "qa_policy_id" in changes and changes["qa_policy_id"]:
        pol = db.get(QAPolicy, changes["qa_policy_id"])
        if pol is None or pol.project_id != b.project_id:
            raise invalid("QA policy not found in this project")
        if b.status not in ("open", "rework"):
            raise conflict("the policy cannot be changed while the batch is in or past the quality gate")
    before = {k: str(getattr(b, k)) for k in changes}
    for k, v in changes.items():
        setattr(b, k, v.strip() if isinstance(v, str) else v)
    audit(db, actor(p), "batch.updated", "batch", b.id, project_id=b.project_id, batch_id=b.id,
          data={"before": before, "after": {k: str(v) for k, v in changes.items()}})
    return batch_json(db, b)


# ----------------------------------------------------------------------------- integrations & audit
@router.get("/projects/{project_id}/integrations")
def integrations(project_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """Reports which integrations are usable. Secrets live in environment variables and are never returned."""
    pr, _ = get_project(db, p, project_id, "admin")
    s = get_settings()
    reviewers = []
    enabled = [n.strip() for n in s.machine_reviewers.split(",") if n.strip()]
    for name, cls in REGISTRY.items():
        ok, why = cls().available()
        reviewers.append({"name": name, "enabled": name in enabled, "available": ok, "reason": why or None})
    stored = {c.kind: c for c in db.scalars(select(IntegrationConfig).where(IntegrationConfig.project_id == pr.id))}
    return {
        "email": {"mode": email_mode(), "note": {"resend": "Resend is configured.", "dev_mailbox": "RESEND_API_KEY/EMAIL_FROM not set: sign-in emails are captured in the dev mailbox.",
                                                 "unconfigured": "RESEND_API_KEY/EMAIL_FROM not set: sign-in emails cannot be sent."}[email_mode()]},
        "machine_reviewers": reviewers,
        "vlm": {"configured": bool(s.vlm_provider and s.vlm_api_key), "provider": s.vlm_provider or None, "model": s.vlm_model or None},
        "argus": {"configured": bool(s.argus_base_url), "mode": "mock" if s.argus_base_url == "mock" else ("http" if s.argus_base_url else None),
                  "note": "The Argus HTTP contract is an assumed contract; see docs/integrations.md."},
        "cvat": {"configured": bool(s.cvat_base_url and s.cvat_token)},
        "snowflake": {"configured": bool(s.snowflake_enabled and s.snowflake_account), "enabled": s.snowflake_enabled},
        "project_configs": {k: {"enabled": c.enabled, "config": c.config} for k, c in stored.items()},
    }


class IntegrationBody(BaseModel):
    enabled: bool
    config: dict = {}


@router.put("/projects/{project_id}/integrations/{kind}")
def put_integration(project_id: uuid.UUID, kind: str, body: IntegrationBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pr, _ = get_project(db, p, project_id, "admin")
    if kind not in ("vlm", "argus", "cvat", "snowflake", "machine_review"):
        raise invalid("unknown integration")
    if any(re.search(r"(key|token|secret|password)", k, re.I) for k in body.config):
        raise invalid("secrets must be set as environment variables on the server, not stored in project configuration")
    c = db.scalar(select(IntegrationConfig).where(IntegrationConfig.project_id == pr.id, IntegrationConfig.kind == kind))
    if c is None:
        c = IntegrationConfig(project_id=pr.id, kind=kind)
        db.add(c)
    c.enabled, c.config, c.updated_by = body.enabled, body.config, p.id
    audit(db, actor(p), "integration.updated", "integration_config", None, project_id=pr.id, data={"kind": kind, "enabled": body.enabled})
    return {"ok": True}


def audit_json(db: Session, rows) -> list[dict]:
    rows = list(rows)
    users = {u.id: u for u in db.scalars(select(User).where(User.id.in_({r.actor_id for r in rows if r.actor_id} or {uuid.uuid4()})))}
    return [{"seq": r.seq, "at": r.at, "actor_type": r.actor_type, "actor": user_json(users[r.actor_id]) if r.actor_id in users else None,
             "action": r.action, "entity_type": r.entity_type, "entity_id": str(r.entity_id) if r.entity_id else None,
             "episode_id": str(r.episode_id) if r.episode_id else None, "batch_id": str(r.batch_id) if r.batch_id else None,
             "rationale": r.rationale, "data": r.data, "correlation_id": r.correlation_id} for r in rows]


@router.get("/projects/{project_id}/audit")
def project_audit(project_id: uuid.UUID, episode_id: uuid.UUID | None = None, batch_id: uuid.UUID | None = None, action: str | None = None,
                  before_seq: int | None = None, limit: int = 100, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pr, _ = get_project(db, p, project_id, "admin")
    q = select(AuditEvent).where(AuditEvent.project_id == pr.id)
    if episode_id:
        q = q.where(AuditEvent.episode_id == episode_id)
    if batch_id:
        q = q.where(AuditEvent.batch_id == batch_id)
    if action:
        q = q.where(AuditEvent.action.like(action + "%"))
    if before_seq:
        q = q.where(AuditEvent.seq < before_seq)
    return audit_json(db, db.scalars(q.order_by(AuditEvent.seq.desc()).limit(min(max(limit, 1), 500))))


__all__ = ["router", "ServiceError"]
