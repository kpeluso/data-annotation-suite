"""Create the "Robot demo: DROID + SAM 3.1" project in the running installation and import the DROID sample episode
(dataset-samples/droid, CC BY 4.0) into it. The project opts into SAM: suggested boxes when an episode becomes ready, and
the SAM box-checking reviewer after submission. Run with: scripts/prod.sh py ../scripts/setup_sam_demo.py"""
import glob
import os
import sys
import uuid

from sqlalchemy import select

from das import cli
from das.db import session_scope
from das.models import OrgMembership, Project, User

NAME = "Robot demo: DROID + SAM 3.1"
SETTINGS = {"data_license": "DROID (CC BY 4.0)", "commercial_use": True,
            "machine_reviewers": ["deterministic", "mock_vlm", "sam"],
            "sam": {"preannotate": True, "track": "objects", "cameras": "all",
                    "concepts": {"gripper": "robot arm", "container": "bowl", "target_object": "toy"}}}
root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dataset-samples", "droid")
eps = sorted(glob.glob(os.path.join(root, "episode_*")))
if not eps:
    sys.exit("no DROID sample under dataset-samples/droid")
with session_scope() as db:
    row = db.execute(select(User, OrgMembership.org_id).join(OrgMembership, OrgMembership.user_id == User.id)
                     .where(OrgMembership.role == "owner", ~User.email.like("%.invalid"), ~User.email.like("%@demo.test"))
                     .order_by(User.created_at)).first()
    if row is None:
        sys.exit("no owner account yet: run first-run")
    owner, org_id = row
    email = owner.email
    if db.scalar(select(Project.id).where(Project.org_id == org_id, Project.name == NAME)):
        sys.exit("demo project already exists")
    cli.create_project_with_defaults(db, org_id, NAME, owner.id, SETTINGS)
r = cli.import_dataset("droid_raw", root if len(eps) > 1 else eps[0], NAME, "DROID sample", email, "DROID (CC BY 4.0)", True, limit=1)
print(NAME, "->", [(e.get("name"), e.get("warnings")) for e in r["episodes"]])
