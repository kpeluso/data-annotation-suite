"""Backup for the no-Docker production stack (run with: scripts/prod.sh backup <dir>).

1. pg_dump (custom format) of the application's schemas `public` and `dbos` from DATABASE_URL.
2. Incremental mirror of the object-storage bucket (only new or changed objects are downloaded).
Keeps the 14 newest database dumps. Put <dir> on another machine or disk for real protection.
"""
import os
import subprocess
import sys
import time

from das import storage
from das.config import get_settings

dest = sys.argv[1]
s = get_settings()
os.makedirs(os.path.join(dest, "db"), exist_ok=True)
ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
dump = os.path.join(dest, "db", f"das-{ts}.dump")
pg_dump = os.environ.get("PG_DUMP", "pg_dump")
url = s.database_url.replace("postgresql+psycopg://", "postgresql://")
r = subprocess.run([pg_dump, "--format=custom", "--no-owner", "--no-privileges", "--schema=public", "--schema=dbos", "--file", dump, "--dbname", url],
                   capture_output=True, text=True)
if r.returncode != 0:
    os.path.exists(dump) and os.remove(dump)
    sys.exit("pg_dump failed: " + r.stderr.replace(url, "<DATABASE_URL>")[-600:])
dumps = sorted(f for f in os.listdir(os.path.join(dest, "db")) if f.startswith("das-") and f.endswith(".dump"))
for old in dumps[:-14]:
    os.remove(os.path.join(dest, "db", old))

client, bucket = storage.s3(), storage.bucket()
root = os.path.realpath(os.path.join(dest, "objects", bucket))
copied = total = 0
for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
    for o in page.get("Contents", []):
        total += 1
        path = os.path.realpath(os.path.join(root, o["Key"]))
        if not path.startswith(root + os.sep):
            continue
        if os.path.exists(path) and os.path.getsize(path) == o["Size"] and os.path.getmtime(path) >= o["LastModified"].timestamp():
            continue
        os.makedirs(os.path.dirname(path), exist_ok=True)
        client.download_file(bucket, o["Key"], path + ".part")
        os.replace(path + ".part", path)
        copied += 1
remote = "not configured (BACKUP_S3_* empty): this backup exists on this host only"
if s.backup_s3_endpoint and s.backup_s3_bucket and s.backup_s3_access_key and s.backup_s3_secret_key:
    import boto3
    from botocore.config import Config
    rc = boto3.client("s3", endpoint_url=s.backup_s3_endpoint, aws_access_key_id=s.backup_s3_access_key,
                      aws_secret_access_key=s.backup_s3_secret_key, region_name="auto", config=Config(signature_version="s3v4"))
    rb = s.backup_s3_bucket
    have = {}
    for page in rc.get_paginator("list_objects_v2").paginate(Bucket=rb):
        for o in page.get("Contents", []):
            have[o["Key"]] = o["Size"]
    rc.upload_file(dump, rb, f"db/{os.path.basename(dump)}")
    todo = []
    for dirpath, _, names in os.walk(root):
        for n in names:
            if n.endswith(".part"):
                continue
            path = os.path.join(dirpath, n)
            key = "objects/" + bucket + "/" + os.path.relpath(path, root).replace(os.sep, "/")
            if have.get(key) != os.path.getsize(path):
                todo.append((path, key))
    # Stay inside the bucket's free allowance: refuse to grow past BACKUP_S3_MAX_GB (default 9 of R2's free 10 GB).
    cap = s.backup_s3_max_gb * 1e9
    after = sum(have.values()) + os.path.getsize(dump) + sum(os.path.getsize(p) for p, _ in todo)
    sent = 0
    if after > cap:
        print(f"WARNING: off-host copy of media SKIPPED: the bucket would hold {after / 1e9:.2f} GB, over the {s.backup_s3_max_gb} GB limit "
              f"(BACKUP_S3_MAX_GB). Only the database dump was uploaded.")
    else:
        for path, key in todo:
            rc.upload_file(path, rb, key)
            sent += 1
    old = sorted(k for k in have if k.startswith("db/das-") and k.endswith(".dump"))
    for k in old[:max(0, len(old) + 1 - s.backup_keep_remote_dumps)]:
        rc.delete_object(Bucket=rb, Key=k)
    remote = f"copied off-host to bucket '{rb}': database dump + {sent} new object(s); bucket now holds about {min(after, cap) / 1e9:.2f} GB of the {s.backup_s3_max_gb} GB limit"
print(f"off-host: {remote}")
print(f"backup complete: {dump} ({os.path.getsize(dump) // 1024} KB); objects: {copied} copied, {total} in bucket -> {root}")
