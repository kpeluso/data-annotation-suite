"""Explicit, validated workflow transitions. This module is the ONLY code allowed to change
Episode.state / Batch.status; every change is recorded in workflow_transitions and the audit trail.

`actors` says who may trigger a transition:
  user   - a human action through the API (role checks happen in the API layer)
  system - the durable DBOS workflows (routing, validation, batch gate)
"""
from sqlalchemy import select
from sqlalchemy.orm import Session

from .audit import Actor, audit
from .models import Batch, Episode, WorkflowTransition
from .obs import EPISODE_TRANSITIONS as EPISODE_TRANSITIONS_METRIC


class TransitionError(Exception):
    pass


EPISODE_TRANSITIONS: dict[tuple[str, str], set[str]] = {
    ("ingested", "validating"): {"system"},
    ("validating", "ready"): {"system"},
    ("validating", "ingest_failed"): {"system"},
    ("ingest_failed", "ingested"): {"user"},          # retry after fixing/re-uploading media
    ("ready", "assigned"): {"user"},
    ("assigned", "ready"): {"user"},                  # unassign
    ("assigned", "annotating"): {"user"},
    ("annotating", "submitted"): {"user"},
    ("submitted", "independent_review"): {"system"},
    ("independent_review", "rework"): {"system"},
    ("independent_review", "adjudication"): {"system"},
    ("independent_review", "episode_approved"): {"system"},
    ("rework", "annotating"): {"user"},
    ("adjudication", "episode_approved"): {"user"},
    ("adjudication", "rework"): {"user"},
    ("adjudication", "indeterminate"): {"user"},
    ("episode_approved", "batch_qa"): {"system"},
    ("batch_qa", "episode_approved"): {"system", "user"},   # QA run superseded / withdrawn
    ("batch_qa", "accepted"): {"user", "system"},
    ("batch_qa", "rejected"): {"user", "system"},
    ("batch_qa", "rework"): {"user", "system"},
    ("accepted", "exported"): {"system"},
}
AGENT_STATES = ("assigned", "rework", "independent_review", "adjudication")   # states in which someone has work to do
EPISODE_STATES = sorted({s for pair in EPISODE_TRANSITIONS for s in pair} | {"indeterminate"})
# states in which the episode needs no further annotation/review work
EPISODE_RESOLVED = {"episode_approved", "indeterminate"}
EPISODE_TERMINAL = {"accepted", "rejected", "exported", "indeterminate"}

BATCH_TRANSITIONS: dict[tuple[str, str], set[str]] = {
    ("open", "batch_qa"): {"system"},
    ("rework", "batch_qa"): {"system"},
    ("batch_qa", "open"): {"user", "system"},
    ("batch_qa", "accepted"): {"user", "system"},
    ("batch_qa", "rejected"): {"user", "system"},
    ("batch_qa", "rework"): {"user", "system"},
    ("accepted", "exported"): {"system"},
}
BATCH_STATES = sorted({s for pair in BATCH_TRANSITIONS for s in pair})


def lock_episode(db: Session, episode_id) -> Episode:
    ep = db.execute(select(Episode).where(Episode.id == episode_id).with_for_update()).scalar_one_or_none()
    if ep is None:
        raise TransitionError("episode not found")
    return ep


def transition_episode(db: Session, ep: Episode, to_state: str, actor: Actor, reason: str = "",
                       context: dict | None = None) -> None:
    """Caller must hold the row lock (lock_episode) so concurrent transitions serialize."""
    allowed = EPISODE_TRANSITIONS.get((ep.state, to_state))
    actor_kind = "user" if actor.type == "user" else "system"
    if allowed is None:
        raise TransitionError(f"episode transition {ep.state} -> {to_state} is not allowed")
    if actor_kind not in allowed:
        raise TransitionError(f"{actor_kind} may not move an episode {ep.state} -> {to_state}")
    frm = ep.state
    ep.state = to_state
    EPISODE_TRANSITIONS_METRIC.labels(to_state).inc()
    if to_state == "rework":
        ep.rework_count += 1
    db.add(WorkflowTransition(entity_type="episode", entity_id=ep.id, from_state=frm, to_state=to_state,
                              actor_type=actor.type, actor_id=actor.id, reason=reason, context=context or {}))
    audit(db, actor, "episode.transition", "episode", ep.id, episode=ep, rationale=reason or None,
          data={"from": frm, "to": to_state, **(context or {})})
    if to_state in AGENT_STATES:   # if an AI agent is responsible for the next step, queue it
        from . import agents
        agents.kick(db, ep, f"episode became '{to_state}'")


def transition_batch(db: Session, batch: Batch, to_status: str, actor: Actor, reason: str = "",
                     context: dict | None = None) -> None:
    allowed = BATCH_TRANSITIONS.get((batch.status, to_status))
    actor_kind = "user" if actor.type == "user" else "system"
    if allowed is None or actor_kind not in allowed:
        raise TransitionError(f"batch transition {batch.status} -> {to_status} is not allowed for {actor_kind}")
    frm = batch.status
    batch.status = to_status
    db.add(WorkflowTransition(entity_type="batch", entity_id=batch.id, from_state=frm, to_state=to_status,
                              actor_type=actor.type, actor_id=actor.id, reason=reason, context=context or {}))
    audit(db, actor, "batch.transition", "batch", batch.id, project_id=batch.project_id, batch_id=batch.id,
          rationale=reason or None, data={"from": frm, "to": to_status, **(context or {})})
