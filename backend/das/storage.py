"""S3-compatible object storage (MinIO). The bucket is private; browsers only ever get short-lived
presigned upload URLs or bytes streamed through the authenticated media gateway."""
import logging
from functools import lru_cache

import boto3
from botocore.client import Config
from botocore.exceptions import ClientError

from .config import get_settings

log = logging.getLogger("das.storage")


def _client(endpoint: str):
    s = get_settings()
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=s.s3_access_key,
        aws_secret_access_key=s.s3_secret_key,
        region_name=s.s3_region,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                      connect_timeout=5, read_timeout=60, retries={"max_attempts": 3}),
    )


@lru_cache
def s3():
    return _client(get_settings().s3_endpoint_url)


@lru_cache
def s3_public():
    """Client used only to *sign* URLs the browser will call (host must match what the browser uses)."""
    s = get_settings()
    return _client(s.s3_public_endpoint_url or s.s3_endpoint_url)


def bucket() -> str:
    return get_settings().s3_bucket


def ensure_bucket() -> None:
    try:
        s3().head_bucket(Bucket=bucket())
    except ClientError:
        s3().create_bucket(Bucket=bucket())
        log.info("created bucket %s", bucket())


def presign_put(key: str, content_type: str) -> str:
    return s3_public().generate_presigned_url(
        "put_object", Params={"Bucket": bucket(), "Key": key, "ContentType": content_type},
        ExpiresIn=get_settings().presign_ttl_seconds)


def create_multipart(key: str, content_type: str) -> str:
    return s3().create_multipart_upload(Bucket=bucket(), Key=key, ContentType=content_type)["UploadId"]


def presign_part(key: str, upload_id: str, part_number: int) -> str:
    return s3_public().generate_presigned_url(
        "upload_part", Params={"Bucket": bucket(), "Key": key, "UploadId": upload_id, "PartNumber": part_number},
        ExpiresIn=get_settings().presign_ttl_seconds)


def list_parts(key: str, upload_id: str) -> list[dict]:
    parts, marker = [], 0
    while True:
        r = s3().list_parts(Bucket=bucket(), Key=key, UploadId=upload_id, PartNumberMarker=marker)
        parts += [{"PartNumber": p["PartNumber"], "ETag": p["ETag"], "Size": p["Size"]} for p in r.get("Parts", [])]
        if not r.get("IsTruncated"):
            return parts
        marker = r["NextPartNumberMarker"]


def complete_multipart(key: str, upload_id: str) -> None:
    parts = [{"PartNumber": p["PartNumber"], "ETag": p["ETag"]} for p in list_parts(key, upload_id)]
    s3().complete_multipart_upload(Bucket=bucket(), Key=key, UploadId=upload_id, MultipartUpload={"Parts": parts})


def abort_multipart(key: str, upload_id: str) -> None:
    try:
        s3().abort_multipart_upload(Bucket=bucket(), Key=key, UploadId=upload_id)
    except ClientError:
        pass


def head(key: str) -> dict | None:
    try:
        r = s3().head_object(Bucket=bucket(), Key=key)
        return {"size": r["ContentLength"], "etag": r["ETag"].strip('"'), "content_type": r.get("ContentType")}
    except ClientError:
        return None


def put_bytes(key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
    s3().put_object(Bucket=bucket(), Key=key, Body=data, ContentType=content_type)


def put_file(key: str, path: str, content_type: str = "application/octet-stream") -> None:
    s3().upload_file(path, bucket(), key, ExtraArgs={"ContentType": content_type})


def get_bytes(key: str) -> bytes:
    return s3().get_object(Bucket=bucket(), Key=key)["Body"].read()


def download_file(key: str, path: str) -> None:
    s3().download_file(bucket(), key, path)


def open_stream(key: str, range_header: str | None = None):
    """Returns (body_iterator, headers dict, status) for the media gateway."""
    kwargs = {"Bucket": bucket(), "Key": key}
    if range_header:
        kwargs["Range"] = range_header
    r = s3().get_object(**kwargs)
    headers = {"Content-Length": str(r["ContentLength"]), "Accept-Ranges": "bytes"}
    if "ContentRange" in r:
        headers["Content-Range"] = r["ContentRange"]
    return r["Body"].iter_chunks(64 * 1024), headers, (206 if range_header and "ContentRange" in r else 200), r.get("ContentType")


def delete_prefix(prefix: str) -> int:
    """Delete derived objects under a prefix (used only for partial transcode output cleanup)."""
    n = 0
    paginator = s3().get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket(), Prefix=prefix):
        objs = [{"Key": o["Key"]} for o in page.get("Contents", [])]
        if objs:
            s3().delete_objects(Bucket=bucket(), Delete={"Objects": objs})
            n += len(objs)
    return n


def storage_ok() -> bool:
    try:
        s3().head_bucket(Bucket=bucket())
        return True
    except Exception:
        return False
