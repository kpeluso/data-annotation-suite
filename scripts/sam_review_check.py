"""Live check of the SAM reviewer on a pre-annotated episode (costs a few cents): takes SAM's own suggested boxes for one
camera, moves one box onto empty space, and runs the reviewer. Expect exactly that box to be reported. Nothing is saved.
    scripts/prod.sh py ../scripts/sam_review_check.py "<project name>" """
import copy
import os
import sys

from sqlalchemy import select

from das import media, storage
from das.db import session_scope
from das.models import AnnotationRevision, Episode, MediaAsset, MediaStream, Project
from das.reviewers.base import ReviewContext
from das.reviewers.sam import SamReviewer

with session_scope() as db:
    pr = db.scalar(select(Project).where(Project.name == sys.argv[1]))
    ep = db.scalar(select(Episode).where(Episode.project_id == pr.id))
    rev = db.scalar(select(AnnotationRevision).where(AnnotationRevision.episode_id == ep.id, AnnotationRevision.origin == "preannotation"))
    if rev is None:
        sys.exit("no SAM pre-annotation on this episode yet")
    from collections import Counter
    print("suggested boxes per camera/label:", dict(Counter((i["stream"], i["label"]) for i in rev.payload["items"])))
    cam = next(i["stream"] for i in rev.payload["items"] if i["label"] == "container")
    items = [copy.deepcopy(i) for i in rev.payload["items"] if i["stream"] == cam]
    labels = sorted({i["label"] for i in items})
    victim = next(i for i in items if i["label"] == "container")
    victim["geometry"].update(x=0.02, y=0.02, w=0.08, h=0.08)
    work = media.job_dir("samcheck-")
    cache = {}

    def video(camera):
        if camera not in cache:
            st = db.scalar(select(MediaStream).where(MediaStream.episode_id == ep.id, MediaStream.camera == camera))
            a = db.get(MediaAsset, st.asset_id)
            p = os.path.join(work, f"{camera}{os.path.splitext(a.filename)[1]}")
            storage.download_file(a.object_key, p)
            cache[camera] = (p, st.start_offset_s or 0)
        return cache[camera]

    ctx = ReviewContext(episode_id=str(ep.id), revision_id=str(rev.id), task_instruction=ep.task_instruction or "", schema={},
                        payload={"items": items}, payload_sha256="check", duration_s=ep.duration_s)
    ctx.video_provider, ctx.project_settings = video, dict(pr.settings or {})
    try:
        res = SamReviewer().review(ctx)
    finally:
        media.cleanup(work)
print(f"camera {cam}: {len(items)} boxes, labels {labels}; moved box id = {victim['id']}")
print("verdict:", res.verdict, "|", res.summary)
for f in res.findings:
    print(f"  {f.severity:8} {f.kind:10} {f.target_ref}  {f.rationale}")
