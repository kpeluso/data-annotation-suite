"""immutability triggers for submitted work and append-only audit

Revision ID: 0002
Revises: 0001
"""
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

UP = """
CREATE OR REPLACE FUNCTION das_forbid_change() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'table % is append-only / immutable (%)', TG_TABLE_NAME, TG_OP USING ERRCODE = 'restrict_violation';
END $$ LANGUAGE plpgsql;

-- submitted annotation revisions: payload, hash and identity can never change again
CREATE OR REPLACE FUNCTION das_guard_revision() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF OLD.status = 'submitted' THEN RAISE EXCEPTION 'submitted annotation revisions cannot be deleted' USING ERRCODE = 'restrict_violation'; END IF;
    RETURN OLD;
  END IF;
  IF OLD.status = 'submitted' AND (NEW.payload IS DISTINCT FROM OLD.payload OR NEW.payload_sha256 IS DISTINCT FROM OLD.payload_sha256
       OR NEW.status IS DISTINCT FROM OLD.status OR NEW.author_id IS DISTINCT FROM OLD.author_id
       OR NEW.revision_no IS DISTINCT FROM OLD.revision_no OR NEW.episode_id IS DISTINCT FROM OLD.episode_id) THEN
    RAISE EXCEPTION 'submitted annotation revisions are immutable; create a new revision' USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE TRIGGER trg_guard_revision BEFORE UPDATE OR DELETE ON annotation_revisions FOR EACH ROW EXECUTE FUNCTION das_guard_revision();

CREATE TRIGGER trg_immutable_review_submissions BEFORE UPDATE OR DELETE ON review_submissions FOR EACH ROW EXECUTE FUNCTION das_forbid_change();
CREATE TRIGGER trg_immutable_review_findings BEFORE UPDATE OR DELETE ON review_findings FOR EACH ROW EXECUTE FUNCTION das_forbid_change();
CREATE TRIGGER trg_immutable_reviewer_provenance BEFORE UPDATE OR DELETE ON reviewer_provenance FOR EACH ROW EXECUTE FUNCTION das_forbid_change();
CREATE TRIGGER trg_immutable_audit BEFORE UPDATE OR DELETE ON audit_events FOR EACH ROW EXECUTE FUNCTION das_forbid_change();
CREATE TRIGGER trg_immutable_transitions BEFORE UPDATE OR DELETE ON workflow_transitions FOR EACH ROW EXECUTE FUNCTION das_forbid_change();
CREATE TRIGGER trg_immutable_schemas BEFORE UPDATE OR DELETE ON annotation_schemas FOR EACH ROW EXECUTE FUNCTION das_forbid_change();
CREATE TRIGGER trg_immutable_policy_versions BEFORE UPDATE OR DELETE ON qa_policy_versions FOR EACH ROW EXECUTE FUNCTION das_forbid_change();

-- resolved adjudications are frozen
CREATE OR REPLACE FUNCTION das_guard_adjudication() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'DELETE' OR OLD.status = 'resolved' THEN
    RAISE EXCEPTION 'adjudications cannot be deleted, and resolved adjudications cannot be changed' USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE TRIGGER trg_guard_adjudication BEFORE UPDATE OR DELETE ON adjudications FOR EACH ROW EXECUTE FUNCTION das_guard_adjudication();

-- decided quality results are frozen
CREATE OR REPLACE FUNCTION das_guard_quality_result() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'DELETE' OR OLD.status = 'decided' OR NEW.metrics IS DISTINCT FROM OLD.metrics
     OR NEW.policy_snapshot IS DISTINCT FROM OLD.policy_snapshot OR NEW.inputs_sha256 IS DISTINCT FROM OLD.inputs_sha256 THEN
    RAISE EXCEPTION 'recorded quality results are immutable' USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE TRIGGER trg_guard_quality_result BEFORE UPDATE OR DELETE ON batch_quality_results FOR EACH ROW EXECUTE FUNCTION das_guard_quality_result();
CREATE TRIGGER trg_immutable_episode_quality BEFORE UPDATE OR DELETE ON episode_quality_results FOR EACH ROW EXECUTE FUNCTION das_forbid_change();
"""

DOWN = """
DROP TRIGGER IF EXISTS trg_immutable_episode_quality ON episode_quality_results;
DROP TRIGGER IF EXISTS trg_guard_quality_result ON batch_quality_results;
DROP TRIGGER IF EXISTS trg_guard_adjudication ON adjudications;
DROP TRIGGER IF EXISTS trg_immutable_policy_versions ON qa_policy_versions;
DROP TRIGGER IF EXISTS trg_immutable_schemas ON annotation_schemas;
DROP TRIGGER IF EXISTS trg_immutable_transitions ON workflow_transitions;
DROP TRIGGER IF EXISTS trg_immutable_audit ON audit_events;
DROP TRIGGER IF EXISTS trg_immutable_reviewer_provenance ON reviewer_provenance;
DROP TRIGGER IF EXISTS trg_immutable_review_findings ON review_findings;
DROP TRIGGER IF EXISTS trg_immutable_review_submissions ON review_submissions;
DROP TRIGGER IF EXISTS trg_guard_revision ON annotation_revisions;
DROP FUNCTION IF EXISTS das_guard_quality_result(); DROP FUNCTION IF EXISTS das_guard_adjudication();
DROP FUNCTION IF EXISTS das_guard_revision(); DROP FUNCTION IF EXISTS das_forbid_change();
"""


def upgrade() -> None:
    op.execute(UP)


def downgrade() -> None:
    op.execute(DOWN)
