"""Production smoke test (run with: scripts/prod.sh smoke).

Goes through the real ingress (HTTPS on the Tailscale address), the real database and object storage: creates a
throw-away organization "Smoke test <timestamp>", uploads two generated camera clips plus telemetry through presigned
URLs, waits for the worker to transcode them, fetches the HLS playlist and one segment through the authenticated media
gateway, checks that developer endpoints are hidden, lets AI agents on the free built-in mock annotate and review the episode, and logs out. E-mail is NOT exercised: the session is minted directly in the database for a
synthetic address under the reserved .invalid domain. The smoke organization is left in place (the audit trail is
append-only) and is invisible to every real user.
"""
import os
import sys
import time
import uuid

import httpx

from das import cli, fixtures
from das.config import get_settings
from das.db import session_scope
from das.models import AuthSession, User
from das.security import issue_session_jwt, session_expiry
from sqlalchemy import select

s = get_settings()
base = s.app_base_url
tag = time.strftime("%Y%m%d-%H%M%S")
email = f"smoke-{tag}@smoke.invalid"
ids = cli.bootstrap(email, f"Smoke test {tag}")
with session_scope() as db:
    u = db.scalar(select(User).where(User.email == email))
    exp = session_expiry()
    sess = AuthSession(id=uuid.uuid4(), user_id=u.id, expires_at=exp, user_agent="prod-smoke", ip="127.0.0.1")
    db.add(sess)
    db.flush()
    jwt = issue_session_jwt(str(sess.id), str(u.id), exp)
    sess_id = sess.id

verify = os.environ.get("SMOKE_CA") or False   # internal CA is not in the system trust store
# When the site is public it sits behind Cloudflare Access; the smoke test passes the gate with its service token.
gate = {"CF-Access-Client-Id": os.environ.get("PUBLIC_SMOKE_CLIENT_ID", ""), "CF-Access-Client-Secret": os.environ.get("PUBLIC_SMOKE_CLIENT_SECRET", "")}
gate = gate if all(gate.values()) else {}
if not gate and (via := os.environ.get("SMOKE_VIA_IP")):
    # No service token: reach the app over the Tailscale ingress (same name, same certificate). Media still goes
    # through whatever address the presigned URLs name.
    import socket
    _gai, _host = socket.getaddrinfo, httpx.URL(base).host
    socket.getaddrinfo = lambda h, *a, **k: _gai(via if h == _host else h, *a, **k)
c = httpx.Client(base_url=base, verify=verify, cookies={s.session_cookie_name: jwt}, headers={"origin": base, **gate}, timeout=60)


def call(method, url, body=None, ok=(200, 201, 202, 204)):
    r = c.request(method, url, json=body)
    if r.status_code not in ok:
        sys.exit(f"FAIL {method} {url} -> {r.status_code} {r.text[:300]}")
    return r.json() if r.content and r.headers.get("content-type", "").startswith("application/json") else r


def step(msg):
    print(f"ok  {msg}", flush=True)


import re
page = httpx.get(base + "/login", verify=verify, headers=gate, timeout=30)
assets = sorted(set(re.findall(r'/_next/static/[^"\\]+\.(?:js|css)', page.text)))
bad = [a for a in assets if httpx.get(base + a, verify=verify, headers=gate, timeout=30).status_code != 200]
if page.status_code != 200 or not assets or bad:
    sys.exit(f"FAIL web app: /login {page.status_code}, {len(assets)} assets, not served: {bad[:3]}")
step(f"sign-in page and its {len(assets)} script/style files are served")
assert call("GET", "/api/auth/me")["user"]["email"] == email
step(f"signed in through {base}")
with session_scope() as db:
    pr = cli.create_project_with_defaults(db, uuid.UUID(ids["org_id"]), "Smoke project", creator_id=uuid.UUID(ids["user_id"]))
    pr, task, pol = pr[0], pr[1], pr[3]
    pid, tid, polid = str(pr.id), str(task.id), str(pol.id)
batch = call("POST", f"/api/projects/{pid}/batches", {"name": "Smoke batch", "task_definition_id": tid, "qa_policy_id": polid})
ep = call("POST", f"/api/batches/{batch['id']}/episodes", {"name": "smoke-episode", "task_instruction": "Pick up the block.", "meta": {}})
d = fixtures.workdir("smoke")
files = [(fixtures.make_video(os.path.join(d, "front.mp4"), seconds=6.0, variant=0), "video", "front", "video/mp4"),
         (fixtures.make_video(os.path.join(d, "wrist.mp4"), seconds=6.0, variant=1), "video", "wrist", "video/mp4"),
         (fixtures.make_telemetry(os.path.join(d, "telemetry.json"), seconds=6.0), "telemetry", None, "application/json")]
for path, kind, cam, ct in files:
    up = call("POST", f"/api/episodes/{ep['id']}/uploads", {"filename": os.path.basename(path), "kind": kind, "content_type": ct,
                                                           "size_bytes": os.path.getsize(path), "camera": cam})
    if not up["url"].startswith(s.s3_public_endpoint_url):
        sys.exit(f"FAIL presigned URL does not use the public storage endpoint: {up['upload']['url'][:60]}")
    with open(path, "rb") as f:
        r = httpx.put(up["url"], content=f.read(), headers={**up.get("headers", {}), "origin": base}, verify=verify, timeout=120)
    if r.status_code != 200:
        sys.exit(f"FAIL presigned upload -> {r.status_code} {r.text[:300]}")
    call("POST", f"/api/uploads/{up['asset_id']}/complete")
step("3 files uploaded through presigned URLs on the storage port")
call("POST", f"/api/episodes/{ep['id']}/ingest")
t0 = time.time()
while True:
    det = call("GET", f"/api/episodes/{ep['id']}")
    if det["state"] == "ready":
        break
    if time.time() - t0 > 300:
        sys.exit(f"FAIL episode stuck in state {det['state']}")
    time.sleep(1)
step(f"worker validated + transcoded in {time.time() - t0:.0f}s (event bus + durable workflow + ffmpeg)")
hls = det["streams"][0]["hls_url"]
m = c.get(hls)
seg = c.get(hls.replace("master.m3u8", "240p/seg_00000.ts"), headers={"Range": "bytes=0-187"})
if m.status_code != 200 or "#EXT-X-STREAM-INF" not in m.text or seg.status_code != 206 or seg.content[0] != 0x47:
    sys.exit(f"FAIL HLS playback: playlist {m.status_code}, segment {seg.status_code}")
anon = httpx.get(base + hls, verify=verify, headers=gate)
if anon.status_code not in (401, 404):
    sys.exit(f"FAIL video reachable without a session: {anon.status_code}")
step("HLS playlist + segment served to the session, refused without one")
for path in ("/api/dev/mailbox", "/api/docs", "/metrics"):
    if (code := c.get(path).status_code) != 404:
        sys.exit(f"FAIL {path} is exposed ({code})")
step("developer mailbox, API docs and metrics are not exposed")
# AI agents on the built-in mock provider (no model is called, nothing is spent): assignment alone must carry the
# episode through annotation and review, and the activity log must tell the story.
ag = {r: call("POST", f"/api/projects/{pid}/agents", {"name": f"Smoke {r}", "role": r, "provider": "mock", "model": "mock/agree"})
      for r in ("annotator", "reviewer", "adjudicator")}
call("POST", f"/api/episodes/{ep['id']}/assign", {k + "_id": v["user_id"] for k, v in ag.items()})
t0 = time.time()
while (st := call("GET", f"/api/episodes/{ep['id']}")["state"]) != "episode_approved":
    if time.time() - t0 > 180:
        runs = call("GET", f"/api/projects/{pid}/agent-runs")
        sys.exit(f"FAIL agents did not finish: episode is '{st}'; runs: {[(r['role'], r['status'], r['error']) for r in runs]}")
    time.sleep(1)
runs = call("GET", f"/api/projects/{pid}/agent-runs")
if sorted((r["role"], r["status"]) for r in runs) != [("annotator", "succeeded"), ("reviewer", "succeeded")]:
    sys.exit(f"FAIL unexpected agent runs: {[(r['role'], r['status'], r['error']) for r in runs]}")
if not call("GET", f"/api/projects/{pid}/agent-events?q=independent+pass") or call("GET", f"/api/projects/{pid}/agent-events?level=error"):
    sys.exit("FAIL agent activity log: search found nothing, or errors were logged")
step(f"mock AI agents annotated and reviewed the episode in {time.time() - t0:.0f}s; the activity log is searchable")
call("POST", "/api/auth/logout")
if c.get("/api/auth/me").status_code != 401:
    sys.exit("FAIL session still valid after logout")
step("logout revoked the session")
print("SMOKE TEST PASSED")
