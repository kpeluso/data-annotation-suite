"""Integration test harness: real PostgreSQL, Redis, NATS JetStream and MinIO (started by
scripts/dev-services.sh), an in-process worker (DBOS + outbox relay + transcoder) and FastAPI's TestClient.
Uses its own database (das_test), bucket and NATS stream, so it never touches development data."""
import asyncio
import os
import re
import threading
import time

os.environ.update({
    "APP_ENV": "test", "DATABASE_URL": "postgresql+psycopg://das:das@127.0.0.1:55432/das_test", "S3_BUCKET": "das-test",
    "NATS_STREAM": "DAS_TEST", "REDIS_URL": "redis://127.0.0.1:56379/9", "APP_BASE_URL": "http://testserver",
    "RL_LOGIN_PER_IP_PER_HOUR": "100000", "RL_VERIFY_PER_IP_PER_10MIN": "100000", "RL_LOGIN_PER_EMAIL_PER_HOUR": "1000",
    "WORK_DIR": "/tmp/das-test-work", "RESEND_API_KEY": "", "MACHINE_REVIEWERS": "deterministic,mock_vlm,vlm,argus",
    "ARGUS_BASE_URL": "mock", "VLM_PROVIDER": "", "OTEL_EXPORTER_OTLP_ENDPOINT": "", "TRANSCODE_RENDITIONS": "240",
    "LOG_LEVEL": "WARNING", "OUTBOX_POLL_SECONDS": "0.1",
})
BIN = os.environ.get("DAS_TOOLS_BIN", os.path.expanduser("~/.local/share/das-tools/mamba/envs/das/bin"))
os.environ["PATH"] = BIN + os.pathsep + os.environ["PATH"]

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402


@pytest.fixture(scope="session")
def stack():
    from das import cli, ratelimit, storage
    from das.config import get_settings
    s = get_settings()
    eng = create_engine(s.database_url, isolation_level="AUTOCOMMIT")
    with eng.connect() as c:
        c.execute(text("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public; DROP SCHEMA IF EXISTS dbos CASCADE;"))
    eng.dispose()
    cli.migrate()
    storage.ensure_bucket()
    storage.delete_prefix("projects/")
    ratelimit.get_redis().flushdb()

    async def reset_nats():
        import nats
        nc = await nats.connect(s.nats_url)
        js = nc.jetstream()
        for name in (s.nats_stream, s.nats_stream + "_DLQ"):
            try:
                await js.delete_stream(name)
            except Exception:
                pass
        await nc.close()
    asyncio.run(reset_nats())

    from das import worker
    holder = {}

    def run_worker():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        holder["loop"], holder["stop"] = loop, asyncio.Event()
        try:
            loop.run_until_complete(worker.main(holder["stop"], install_signals=False))
        except BaseException as e:  # surfaced by the readiness check below
            holder["error"] = e
    t = threading.Thread(target=run_worker, daemon=True)
    t.start()
    for _ in range(100):
        if "error" in holder:
            raise holder["error"]
        from dbos import DBOS
        try:
            if DBOS.list_workflows(limit=1) is not None:
                break
        except Exception:
            time.sleep(0.2)
    time.sleep(1.0)
    from das.api.main import app
    yield {"app": app}
    holder["loop"].call_soon_threadsafe(holder["stop"].set)
    t.join(timeout=20)


class Session:
    """One signed-in browser."""

    def __init__(self, app, email: str | None = None):
        self.c = TestClient(app, base_url="http://testserver")
        self.email = email
        if email:
            self.login(email)

    def magic_token(self, email: str) -> str:
        box = self.c.get("/api/dev/mailbox", params={"email": email}).json()
        assert box, f"no mail captured for {email}"
        return re.search(r"#token=([\w-]+)", box[0]["text"]).group(1)

    def login(self, email: str):
        r = self.c.post("/api/auth/request-link", json={"email": email})
        assert r.status_code == 202, r.text
        r = self.c.post("/api/auth/verify", json={"token": self.magic_token(email)})
        assert r.status_code == 200, r.text
        self.user = r.json()["user"]

    def get(self, url, expect=200, **kw):
        r = self.c.get(url, **kw)
        assert r.status_code == expect, f"GET {url} -> {r.status_code} {r.text[:400]}"
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else r

    def call(self, method, url, body=None, expect=None):
        r = self.c.request(method, url, json=body)
        ok = (expect,) if isinstance(expect, int) else (expect or (200, 201, 202, 204))
        assert r.status_code in ok, f"{method} {url} -> {r.status_code} {r.text[:600]}"
        return r.json() if r.content and r.headers.get("content-type", "").startswith("application/json") else None

    def post(self, url, body=None, expect=None):
        return self.call("POST", url, body, expect)

    def put(self, url, body=None, expect=None):
        return self.call("PUT", url, body, expect)

    def patch(self, url, body=None, expect=None):
        return self.call("PATCH", url, body, expect)


def wait_for(fn, timeout=90, interval=0.25, what="condition"):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {what}; last={last!r}")


@pytest.fixture(scope="session")
def world(stack):
    """An organization with one project, a batch and a user per role."""
    from das import cli
    app = stack["app"]
    cli.bootstrap("owner@acme.test", "Acme Robotics")
    owner = Session(app, "owner@acme.test")
    me = owner.get("/api/auth/me")
    org_id = me["orgs"][0]["id"]
    project = owner.post(f"/api/orgs/{org_id}/projects", {"name": "Tabletop", "description": "", "settings": {}})
    pid = project["id"]
    people = {"owner": owner}
    for name, roles in {"annotator": ["annotator"], "annotator2": ["annotator"], "reviewer": ["reviewer"], "reviewer2": ["reviewer"],
                        "adjudicator": ["adjudicator"], "customer": ["customer"]}.items():
        email = f"{name}@acme.test"
        r = owner.post(f"/api/orgs/{org_id}/invitations", {"email": email, "org_role": "member", "project_id": pid, "project_roles": roles})
        assert r["email_delivered"] and r["email_mode"] == "dev_mailbox"
        s = Session(app)
        v = s.c.post("/api/auth/verify", json={"token": s.magic_token(email)})
        assert v.status_code == 200, v.text
        s.user, s.email = v.json()["user"], email
        people[name] = s
    task = owner.get(f"/api/projects/{pid}/tasks")[0]
    policy = owner.get(f"/api/projects/{pid}/policies")[0]
    return {"app": app, "org_id": org_id, "project_id": pid, "task": task, "policy": policy, **people}
