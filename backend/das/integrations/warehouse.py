"""Downstream reporting extracts (PostgreSQL stays the system of record; nothing here is on the request path).

`sync(out_dir)` writes one Parquet file per table under <out_dir>/<run-timestamp>/ :
  * snapshot tables (small dimensions / current state) are rewritten in full each run;
  * append-only event tables are exported incrementally from a per-table high-water mark stored in
    `warehouse_cursors` (a simple, replayable CDC boundary: rows with seq > last_seq).
If SNOWFLAKE_ENABLED=true and credentials are present, the same files are PUT to a table stage and COPY'd into
<SNOWFLAKE_DATABASE>.<SNOWFLAKE_SCHEMA> (tables are created on first use, columns inferred from Parquet).
The Snowflake path could not be exercised in this build (no account/credentials) - see docs/integrations.md.
Personal data: user e-mail addresses are NOT exported; users appear as opaque ids.
"""
import json
import os
import time
import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import text

from ..config import get_settings
from ..db import session_scope
from ..models import WarehouseCursor

SNAPSHOTS = {
    "projects": "select * from projects",
    "batches": "select * from batches",
    "episodes": "select * from episodes",
    "annotation_revisions": ("select id, episode_id, revision_no, status, origin, author_id, parent_revision_id, payload_sha256, "
                             "jsonb_array_length(coalesce(payload->'items','[]'::jsonb)) as item_count, created_at, submitted_at from annotation_revisions"),
    "review_submissions": "select * from review_submissions",
    "review_findings": "select * from review_findings",
    "reviewer_provenance": "select * from reviewer_provenance",
    "adjudications": "select * from adjudications",
    "episode_quality_results": "select * from episode_quality_results",
    "batch_quality_results": "select * from batch_quality_results",
    "users": "select id, display_name, created_at from users",   # no e-mail addresses
    "workflow_transitions": "select * from workflow_transitions",
}
INCREMENTAL = {
    
    "audit_events": "select * from audit_events where seq > :last order by seq limit 200000",
}


def _cell(v):
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True, default=str)
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


def _write(rows: list[dict], cols: list[str], path: str) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq
    data = {}
    for c in cols:
        vals = [_cell(r[c]) for r in rows]
        try:
            data[c] = pa.array(vals)
        except (pa.ArrowInvalid, pa.ArrowTypeError):
            data[c] = pa.array([None if v is None else str(v) for v in vals])
        if pa.types.is_null(data[c].type):
            data[c] = data[c].cast(pa.string())
    pq.write_table(pa.table(data), path, compression="zstd")


def extract(out_dir: str | None = None) -> dict:
    s = get_settings()
    run = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out = os.path.join(out_dir or os.path.join(s.work_dir, "warehouse"), run)
    os.makedirs(out, exist_ok=True)
    report = {"run": run, "dir": out, "tables": {}}
    with session_scope() as db:
        for name, sql in SNAPSHOTS.items():
            res = db.execute(text(sql))
            cols = list(res.keys())
            rows = [dict(r._mapping) for r in res]
            _write(rows, cols, os.path.join(out, f"{name}.parquet"))
            report["tables"][name] = {"mode": "snapshot", "rows": len(rows)}
        for name, sql in INCREMENTAL.items():
            cur = db.get(WarehouseCursor, name)
            if cur is None:
                cur = WarehouseCursor(name=name, last_seq=0)
                db.add(cur)
            res = db.execute(text(sql), {"last": cur.last_seq})
            cols = list(res.keys())
            rows = [dict(r._mapping) for r in res]
            _write(rows, cols, os.path.join(out, f"{name}.parquet"))
            report["tables"][name] = {"mode": "incremental", "rows": len(rows), "from_seq": cur.last_seq,
                                      "to_seq": rows[-1]["seq"] if rows else cur.last_seq}
            if rows:
                cur.last_seq = rows[-1]["seq"]
    with open(os.path.join(out, "manifest.json"), "w") as f:
        json.dump(report, f, indent=1)
    return report


def snowflake_status() -> dict:
    s = get_settings()
    if not s.snowflake_enabled:
        return {"configured": False, "reason": "SNOWFLAKE_ENABLED is false"}
    missing = [k for k in ("snowflake_account", "snowflake_user", "snowflake_warehouse") if not getattr(s, k)]
    if not (s.snowflake_private_key_path or s.snowflake_password):
        missing.append("snowflake_private_key_path or snowflake_password")
    if missing:
        return {"configured": False, "reason": "missing: " + ", ".join(m.upper() for m in missing)}
    try:
        import snowflake.connector  # noqa: F401
    except ImportError:
        return {"configured": False, "reason": "python package snowflake-connector-python is not installed (pip install '.[snowflake]')"}
    return {"configured": True}


def load_snowflake(report: dict) -> dict:
    """PUT + COPY each extract. Idempotent per run: files are loaded once (Snowflake load metadata); snapshot tables are truncated first."""
    import snowflake.connector
    s = get_settings()
    kw = dict(account=s.snowflake_account, user=s.snowflake_user, role=s.snowflake_role or None, warehouse=s.snowflake_warehouse,
              database=s.snowflake_database, schema=s.snowflake_schema)
    if s.snowflake_private_key_path:
        kw["private_key_file"] = s.snowflake_private_key_path
    else:
        kw["password"] = s.snowflake_password
    loaded = {}
    con = snowflake.connector.connect(**kw)
    try:
        cur = con.cursor()
        cur.execute("create file format if not exists DAS_PARQUET type = parquet")
        for name, info in report["tables"].items():
            path = os.path.join(report["dir"], f"{name}.parquet")
            tbl = name.upper()
            cur.execute(f"create stage if not exists DAS_STAGE_{tbl} file_format = DAS_PARQUET")
            cur.execute(f"put file://{path} @DAS_STAGE_{tbl}/{report['run']}/ auto_compress=false overwrite=true")
            cur.execute(f"create table if not exists {tbl} using template (select array_agg(object_construct(*)) from table("
                        f"infer_schema(location=>'@DAS_STAGE_{tbl}/{report['run']}/', file_format=>'DAS_PARQUET')))")
            if info["mode"] == "snapshot":
                cur.execute(f"truncate table {tbl}")
            cur.execute(f"copy into {tbl} from @DAS_STAGE_{tbl}/{report['run']}/ file_format = (format_name = DAS_PARQUET) match_by_column_name = case_insensitive")
            loaded[name] = info["rows"]
    finally:
        con.close()
    return loaded


def sync(out_dir: str | None = None) -> dict:
    report = extract(out_dir)
    st = snowflake_status()
    report["snowflake"] = st
    if st["configured"]:
        report["snowflake"]["loaded"] = load_snowflake(report)
    return report
