"""The god flag: one account that can switch to any role's perspective, enforced server-side."""
from sqlalchemy import select

from das import cli
from das.db import session_scope
from das.models import AuditEvent
from tests.conftest import Session
from tests.helpers import annotate, blind, final, make_episode, new_batch, wait_state


def view(s, v, expect=200):
    r = s.c.put("/api/auth/perspective", json={"view_as": v})
    assert r.status_code == expect, r.text
    return r.json()


def test_only_gods_can_switch_and_the_switch_is_always_offered(world):
    pid = world["project_id"]
    assert view(world["owner"], "annotator", expect=403)["code"] == "forbidden"   # owner is not a god
    assert "god" not in world["owner"].get("/api/auth/me")

    cli.set_god("deity@acme.test")                       # unknown address: created, joined to the org as a member
    god = Session(world["app"], "deity@acme.test")
    me = god.get("/api/auth/me")
    assert me["user"]["is_god"] and me["god"]["view_as"] is None and me["projects"] == []      # real roles: none
    assert {p["value"] for p in me["god"]["perspectives"]} == {"org_owner", "org_admin", "project_admin", "annotator", "reviewer",
                                                              "adjudicator", "customer"}
    assert view(god, "nonsense", expect=422)

    seen = {}
    for v in ("org_owner", "org_admin", "project_admin", "annotator", "reviewer", "adjudicator", "customer"):
        me = view(god, v)
        assert me["god"]["view_as"] == v and len(me["god"]["perspectives"]) == 7, v       # toggle present in every view
        seen[v] = (me["orgs"][0]["role"], me["projects"][0]["roles"])
        assert god.get("/api/auth/me")["god"]["view_as"] == v                             # it sticks to the session
    assert seen == {"org_owner": ("owner", ["admin"]), "org_admin": ("admin", ["admin"]), "project_admin": ("member", ["admin"]),
                    "annotator": ("member", ["annotator"]), "reviewer": ("member", ["reviewer"]),
                    "adjudicator": ("member", ["adjudicator"]), "customer": ("member", ["customer"])}

    # the perspective is what the API enforces, not a cosmetic label
    view(god, "annotator")
    assert god.c.get(f"/api/projects/{pid}/members").status_code == 403
    assert god.c.get(f"/api/orgs/{world['org_id']}/members").status_code == 403
    view(god, "project_admin")
    assert god.c.get(f"/api/projects/{pid}/members").status_code == 200
    assert god.c.get(f"/api/orgs/{world['org_id']}/members").status_code == 403
    view(god, "org_admin")
    assert any(m["email"] == "deity@acme.test" and m["is_god"] for m in god.get(f"/api/projects/{pid}/members"))
    assert god.c.get(f"/api/orgs/{world['org_id']}/members").status_code == 200
    me = view(god, None)                                                                  # back to real roles
    assert me["projects"] == [] and me["god"]["view_as"] is None
    assert god.c.get(f"/api/projects/{pid}").status_code == 404

    with session_scope() as db:
        acts = list(db.scalars(select(AuditEvent.action).where(AuditEvent.entity_id == god.user["id"])))
    assert "god.granted" in acts and acts.count("god.perspective_changed") >= 9

    cli.set_god("deity@acme.test", on=False)                                              # revoking wins immediately
    assert view(god, "org_owner", expect=403)
    assert "god" not in god.get("/api/auth/me")


def test_a_god_can_annotate_review_and_adjudicate_the_same_episode(world):
    cli.set_god("zeus@acme.test")
    god = Session(world["app"], "zeus@acme.test")
    gid = god.user["id"]
    w = {**world, "annotator": god, "reviewer": god}
    view(god, "project_admin")
    b = new_batch(world, "god batch")
    ep = make_episode(world, b["id"], "god ep", cameras=("front",), telemetry=False)
    ep2 = make_episode(world, b["id"], "god ep 2", cameras=("front",), telemetry=False)

    # everyone else is still bound by the independence rule
    r = world["owner"].c.post(f"/api/episodes/{ep}/assign", json={"annotator_id": world["annotator"].user["id"],
                                                                  "reviewer_id": world["annotator"].user["id"]})
    assert r.status_code == 422 and r.json()["code"] == "reviewer_not_independent"
    for e in (ep, ep2):
        god.post(f"/api/episodes/{e}/assign", {"annotator_id": gid, "reviewer_id": gid})          # a god may be both

    assert god.get("/api/me/queue")["annotate"] == []                 # as an admin, the annotation queue is not shown
    view(god, "annotator")
    assert {e["id"] for e in god.get("/api/me/queue")["annotate"]} == {ep, ep2}
    annotate(w, ep)
    annotate(w, ep2)

    view(god, "reviewer")                                             # reviews their own annotation
    assert {e["id"] for e in god.get("/api/me/queue")["review"]} == {ep, ep2}
    assert god.get(f"/api/episodes/{ep}/annotation").get("blinded") is True      # blind pass still comes first
    blind(w, ep)
    final(w, ep, "approve")
    wait_state(world["owner"], ep, "episode_approved")

    blind(w, ep2, labels={"outcome": "failure", "usable": True})      # disagreement -> adjudication, which the god also decides
    final(w, ep2, "approve")
    wait_state(world["owner"], ep2, "adjudication")
    view(god, "adjudicator")
    assert [e["id"] for e in god.get("/api/me/queue")["adjudicate"]] == [ep2]
    god.post(f"/api/episodes/{ep2}/adjudication/resolve", {"decision": "accept_annotator", "rationale": "the annotation is correct as submitted"})

    with session_scope() as db:
        waived = [e.data["what"] for e in db.scalars(select(AuditEvent).where(AuditEvent.action == "independence.waived_for_god"))]
    assert waived.count("reviewed own annotation") == 2 and "adjudicated own annotation or review" in waived

    view(god, "customer")
    assert god.c.get(f"/api/batches/{b['id']}").status_code == 404    # unshared batches stay hidden from customers
