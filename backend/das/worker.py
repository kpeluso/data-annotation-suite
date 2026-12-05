"""Worker process: outbox relay, workflow dispatch (NATS -> DBOS), media transcoding.
Roles are selected with WORKER_ROLES (comma list of relay,workflow,media) so they can be scaled separately.

    python -m das.worker
"""
import asyncio
import json
import logging
import os
import signal
from datetime import datetime, timezone

from dbos import DBOS, SetWorkflowID
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy
from prometheus_client import start_http_server
from sqlalchemy import func, select, text

from . import bus, obs, storage, svc_media
from .config import get_settings
from .db import session_scope
from .models import OutboxEvent, ProcessedEvent

log = logging.getLogger("das.worker")
MAX_DELIVER = 4
TRANSCODE_ACK_WAIT = 120  # seconds; extended with in_progress() heartbeats while ffmpeg runs


def init_dbos() -> None:
    s = get_settings()
    DBOS(config={"name": "das", "system_database_url": s.dbos_url.replace("+psycopg", ""), "log_level": "WARNING",
                 "run_admin_server": False})
    from . import workflows  # noqa: F401  (registers workflows)
    DBOS.launch()


# ----------------------------------------------------------------------------- outbox relay
def _claim_batch(limit: int = 100) -> list[dict]:
    with session_scope() as db:
        rows = db.scalars(select(OutboxEvent).where(OutboxEvent.published_at.is_(None)).order_by(OutboxEvent.seq)
                          .limit(limit).with_for_update(skip_locked=True)).all()
        return [{"id": str(r.id), "subject": r.subject, "data": bus.envelope(r), "cid": r.correlation_id} for r in rows]


def _mark(published: list[str], failed: dict[str, str]) -> None:
    with session_scope() as db:
        now = datetime.now(timezone.utc)
        for r in db.scalars(select(OutboxEvent).where(OutboxEvent.id.in_(published + list(failed)))):
            if str(r.id) in failed:
                r.attempts += 1
                r.last_error = failed[str(r.id)][:300]
            else:
                r.published_at = now
        obs.OUTBOX_PENDING.set(db.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.published_at.is_(None))) or 0)


async def relay_loop(js, stop: asyncio.Event) -> None:
    """At-least-once publish. JetStream de-duplicates on Nats-Msg-Id (= outbox event id) inside its
    duplicate window; consumers are idempotent beyond it."""
    s = get_settings()
    while not stop.is_set():
        try:
            batch = await asyncio.to_thread(_claim_batch)
            ok, failed = [], {}
            for ev in batch:
                try:
                    await js.publish(bus.wire(ev["subject"]), ev["data"], headers={"Nats-Msg-Id": ev["id"]}, timeout=5)
                    ok.append(ev["id"])
                    obs.OUTBOX_PUBLISHED.labels(ev["subject"]).inc()
                except Exception as e:
                    failed[ev["id"]] = repr(e)
                    break  # preserve ordering: retry from this event on the next tick
            if ok or failed:
                await asyncio.to_thread(_mark, ok, failed)
            if failed:
                log.warning("outbox publish failed (will retry): %s", list(failed.values())[0])
                await asyncio.sleep(2)
            elif not batch:
                await asyncio.sleep(s.outbox_poll_seconds)
        except Exception:
            log.exception("outbox relay error")
            await asyncio.sleep(2)


# ----------------------------------------------------------------------------- consumers
async def _dead_letter(js, msg, reason: str) -> None:
    await js.publish(bus.dlq_prefix() + bus.unwire(msg.subject), msg.data, headers={"das-dlq-reason": reason[:200]})
    await msg.term()


async def dispatch_loop(js, stop: asyncio.Event) -> None:
    """Deliver domain events to DBOS workflows. Workflow id = '<subject>:<event id>' so a redelivered
    event re-attaches to the same workflow instead of running it twice."""
    from .workflows import DISPATCH
    subjects = [bus.wire(s) for s in DISPATCH]
    cfg = ConsumerConfig(durable_name="workflow-dispatch", ack_policy=AckPolicy.EXPLICIT, ack_wait=30, max_deliver=MAX_DELIVER,
                         deliver_policy=DeliverPolicy.ALL, filter_subjects=subjects, backoff=[1, 5, 15])
    # A durable consumer keeps the subject list it was created with. When a release adds a subject, update it in place
    # (falls back to re-creating it: redelivered events re-attach to their finished workflows, so nothing runs twice).
    stream = get_settings().nats_stream
    try:
        info = await js.consumer_info(stream, "workflow-dispatch")
        have = set(info.config.filter_subjects or ([info.config.filter_subject] if info.config.filter_subject else []))
        if have != set(subjects):
            try:
                await js.add_consumer(stream, config=cfg)
                log.info("workflow-dispatch consumer updated with new subjects")
            except Exception as e:
                log.warning("could not update the workflow-dispatch consumer (%s); re-creating it", e)
                await js.delete_consumer(stream, "workflow-dispatch")
    except Exception:
        pass  # does not exist yet: created below
    sub = await js.pull_subscribe(bus.prefix() + ">", durable="workflow-dispatch", config=cfg)
    while not stop.is_set():
        try:
            msgs = await sub.fetch(20, timeout=1)
        except (asyncio.TimeoutError, TimeoutError):
            continue
        except Exception:
            log.exception("dispatch fetch error")
            await asyncio.sleep(1)
            continue
        for msg in msgs:
            subject = bus.unwire(msg.subject)
            try:
                env = json.loads(msg.data)
                wf, args = DISPATCH[subject]
                def start():
                    with SetWorkflowID(f"{subject}:{env['id']}"), obs.span(f"dispatch {subject}", env.get("correlation_id")):
                        DBOS.start_workflow(wf, *args(env["payload"]))
                await asyncio.to_thread(start)
                await msg.ack()
                obs.NATS_MESSAGES.labels("workflow-dispatch", subject, "ok").inc()
            except Exception as e:
                log.exception("dispatch failed for %s", subject)
                obs.NATS_MESSAGES.labels("workflow-dispatch", subject, "error").inc()
                if msg.metadata.num_delivered >= MAX_DELIVER:
                    await _dead_letter(js, msg, repr(e))
                else:
                    await msg.nak()


def _already_processed(consumer: str, event_id: str) -> bool:
    with session_scope() as db:
        return db.scalar(select(ProcessedEvent.id).where(ProcessedEvent.consumer == consumer, ProcessedEvent.event_id == event_id)) is not None


def _mark_processed(consumer: str, event_id: str) -> None:
    with session_scope() as db:
        db.execute(text("INSERT INTO processed_events (id, consumer, event_id, processed_at) VALUES (gen_random_uuid(), :c, :e, now()) "
                        "ON CONFLICT (consumer, event_id) DO NOTHING"), {"c": consumer, "e": event_id})


async def transcode_loop(js, stop: asyncio.Event) -> None:
    s = get_settings()
    sub = await js.pull_subscribe(bus.wire("media.transcode.requested"), durable="media-transcode", config=ConsumerConfig(
        durable_name="media-transcode", ack_policy=AckPolicy.EXPLICIT, ack_wait=TRANSCODE_ACK_WAIT, max_deliver=MAX_DELIVER,
        backoff=[5, 30, 120], max_ack_pending=s.transcode_max_concurrency))
    while not stop.is_set():
        try:
            msgs = await sub.fetch(1, timeout=1)
        except (asyncio.TimeoutError, TimeoutError):
            continue
        except Exception:
            log.exception("transcode fetch error")
            await asyncio.sleep(1)
            continue
        for msg in msgs:
            env = json.loads(msg.data)
            stream_id = env["payload"]["stream_id"]
            if await asyncio.to_thread(_already_processed, "media-transcode", env["id"]):
                await msg.ack()
                continue

            async def heartbeat():
                while True:
                    await asyncio.sleep(TRANSCODE_ACK_WAIT / 3)
                    await msg.in_progress()
            hb = asyncio.create_task(heartbeat())
            try:
                with obs.span("media.transcode", env.get("correlation_id"), stream_id=stream_id), obs.timed(obs.TRANSCODE_SECONDS):
                    res = await asyncio.to_thread(svc_media.run_transcode, session_scope, stream_id)
                obs.TRANSCODE_JOBS.labels(res["status"]).inc()
                await asyncio.to_thread(_mark_processed, "media-transcode", env["id"])
                await msg.ack()
                log.info("transcode %s: %s", stream_id, res["status"])
            except Exception as e:  # infrastructure problem (storage down, disk full ...): retry with backoff, then DLQ
                log.exception("transcode error for %s", stream_id)
                obs.TRANSCODE_JOBS.labels("error").inc()
                if msg.metadata.num_delivered >= MAX_DELIVER:
                    await asyncio.to_thread(svc_media.mark_transcode_failed, session_scope, stream_id,
                                            f"media processing failed after {MAX_DELIVER} attempts: {e}")
                    await _dead_letter(js, msg, repr(e))
                else:
                    await msg.nak()
            finally:
                hb.cancel()


async def main(stop: asyncio.Event | None = None, install_signals: bool = True) -> None:
    s = get_settings()
    obs.setup("worker")
    roles = {r.strip() for r in s.worker_roles.split(",") if r.strip()}
    problems = s.validate_for_production()
    if problems:
        raise SystemExit("configuration errors: " + "; ".join(problems))
    stop = stop or asyncio.Event()
    if install_signals:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
    port = int(os.environ.get("WORKER_METRICS_PORT", "0"))
    if port and s.metrics_enabled:
        try:
            start_http_server(port, addr=os.environ.get("WORKER_METRICS_ADDR", "127.0.0.1"))
        except OSError as e:   # metrics are optional; never keep the worker down because the port is busy
            log.warning("worker metrics endpoint not started: %s", e)
    await asyncio.to_thread(storage.ensure_bucket)
    nc, js = await bus.connect()
    await bus.ensure_streams(js)
    tasks = []
    if "workflow" in roles:
        await asyncio.to_thread(init_dbos)
        tasks.append(asyncio.create_task(dispatch_loop(js, stop)))
    if "relay" in roles:
        tasks.append(asyncio.create_task(relay_loop(js, stop)))
    if "media" in roles:
        tasks.append(asyncio.create_task(transcode_loop(js, stop)))
    log.info("worker started roles=%s", sorted(roles))
    await stop.wait()
    log.info("worker stopping")
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await nc.drain()
    if "workflow" in roles:
        await asyncio.to_thread(DBOS.destroy)


if __name__ == "__main__":
    asyncio.run(main())
