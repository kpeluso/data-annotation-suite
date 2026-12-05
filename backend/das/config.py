"""Central configuration. Every value comes from environment variables (see .env.example)."""
import os
from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=os.environ.get("DAS_ENV_FILE", ".env"), env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"  # development | test | production
    app_base_url: str = "http://localhost:3000"  # public origin used in magic links
    log_level: str = "INFO"

    # PostgreSQL (Supabase-hosted in production). The FastAPI backend is the only trusted DB client.
    database_url: str = "postgresql+psycopg://das:das@127.0.0.1:55432/das"
    dbos_system_database_url: str = ""  # defaults to database_url (DBOS uses its own "dbos" schema)
    db_pool_size: int = 5

    # Sessions / magic links
    session_secret: str = "dev-only-insecure-secret-change-me-0123456789abcdef"
    session_ttl_hours: int = 12
    session_cookie_name: str = "das_session"
    cookie_secure: bool = False  # MUST be true in production (HTTPS)
    magic_link_ttl_minutes: int = 15
    invitation_ttl_hours: int = 72
    rl_login_per_email_per_hour: int = 5
    rl_login_per_ip_per_hour: int = 30
    rl_verify_per_ip_per_10min: int = 20
    bootstrap_owner_email: str = ""  # first owner, created by `das bootstrap`

    # Email (Resend). Without an API key the app runs in "dev mailbox" mode (no mail leaves the machine).
    resend_api_key: str = ""
    email_from: str = ""  # e.g. "Data Platform <login@somuchflare.com>" (a domain verified in Resend)
    resend_api_url: str = "https://api.resend.com/emails"
    # Resend's SMTP-style settings are accepted as aliases: the SMTP password *is* the Resend API key.
    smtp_host: str = ""
    smtp_pass: str = ""
    smtp_from: str = ""

    # Redis (cache / rate limits only - never the system of record)
    redis_url: str = "redis://127.0.0.1:56379/0"

    # NATS JetStream
    nats_url: str = "nats://127.0.0.1:54222"
    nats_stream: str = "DAS"
    nats_stream_max_mb: int = 128  # disk cap for the event stream (the dead-letter stream gets a quarter)
    outbox_poll_seconds: float = 0.5

    # S3 / MinIO
    s3_endpoint_url: str = "http://127.0.0.1:59000"  # internal endpoint used by API/workers
    s3_public_endpoint_url: str = ""  # endpoint the *browser* uses for presigned uploads (defaults to internal)
    s3_access_key: str = "das-dev-access"
    s3_secret_key: str = "das-dev-secret-key"
    s3_region: str = "us-east-1"
    s3_bucket: str = "das-media"
    presign_ttl_seconds: int = 900
    max_upload_bytes: int = 5 * 1024**3

    # Media / FFmpeg
    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"
    transcode_renditions: str = "360,720"  # target heights; never upscaled above source
    transcode_threads: int = 1
    transcode_timeout_seconds: int = 1800
    transcode_max_concurrency: int = 1
    hls_segment_seconds: int = 4
    thumbnail_interval_seconds: int = 10
    work_dir: str = "/tmp/das-work"

    # Worker roles: comma list of relay,workflow,media
    worker_roles: str = "relay,workflow,media"

    # Automated reviewers
    machine_reviewers: str = "deterministic,mock_vlm"  # comma list; add "vlm" and/or "argus" when configured
    vlm_provider: str = ""  # "anthropic" | "openai_compatible" | "" (disabled)
    vlm_api_key: str = ""
    vlm_model: str = ""
    vlm_base_url: str = ""
    vlm_max_frames: int = 8
    # Meta SAM 3.1 (segmentation / tracking). The key alone makes the "sam" reviewer and box pre-annotation available;
    # a project opts in through its settings (see docs/integrations.md). $0.20 per 1,000 video frames.
    meta_api_key: str = ""
    sam_base_url: str = "https://api.meta.ai/v1"
    sam_model: str = "sam-3.1"
    sam_proxy_fps: float = 2.0          # frames per second actually sent (and billed)
    sam_proxy_width: int = 640
    sam_max_frames: int = 300           # per request; longer clips are sampled more sparsely
    sam_item_interval_s: float = 1.0    # one suggested box per object per this many seconds
    sam_max_spend_usd: float = 15.0     # local hard stop, counted in the ledger file
    sam_ledger_path: str = ""           # default: <WORK_DIR>/sam-usage.jsonl
    # Shortcut: an OpenRouter key alone switches the VLM reviewer on (OpenAI-compatible endpoint, Claude by default).
    openrouter_api_key: str = ""
    # AI agents (annotator / reviewer / adjudicator), configured per project in the app. Keys here are the server-wide
    # defaults; an agent may instead carry its own key (encrypted in the database with AGENT_KEY_SECRET).
    anthropic_api_key: str = ""               # optional server-wide key for agents that use the Anthropic provider
    agent_key_secret: str = ""                # encrypts keys entered in the app; defaults to SESSION_SECRET
    agent_platform_max_spend_usd: float = 10.0  # hard stop for ALL agents that use a server-wide key, on top of each agent's own limit
    agent_allow_private_base_urls: bool = False  # allow an OpenAI-compatible agent to call a private/loopback address (e.g. local Ollama)
    argus_base_url: str = ""
    argus_api_key: str = ""
    cvat_base_url: str = ""
    cvat_token: str = ""

    # Snowflake (downstream analytics only; safe to leave disabled)
    snowflake_enabled: bool = False
    snowflake_account: str = ""
    snowflake_user: str = ""
    snowflake_private_key_path: str = ""
    snowflake_password: str = ""
    snowflake_role: str = ""
    snowflake_warehouse: str = ""
    snowflake_database: str = "DAS"
    snowflake_schema: str = "RAW"

    # Off-host backup copy (any S3-compatible bucket, e.g. Cloudflare R2). Empty = backups stay on this host only.
    backup_s3_endpoint: str = ""   # e.g. https://<account id>.r2.cloudflarestorage.com
    backup_s3_bucket: str = ""
    backup_s3_access_key: str = ""
    backup_s3_secret_key: str = ""
    backup_keep_remote_dumps: int = 30
    backup_s3_max_gb: float = 9.0  # never grow the off-host bucket beyond this (Cloudflare R2's free tier is 10 GB)

    # Observability
    otel_exporter_otlp_endpoint: str = ""  # e.g. http://otel-collector:4318 ; empty disables export
    otel_service_name: str = "das"
    metrics_enabled: bool = True

    @model_validator(mode="after")
    def _normalise(self):
        # Supabase hands out "postgresql://..." URLs; SQLAlchemy needs the psycopg (v3) driver named explicitly.
        for f in ("database_url", "dbos_system_database_url"):
            v = getattr(self, f)
            for pre in ("postgresql://", "postgres://"):
                if v.startswith(pre):
                    setattr(self, f, "postgresql+psycopg://" + v[len(pre):])
        if not self.resend_api_key and self.smtp_pass and "resend" in self.smtp_host:
            self.resend_api_key = self.smtp_pass
        if self.openrouter_api_key and not self.vlm_api_key:
            self.vlm_provider, self.vlm_api_key = "openai_compatible", self.openrouter_api_key
            self.vlm_base_url = self.vlm_base_url or "https://openrouter.ai/api/v1"
            self.vlm_model = self.vlm_model or "anthropic/claude-opus-5.5"
            names = [n.strip() for n in self.machine_reviewers.split(",") if n.strip()]
            if "vlm" not in names:
                self.machine_reviewers = ",".join(names + ["vlm"])
        if not self.email_from and self.smtp_from:
            self.email_from = self.smtp_from
        return self

    @property
    def is_prod(self) -> bool:
        return self.app_env == "production"

    @property
    def dbos_url(self) -> str:
        url = self.dbos_system_database_url or self.database_url
        return url

    def validate_for_production(self) -> list[str]:
        problems = []
        if self.is_prod:
            if "dev-only" in self.session_secret or len(self.session_secret) < 32:
                problems.append("SESSION_SECRET must be a random value of at least 32 characters")
            if not self.cookie_secure:
                problems.append("COOKIE_SECURE must be true in production")
            if not self.app_base_url.startswith("https://"):
                problems.append("APP_BASE_URL must be https:// in production")
            if self.s3_secret_key == "das-dev-secret-key":
                problems.append("S3_SECRET_KEY still has the development default")
        return problems


@lru_cache
def get_settings() -> Settings:
    return Settings()
