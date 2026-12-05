"""AI agents: who is responsible for an episode, starting a run, the spend guard and the activity log.

How the pieces fit
  - An agent is a row in `agents` plus its own `users` row (is_agent). It holds a project role like a person and is
    picked in the same assignment dialogs.
  - `kick()` is called whenever an episode enters a state in which somebody has work to do (and after assignment).
    If that somebody is an agent, it queues an AgentRun and emits `agent.work.requested` through the outbox.
  - The worker turns that event into a durable workflow (workflows.agent_work_workflow) which calls `execute()`.
  - `execute()` does the work by calling the SAME service functions the API uses for people (start_work / save_draft /
    submit, submit_blind / submit_final, resolve_adjudication), so validation, blind review, independence rules,
    immutability and auditing are identical.
  - Everything the agent does, and every reason it stops, is appended to `agent_events`.
"""
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import media, storage
from ..audit import Actor, audit, emit
from ..config import get_settings
from ..db import session_scope
from ..models import (AGENT_RUN_FINAL, Agent, AgentEvent, AgentRun, AnnotationAssignment, Episode, MediaAsset, MediaStream,
                      Project, ReviewAssignment)
from . import catalog, llm, vault

log = logging.getLogger("das.agents")
FRAME_TOKENS = 1600           # conservative per-frame estimate used only to reserve budget before a call
PREVIEW_CHARS = 6000


class AgentStop(Exception):
    """Ends a run for a reason that retrying will not fix. status: failed | needs_human | skipped."""

    def __init__(self, status: str, code: str, message: str, data: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.data = status, code, message, data or {}


class Transient(Exception):
    """A temporary provider problem: the workflow step is retried."""

    def __init__(self, code: str, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.code, self.message, self.retry_after = code, message, retry_after


# ----------------------------------------------------------------------------- lookups
def agent_for_user(db: Session, user_id, project_id=None) -> Agent | None:
    if user_id is None:
        return None
    q = select(Agent).where(Agent.user_id == user_id, Agent.archived_at.is_(None))
    if project_id is not None:
        q = q.where(Agent.project_id == project_id)
    return db.scalar(q)


def external_ai_allowed(project: Project) -> bool:
    """A project can forbid sending its media to outside model providers (settings.external_ai = false),
    e.g. when the data licence does not permit it. The mock provider is unaffected: it calls nothing."""
    return (project.settings or {}).get("external_ai") is not False


def responsible(db: Session, ep: Episode) -> tuple[str, Agent] | None:
    """The agent (if any) whose turn it is on this episode, with the role it acts in."""
    if ep.state in ("assigned", "rework", "annotating"):
        uid = db.scalar(select(AnnotationAssignment.annotator_id).where(AnnotationAssignment.episode_id == ep.id,
                                                                        AnnotationAssignment.status == "active"))
        role = "annotator"
    elif ep.state == "independent_review":
        uid = db.scalar(select(ReviewAssignment.reviewer_id).where(ReviewAssignment.episode_id == ep.id,
                                                                   ReviewAssignment.status.in_(("active", "blind_submitted")))
                        .order_by(ReviewAssignment.created_at.desc()))
        role = "reviewer"
    elif ep.state == "adjudication":
        uid, role = ep.adjudicator_id, "adjudicator"
    else:
        return None
    a = agent_for_user(db, uid, ep.project_id)
    return (role, a) if a is not None and a.role == role else None


def kick(db: Session, ep: Episode, reason: str = "") -> AgentRun | None:
    """Queue a run if an agent is responsible for the episode's current state. Safe to call repeatedly in one
    transaction (assignment + transition both call it): the second call for the same state is ignored."""
    db.flush()
    hit = responsible(db, ep)
    if hit is None:
        return None
    role, agent = hit
    seen = db.info.setdefault("agents_kicked", set())
    key = (ep.id, ep.state, agent.id)
    if key in seen:
        return None
    seen.add(key)
    # one run at a time per agent and episode (a second assignment change must not start a parallel run);
    # a run stuck for over 30 minutes no longer blocks
    busy = db.scalar(select(AgentRun.id).where(AgentRun.agent_id == agent.id, AgentRun.episode_id == ep.id, AgentRun.role == role,
                                               AgentRun.status.in_(("queued", "running", "retrying")),
                                               AgentRun.created_at > datetime.now(timezone.utc) - timedelta(minutes=30)))
    if busy is not None:
        return None
    run = AgentRun(id=uuid.uuid4(), agent_id=agent.id, project_id=ep.project_id, batch_id=ep.batch_id, episode_id=ep.id, role=role,
                   status="queued", provider=agent.provider, model=agent.model)
    run.trigger_id = str(run.id)
    db.add(run)
    db.add(AgentEvent(project_id=ep.project_id, agent_id=agent.id, run_id=run.id, episode_id=ep.id, kind="run.queued",
                      message=f"Queued: {agent.name} to {WORK[role]} “{ep.name}”" + (f" ({reason})" if reason else ""),
                      data={"episode_state": ep.state, "reason": reason}))
    emit(db, "agent.work.requested", {"episode_id": str(ep.id), "run_id": str(run.id)}, ep.correlation_id)
    return run


WORK = {"annotator": "annotate", "reviewer": "review", "adjudicator": "adjudicate"}


# ----------------------------------------------------------------------------- activity log
def log_event(agent_id, project_id, kind: str, message: str, *, level: str = "info", run_id=None, episode_id=None, data: dict | None = None) -> None:
    """Written in its own transaction so the log survives whatever happens to the work itself."""
    try:
        with session_scope() as db:
            db.add(AgentEvent(project_id=project_id, agent_id=agent_id, run_id=run_id, episode_id=episode_id, level=level, kind=kind,
                              message=message[:4000], data=data or {}))
    except Exception:  # the log must never take the pipeline down
        log.exception("could not write agent event %s", kind)


# ----------------------------------------------------------------------------- spend guard
def platform_spent(db: Session) -> float:
    """Total spent by every agent that uses a server-wide key (not its own)."""
    return float(db.scalar(select(func.coalesce(func.sum(Agent.spent_usd), 0.0)).where(Agent.api_key_enc.is_(None), Agent.provider != "mock")) or 0.0)


def _reserve(agent_id, run_id, estimate: float) -> None:
    with session_scope() as db:
        a = db.execute(select(Agent).where(Agent.id == agent_id).with_for_update()).scalar_one()
        held = float(db.scalar(select(func.coalesce(func.sum(AgentRun.reserved_usd), 0.0)).where(
            AgentRun.agent_id == agent_id, AgentRun.status.in_(("running", "retrying")), AgentRun.id != run_id)) or 0.0)
        if a.spent_usd + held + estimate > a.spend_limit_usd + 1e-9:
            raise AgentStop("failed", "spend_limit_reached",
                            f"Spend limit reached: this agent has used ${a.spent_usd:.2f} of its ${a.spend_limit_usd:.2f} limit and the next call could cost up to "
                            f"${estimate:.2f}. Raise the limit on the agent to continue.",
                            {"spent_usd": round(a.spent_usd, 4), "limit_usd": a.spend_limit_usd, "next_call_max_usd": round(estimate, 4)})
        if a.api_key_enc is None and a.provider != "mock":
            cap, total = get_settings().agent_platform_max_spend_usd, platform_spent(db)
            if total + estimate > cap + 1e-9:
                raise AgentStop("failed", "platform_spend_limit_reached",
                                f"The server-wide limit for agents using the shared key is reached (${total:.2f} of ${cap:.2f}). "
                                "Raise AGENT_PLATFORM_MAX_SPEND_USD on the server, or give this agent its own API key.",
                                {"platform_spent_usd": round(total, 4), "platform_limit_usd": cap})
        if run_id:
            db.get(AgentRun, run_id).reserved_usd = estimate


def _settle(agent_id, run_id, cost: float, inp: int, out: int, calls: int = 1) -> None:
    with session_scope() as db:
        a = db.execute(select(Agent).where(Agent.id == agent_id).with_for_update()).scalar_one()
        a.spent_usd = round(a.spent_usd + cost, 6)
        if run_id:
            r = db.get(AgentRun, run_id)
            r.reserved_usd = 0.0
            r.cost_usd = round(r.cost_usd + cost, 6)
            r.input_tokens += inp
            r.output_tokens += out
            r.model_calls += calls


# ----------------------------------------------------------------------------- run context
class RunCtx:
    """What a role implementation gets: the agent's configuration, logging, frames and a budgeted model call."""

    def __init__(self, agent: Agent, run_id, episode_id, attempt: int):
        self.agent_id, self.user_id, self.project_id, self.role = agent.id, agent.user_id, agent.project_id, agent.role
        self.name, self.provider, self.model, self.base_url = agent.name, agent.provider, agent.model, agent.base_url
        self.settings = catalog.effective_settings(agent.role, agent.settings)
        self.run_id, self.episode_id, self.attempt = run_id, episode_id, attempt
        self._key_enc = agent.api_key_enc
        self._work: str | None = None
        self._src: dict[str, tuple[str, float, float]] = {}
        self.model_version: str | None = None
        self.raw: dict = {}

    # -- logging
    def log(self, kind: str, message: str, level: str = "info", **data) -> None:
        log_event(self.agent_id, self.project_id, kind, message, level=level, run_id=self.run_id, episode_id=self.episode_id, data=data)

    # -- credentials
    def api_key(self) -> str:
        if self.provider == "mock":
            return ""
        if self._key_enc:
            try:
                return vault.unseal(self._key_enc)
            except vault.KeyUnreadable as e:
                raise AgentStop("failed", "api_key_unreadable", str(e))
        key = catalog.platform_key(self.provider)
        if not key and self.provider != "openai_compatible":
            raise AgentStop("failed", "no_api_key", f"No API key: this agent has no key of its own and the server has none for {catalog.PROVIDERS[self.provider]['label']}. "
                            "Edit the agent and enter a key.")
        return key

    # -- media
    def frames(self, times: list[float]) -> tuple[list[tuple[str, bytes]], list[dict]]:
        """JPEG frames at the given episode times, spread over the configured number of cameras."""
        with session_scope() as db:
            streams = [(s.camera, s.asset_id, s.start_offset_s or 0.0, s.duration_s or 0.0, str(s.id)) for s in db.scalars(
                select(MediaStream).where(MediaStream.episode_id == self.episode_id).order_by(MediaStream.position))][: int(self.settings["cameras"])]
            assets = {a.id: (a.object_key, a.filename) for a in db.scalars(select(MediaAsset).where(MediaAsset.id.in_([s[1] for s in streams] or [uuid.uuid4()])))}
        if not streams:
            raise AgentStop("failed", "no_video", "The episode has no video stream to look at.")
        out, refs, failed = [], [], 0
        for i, t in enumerate(sorted(times)):
            cam, asset_id, off, dur, sid = streams[i % len(streams)]
            if cam not in self._src:
                self._work = self._work or media.job_dir("agent-")
                key, fname = assets[asset_id]
                path = os.path.join(self._work, f"{sid}{os.path.splitext(fname)[1]}")
                storage.download_file(key, path)
                self._src[cam] = (path, off, dur)
            path, off, dur = self._src[cam]
            local = min(max(t - off, 0.0), max(dur - 0.25, 0.0))   # the very last instants of a file often cannot be decoded
            try:
                jpeg = media.extract_frame(path, local, max_width=int(self.settings["frame_width"]))
            except Exception:
                failed += 1
                continue
            out.append((f"camera={cam} t={t:.2f}s", jpeg))
            refs.append({"camera": cam, "t": round(t, 2)})
        if not out:
            raise AgentStop("failed", "no_frames", "No frame could be extracted from the episode video.")
        self.log("frames.sampled", f"Sampled {len(out)} frame(s) from {len({r['camera'] for r in refs})} camera(s)" + (f"; {failed} could not be extracted" if failed else ""),
                 level="warning" if failed else "info", frames=refs, width=int(self.settings["frame_width"]))
        return out, refs

    def close(self) -> None:
        if self._work:
            media.cleanup(self._work)
            self._work = None

    # -- the model
    def ask(self, step: str, system: str, user: dict, frames: list[tuple[str, bytes]], schema: dict, meta: dict | None = None) -> dict:
        """One budgeted, logged model call. Returns the parsed JSON answer."""
        import json
        user_text = json.dumps(user, sort_keys=True, default=str)
        max_out = int(self.settings["max_output_tokens"])
        (pin, pout), known = catalog.price_for(self.provider, self.model, self.settings)
        est_in = (len(system) + len(user_text) + len(json.dumps(schema))) // 3 + FRAME_TOKENS * len(frames)
        estimate = (est_in * pin + max_out * pout) / 1e6
        key = self.api_key()
        _reserve(self.agent_id, self.run_id, estimate)
        self.log("model.request", f"Asking {self.model} ({step}): {len(frames)} frame(s), about {est_in:,} input tokens",
                 step=step, provider=self.provider, model=self.model, frames=len(frames), estimated_input_tokens=est_in,
                 reserved_usd=round(estimate, 4), price_known=known, prompt=user_text[:PREVIEW_CHARS], system_prompt=system[:PREVIEW_CHARS])
        try:
            res = llm.complete(provider=self.provider, model=self.model, api_key=key, base_url=self.base_url, system=system, user_text=user_text,
                               frames=frames, schema=schema, max_tokens=max_out, meta={**(meta or {}), "task": (meta or {}).get("task", step)})
        except llm.LLMError as e:
            p = e.partial or {}
            cost = p.get("cost_usd")
            if cost is None:
                cost = (p.get("input_tokens", 0) * pin + p.get("output_tokens", 0) * pout) / 1e6
            _settle(self.agent_id, self.run_id, cost, p.get("input_tokens", 0), p.get("output_tokens", 0), calls=1 if p else 0)
            self.log("model.error", f"Model call failed ({step}): {e.message}", level="warning" if e.retryable else "error",
                     step=step, code=e.code, http_status=e.status, retryable=e.retryable, cost_usd=round(cost, 6))
            if e.retryable:
                raise Transient(e.code, e.message, e.retry_after)
            raise AgentStop("failed", e.code, e.message)
        cost = res.cost_usd if res.cost_usd is not None else (res.input_tokens * pin + res.output_tokens * pout) / 1e6
        _settle(self.agent_id, self.run_id, cost, res.input_tokens, res.output_tokens)
        self.model_version = res.model_version
        self.raw[step] = res.data
        for note in res.notes:
            self.log("model.note", note, level="warning", step=step)
        self.log("model.response", f"{self.model} answered ({step}) in {res.duration_ms / 1000:.1f}s: {res.input_tokens:,} in / {res.output_tokens:,} out tokens, ${cost:.4f}",
                 step=step, input_tokens=res.input_tokens, output_tokens=res.output_tokens, cost_usd=round(cost, 6), duration_ms=res.duration_ms,
                 model_version=res.model_version, cost_source="provider" if res.cost_usd is not None else ("price list" if known else "unknown price: counted at a high default"),
                 output=res.text[:PREVIEW_CHARS])
        return res.data

    def provenance(self, **extra) -> dict:
        return {"provider": self.provider, "model": self.model, "model_version": self.model_version, "rubric_version": "agent/1",
                "raw_output": self.raw, "inputs": {"agent_id": str(self.agent_id), "agent_name": self.name, "run_id": str(self.run_id), **extra}}


# ----------------------------------------------------------------------------- running
def _finish(run_id, status: str, *, code: str | None = None, error: str | None = None, summary: str = "", result: dict | None = None) -> None:
    with session_scope() as db:
        r = db.get(AgentRun, run_id)
        r.status, r.error_code, r.error, r.reserved_usd = status, code, error, 0.0
        r.summary = summary or r.summary
        r.result = result or r.result
        r.finished_at = datetime.now(timezone.utc)
        if status in ("failed", "needs_human") and r.episode_id:
            ep = db.get(Episode, r.episode_id)
            audit(db, Actor("user", db.get(Agent, r.agent_id).user_id), f"agent.run_{status}", "agent_run", r.id, episode=ep,
                  data={"role": r.role, "code": code, "reason": error})


def execute(episode_id: str, run_id: str) -> dict:
    """Do one queued run. Raises Transient for the workflow step to retry; every other outcome is recorded here."""
    from . import roles
    rid, eid = uuid.UUID(run_id), uuid.UUID(episode_id)
    with session_scope() as db:
        run = db.execute(select(AgentRun).where(AgentRun.id == rid).with_for_update()).scalar_one_or_none()
        if run is None:
            return {"status": "unknown_run"}
        if run.status in AGENT_RUN_FINAL:
            return {"status": "noop", "run_status": run.status}   # redelivered event
        agent = db.get(Agent, run.agent_id)
        ep = db.get(Episode, eid)
        project = db.get(Project, run.project_id)
        run.attempts += 1
        run.status = "running"
        run.started_at = run.started_at or datetime.now(timezone.utc)
        run.provider, run.model = agent.provider, agent.model
        attempt, role = run.attempts, run.role
        hit = responsible(db, ep)
        problem = None
        if agent.archived_at is not None or not agent.enabled:
            problem = AgentStop("failed", "agent_disabled", f"The agent “{agent.name}” is switched off. Enable it, or assign the episode to someone else.")
        elif hit is None or hit[1].id != agent.id or hit[0] != role:
            problem = AgentStop("skipped", "not_responsible", f"Nothing to do: the episode is in state '{ep.state}' and this agent is not (or no longer) "
                                f"the one to {WORK[role]} it.")
        elif agent.provider != "mock" and not external_ai_allowed(project):
            problem = AgentStop("failed", "external_ai_not_allowed", "This project does not allow its media to be sent to outside AI providers "
                                "(Project settings → External AI). Use a person, or change the setting if the data licence permits it.")
        db.expunge(agent)
    ctx = RunCtx(agent, rid, eid, attempt)
    ctx.log("run.started", f"{ctx.name} started to {WORK[role]} (attempt {attempt}) with {ctx.model}", attempt=attempt, provider=ctx.provider, model=ctx.model)
    t0 = time.monotonic()
    try:
        if problem:
            raise problem
        summary, result = roles.RUN[role](ctx)
        _finish(rid, "succeeded", summary=summary, result=result)
        ctx.log("run.succeeded", summary, seconds=round(time.monotonic() - t0, 1), **{k: v for k, v in result.items() if k != "output"})
        return {"status": "succeeded", "summary": summary}
    except AgentStop as e:
        _finish(rid, e.status, code=e.code, error=e.message, result=e.data)
        ctx.log(f"run.{e.status}", e.message, level={"failed": "error", "needs_human": "warning"}.get(e.status, "info"), code=e.code, **e.data)
        return {"status": e.status, "code": e.code, "reason": e.message}
    except Transient as e:
        with session_scope() as db:
            r = db.get(AgentRun, rid)
            r.status, r.error_code, r.error, r.reserved_usd = "retrying", e.code, e.message, 0.0
        ctx.log("run.retrying", f"Temporary problem, will retry: {e.message}", level="warning", code=e.code, attempt=attempt)
        if e.retry_after:
            time.sleep(min(float(e.retry_after), 30.0))
        raise
    except Exception as e:  # a bug or an unexpected infrastructure error: record it, do not loop
        log.exception("agent run %s crashed", run_id)
        msg = f"Internal error while running the agent: {type(e).__name__}: {str(e)[:300]}"
        _finish(rid, "failed", code="internal_error", error=msg)
        ctx.log("run.failed", msg, level="error", code="internal_error")
        return {"status": "failed", "code": "internal_error", "reason": msg}
    finally:
        ctx.close()


def give_up(run_id: str, error: str) -> dict:
    """Called by the workflow when the retries for a temporary problem are used up."""
    rid = uuid.UUID(run_id)
    with session_scope() as db:
        r = db.get(AgentRun, rid)
        if r is None or r.status in AGENT_RUN_FINAL:
            return {"status": "noop"}
        agent_id, project_id, episode_id, attempts = r.agent_id, r.project_id, r.episode_id, r.attempts
        reason = r.error or error
        code = r.error_code or "provider_unavailable"
    msg = f"Gave up after {attempts} attempt(s): {reason}"
    _finish(rid, "failed", code=code, error=msg)
    log_event(agent_id, project_id, "run.failed", msg, level="error", run_id=rid, episode_id=episode_id, data={"code": code, "attempts": attempts})
    return {"status": "failed", "code": code, "reason": msg}
