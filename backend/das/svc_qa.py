"""Batch quality gate: metrics, policy checks, reproducible recorded results, explicit decisions.

Reproducibility: a BatchQualityResult stores the policy snapshot + version id, an `as_of` timestamp and,
per episode, the exact approved revision evaluated. `compute()` is a pure function of immutable rows
(revisions, reviews, adjudications, transitions) created at or before `as_of`, so `verify()` can recompute
the same metrics later and compare.

Reminder encoded in the UI and docs: agreement is not correctness - agreement metrics are reported next
to defect/adjudication metrics and are not, by default, an acceptance threshold.
"""
import statistics
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import anno
from .audit import Actor, audit, emit
from .errors import conflict, invalid
from .models import (Adjudication, AnnotationAssignment, AnnotationRevision, AnnotationSchema, Batch, BatchQualityResult,
                     Episode, EpisodeQualityResult, MediaStream, ReviewerProvenance, ReviewFinding, ReviewSubmission,
                     WorkflowTransition, User)
from .reviewers.deterministic import CRITICAL_CODES
from .statemachine import transition_batch, transition_episode
from .svc_review import ASSIGNED_REVIEWER_TYPES, compare_payloads, policy_for

RESOLVED_STATES = {"episode_approved", "batch_qa", "accepted", "exported"}
OPS = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, "<": lambda a, b: a < b, "==": lambda a, b: a == b}
SEVS = ("critical", "major", "minor")


def _rate(n, d):
    return None if not d else round(n / d, 6)


def _median(xs):
    return None if not xs else round(statistics.median(xs), 3)


def blockers(db: Session, batch: Batch, policy: dict) -> list[dict]:
    out = []
    eps = list(db.scalars(select(Episode).where(Episode.batch_id == batch.id)))
    if not eps:
        out.append({"code": "empty_batch", "message": "the batch has no episodes"})
    if policy["batch"].get("require_all_resolved", True):
        pending = Counter(e.state for e in eps if e.state not in RESOLVED_STATES | {"indeterminate", "ingest_failed"})
        for state, n in sorted(pending.items()):
            out.append({"code": "unresolved_episodes", "state": state, "count": n,
                        "message": f"{n} episode(s) still in '{state}'"})
    failed = sum(1 for e in eps if e.state == "ingest_failed")
    if failed:
        out.append({"code": "ingest_failed", "count": failed, "severity": "warning",
                    "message": f"{failed} episode(s) failed ingestion and are excluded from the gate"})
    return out


def compute(db: Session, batch: Batch, policy: dict, as_of: datetime | None = None, snapshot: dict | None = None):
    """Returns (metrics, per_episode, inputs). `snapshot` = {episode_id: {"state","approved_revision_id"}} pins
    the episode set when re-verifying a recorded result."""
    as_of = as_of or datetime.now(timezone.utc)
    schema = db.get(AnnotationSchema, batch.schema_id).definition
    r = policy["routing"]
    eps = list(db.scalars(select(Episode).where(Episode.batch_id == batch.id).order_by(Episode.created_at, Episode.id)))
    if snapshot is not None:
        eps = [e for e in eps if str(e.id) in snapshot]
    ep_ids = [e.id for e in eps]
    in_ids = lambda col: col.in_(ep_ids) if ep_ids else col.is_(None)  # noqa: E731

    revs = {rv.id: rv for rv in db.scalars(select(AnnotationRevision).where(in_ids(AnnotationRevision.episode_id)))}
    subs = [s for s in db.scalars(select(ReviewSubmission).where(in_ids(ReviewSubmission.episode_id)).order_by(ReviewSubmission.created_at))
            if s.created_at <= as_of]
    provs = {p.id: p for p in db.scalars(select(ReviewerProvenance).where(ReviewerProvenance.id.in_([s.provenance_id for s in subs] or [uuid.uuid4()])))}
    finds = defaultdict(list)
    for f in db.scalars(select(ReviewFinding).where(in_ids(ReviewFinding.episode_id))):
        finds[f.submission_id].append(f)
    adjs = defaultdict(list)
    for a in db.scalars(select(Adjudication).where(in_ids(Adjudication.episode_id)).order_by(Adjudication.created_at)):
        if a.status == "resolved" and a.resolved_at <= as_of:
            adjs[a.episode_id].append(a)
    trans = defaultdict(list)
    for t in db.scalars(select(WorkflowTransition).where(WorkflowTransition.entity_type == "episode", in_ids(WorkflowTransition.entity_id))
                        .order_by(WorkflowTransition.created_at)):
        if t.created_at <= as_of:
            trans[t.entity_id].append(t)
    annotators = {a.episode_id: a.annotator_id for a in db.scalars(select(AnnotationAssignment).where(
        in_ids(AnnotationAssignment.episode_id), AnnotationAssignment.status != "cancelled").order_by(AnnotationAssignment.created_at))}
    cams = defaultdict(list)
    for s in db.scalars(select(MediaStream).where(in_ids(MediaStream.episode_id))):
        cams[s.episode_id].append(s.camera)

    per_episode, inputs_eps = [], []
    by_cat, by_class, by_cam = Counter(), Counter(), Counter()
    per_annot = defaultdict(lambda: {"episodes": 0, "approved": 0, "first_pass": 0, "reworked": 0, "confirmed_defects": 0})
    per_rev = defaultdict(lambda: {"reviews": 0, "rejects": 0, "upheld": 0, "overturned": 0, "blind_passes": 0, "blind_agreements": 0})
    per_model = defaultdict(lambda: {"reviews": 0, "tp": 0, "fp": 0, "fn": 0, "tn": 0})
    t_annot, t_review, t_cycle = [], [], []
    n = dict(total=0, approved=0, passed=0, indeterminate=0, ingest_failed=0, first_pass=0, adjudicated=0, reworked=0,
             human_reviewed=0, reviewed=0, blind=0, blind_agree=0)
    agent_users = set(db.scalars(select(User.id).where(User.is_agent.is_(True))))
    found = {s: 0 for s in SEVS}
    residual = {s: 0 for s in SEVS}
    completeness_vals = []

    for ep in eps:
        state = snapshot[str(ep.id)]["state"] if snapshot else ep.state
        appr_id = (uuid.UUID(snapshot[str(ep.id)]["approved_revision_id"]) if snapshot[str(ep.id)]["approved_revision_id"] else None) \
            if snapshot else ep.approved_revision_id
        if state == "ingest_failed":
            n["ingest_failed"] += 1
            continue
        n["total"] += 1
        ep_subs = [s for s in subs if s.episode_id == ep.id]
        human_final = [s for s in ep_subs if s.reviewer_type in ASSIGNED_REVIEWER_TYPES and s.phase == "final"]  # assigned reviewer: person or agent
        ep_adjs = adjs[ep.id]
        annot = annotators.get(ep.id)
        pa = per_annot[str(annot)] if annot else None
        if pa:
            pa["episodes"] += 1

        # ---- ground truth per revision: was the annotator's revision confirmed defective?
        truth: dict[uuid.UUID, bool] = {}
        confirmed = []  # (severity, category, finding)
        adj_by_rev = {a.revision_id: a for a in ep_adjs}
        for s in human_final:
            fs = [f for f in finds[s.id] if f.kind in ("reject", "correction")]
            a = adj_by_rev.get(s.revision_id)
            reviewer = str(provs[s.provenance_id].user_id)
            per_rev[reviewer]["reviews"] += 1
            per_rev[reviewer]["rejects"] += s.verdict == "reject"
            if a is not None:
                if a.decision == "accept_annotator":
                    truth[s.revision_id] = False
                    per_rev[reviewer]["overturned"] += bool(fs or (a.disagreement or {}).get("label_diffs"))
                elif a.decision in ("accept_reviewer", "corrected", "return_for_rework"):
                    truth[s.revision_id] = True
                    per_rev[reviewer]["upheld"] += 1
                    if fs:
                        confirmed += [(f.severity, f.category, f) for f in fs]
                    else:  # dispute came from the blind pass / machine conflict rather than explicit findings
                        confirmed.append(("major", "adjudicated_disagreement", None))
            elif s.verdict == "reject" or fs:
                truth[s.revision_id] = True
                per_rev[reviewer]["upheld"] += 1
                confirmed += [(f.severity, f.category, f) for f in fs]
            elif s.verdict == "approve":
                truth[s.revision_id] = False
        # blind agreement (first-round independent passes only)
        for b in [s for s in ep_subs if s.reviewer_type in ASSIGNED_REVIEWER_TYPES and s.phase == "blind"]:
            rv = revs.get(b.revision_id)
            if rv is None:
                continue
            cmp = compare_payloads(schema, rv.payload, b.independent_payload, r.get("compare_tracks", []), float(r.get("segment_iou_threshold", 0.5)))
            agree = not cmp["label_diffs"] and not cmp["segment_diffs"]
            n["blind"] += 1
            n["blind_agree"] += agree
            reviewer = str(provs[b.provenance_id].user_id)
            per_rev[reviewer]["blind_passes"] += 1
            per_rev[reviewer]["blind_agreements"] += agree
        # machine reviewers vs adjudicated/reviewed ground truth
        for s in ep_subs:
            if s.reviewer_type in ASSIGNED_REVIEWER_TYPES or s.revision_id not in truth:
                continue
            p = provs[s.provenance_id]
            key = f"{s.reviewer_type}:{p.provider}:{p.model}"
            pm = per_model[key]
            pm["reviews"] += 1
            pred, actual = s.verdict == "reject", truth[s.revision_id]
            pm["tp" if pred and actual else "fp" if pred else "fn" if actual else "tn"] += 1

        sev_found = {sv for sv, _, _ in confirmed}
        for sv in SEVS:
            found[sv] += sv in sev_found
        for sv, cat, f in confirmed:
            by_cat[cat] += 1
            if f is not None:
                rv = revs.get(next((s.revision_id for s in human_final if s.id == f.submission_id), None))
                item = next((i for i in (rv.payload.get("items", []) if rv else []) if i.get("id") == f.target_ref), None) if f.target_type == "item" else None
                by_class[(item or {}).get("label") or (f"field:{f.target_ref}" if f.target_type == "field" else "episode")] += 1
                by_cam[f.stream or (item or {}).get("stream") or "unspecified"] += 1
        if pa:
            pa["confirmed_defects"] += len(confirmed)

        reworked = any(t.to_state == "rework" for t in trans[ep.id])
        n["reworked"] += reworked
        n["adjudicated"] += bool(ep_adjs)
        if pa:
            pa["reworked"] += reworked
        # human coverage counts only people; an agent's review or adjudication never satisfies it
        if any(s.reviewer_type == "human" for s in human_final) or any(a.adjudicator_id not in agent_users for a in ep_adjs):
            n["human_reviewed"] += 1
        if human_final or ep_adjs:
            n["reviewed"] += 1

        # ---- cycle times
        tl = trans[ep.id]
        first = lambda to: next((t.created_at for t in tl if t.to_state == to), None)  # noqa: E731
        if first("annotating") and first("submitted"):
            t_annot.append((first("submitted") - first("annotating")).total_seconds())
        if first("independent_review"):
            nxt = next((t.created_at for t in tl if t.from_state == "independent_review"), None)
            if nxt:
                t_review.append((nxt - first("independent_review")).total_seconds())
        if first("episode_approved"):
            t_cycle.append((first("episode_approved") - ep.created_at).total_seconds())

        # ---- the approved revision: residual deterministic defects + completeness
        row = {"episode_id": str(ep.id), "name": ep.name, "state": state, "revision_id": str(appr_id) if appr_id else None,
               "passed": False, "rework_count": sum(1 for t in tl if t.to_state == "rework"), "adjudicated": bool(ep_adjs),
               "confirmed_defects": [{"severity": sv, "category": c} for sv, c, _ in confirmed], "residual_issues": [], "completeness": None}
        if state == "indeterminate":
            n["indeterminate"] += 1
        elif state in RESOLVED_STATES and appr_id in revs:
            n["approved"] += 1
            rv = revs[appr_id]
            issues = [i for i in anno.validate_payload(schema, rv.payload, ep.duration_s, cams[ep.id]) if i["severity"] == "error"]
            sev_res = {("critical" if i["code"] in CRITICAL_CODES else "major") for i in issues}
            for sv in sev_res:
                residual[sv] += 1
            comp = anno.completeness(schema, rv.payload)
            completeness_vals.append(comp)
            row.update(passed=not issues, residual_issues=[{"code": i["code"], "message": i["message"]} for i in issues], completeness=comp)
            n["passed"] += not issues
            fp = not reworked and rv.origin == "annotator"
            n["first_pass"] += fp
            if pa:
                pa["approved"] += 1
                pa["first_pass"] += fp
        per_episode.append(row)
        inputs_eps.append({"episode_id": str(ep.id), "state": state, "approved_revision_id": str(appr_id) if appr_id else None,
                           "payload_sha256": revs[appr_id].payload_sha256 if appr_id in revs else None,
                           "review_submission_ids": sorted(str(s.id) for s in ep_subs),
                           "adjudication_ids": sorted(str(a.id) for a in ep_adjs)})

    tot = n["total"]
    for v in per_model.values():
        v["precision"] = _rate(v["tp"], v["tp"] + v["fp"])
        v["recall"] = _rate(v["tp"], v["tp"] + v["fn"])
    for v in per_rev.values():
        v["blind_agreement_rate"] = _rate(v["blind_agreements"], v["blind_passes"])
    for v in per_annot.values():
        v["first_pass_rate"] = _rate(v["first_pass"], v["episodes"])
    metrics = {
        "episodes_total": tot, "episodes_approved": n["approved"], "episodes_passed": n["passed"],
        "episodes_indeterminate": n["indeterminate"], "episodes_ingest_failed": n["ingest_failed"],
        "schema_completeness": None if not completeness_vals else round(sum(completeness_vals) / len(completeness_vals), 6),
        "episode_pass_rate": _rate(n["passed"], tot),
        "first_pass_rate": _rate(n["first_pass"], tot),
        "indeterminate_rate": _rate(n["indeterminate"], tot),
        "found_critical_defect_rate": _rate(found["critical"], tot), "found_major_defect_rate": _rate(found["major"], tot),
        "found_minor_defect_rate": _rate(found["minor"], tot),
        "residual_critical_defect_rate": _rate(residual["critical"], tot), "residual_major_defect_rate": _rate(residual["major"], tot),
        "reviewer_agreement_rate": _rate(n["blind_agree"], n["blind"]),
        "reviewer_disagreement_rate": None if not n["blind"] else round(1 - n["blind_agree"] / n["blind"], 6),
        "adjudication_rate": _rate(n["adjudicated"], tot), "rework_rate": _rate(n["reworked"], tot),
        "human_review_coverage": _rate(n["human_reviewed"], tot),
        "review_coverage": _rate(n["reviewed"], tot),   # reviewed or adjudicated by anyone assigned: person or AI agent
        "median_annotation_seconds": _median(t_annot), "median_review_seconds": _median(t_review), "median_cycle_seconds": _median(t_cycle),
        "per_annotator": dict(per_annot), "per_reviewer": dict(per_rev), "per_model": dict(per_model),
        "strata": {"defects_by_category": dict(by_cat), "defects_by_annotation_class": dict(by_class), "defects_by_camera": dict(by_cam),
                   "task_definition_id": str(batch.task_definition_id), "project_id": str(batch.project_id)},
        "notes": ["Agreement is not proof of correctness: two people can agree and both be wrong.",
                  "per_model precision/recall treat 'verdict == reject' as a positive and use human review / adjudication outcomes as ground truth; "
                  "they are null where no ground truth exists."],
    }
    inputs = {"as_of": as_of.isoformat(), "episodes": inputs_eps}
    return metrics, per_episode, inputs


def evaluate(policy: dict, metrics: dict) -> tuple[list[dict], str]:
    checks = []
    for t in policy["batch"].get("thresholds", []):
        v = metrics.get(t["metric"])
        ok = v is not None and OPS[t["op"]](v, t["value"])
        checks.append({"metric": t["metric"], "op": t["op"], "threshold": t["value"], "value": v, "passed": ok,
                       "on_fail": t.get("on_fail", "rework"), "note": None if v is not None else "metric not measurable for this batch"})
    failing = [c for c in checks if not c["passed"]]
    rec = "reject" if any(c["on_fail"] == "reject" for c in failing) else ("rework" if failing else "accept")
    return checks, rec


def request_run(db: Session, batch: Batch, user_id) -> None:
    if batch.status not in ("open", "rework", "batch_qa"):
        raise conflict(f"batch is '{batch.status}'; the quality gate cannot run")
    _, policy = policy_for(db, batch)
    hard = [b for b in blockers(db, batch, policy) if b.get("severity") != "warning"]
    if hard:
        raise conflict("the batch is not ready for the quality gate", "qa_blocked", {"blockers": hard})
    audit(db, Actor("user", user_id), "batch.qa_requested", "batch", batch.id, project_id=batch.project_id, batch_id=batch.id)
    emit(db, "batch.qa.requested", {"batch_id": str(batch.id), "requested_by": str(user_id)})


def run(db: Session, batch: Batch, requested_by=None) -> BatchQualityResult:
    """Executed by the batch-QA workflow with the batch row locked."""
    pv, policy = policy_for(db, batch)
    system = Actor.system()
    if batch.status in ("open", "rework"):
        transition_batch(db, batch, "batch_qa", system, "quality gate started")
    for ep in db.scalars(select(Episode).where(Episode.batch_id == batch.id, Episode.state == "episode_approved").with_for_update()):
        transition_episode(db, ep, "batch_qa", system, "included in batch quality gate")
    db.flush()
    metrics, per_episode, inputs = compute(db, batch, policy)
    checks, rec = evaluate(policy, metrics)
    for old in db.scalars(select(BatchQualityResult).where(BatchQualityResult.batch_id == batch.id, BatchQualityResult.status == "computed")):
        old.status = "superseded"
    res = BatchQualityResult(
        id=uuid.uuid4(), batch_id=batch.id, policy_version_id=pv.id if pv else None, policy_snapshot=policy, metrics=metrics,
        checks=checks, blockers=blockers(db, batch, policy), recommended_outcome=rec, requested_by=requested_by,
        inputs_sha256=anno.canonical_sha256({"policy": policy, "inputs": inputs}))
    res.metrics = {**metrics, "_inputs": inputs}
    db.add(res)
    db.flush()
    for row in per_episode:
        db.add(EpisodeQualityResult(batch_result_id=res.id, episode_id=uuid.UUID(row["episode_id"]),
                                    revision_id=uuid.UUID(row["revision_id"]) if row["revision_id"] else None,
                                    passed=row["passed"], metrics=row, inputs={"state": row["state"]}))
    audit(db, system, "batch.qa_computed", "batch_quality_result", res.id, project_id=batch.project_id, batch_id=batch.id,
          data={"recommended_outcome": rec, "policy_version_id": str(pv.id) if pv else None, "inputs_sha256": res.inputs_sha256,
                "failing_checks": [c["metric"] for c in checks if not c["passed"]]})
    emit(db, "batch.qa.completed", {"batch_id": str(batch.id), "result_id": str(res.id), "recommended_outcome": rec})
    return res


def verify(db: Session, res: BatchQualityResult) -> dict:
    """Recompute a recorded result from immutable inputs and report whether it reproduces."""
    batch = db.get(Batch, res.batch_id)
    inputs = res.metrics.get("_inputs", {})
    snapshot = {e["episode_id"]: e for e in inputs.get("episodes", [])}
    # ingest_failed episodes are not in the snapshot; they do not affect any rate
    metrics, _, re_inputs = compute(db, batch, res.policy_snapshot, datetime.fromisoformat(inputs["as_of"]), snapshot)
    recorded = {k: v for k, v in res.metrics.items() if k not in ("_inputs", "episodes_ingest_failed")}
    metrics.pop("episodes_ingest_failed", None)
    diffs = sorted(k for k in recorded if recorded[k] != metrics.get(k))
    checks, rec = evaluate(res.policy_snapshot, {**metrics, "episodes_ingest_failed": res.metrics.get("episodes_ingest_failed")})
    sha = anno.canonical_sha256({"policy": res.policy_snapshot, "inputs": re_inputs})
    return {"reproduced": not diffs and rec == res.recommended_outcome and sha == res.inputs_sha256, "metric_differences": diffs,
            "recomputed_outcome": rec, "recorded_outcome": res.recommended_outcome,
            "inputs_sha256_matches": sha == res.inputs_sha256}


def decide(db: Session, batch: Batch, res: BatchQualityResult, user_id, outcome: str, rationale: str | None,
           rework_episode_ids: list[uuid.UUID] | None = None) -> BatchQualityResult:
    if outcome not in ("accept", "reject", "rework"):
        raise invalid("outcome must be accept, reject or rework")
    if batch.status != "batch_qa" or res.status != "computed":
        raise conflict("there is no computed quality result awaiting a decision for this batch")
    override = outcome != res.recommended_outcome
    if override and not (rationale and len(rationale.strip()) >= 10):
        raise invalid(f"the gate recommends '{res.recommended_outcome}'. Overriding it requires a rationale of at least 10 characters.",
                      code="override_rationale_required")
    actor = Actor("user", user_id)
    eps = list(db.scalars(select(Episode).where(Episode.batch_id == batch.id, Episode.state == "batch_qa").with_for_update()))
    if outcome == "rework":
        failing = {r.episode_id for r in db.scalars(select(EpisodeQualityResult).where(
            EpisodeQualityResult.batch_result_id == res.id, EpisodeQualityResult.passed.is_(False)))}
        targets = set(rework_episode_ids or []) or failing
        targets &= {e.id for e in eps}
        if not targets:
            raise invalid("choose which episodes to send back for rework (none failed automatically)", code="rework_targets_required")
        for ep in eps:
            if ep.id in targets:
                ep.approved_revision_id = None
                transition_episode(db, ep, "rework", actor, rationale or "batch quality gate: rework", {"batch_result_id": str(res.id)})
            else:
                transition_episode(db, ep, "episode_approved", actor, "batch returned for rework; this episode keeps its approval",
                                   {"batch_result_id": str(res.id)})
    else:
        to = "accepted" if outcome == "accept" else "rejected"
        for ep in eps:
            transition_episode(db, ep, to, actor, rationale or f"batch {to}", {"batch_result_id": str(res.id)})
    transition_batch(db, batch, {"accept": "accepted", "reject": "rejected", "rework": "rework"}[outcome], actor, rationale or "",
                     {"batch_result_id": str(res.id), "recommended": res.recommended_outcome, "override": override})
    res.status, res.outcome, res.is_override, res.decided_by = "decided", outcome, override, user_id
    res.decision_rationale = rationale
    res.decided_at = datetime.now(timezone.utc)
    batch.decided_result_id = res.id
    audit(db, actor, "batch.qa_decided", "batch_quality_result", res.id, project_id=batch.project_id, batch_id=batch.id,
          rationale=rationale, data={"outcome": outcome, "recommended": res.recommended_outcome, "override": override,
                                     "policy_version_id": str(res.policy_version_id) if res.policy_version_id else None,
                                     "inputs_sha256": res.inputs_sha256})
    return res


def withdraw(db: Session, batch: Batch, user_id) -> None:
    if batch.status != "batch_qa":
        raise conflict("the batch is not in the quality gate")
    actor = Actor("user", user_id)
    for ep in db.scalars(select(Episode).where(Episode.batch_id == batch.id, Episode.state == "batch_qa").with_for_update()):
        transition_episode(db, ep, "episode_approved", actor, "quality gate withdrawn")
    for old in db.scalars(select(BatchQualityResult).where(BatchQualityResult.batch_id == batch.id, BatchQualityResult.status == "computed")):
        old.status = "superseded"
    transition_batch(db, batch, "open", actor, "quality gate withdrawn")
