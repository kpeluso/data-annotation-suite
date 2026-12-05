"""Passwordless magic-link authentication (our own identity + sessions; Resend only delivers mail)."""
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .. import obs, ratelimit
from ..audit import Actor, audit
from ..config import get_settings
from ..db import get_db
from ..emailer import EmailNotConfigured, email_mode, send_email
from ..errors import ServiceError
from ..models import (PERSPECTIVES, AuthSession, DevMailbox, Invitation, MagicLinkToken, Organization, OrgMembership, Project,
                      ProjectMembership, User)
from ..security import hash_token, issue_session_jwt, new_token, normalize_email, session_expiry
from .deps import Principal, current_principal, org_role, project_roles

log = logging.getLogger("das.auth")
router = APIRouter(prefix="/api", tags=["auth"])
GENERIC = {"message": "If that address can sign in, a sign-in link has been sent. It expires in {m} minutes and works once."}


class LinkRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class VerifyRequest(BaseModel):
    token: str = Field(min_length=20, max_length=200)


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def issue_magic_link(db: Session, email: str, purpose: str, ip: str, invitation_id=None, ttl_minutes: int | None = None) -> str:
    """Create a single-use token (only its hash is stored) and return the URL to email."""
    s = get_settings()
    token = new_token()
    db.add(MagicLinkToken(token_hash=hash_token(token), email=email, purpose=purpose, invitation_id=invitation_id, requested_ip=ip,
                          expires_at=datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes or s.magic_link_ttl_minutes)))
    return f"{s.app_base_url.rstrip('/')}/auth/verify#token={token}"


def send_link_email(db: Session, email: str, url: str, minutes: int, invited_to: str | None = None) -> None:
    subject = f"You have been invited to {invited_to}" if invited_to else "Your sign-in link"
    intro = f"You have been invited to {invited_to} on the robotics data platform." if invited_to else "Use the link below to sign in to the robotics data platform."
    text = (f"{intro}\n\n{url}\n\nThe link expires in {minutes} minutes and can be used once. "
            "It only works from a device connected to the private network (Tailscale).\n"
            "If you did not request this, you can ignore this email.")
    send_email(db, email, subject, text)


@router.post("/auth/request-link", status_code=202)
def request_link(body: LinkRequest, request: Request, db: Session = Depends(get_db, scope="function")):
    """Always answers the same way, whether or not the address is known (no account enumeration)."""
    s = get_settings()
    email, ip = normalize_email(body.email), client_ip(request)
    generic = {"message": GENERIC["message"].format(m=s.magic_link_ttl_minutes)}
    if not ratelimit.hit(f"login:ip:{ip}", s.rl_login_per_ip_per_hour, 3600):
        obs.AUTH_EVENTS.labels("link_rate_limited").inc()
        raise ServiceError(429, "rate_limited", "too many sign-in requests; try again later")
    if not ratelimit.hit(f"login:email:{email}", s.rl_login_per_email_per_hour, 3600):
        obs.AUTH_EVENTS.labels("link_rate_limited").inc()
        return generic  # same response: do not reveal that this address is being throttled
    user = db.scalar(select(User).where(User.email == email))
    now = datetime.now(timezone.utc)
    invite = db.scalar(select(Invitation).where(Invitation.email == email, Invitation.accepted_at.is_(None),
                                                Invitation.revoked_at.is_(None), Invitation.expires_at > now))
    if user is not None and user.is_agent:   # AI agents never sign in
        return generic
    if (user is None or not user.is_active) and invite is None:
        obs.AUTH_EVENTS.labels("link_unknown_email").inc()
        return generic
    url = issue_magic_link(db, email, "login" if user else "invite", ip, invite.id if (invite and not user) else None)
    try:
        send_link_email(db, email, url, s.magic_link_ttl_minutes)
    except EmailNotConfigured:
        log.error("magic link requested but email delivery is not configured (set RESEND_API_KEY and EMAIL_FROM)")
        raise ServiceError(503, "email_not_configured", "sign-in email cannot be sent: email delivery is not configured on the server")
    except RuntimeError:
        raise ServiceError(502, "email_failed", "the sign-in email could not be sent; try again shortly")
    obs.AUTH_EVENTS.labels("link_sent").inc()
    return generic


def accept_invitation(db: Session, inv: Invitation, user: User) -> None:
    if db.scalar(select(OrgMembership.id).where(OrgMembership.org_id == inv.org_id, OrgMembership.user_id == user.id)) is None:
        db.add(OrgMembership(org_id=inv.org_id, user_id=user.id, role=inv.org_role))
    if inv.project_id:
        have = set(db.scalars(select(ProjectMembership.role).where(ProjectMembership.project_id == inv.project_id, ProjectMembership.user_id == user.id)))
        for role in inv.project_roles or []:
            if role not in have:
                db.add(ProjectMembership(project_id=inv.project_id, user_id=user.id, role=role))
    inv.accepted_at = datetime.now(timezone.utc)
    audit(db, Actor("user", user.id), "invitation.accepted", "invitation", inv.id, org_id=inv.org_id, project_id=inv.project_id,
          data={"org_role": inv.org_role, "project_roles": inv.project_roles})


@router.post("/auth/verify")
def verify(body: VerifyRequest, request: Request, response: Response, db: Session = Depends(get_db, scope="function")):
    s = get_settings()
    ip = client_ip(request)
    if not ratelimit.hit(f"verify:ip:{ip}", s.rl_verify_per_ip_per_10min, 600):
        raise ServiceError(429, "rate_limited", "too many attempts; try again later")
    now = datetime.now(timezone.utc)
    # atomic single use: only one concurrent request can flip consumed_at
    row = db.execute(update(MagicLinkToken).where(MagicLinkToken.token_hash == hash_token(body.token), MagicLinkToken.consumed_at.is_(None),
                                                  MagicLinkToken.expires_at > now)
                     .values(consumed_at=now).returning(MagicLinkToken.email, MagicLinkToken.invitation_id)).first()
    if row is None:
        obs.AUTH_EVENTS.labels("verify_failed").inc()
        raise ServiceError(400, "invalid_link", "this sign-in link is invalid, expired or was already used. Request a new one.")
    email, invitation_id = row
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(email=email, display_name=email.split("@")[0])
        db.add(user)
        db.flush()
        audit(db, Actor("user", user.id), "user.created", "user", user.id, data={"via": "invitation"})
    if not user.is_active or user.is_agent:
        raise ServiceError(403, "disabled", "this account is disabled")
    for inv in db.scalars(select(Invitation).where(Invitation.email == email, Invitation.accepted_at.is_(None),
                                                   Invitation.revoked_at.is_(None), Invitation.expires_at > now)):
        accept_invitation(db, inv, user)
    user.last_login_at = now
    exp = session_expiry()
    sess = AuthSession(user_id=user.id, expires_at=exp, user_agent=(request.headers.get("user-agent") or "")[:300], ip=ip)
    db.add(sess)
    db.flush()
    response.set_cookie(s.session_cookie_name, issue_session_jwt(str(sess.id), str(user.id), exp), httponly=True, secure=s.cookie_secure,
                        samesite="lax", path="/", max_age=s.session_ttl_hours * 3600)
    audit(db, Actor("user", user.id), "auth.login", "user", user.id, data={"ip": ip})
    obs.AUTH_EVENTS.labels("login").inc()
    return {"user": user_json(user)}


@router.post("/auth/logout", status_code=204)
def logout(response: Response, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    sess = db.get(AuthSession, p.session_id)
    sess.revoked_at = datetime.now(timezone.utc)
    response.delete_cookie(get_settings().session_cookie_name, path="/")
    audit(db, Actor("user", p.id), "auth.logout", "user", p.id)


def user_json(u: User) -> dict:
    out = {"id": str(u.id), "email": u.email, "display_name": u.display_name}
    if u.is_agent:
        out["is_agent"] = True
    return out


PERSPECTIVE_LABELS = {"org_owner": "Organization owner", "org_admin": "Organization admin", "project_admin": "Project admin",
                      "annotator": "Annotator", "reviewer": "Reviewer", "adjudicator": "Adjudicator", "customer": "Customer"}


def me_json(db: Session, p: Principal) -> dict:
    orgs = [{"id": str(o.id), "name": o.name, "slug": o.slug, "role": org_role(db, p.id, o.id)}
            for o, m in db.execute(select(Organization, OrgMembership).join(OrgMembership, OrgMembership.org_id == Organization.id)
                                   .where(OrgMembership.user_id == p.id))]
    org_ids = [o["id"] for o in orgs]
    projects = []
    for pr in db.scalars(select(Project).where(Project.archived_at.is_(None)).order_by(Project.created_at)):
        roles = project_roles(db, p.id, pr)
        if roles:
            projects.append({"id": str(pr.id), "name": pr.name, "org_id": str(pr.org_id), "roles": sorted(roles)})
    out = {"user": {**user_json(p.user), "is_god": p.user.is_god}, "orgs": orgs, "projects": projects,
           "email_mode": email_mode() if org_ids else None}
    if p.user.is_god:  # the switch is offered in every perspective, so a god can always get back
        out["god"] = {"view_as": p.view_as, "perspectives": [{"value": k, "label": PERSPECTIVE_LABELS[k]} for k in PERSPECTIVES]}
    return out


@router.get("/auth/me")
def me(p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    return me_json(db, p)


class PerspectiveBody(BaseModel):
    view_as: str | None = None  # a PERSPECTIVES key, or null for "my real roles"


@router.put("/auth/perspective")
def set_perspective(body: PerspectiveBody, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    """Gods only. Depends on the god flag alone, never on the current perspective, so it cannot lock itself out."""
    if not p.user.is_god:
        raise ServiceError(403, "forbidden", "only a god can switch perspective")
    if body.view_as is not None and body.view_as not in PERSPECTIVES:
        raise ServiceError(422, "invalid", f"unknown perspective; choose one of: {', '.join(PERSPECTIVES)}")
    sess = db.get(AuthSession, p.session_id)
    if sess.view_as != body.view_as:
        audit(db, Actor("user", p.id), "god.perspective_changed", "user", p.id, data={"from": sess.view_as, "to": body.view_as})
        sess.view_as = body.view_as
    p.view_as = body.view_as
    db.info["perspective"] = (p.id, body.view_as) if body.view_as else None
    return me_json(db, p)


class ProfileUpdate(BaseModel):
    display_name: str = Field(min_length=1, max_length=200)


@router.patch("/auth/me")
def update_me(body: ProfileUpdate, p: Principal = Depends(current_principal), db: Session = Depends(get_db, scope="function")):
    p.user.display_name = body.display_name.strip()
    db.add(p.user)
    return {"user": user_json(p.user)}


@router.get("/dev/mailbox")
def dev_mailbox(email: str | None = None, db: Session = Depends(get_db, scope="function")):
    """Development convenience: read captured sign-in emails. Does not exist in production."""
    if get_settings().is_prod or email_mode() != "dev_mailbox":
        raise ServiceError(404, "not_found", "not found")
    q = select(DevMailbox).order_by(DevMailbox.created_at.desc()).limit(20)
    if email:
        q = q.where(DevMailbox.to_email == normalize_email(email))
    return [{"to": m.to_email, "subject": m.subject, "text": m.body_text, "at": m.created_at} for m in db.scalars(q)]
