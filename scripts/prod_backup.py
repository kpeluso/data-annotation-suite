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
print(f"backup complete: {dump} ({os.path.getsize(dump) // 1024} KB); objects: {copied} copied, {total} in bucket -> {root}")
