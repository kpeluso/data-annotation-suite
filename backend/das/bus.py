"""NATS JetStream topology. One stream for domain events, one for dead letters.
Subjects on the wire are prefixed with the lower-cased stream name: das.<subject> (e.g. das.annotation.submitted)."""
import json

import nats
from nats.js.api import RetentionPolicy, StorageType, StreamConfig

from .audit import SUBJECTS
from .config import get_settings

def prefix() -> str:
    """Subject namespace, derived from the stream name so several environments can share one NATS server."""
    return get_settings().nats_stream.lower() + "."


def dlq_prefix() -> str:
    return "dlq." + prefix()


def wire(subject: str) -> str:
    return prefix() + subject


def unwire(wire_subject: str) -> str:
    return wire_subject[len(prefix()):]


async def connect():
    s = get_settings()
    nc = await nats.connect(s.nats_url, name="das", max_reconnect_attempts=-1, reconnect_time_wait=2)
    js = nc.jetstream()
    return nc, js


async def ensure_streams(js) -> None:
    s = get_settings()
    cfgs = [
        StreamConfig(name=s.nats_stream, subjects=[prefix() + ">"], retention=RetentionPolicy.LIMITS, storage=StorageType.FILE,
                     max_age=7 * 24 * 3600, max_bytes=s.nats_stream_max_mb * 1024 * 1024, duplicate_window=120),
        StreamConfig(name=s.nats_stream + "_DLQ", subjects=[dlq_prefix() + ">"], retention=RetentionPolicy.LIMITS, storage=StorageType.FILE,
                     max_age=30 * 24 * 3600, max_bytes=max(8, s.nats_stream_max_mb // 4) * 1024 * 1024),
    ]
    for cfg in cfgs:
        try:
            await js.stream_info(cfg.name)
        except nats.js.errors.NotFoundError:
            await js.add_stream(cfg)
        else:
            await js.update_stream(cfg)


def envelope(event) -> bytes:
    return json.dumps({"id": str(event.id), "subject": event.subject, "payload": event.payload,
                       "correlation_id": event.correlation_id, "created_at": event.created_at.isoformat()}).encode()


assert all("." in s for s in SUBJECTS)
