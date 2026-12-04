"""Operational CLI.  python -m das.cli <command>

  migrate                      apply database migrations (idempotent)
  bootstrap --email E [--org N] create the first organization + owner (idempotent)
  seed-demo                    demo org/users/project + 3 synthetic episodes (never in production)
  check                        print which integrations are configured (no secrets)
  warehouse-sync               export analytics extracts (and load to Snowflake if enabled)
"""
import argparse
import json
import os
import re
import sys
import uuid

from sqlalchemy import select

from . import anno, fixtures, storage, svc_media
from .audit import Actor, audit, emit
from .config import get_settings
from .db import session_scope
from .emailer import email_mode
from .models import (AnnotationSchema, Batch, Episode, Organization, OrgMembership, Project, ProjectMembership, QAPolicy,
                     QAPolicyVersion, TaskDefinition, User)
from .security import normalize_email


def migrate() -> None:
    from alembic import command
    from alembic.config import Config
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = Config(os.path.join(here, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(here, "migrations"))
    command.upgrade(cfg, "head")
    print("migrations applied")
    lock_down_data_api()


def lock_down_data_api() -> None:
    """Supabase publishes the `public` schema through its auto-generated REST/GraphQL API to the `anon` and
    `authenticated` roles. This application never uses that API, so on such a database: revoke those roles' access to
    everything in `public` and switch row-level security on with no policies (deny by default). The application's own
    role owns the tables, so it is unaffected. A no-op on a plain PostgreSQL server. Safe to run repeatedly."""
    from sqlalchemy import text
    with session_scope() as db:
        roles = [r for (r,) in db.execute(text("select rolname from pg_roles where rolname in ('anon','authenticated')"))]
        if not roles:
            return
        rl = ", ".join(roles)
        for kind in ("tables", "sequences", "functions"):
            db.execute(text(f"revoke all on all {kind} in schema public from {rl}"))
            db.execute(text(f"alter default privileges in schema public revoke all on {kind} from {rl}"))
        tables = [t for (t,) in db.execute(text(
            "select c.relname from pg_class c join pg_namespace n on n.oid=c.relnamespace "
            "where n.nspname='public' and c.relkind in ('r','p') and not c.relrowsecurity"))]
        for t in tables:
            db.execute(text(f'alter table public."{t}" enable row level security'))
        print(f"data API locked down for roles {rl}: row-level security enabled on {len(tables)} more table(s)")


def get_or_create_user(db, email: str, name: str | None = None) -> User:
    email = normalize_email(email)
    u = db.scalar(select(User).where(User.email == email))
    if u is None:
        u = User(id=uuid.uuid4(), email=email, display_name=name or email.split("@")[0])
        db.add(u)
        db.flush()
    return u


def bootstrap(email: str, org_name: str) -> dict:
    with session_scope() as db:
        slug = re.sub(r"[^a-z0-9]+", "-", org_name.lower()).strip("-") or "org"
        org = db.scalar(select(Organization).where(Organization.slug == slug))
        if org is None:
            org = Organization(id=uuid.uuid4(), name=org_name, slug=slug)
            db.add(org)
            db.flush()
        u = get_or_create_user(db, email)
        if db.scalar(select(OrgMembership.id).where(OrgMembership.org_id == org.id, OrgMembership.user_id == u.id)) is None:
            db.add(OrgMembership(org_id=org.id, user_id=u.id, role="owner"))
            audit(db, Actor.system(), "org.bootstrap", "organization", org.id, org_id=org.id, data={"owner": u.email})
        return {"org_id": str(org.id), "user_id": str(u.id)}


def create_project_with_defaults(db, org_id, name: str, creator_id=None, settings: dict | None = None):
    pr = Project(id=uuid.uuid4(), org_id=org_id, name=name, settings=settings or {})
    db.add(pr)
    task = TaskDefinition(id=uuid.uuid4(), project_id=pr.id, name="Manipulation episode (example)", instructions="Label the outcome and segment the actions.")
    db.add(task)
    sch = AnnotationSchema(id=uuid.uuid4(), task_definition_id=task.id, version=1, definition=anno.DEFAULT_SCHEMA, created_by=creator_id)
    db.add(sch)
    task.current_schema_id = sch.id
    pol = QAPolicy(id=uuid.uuid4(), project_id=pr.id, name="Example policy (defaults - tune before use)")
    db.add(pol)
    pv = QAPolicyVersion(id=uuid.uuid4(), policy_id=pol.id, version=1, definition=anno.DEFAULT_POLICY, created_by=creator_id)
    db.add(pv)
    pol.current_version_id = pv.id
    db.flush()
    return pr, task, sch, pol


DEMO_USERS = {"owner": ["admin"], "annotator": ["annotator"], "annotator2": ["annotator"], "reviewer": ["reviewer"],
              "reviewer2": ["reviewer"], "adjudicator": ["adjudicator"], "customer": ["customer"]}


def seed_demo(episodes: int = 3) -> dict:
    s = get_settings()
    if s.is_prod:
        raise SystemExit("seed-demo is disabled in production")
    storage.ensure_bucket()
    ids = bootstrap("owner@demo.test", "Demo Robotics Lab")
    work = fixtures.workdir("seed")
    with session_scope() as db:
        org_id = uuid.UUID(ids["org_id"])
        if db.scalar(select(Project.id).where(Project.org_id == org_id, Project.name == "Demo: tabletop pick and place")):
            print("demo data already present")
            return ids
        owner = db.get(User, uuid.UUID(ids["user_id"]))
        pr, task, sch, pol = create_project_with_defaults(db, org_id, "Demo: tabletop pick and place", owner.id,
                                                          {"data_license": "synthetic fixtures generated by this project", "commercial_use": True})
        users = {}
        for name, roles in DEMO_USERS.items():
            u = get_or_create_user(db, f"{name}@demo.test", name.capitalize())
            users[name] = u
            if db.scalar(select(OrgMembership.id).where(OrgMembership.org_id == org_id, OrgMembership.user_id == u.id)) is None:
                db.add(OrgMembership(org_id=org_id, user_id=u.id, role="member"))
            for r in roles:
                if r != "admin":
                    db.add(ProjectMembership(project_id=pr.id, user_id=u.id, role=r))
        batch = Batch(id=uuid.uuid4(), project_id=pr.id, task_definition_id=task.id, schema_id=sch.id, qa_policy_id=pol.id, name="Demo batch A")
        db.add(batch)
        db.flush()
        for i in range(episodes):
            ep = Episode(id=uuid.uuid4(), project_id=pr.id, batch_id=batch.id, name=f"demo-episode-{i + 1:03d}", correlation_id=uuid.uuid4().hex,
                         task_instruction="Pick up the block and place it in the bowl.", created_by=owner.id,
                         meta={"source": "synthetic", "robot": "sim-arm-7dof", "platform": "fixture-generator", "episode_index": i})
            db.add(ep)
            db.flush()
            for j, cam in enumerate(("front", "wrist")):
                p = fixtures.make_video(os.path.join(work, f"{ep.id}-{cam}.mp4"), seconds=8.0 + (0.2 * j), variant=i + j)
                svc_media.register_object(db, ep, p, "video", f"{cam}.mp4", camera=cam, content_type="video/mp4", user_id=owner.id)
                os.remove(p)
            tp = fixtures.make_telemetry(os.path.join(work, f"{ep.id}-telemetry.json"))
            svc_media.register_object(db, ep, tp, "telemetry", "telemetry.json", content_type="application/json", user_id=owner.id)
            os.remove(tp)
            emit(db, "episode.ingested", {"episode_id": str(ep.id)}, ep.correlation_id)
            audit(db, Actor("user", owner.id), "episode.created", "episode", ep.id, episode=ep, data={"name": ep.name, "seed": True})
        ids.update(project_id=str(pr.id), batch_id=str(batch.id))
    print("demo data created. Sign in as one of: " + ", ".join(f"{n}@demo.test" for n in DEMO_USERS))
    print("(sign-in links for these addresses appear in the dev mailbox: GET /api/dev/mailbox)")
    return ids


def first_run(email: str, org_name: str, episodes: int = 3) -> dict:
    """Production first run: make `email` the owner of `org_name` and give it a sample project with a few generated
    two-camera episodes (synthetic shapes, no real footage) so every workflow can be tried immediately. Idempotent."""
    storage.ensure_bucket()
    ids = bootstrap(email, org_name)
    work = fixtures.workdir("first-run")
    name = "Sample: tabletop pick and place"
    with session_scope() as db:
        org_id = uuid.UUID(ids["org_id"])
        if db.scalar(select(Project.id).where(Project.org_id == org_id, Project.name == name)):
            print("sample project already present")
            return ids
        owner = db.get(User, uuid.UUID(ids["user_id"]))
        # generated shapes are not robot footage: keep a real (paid) vision model out of this project
        pr, task, sch, pol = create_project_with_defaults(db, org_id, name, owner.id,
                                                          {"data_license": "synthetic fixtures generated by this project", "commercial_use": True,
                                                           "machine_reviewers": ["deterministic", "mock_vlm"]})
        batch = Batch(id=uuid.uuid4(), project_id=pr.id, task_definition_id=task.id, schema_id=sch.id, qa_policy_id=pol.id, name="Sample batch A")
        db.add(batch)
        db.flush()
        for i in range(episodes):
            ep = Episode(id=uuid.uuid4(), project_id=pr.id, batch_id=batch.id, name=f"sample-episode-{i + 1:03d}", correlation_id=uuid.uuid4().hex,
                         task_instruction="Pick up the block and place it in the bowl.", created_by=owner.id,
                         meta={"source": "synthetic", "robot": "sim-arm-7dof", "platform": "fixture-generator", "episode_index": i})
            db.add(ep)
            db.flush()
            for j, cam in enumerate(("front", "wrist")):
                p = fixtures.make_video(os.path.join(work, f"{ep.id}-{cam}.mp4"), seconds=8.0 + (0.2 * j), variant=i + j)
                svc_media.register_object(db, ep, p, "video", f"{cam}.mp4", camera=cam, content_type="video/mp4", user_id=owner.id)
                os.remove(p)
            tp = fixtures.make_telemetry(os.path.join(work, f"{ep.id}-telemetry.json"))
            svc_media.register_object(db, ep, tp, "telemetry", "telemetry.json", content_type="application/json", user_id=owner.id)
            os.remove(tp)
            emit(db, "episode.ingested", {"episode_id": str(ep.id)}, ep.correlation_id)
            audit(db, Actor("user", owner.id), "episode.created", "episode", ep.id, episode=ep, data={"name": ep.name, "seed": True})
        ids.update(project_id=str(pr.id), batch_id=str(batch.id))
    print(f"owner and sample project created ({episodes} episodes are being processed). Sign in at {get_settings().app_base_url}")
    return ids


def import_dataset(fmt: str, path: str, project: str, batch_name: str, owner_email: str, license_note: str, commercial_use: bool,
                   limit: int = 3, episodes: list[int] | None = None) -> dict:
    """Load up to `limit` (max 3 by default policy) episodes of an external dataset sample into a new batch."""
    from .importers import datasets
    if fmt not in datasets.ADAPTERS:
        raise SystemExit(f"unknown format '{fmt}'; choose one of {', '.join(datasets.ADAPTERS)}")
    storage.ensure_bucket()
    work = fixtures.workdir("import")
    bundles = datasets.ADAPTERS[fmt](os.path.abspath(path), work, limit=limit, episodes=episodes)
    try:
        for b in bundles:
            datasets.check_time_bases(b)
            datasets.rescale_telemetry(b, work)
        with session_scope() as db:
            owner = db.scalar(select(User).where(User.email == owner_email.lower()))
            if owner is None:
                raise SystemExit(f"no user {owner_email}; run bootstrap/seed-demo first")
            org_id = db.scalar(select(OrgMembership.org_id).where(OrgMembership.user_id == owner.id, OrgMembership.role == "owner"))
            if org_id is None:
                raise SystemExit(f"{owner_email} does not own an organization")
            pr = db.scalar(select(Project).where(Project.org_id == org_id, Project.name == project))
            if pr is None:
                pr, task, sch, pol = create_project_with_defaults(db, org_id, project, owner.id, {"data_license": license_note, "commercial_use": commercial_use})
                if fmt in datasets.SCHEMAS:
                    sch = AnnotationSchema(id=uuid.uuid4(), task_definition_id=task.id, version=2, definition=datasets.SCHEMAS[fmt], created_by=owner.id)
                    db.add(sch)
                    task.current_schema_id = sch.id
                for name, roles in DEMO_USERS.items():       # give the demo team access when it exists
                    u = db.scalar(select(User).where(User.email == f"{name}@demo.test"))
                    if u is not None and db.scalar(select(OrgMembership.id).where(OrgMembership.org_id == org_id, OrgMembership.user_id == u.id)):
                        for r in roles:
                            if r != "admin":
                                db.add(ProjectMembership(project_id=pr.id, user_id=u.id, role=r))
            else:
                task = db.scalar(select(TaskDefinition).where(TaskDefinition.project_id == pr.id))
                pol = db.scalar(select(QAPolicy).where(QAPolicy.project_id == pr.id))
            batch = Batch(id=uuid.uuid4(), project_id=pr.id, task_definition_id=task.id, schema_id=task.current_schema_id, qa_policy_id=pol.id, name=batch_name)
            db.add(batch)
            db.flush()
            report = datasets.load(db, batch, bundles, owner.id, license_note)
            return {"project_id": str(pr.id), "batch_id": str(batch.id), "episodes": report}
    finally:
        datasets.cleanup(bundles)


def set_god(email: str, on: bool = True) -> dict:
    """Grant (or remove) the god flag: the user may then switch to any role's perspective from the top bar.
    A new god who belongs to no organization is added to the first one as a plain member, so they can sign in."""
    email = normalize_email(email)
    with session_scope() as db:
        u = db.scalar(select(User).where(User.email == email))
        if u is None:
            if not on:
                return {"email": email, "is_god": False, "note": "no such user"}
            u = get_or_create_user(db, email)
        if on and db.scalar(select(OrgMembership.id).where(OrgMembership.user_id == u.id)) is None:
            org = db.scalar(select(Organization).order_by(Organization.created_at))
            if org is None:
                sys.exit("no organization exists yet; run first-run first")
            db.add(OrgMembership(org_id=org.id, user_id=u.id, role="member"))
        if u.is_god != on:
            u.is_god = on
            audit(db, Actor.system(), "god.granted" if on else "god.revoked", "user", u.id, data={"email": email})
        return {"email": email, "is_god": u.is_god, "user_id": str(u.id)}


def check() -> None:
    s = get_settings()
    from .reviewers import REGISTRY
    out = {"app_env": s.app_env, "app_base_url": s.app_base_url, "email_mode": email_mode(), "cookie_secure": s.cookie_secure,
           "object_storage_reachable": storage.storage_ok(),
           "machine_reviewers": {n: dict(zip(("available", "reason"), c().available())) for n, c in REGISTRY.items()},
           "enabled_reviewers": s.machine_reviewers, "snowflake_enabled": s.snowflake_enabled,
           "production_config_problems": s.validate_for_production()}
    print(json.dumps(out, indent=2))


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="das")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate")
    b = sub.add_parser("bootstrap")
    b.add_argument("--email", default=get_settings().bootstrap_owner_email)
    b.add_argument("--org", default="My Organization")
    sd = sub.add_parser("seed-demo")
    sd.add_argument("--episodes", type=int, default=3)
    fr = sub.add_parser("first-run", help="create the owner account and a sample project (safe to repeat)")
    fr.add_argument("--email", required=True)
    fr.add_argument("--org", default="My Organization")
    fr.add_argument("--episodes", type=int, default=3)
    sp = sub.add_parser("sam-preannotate", help="suggest boxes with SAM 3.1 for one episode (project must define settings.sam.concepts)")
    sp.add_argument("--episode", required=True)
    sub.add_parser("sam-usage", help="what SAM 3.1 calls have cost so far, from the local ledger")
    sg = sub.add_parser("set-god", help="let a user switch to any role's perspective (--off to remove)")
    sg.add_argument("--email", required=True, nargs="+")
    sg.add_argument("--off", action="store_true")
    sub.add_parser("check")
    ws = sub.add_parser("warehouse-sync")
    ws.add_argument("--out", default=None)
    im = sub.add_parser("import-dataset", help="load a small local sample of an external dataset (see docs/dataset-validation-report.md)")
    im.add_argument("--format", required=True)
    im.add_argument("--path", required=True)
    im.add_argument("--project", required=True)
    im.add_argument("--batch", default="Imported sample")
    im.add_argument("--owner", default="owner@demo.test")
    im.add_argument("--license", default="", help="license note recorded on the project and every imported episode")
    im.add_argument("--non-commercial", action="store_true", help="mark the project as not cleared for commercial use")
    im.add_argument("--limit", type=int, default=3)
    im.add_argument("--episodes", type=int, nargs="*")
    a = ap.parse_args(argv)
    if a.cmd == "migrate":
        migrate()
    elif a.cmd == "bootstrap":
        if not a.email:
            sys.exit("--email (or BOOTSTRAP_OWNER_EMAIL) is required")
        print(json.dumps(bootstrap(a.email, a.org)))
    elif a.cmd == "first-run":
        print(json.dumps(first_run(a.email, a.org, a.episodes)))
    elif a.cmd == "seed-demo":
        seed_demo(a.episodes)
    elif a.cmd == "import-dataset":
        print(json.dumps(import_dataset(a.format, a.path, a.project, a.batch, a.owner, a.license, not a.non_commercial, a.limit, a.episodes), indent=1))
    elif a.cmd == "sam-preannotate":
        from . import svc_sam
        with session_scope() as db:
            print(json.dumps(svc_sam.preannotate(db, uuid.UUID(a.episode), force=True)))
    elif a.cmd == "sam-usage":
        from .integrations import sam
        print(json.dumps({"spent_usd": sam.spent_usd(), "limit_usd": get_settings().sam_max_spend_usd}))
    elif a.cmd == "set-god":
        for e in a.email:
            print(json.dumps(set_god(e, not a.off)))
    elif a.cmd == "check":
        check()
    elif a.cmd == "warehouse-sync":
        from .integrations import warehouse
        print(json.dumps(warehouse.sync(a.out), indent=2, default=str))


if __name__ == "__main__":
    main()
