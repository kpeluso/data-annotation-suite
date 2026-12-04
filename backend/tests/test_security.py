"""Authentication, authorization and immutability guarantees."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from das import cli
from das.db import session_scope
from das.models import AuditEvent, AuthSession, MagicLinkToken
from das.security import hash_token
from tests.conftest import Session
from tests.helpers import annotate, blind, final, make_episode, new_batch, wait_state

PROTECTED = ["/api/auth/me", "/api/me/queue", "/api/reports/batches", f"/api/projects/{uuid.uuid4()}", f"/api/episodes/{uuid.uuid4()}",
             f"/api/batches/{uuid.uuid4()}/dashboard", f"/api/episodes/{uuid.uuid4()}/streams/{uuid.uuid4()}/hls/master.m3u8",
             f"/api/exports/{uuid.uuid4()}/download"]


def test_unauthenticated_access_is_denied(world):
    anon = Session(world["app"])
    for url in PROTECTED:
        assert anon.c.get(url).status_code == 401, url
    assert anon.c.post(f"/api/batches/{uuid.uuid4()}/qa/run").status_code == 401
    anon.c.cookies.set("das_session", "not-a-jwt")
    assert anon.c.get("/api/auth/me").status_code == 401


def test_magic_link_is_single_use_expiring_hashed_and_non_enumerating(world):
    app = world["app"]
    s = Session(app)
    known = s.c.post("/api/auth/request-link", json={"email": "annotator@acme.test"})
    unknown = s.c.post("/api/auth/request-link", json={"email": "nobody@nowhere.test"})
    assert known.status_code == unknown.status_code == 202 and known.json() == unknown.json()      # no account enumeration
    assert s.c.get("/api/dev/mailbox", params={"email": "nobody@nowhere.test"}).json() == []      # and no mail was sent
    token = s.magic_token("annotator@acme.test")
    with session_scope() as db:                                                                     # only the hash is stored
        rows = db.scalars(select(MagicLinkToken.token_hash)).all()
        assert hash_token(token) in rows and token not in rows
        assert db.execute(text("select count(*) from magic_link_tokens where token_hash = :t"), {"t": token}).scalar() == 0
    r = s.c.post("/api/auth/verify", json={"token": token})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert Session(app).c.post("/api/auth/verify", json={"token": token}).status_code == 400       # reuse fails
    # expired link fails
    s2 = Session(app)
    s2.c.post("/api/auth/request-link", json={"email": "reviewer@acme.test"})
    t2 = s2.magic_token("reviewer@acme.test")
    with session_scope() as db:
        db.execute(update(MagicLinkToken).where(MagicLinkToken.token_hash == hash_token(t2))
                   .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    assert s2.c.post("/api/auth/verify", json={"token": t2}).status_code == 400
    assert s2.c.post("/api/auth/verify", json={"token": "x" * 43}).status_code == 400              # guessed token


def test_logout_and_server_side_session_revocation(world):
    s = Session(world["app"], "annotator2@acme.test")
    jwt_cookie = s.c.cookies.get("das_session")
    assert s.c.get("/api/auth/me").status_code == 200
    assert s.c.post("/api/auth/logout").status_code == 204
    s.c.cookies.set("das_session", jwt_cookie)                 # replaying the old (still validly signed) JWT must fail
    assert s.c.get("/api/auth/me").status_code == 401
    with session_scope() as db:
        assert db.scalar(select(AuthSession.revoked_at).order_by(AuthSession.created_at.desc())) is not None


def test_login_rate_limit(world, monkeypatch):
    from das.config import get_settings
    monkeypatch.setattr(get_settings(), "rl_login_per_email_per_hour", 2)
    s = Session(world["app"])
    for _ in range(4):
        assert s.c.post("/api/auth/request-link", json={"email": "customer@acme.test"}).status_code == 202   # same answer when throttled
    assert len(s.c.get("/api/dev/mailbox", params={"email": "customer@acme.test"}).json()) <= 3              # invite + 2 logins, not 4
    monkeypatch.setattr(get_settings(), "rl_login_per_ip_per_hour", 0)
    assert s.c.post("/api/auth/request-link", json={"email": "customer@acme.test"}).status_code == 429


def test_cross_origin_state_change_is_refused(world):
    r = world["owner"].c.post("/api/auth/logout", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and r.json()["code"] == "bad_origin"


def test_cross_tenant_isolation_including_media_urls(world):
    """A user of another organization cannot read anything by guessing ids/URLs - everything is 404."""
    w = world
    bid = new_batch(w, "Isolation batch")["id"]
    ep = make_episode(w, bid, "iso-ep", cameras=("front",), telemetry=False)
    st = w["owner"].get(f"/api/episodes/{ep}")["streams"][0]
    cli.bootstrap("mallory@other.test", "Other Org")
    mallory = Session(w["app"], "mallory@other.test")
    assert mallory.get("/api/auth/me")["projects"] == []
    for url in (f"/api/projects/{w['project_id']}", f"/api/batches/{bid}", f"/api/batches/{bid}/episodes", f"/api/batches/{bid}/dashboard",
                f"/api/episodes/{ep}", f"/api/episodes/{ep}/annotation", f"/api/episodes/{ep}/telemetry", st["hls_url"],
                st["hls_url"].replace("master.m3u8", "240p/seg_00000.ts"), st["poster_url"], f"/api/projects/{w['project_id']}/audit",
                f"/api/orgs/{w['org_id']}/members"):
        assert mallory.c.get(url).status_code == 404, url
    assert mallory.c.post(f"/api/orgs/{w['org_id']}/invitations", json={"email": "x@y.test"}).status_code == 404
    assert mallory.c.post(f"/api/episodes/{ep}/assign", json={"annotator_id": mallory.user["id"]}).status_code == 404
    # path traversal / arbitrary keys through the media gateway are rejected
    base = st["hls_url"].rsplit("/", 1)[0]
    for bad in ("../../original/x.mp4", "..%2F..%2Foriginal", "240p/../../../x", "master.m3u8.bak"):
        assert w["owner"].c.get(f"{base}/{bad}").status_code == 404, bad
    # the bucket itself is private: unauthenticated object access is refused by MinIO
    import httpx
    from das.config import get_settings
    s = get_settings()
    assert httpx.get(f"{s.s3_endpoint_url}/{s.s3_bucket}/projects/{w['project_id']}/episodes/{ep}/derived/{st['id']}/master.m3u8").status_code == 403


def test_role_permissions_within_a_project(world):
    w = world
    bid = new_batch(w, "RBAC batch")["id"]
    ep = make_episode(w, bid, "rbac-ep", cameras=("front",), telemetry=False)
    annot, annot2, reviewer, reviewer2, adjud, customer, owner = (w[k] for k in ("annotator", "annotator2", "reviewer", "reviewer2", "adjudicator", "customer", "owner"))
    # non-admins cannot administer
    for s in (annot, reviewer, adjud, customer):
        assert s.c.post(f"/api/projects/{w['project_id']}/batches", json={"name": "x", "task_definition_id": w["task"]["id"]}).status_code == 403
        assert s.c.get(f"/api/projects/{w['project_id']}/members").status_code == 403
        assert s.c.post(f"/api/batches/{bid}/qa/run").status_code == 403
        assert s.c.get(f"/api/projects/{w['project_id']}/audit").status_code == 403
    assert annot.c.post(f"/api/orgs/{w['org_id']}/invitations", json={"email": "x@y.test"}).status_code == 403
    # unassigned annotators/reviewers do not even see the episode
    assert annot.c.get(f"/api/episodes/{ep}").status_code == 404
    owner.post(f"/api/episodes/{ep}/assign", {"annotator_id": annot.user["id"], "reviewer_id": reviewer.user["id"]})
    assert annot2.c.get(f"/api/episodes/{ep}").status_code == 404
    assert annot2.c.post(f"/api/episodes/{ep}/annotation/start").status_code == 404
    assert reviewer.c.post(f"/api/episodes/{ep}/annotation/start").status_code == 403           # reviewer cannot annotate
    assert owner.c.post(f"/api/episodes/{ep}/annotation/start").status_code == 403              # nor can an admin who is not the assignee
    # a user who annotated can never be made the reviewer (independence)
    annotate(w, ep)
    assert owner.c.post(f"/api/episodes/{ep}/assign", json={"reviewer_id": annot.user["id"]}).status_code == 422
    assert annot.c.get(f"/api/episodes/{ep}/review").status_code == 403
    assert reviewer2.c.post(f"/api/episodes/{ep}/review/blind", json={"payload": {}}).status_code == 404   # not their assignment
    # the UI cannot set workflow state: there is no such endpoint, and annotators cannot resubmit after submission
    assert annot.c.put(f"/api/episodes/{ep}/annotation/draft", json={"payload": {}, "base_seq": 1}).status_code == 409
    assert annot.c.post(f"/api/episodes/{ep}/annotation/submit").status_code == 409
    assert owner.c.patch(f"/api/episodes/{ep}", json={"state": "accepted"}).status_code == 405
    # reviewer cannot adjudicate; adjudicator cannot review
    blind(w, ep, labels={"outcome": "partial", "usable": True})
    final(w, ep)
    wait_state(owner, ep, "adjudication")
    assert reviewer.c.post(f"/api/episodes/{ep}/adjudication/resolve", json={"decision": "accept_annotator", "rationale": "because I said so"}).status_code == 403
    assert customer.c.get(f"/api/episodes/{ep}").status_code == 404                              # not accepted / not shared
    assert adjud.post(f"/api/episodes/{ep}/adjudication/resolve", {"decision": "indeterminate", "rationale": "Video is too dark to tell."})["state"] == "indeterminate"


def test_submitted_work_and_audit_are_immutable_in_the_database(world):
    """Even code with direct database access cannot rewrite history (triggers)."""
    for stmt in ("UPDATE annotation_revisions SET payload = '{}'::jsonb WHERE status = 'submitted'",
                 "DELETE FROM annotation_revisions WHERE status = 'submitted'",
                 "UPDATE review_submissions SET verdict = 'approve'", "DELETE FROM review_findings",
                 "UPDATE audit_events SET action = 'x'", "DELETE FROM audit_events", "DELETE FROM workflow_transitions",
                 "UPDATE adjudications SET rationale = 'changed' WHERE status = 'resolved'",
                 "UPDATE batch_quality_results SET metrics = '{}'::jsonb", "UPDATE qa_policy_versions SET definition = '{}'::jsonb"):
        with pytest.raises(DBAPIError), session_scope() as db:
            n = db.execute(text(stmt)).rowcount
            assert n > 0, f"statement matched no rows, test is vacuous: {stmt}"
    with session_scope() as db:
        assert db.scalar(select(AuditEvent.seq).order_by(AuditEvent.seq.desc())) > 50


def test_secrets_are_not_exposed(world):
    w = world
    integ = w["owner"].get(f"/api/projects/{w['project_id']}/integrations")
    blob = str(integ) + str(w["owner"].get("/api/auth/me")) + w["owner"].c.get("/readyz").text
    from das.config import get_settings
    s = get_settings()
    for secret in (s.s3_secret_key, s.session_secret, s.s3_access_key):
        assert secret not in blob
    assert w["owner"].c.put(f"/api/projects/{w['project_id']}/integrations/vlm", json={"enabled": True, "config": {"api_key": "sk-123"}}).status_code == 422
    assert integ["machine_reviewers"][2] == {"name": "vlm", "enabled": True, "available": False, "reason": "VLM_PROVIDER / VLM_API_KEY not configured"}
