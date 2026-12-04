"""Authentication + authorization for every request. All checks are server-side."""
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..errors import ServiceError, forbidden, not_found
from ..models import (Adjudication, AnnotationAssignment, AuthSession, Batch, Episode, OrgMembership, Project,
                      ProjectMembership, ReviewAssignment, User)
from ..security import decode_session_jwt


@dataclass
class Principal:
    user: User
    session_id: uuid.UUID

    @property
    def id(self) -> uuid.UUID:
        return self.user.id


def current_principal(request: Request, db: Session = Depends(get_db, scope="function")) -> Principal:
    token = request.cookies.get(get_settings().session_cookie_name)
    claims = decode_session_jwt(token) if token else None
    if not claims:
        raise ServiceError(401, "unauthenticated", "sign in to continue")
    try:
        sid = uuid.UUID(claims["sid"])
    except (KeyError, ValueError):
        raise ServiceError(401, "unauthenticated", "sign in to continue")
    sess = db.get(AuthSession, sid)
    now = datetime.now(timezone.utc)
    if sess is None or sess.revoked_at is not None or sess.expires_at <= now or str(sess.user_id) != claims.get("sub"):
        raise ServiceError(401, "unauthenticated", "your session has expired; sign in again")
    user = db.get(User, sess.user_id)
    if user is None or not user.is_active:
        raise ServiceError(401, "unauthenticated", "this account is disabled")
    request.state.user_id = str(user.id)
    return Principal(user, sid)


# ----------------------------------------------------------------------------- org / project scope
def org_role(db: Session, user_id, org_id) -> str | None:
    return db.scalar(select(OrgMembership.role).where(OrgMembership.org_id == org_id, OrgMembership.user_id == user_id))


def require_org_admin(db: Session, p: Principal, org_id) -> str:
    role = org_role(db, p.id, org_id)
    if role is None:
        raise not_found("organization")
    if role not in ("owner", "admin"):
        raise forbidden("organization admin rights are required")
    return role


def project_roles(db: Session, user_id, project: Project) -> set[str]:
    roles = set(db.scalars(select(ProjectMembership.role).where(ProjectMembership.project_id == project.id,
                                                                ProjectMembership.user_id == user_id)))
    if org_role(db, user_id, project.org_id) in ("owner", "admin"):
        roles.add("admin")
    return roles


def get_project(db: Session, p: Principal, project_id, *need: str) -> tuple[Project, set[str]]:
    """404 when the caller has no role at all in the project (ids are not confirmable by outsiders);
    403 when they are a member but lack the required role."""
    project = db.get(Project, project_id)
    roles = project_roles(db, p.id, project) if project else set()
    if project is None or not roles:
        raise not_found("project")
    if need and not roles & set(need):
        raise forbidden(f"this action requires one of the roles: {', '.join(need)}")
    return project, roles


def get_batch(db: Session, p: Principal, batch_id, *need: str) -> tuple[Batch, set[str]]:
    batch = db.get(Batch, batch_id)
    if batch is None:
        raise not_found("batch")
    try:
        _, roles = get_project(db, p, batch.project_id, *need)
    except ServiceError as e:
        if e.status == 404:
            raise not_found("batch")
        raise
    if roles == {"customer"} and not batch.shared_with_customers:
        raise not_found("batch")
    return batch, roles


CUSTOMER_VISIBLE_STATES = ("accepted", "exported")


def episode_caps(db: Session, user_id, ep: Episode) -> set[str]:
    """What the user may do with this episode: admin | annotate | review | adjudicate | customer."""
    project = db.get(Project, ep.project_id)
    roles = project_roles(db, user_id, project)
    caps = set()
    if "admin" in roles:
        caps.add("admin")
    if "annotator" in roles and db.scalar(select(AnnotationAssignment.id).where(
            AnnotationAssignment.episode_id == ep.id, AnnotationAssignment.annotator_id == user_id, AnnotationAssignment.status == "active")):
        caps.add("annotate")
    if "reviewer" in roles and db.scalar(select(ReviewAssignment.id).where(
            ReviewAssignment.episode_id == ep.id, ReviewAssignment.reviewer_id == user_id, ReviewAssignment.status != "cancelled")):
        caps.add("review")
    if "adjudicator" in roles and (ep.state == "adjudication" or db.scalar(select(Adjudication.id).where(
            Adjudication.episode_id == ep.id, Adjudication.adjudicator_id == user_id))):
        caps.add("adjudicate")
    if "customer" in roles and ep.state in CUSTOMER_VISIBLE_STATES:
        batch = db.get(Batch, ep.batch_id)
        if batch.shared_with_customers:
            caps.add("customer")
    return caps


def get_episode(db: Session, p: Principal, episode_id, *need: str, lock: bool = False) -> tuple[Episode, set[str]]:
    q = select(Episode).where(Episode.id == episode_id)
    ep = db.execute(q.with_for_update() if lock else q).scalar_one_or_none()
    caps = episode_caps(db, p.id, ep) if ep else set()
    if ep is None or not caps:
        raise not_found("episode")
    if need and not caps & set(need):
        raise forbidden("you do not have the required role on this episode")
    return ep, caps
