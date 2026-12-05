"""AI agents: set-up, the automated annotate -> review -> adjudicate pipeline, spend limits, failures and the activity log.
Everything runs against the built-in mock provider (no model is called), through the real worker and workflows."""
import json

import httpx
import pytest
from sqlalchemy import select

from das.agents import catalog, llm, roles, vault
from das.db import session_scope
from das.models import Agent, AnnotationRevision, ReviewSubmission, User
from tests.conftest import Session, wait_for
from tests.helpers import make_episode, new_batch, wait_state


def mk(w, role, model="mock/agree", name=None, **kw):
    return w["owner"].post(f"/api/projects/{w['project_id']}/agents",
                           {"name": name or f"{role} {model}", "role": role, "provider": "mock", "model": model, **kw})


def runs(w, **params):
    return w["owner"].get(f"/api/projects/{w['project_id']}/agent-runs", params=params)


def events(w, **params):
    return w["owner"].get(f"/api/projects/{w['project_id']}/agent-events", params=params)


def wait_run(w, ep, role, status, timeout=90):
    def f():
        rs = [r for r in runs(w, episode_id=ep) if r["role"] == role and r["status"] in ((status,) if isinstance(status, str) else status)]
        return rs[0] if rs else None
    return wait_for(f, timeout=timeout, what=f"{role} run {status} on {ep}")


@pytest.fixture(scope="module")
def trio(world):
    return {r: mk(world, r, name=f"Auto {r}") for r in ("annotator", "reviewer", "adjudicator")}


def test_setup_flow_offers_researched_defaults_and_agents_are_not_people(world, trio):
    owner, pid = world["owner"], world["project_id"]
    opt = owner.get(f"/api/projects/{pid}/agent-options")
    assert {p["key"] for p in opt["providers"]} == {"openrouter", "anthropic", "openai_compatible", "mock"}
    by_role = {r["role"]: r for r in opt["roles"]}
    assert by_role["annotator"]["model"] != by_role["reviewer"]["model"]          # reviewer defaults to a different model family
    assert all(r["spend_limit_usd"] == 5.0 for r in opt["roles"]) and by_role["adjudicator"]["settings"]["min_confidence"] == 0.6
    assert any(m["id"] == by_role["annotator"]["model"] and m["input_per_mtok"] > 0 for m in opt["models"]["openrouter"])
    assert opt["server"]["spend_cap_usd"] == 10.0 and opt["external_ai_allowed"] is True

    a = trio["annotator"]
    assert a["provider"] == "mock" and a["spent_usd"] == 0 and a["effective_settings"]["max_frames"] == 24 and not a["has_own_key"]
    members = owner.get(f"/api/projects/{pid}/members")
    m = next(x for x in members if x["id"] == a["user_id"])
    assert m["is_agent"] and m["roles"] == ["annotator"] and m["agent"]["model"] == "mock/agree"
    assert all(not x.get("is_agent") for x in owner.get(f"/api/orgs/{world['org_id']}/members"))    # not listed as organization members
    # an agent's role cannot be changed like a person's, and it can never sign in
    assert owner.c.put(f"/api/projects/{pid}/members/{a['user_id']}", json={"roles": ["admin"]}).status_code == 422
    assert owner.c.post("/api/auth/request-link", json={"email": m["email"]}).status_code == 202
    assert owner.get("/api/dev/mailbox", params={"email": m["email"]}) == []
    # only project admins see or manage agents
    for who in ("annotator", "reviewer", "adjudicator", "customer"):
        assert world[who].c.get(f"/api/projects/{pid}/agents").status_code == 403
        assert world[who].c.get(f"/api/projects/{pid}/agent-events").status_code == 403
    assert world["annotator"].c.post(f"/api/projects/{pid}/agents", json={"name": "x", "role": "annotator", "provider": "mock", "model": "mock/agree"}).status_code == 403
    assert owner.c.post(f"/api/projects/{pid}/agents", json={"name": "x", "role": "admin", "provider": "mock", "model": "mock/agree"}).status_code == 422
    assert owner.c.post(f"/api/projects/{pid}/agents", json={"name": "x", "role": "annotator", "provider": "mock", "model": "mock/agree",
                                                            "settings": {"max_frames": 9999}}).status_code == 422


def test_own_api_key_is_encrypted_and_never_returned(world):
    owner, pid = world["owner"], world["project_id"]
    secret = "sk-or-v1-THIS-IS-A-TEST-KEY-0123456789abcd"
    a = owner.post(f"/api/projects/{pid}/agents", {"name": "BYO", "role": "reviewer", "provider": "openrouter", "model": "anthropic/claude-sonnet-5.5",
                                                   "api_key": secret, "spend_limit_usd": 2})
    assert a["has_own_key"] and a["key_hint"] == "…abcd" and a["uses_server_key"] is False and a["price"] == {"input_per_mtok": 2.0, "output_per_mtok": 10.0, "known": True}
    assert secret not in json.dumps(a) and secret not in json.dumps(owner.get(f"/api/projects/{pid}/agents"))
    with session_scope() as db:
        row = db.get(Agent, a["id"])
        assert secret not in row.api_key_enc and vault.unseal(row.api_key_enc) == secret
    audit = owner.get(f"/api/projects/{pid}/audit", params={"action": "agent."})
    assert secret not in json.dumps(audit) and any(e["action"] == "agent.created" and e["data"]["own_key"] for e in audit)
    # switching provider drops the key (it is never sent to a different provider); clearing works too
    b = owner.patch(f"/api/agents/{a['id']}", {"provider": "anthropic", "model": "claude-sonnet-5-5"})
    assert not b["has_own_key"] and b["price"]["input_per_mtok"] == 2.0
    # an OpenAI-compatible endpoint must be https and must not point back into this host / private networks
    for url in ("http://example.com/v1", "https://127.0.0.1/v1", "https://localhost:11434/v1", "ftp://x/v1", ""):
        r = owner.c.post(f"/api/projects/{pid}/agents", json={"name": "local", "role": "annotator", "provider": "openai_compatible", "model": "m", "base_url": url})
        assert r.status_code == 422, url
    owner.c.delete(f"/api/agents/{a['id']}")
    assert all(x["id"] != a["id"] for x in owner.get(f"/api/projects/{pid}/agents"))


def test_agents_annotate_review_and_approve_an_episode_end_to_end(world, trio):
    owner, pid = world["owner"], world["project_id"]
    b = new_batch(world, "agents happy")
    ep = make_episode(world, b["id"], "auto ep", cameras=("front",), telemetry=False)
    owner.post(f"/api/episodes/{ep}/assign", {"annotator_id": trio["annotator"]["user_id"], "reviewer_id": trio["reviewer"]["user_id"],
                                              "adjudicator_id": trio["adjudicator"]["user_id"]})
    wait_state(owner, ep, "episode_approved")      # nobody touched it: assignment alone started the pipeline
    ann, rev = wait_run(world, ep, "annotator", "succeeded"), wait_run(world, ep, "reviewer", "succeeded")
    assert "Submitted revision 1" in ann["summary"] and ann["model"] == "mock/agree" and ann["model_calls"] == 1 and ann["attempts"] == 1
    assert rev["result"]["verdict"] == "approve" and rev["model_calls"] == 2        # blind pass + final pass
    row = next(e for e in owner.get(f"/api/batches/{b['id']}/episodes") if e["id"] == ep)
    assert row["annotator"]["is_agent"] and row["adjudicator"]["id"] == trio["adjudicator"]["user_id"] and row["agent_run"]["status"] == "succeeded"

    with session_scope() as db:
        r = db.scalar(select(AnnotationRevision).where(AnnotationRevision.episode_id == ep, AnnotationRevision.status == "submitted"))
        assert str(r.author_id) == trio["annotator"]["user_id"] and r.origin == "annotator" and r.provenance["agent"]["model"] == "mock/agree"
        assert [i["label"] for i in r.payload["items"]] == ["reach", "grasp", "lift"] and r.payload["episode_labels"]["outcome"] == "success"
        subs = {(s.phase, s.reviewer_type) for s in db.scalars(select(ReviewSubmission).where(ReviewSubmission.episode_id == ep, ReviewSubmission.reviewer_type == "agent"))}
        assert subs == {("blind", "agent"), ("final", "agent")}                     # the blind pass is recorded before the annotation is revealed
    reviews = owner.get(f"/api/episodes/{ep}/reviews")
    fin = next(x for x in reviews if x["reviewer_type"] == "agent" and x["phase"] == "final")
    assert fin["provenance"]["model"] == "mock/agree" and fin["provenance"]["reviewer"]["is_agent"] and fin["provenance"]["inputs"]["run_id"] == rev["id"]

    # the episode page's summary of what the agents did: no prompts, visible to admins and adjudicators only
    work = owner.get(f"/api/episodes/{ep}/agent-work")
    assert [(x["role"], x["status"]) for x in work["steps"]] == [("annotator", "succeeded"), ("reviewer", "succeeded")] and work["can_open_log"]
    assert "prompt" not in json.dumps(work) and world["annotator"].c.get(f"/api/episodes/{ep}/agent-work").status_code in (403, 404)
    # the activity log: ordered story of one run, searchable by text, filterable by agent / level / episode
    detail = owner.get(f"/api/agent-runs/{rev['id']}")
    kinds = [e["kind"] for e in detail["events"]]
    assert kinds[0] == "run.queued" and kinds[-1] == "run.succeeded"
    assert kinds.index("review.blind_submitted") < kinds.index("model.request", kinds.index("review.blind_submitted"))
    req = next(e for e in detail["events"] if e["kind"] == "model.request" and e["data"]["step"] == "blind")
    assert "annotation" not in json.loads(req["data"]["prompt"])                    # blind means blind: the annotation is not in the first prompt
    req2 = next(e for e in detail["events"] if e["kind"] == "model.request" and e["data"]["step"] == "final")
    assert "annotation" in json.loads(req2["data"]["prompt"]) and "your_independent_pass" in json.loads(req2["data"]["prompt"])
    assert all(e["episode"]["id"] == ep for e in events(world, q="independent pass", episode_id=ep))
    assert len(events(world, q="independent pass", episode_id=ep)) >= 1
    assert events(world, q="no-such-text-anywhere") == []
    assert {e["agent"]["id"] for e in events(world, agent_id=trio["annotator"]["id"], episode_id=ep)} == {trio["annotator"]["id"]}
    assert events(world, level="problem", episode_id=ep) == []
    assert [r["id"] for r in runs(world, q="auto ep", status="succeeded", agent_id=trio["reviewer"]["id"])] == [rev["id"]]

    # QA: an agent's review counts as a review, never as human review
    owner.post(f"/api/batches/{b['id']}/qa/run")
    dash = wait_for(lambda: (lambda d: d if d.get("pending_result") else None)(owner.get(f"/api/batches/{b['id']}/dashboard")), what="qa result")
    m = dash["pending_result"]["metrics"]
    assert m["review_coverage"] == 1.0 and m["human_review_coverage"] == 0.0 and dash["pending_result"]["recommended_outcome"] == "rework"


def test_disagreement_goes_to_the_adjudicator_agent_and_low_confidence_hands_over_to_a_person(world, trio):
    owner = world["owner"]
    b = new_batch(world, "agents dispute")
    ep, ep2 = (make_episode(world, b["id"], n, cameras=("front",), telemetry=False) for n in ("dispute ep", "unsure ep"))
    picky = mk(world, "reviewer", "mock/disagree")
    owner.post(f"/api/episodes/{ep}/assign", {"annotator_id": trio["annotator"]["user_id"], "reviewer_id": picky["user_id"],
                                              "adjudicator_id": trio["adjudicator"]["user_id"]})
    wait_state(owner, ep, "episode_approved")
    adj = wait_run(world, ep, "adjudicator", "succeeded")
    assert adj["result"]["decision"] == "accept_annotator"
    a = owner.get(f"/api/episodes/{ep}/adjudication")["history"][0]
    assert a["decision"] == "accept_annotator" and a["adjudicator"]["is_agent"] and "label_disagreement" in a["reasons"]
    # the reviewer agent may not also adjudicate, and the adjudicator must differ from annotator and reviewer
    r = owner.c.post(f"/api/episodes/{ep2}/assign", json={"annotator_id": trio["annotator"]["user_id"], "adjudicator_id": trio["annotator"]["user_id"]})
    assert r.status_code == 422

    unsure = mk(world, "adjudicator", "mock/low-confidence")
    owner.post(f"/api/episodes/{ep2}/assign", {"annotator_id": trio["annotator"]["user_id"], "reviewer_id": picky["user_id"], "adjudicator_id": unsure["user_id"]})
    run = wait_run(world, ep2, "adjudicator", "needs_human")
    assert run["error_code"] == "low_confidence" and "below this agent's threshold" in run["error"]
    assert wait_state(owner, ep2, "adjudication") == "adjudication"                 # nothing was decided
    world["adjudicator"].post(f"/api/episodes/{ep2}/adjudication/resolve", {"decision": "accept_annotator", "rationale": "a person decided after the agent abstained"})
    assert wait_state(owner, ep2, "episode_approved")


def test_a_rejected_annotation_is_reworked_by_the_annotator_agent(world, trio):
    owner = world["owner"]
    b = new_batch(world, "agents rework")
    ep = make_episode(world, b["id"], "rework ep", cameras=("front",), telemetry=False)
    strict = mk(world, "reviewer", "mock/reject")
    owner.post(f"/api/episodes/{ep}/assign", {"annotator_id": trio["annotator"]["user_id"], "reviewer_id": strict["user_id"]})
    wait_state(owner, ep, "episode_approved")
    assert owner.get(f"/api/episodes/{ep}")["rework_count"] == 1
    ann = [r for r in runs(world, episode_id=ep) if r["role"] == "annotator"]
    assert len(ann) == 2 and all(r["status"] == "succeeded" for r in ann) and "Submitted revision 2" in ann[0]["summary"]
    second = owner.get(f"/api/agent-runs/{ann[0]['id']}")
    prompt = json.loads(next(e for e in second["events"] if e["kind"] == "model.request")["data"]["prompt"])
    assert prompt["rework"]["review_feedback"][0]["findings"][0]["rationale"] == "Simulated defect: please resubmit."   # it saw why it came back


def test_failures_are_logged_with_their_reason_and_can_be_retried(world, trio):
    owner, pid = world["owner"], world["project_id"]
    b = new_batch(world, "agents failures")
    eps = {n: make_episode(world, b["id"], n, cameras=("front",), telemetry=False) for n in ("limit ep", "invalid ep", "down ep", "blocked ep")}

    # --- spend limit: refused BEFORE the call, nothing is spent, the episode waits
    poor = mk(world, "annotator", name="Capped", spend_limit_usd=0.01, settings={"input_price_per_mtok": 1000, "output_price_per_mtok": 1000})
    owner.post(f"/api/episodes/{eps['limit ep']}/assign", {"annotator_id": poor["user_id"]})
    run = wait_run(world, eps["limit ep"], "annotator", "failed")
    assert run["error_code"] == "spend_limit_reached" and "$0.00 of its $0.01 limit" in run["error"] and run["cost_usd"] == 0 and run["model_calls"] == 0
    assert owner.get(f"/api/episodes/{eps['limit ep']}")["state"] == "annotating"
    hit = events(world, q="spend limit", level="error")
    assert hit and hit[0]["kind"] == "run.failed" and hit[0]["data"]["code"] == "spend_limit_reached" and hit[0]["episode"]["name"] == "limit ep"
    row = next(e for e in owner.get(f"/api/batches/{b['id']}/episodes") if e["id"] == eps["limit ep"])
    assert row["agent_run"]["status"] == "failed" and row["agent_run"]["error_code"] == "spend_limit_reached"       # visible on the batch page
    assert any(e["action"] == "agent.run_failed" for e in owner.get(f"/api/projects/{pid}/audit", params={"episode_id": eps["limit ep"]}))
    # fix the cause, retry: it completes, and the (simulated) cost is counted against the limit
    owner.patch(f"/api/agents/{poor['id']}", {"spend_limit_usd": 500})
    owner.post(f"/api/agent-runs/{run['id']}/retry")
    wait_state(owner, eps["limit ep"], "independent_review")
    after = owner.get(f"/api/agents/{poor['id']}")
    assert 0 < after["spent_usd"] < 500 and after["stats"]["by_status"] == {"failed": 1, "succeeded": 1}
    assert owner.c.post(f"/api/agent-runs/{run['id']}/retry").status_code == 409        # nothing left for an agent to do
    assert owner.c.delete(f"/api/agents/{poor['id']}").status_code == 409              # still has unfinished work assigned

    # --- output that fails validation: errors are sent back, then the run fails and the draft is kept for a person
    bad = mk(world, "annotator", "mock/invalid-output", settings={"max_repair_rounds": 1})
    owner.post(f"/api/episodes/{eps['invalid ep']}/assign", {"annotator_id": bad["user_id"]})
    run = wait_run(world, eps["invalid ep"], "annotator", "failed")
    assert run["error_code"] == "validation_failed" and "after 1 repair round" in run["error"] and run["model_calls"] == 2
    kinds = [e["kind"] for e in owner.get(f"/api/agent-runs/{run['id']}")["events"]]
    assert kinds.count("validation.failed") == 2 and "draft.saved" in kinds and kinds[-1] == "run.failed"
    assert owner.get(f"/api/episodes/{eps['invalid ep']}")["state"] == "annotating"
    owner.post(f"/api/episodes/{eps['invalid ep']}/assign", {"annotator_id": world["annotator"].user["id"]})      # a person takes over the draft
    assert world["annotator"].get(f"/api/episodes/{eps['invalid ep']}/annotation")["draft"]["payload"]["items"]

    # --- provider down: retried, then given up with the reason
    down = mk(world, "annotator", "mock/unavailable")
    owner.post(f"/api/episodes/{eps['down ep']}/assign", {"annotator_id": down["user_id"]})
    run = wait_run(world, eps["down ep"], "annotator", "failed", timeout=120)
    assert run["error_code"] == "provider_unavailable" and run["attempts"] == 3 and "Gave up after 3 attempt(s)" in run["error"]
    assert [e["kind"] for e in owner.get(f"/api/agent-runs/{run['id']}")["events"]].count("run.retrying") == 3

    # --- a project can forbid sending media to outside providers; switched-off agents cannot be picked
    real = owner.post(f"/api/projects/{pid}/agents", {"name": "Real", "role": "annotator", "provider": "openrouter", "model": "google/gemini-3.8-flash"})
    pr = owner.get(f"/api/projects/{pid}")
    owner.patch(f"/api/projects/{pid}", {"name": pr["name"], "description": pr["description"], "settings": {**pr["settings"], "external_ai": False}})
    r = owner.c.post(f"/api/episodes/{eps['blocked ep']}/assign", json={"annotator_id": real["user_id"]})
    assert r.status_code == 422 and r.json()["code"] == "external_ai_not_allowed"
    owner.patch(f"/api/projects/{pid}", {"name": pr["name"], "description": pr["description"], "settings": pr["settings"]})
    owner.patch(f"/api/agents/{real['id']}", {"enabled": False})
    r = owner.c.post(f"/api/episodes/{eps['blocked ep']}/assign", json={"annotator_id": real["user_id"]})
    assert r.status_code == 422 and r.json()["code"] == "agent_disabled"
    # with the server having no key for the provider, the run says so instead of calling anything
    owner.patch(f"/api/agents/{real['id']}", {"enabled": True})
    owner.post(f"/api/episodes/{eps['blocked ep']}/assign", {"annotator_id": real["user_id"]})
    run = wait_run(world, eps["blocked ep"], "annotator", "failed")
    assert run["error_code"] == "no_api_key"
    t = owner.post(f"/api/agents/{real['id']}/test")
    assert t["ok"] is False and t["code"] == "no_api_key"
    assert owner.post(f"/api/agents/{trio['annotator']['id']}/test")["ok"] is True


# ----------------------------------------------------------------------------- unit: model client and normalisation
class FakeResponse:
    def __init__(self, status, body, headers=None):
        self.status_code, self._body, self.headers, self.text = status, body, headers or {}, json.dumps(body)

    def json(self):
        return self._body


def test_chat_client_maps_provider_answers(monkeypatch):
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "body": dict(json), "headers": headers})
        return script.pop(0)
    monkeypatch.setattr(llm.httpx, "post", fake_post)
    kw = dict(provider="openrouter", model="x/y", api_key="sk-secret-key-123456", base_url=None, system="s", user_text="u",
              frames=[("camera=front t=0.50s", b"\xff\xd8jpeg")], schema={"type": "object"}, max_tokens=100)
    ok = {"model": "x/y-2026", "choices": [{"finish_reason": "stop", "message": {"content": '```json\n{"a": 1}\n```'}}],
          "usage": {"prompt_tokens": 1200, "completion_tokens": 30, "cost": 0.0042}}
    # a model that will not take a JSON schema: asked again for plain JSON, and the fenced answer is still parsed
    script = [FakeResponse(400, {"error": {"message": "response_format json_schema is not supported by this model", "code": 400}}), FakeResponse(200, ok)]
    r = llm.complete(**kw)
    assert r.data == {"a": 1} and r.cost_usd == 0.0042 and (r.input_tokens, r.output_tokens) == (1200, 30) and r.structured is False and r.notes
    assert calls[0]["url"] == "https://openrouter.ai/api/v1/chat/completions" and "response_format" in calls[0]["body"] and "response_format" not in calls[1]["body"]
    assert calls[0]["body"]["usage"] == {"include": True} and calls[0]["headers"] == {"Authorization": "Bearer sk-secret-key-123456"}
    assert calls[0]["body"]["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    for status, body, code, retry in ((401, {"error": {"message": "No auth for sk-secret-key-123456"}}, "provider_auth_failed", False),
                                      (402, {"error": {"message": "Insufficient credits"}}, "provider_out_of_credit", False),
                                      (404, {"error": {"message": "No endpoints found"}}, "model_not_found", False),
                                      (429, {"error": {"message": "slow down"}}, "rate_limited", True),
                                      (503, {}, "provider_unavailable", True),
                                      (200, {"error": {"message": "upstream exploded", "code": 502}}, "provider_unavailable", True)):
        script = [FakeResponse(status, body)]
        with pytest.raises(llm.LLMError) as e:
            llm.complete(**kw)
        assert (e.value.code, e.value.retryable) == (code, retry) and "sk-secret-key-123456" not in e.value.message
    script = [FakeResponse(200, {**ok, "choices": [{"finish_reason": "length", "message": {"content": '{"a":'}}]})]
    with pytest.raises(llm.LLMError) as e:
        llm.complete(**kw)
    assert e.value.code == "output_truncated" and e.value.partial["cost_usd"] == 0.0042     # a truncated answer is still billed

    def boom(*a, **k):
        raise httpx.ConnectTimeout("t")
    monkeypatch.setattr(llm.httpx, "post", boom)
    with pytest.raises(llm.LLMError) as e:
        llm.complete(**kw)
    assert e.value.retryable


def test_model_answers_are_normalised_then_validated_like_human_work():
    from das import anno
    schema = anno.DEFAULT_SCHEMA
    fields, tracks = schema["episode_fields"], [t for t in schema["tracks"] if t["type"] in roles.SUPPORTED_TYPES]
    js = roles.answer_schema(schema, fields, tracks)
    assert js["properties"]["episode_labels"]["properties"]["outcome"]["enum"] == ["success", "partial", "failure", None]
    assert js["properties"]["items"]["items"]["properties"]["track"]["enum"] == [t["key"] for t in tracks]
    out = {"episode_labels": {"outcome": "success", "usable": True, "notes": None, "made_up": 1},
           "items": [{"track": "actions", "label": "reach", "start": -0.01, "end": 2.02, "t": None, "text": None, "stream": None, "box": None, "confidence": 0.8},
                     {"track": "actions", "label": "grasp", "start": 2.0, "end": 6.2, "t": None, "text": None, "stream": None, "box": None, "confidence": 7},
                     {"track": "events", "label": "contact", "start": None, "end": None, "t": 2.0, "text": None, "stream": None, "box": None, "confidence": None},
                     {"track": "objects", "label": "gripper", "t": 1.0, "stream": "nope", "box": {"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2}},
                     {"track": "ghost", "label": "x", "start": 0, "end": 1}]}
    payload, notes = roles.to_payload(schema, out, 6.0, ["front"])
    assert payload["episode_labels"] == {"outcome": "success", "usable": True}
    a, b, ev, box = payload["items"]
    assert (a["start"], a["end"], b["start"], b["end"]) == (0.0, 2.02, 2.02, 6.0) and b["confidence"] == 1.0 and ev == {"id": "ag003", "track": "events", "type": "event", "label": "contact", "t": 2.0}
    assert box["stream"] == "front" and box["geometry"] == {"kind": "bbox", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2}
    assert any("unknown track 'ghost'" in n for n in notes) and any("overlap" in n for n in notes)
    assert not [i for i in anno.validate_payload(schema, payload, 6.0, ["front"]) if i["severity"] == "error"]
    assert catalog.clean_settings("reviewer", {"min_confidence": 0.5, "max_frames": "12", "bogus": 1}) == ({"max_frames": 12}, [])
    assert catalog.price_for("openai_compatible", "whatever")[1] is False and catalog.price_for("mock", "mock/agree") == ((0.0, 0.0), True)
    _ = (Session, User)


def test_annotator_agent_keeps_boxes_drawn_by_preannotation(world, trio):
    """Boxes a detector (SAM 3.1) pre-drew are kept as they are; the model fills the other tracks."""
    from das import svc_annotation
    from das.models import Episode
    owner = world["owner"]
    b = new_batch(world, "agents keep boxes")
    ep = make_episode(world, b["id"], "boxed ep", cameras=("front",), telemetry=False)
    boxes = [{"id": f"sam{i}", "track": "objects", "type": "bbox", "label": "gripper", "t": float(i), "stream": "front",
              "geometry": {"kind": "bbox", "x": 0.1 * i, "y": 0.2, "w": 0.2, "h": 0.2}} for i in (1, 2, 3)]
    with session_scope() as db:
        e = db.get(Episode, ep)
        svc_annotation.create_system_revision(db, e, {"format": "das.annotation/v1", "episode_labels": {}, "items": boxes}, "preannotation", None, None,
                                              submitted=False, provenance={"provider": "meta", "model": "sam-3.1"})
    owner.post(f"/api/episodes/{ep}/assign", {"annotator_id": trio["annotator"]["user_id"]})
    wait_state(owner, ep, "independent_review")
    run = wait_run(world, ep, "annotator", "succeeded")
    with session_scope() as db:
        r = db.scalar(select(AnnotationRevision).where(AnnotationRevision.episode_id == ep, AnnotationRevision.status == "submitted"))
        got = [i for i in r.payload["items"] if i["track"] == "objects"]
        assert got == boxes and r.provenance["agent"]["kept_tracks"] == ["objects"]          # untouched, none added by the model
        assert [i["label"] for i in r.payload["items"] if i["track"] == "actions"] == ["reach", "grasp", "lift"]
    ev = [e for e in owner.get(f"/api/agent-runs/{run['id']}")["events"] if e["kind"] == "preannotation.kept"]
    assert ev and ev[0]["data"]["boxes"] == 3
    prompt = json.loads(next(e for e in owner.get(f"/api/agent-runs/{run['id']}")["events"] if e["kind"] == "model.request")["data"]["prompt"])
    assert "objects" not in [t["key"] for t in prompt["schema"]["tracks"]] and prompt["objects_already_boxed_by_detector"] == ["gripper"]


def test_every_part_of_an_agent_except_its_role_can_be_edited_later(world):
    owner, pid = world["owner"], world["project_id"]
    for role in ("annotator", "reviewer", "adjudicator"):
        a = mk(world, role, name=f"Editable {role}")
        b = owner.patch(f"/api/agents/{a['id']}", {"name": f"Renamed {role}", "provider": "openrouter", "model": "z-ai/glm-5.4", "api_key": "sk-or-v1-edit-test-000000001234",
                                                   "spend_limit_usd": 12.5, "settings": {**a["effective_settings"], "max_frames": 8, "instructions": "Label conservatively."}})
        assert (b["name"], b["provider"], b["model"], b["spend_limit_usd"], b["key_hint"]) == (f"Renamed {role}", "openrouter", "z-ai/glm-5.4", 12.5, "…1234")
        assert b["effective_settings"]["max_frames"] == 8 and b["effective_settings"]["instructions"] == "Label conservatively." and b["role"] == role
        assert next(m for m in owner.get(f"/api/projects/{pid}/members") if m["id"] == a["user_id"])["display_name"] == f"Renamed {role}"
        c = owner.patch(f"/api/agents/{a['id']}", {"clear_api_key": True, "enabled": False, "settings": {"max_frames": 8}})      # back to the server key, switched off
        assert not c["has_own_key"] and c["uses_server_key"] and c["enabled"] is False
        d = owner.patch(f"/api/agents/{a['id']}", {"provider": "mock", "model": "mock/agree", "enabled": True})
        assert d["provider"] == "mock" and d["enabled"] and d["price"]["input_per_mtok"] == 0
        assert owner.c.patch(f"/api/agents/{a['id']}", json={"settings": {"max_frames": 1}}).status_code == 422     # invalid values are refused, nothing changes
        assert owner.get(f"/api/agents/{a['id']}")["effective_settings"]["max_frames"] == 8
        assert world["annotator"].c.patch(f"/api/agents/{a['id']}", json={"name": "x"}).status_code == 403
        # edits also work while outside providers are switched off for the project (the agent just cannot run then)
    pr = owner.get(f"/api/projects/{pid}")
    owner.patch(f"/api/projects/{pid}", {"name": pr["name"], "description": pr["description"], "settings": {**pr["settings"], "external_ai": False}})
    assert owner.patch(f"/api/agents/{a['id']}", {"provider": "openrouter", "model": "z-ai/glm-5.4", "spend_limit_usd": 1})["model"] == "z-ai/glm-5.4"
    owner.patch(f"/api/projects/{pid}", {"name": pr["name"], "description": pr["description"], "settings": pr["settings"]})
