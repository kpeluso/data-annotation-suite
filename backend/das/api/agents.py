"""AI agents: set-up (project admins), runs and the searchable activity log."""
import ipaddress
import socket
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.orm import Session

from .. import agents as agent_svc
from ..agents import catalog, llm, vault
from ..audit import Actor, audit, emit
from ..config import get_settings
from ..db import get_db
from ..errors import conflict, invalid, not_found
from ..models import (AGENT_ROLES, AGENT_RUN_FINAL, Agent, AgentEvent, AgentRun, AnnotationAssignment, Episode, OrgMembership,
                      Project, ProjectMembership, ReviewAssignment, User)
from .deps import Principal, current_principal, get_episode, get_project

router = APIRouter(prefix="/api", tags=["agents"])


def actor(p: Principal) -> Actor:
    return Actor("user", p.id)


def _price(a: Agent) -> dict:
    (pin, pout), known = catalog.price_for(a.provider, a.model, a.settings)
    return {"input_per_mtok": pin, "output_per_mtok": pout, "known": known}


def agent_json(db: Session, a: Agent, stats: bool = True) -> dict:
    out = {"id": str(a.id), "user_id": str(a.user_id), "project_id": str(a.project_id), "name": a.name, "role": a.role, "provider": a.provider,
           "model": a.model, "base_url": a.base_url, "has_own_key": a.api_key_enc is not None, "key_hint": a.api_key_hint,
           "uses_server_key": a.api_key_enc is None and a.provider != "mock",
           "server_key_available": bool(catalog.platform_key(a.provider)) if a.provider != "mock" else True,
           "spend_limit_usd": a.spend_limit_usd, "spent_usd": round(a.spent_usd, 4), "settings": a.settings,
           "effective_settings": catalog.effective_settings(a.role, a.settings), "enabled": a.enabled, "price": _price(a),
           "created_at": a.created_at, "updated_at": a.updated_at}
    if stats:
        counts = dict(db.execute(select(AgentRun.status, func.count()).where(AgentRun.agent_id == a.id, AgentRun.role != "test").group_by(AgentRun.status)).all())
        last = db.scalar(select(AgentRun).where(AgentRun.agent_id == a.id, AgentRun.role != "test").order_by(AgentRun.created_at.desc()))
        open_work = _open_work(db, a)
        out["stats"] = {"runs": sum(counts.values()), "by_status": counts, "open_assignments": open_work,
                        "last_run": {"id": str(last.id), "status": last.status, "at": last.created_at, "error": last.error} if last else None}
    return out


def _open_work(db: Session, a: Agent) -> int:
    if a.role == "annotator":
        return db.scalar(select(func.count()).select_from(AnnotationAssignment).join(Episode, Episode.id == AnnotationAssignment.episode_id).where(
            AnnotationAssignment.annotator_id == a.user_id, AnnotationAssignment.status == "active",
            Episode.state.in_(("assigned", "annotating", "rework", "submitted", "independent_review")))) or 0
    if a.role == "reviewer":
        return db.scalar(select(func.count()).select_from(ReviewAssignment).where(
            ReviewAssignment.reviewer_id == a.user_id, ReviewAssignment.status.in_(("pending", "active", "blind_submitted")))) or 0
    return db.scalar(select(func.count()).select_from(Episode).where(
        Episode.adjudicator_id == a.user_id, Episode.state.in_(("assigned", "annotating", "rework", "submitted", "independent_review", "adjudication")))) or 0


def _get_agent(db: Session, p: Principal, agent_id) -> tuple[Agent, Project]:
    a = db.get(Agent, agent_id)
    if a is None or a.archived_at is not None:
        raise not_found("agent")
    pr, _ = get_project(db, p, a.project_id, "admin")
    return a, pr


def _check_base_url(url: str | None) -> str:
    """An OpenAI-compatible agent makes the server call a URL an admin typed in. Require http(s) and, unless the
    operator opted in (AGENT_ALLOW_PRIVATE_BASE_URLS), refuse addresses on this host or its private networks."""
    u = urlparse((url or "").strip())
    if u.scheme not in ("https", "http") or not u.hostname:
        raise invalid("the base URL must look like https://host/v1")
    if not get_settings().agent_allow_private_base_urls:
        if u.scheme != "https":
            raise invalid("the base URL must use https")
        try:
            addrs = {ai[4][0] for ai in socket.getaddrinfo(u.hostname, None)}
        except OSError:
            raise invalid(f"the host '{u.hostname}' could not be resolved")
        for ad in addrs:
            ip = ipaddress.ip_address(ad.split("%")[0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip in ipaddress.ip_network("100.64.0.0/10"):
                raise invalid("the base URL points at a private or local address; that is switched off on this server (AGENT_ALLOW_PRIVATE_BASE_URLS)")
    return (url or "").strip().rstrip("/")


# ----------------------------------------------------------------------------- options for the set-up flow
@router.get("/projects/{project_id}/agent-options")
def agent_options(project_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """Everything the 'new agent' flow needs: providers, models with prices, per-role defaults and setting descriptions."""
    pr, _ = get_project(db, p, project_id, "admin")
    s = get_settings()
    return {
        "providers": [{"key": k, **v, "server_key_available": bool(catalog.platform_key(k)) or k == "mock"} for k, v in catalog.PROVIDERS.items()],
        "models": {k: catalog.models_for(k) for k in catalog.PROVIDERS},
        "roles": [{"role": r, **catalog.ROLE_DEFAULTS[r], "settings": catalog.default_settings(r)} for r in AGENT_ROLES],
        "settings": [{"key": k, **{x: y for x, y in spec.items() if x != "default"}} for k, spec in catalog.SETTINGS.items()],
        "server": {"spend_cap_usd": s.agent_platform_max_spend_usd, "spent_usd": round(agent_svc.platform_spent(db), 4)},
        "external_ai_allowed": agent_svc.external_ai_allowed(pr),
        "unknown_price": {"input_per_mtok": catalog.UNKNOWN_PRICE[0], "output_per_mtok": catalog.UNKNOWN_PRICE[1]},
    }


# ----------------------------------------------------------------------------- CRUD
class AgentBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    role: str
    provider: str
    model: str = Field(min_length=1, max_length=200)
    base_url: str | None = Field(default=None, max_length=400)
    api_key: str | None = Field(default=None, max_length=500)
    spend_limit_usd: float = Field(default=5.0, ge=0, le=100000)
    settings: dict = {}


class AgentPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    provider: str | None = None
    model: str | None = Field(default=None, min_length=1, max_length=200)
    base_url: str | None = Field(default=None, max_length=400)
    api_key: str | None = Field(default=None, max_length=500)
    clear_api_key: bool = False
    spend_limit_usd: float | None = Field(default=None, ge=0, le=100000)
    settings: dict | None = None
    enabled: bool | None = None


def _validate(a: Agent) -> None:
    if a.provider not in catalog.PROVIDERS:
        raise invalid("unknown provider")
    if a.provider == "openai_compatible":
        a.base_url = _check_base_url(a.base_url)
    else:
        a.base_url = None
    if a.provider == "mock" and a.model not in {m["id"] for m in catalog.CURATED["mock"]}:
        raise invalid("unknown mock model")


@router.get("/projects/{project_id}/agents")
def list_agents(project_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pr, _ = get_project(db, p, project_id, "admin")
    return [agent_json(db, a) for a in db.scalars(select(Agent).where(Agent.project_id == pr.id, Agent.archived_at.is_(None)).order_by(Agent.created_at))]


@router.post("/projects/{project_id}/agents", status_code=201)
def create_agent(project_id: uuid.UUID, body: AgentBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pr, _ = get_project(db, p, project_id, "admin")
    if body.role not in AGENT_ROLES:
        raise invalid("role must be annotator, reviewer or adjudicator")
    settings, errs = catalog.clean_settings(body.role, body.settings)
    if errs:
        raise invalid("some settings are invalid", {"errors": errs})
    # the agent acts through its own user: it can hold a project role and be assigned work, but cannot sign in
    # (the address is in the reserved .invalid domain and sign-in refuses agent users)
    user = User(id=uuid.uuid4(), email=f"agent-{uuid.uuid4().hex[:12]}@agents.invalid", display_name=body.name.strip(), is_agent=True)
    db.add(user)
    db.add(OrgMembership(org_id=pr.org_id, user_id=user.id, role="member"))
    db.add(ProjectMembership(project_id=pr.id, user_id=user.id, role=body.role))
    a = Agent(id=uuid.uuid4(), project_id=pr.id, user_id=user.id, role=body.role, name=body.name.strip(), provider=body.provider, model=body.model.strip(),
              base_url=body.base_url, spend_limit_usd=body.spend_limit_usd, spent_usd=0.0, settings=settings, enabled=True, created_by=p.id)
    _validate(a)
    if body.api_key and body.api_key.strip() and a.provider != "mock":
        a.api_key_enc, a.api_key_hint = vault.seal(body.api_key)
    db.add(a)
    db.flush()
    audit(db, actor(p), "agent.created", "agent", a.id, project_id=pr.id,
          data={"name": a.name, "role": a.role, "provider": a.provider, "model": a.model, "own_key": a.api_key_enc is not None,
                "spend_limit_usd": a.spend_limit_usd, "settings": settings})
    return agent_json(db, a)


@router.get("/agents/{agent_id}")
def get_agent(agent_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    a, _ = _get_agent(db, p, agent_id)
    return agent_json(db, a)


@router.patch("/agents/{agent_id}")
def update_agent(agent_id: uuid.UUID, body: AgentPatch, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    a, pr = _get_agent(db, p, agent_id)
    ch = body.model_dump(exclude_unset=True)
    changed = {}
    for k in ("name", "provider", "model", "base_url", "spend_limit_usd", "enabled"):
        if k in ch and ch[k] is not None and getattr(a, k) != ch[k]:
            changed[k] = {"from": getattr(a, k), "to": ch[k]}
            setattr(a, k, ch[k].strip() if isinstance(ch[k], str) else ch[k])
    if body.settings is not None:
        settings, errs = catalog.clean_settings(a.role, body.settings)
        if errs:
            raise invalid("some settings are invalid", {"errors": errs})
        if settings != a.settings:
            changed["settings"] = {"from": a.settings, "to": settings}
            a.settings = settings
    _validate(a)
    if "provider" in changed and not (body.api_key or "").strip():
        if a.api_key_enc is not None:
            changed["api_key"] = "cleared (the provider changed)"
        a.api_key_enc = a.api_key_hint = None      # a key for one provider is never sent to another
    if body.clear_api_key and a.api_key_enc is not None:
        a.api_key_enc = a.api_key_hint = None
        changed["api_key"] = "cleared"
    if body.api_key and body.api_key.strip() and a.provider != "mock":
        a.api_key_enc, a.api_key_hint = vault.seal(body.api_key)
        changed["api_key"] = "replaced"
    if "name" in changed:
        db.get(User, a.user_id).display_name = a.name
    if changed:
        audit(db, actor(p), "agent.updated", "agent", a.id, project_id=pr.id, data={"changes": changed})
    db.flush()
    return agent_json(db, a)


@router.delete("/agents/{agent_id}", status_code=204)
def delete_agent(agent_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """Archive: the agent disappears from pickers and can no longer run; its past work and its log stay."""
    a, pr = _get_agent(db, p, agent_id)
    n = _open_work(db, a)
    if n:
        raise conflict(f"this agent is still assigned to {n} unfinished episode(s); reassign them first", "agent_has_open_work")
    a.archived_at, a.enabled, a.api_key_enc, a.api_key_hint = datetime.now(timezone.utc), False, None, None
    for m in db.scalars(select(ProjectMembership).where(ProjectMembership.user_id == a.user_id)):
        db.delete(m)
    db.get(User, a.user_id).is_active = False
    audit(db, actor(p), "agent.archived", "agent", a.id, project_id=pr.id, data={"name": a.name})


@router.post("/agents/{agent_id}/test")
def test_agent(agent_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """One tiny call (no video) to check the key, the model name and structured output. It is billed like any call
    (a fraction of a cent) and counts towards the spend limit."""
    a, pr = _get_agent(db, p, agent_id)
    run = AgentRun(id=uuid.uuid4(), agent_id=a.id, project_id=pr.id, role="test", status="running", attempts=1, provider=a.provider, model=a.model,
                   started_at=datetime.now(timezone.utc))
    run.trigger_id = str(run.id)
    db.add(run)
    db.commit()
    ctx = agent_svc.service.RunCtx(a, run.id, None, 1)
    ctx.settings["max_output_tokens"] = min(int(ctx.settings["max_output_tokens"]), 2000)
    t0 = time.monotonic()
    try:
        out = ctx.ask("test", "You are checking that an API connection works.", {"instruction": 'Reply with {"ok": true}.'}, [],
                      {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False})
        ok, code, msg = True, None, f"Connection works: {a.model} answered in {time.monotonic() - t0:.1f}s."
        if out.get("ok") is not True:
            msg += " (It answered, but not with the expected JSON; structured output may be unreliable with this model.)"
    except agent_svc.AgentStop as e:
        ok, code, msg = False, e.code, e.message
    except agent_svc.Transient as e:
        ok, code, msg = False, e.code, e.message
    agent_svc.service._finish(run.id, "succeeded" if ok else "failed", code=code, error=None if ok else msg, summary=msg)
    ctx.log("agent.test", msg, level="info" if ok else "error", code=code, requested_by=str(p.id))
    db.expire_all()
    r = db.get(AgentRun, run.id)
    return {"ok": ok, "code": code, "message": msg, "cost_usd": r.cost_usd, "model_version": ctx.model_version, "agent": agent_json(db, db.get(Agent, a.id))}


# ----------------------------------------------------------------------------- runs & activity log
def run_json(r: AgentRun, agents: dict, episodes: dict) -> dict:
    a, ep = agents.get(r.agent_id), episodes.get(r.episode_id)
    return {"id": str(r.id), "agent": {"id": str(r.agent_id), "name": a.name if a else "?", "role": a.role if a else None}, "role": r.role,
            "episode": {"id": str(ep.id), "name": ep.name, "state": ep.state, "batch_id": str(ep.batch_id)} if ep else None,
            "status": r.status, "attempts": r.attempts, "error_code": r.error_code, "error": r.error, "summary": r.summary, "provider": r.provider,
            "model": r.model, "model_calls": r.model_calls, "input_tokens": r.input_tokens, "output_tokens": r.output_tokens,
            "cost_usd": round(r.cost_usd, 6), "result": r.result, "created_at": r.created_at, "started_at": r.started_at, "finished_at": r.finished_at}


def _lookups(db: Session, rows) -> tuple[dict, dict]:
    aids, eids = {r.agent_id for r in rows} or {uuid.uuid4()}, {r.episode_id for r in rows if r.episode_id} or {uuid.uuid4()}
    return ({a.id: a for a in db.scalars(select(Agent).where(Agent.id.in_(aids)))},
            {e.id: e for e in db.scalars(select(Episode).where(Episode.id.in_(eids)))})


@router.get("/projects/{project_id}/agent-runs")
def list_runs(project_id: uuid.UUID, agent_id: uuid.UUID | None = None, episode_id: uuid.UUID | None = None, batch_id: uuid.UUID | None = None,
              status: str | None = None, q: str | None = None, limit: int = 100, before: datetime | None = None,
              p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    pr, _ = get_project(db, p, project_id, "admin")
    qy = select(AgentRun).where(AgentRun.project_id == pr.id)
    if agent_id:
        qy = qy.where(AgentRun.agent_id == agent_id)
    if episode_id:
        qy = qy.where(AgentRun.episode_id == episode_id)
    if batch_id:
        qy = qy.where(AgentRun.batch_id == batch_id)
    if status == "problem":
        qy = qy.where(AgentRun.status.in_(("failed", "needs_human")))
    elif status == "active":
        qy = qy.where(AgentRun.status.in_(("queued", "running", "retrying")))
    elif status:
        qy = qy.where(AgentRun.status == status)
    if q and q.strip():
        like = f"%{q.strip()}%"
        ep_ids = select(Episode.id).where(Episode.project_id == pr.id, Episode.name.ilike(like))
        qy = qy.where(or_(AgentRun.error.ilike(like), AgentRun.summary.ilike(like), AgentRun.error_code.ilike(like), AgentRun.model.ilike(like),
                          AgentRun.episode_id.in_(ep_ids)))
    if before:
        qy = qy.where(AgentRun.created_at < before)
    rows = list(db.scalars(qy.order_by(AgentRun.created_at.desc()).limit(min(max(limit, 1), 500))))
    agents, eps = _lookups(db, rows)
    return [run_json(r, agents, eps) for r in rows]


def event_json(e: AgentEvent, agents: dict, episodes: dict) -> dict:
    a, ep = agents.get(e.agent_id), episodes.get(e.episode_id)
    return {"seq": e.seq, "at": e.at, "level": e.level, "kind": e.kind, "message": e.message, "data": e.data, "run_id": str(e.run_id) if e.run_id else None,
            "agent": {"id": str(e.agent_id), "name": a.name if a else "?", "role": a.role if a else None},
            "episode": {"id": str(ep.id), "name": ep.name} if ep else None}


@router.get("/projects/{project_id}/agent-events")
def list_events(project_id: uuid.UUID, q: str | None = None, level: str | None = None, kind: str | None = None, agent_id: uuid.UUID | None = None,
                episode_id: uuid.UUID | None = None, run_id: uuid.UUID | None = None, before_seq: int | None = None, limit: int = 200,
                p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """The activity log. `q` searches the message, the event kind, the logged details (prompt, model output, errors) and episode names."""
    pr, _ = get_project(db, p, project_id, "admin")
    qy = select(AgentEvent).where(AgentEvent.project_id == pr.id)
    if level == "problem":
        qy = qy.where(AgentEvent.level.in_(("warning", "error")))
    elif level:
        qy = qy.where(AgentEvent.level == level)
    if kind:
        qy = qy.where(AgentEvent.kind.like(kind + "%"))
    if agent_id:
        qy = qy.where(AgentEvent.agent_id == agent_id)
    if episode_id:
        qy = qy.where(AgentEvent.episode_id == episode_id)
    if run_id:
        qy = qy.where(AgentEvent.run_id == run_id)
    if q and q.strip():
        like = f"%{q.strip()}%"
        ep_ids = select(Episode.id).where(Episode.project_id == pr.id, Episode.name.ilike(like))
        qy = qy.where(or_(AgentEvent.message.ilike(like), AgentEvent.kind.ilike(like), cast(AgentEvent.data, String).ilike(like),
                          AgentEvent.episode_id.in_(ep_ids)))
    if before_seq:
        qy = qy.where(AgentEvent.seq < before_seq)
    rows = list(db.scalars(qy.order_by(AgentEvent.seq.desc()).limit(min(max(limit, 1), 500))))
    agents, eps = _lookups(db, rows)
    return [event_json(e, agents, eps) for e in rows]


@router.get("/agent-runs/{run_id}")
def get_run(run_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    r = db.get(AgentRun, run_id)
    if r is None:
        raise not_found("run")
    get_project(db, p, r.project_id, "admin")
    agents, eps = _lookups(db, [r])
    events = list(db.scalars(select(AgentEvent).where(AgentEvent.run_id == r.id).order_by(AgentEvent.seq)))
    return {**run_json(r, agents, eps), "events": [event_json(e, agents, eps) for e in events]}


@router.get("/episodes/{episode_id}/agent-work")
def episode_agent_work(episode_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """What AI agents did on one episode, in order: a summary for the episode page (admins and adjudicators).
    Prompts and model answers are not included here; those stay in the agent log, which only project admins can open."""
    ep, caps = get_episode(db, p, episode_id, "admin", "adjudicate")
    rows = list(db.scalars(select(AgentRun).where(AgentRun.episode_id == ep.id).order_by(AgentRun.created_at)))
    agents, eps = _lookups(db, rows)
    notes: dict = {}
    for e in db.scalars(select(AgentEvent).where(AgentEvent.episode_id == ep.id, AgentEvent.kind.in_(("preannotation.kept", "frames.sampled", "validation.failed", "output.adjusted")))
                        .order_by(AgentEvent.seq)):
        notes.setdefault(e.run_id, []).append({"kind": e.kind, "level": e.level, "message": e.message})
    steps = [{**{k: v for k, v in run_json(r, agents, eps).items() if k != "episode"}, "notes": notes.get(r.id, [])} for r in rows]
    return {"steps": steps, "total_cost_usd": round(sum(r.cost_usd for r in rows), 6), "can_open_log": "admin" in caps, "project_id": str(ep.project_id)}


@router.post("/agent-runs/{run_id}/retry", status_code=202)
def retry_run(run_id: uuid.UUID, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """Queue the same work again (after fixing the cause: a key, a limit, a setting)."""
    r = db.get(AgentRun, run_id)
    if r is None or r.episode_id is None:
        raise not_found("run")
    get_project(db, p, r.project_id, "admin")
    if r.status not in AGENT_RUN_FINAL:
        raise conflict("this run is still in progress")
    ep = db.execute(select(Episode).where(Episode.id == r.episode_id).with_for_update()).scalar_one()
    new = agent_svc.kick(db, ep, "retried by an admin")
    if new is None:
        raise conflict(f"there is nothing for an agent to do on this episode right now (it is '{ep.state}')", "nothing_to_do")
    audit(db, actor(p), "agent.run_retried", "agent_run", new.id, episode=ep, data={"previous_run_id": str(r.id)})
    return {"run_id": str(new.id)}


__all__ = ["router", "emit"]
