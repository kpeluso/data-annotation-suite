"""Independent review (human + machine), disagreement routing and adjudication."""
import copy
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import anno
from .audit import Actor, audit, emit
from .errors import conflict, forbidden, invalid
from .models import (Adjudication, AdjudicationFinding, AnnotationRevision, Batch, Episode, MediaStream, QAPolicy,
                     QAPolicyVersion, ReviewAssignment, ReviewerProvenance, ReviewFinding, ReviewSubmission, SensorStream, User)
from .reviewers import ReviewContext, ReviewResult
from .statemachine import transition_episode
from .svc_annotation import create_system_revision, schema_for, stream_names

COMPARABLE_FIELD_TYPES = ("enum", "bool", "number")
# The assigned reviewer's own review: a person ("human") or an AI agent acting through its user ("agent").
# Everything else (deterministic, vlm, sam, argus) is an unassigned machine check that runs on every submission.
ASSIGNED_REVIEWER_TYPES = ("human", "agent")


def reviewer_kind(db: Session, user_id) -> str:
    u = db.get(User, user_id) if user_id else None
    return "agent" if (u is not None and u.is_agent) else "human"


def policy_for(db: Session, ep_or_batch) -> tuple[QAPolicyVersion | None, dict]:
    batch = ep_or_batch if isinstance(ep_or_batch, Batch) else db.get(Batch, ep_or_batch.batch_id)
    if batch.qa_policy_id:
        pol = db.get(QAPolicy, batch.qa_policy_id)
        if pol and pol.current_version_id:
            v = db.get(QAPolicyVersion, pol.current_version_id)
            return v, v.definition
    return None, copy.deepcopy(anno.DEFAULT_POLICY)


# ----------------------------------------------------------------------------- persistence of results
def record_review(db: Session, ep: Episode, revision_id, result: ReviewResult, *, user_id=None, assignment_id=None,
                  phase: str = "final", independent_payload: dict | None = None) -> ReviewSubmission:
    """Persist a normalized ReviewResult. Always INSERTs: reviews are immutable and a machine result
    never overwrites or edits human work."""
    prov = ReviewerProvenance(
        id=uuid.uuid4(), reviewer_type=result.reviewer_type, user_id=user_id, provider=result.provider, model=result.model,
        model_version=result.model_version, rubric_version=result.rubric_version, executed_at=datetime.now(timezone.utc),
        duration_ms=result.duration_ms, inputs=result.inputs, raw_output=result.raw_output)
    db.add(prov)
    sub = ReviewSubmission(
        id=uuid.uuid4(), episode_id=ep.id, revision_id=revision_id, assignment_id=assignment_id, provenance_id=prov.id,
        reviewer_type=result.reviewer_type, phase=phase, verdict=result.verdict if phase == "final" else None,
        confidence=result.confidence, summary=result.summary, independent_payload=independent_payload or {})
    db.add(sub)
    db.flush()
    for f in result.findings:
        db.add(ReviewFinding(submission_id=sub.id, episode_id=ep.id, **f.model_dump()))
    actor = Actor("user", user_id) if user_id else Actor("machine", None)
    audit(db, actor, f"review.{phase}_recorded", "review_submission", sub.id, episode=ep,
          data={"reviewer_type": result.reviewer_type, "provider": result.provider, "model": result.model,
                "verdict": sub.verdict, "finding_count": len(result.findings), "revision_id": str(revision_id)})
    return sub


def build_context(db: Session, ep: Episode, rev: AnnotationRevision, frame_provider=None) -> ReviewContext:
    streams = [{"camera": s.camera, "duration_s": s.duration_s, "fps": s.fps, "width": s.width, "height": s.height,
                "start_offset_s": s.start_offset_s}
               for s in db.scalars(select(MediaStream).where(MediaStream.episode_id == ep.id).order_by(MediaStream.position))]
    sensors = [{"name": s.name, "kind": s.kind, "stats": s.stats, "sample_count": s.sample_count, "rate_hz": s.rate_hz}
               for s in db.scalars(select(SensorStream).where(SensorStream.episode_id == ep.id))]
    return ReviewContext(episode_id=str(ep.id), revision_id=str(rev.id), task_instruction=ep.task_instruction,
                         schema=schema_for(db, ep).definition, payload=rev.payload, payload_sha256=rev.payload_sha256 or "",
                         duration_s=ep.duration_s, streams=streams, sensor_streams=sensors, frame_provider=frame_provider)


def machine_review_exists(db: Session, revision_id, reviewer_type: str, provider: str | None) -> bool:
    q = (select(ReviewSubmission.id).join(ReviewerProvenance, ReviewerProvenance.id == ReviewSubmission.provenance_id)
         .where(ReviewSubmission.revision_id == revision_id, ReviewSubmission.reviewer_type == reviewer_type))
    if provider:
        q = q.where(ReviewerProvenance.provider == provider)
    return db.scalar(q) is not None


# ----------------------------------------------------------------------------- human review
def is_god(db: Session, user_id) -> bool:
    """Gods are exempt from the independence rules (they may review / adjudicate their own work).
    Each such act is audited as `independence.waived_for_god`, so it stays visible in the trail."""
    u = db.get(User, user_id) if user_id else None
    return bool(u and u.is_god and u.is_active)


def assign_reviewer(db: Session, ep: Episode, reviewer_id, actor: Actor) -> ReviewAssignment:
    """Independence rule: the reviewer must never have authored an annotation revision for this episode
    and must not be its assigned annotator."""
    from .models import AnnotationAssignment
    authors = set(db.scalars(select(AnnotationRevision.author_id).where(AnnotationRevision.episode_id == ep.id)))
    annotators = set(db.scalars(select(AnnotationAssignment.annotator_id).where(
        AnnotationAssignment.episode_id == ep.id, AnnotationAssignment.status != "cancelled")))
    if reviewer_id in authors | annotators and not is_god(db, reviewer_id):
        raise invalid("the reviewer must be independent: this user annotated (or is assigned to annotate) the episode",
                      code="reviewer_not_independent")
    for old in db.scalars(select(ReviewAssignment).where(ReviewAssignment.episode_id == ep.id,
                                                         ReviewAssignment.status.in_(("pending", "active", "blind_submitted")))):
        old.status = "cancelled"
    latest = current_revision(db, ep)
    in_review = ep.state == "independent_review"
    asg = ReviewAssignment(id=uuid.uuid4(), episode_id=ep.id, reviewer_id=reviewer_id, assigned_by=actor.id,
                           revision_id=latest.id if (in_review and latest) else None,
                           status=_initial_review_status(db, ep, reviewer_id) if in_review else "pending")
    db.add(asg)
    audit(db, actor, "review.assigned", "review_assignment", asg.id, episode=ep, data={"reviewer_id": str(reviewer_id)})
    return asg


def current_revision(db: Session, ep: Episode) -> AnnotationRevision | None:
    return db.scalar(select(AnnotationRevision).where(AnnotationRevision.episode_id == ep.id, AnnotationRevision.status == "submitted",
                                                      AnnotationRevision.origin == "annotator")
                     .order_by(AnnotationRevision.revision_no.desc()))


def _initial_review_status(db: Session, ep: Episode, reviewer_id) -> str:
    """Blind pass is required on a reviewer's first look at an episode; re-review rounds after rework
    skip it (the reviewer has already seen the annotation, so a second 'blind' pass would not be blind)."""
    _, policy = policy_for(db, ep)
    if not policy["routing"].get("blind_review", True):
        return "blind_submitted"
    seen = db.scalar(select(ReviewSubmission.id).join(ReviewerProvenance, ReviewerProvenance.id == ReviewSubmission.provenance_id)
                     .where(ReviewSubmission.episode_id == ep.id, ReviewerProvenance.user_id == reviewer_id))
    return "blind_submitted" if seen else "active"


def open_review(db: Session, ep: Episode, rev: AnnotationRevision) -> ReviewAssignment | None:
    """Called by the workflow when an episode enters independent_review: activate the reviewer's assignment
    for this revision (creating a fresh row on re-review so each round is recorded)."""
    asg = db.scalar(select(ReviewAssignment).where(ReviewAssignment.episode_id == ep.id,
                                                   ReviewAssignment.status.in_(("pending", "active", "blind_submitted")))
                    .order_by(ReviewAssignment.created_at.desc()))
    if asg is None:
        prev = db.scalar(select(ReviewAssignment).where(ReviewAssignment.episode_id == ep.id, ReviewAssignment.status == "completed")
                         .order_by(ReviewAssignment.created_at.desc()))
        if prev is None:
            return None  # an admin still has to assign a reviewer; the episode waits in independent_review
        asg = ReviewAssignment(id=uuid.uuid4(), episode_id=ep.id, reviewer_id=prev.reviewer_id, assigned_by=prev.assigned_by)
        db.add(asg)
    asg.revision_id = rev.id
    asg.status = _initial_review_status(db, ep, asg.reviewer_id)
    return asg


def my_review_assignment(db: Session, ep: Episode, user_id) -> ReviewAssignment | None:
    return db.scalar(select(ReviewAssignment).where(ReviewAssignment.episode_id == ep.id, ReviewAssignment.reviewer_id == user_id,
                                                    ReviewAssignment.status.in_(("pending", "active", "blind_submitted")))
                     .order_by(ReviewAssignment.created_at.desc()))


def is_blinded(db: Session, ep: Episode, user_id) -> bool:
    """True while this user is a reviewer who has not yet completed the independent (blind) pass."""
    asg = my_review_assignment(db, ep, user_id)
    return asg is not None and asg.status in ("pending", "active")


def _assigned_result(db: Session, user_id, machine: dict | None, **kw) -> ReviewResult:
    """A ReviewResult for the assigned reviewer. `machine` carries an agent's model provenance."""
    m = machine or {}
    return ReviewResult(reviewer_type=reviewer_kind(db, user_id), provider=m.get("provider"), model=m.get("model"),
                        model_version=m.get("model_version"), rubric_version=m.get("rubric_version"),
                        raw_output=m.get("raw_output") or {}, duration_ms=m.get("duration_ms"), **kw)


def submit_blind(db: Session, ep: Episode, user_id, payload: dict, machine: dict | None = None) -> ReviewSubmission:
    asg = my_review_assignment(db, ep, user_id)
    if asg is None or ep.state != "independent_review":
        raise forbidden("you have no open review for this episode")
    if asg.status != "active":
        raise conflict("the independent pass was already submitted")
    payload = {"format": anno.ANNOTATION_FORMAT, "episode_labels": payload.get("episode_labels") or {}, "items": payload.get("items") or []}
    schema = schema_for(db, ep).definition
    # the blind pass must answer every required comparable episode field; items are optional
    missing = [f["key"] for f in schema.get("episode_fields", [])
               if f.get("required") and f["type"] in COMPARABLE_FIELD_TYPES and payload["episode_labels"].get(f["key"]) in (None, "")]
    if missing:
        raise invalid("answer every required episode field before submitting your independent pass", {"missing": missing})
    issues = [i for i in anno.validate_payload(schema, payload, ep.duration_s, stream_names(db, ep), final=False) if i["severity"] == "error"]
    if issues:
        raise invalid("your independent pass has validation errors", {"issues": issues}, "validation_failed")
    res = _assigned_result(db, user_id, machine, verdict="uncertain", summary="independent (blind) pass",
                           inputs={"revision_id": str(asg.revision_id), "blind": True, **((machine or {}).get("inputs") or {})})
    sub = record_review(db, ep, asg.revision_id, res, user_id=user_id, assignment_id=asg.id, phase="blind", independent_payload=payload)
    asg.status = "blind_submitted"
    return sub


def submit_final(db: Session, ep: Episode, user_id, verdict: str, summary: str, findings: list, confidence: float | None,
                 machine: dict | None = None) -> ReviewSubmission:
    asg = my_review_assignment(db, ep, user_id)
    if asg is None or ep.state != "independent_review":
        raise forbidden("you have no open review for this episode")
    if asg.status != "blind_submitted":
        raise conflict("submit your independent pass first; the annotation is revealed afterwards", "blind_pass_required")
    rev = db.get(AnnotationRevision, asg.revision_id)
    if rev.author_id == user_id:
        if not is_god(db, user_id):
            raise forbidden("you cannot review your own annotation")
        audit(db, Actor("user", user_id), "independence.waived_for_god", "episode", ep.id, episode=ep,
              data={"what": "reviewed own annotation", "revision_id": str(rev.id)})
    for f in findings:
        if f.kind in ("reject", "correction", "flag", "uncertain") and not f.rationale.strip():
            raise invalid("every finding needs a rationale")
    if verdict == "reject" and not any(f.kind in ("reject", "correction") for f in findings):
        raise invalid("a reject verdict needs at least one reject/correction finding explaining why")
    res = _assigned_result(db, user_id, machine, verdict=verdict, summary=summary, findings=findings, confidence=confidence,
                           inputs={"revision_id": str(rev.id), "payload_sha256": rev.payload_sha256, **((machine or {}).get("inputs") or {})})
    sub = record_review(db, ep, rev.id, res, user_id=user_id, assignment_id=asg.id, phase="final")
    asg.status = "completed"
    asg.completed_at = datetime.now(timezone.utc)
    emit(db, "review.completed", {"episode_id": str(ep.id), "revision_id": str(rev.id), "review_submission_id": str(sub.id)},
         ep.correlation_id)
    return sub


# ----------------------------------------------------------------------------- disagreement
def _iou(a, b) -> float:
    inter = max(0.0, min(a["end"], b["end"]) - max(a["start"], b["start"]))
    union = max(a["end"], b["end"]) - min(a["start"], b["start"])
    return inter / union if union > 0 else 0.0


def compare_payloads(schema: dict, annotator: dict, reviewer: dict, tracks: list[str], iou_thr: float) -> dict:
    """Compare the annotator's revision with the reviewer's independent pass."""
    label_diffs, compared = [], 0
    a_lab, r_lab = annotator.get("episode_labels") or {}, reviewer.get("episode_labels") or {}
    for f in schema.get("episode_fields", []):
        if f["type"] in COMPARABLE_FIELD_TYPES and r_lab.get(f["key"]) not in (None, ""):
            compared += 1
            if a_lab.get(f["key"]) != r_lab.get(f["key"]):
                label_diffs.append({"field": f["key"], "annotator": a_lab.get(f["key"]), "reviewer": r_lab.get(f["key"])})
    seg_diffs, ious = [], []
    for tr in tracks:
        r_items = [i for i in reviewer.get("items", []) if i.get("track") == tr and i.get("type") == "segment"]
        if not r_items:
            continue  # reviewer did not segment this track independently -> nothing to compare
        a_items = [i for i in annotator.get("items", []) if i.get("track") == tr and i.get("type") == "segment"]
        used = set()
        for a in a_items:
            best, best_iou = None, 0.0
            for r in r_items:
                if r["id"] in used:
                    continue
                v = _iou(a, r)
                if v > best_iou:
                    best, best_iou = r, v
            if best is None or best_iou < 1e-9:
                seg_diffs.append({"track": tr, "kind": "only_annotator", "annotator_item": a["id"], "start": a["start"], "end": a["end"],
                                  "annotator_label": a.get("label")})
                ious.append(0.0)
                continue
            used.add(best["id"])
            ious.append(best_iou)
            if a.get("label") != best.get("label"):
                seg_diffs.append({"track": tr, "kind": "label", "annotator_item": a["id"], "reviewer_item": best["id"], "iou": round(best_iou, 3),
                                  "annotator_label": a.get("label"), "reviewer_label": best.get("label"),
                                  "start": min(a["start"], best["start"]), "end": max(a["end"], best["end"])})
            elif best_iou < iou_thr:
                seg_diffs.append({"track": tr, "kind": "boundary", "annotator_item": a["id"], "reviewer_item": best["id"], "iou": round(best_iou, 3),
                                  "annotator_label": a.get("label"), "reviewer_label": best.get("label"),
                                  "start": min(a["start"], best["start"]), "end": max(a["end"], best["end"])})
        for r in r_items:
            if r["id"] not in used:
                seg_diffs.append({"track": tr, "kind": "only_reviewer", "reviewer_item": r["id"], "start": r["start"], "end": r["end"],
                                  "reviewer_label": r.get("label")})
                ious.append(0.0)
    return {"label_diffs": label_diffs, "segment_diffs": seg_diffs, "labels_compared": compared,
            "label_agreement": None if not compared else 1 - len(label_diffs) / compared,
            "mean_segment_iou": None if not ious else round(sum(ious) / len(ious), 4)}


def route_after_review(db: Session, ep: Episode, final: ReviewSubmission) -> dict:
    """Decide rework / adjudication / approval from the recorded reviews and the policy. Called by the
    review-completed workflow with the episode row locked. Returns a summary dict."""
    if ep.state != "independent_review":
        return {"outcome": "noop", "state": ep.state}
    rev = db.get(AnnotationRevision, final.revision_id)
    pv, policy = policy_for(db, ep)
    r = policy["routing"]
    findings = list(db.scalars(select(ReviewFinding).where(ReviewFinding.submission_id == final.id)))
    blind = db.scalar(select(ReviewSubmission).where(ReviewSubmission.assignment_id == final.assignment_id, ReviewSubmission.phase == "blind"))
    if blind is None:  # re-review round: reuse this reviewer's original independent pass, if any
        blind = db.scalar(select(ReviewSubmission).join(ReviewerProvenance, ReviewerProvenance.id == ReviewSubmission.provenance_id)
                          .where(ReviewSubmission.episode_id == ep.id, ReviewSubmission.phase == "blind",
                                 ReviewerProvenance.user_id == db.get(ReviewerProvenance, final.provenance_id).user_id)
                          .order_by(ReviewSubmission.created_at.desc()))
    first_round = blind is not None and blind.assignment_id == final.assignment_id
    cmp = compare_payloads(schema_for(db, ep).definition, rev.payload, blind.independent_payload if blind else {},
                           r.get("compare_tracks", []), float(r.get("segment_iou_threshold", 0.5)))
    machine = list(db.scalars(select(ReviewSubmission).where(ReviewSubmission.revision_id == rev.id,
                                                             ReviewSubmission.reviewer_type.notin_(ASSIGNED_REVIEWER_TYPES))))
    machine_critical = []
    for m in machine:
        for f in db.scalars(select(ReviewFinding).where(ReviewFinding.submission_id == m.id, ReviewFinding.severity == "critical")):
            if (f.confidence or 0) >= float(r.get("machine_critical_min_confidence", 0.8)):
                machine_critical.append({"submission_id": str(m.id), "reviewer_type": m.reviewer_type, "finding_id": str(f.id), "rationale": f.rationale})
    reasons = []
    if r.get("adjudicate_on_critical_finding", True) and any(f.severity == "critical" and f.kind in ("reject", "correction") for f in findings):
        reasons.append("critical_finding")
    if r.get("adjudicate_on_uncertain", True) and (final.verdict == "uncertain" or any(f.kind == "uncertain" for f in findings)):
        reasons.append("uncertain")
    if r.get("adjudicate_on_flag", True) and any(f.kind == "flag" for f in findings):
        reasons.append("flag")
    # blind-pass disagreements only count in the round where the blind pass was actually made
    if first_round and r.get("adjudicate_on_label_disagreement", True) and cmp["label_diffs"]:
        reasons.append("label_disagreement")
    if first_round and r.get("adjudicate_on_segment_disagreement", True) and cmp["segment_diffs"]:
        reasons.append("segment_disagreement")
    if r.get("adjudicate_on_human_machine_conflict", True) and final.verdict == "approve" and machine_critical:
        reasons.append("human_machine_conflict")
    rejecting = final.verdict == "reject" or any(f.kind in ("reject", "correction") for f in findings)
    if not reasons and rejecting and (r.get("reject_action", "rework") == "adjudication" or ep.rework_count >= int(r.get("max_rework_rounds", 2))):
        reasons.append("reject" if r.get("reject_action") == "adjudication" else "max_rework_rounds")
    ctx = {"review_submission_id": str(final.id), "revision_id": str(rev.id), "policy_version_id": str(pv.id) if pv else None}
    system = Actor.system()
    if reasons:
        adj = Adjudication(id=uuid.uuid4(), episode_id=ep.id, revision_id=rev.id, reasons=reasons,
                           disagreement={**cmp, "machine_critical": machine_critical, "human_verdict": final.verdict,
                                         "review_submission_id": str(final.id), "blind_submission_id": str(blind.id) if blind else None})
        db.add(adj)
        transition_episode(db, ep, "adjudication", system, "routed to senior adjudication: " + ", ".join(reasons), {**ctx, "reasons": reasons})
        emit(db, "adjudication.requested", {"episode_id": str(ep.id), "adjudication_id": str(adj.id), "reasons": reasons}, ep.correlation_id)
        return {"outcome": "adjudication", "reasons": reasons}
    if rejecting:
        transition_episode(db, ep, "rework", system, "reviewer rejected the annotation", ctx)
        return {"outcome": "rework"}
    ep.approved_revision_id = rev.id
    transition_episode(db, ep, "episode_approved", system, "independent review approved the annotation", ctx)
    return {"outcome": "episode_approved"}


# ----------------------------------------------------------------------------- adjudication
DECISIONS = ("accept_annotator", "accept_reviewer", "corrected", "indeterminate", "return_for_rework")


def reviewer_proposal(db: Session, ep: Episode, adj: Adjudication) -> dict:
    """The reviewer's side of the dispute as a full payload: annotator payload + reviewer's independent
    labels + reviewer's independently drawn segments on compared tracks + explicit corrections."""
    rev = db.get(AnnotationRevision, adj.revision_id)
    out = copy.deepcopy(rev.payload)
    d = adj.disagreement or {}
    for ld in d.get("label_diffs", []):
        out["episode_labels"][ld["field"]] = ld["reviewer"]
    blind = db.get(ReviewSubmission, uuid.UUID(d["blind_submission_id"])) if d.get("blind_submission_id") else None
    if blind and d.get("segment_diffs"):
        for tr in {s["track"] for s in d["segment_diffs"]}:
            out["items"] = [i for i in out["items"] if i.get("track") != tr] + \
                           [i for i in blind.independent_payload.get("items", []) if i.get("track") == tr]
    if d.get("review_submission_id"):
        for f in db.scalars(select(ReviewFinding).where(ReviewFinding.submission_id == uuid.UUID(d["review_submission_id"]),
                                                        ReviewFinding.kind == "correction")):
            c = f.correction or {}
            if f.target_type == "field" and "value" in c:
                out["episode_labels"][f.target_ref] = c["value"]
            elif f.target_type == "item":
                if c.get("delete"):
                    out["items"] = [i for i in out["items"] if i.get("id") != f.target_ref]
                elif isinstance(c.get("item"), dict):
                    repl = {**c["item"], "id": c["item"].get("id") or f.target_ref}
                    out["items"] = [repl if i.get("id") == f.target_ref else i for i in out["items"]]
                    if not any(i.get("id") == repl["id"] for i in out["items"]):
                        out["items"].append(repl)
    return out


def resolve_adjudication(db: Session, ep: Episode, adj: Adjudication, user_id, decision: str, rationale: str,
                         corrected_payload: dict | None, findings: list[dict]) -> Adjudication:
    if adj.status != "open" or ep.state != "adjudication":
        raise conflict("this adjudication is already resolved")
    if decision not in DECISIONS:
        raise invalid(f"decision must be one of {', '.join(DECISIONS)}")
    if not rationale or len(rationale.strip()) < 10:
        raise invalid("a rationale of at least 10 characters is required for every adjudication decision")
    rev = db.get(AnnotationRevision, adj.revision_id)
    god = is_god(db, user_id)
    if rev.author_id == user_id and not god:
        raise forbidden("you cannot adjudicate your own annotation")
    human_reviewers = set(db.scalars(select(ReviewerProvenance.user_id).join(ReviewSubmission, ReviewSubmission.provenance_id == ReviewerProvenance.id)
                                     .where(ReviewSubmission.revision_id == rev.id, ReviewSubmission.reviewer_type.in_(ASSIGNED_REVIEWER_TYPES))))
    if user_id in human_reviewers and not god:
        raise forbidden("you reviewed this episode and cannot also adjudicate it")
    if god and (rev.author_id == user_id or user_id in human_reviewers):
        audit(db, Actor("user", user_id), "independence.waived_for_god", "episode", ep.id, episode=ep,
              data={"what": "adjudicated own annotation or review", "revision_id": str(rev.id)})
    actor = Actor("user", user_id)
    schema = schema_for(db, ep).definition
    result_rev = None
    if decision in ("accept_reviewer", "corrected"):
        payload = reviewer_proposal(db, ep, adj) if decision == "accept_reviewer" else corrected_payload
        if not isinstance(payload, dict):
            raise invalid("a corrected annotation payload is required")
        payload = {"format": anno.ANNOTATION_FORMAT, "episode_labels": payload.get("episode_labels") or {}, "items": payload.get("items") or []}
        issues = anno.validate_payload(schema, payload, ep.duration_s, stream_names(db, ep), final=True)
        if any(i["severity"] == "error" for i in issues):
            raise invalid("the resulting annotation has validation errors" +
                          (" - the reviewer's proposal is incomplete; use 'corrected' and fix it" if decision == "accept_reviewer" else ""),
                          {"issues": issues}, "validation_failed")
        result_rev = create_system_revision(db, ep, payload, "adjudicator", user_id, rev.id,
                                            {"adjudication_id": str(adj.id), "decision": decision})
        result_rev.validation = {"issues": issues}
    adj.status, adj.decision, adj.rationale, adj.adjudicator_id = "resolved", decision, rationale.strip(), user_id
    adj.resolved_at = datetime.now(timezone.utc)
    adj.result_revision_id = result_rev.id if result_rev else (rev.id if decision == "accept_annotator" else None)
    for f in findings or []:
        db.add(AdjudicationFinding(adjudication_id=adj.id, target_type=f.get("target_type", "episode"), target_ref=f.get("target_ref"),
                                   resolution=f.get("resolution", "dismissed"), severity=f.get("severity"), category=f.get("category"),
                                   upheld_finding_id=uuid.UUID(f["upheld_finding_id"]) if f.get("upheld_finding_id") else None,
                                   note=f.get("note", "")))
    audit(db, actor, "adjudication.resolved", "adjudication", adj.id, episode=ep, rationale=adj.rationale,
          data={"decision": decision, "disputed_revision_id": str(rev.id),
                "result_revision_id": str(adj.result_revision_id) if adj.result_revision_id else None, "reasons": adj.reasons})
    ctx = {"adjudication_id": str(adj.id), "decision": decision}
    if decision == "indeterminate":
        transition_episode(db, ep, "indeterminate", actor, rationale, ctx)
    elif decision == "return_for_rework":
        transition_episode(db, ep, "rework", actor, rationale, ctx)
    else:
        ep.approved_revision_id = adj.result_revision_id
        transition_episode(db, ep, "episode_approved", actor, rationale, ctx)
    emit(db, "adjudication.completed", {"episode_id": str(ep.id), "adjudication_id": str(adj.id), "decision": decision}, ep.correlation_id)
    return adj
