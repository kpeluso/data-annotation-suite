"""Import the downloaded psdn-ai/*-samples clips (dataset-samples/psdn/) into the running installation: one project per
dataset, one episode per clip, title -> task instruction. Run with: scripts/prod.sh py scripts/import_psdn_samples.py
The owner is the installation's first real organization owner. Poseidon's preview terms are recorded on each project."""
import glob
import json
import os
import shutil
import sys

from sqlalchemy import select

from das import cli, fixtures
from das.db import session_scope
from das.models import OrgMembership, Project, User

ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dataset-samples", "psdn")
TERMS = ("Poseidon (psdn.ai) preview terms: private review of dataset structure and media quality only. No redistribution, "
         "model training, benchmarking or production use without a written agreement with Poseidon.")

with session_scope() as db:
    owner = db.scalar(select(User.email).join(OrgMembership, OrgMembership.user_id == User.id)
                      .where(OrgMembership.role == "owner", ~User.email.like("%.invalid"), ~User.email.like("%@demo.test"))
                      .order_by(User.created_at))
    existing = set(db.scalars(select(Project.name)))
if not owner:
    sys.exit("no owner account yet: run first-run")
for d in sorted(glob.glob(os.path.join(ROOT, "*"))):
    ds = os.path.basename(d)
    name = "PSDN preview: " + ds.replace("-video-samples", "").replace("-samples", "").replace("-", " ")
    if name in existing:
        print("already imported:", name)
        continue
    meta = {}
    mp = os.path.join(d, "metadata.jsonl")
    if os.path.exists(mp):
        for line in open(mp):
            if line.strip():
                m = json.loads(line)
                meta[m.get("file_name")] = m
    stage = fixtures.workdir("psdn-" + ds)
    for v in sorted(glob.glob(os.path.join(d, "*.mp4"))):
        m = meta.get(os.path.basename(v), {})
        sid = os.path.splitext(os.path.basename(v))[0]
        ed = os.path.join(stage, sid)
        os.makedirs(ed, exist_ok=True)
        os.symlink(v, os.path.join(ed, "main.mp4"))
        json.dump({"name": sid, "task_instruction": m.get("title", ""), "cameras": {"main.mp4": "main"},
                   "meta": {"source": f"psdn-ai/{ds}", "sample_id": sid, "title": m.get("title"), "tags": m.get("tags"),
                            "features": m.get("features"), "pii_status": m.get("pii_status")}}, open(os.path.join(ed, "episode.json"), "w"))
    r = cli.import_dataset("mp4_json", stage, name, "Preview samples", owner, TERMS, False, limit=3)
    with session_scope() as db:   # the preview terms forbid sending clips to model providers: AI agents may only use the mock here
        pr = db.scalar(select(Project).where(Project.name == name))
        if pr is not None:
            pr.settings = {**(pr.settings or {}), "external_ai": False}
    print(name, "->", len(r["episodes"]), "episodes")
    shutil.rmtree(stage, ignore_errors=True)
