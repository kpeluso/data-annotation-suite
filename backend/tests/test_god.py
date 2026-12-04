"""The god flag: one account that can switch to any role's perspective, enforced server-side."""
from sqlalchemy import select

from das import cli
from das.db import session_scope
from das.models import AuditEvent
from tests.conftest import Session
from tests.helpers import annotate, blind, make_episode, new_batch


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


def test_a_god_can_do_the_work_of_each_role_but_not_review_their_own(world):
    cli.set_god("zeus@acme.test")
    god = Session(world["app"], "zeus@acme.test")
    gid = god.user["id"]
    view(god, "project_admin")
    b = new_batch(world, "god batch")
    ep = make_episode(world, b["id"], "god ep", cameras=("front",), telemetry=False)

    god.post(f"/api/episodes/{ep}/assign", {"annotator_id": gid, "reviewer_id": world["reviewer"].user["id"]})   # assigns self
    r = god.c.post(f"/api/episodes/{ep}/assign", json={"reviewer_id": gid})
    assert r.status_code == 422 and r.json()["code"] == "reviewer_not_independent"      # separation of duties holds

    assert god.get("/api/me/queue")["annotate"] == []                 # as an admin, the annotation queue is not shown
    view(god, "annotator")
    assert [e["id"] for e in god.get("/api/me/queue")["annotate"]] == [ep]
    annotate({**world, "annotator": god}, ep)
    assert god.c.post(f"/api/episodes/{ep}/review/blind", json={"payload": {"episode_labels": {}, "items": []}}).status_code in (403, 404)

    view(god, "adjudicator")                                          # no assignment needed: sees the adjudication queue
    assert god.get("/api/me/queue") == {"annotate": [], "review": [], "adjudicate": []}
    view(god, "customer")
    assert god.c.get(f"/api/batches/{b['id']}").status_code == 404    # unshared batches stay hidden from customers
    view(god, "reviewer")
    blind(world, ep)                                                  # the real reviewer is unaffected
