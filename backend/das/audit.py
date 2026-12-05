"""Audit trail + transactional outbox helpers. Both write in the caller's transaction."""
import uuid
from dataclasses import dataclass

from sqlalchemy.orm import Session

from .models import AuditEvent, Episode, OutboxEvent

SUBJECTS = [
    "episode.ingested", "media.transcode.requested", "media.transcode.completed",
    "annotation.submitted", "review.requested", "review.completed",
    "adjudication.requested", "adjudication.completed",
    "batch.qa.requested", "batch.qa.completed", "export.requested", "export.completed",
    "agent.work.requested",
]


@dataclass
class Actor:
    type: str  # user | system | machine
    id: uuid.UUID | None = None

    @staticmethod
    def system() -> "Actor":
        return Actor("system", None)


def audit(db: Session, actor: Actor, action: str, entity_type: str, entity_id=None, *, org_id=None,
          project_id=None, episode: Episode | None = None, batch_id=None, rationale: str | None = None,
          data: dict | None = None) -> AuditEvent:
    ev = AuditEvent(
        actor_type=actor.type, actor_id=actor.id, action=action, entity_type=entity_type, entity_id=entity_id,
        org_id=org_id, project_id=project_id or (episode.project_id if episode else None),
        episode_id=episode.id if episode else None, batch_id=batch_id or (episode.batch_id if episode else None),
        rationale=rationale, data=data or {}, correlation_id=episode.correlation_id if episode else None)
    db.add(ev)
    return ev


def emit(db: Session, subject: str, payload: dict, correlation_id: str | None = None) -> OutboxEvent:
    assert subject in SUBJECTS, f"unknown subject {subject}"
    ev = OutboxEvent(id=uuid.uuid4(), subject=subject, payload=payload, correlation_id=correlation_id)
    db.add(ev)
    return ev
