"""What each kind of agent does. Every write goes through the service functions people use.

The model never writes to the database directly: it returns JSON, which is normalised into the platform's annotation
format, validated by the same deterministic validator as human work, and - if it fails - sent back to the model with
the errors a limited number of times. Only then is it submitted, under the agent's own user.
"""
import copy
import uuid

from sqlalchemy import func, select

from .. import anno, svc_annotation, svc_review
from ..db import session_scope
from ..errors import ServiceError
from ..models import (Adjudication, AgentRun, AnnotationRevision, Batch, Episode, MediaStream, ReviewFinding, ReviewSubmission,
                      SensorStream, TaskDefinition)
from ..reviewers import Finding
from ..statemachine import TransitionError, lock_episode
from .service import AgentStop, RunCtx

SUPPORTED_TYPES = ("segment", "caption", "event", "frame_label", "bbox")   # the item types an agent can produce

COMMON = """Times are seconds from the start of the episode, between 0 and duration_s. You see only sampled still frames \
(each preceded by its camera name and timestamp): place a boundary between the two frames where the change happens, \
and do not invent events you have no evidence for. Use only the track keys and labels the schema allows; where a \
track's `labels` list is empty, write a short free-text label. Segments on a track with allow_overlap=false must not \
overlap. For each item fill only what its track type uses and set the rest to null: segment -> start, end, label; \
caption -> start, end, text; event and frame_label -> t, label; bbox -> t, label, stream (the camera name) and box \
(x, y = top-left corner, w, h; all normalised 0..1)."""

SYSTEM_ANNOTATE = """You are annotating one robot-demonstration episode for a training-data pipeline. You are given frames \
from the episode video, the instruction the robot was given, and the annotation schema. Produce the annotation.
""" + COMMON + """
Fill every required episode field and every required track. Leave an optional track empty unless you can see clear \
evidence for an item on it. `confidence` (0 to 1) is your honest overall confidence that the annotation is right: \
say low when the frames are ambiguous or the task is unclear. `notes`: one or two sentences on what you saw and any doubt."""

SYSTEM_BLIND = """You are an independent quality reviewer of robot-demonstration annotations. Before you are shown \
anyone else's annotation, record your own independent pass from the frames: the episode fields and the segments on \
the tracks listed in the schema you are given (nothing else is needed). It will be compared with the annotator's work.
""" + COMMON + """
`confidence` (0 to 1) is your honest confidence in this pass; `notes` is one or two sentences."""

SYSTEM_FINAL = """You are a quality reviewer for robot-demonstration annotations. You are shown frames (each preceded by its \
camera name and timestamp), the task instruction, the annotation schema, an annotator's annotation, the output of \
automated checks, and your own earlier independent pass with the places where it differs from the annotation. \
Judge whether the annotation is correct and complete given what the frames show.
A difference between your pass and the annotation is not automatically the annotator's mistake: look at the frames \
again and decide who is right. Report only problems you can ground in a frame or in an inconsistency of the \
annotation itself; give the time range and the id of the affected item. Verdict: "approve" when the annotation is \
correct and complete; "reject" when it is wrong, with at least one finding of kind "reject" (or "correction") that says \
what to fix; "uncertain" when the frames do not let you decide - do not guess. Severity: critical = the episode \
label or a key segment is wrong in a way that would corrupt training data; major = a clearly wrong boundary, label \
or missing segment; minor = imprecision that does not change meaning. Use kind "correction" with `corrected_value` \
only for an episode field whose value should change (target_type "field", target_ref = the field key); otherwise \
set corrected_value to null."""

SYSTEM_ADJUDICATE = """You are the senior adjudicator for a disputed robot-demonstration annotation. An annotator and an \
independent reviewer disagree, or the reviewer was unsure. You are shown frames (each preceded by its camera name \
and timestamp), the task instruction, the schema, the annotator's annotation, the reviewer's proposal, the \
differences between them and the reviews. Decide who is right from the frames, not from who sounds more confident.
Decisions: "accept_annotator" - the annotation is correct as submitted. "accept_reviewer" - the reviewer's proposal \
is correct as given. "corrected" - neither is fully right: put the full corrected annotation in \
`corrected_annotation`. "return_for_rework" - the annotation needs substantial rework by the annotator; say exactly \
what to fix. "indeterminate" - the video does not allow a decision; the episode is excluded.
""" + COMMON + """
`rationale`: two to four sentences grounded in what the frames show. `confidence` (0 to 1): your honest confidence in \
the decision; a person takes over when it is low. Set corrected_annotation to null unless the decision is "corrected"."""


# ----------------------------------------------------------------------------- schemas for the model's answer
def _nullable(t):
    return {"type": [t, "null"]}


def answer_schema(task_schema: dict, fields: list[dict], tracks: list[dict]) -> dict:
    """JSON Schema for an annotation the model returns, derived from the task schema."""
    props = {}
    for f in fields:
        t = f.get("type")
        if t == "enum":
            props[f["key"]] = {"type": ["string", "null"], "enum": [*(f.get("options") or []), None]}
        elif t == "bool":
            props[f["key"]] = _nullable("boolean")
        elif t == "number":
            props[f["key"]] = _nullable("number")
        else:
            props[f["key"]] = _nullable("string")
    track = {"type": "string", "enum": [t["key"] for t in tracks]} if tracks else {"type": "string"}
    item = {"type": "object", "additionalProperties": False,
            "properties": {"track": track, "label": _nullable("string"), "start": _nullable("number"), "end": _nullable("number"),
                           "t": _nullable("number"), "text": _nullable("string"), "stream": _nullable("string"),
                           "box": {"type": ["object", "null"], "additionalProperties": False, "required": ["x", "y", "w", "h"],
                                   "properties": {k: {"type": "number"} for k in ("x", "y", "w", "h")}},
                           "confidence": _nullable("number")},
            "required": ["track", "label", "start", "end", "t", "text", "stream", "box", "confidence"]}
    return {"type": "object", "additionalProperties": False, "required": ["episode_labels", "items", "confidence", "notes"],
            "properties": {"episode_labels": {"type": "object", "additionalProperties": False, "properties": props, "required": list(props)},
                           "items": {"type": "array", "items": item}, "confidence": {"type": "number"}, "notes": {"type": "string"}}}


FINDING = {"type": "object", "additionalProperties": False,
           "properties": {"kind": {"type": "string", "enum": ["reject", "flag", "correction", "uncertain"]},
                          "severity": {"type": "string", "enum": ["critical", "major", "minor", "info"]},
                          "category": {"type": "string"}, "target_type": {"type": "string", "enum": ["episode", "field", "item"]},
                          "target_ref": _nullable("string"), "start_s": _nullable("number"), "end_s": _nullable("number"),
                          "stream": _nullable("string"), "rationale": {"type": "string"}, "confidence": {"type": "number"},
                          "corrected_value": {"type": ["string", "number", "boolean", "null"]}},
           "required": ["kind", "severity", "category", "target_type", "target_ref", "start_s", "end_s", "stream", "rationale", "confidence", "corrected_value"]}
FINAL_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["verdict", "confidence", "summary", "findings"],
                "properties": {"verdict": {"type": "string", "enum": ["approve", "reject", "uncertain"]}, "confidence": {"type": "number"},
                               "summary": {"type": "string"}, "findings": {"type": "array", "items": FINDING}}}


def _conf(v, default=0.5) -> float:
    try:
        return min(max(float(v), 0.0), 1.0)
    except (TypeError, ValueError):
        return default


# ----------------------------------------------------------------------------- model answer -> das.annotation/v1
def to_payload(task_schema: dict, out: dict, duration: float | None, cams: list[str], prefix: str = "ag") -> tuple[dict, list[str]]:
    """Normalise the model's answer into the platform's payload. Returns (payload, notes about what was adjusted)."""
    notes: list[str] = []
    fields = {f["key"]: f for f in task_schema.get("episode_fields", [])}
    labels = {k: v for k, v in ((out or {}).get("episode_labels") or {}).items() if k in fields and v is not None and v != ""}
    tracks = {t["key"]: t for t in task_schema.get("tracks", [])}
    d = float(duration) if duration else None

    def clamp(v):
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return v
        if v < 0 and v > -0.5:
            return 0.0
        if d is not None and d < v <= d + 0.5:   # a hair past the end: the model rounded up
            return round(d, 3)
        return round(float(v), 3)

    items = []
    for raw in (out or {}).get("items") or []:
        if not isinstance(raw, dict):
            continue
        tr = tracks.get(raw.get("track"))
        if tr is None:
            notes.append(f"dropped an item on unknown track '{raw.get('track')}'")
            continue
        typ = tr["type"]
        if typ not in SUPPORTED_TYPES:
            notes.append(f"dropped an item on track '{tr['key']}': agents cannot produce '{typ}' items")
            continue
        it = {"id": f"{prefix}{len(items) + 1:03d}", "track": tr["key"], "type": typ}
        if raw.get("label") not in (None, ""):
            it["label"] = str(raw["label"])
        if typ in ("segment", "caption"):
            it["start"], it["end"] = clamp(raw.get("start")), clamp(raw.get("end"))
        else:
            it["t"] = clamp(raw.get("t") if raw.get("t") is not None else raw.get("start"))
        if raw.get("text"):
            it["text"] = str(raw["text"])
        if typ == "bbox":
            it["stream"] = raw.get("stream") if raw.get("stream") in cams else (cams[0] if cams else None)
            b = raw.get("box") or {}
            it["geometry"] = {"kind": "bbox", **{k: b.get(k) for k in ("x", "y", "w", "h")}}
        if isinstance(raw.get("confidence"), (int, float)) and not isinstance(raw.get("confidence"), bool):
            it["confidence"] = _conf(raw["confidence"])
        items.append(it)
    # models often leave a few hundredths of overlap between consecutive segments; close those gaps rather than fail
    for key, tr in tracks.items():
        if tr["type"] != "segment" or tr.get("allow_overlap", False):
            continue
        segs = sorted([i for i in items if i["track"] == key and all(isinstance(i.get(k), (int, float)) for k in ("start", "end"))], key=lambda i: i["start"])
        for a, b in zip(segs, segs[1:]):
            if a["end"] > b["start"] and a["end"] - b["start"] <= 0.5 and b["end"] > a["end"]:
                notes.append(f"closed a {a['end'] - b['start']:.2f}s overlap between consecutive segments on '{key}'")
                b["start"] = a["end"]
    return {"format": anno.ANNOTATION_FORMAT, "episode_labels": labels, "items": items}, notes


def _slim_schema(task_schema: dict, fields: list[dict], tracks: list[dict]) -> dict:
    return {"episode_fields": [{k: f.get(k) for k in ("key", "label", "type", "options", "required") if f.get(k) is not None} for f in fields],
            "tracks": [{k: t.get(k) for k in ("key", "label", "type", "labels", "required", "min_items", "allow_overlap", "text_required") if t.get(k) is not None}
                       for t in tracks],
            "rules": task_schema.get("rules", [])}


def _uniform(duration: float, n: int) -> list[float]:
    d = max(float(duration or 0), 0.1)
    return [round(d * (i + 0.5) / n, 2) for i in range(max(n, 1))]


def _focused(duration: float, n: int, payloads: list[dict]) -> list[float]:
    """Half the frames spread evenly, the rest at the boundaries and middles of annotated items."""
    base = _uniform(duration, max(n // 2, 2))
    pts: list[float] = []
    for p in payloads:
        for it in (p or {}).get("items", []):
            s, e, t = it.get("start"), it.get("end"), it.get("t")
            if isinstance(s, (int, float)) and isinstance(e, (int, float)):
                pts += [s, (s + e) / 2, e]
            elif isinstance(t, (int, float)):
                pts.append(t)
    d = max(float(duration or 0), 0.1)
    pts = sorted({round(min(max(x, 0.0), max(d - 0.05, 0.0)), 2) for x in pts})
    room = max(n - len(base), 0)
    if len(pts) > room:
        pts = [pts[int(i * len(pts) / room)] for i in range(room)] if room else []
    return sorted(set(base) | set(pts))


class _Episode:
    """Read-only facts about the episode, loaded once."""

    def __init__(self, db, ep: Episode):
        batch = db.get(Batch, ep.batch_id)
        task = db.get(TaskDefinition, batch.task_definition_id)
        self.name, self.state, self.duration, self.instruction = ep.name, ep.state, ep.duration_s, ep.task_instruction
        self.rework_count = ep.rework_count
        self.guidance = task.instructions if task else ""
        self.schema = svc_annotation.schema_for(db, ep).definition
        self.cams = svc_annotation.stream_names(db, ep)
        self.sensors = [{"name": s.name, "kind": s.kind, "rate_hz": s.rate_hz} for s in db.scalars(select(SensorStream).where(SensorStream.episode_id == ep.id))]
        self.streams = [{"camera": s.camera, "duration_s": s.duration_s, "fps": s.fps} for s in db.scalars(
            select(MediaStream).where(MediaStream.episode_id == ep.id).order_by(MediaStream.position))]
        _, policy = svc_review.policy_for(db, ep)
        self.routing = policy["routing"]

    def base(self, ctx: RunCtx) -> dict:
        out = {"task_instruction": self.instruction, "task_guidance": self.guidance, "duration_s": self.duration, "cameras": self.cams,
               "telemetry_streams": self.sensors}
        if ctx.settings.get("instructions"):
            out["project_instructions"] = ctx.settings["instructions"]
        return out


def _errors(issues: list[dict]) -> list[dict]:
    return [i for i in issues if i["severity"] == "error"]


def _brief(issues: list[dict]) -> list[dict]:
    return [{"code": i["code"], "message": i["message"], "target": i.get("target_ref")} for i in issues[:30]]


def _service(fn, *a, **kw):
    """Call a service function; turn its refusal into a recorded reason instead of a crash."""
    try:
        return fn(*a, **kw)
    except ServiceError as e:
        raise AgentStop("failed", e.code if e.code not in ("invalid", "conflict", "forbidden") else f"refused_{e.code}",
                        f"The platform refused the agent's action: {e.message}", {"details": e.details} if e.details else {})
    except TransitionError as e:
        raise AgentStop("skipped", "state_changed", f"Nothing to do: {e}")


def _draft_and_validate(ctx: RunCtx, info: _Episode, step: str, system: str, user: dict, frames, fields, tracks, final: bool,
                        meta: dict, prefix: str, extra: list[dict] | None = None) -> tuple[dict, dict, list[dict]]:
    """Ask the model for an annotation, validate it, and send the errors back up to max_repair_rounds times.
    Returns (payload, model answer, remaining validation errors)."""
    schema = answer_schema(info.schema, fields, tracks)
    out = ctx.ask(step, system, user, frames, schema, {**meta, "task": step})
    rounds = int(ctx.settings["max_repair_rounds"])
    for attempt in range(rounds + 1):
        payload, notes = to_payload({**info.schema, "tracks": tracks}, out, info.duration, info.cams, prefix)
        payload["items"] += copy.deepcopy(extra or [])   # items kept from pre-annotation count for validation
        for n in notes:
            ctx.log("output.adjusted", n, level="warning", step=step)
        # a partial pass (the reviewer's blind pass) is checked against only the fields and tracks it was asked for
        scoped = info.schema if final else {**info.schema, "episode_fields": fields, "tracks": tracks, "rules": []}
        issues = anno.validate_payload(scoped, payload, info.duration, info.cams, final=final)
        errs = _errors(issues)
        if not errs:
            ctx.log("validation.passed", f"The {step} output passed validation ({len(payload['items'])} item(s), {len(issues)} warning(s))",
                    step=step, items=len(payload["items"]), warnings=_brief(issues))
            return payload, out, []
        ctx.log("validation.failed", f"The {step} output has {len(errs)} validation error(s): " + "; ".join(e["message"] for e in errs[:3]),
                level="warning", step=step, errors=_brief(errs), repair_round=attempt)
        if attempt == rounds:
            return payload, out, errs
        out = ctx.ask(f"{step}.repair{attempt + 1}", system,
                      {**user, "your_previous_answer": out, "validation_errors": _brief(errs),
                       "instruction": "Your previous answer failed validation. Return the complete corrected answer."},
                      [], schema, {**meta, "task": step})
    return payload, out, errs


# ----------------------------------------------------------------------------- annotator
def run_annotator(ctx: RunCtx) -> tuple[str, dict]:
    uid = ctx.user_id
    with session_scope() as db:
        ep = lock_episode(db, ctx.episode_id)
        done = db.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.agent_id == ctx.agent_id, AgentRun.episode_id == ep.id,
                                                                           AgentRun.role == "annotator", AgentRun.status == "succeeded")) or 0
        if done >= int(ctx.settings["max_runs_per_episode"]):
            raise AgentStop("needs_human", "run_limit_reached", f"This agent has already annotated the episode {done} time(s) "
                            "(its 'Max successful runs per episode'). A person should take it from here: reassign the episode.")
        draft = _service(svc_annotation.start_work, db, ep, uid)
        info = _Episode(db, ep)
        a = svc_annotation.ensure_annotation(db, ep)
        prev = db.get(AnnotationRevision, a.latest_submitted_revision_id) if a.latest_submitted_revision_id else None
        seed = db.get(AnnotationRevision, draft.parent_revision_id) if (draft.parent_revision_id and not prev) else None
        rework = None
        if prev is not None:   # a rework round: show what was submitted and why it came back
            subs = list(db.scalars(select(ReviewSubmission).where(ReviewSubmission.revision_id == prev.id, ReviewSubmission.phase == "final",
                                                                  ReviewSubmission.reviewer_type.in_(svc_review.ASSIGNED_REVIEWER_TYPES))))
            rework = {"your_previous_annotation": prev.payload,
                      "review_feedback": [{"verdict": s.verdict, "summary": s.summary,
                                           "findings": [{"kind": f.kind, "severity": f.severity, "target": f.target_ref, "start_s": f.start_s, "end_s": f.end_s,
                                                         "rationale": f.rationale} for f in db.scalars(select(ReviewFinding).where(ReviewFinding.submission_id == s.id))]}
                                          for s in subs],
                      "adjudication_feedback": [{"decision": x.decision, "rationale": x.rationale} for x in db.scalars(
                          select(Adjudication).where(Adjudication.episode_id == ep.id, Adjudication.status == "resolved").order_by(Adjudication.created_at))]}
        seed_payload = seed.payload if seed is not None else None
        # Box tracks that pre-annotation (e.g. SAM 3.1) already filled are kept as they are: a detector places boxes far
        # more precisely than a language model reading still frames. On a rework round the same tracks stay kept.
        base = seed_payload if seed_payload is not None else (prev.payload if prev is not None and ((prev.provenance or {}).get("agent") or {}).get("kept_tracks") else None)
        box_keys = {t["key"] for t in info.schema.get("tracks", []) if t["type"] == "bbox"}
        if prev is not None and base is not None:
            box_keys &= set(prev.provenance["agent"]["kept_tracks"])
        kept = sorted({i.get("track") for i in (base or {}).get("items", []) if i.get("track") in box_keys})
    fields = info.schema.get("episode_fields", [])
    tracks = [t for t in info.schema.get("tracks", []) if t["type"] in SUPPORTED_TYPES and t["key"] not in kept]
    skipped = [t["key"] for t in info.schema.get("tracks", []) if t["type"] not in SUPPORTED_TYPES]
    if kept:
        n = sum(1 for i in base["items"] if i.get("track") in kept)
        ctx.log("preannotation.kept", f"Kept {n} pre-annotated box(es) on track(s) {', '.join(kept)} as drawn (e.g. by SAM 3.1); the model fills the other tracks",
                tracks=kept, boxes=n)
    if skipped:
        ctx.log("schema.partial", "Tracks the agent cannot fill (left empty): " + ", ".join(skipped), level="warning", tracks=skipped)
    frames, refs = ctx.frames(_uniform(info.duration, int(ctx.settings["max_frames"])))
    user = {**info.base(ctx), "schema": _slim_schema(info.schema, fields, tracks)}
    if rework:
        user["rework"] = {**rework, "instruction": "This is a rework round. Fix what the review says is wrong and keep what was right."}
    if seed_payload and [i for i in seed_payload.get("items", []) if i.get("track") not in kept]:
        user["suggested_items_from_preannotation"] = [i for i in seed_payload["items"] if i.get("track") not in kept][:200]
    if kept:
        seen = sorted({str(i.get("label")) for i in base["items"] if i.get("track") in kept and i.get("label")})
        user["objects_already_boxed_by_detector"] = seen
    # keep pre-annotated boxes, and suggested items on tracks the agent cannot draw itself (e.g. imported masks)
    keep_items = [i for i in (base or {}).get("items", []) if i.get("track") in kept or (seed_payload is not None and i.get("track") in skipped)]
    payload, out, errs = _draft_and_validate(ctx, info, "annotate", SYSTEM_ANNOTATE, user, frames, fields, tracks, True,
                                             {"task_schema": {**info.schema, "tracks": tracks}, "duration_s": info.duration}, "ag", keep_items)
    conf = _conf(out.get("confidence"))
    prov = {"agent": {"id": str(ctx.agent_id), "name": ctx.name, "provider": ctx.provider, "model": ctx.model, "model_version": ctx.model_version,
                      "run_id": str(ctx.run_id), "confidence": conf, "notes": str(out.get("notes") or "")[:1000], "frames": refs, "kept_tracks": kept}}
    with session_scope() as db:
        ep = lock_episode(db, ctx.episode_id)
        a = svc_annotation.ensure_annotation(db, ep)
        d = db.get(AnnotationRevision, a.draft_revision_id) if a.draft_revision_id else None
        if d is None:
            raise AgentStop("skipped", "state_changed", f"Nothing to do: the draft is gone (episode is '{ep.state}').")
        _service(svc_annotation.save_draft, db, ep, uid, payload, d.autosave_seq)
        d.provenance = {**(d.provenance or {}), **prov}
    ctx.log("draft.saved", f"Saved the draft: {len(payload['items'])} item(s), {len(payload['episode_labels'])} episode field(s)",
            items=len(payload["items"]), episode_labels=payload["episode_labels"])
    if errs:
        raise AgentStop("failed", "validation_failed", f"The annotation still fails validation after {int(ctx.settings['max_repair_rounds'])} repair round(s): "
                        + "; ".join(e["message"] for e in errs[:4]) + ". The draft was saved; a person can finish it (reassign the episode) or retry the agent.",
                        {"errors": _brief(errs)})
    floor = float(ctx.settings.get("min_confidence") or 0)
    if conf < floor:
        raise AgentStop("needs_human", "low_confidence", f"The model's confidence ({conf:.2f}) is below this agent's threshold ({floor:.2f}), so it did not submit. "
                        f"Its note: {str(out.get('notes') or '')[:300]} The draft was saved; reassign the episode to a person to finish it.",
                        {"confidence": conf, "threshold": floor})
    with session_scope() as db:
        ep = lock_episode(db, ctx.episode_id)
        rev = _service(svc_annotation.submit, db, ep, uid)
        rev_id, rev_no = str(rev.id), rev.revision_no
    return (f"Submitted revision {rev_no}: {len(payload['items'])} item(s), confidence {conf:.2f}",
            {"revision_id": rev_id, "items": len(payload["items"]), "confidence": conf, "notes": str(out.get("notes") or "")[:1000]})


# ----------------------------------------------------------------------------- reviewer
def run_reviewer(ctx: RunCtx) -> tuple[str, dict]:
    uid = ctx.user_id
    with session_scope() as db:
        ep = db.get(Episode, ctx.episode_id)
        asg = svc_review.my_review_assignment(db, ep, uid)
        if asg is None or ep.state != "independent_review":
            raise AgentStop("skipped", "state_changed", f"Nothing to do: there is no open review for this agent (episode is '{ep.state}').")
        info = _Episode(db, ep)
        status = asg.status
    compare = info.routing.get("compare_tracks", [])
    blind_payload = None
    if status == "active":
        # ---- independent (blind) pass: the annotation is NOT in the prompt
        fields = [f for f in info.schema.get("episode_fields", []) if f["type"] in svc_review.COMPARABLE_FIELD_TYPES]
        tracks = [t for t in info.schema.get("tracks", []) if t["key"] in compare and t["type"] == "segment"]
        frames, refs = ctx.frames(_uniform(info.duration, int(ctx.settings["max_frames"])))
        user = {**info.base(ctx), "schema": _slim_schema({"rules": []}, fields, tracks)}
        blind_payload, out, errs = _draft_and_validate(ctx, info, "blind", SYSTEM_BLIND, user, frames, fields, tracks, False,
                                                       {"task_schema": info.schema, "duration_s": info.duration, "tracks": [t["key"] for t in tracks]}, "rv")
        if errs:
            raise AgentStop("failed", "validation_failed", "The independent pass still fails validation after the repair rounds: "
                            + "; ".join(e["message"] for e in errs[:4]), {"errors": _brief(errs)})
        with session_scope() as db:
            ep = lock_episode(db, ctx.episode_id)
            _service(svc_review.submit_blind, db, ep, uid, blind_payload, ctx.provenance(frames=refs, confidence=_conf(out.get("confidence"))))
        ctx.log("review.blind_submitted", f"Recorded the independent pass ({len(blind_payload['items'])} segment(s)); the annotation is revealed now",
                episode_labels=blind_payload["episode_labels"], items=len(blind_payload["items"]))
    # ---- final pass: annotation, automated checks and the comparison are revealed
    with session_scope() as db:
        ep = db.get(Episode, ctx.episode_id)
        asg = svc_review.my_review_assignment(db, ep, uid)
        if asg is None or asg.status != "blind_submitted" or ep.state != "independent_review":
            raise AgentStop("skipped", "state_changed", "Nothing to do: the review was closed or reassigned meanwhile.")
        rev = db.get(AnnotationRevision, asg.revision_id)
        payload = copy.deepcopy(rev.payload)
        blind = db.scalar(select(ReviewSubmission).where(ReviewSubmission.assignment_id == asg.id, ReviewSubmission.phase == "blind"))
        mine = blind.independent_payload if blind else None
        cmp = svc_review.compare_payloads(info.schema, payload, mine, compare, float(info.routing.get("segment_iou_threshold", 0.5))) if mine else None
        checks = []
        for s in db.scalars(select(ReviewSubmission).where(ReviewSubmission.revision_id == rev.id,
                                                           ReviewSubmission.reviewer_type.notin_(svc_review.ASSIGNED_REVIEWER_TYPES))):
            checks.append({"check": s.reviewer_type, "verdict": s.verdict, "summary": s.summary,
                           "findings": [{"severity": f.severity, "category": f.category, "target": f.target_ref, "rationale": f.rationale}
                                        for f in db.scalars(select(ReviewFinding).where(ReviewFinding.submission_id == s.id))][:20]})
        rework_count = ep.rework_count
    frames, refs = ctx.frames(_focused(info.duration, int(ctx.settings["max_frames"]), [payload]))
    user = {**info.base(ctx), "schema": _slim_schema(info.schema, info.schema.get("episode_fields", []), info.schema.get("tracks", [])),
            "annotation": payload, "automated_checks": checks, "review_round": rework_count + 1}
    if mine:
        user["your_independent_pass"] = mine
        user["differences"] = {"episode_fields": cmp["label_diffs"], "segments": cmp["segment_diffs"]}
    out = ctx.ask("final", SYSTEM_FINAL, user, frames, FINAL_SCHEMA, {"rework_count": rework_count})
    verdict = out.get("verdict") if out.get("verdict") in ("approve", "reject", "uncertain") else "uncertain"
    summary = str(out.get("summary") or "")[:4000]
    item_ids = {i.get("id") for i in payload.get("items", [])}
    findings = []
    for f in out.get("findings") or []:
        if not isinstance(f, dict):
            continue
        kind = f.get("kind") if f.get("kind") in ("reject", "flag", "correction", "uncertain") else "flag"
        ttype = f.get("target_type") if f.get("target_type") in ("episode", "field", "item") else "episode"
        ref = f.get("target_ref")
        if ttype == "item" and ref not in item_ids:
            ttype, ref = "episode", None   # the model named an item that does not exist
        correction = None
        if kind == "correction":
            if ttype == "field" and f.get("corrected_value") is not None:
                correction = {"value": f["corrected_value"]}
            else:
                kind = "reject"
        findings.append(Finding(kind=kind, severity=f.get("severity") if f.get("severity") in ("critical", "major", "minor", "info") else "minor",
                                category=str(f.get("category") or "general")[:80], target_type=ttype, target_ref=str(ref)[:120] if ref else None,
                                start_s=f.get("start_s") if isinstance(f.get("start_s"), (int, float)) else None,
                                end_s=f.get("end_s") if isinstance(f.get("end_s"), (int, float)) else None,
                                stream=f.get("stream") if f.get("stream") in info.cams else None,
                                rationale=str(f.get("rationale") or "").strip() or summary[:500] or "No rationale was given by the model.",
                                confidence=_conf(f.get("confidence")), correction=correction, evidence={"frames": refs}))
    if verdict == "reject" and not any(f.kind in ("reject", "correction") for f in findings):
        findings.append(Finding(kind="reject", severity="major", category="general", rationale=summary[:500] or "Rejected without a specific finding.",
                                confidence=_conf(out.get("confidence")), evidence={"frames": refs}))
    with session_scope() as db:
        ep = lock_episode(db, ctx.episode_id)
        sub = _service(svc_review.submit_final, db, ep, uid, verdict, summary, findings, _conf(out.get("confidence")), ctx.provenance(frames=refs))
        sub_id = str(sub.id)
    return (f"Reviewed: {verdict} with {len(findings)} finding(s)" + (f"; {len(cmp['label_diffs'])} field and {len(cmp['segment_diffs'])} segment difference(s) "
            "against its own independent pass" if cmp else ""),
            {"review_submission_id": sub_id, "verdict": verdict, "findings": len(findings), "confidence": _conf(out.get("confidence")), "summary": summary[:1000]})


# ----------------------------------------------------------------------------- adjudicator
def run_adjudicator(ctx: RunCtx) -> tuple[str, dict]:
    uid = ctx.user_id
    allowed = list(ctx.settings.get("allowed_decisions") or svc_review.DECISIONS)
    with session_scope() as db:
        ep = db.get(Episode, ctx.episode_id)
        adj = db.scalar(select(Adjudication).where(Adjudication.episode_id == ep.id, Adjudication.status == "open"))
        if adj is None or ep.state != "adjudication":
            raise AgentStop("skipped", "state_changed", f"Nothing to do: there is no open adjudication (episode is '{ep.state}').")
        info = _Episode(db, ep)
        rev = db.get(AnnotationRevision, adj.revision_id)
        annot = copy.deepcopy(rev.payload)
        proposal = svc_review.reviewer_proposal(db, ep, adj)
        d = adj.disagreement or {}
        reasons = list(adj.reasons or [])
        reviews = []
        for s in db.scalars(select(ReviewSubmission).where(ReviewSubmission.revision_id == rev.id, ReviewSubmission.phase == "final").order_by(ReviewSubmission.created_at)):
            reviews.append({"by": "assigned reviewer" if s.reviewer_type in svc_review.ASSIGNED_REVIEWER_TYPES else f"automated check ({s.reviewer_type})",
                            "verdict": s.verdict, "confidence": s.confidence, "summary": s.summary,
                            "findings": [{"kind": f.kind, "severity": f.severity, "category": f.category, "target": f.target_ref, "start_s": f.start_s,
                                          "end_s": f.end_s, "rationale": f.rationale} for f in db.scalars(select(ReviewFinding).where(ReviewFinding.submission_id == s.id))][:30]})
    fields = info.schema.get("episode_fields", [])
    tracks = [t for t in info.schema.get("tracks", []) if t["type"] in SUPPORTED_TYPES]
    ann_schema = answer_schema(info.schema, fields, tracks)
    schema = {"type": "object", "additionalProperties": False, "required": ["decision", "rationale", "confidence", "corrected_annotation"],
              "properties": {"decision": {"type": "string", "enum": allowed}, "rationale": {"type": "string"}, "confidence": {"type": "number"},
                             "corrected_annotation": {**ann_schema, "type": ["object", "null"]}}}
    frames, refs = ctx.frames(_focused(info.duration, int(ctx.settings["max_frames"]), [annot, proposal]))
    user = {**info.base(ctx), "schema": _slim_schema(info.schema, fields, tracks), "why_this_is_disputed": reasons,
            "annotator_annotation": annot, "reviewer_proposal": proposal,
            "differences": {"episode_fields": d.get("label_diffs", []), "segments": d.get("segment_diffs", []), "automated_critical_findings": d.get("machine_critical", [])},
            "reviews": reviews, "decisions_you_may_take": allowed}
    rounds = int(ctx.settings["max_repair_rounds"])
    out = ctx.ask("adjudicate", SYSTEM_ADJUDICATE, user, frames, schema)
    for attempt in range(rounds + 1):
        decision, conf = out.get("decision"), _conf(out.get("confidence"))
        rationale = str(out.get("rationale") or "").strip()
        if decision not in allowed:
            raise AgentStop("needs_human", "decision_not_allowed", f"The model chose '{decision}', which this agent may not decide. A human adjudicator should resolve it. "
                            f"Its reasoning: {rationale[:400]}", {"decision": decision, "confidence": conf})
        floor = float(ctx.settings.get("min_confidence") or 0)
        if conf < floor:
            raise AgentStop("needs_human", "low_confidence", f"The model leaned towards '{decision}' but its confidence ({conf:.2f}) is below this agent's threshold "
                            f"({floor:.2f}), so nothing was decided. Its reasoning: {rationale[:400]} A human adjudicator should resolve it.",
                            {"decision": decision, "confidence": conf, "threshold": floor})
        corrected = None
        if decision == "corrected":
            corrected, notes = to_payload(info.schema, out.get("corrected_annotation") or {}, info.duration, info.cams, "adj")
            for n in notes:
                ctx.log("output.adjusted", n, level="warning", step="adjudicate")
        if len(rationale) < 10:
            rationale = (rationale + " (no further rationale was given by the model)").strip()
        try:
            with session_scope() as db:
                ep = lock_episode(db, ctx.episode_id)
                adj = db.scalar(select(Adjudication).where(Adjudication.episode_id == ep.id, Adjudication.status == "open").with_for_update())
                if adj is None:
                    raise AgentStop("skipped", "state_changed", "Nothing to do: the adjudication was resolved meanwhile.")
                svc_review.resolve_adjudication(db, ep, adj, uid, decision, rationale, corrected, [])
                adj_id, state = str(adj.id), ep.state
            break
        except ServiceError as e:
            issues = (e.details or {}).get("issues") or []
            ctx.log("validation.failed", f"The decision '{decision}' was refused: {e.message}", level="warning", step="adjudicate", errors=_brief(_errors(issues)), repair_round=attempt)
            if e.code != "validation_failed" or attempt == rounds:
                raise AgentStop("failed", e.code if e.code == "validation_failed" else f"refused_{e.code}", f"The platform refused the decision '{decision}': {e.message}. "
                                "A human adjudicator should resolve it, or retry the agent.", {"errors": _brief(_errors(issues))})
            out = ctx.ask(f"adjudicate.repair{attempt + 1}", SYSTEM_ADJUDICATE,
                          {**user, "your_previous_answer": out, "validation_errors": _brief(_errors(issues)), "problem": e.message,
                           "instruction": "Your decision could not be applied because the resulting annotation fails validation. Decide again; if you choose "
                                          "'corrected', return a complete corrected_annotation that fixes these errors."}, [], schema)
    return (f"Decided '{decision}' (confidence {conf:.2f}); the episode is now '{state}'",
            {"adjudication_id": adj_id, "decision": decision, "confidence": conf, "rationale": rationale[:1000], "frames": len(refs)})


RUN = {"annotator": run_annotator, "reviewer": run_reviewer, "adjudicator": run_adjudicator}
_ = uuid
