"""Relational system of record.

Conventions
- UUID primary keys; timestamps are timezone-aware UTC.
- Submitted annotation revisions, review submissions and adjudications are immutable: corrections
  always create new rows. (Enforced in services and by DB triggers created in the first migration.)
- JSONB holds extensible payloads; workflow-critical keys are relational columns with indexes.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


def pk():
    return mapped_column(Uuid, primary_key=True, default=uuid.uuid4)


def fk(target: str, nullable: bool = False, index: bool = True, ondelete: str | None = None):
    # DEFERRABLE INITIALLY DEFERRED: constraints are checked at COMMIT, so rows of one transaction may be
    # written in any order (the ORM is used without relationship() ordering).
    return mapped_column(Uuid, ForeignKey(target, ondelete=ondelete, deferrable=True, initially="DEFERRED"), nullable=nullable, index=index)


def ts(nullable: bool = False):
    return mapped_column(DateTime(timezone=True), default=None if nullable else utcnow, nullable=nullable)


def jsonb(default=dict):
    return mapped_column(JSONB, default=default, nullable=False)


# ----------------------------------------------------------------------------- identity & access
ORG_ROLES = ("owner", "admin", "member")
PROJECT_ROLES = ("admin", "annotator", "reviewer", "adjudicator", "customer")
# A "god" (users.is_god) may look at, and act in, the application as any of these. The choice is stored on the
# session (auth_sessions.view_as); NULL means "my real roles". value -> (organization role, project roles).
PERSPECTIVES: dict[str, tuple[str, frozenset[str]]] = {
    "org_owner": ("owner", frozenset({"admin"})),
    "org_admin": ("admin", frozenset({"admin"})),
    "project_admin": ("member", frozenset({"admin"})),
    "annotator": ("member", frozenset({"annotator"})),
    "reviewer": ("member", frozenset({"reviewer"})),
    "adjudicator": ("member", frozenset({"adjudicator"})),
    "customer": ("member", frozenset({"customer"})),
}


class Organization(Base):
    __tablename__ = "organizations"
    id: Mapped[uuid.UUID] = pk()
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    created_at: Mapped[datetime] = ts()


class User(Base):
    """Application profile. Identity is the verified email address (magic link)."""

    __tablename__ = "users"
    id: Mapped[uuid.UUID] = pk()
    email: Mapped[str] = mapped_column(String(320), unique=True)  # stored lower-cased
    display_name: Mapped[str] = mapped_column(String(200), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_god: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")  # set only by `das.cli set-god`
    # an AI agent (see Agent): holds project roles and is assigned work like a person, but can never sign in
    is_agent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[datetime] = ts()
    last_login_at: Mapped[datetime | None] = ts(nullable=True)


class OrgMembership(Base):
    __tablename__ = "org_memberships"
    __table_args__ = (UniqueConstraint("org_id", "user_id"),)
    id: Mapped[uuid.UUID] = pk()
    org_id: Mapped[uuid.UUID] = fk("organizations.id")
    user_id: Mapped[uuid.UUID] = fk("users.id")
    role: Mapped[str] = mapped_column(String(20))  # ORG_ROLES
    created_at: Mapped[datetime] = ts()


class ProjectMembership(Base):
    """A user may hold several roles in a project (one row per role)."""

    __tablename__ = "project_memberships"
    __table_args__ = (UniqueConstraint("project_id", "user_id", "role"),)
    id: Mapped[uuid.UUID] = pk()
    project_id: Mapped[uuid.UUID] = fk("projects.id")
    user_id: Mapped[uuid.UUID] = fk("users.id")
    role: Mapped[str] = mapped_column(String(20))  # PROJECT_ROLES
    created_at: Mapped[datetime] = ts()


class Invitation(Base):
    __tablename__ = "invitations"
    id: Mapped[uuid.UUID] = pk()
    org_id: Mapped[uuid.UUID] = fk("organizations.id")
    email: Mapped[str] = mapped_column(String(320), index=True)
    org_role: Mapped[str] = mapped_column(String(20), default="member")
    project_id: Mapped[uuid.UUID | None] = fk("projects.id", nullable=True)
    project_roles: Mapped[list] = jsonb(list)
    invited_by: Mapped[uuid.UUID] = fk("users.id")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = ts(nullable=True)
    revoked_at: Mapped[datetime | None] = ts(nullable=True)
    created_at: Mapped[datetime] = ts()


class MagicLinkToken(Base):
    """Only the SHA-256 hash of the token is stored. Single use is enforced atomically
    (UPDATE ... WHERE consumed_at IS NULL RETURNING)."""

    __tablename__ = "magic_link_tokens"
    id: Mapped[uuid.UUID] = pk()
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    purpose: Mapped[str] = mapped_column(String(20), default="login")  # login | invite
    invitation_id: Mapped[uuid.UUID | None] = fk("invitations.id", nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = ts(nullable=True)
    requested_ip: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = ts()


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    id: Mapped[uuid.UUID] = pk()
    user_id: Mapped[uuid.UUID] = fk("users.id")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = ts(nullable=True)
    view_as: Mapped[str | None] = mapped_column(String(20), nullable=True)  # PERSPECTIVES key; honoured only for gods
    user_agent: Mapped[str] = mapped_column(String(300), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = ts()


class DevMailbox(Base):
    """Outgoing mail captured when Resend is not configured (development / test only)."""

    __tablename__ = "dev_mailbox"
    id: Mapped[uuid.UUID] = pk()
    to_email: Mapped[str] = mapped_column(String(320), index=True)
    subject: Mapped[str] = mapped_column(String(300))
    body_text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = ts()


# ----------------------------------------------------------------------------- projects & tasks
class Project(Base):
    __tablename__ = "projects"
    id: Mapped[uuid.UUID] = pk()
    org_id: Mapped[uuid.UUID] = fk("organizations.id")
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    settings: Mapped[dict] = jsonb()  # e.g. {"data_license": "...", "commercial_use": false}
    archived_at: Mapped[datetime | None] = ts(nullable=True)
    created_at: Mapped[datetime] = ts()


class TaskDefinition(Base):
    """A named annotation task. Its schema is versioned in AnnotationSchema rows."""

    __tablename__ = "task_definitions"
    id: Mapped[uuid.UUID] = pk()
    project_id: Mapped[uuid.UUID] = fk("projects.id")
    name: Mapped[str] = mapped_column(String(200))
    instructions: Mapped[str] = mapped_column(Text, default="")
    current_schema_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    created_at: Mapped[datetime] = ts()


class AnnotationSchema(Base):
    """Immutable version of a task's annotation schema (fields, tracks, labels, rules)."""

    __tablename__ = "annotation_schemas"
    __table_args__ = (UniqueConstraint("task_definition_id", "version"),)
    id: Mapped[uuid.UUID] = pk()
    task_definition_id: Mapped[uuid.UUID] = fk("task_definitions.id")
    version: Mapped[int] = mapped_column(Integer)
    definition: Mapped[dict] = jsonb()
    created_by: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    created_at: Mapped[datetime] = ts()


class QAPolicy(Base):
    __tablename__ = "qa_policies"
    id: Mapped[uuid.UUID] = pk()
    project_id: Mapped[uuid.UUID] = fk("projects.id")
    name: Mapped[str] = mapped_column(String(200))
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    created_at: Mapped[datetime] = ts()


class QAPolicyVersion(Base):
    """Immutable policy version: routing rules + batch thresholds."""

    __tablename__ = "qa_policy_versions"
    __table_args__ = (UniqueConstraint("policy_id", "version"),)
    id: Mapped[uuid.UUID] = pk()
    policy_id: Mapped[uuid.UUID] = fk("qa_policies.id")
    version: Mapped[int] = mapped_column(Integer)
    definition: Mapped[dict] = jsonb()
    created_by: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    created_at: Mapped[datetime] = ts()


class Batch(Base):
    __tablename__ = "batches"
    id: Mapped[uuid.UUID] = pk()
    project_id: Mapped[uuid.UUID] = fk("projects.id")
    task_definition_id: Mapped[uuid.UUID] = fk("task_definitions.id")
    schema_id: Mapped[uuid.UUID] = fk("annotation_schemas.id")  # pinned schema version
    qa_policy_id: Mapped[uuid.UUID | None] = fk("qa_policies.id", nullable=True)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(30), default="open", index=True)
    shared_with_customers: Mapped[bool] = mapped_column(Boolean, default=False)
    customer_exports_allowed: Mapped[bool] = mapped_column(Boolean, default=False)
    decided_result_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    created_at: Mapped[datetime] = ts()


class Episode(Base):
    __tablename__ = "episodes"
    __table_args__ = (Index("ix_episodes_batch_state", "batch_id", "state"),)
    id: Mapped[uuid.UUID] = pk()
    project_id: Mapped[uuid.UUID] = fk("projects.id")
    batch_id: Mapped[uuid.UUID] = fk("batches.id")
    name: Mapped[str] = mapped_column(String(300))
    state: Mapped[str] = mapped_column(String(30), default="ingested", index=True)
    correlation_id: Mapped[str] = mapped_column(String(64), index=True)  # follows the episode through logs/traces
    task_instruction: Mapped[str] = mapped_column(Text, default="")
    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    # source, robot/platform identifiers, timestamps, external ids, license notes ...
    meta: Mapped[dict] = jsonb()
    ingest_errors: Mapped[list] = jsonb(list)
    rework_count: Mapped[int] = mapped_column(Integer, default=0)
    approved_revision_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    # who decides if the episode reaches adjudication. Optional: any project adjudicator may still resolve it.
    # When this is an agent, the agent runs as soon as the episode is routed to adjudication.
    adjudicator_id: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    created_by: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    created_at: Mapped[datetime] = ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


# ----------------------------------------------------------------------------- media & telemetry
class MediaAsset(Base):
    """An original upload. Immutable once status == 'uploaded'; derivatives are MediaArtifacts."""

    __tablename__ = "media_assets"
    id: Mapped[uuid.UUID] = pk()
    episode_id: Mapped[uuid.UUID] = fk("episodes.id")
    kind: Mapped[str] = mapped_column(String(20))  # video | telemetry | metadata | other
    filename: Mapped[str] = mapped_column(String(400))
    content_type: Mapped[str] = mapped_column(String(120), default="application/octet-stream")
    object_key: Mapped[str] = mapped_column(String(600), unique=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    etag: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending | uploaded | invalid
    upload_id: Mapped[str | None] = mapped_column(String(300), nullable=True)  # S3 multipart upload id
    created_by: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    created_at: Mapped[datetime] = ts()


class MediaStream(Base):
    """One camera stream of an episode (backed by one original video asset)."""

    __tablename__ = "media_streams"
    __table_args__ = (UniqueConstraint("episode_id", "camera"),)
    id: Mapped[uuid.UUID] = pk()
    episode_id: Mapped[uuid.UUID] = fk("episodes.id")
    asset_id: Mapped[uuid.UUID] = fk("media_assets.id")
    camera: Mapped[str] = mapped_column(String(120))  # camera identity, e.g. "wrist", "exterior_1"
    position: Mapped[int] = mapped_column(Integer, default=0)
    start_offset_s: Mapped[float] = mapped_column(Float, default=0.0)  # offset on the shared episode clock
    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    fps: Mapped[float | None] = mapped_column(Float, nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    codec: Mapped[str | None] = mapped_column(String(40), nullable=True)
    frame_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    probe: Mapped[dict] = jsonb()
    transcode_status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|running|done|failed
    transcode_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    transcode_attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = ts()


class MediaArtifact(Base):
    """Derived file: HLS playlists/segments (by prefix), thumbnails, previews."""

    __tablename__ = "media_artifacts"
    id: Mapped[uuid.UUID] = pk()
    episode_id: Mapped[uuid.UUID] = fk("episodes.id")
    stream_id: Mapped[uuid.UUID | None] = fk("media_streams.id", nullable=True)
    kind: Mapped[str] = mapped_column(String(30))  # hls_master | hls_rendition | thumbnail | poster
    object_key: Mapped[str] = mapped_column(String(600))
    meta: Mapped[dict] = jsonb()
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = ts()


class SensorStream(Base):
    """Telemetry reference: robot state/actions/joint values etc. A bounded, downsampled preview
    is kept in `preview` for the timeline; the full data stays in the original asset."""

    __tablename__ = "sensor_streams"
    id: Mapped[uuid.UUID] = pk()
    episode_id: Mapped[uuid.UUID] = fk("episodes.id")
    asset_id: Mapped[uuid.UUID | None] = fk("media_assets.id", nullable=True)
    name: Mapped[str] = mapped_column(String(200))  # e.g. "action", "observation.state"
    kind: Mapped[str] = mapped_column(String(40), default="vector")  # vector | pose | gripper | force_torque | other
    shape: Mapped[list] = jsonb(list)
    sample_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rate_hz: Mapped[float | None] = mapped_column(Float, nullable=True)
    channels: Mapped[list] = jsonb(list)
    preview: Mapped[dict] = jsonb()  # {"t": [...], "values": [[...]...]} downsampled
    stats: Mapped[dict] = jsonb()
    created_at: Mapped[datetime] = ts()


# ----------------------------------------------------------------------------- annotation
class Annotation(Base):
    """Container: one per episode. Holds pointers to the editable draft and latest submission."""

    __tablename__ = "annotations"
    id: Mapped[uuid.UUID] = pk()
    episode_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("episodes.id", deferrable=True, initially="DEFERRED"), unique=True)
    schema_id: Mapped[uuid.UUID] = fk("annotation_schemas.id")
    draft_revision_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    latest_submitted_revision_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    created_at: Mapped[datetime] = ts()


class AnnotationRevision(Base):
    __tablename__ = "annotation_revisions"
    __table_args__ = (UniqueConstraint("annotation_id", "revision_no"),)
    id: Mapped[uuid.UUID] = pk()
    annotation_id: Mapped[uuid.UUID] = fk("annotations.id")
    episode_id: Mapped[uuid.UUID] = fk("episodes.id")
    revision_no: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft | submitted (immutable)
    # annotator | adjudicator | import | preannotation
    origin: Mapped[str] = mapped_column(String(20), default="annotator")
    author_id: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    parent_revision_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    payload: Mapped[dict] = jsonb()  # {"format": "das.annotation/v1", "episode_labels": {}, "items": []}
    payload_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provenance: Mapped[dict] = jsonb()  # tool/model provenance for imported / pre-annotated content
    validation: Mapped[dict] = jsonb()
    autosave_seq: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    submitted_at: Mapped[datetime | None] = ts(nullable=True)


class AnnotationItem(Base):
    """Row-per-item projection of a *submitted* revision (segments, events, captions, geometry)
    for querying/metrics. The revision payload remains the canonical record."""

    __tablename__ = "annotation_items"
    __table_args__ = (Index("ix_items_rev_track", "revision_id", "track"),)
    id: Mapped[uuid.UUID] = pk()
    revision_id: Mapped[uuid.UUID] = fk("annotation_revisions.id")
    episode_id: Mapped[uuid.UUID] = fk("episodes.id")
    item_key: Mapped[str] = mapped_column(String(64))  # stable id inside the payload
    type: Mapped[str] = mapped_column(String(30))
    track: Mapped[str] = mapped_column(String(80), default="")
    label: Mapped[str | None] = mapped_column(String(200), nullable=True)
    start_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    end_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    stream: Mapped[str | None] = mapped_column(String(120), nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    data: Mapped[dict] = jsonb()


class AnnotationAssignment(Base):
    __tablename__ = "annotation_assignments"
    id: Mapped[uuid.UUID] = pk()
    episode_id: Mapped[uuid.UUID] = fk("episodes.id")
    annotator_id: Mapped[uuid.UUID] = fk("users.id")
    status: Mapped[str] = mapped_column(String(20), default="active")  # active | completed | cancelled
    assigned_by: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    created_at: Mapped[datetime] = ts()
    completed_at: Mapped[datetime | None] = ts(nullable=True)


# ----------------------------------------------------------------------------- review
class ReviewerProvenance(Base):
    """Who/what produced a review. Human rows reference a user; machine rows preserve
    provider, model, model version, prompt/rubric version, execution time, inputs and raw output."""

    __tablename__ = "reviewer_provenance"
    id: Mapped[uuid.UUID] = pk()
    reviewer_type: Mapped[str] = mapped_column(String(20))  # human | agent | deterministic | vlm | argus | sam
    user_id: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    provider: Mapped[str | None] = mapped_column(String(80), nullable=True)
    model: Mapped[str | None] = mapped_column(String(120), nullable=True)
    model_version: Mapped[str | None] = mapped_column(String(120), nullable=True)
    rubric_version: Mapped[str | None] = mapped_column(String(80), nullable=True)
    executed_at: Mapped[datetime | None] = ts(nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    inputs: Mapped[dict] = jsonb()  # references/hashes of what the reviewer saw
    raw_output: Mapped[dict] = jsonb()
    created_at: Mapped[datetime] = ts()


class ReviewAssignment(Base):
    __tablename__ = "review_assignments"
    id: Mapped[uuid.UUID] = pk()
    episode_id: Mapped[uuid.UUID] = fk("episodes.id")
    reviewer_id: Mapped[uuid.UUID] = fk("users.id")
    revision_id: Mapped[uuid.UUID | None] = fk("annotation_revisions.id", nullable=True)
    # pending (episode not yet submitted) | active | blind_submitted | completed | cancelled
    status: Mapped[str] = mapped_column(String(20), default="pending")
    assigned_by: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    created_at: Mapped[datetime] = ts()
    completed_at: Mapped[datetime | None] = ts(nullable=True)


class ReviewSubmission(Base):
    """Normalized review result - the same contract for humans and machines. Immutable."""

    __tablename__ = "review_submissions"
    id: Mapped[uuid.UUID] = pk()
    episode_id: Mapped[uuid.UUID] = fk("episodes.id")
    revision_id: Mapped[uuid.UUID] = fk("annotation_revisions.id")
    assignment_id: Mapped[uuid.UUID | None] = fk("review_assignments.id", nullable=True)
    provenance_id: Mapped[uuid.UUID] = fk("reviewer_provenance.id")
    reviewer_type: Mapped[str] = mapped_column(String(20))  # human | deterministic | vlm | argus
    # blind = the reviewer's independent pass, recorded before the annotation was revealed
    phase: Mapped[str] = mapped_column(String(10), default="final")  # blind | final
    verdict: Mapped[str | None] = mapped_column(String(20), nullable=True)  # approve | reject | uncertain
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    independent_payload: Mapped[dict] = jsonb()  # reviewer's own labels/segments (blind pass)
    created_at: Mapped[datetime] = ts()


class ReviewFinding(Base):
    __tablename__ = "review_findings"
    id: Mapped[uuid.UUID] = pk()
    submission_id: Mapped[uuid.UUID] = fk("review_submissions.id")
    episode_id: Mapped[uuid.UUID] = fk("episodes.id")
    # approve | reject | flag | correction | uncertain
    kind: Mapped[str] = mapped_column(String(20))
    severity: Mapped[str] = mapped_column(String(10), default="minor")  # critical | major | minor | info
    category: Mapped[str] = mapped_column(String(80), default="general")  # defect category
    target_type: Mapped[str] = mapped_column(String(20), default="episode")  # episode | field | item
    target_ref: Mapped[str | None] = mapped_column(String(120), nullable=True)  # field key or item id
    start_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    end_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    stream: Mapped[str | None] = mapped_column(String(120), nullable=True)
    rationale: Mapped[str] = mapped_column(Text, default="")
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    correction: Mapped[dict | None] = mapped_column(JSONB, nullable=True)  # proposed replacement value/item
    evidence: Mapped[dict] = jsonb()


# ----------------------------------------------------------------------------- adjudication
class Adjudication(Base):
    __tablename__ = "adjudications"
    id: Mapped[uuid.UUID] = pk()
    episode_id: Mapped[uuid.UUID] = fk("episodes.id")
    revision_id: Mapped[uuid.UUID] = fk("annotation_revisions.id")  # revision under dispute
    status: Mapped[str] = mapped_column(String(20), default="open")  # open | resolved
    reasons: Mapped[list] = jsonb(list)  # why it was routed here (policy rule hits)
    disagreement: Mapped[dict] = jsonb()  # computed comparison snapshot
    adjudicator_id: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    # accept_annotator | accept_reviewer | corrected | indeterminate | return_for_rework
    decision: Mapped[str | None] = mapped_column(String(30), nullable=True)
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_revision_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    created_at: Mapped[datetime] = ts()
    resolved_at: Mapped[datetime | None] = ts(nullable=True)


class AdjudicationFinding(Base):
    """Per-dispute resolution recorded by the adjudicator."""

    __tablename__ = "adjudication_findings"
    id: Mapped[uuid.UUID] = pk()
    adjudication_id: Mapped[uuid.UUID] = fk("adjudications.id")
    target_type: Mapped[str] = mapped_column(String(20))
    target_ref: Mapped[str | None] = mapped_column(String(120), nullable=True)
    resolution: Mapped[str] = mapped_column(String(30))  # annotator | reviewer | corrected | dismissed
    # which party was right - feeds per-annotator / per-reviewer / per-model quality metrics
    upheld_finding_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    severity: Mapped[str | None] = mapped_column(String(10), nullable=True)
    category: Mapped[str | None] = mapped_column(String(80), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")


class WorkflowTransition(Base):
    __tablename__ = "workflow_transitions"
    id: Mapped[uuid.UUID] = pk()
    entity_type: Mapped[str] = mapped_column(String(20))  # episode | batch
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    from_state: Mapped[str] = mapped_column(String(30))
    to_state: Mapped[str] = mapped_column(String(30))
    actor_type: Mapped[str] = mapped_column(String(20))  # user | system
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    context: Mapped[dict] = jsonb()
    created_at: Mapped[datetime] = ts()


# ----------------------------------------------------------------------------- quality gate
class EpisodeQualityResult(Base):
    __tablename__ = "episode_quality_results"
    id: Mapped[uuid.UUID] = pk()
    batch_result_id: Mapped[uuid.UUID] = fk("batch_quality_results.id")
    episode_id: Mapped[uuid.UUID] = fk("episodes.id")
    revision_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)  # exact revision evaluated
    passed: Mapped[bool] = mapped_column(Boolean)
    metrics: Mapped[dict] = jsonb()
    inputs: Mapped[dict] = jsonb()  # ids of the reviews/adjudications that fed the metrics


class BatchQualityResult(Base):
    """A recorded, reproducible gate evaluation: metrics + policy version + exact inputs."""

    __tablename__ = "batch_quality_results"
    id: Mapped[uuid.UUID] = pk()
    batch_id: Mapped[uuid.UUID] = fk("batches.id")
    policy_version_id: Mapped[uuid.UUID | None] = fk("qa_policy_versions.id", nullable=True)
    policy_snapshot: Mapped[dict] = jsonb()
    status: Mapped[str] = mapped_column(String(20), default="computed")  # computed | decided | superseded
    metrics: Mapped[dict] = jsonb()
    checks: Mapped[list] = jsonb(list)  # [{metric, op, threshold, value, passed}]
    blockers: Mapped[list] = jsonb(list)
    recommended_outcome: Mapped[str] = mapped_column(String(20))  # accept | reject | rework
    inputs_sha256: Mapped[str] = mapped_column(String(64))
    requested_by: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(20), nullable=True)  # explicit decision
    is_override: Mapped[bool] = mapped_column(Boolean, default=False)
    decided_by: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    decision_rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = ts()
    decided_at: Mapped[datetime | None] = ts(nullable=True)


# ----------------------------------------------------------------------------- exports & integrations
class ExportJob(Base):
    __tablename__ = "export_jobs"
    id: Mapped[uuid.UUID] = pk()
    project_id: Mapped[uuid.UUID] = fk("projects.id")
    batch_id: Mapped[uuid.UUID] = fk("batches.id")
    format: Mapped[str] = mapped_column(String(40), default="das.export/v1")  # das.export/v1 | lerobot-v2.1-annotations
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued | running | done | failed
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    options: Mapped[dict] = jsonb()
    summary: Mapped[dict] = jsonb()
    requested_by: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    created_at: Mapped[datetime] = ts()
    finished_at: Mapped[datetime | None] = ts(nullable=True)


class ExportArtifact(Base):
    __tablename__ = "export_artifacts"
    id: Mapped[uuid.UUID] = pk()
    export_job_id: Mapped[uuid.UUID] = fk("export_jobs.id")
    object_key: Mapped[str] = mapped_column(String(600))
    filename: Mapped[str] = mapped_column(String(300))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = ts()


class IntegrationConfig(Base):
    """Non-secret integration settings per project. Secrets stay in environment variables."""

    __tablename__ = "integration_configs"
    __table_args__ = (UniqueConstraint("project_id", "kind"),)
    id: Mapped[uuid.UUID] = pk()
    project_id: Mapped[uuid.UUID] = fk("projects.id")
    kind: Mapped[str] = mapped_column(String(40))  # vlm | argus | cvat | snowflake | machine_review
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    config: Mapped[dict] = jsonb()
    updated_by: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


# ----------------------------------------------------------------------------- AI agents
AGENT_ROLES = ("annotator", "reviewer", "adjudicator")
AGENT_RUN_FINAL = ("succeeded", "failed", "needs_human", "skipped")


class Agent(Base):
    """An AI annotator / reviewer / adjudicator. It acts through its own User row (users.is_agent), so assignment,
    independence rules, immutability and the audit trail apply to it exactly as they do to a person."""

    __tablename__ = "agents"
    id: Mapped[uuid.UUID] = pk()
    project_id: Mapped[uuid.UUID] = fk("projects.id")
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", deferrable=True, initially="DEFERRED"), unique=True)
    role: Mapped[str] = mapped_column(String(20))  # AGENT_ROLES; fixed for the life of the agent
    name: Mapped[str] = mapped_column(String(200))
    provider: Mapped[str] = mapped_column(String(40))  # mock | openrouter | anthropic | openai_compatible
    model: Mapped[str] = mapped_column(String(200))
    base_url: Mapped[str | None] = mapped_column(String(400), nullable=True)  # openai_compatible only
    # "bring your own key": encrypted at rest (das.agents.vault), never returned by the API. NULL = the server's key.
    api_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    api_key_hint: Mapped[str | None] = mapped_column(String(12), nullable=True)  # last characters, for recognition only
    spend_limit_usd: Mapped[float] = mapped_column(Float, default=5.0)
    spent_usd: Mapped[float] = mapped_column(Float, default=0.0)
    settings: Mapped[dict] = jsonb()
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[uuid.UUID | None] = fk("users.id", nullable=True)
    created_at: Mapped[datetime] = ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    archived_at: Mapped[datetime | None] = ts(nullable=True)


class AgentRun(Base):
    """One attempt by an agent to do one piece of work on one episode."""

    __tablename__ = "agent_runs"
    __table_args__ = (UniqueConstraint("agent_id", "trigger_id"), Index("ix_agent_runs_project_created", "project_id", "created_at"))
    id: Mapped[uuid.UUID] = pk()
    agent_id: Mapped[uuid.UUID] = fk("agents.id")
    project_id: Mapped[uuid.UUID] = fk("projects.id")
    batch_id: Mapped[uuid.UUID | None] = fk("batches.id", nullable=True)
    episode_id: Mapped[uuid.UUID | None] = fk("episodes.id", nullable=True)
    role: Mapped[str] = mapped_column(String(20))  # annotator | reviewer | adjudicator | test
    trigger_id: Mapped[str] = mapped_column(String(80))  # the request that started it (idempotency for redelivery)
    # queued | running | retrying | succeeded | failed | needs_human | skipped
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)  # the reason, in plain words
    summary: Mapped[str] = mapped_column(Text, default="")  # what it did, once finished
    provider: Mapped[str | None] = mapped_column(String(40), nullable=True)
    model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    model_calls: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    reserved_usd: Mapped[float] = mapped_column(Float, default=0.0)  # held against the spend limit while a call is in flight
    result: Mapped[dict] = jsonb()
    created_at: Mapped[datetime] = ts()
    started_at: Mapped[datetime | None] = ts(nullable=True)
    finished_at: Mapped[datetime | None] = ts(nullable=True)


class AgentEvent(Base):
    """Append-only log of what an agent did and why (the in-app activity log)."""

    __tablename__ = "agent_events"
    __table_args__ = (Index("ix_agent_events_project_seq", "project_id", "seq"),)
    id: Mapped[uuid.UUID] = pk()
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), unique=True)
    at: Mapped[datetime] = ts()
    project_id: Mapped[uuid.UUID] = fk("projects.id", index=False)
    agent_id: Mapped[uuid.UUID] = fk("agents.id")
    run_id: Mapped[uuid.UUID | None] = fk("agent_runs.id", nullable=True)
    episode_id: Mapped[uuid.UUID | None] = fk("episodes.id", nullable=True)
    level: Mapped[str] = mapped_column(String(10), default="info")  # info | warning | error
    kind: Mapped[str] = mapped_column(String(60), index=True)  # e.g. run.started, model.response, validation.failed
    message: Mapped[str] = mapped_column(Text, default="")
    data: Mapped[dict] = jsonb()


# ----------------------------------------------------------------------------- audit & outbox
class AuditEvent(Base):
    """Append-only audit trail."""

    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_entity", "entity_type", "entity_id"),)
    id: Mapped[uuid.UUID] = pk()
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), unique=True)
    at: Mapped[datetime] = ts()
    actor_type: Mapped[str] = mapped_column(String(20))  # user | system | machine
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    action: Mapped[str] = mapped_column(String(80), index=True)
    entity_type: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    org_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    episode_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    data: Mapped[dict] = jsonb()
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class OutboxEvent(Base):
    """Transactional outbox: written in the same transaction as the business change,
    relayed to NATS JetStream by the worker (at-least-once; consumers are idempotent)."""

    __tablename__ = "outbox_events"
    id: Mapped[uuid.UUID] = pk()
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), unique=True)
    subject: Mapped[str] = mapped_column(String(120))
    payload: Mapped[dict] = jsonb()
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = ts()
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class ProcessedEvent(Base):
    """Idempotency ledger for NATS consumers (event id + consumer name)."""

    __tablename__ = "processed_events"
    __table_args__ = (UniqueConstraint("consumer", "event_id"),)
    id: Mapped[uuid.UUID] = pk()
    consumer: Mapped[str] = mapped_column(String(80))
    event_id: Mapped[str] = mapped_column(String(80))
    processed_at: Mapped[datetime] = ts()


class WarehouseCursor(Base):
    """CDC boundary for the downstream warehouse sync (last exported audit/outbox sequence)."""

    __tablename__ = "warehouse_cursors"
    name: Mapped[str] = mapped_column(String(80), primary_key=True)
    last_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
