"""AI agents: agent users, agent configuration, runs and the activity log; per-episode adjudicator

Revision ID: 0004
Revises: 0003
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def _fk(col, target, nullable=False):
    return sa.Column(col, sa.Uuid(), sa.ForeignKey(target, deferrable=True, initially="DEFERRED"), nullable=nullable)


def upgrade() -> None:
    op.add_column("users", sa.Column("is_agent", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("episodes", _fk("adjudicator_id", "users.id", nullable=True))
    op.create_index("ix_episodes_adjudicator_id", "episodes", ["adjudicator_id"])
    now = sa.text("now()")
    op.create_table(
        "agents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _fk("project_id", "projects.id"), _fk("user_id", "users.id"),
        sa.Column("role", sa.String(20), nullable=False), sa.Column("name", sa.String(200), nullable=False),
        sa.Column("provider", sa.String(40), nullable=False), sa.Column("model", sa.String(200), nullable=False),
        sa.Column("base_url", sa.String(400)), sa.Column("api_key_enc", sa.Text()), sa.Column("api_key_hint", sa.String(12)),
        sa.Column("spend_limit_usd", sa.Float(), nullable=False, server_default="5"),
        sa.Column("spent_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("settings", JSONB(), nullable=False, server_default="{}"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        _fk("created_by", "users.id", nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("archived_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("user_id"))
    op.create_index("ix_agents_project_id", "agents", ["project_id"])
    op.create_table(
        "agent_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _fk("agent_id", "agents.id"), _fk("project_id", "projects.id"), _fk("batch_id", "batches.id", True), _fk("episode_id", "episodes.id", True),
        sa.Column("role", sa.String(20), nullable=False), sa.Column("trigger_id", sa.String(80), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_code", sa.String(60)), sa.Column("error", sa.Text()),
        sa.Column("summary", sa.Text(), nullable=False, server_default=""),
        sa.Column("provider", sa.String(40)), sa.Column("model", sa.String(200)),
        sa.Column("model_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("reserved_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("result", JSONB(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("started_at", sa.DateTime(timezone=True)), sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("agent_id", "trigger_id"))
    for col in ("agent_id", "project_id", "batch_id", "episode_id", "status"):
        op.create_index(f"ix_agent_runs_{col}", "agent_runs", [col])
    op.create_index("ix_agent_runs_project_created", "agent_runs", ["project_id", "created_at"])
    op.create_table(
        "agent_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("seq", sa.BigInteger(), sa.Identity(), nullable=False, unique=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        _fk("project_id", "projects.id"), _fk("agent_id", "agents.id"), _fk("run_id", "agent_runs.id", True), _fk("episode_id", "episodes.id", True),
        sa.Column("level", sa.String(10), nullable=False, server_default="info"),
        sa.Column("kind", sa.String(60), nullable=False),
        sa.Column("message", sa.Text(), nullable=False, server_default=""),
        sa.Column("data", JSONB(), nullable=False, server_default="{}"))
    for col in ("agent_id", "run_id", "episode_id", "kind"):
        op.create_index(f"ix_agent_events_{col}", "agent_events", [col])
    op.create_index("ix_agent_events_project_seq", "agent_events", ["project_id", "seq"])
    op.execute("CREATE TRIGGER trg_immutable_agent_events BEFORE UPDATE OR DELETE ON agent_events FOR EACH ROW EXECUTE FUNCTION das_forbid_change()")


def downgrade() -> None:
    op.drop_table("agent_events")
    op.drop_table("agent_runs")
    op.drop_table("agents")
    op.drop_index("ix_episodes_adjudicator_id", "episodes")
    op.drop_column("episodes", "adjudicator_id")
    op.drop_column("users", "is_agent")
