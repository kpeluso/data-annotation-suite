"""Uploads (direct-to-object-storage), ingestion bookkeeping and transcode execution."""
import hashlib
import logging
import os
import re
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import media, storage
from .audit import Actor, audit, emit
from .config import get_settings
from .errors import conflict, invalid
from .models import Episode, MediaArtifact, MediaAsset, MediaStream

log = logging.getLogger("das.media")
VIDEO_EXT = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")
MULTIPART_THRESHOLD = 64 * 1024 * 1024
PART_SIZE = 16 * 1024 * 1024


def safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(name))[:200] or "file"


def original_key(ep: Episode, asset_id, filename: str) -> str:
    return f"projects/{ep.project_id}/episodes/{ep.id}/original/{asset_id}/{safe_name(filename)}"


def derived_prefix(ep: Episode, stream_id) -> str:
    return f"projects/{ep.project_id}/episodes/{ep.id}/derived/{stream_id}/"


def begin_upload(db: Session, ep: Episode, user_id, filename: str, kind: str, content_type: str, size_bytes: int,
                 camera: str | None, start_offset_s: float = 0.0) -> dict:
    """Register an asset and hand the browser short-lived presigned URL(s). The file never passes through the API."""
    s = get_settings()
    if ep.state not in ("ingested", "ingest_failed"):
        raise conflict("media can only be added before the episode is validated (state 'ingested')")
    if size_bytes <= 0 or size_bytes > s.max_upload_bytes:
        raise invalid(f"file size must be between 1 byte and {s.max_upload_bytes} bytes")
    if kind == "video":
        if not filename.lower().endswith(VIDEO_EXT):
            raise invalid(f"unsupported video container; use one of {', '.join(VIDEO_EXT)}")
        if not camera:
            raise invalid("a camera name is required for video uploads")
        if db.scalar(select(MediaStream.id).where(MediaStream.episode_id == ep.id, MediaStream.camera == camera)):
            raise conflict(f"camera '{camera}' already has a video on this episode; originals are immutable")
    asset = MediaAsset(id=uuid.uuid4(), episode_id=ep.id, kind=kind, filename=safe_name(filename), content_type=content_type or "application/octet-stream",
                       size_bytes=size_bytes, created_by=user_id, object_key="")
    asset.object_key = original_key(ep, asset.id, filename)
    out = {"asset_id": str(asset.id), "expires_in": s.presign_ttl_seconds}
    if size_bytes > MULTIPART_THRESHOLD:
        asset.upload_id = storage.create_multipart(asset.object_key, asset.content_type)
        n = (size_bytes + PART_SIZE - 1) // PART_SIZE
        out.update(mode="multipart", part_size=PART_SIZE, part_count=n)
    else:
        out.update(mode="single", url=storage.presign_put(asset.object_key, asset.content_type), headers={"Content-Type": asset.content_type})
    db.add(asset)
    db.flush()
    if kind == "video":
        pos = len(list(db.scalars(select(MediaStream.id).where(MediaStream.episode_id == ep.id))))
        db.add(MediaStream(episode_id=ep.id, asset_id=asset.id, camera=camera, position=pos, start_offset_s=start_offset_s))
    audit(db, Actor("user", user_id), "media.upload_started", "media_asset", asset.id, episode=ep,
          data={"filename": asset.filename, "kind": kind, "size_bytes": size_bytes, "camera": camera})
    return out


def part_url(db: Session, asset: MediaAsset, part_number: int) -> dict:
    if asset.status != "pending" or not asset.upload_id:
        raise conflict("this upload is not an open multipart upload")
    done = {p["PartNumber"] for p in storage.list_parts(asset.object_key, asset.upload_id)}
    return {"url": storage.presign_part(asset.object_key, asset.upload_id, part_number), "uploaded_parts": sorted(done)}


def complete_upload(db: Session, ep: Episode, asset: MediaAsset, user_id) -> MediaAsset:
    if asset.status == "uploaded":
        return asset  # idempotent
    if asset.upload_id:
        storage.complete_multipart(asset.object_key, asset.upload_id)
    h = storage.head(asset.object_key)
    if h is None:
        raise invalid("the upload was not found in storage; upload the file before completing")
    if asset.size_bytes and h["size"] != asset.size_bytes:
        raise invalid(f"uploaded size ({h['size']} bytes) does not match the declared size ({asset.size_bytes} bytes)")
    asset.size_bytes, asset.etag, asset.status = h["size"], h["etag"], "uploaded"
    audit(db, Actor("user", user_id) if user_id else Actor.system(), "media.upload_completed", "media_asset", asset.id, episode=ep,
          data={"size_bytes": h["size"]})
    return asset


def discard_asset(db: Session, ep: Episode, asset: MediaAsset, user_id) -> None:
    """Detach a broken/unfinished upload so ingestion can be retried. The stored original is NOT deleted or
    modified (originals are immutable); the asset is marked 'invalid' and its camera stream row is removed."""
    if ep.state not in ("ingested", "ingest_failed"):
        raise conflict("uploads can only be discarded before the episode is validated")
    st = db.scalar(select(MediaStream).where(MediaStream.asset_id == asset.id))
    if st is not None:
        if st.transcode_status == "done":
            raise conflict("this video was processed successfully and cannot be discarded")
        storage.delete_prefix(derived_prefix(ep, st.id))
        db.delete(st)
    if asset.status == "pending" and asset.upload_id:
        storage.abort_multipart(asset.object_key, asset.upload_id)
    asset.status = "invalid"
    audit(db, Actor("user", user_id), "media.asset_discarded", "media_asset", asset.id, episode=ep, data={"filename": asset.filename})


def register_object(db: Session, ep: Episode, local_path: str, kind: str, filename: str, camera: str | None = None,
                    content_type: str = "application/octet-stream", user_id=None, start_offset_s: float = 0.0) -> MediaAsset:
    """Server-side registration used by importers/seeding: copies a local file into storage as an original."""
    asset = MediaAsset(id=uuid.uuid4(), episode_id=ep.id, kind=kind, filename=safe_name(filename), content_type=content_type,
                       size_bytes=os.path.getsize(local_path), created_by=user_id, object_key="", status="uploaded")
    asset.object_key = original_key(ep, asset.id, filename)
    h = hashlib.sha256()
    with open(local_path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    asset.sha256 = h.hexdigest()
    storage.put_file(asset.object_key, local_path, content_type)
    db.add(asset)
    db.flush()
    if kind == "video":
        pos = len(list(db.scalars(select(MediaStream.id).where(MediaStream.episode_id == ep.id))))
        db.add(MediaStream(episode_id=ep.id, asset_id=asset.id, camera=camera or f"camera_{pos}", position=pos, start_offset_s=start_offset_s))
    return asset


def finalize_ingest(db: Session, ep: Episode, actor: Actor) -> None:
    """User says 'uploads are done' -> emit episode.ingested; the ingest workflow takes it from there."""
    if ep.state == "ingest_failed":
        from .statemachine import transition_episode
        transition_episode(db, ep, "ingested", actor, "ingestion retried")
        ep.ingest_errors = []
        for st in db.scalars(select(MediaStream).where(MediaStream.episode_id == ep.id, MediaStream.transcode_status == "failed")):
            st.transcode_status, st.transcode_error = "pending", None
    elif ep.state != "ingested":
        raise conflict(f"episode is already '{ep.state}'")
    pending = list(db.scalars(select(MediaAsset.filename).where(MediaAsset.episode_id == ep.id, MediaAsset.status == "pending")))
    if pending:
        raise invalid("some uploads are not finished (complete or discard them): " + ", ".join(pending), {"pending": pending})
    emit(db, "episode.ingested", {"episode_id": str(ep.id)}, ep.correlation_id)
    audit(db, actor, "episode.ingest_finalized", "episode", ep.id, episode=ep)


def run_transcode(session_scope, stream_id: str) -> dict:
    """Executed by the media worker. Idempotent: a stream already 'done' is skipped; partial output of a
    failed attempt is deleted before re-trying. Returns {"status": done|failed|skipped, ...}."""
    with session_scope() as db:
        st = db.execute(select(MediaStream).where(MediaStream.id == uuid.UUID(stream_id)).with_for_update()).scalar_one_or_none()
        if st is None:
            return {"status": "skipped", "reason": "stream not found"}
        if st.transcode_status == "done":
            return {"status": "skipped", "reason": "already done", "episode_id": str(st.episode_id)}
        st.transcode_status = "running"
        st.transcode_attempts += 1
        ep = db.get(Episode, st.episode_id)
        asset = db.get(MediaAsset, st.asset_id)
        key, prefix, ep_id, fname = asset.object_key, derived_prefix(ep, st.id), str(ep.id), asset.filename
    work = media.job_dir("transcode-")
    try:
        src = os.path.join(work, "src" + os.path.splitext(fname)[1])
        storage.download_file(key, src)
        sha = hashlib.sha256()
        with open(src, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                sha.update(chunk)
        info = media.probe(src)
        out_dir = os.path.join(work, "out")
        os.makedirs(out_dir)
        storage.delete_prefix(prefix)  # remove partial output of earlier attempts (derived files only)
        result = media.transcode_hls(src, out_dir, info)
        total = 0
        for root, _, files in os.walk(out_dir):
            for fn in files:
                p = os.path.join(root, fn)
                rel = os.path.relpath(p, out_dir)
                storage.put_file(prefix + rel, p, media.CONTENT_TYPES.get(os.path.splitext(fn)[1], "application/octet-stream"))
                total += os.path.getsize(p)
        with session_scope() as db:
            st = db.get(MediaStream, uuid.UUID(stream_id))
            asset = db.get(MediaAsset, st.asset_id)
            asset.sha256 = asset.sha256 or sha.hexdigest()
            st.duration_s, st.fps, st.width, st.height = info["duration_s"], info["fps"], info["width"], info["height"]
            st.codec, st.frame_count, st.probe = info["codec"], info["frame_count"], info
            st.transcode_status, st.transcode_error = "done", None
            for old in db.scalars(select(MediaArtifact).where(MediaArtifact.stream_id == st.id)):
                db.delete(old)
            db.add(MediaArtifact(episode_id=st.episode_id, stream_id=st.id, kind="hls_master", object_key=prefix + "master.m3u8",
                                 meta=result, size_bytes=total))
            for rd in result["renditions"]:
                db.add(MediaArtifact(episode_id=st.episode_id, stream_id=st.id, kind="hls_rendition",
                                     object_key=prefix + rd["name"] + "/index.m3u8", meta=rd))
            if result["poster"]:
                db.add(MediaArtifact(episode_id=st.episode_id, stream_id=st.id, kind="poster", object_key=prefix + "poster.jpg", meta={}))
            if result["thumbnails"]:
                db.add(MediaArtifact(episode_id=st.episode_id, stream_id=st.id, kind="thumbnails", object_key=prefix + "thumbs/",
                                     meta={"count": result["thumbnails"], "interval_s": result["thumbnail_interval_s"], "pattern": "t_%05d.jpg"}))
            ep = db.get(Episode, st.episode_id)
            emit(db, "media.transcode.completed", {"episode_id": ep_id, "stream_id": stream_id, "status": "done"}, ep.correlation_id)
        return {"status": "done", "episode_id": ep_id, "bytes": total}
    except media.MediaError as e:  # permanent, user-actionable -> record and stop retrying
        storage.delete_prefix(prefix)
        with session_scope() as db:
            st = db.get(MediaStream, uuid.UUID(stream_id))
            st.transcode_status, st.transcode_error = "failed", str(e)
            ep = db.get(Episode, st.episode_id)
            emit(db, "media.transcode.completed", {"episode_id": ep_id, "stream_id": stream_id, "status": "failed", "error": str(e)}, ep.correlation_id)
        return {"status": "failed", "episode_id": ep_id, "error": str(e)}
    finally:
        media.cleanup(work)


def mark_transcode_failed(session_scope, stream_id: str, error: str) -> None:
    """Called when retries are exhausted on an unexpected (infrastructure) error."""
    with session_scope() as db:
        st = db.get(MediaStream, uuid.UUID(stream_id))
        if st is None or st.transcode_status == "done":
            return
        st.transcode_status, st.transcode_error = "failed", error[:500]
        ep = db.get(Episode, st.episode_id)
        emit(db, "media.transcode.completed", {"episode_id": str(ep.id), "stream_id": stream_id, "status": "failed", "error": error[:500]},
             ep.correlation_id)
