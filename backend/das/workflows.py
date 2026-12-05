"""Durable business workflows (DBOS, state in PostgreSQL).

Design: every *automated* phase of the episode lifecycle is a short DBOS workflow started with a
deterministic workflow id derived from the triggering event (so redelivery is idempotent). Waiting for
people is NOT done by a sleeping workflow or an open process: the wait is the episode's state in
PostgreSQL, and the human action (API call) emits the event that starts the next workflow. This keeps
long human waits durable with zero held resources. (DBOS's "suspended wait" feature would allow a single
long-lived workflow per episode, but it is a paid Transact Enterprise feature and is deliberately not used.)

NATS only *delivers* events to these workflows; all decisions live here and in the service modules.
"""
import logging
import os
import time
import uuid

from dbos import DBOS
from sqlalchemy import select

from . import anno, media, obs, storage, svc_qa, svc_review
from .audit import Actor, audit, emit
from .db import session_scope
from .models import (AnnotationRevision, Batch, Episode, MediaAsset, MediaStream, Project, ReviewSubmission, SensorStream)
from .reviewers import ReviewerUnavailable, configured_reviewers
from .statemachine import lock_episode, transition_episode

log = logging.getLogger("das.workflows")


def _wf(name):
    """Metrics/tracing wrapper applied inside each workflow body."""
    class _Ctx:
        def __enter__(self):
            self.t0 = time.monotonic()
            return self

        def __exit__(self, et, ev, tb):
            obs.WORKFLOW_RUNS.labels(name, "error" if et else "ok").inc()
            obs.WORKFLOW_SECONDS.labels(name).observe(time.monotonic() - self.t0)
            return False
    return _Ctx()


# ----------------------------------------------------------------------------- ingestion
@DBOS.step(retries_allowed=True, max_attempts=3, interval_seconds=1.0)
def step_begin_validation(episode_id: str) -> dict:
    with session_scope() as db:
        ep = lock_episode(db, uuid.UUID(episode_id))
        with obs.span("ingest.begin_validation", ep.correlation_id, episode_id=episode_id):
            if ep.state != "ingested":
                return {"status": "noop", "state": ep.state}
            system = Actor.system()
            transition_episode(db, ep, "validating", system, "ingestion validation started")
            errors = []
            streams = list(db.scalars(select(MediaStream).where(MediaStream.episode_id == ep.id)))
            if not streams:
                errors.append({"code": "no_video", "message": "No video was uploaded. Add at least one camera video and retry ingestion."})
            for a in db.scalars(select(MediaAsset).where(MediaAsset.episode_id == ep.id, MediaAsset.status == "pending")):
                errors.append({"code": "upload_incomplete", "message": f"Upload of '{a.filename}' did not complete."})
            if errors:
                ep.ingest_errors = errors
                transition_episode(db, ep, "ingest_failed", system, "ingestion validation failed", {"errors": errors})
                return {"status": "failed"}
            todo = [st for st in streams if st.transcode_status != "done"]
            for st in todo:
                st.transcode_status = "pending"
                emit(db, "media.transcode.requested", {"episode_id": episode_id, "stream_id": str(st.id)}, ep.correlation_id)
            return {"status": "transcoding" if todo else "ready_check", "telemetry_assets": [
                str(a.id) for a in db.scalars(select(MediaAsset).where(MediaAsset.episode_id == ep.id, MediaAsset.kind == "telemetry",
                                                             MediaAsset.status == "uploaded"))]}


@DBOS.step(retries_allowed=True, max_attempts=2, interval_seconds=1.0)
def step_parse_telemetry(episode_id: str, asset_id: str) -> dict:
    """Parse an uploaded telemetry file into SensorStream previews/stats. Problems become warnings, not failures."""
    from .importers import telemetry_files
    with session_scope() as db:
        asset = db.get(MediaAsset, uuid.UUID(asset_id))
        if db.scalar(select(SensorStream.id).where(SensorStream.asset_id == asset.id)):
            return {"status": "noop"}
        key, fname = asset.object_key, asset.filename
    work = media.job_dir("telemetry-")
    try:
        path = os.path.join(work, fname)
        storage.download_file(key, path)
        try:
            summaries = telemetry_files.parse(path)
            err = None
        except Exception as e:  # unsupported / malformed telemetry is reported, never fatal
            summaries, err = [], f"Telemetry file '{fname}' could not be parsed: {e}"
        with session_scope() as db:
            ep = db.get(Episode, uuid.UUID(episode_id))
            for sm in summaries:
                db.add(SensorStream(episode_id=ep.id, asset_id=uuid.UUID(asset_id), **sm))
            if err:
                ep.meta = {**ep.meta, "ingest_warnings": [*ep.meta.get("ingest_warnings", []), err]}
        return {"status": "ok" if not err else "warning", "streams": len(summaries)}
    finally:
        media.cleanup(work)


@DBOS.step(retries_allowed=True, max_attempts=3, interval_seconds=1.0)
def step_finish_validation(episode_id: str) -> dict:
    with session_scope() as db:
        ep = lock_episode(db, uuid.UUID(episode_id))
        with obs.span("ingest.finish_validation", ep.correlation_id, episode_id=episode_id):
            if ep.state != "validating":
                return {"status": "noop", "state": ep.state}
            streams = list(db.scalars(select(MediaStream).where(MediaStream.episode_id == ep.id).order_by(MediaStream.position)))
            if any(st.transcode_status in ("pending", "running") for st in streams):
                return {"status": "waiting"}
            system = Actor.system()
            failed = [st for st in streams if st.transcode_status == "failed"]
            if failed:
                ep.ingest_errors = [{"code": "transcode_failed", "camera": st.camera,
                                     "asset_id": str(st.asset_id),
                                     "message": f"Camera '{st.camera}': {st.transcode_error}. Discard this upload, add a valid video file and retry ingestion."} for st in failed]
                transition_episode(db, ep, "ingest_failed", system, "media processing failed", {"cameras": [st.camera for st in failed]})
                return {"status": "failed"}
            ep.duration_s = max((st.duration_s or 0) + (st.start_offset_s or 0) for st in streams)
            sync = anno.validate_sync([{"camera": st.camera, "duration_s": st.duration_s, "start_offset_s": st.start_offset_s} for st in streams])
            ep.meta = {**ep.meta, "streams": [{"camera": st.camera, "duration_s": st.duration_s, "fps": st.fps, "width": st.width,
                                               "height": st.height} for st in streams],
                       **({"sync_warnings": [i["message"] for i in sync]} if sync else {})}
            ep.ingest_errors = []
            transition_episode(db, ep, "ready", system, "media validated and transcoded")
            return {"status": "ready"}


@DBOS.step()
def step_sam_preannotate(episode_id: str) -> dict:
    """Optional: suggested boxes from SAM 3.1 for projects that ask for them. Never fails the ingest."""
    from . import svc_sam
    try:
        with session_scope() as db:
            return svc_sam.preannotate(db, uuid.UUID(episode_id))
    except Exception as e:
        log.error("SAM pre-annotation failed for %s: %s", episode_id, e)
        return {"status": "error", "reason": str(e)[:300]}


@DBOS.workflow()
def ingest_workflow(episode_id: str) -> dict:
    with _wf("ingest"):
        res = step_begin_validation(episode_id)
        for asset_id in res.get("telemetry_assets", []):
            step_parse_telemetry(episode_id, asset_id)
        if res["status"] == "ready_check":
            res = step_finish_validation(episode_id)
            if res.get("status") == "ready":
                res["preannotation"] = step_sam_preannotate(episode_id)
        return res


@DBOS.workflow()
def transcode_completed_workflow(episode_id: str) -> dict:
    with _wf("transcode_completed"):
        res = step_finish_validation(episode_id)
        if res.get("status") == "ready":
            res["preannotation"] = step_sam_preannotate(episode_id)
        return res


# ----------------------------------------------------------------------------- after submission
@DBOS.step(retries_allowed=True, max_attempts=3, interval_seconds=2.0, backoff_rate=2.0)
def step_machine_review(episode_id: str, revision_id: str, reviewer_name: str) -> dict:
    reviewer = next((r for r in configured_reviewers([reviewer_name])), None)
    if reviewer is None:
        return {"status": "unknown_reviewer"}
    ok, why = reviewer.available()
    with session_scope() as db:
        ep = db.get(Episode, uuid.UUID(episode_id))
        rev = db.get(AnnotationRevision, uuid.UUID(revision_id))
        if not ok:
            audit(db, Actor.system(), "review.machine_skipped", "annotation_revision", rev.id, episode=ep,
                  data={"reviewer": reviewer_name, "reason": why})
            obs.MODEL_CALLS.labels(reviewer_name, "skipped").inc()
            return {"status": "skipped", "reason": why}
        work = {"dir": None, "src": {}}

        def video_provider(camera: str) -> tuple[str, float]:
            if camera not in work["src"]:
                st = db.scalar(select(MediaStream).where(MediaStream.episode_id == ep.id, MediaStream.camera == camera))
                asset = db.get(MediaAsset, st.asset_id)
                work["dir"] = work["dir"] or media.job_dir("frames-")
                p = os.path.join(work["dir"], f"{st.id}{os.path.splitext(asset.filename)[1]}")
                storage.download_file(asset.object_key, p)
                work["src"][camera] = (p, st.start_offset_s or 0)
            return work["src"][camera]

        def frame_provider(camera: str, t: float) -> bytes:
            p, off = video_provider(camera)
            return media.extract_frame(p, t - off)

        ctx = svc_review.build_context(db, ep, rev, frame_provider)
        ctx.video_provider = video_provider
        ctx.project_settings = dict(db.get(Project, ep.project_id).settings or {})
        try:
            with obs.span("review.machine", ep.correlation_id, episode_id=episode_id, reviewer=reviewer_name), \
                    obs.timed(obs.MODEL_SECONDS, reviewer_name):
                result = reviewer.review(ctx)
        except ReviewerUnavailable as e:
            audit(db, Actor.system(), "review.machine_skipped", "annotation_revision", rev.id, episode=ep,
                  data={"reviewer": reviewer_name, "reason": str(e)})
            obs.MODEL_CALLS.labels(reviewer_name, "skipped").inc()
            return {"status": "skipped", "reason": str(e)}
        except Exception:
            obs.MODEL_CALLS.labels(reviewer_name, "error").inc()
            raise  # DBOS retries the step
        finally:
            if work["dir"]:
                media.cleanup(work["dir"])
        if svc_review.machine_review_exists(db, rev.id, result.reviewer_type, result.provider):
            return {"status": "noop"}  # retry after a crash between commit and step checkpoint
        sub = svc_review.record_review(db, ep, rev.id, result)
        obs.MODEL_CALLS.labels(reviewer_name, "ok").inc()
        return {"status": "ok", "submission_id": str(sub.id), "verdict": result.verdict}


@DBOS.step(retries_allowed=True, max_attempts=3, interval_seconds=1.0)
def step_open_review(episode_id: str, revision_id: str) -> dict:
    with session_scope() as db:
        ep = lock_episode(db, uuid.UUID(episode_id))
        with obs.span("review.open", ep.correlation_id, episode_id=episode_id):
            if ep.state != "submitted":
                return {"status": "noop", "state": ep.state}
            rev = db.get(AnnotationRevision, uuid.UUID(revision_id))
            asg = svc_review.open_review(db, ep, rev)
            transition_episode(db, ep, "independent_review", Actor.system(), "machine review finished; awaiting independent review",
                               {"revision_id": revision_id, "reviewer_assigned": asg is not None})
            emit(db, "review.requested", {"episode_id": episode_id, "revision_id": revision_id,
                                          "reviewer_id": str(asg.reviewer_id) if asg else None}, ep.correlation_id)
            return {"status": "independent_review", "reviewer_assigned": asg is not None}


@DBOS.step()
def step_reviewer_names(episode_id: str) -> list[str]:
    """Reviewers for this episode: the project's own list (project.settings["machine_reviewers"]) if it has one,
    otherwise the installation default (MACHINE_REVIEWERS). Lets a project of synthetic clips skip a paid model."""
    with session_scope() as db:
        ep = db.get(Episode, uuid.UUID(episode_id))
        own = (db.get(Project, ep.project_id).settings or {}).get("machine_reviewers") if ep else None
    names = [n for n in own if isinstance(n, str)] if isinstance(own, list) else None
    return [r.name for r in configured_reviewers(names)]


@DBOS.workflow()
def post_submission_workflow(episode_id: str, revision_id: str) -> dict:
    with _wf("post_submission"):
        results = {}
        for name in step_reviewer_names(episode_id):
            try:
                results[name] = step_machine_review(episode_id, revision_id, name)
            except Exception as e:  # retries exhausted: record and continue - humans still review
                log.error("machine reviewer %s failed permanently: %s", name, e)
                results[name] = step_record_machine_failure(episode_id, revision_id, name, str(e)[:300])
        results["review"] = step_open_review(episode_id, revision_id)
        return results


@DBOS.step()
def step_record_machine_failure(episode_id: str, revision_id: str, reviewer_name: str, error: str) -> dict:
    with session_scope() as db:
        ep = db.get(Episode, uuid.UUID(episode_id))
        audit(db, Actor.system(), "review.machine_failed", "annotation_revision", uuid.UUID(revision_id), episode=ep,
              data={"reviewer": reviewer_name, "error": error})
    return {"status": "failed", "error": error}


@DBOS.step(retries_allowed=True, max_attempts=3, interval_seconds=1.0)
def step_route(episode_id: str, submission_id: str) -> dict:
    with session_scope() as db:
        ep = lock_episode(db, uuid.UUID(episode_id))
        with obs.span("review.route", ep.correlation_id, episode_id=episode_id):
            sub = db.get(ReviewSubmission, uuid.UUID(submission_id))
            return svc_review.route_after_review(db, ep, sub)


@DBOS.workflow()
def review_completed_workflow(episode_id: str, submission_id: str) -> dict:
    with _wf("review_completed"):
        return step_route(episode_id, submission_id)


# ----------------------------------------------------------------------------- batch gate & export
@DBOS.step(retries_allowed=True, max_attempts=3, interval_seconds=1.0)
def step_run_qa(batch_id: str, requested_by: str | None) -> dict:
    with session_scope() as db, obs.span("batch.qa", batch_id=batch_id):
        batch = db.execute(select(Batch).where(Batch.id == uuid.UUID(batch_id)).with_for_update()).scalar_one()
        if batch.status not in ("open", "rework", "batch_qa"):
            return {"status": "noop", "batch_status": batch.status}
        res = svc_qa.run(db, batch, uuid.UUID(requested_by) if requested_by else None)
        return {"status": "computed", "result_id": str(res.id), "recommended_outcome": res.recommended_outcome}


@DBOS.workflow()
def batch_qa_workflow(batch_id: str, requested_by: str | None) -> dict:
    with _wf("batch_qa"):
        return step_run_qa(batch_id, requested_by)


@DBOS.step(retries_allowed=True, max_attempts=2, interval_seconds=2.0)
def step_run_export(job_id: str) -> dict:
    from . import svc_export
    with obs.span("export.run", export_job_id=job_id):
        return svc_export.run(job_id)


@DBOS.workflow()
def export_workflow(job_id: str) -> dict:
    with _wf("export"):
        try:
            return step_run_export(job_id)
        except Exception as e:
            return step_fail_export(job_id, str(e)[:500])


@DBOS.step()
def step_fail_export(job_id: str, error: str) -> dict:
    from . import svc_export
    svc_export.mark_failed(job_id, error)
    return {"status": "failed", "error": error}


# ----------------------------------------------------------------------------- AI agents
@DBOS.step(retries_allowed=True, max_attempts=3, interval_seconds=2.0, backoff_rate=3.0)
def step_agent_run(episode_id: str, run_id: str) -> dict:
    """One attempt of an agent run. Only a temporary provider problem (agents.Transient) escapes, which makes DBOS
    retry the step; every other outcome - success, a refusal, a spend limit, bad output - is recorded by execute()."""
    from . import agents
    with obs.span("agent.run", episode_id=episode_id, run_id=run_id):
        return agents.execute(episode_id, run_id)


@DBOS.step()
def step_agent_give_up(run_id: str, error: str) -> dict:
    from . import agents
    return agents.give_up(run_id, error)


@DBOS.workflow()
def agent_work_workflow(episode_id: str, run_id: str) -> dict:
    with _wf("agent_work"):
        try:
            return step_agent_run(episode_id, run_id)
        except Exception as e:   # retries used up
            log.error("agent run %s failed permanently: %s", run_id, e)
            return step_agent_give_up(run_id, str(e)[:500])


# subject -> (workflow, args builder)
DISPATCH = {
    "episode.ingested": (ingest_workflow, lambda p: (p["episode_id"],)),
    "media.transcode.completed": (transcode_completed_workflow, lambda p: (p["episode_id"],)),
    "annotation.submitted": (post_submission_workflow, lambda p: (p["episode_id"], p["revision_id"])),
    "review.completed": (review_completed_workflow, lambda p: (p["episode_id"], p["review_submission_id"])),
    "batch.qa.requested": (batch_qa_workflow, lambda p: (p["batch_id"], p.get("requested_by"))),
    "export.requested": (export_workflow, lambda p: (p["export_job_id"],)),
    "agent.work.requested": (agent_work_workflow, lambda p: (p["episode_id"], p["run_id"])),
}
