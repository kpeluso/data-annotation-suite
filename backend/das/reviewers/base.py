"""Normalized review-result contract shared by human and machine reviewers."""
from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import BaseModel, Field

FindingKind = Literal["approve", "reject", "flag", "correction", "uncertain"]
Severity = Literal["critical", "major", "minor", "info"]


class Finding(BaseModel):
    kind: FindingKind
    severity: Severity = "minor"
    category: str = "general"
    target_type: Literal["episode", "field", "item"] = "episode"
    target_ref: str | None = None
    start_s: float | None = None
    end_s: float | None = None
    stream: str | None = None
    rationale: str = ""
    confidence: float | None = Field(default=None, ge=0, le=1)
    correction: dict | None = None
    evidence: dict = Field(default_factory=dict)


class ReviewResult(BaseModel):
    reviewer_type: Literal["human", "agent", "deterministic", "vlm", "argus", "sam"]
    provider: str | None = None
    model: str | None = None
    model_version: str | None = None
    rubric_version: str | None = None
    verdict: Literal["approve", "reject", "uncertain"]
    confidence: float | None = Field(default=None, ge=0, le=1)
    summary: str = ""
    findings: list[Finding] = Field(default_factory=list)
    inputs: dict = Field(default_factory=dict)
    raw_output: dict = Field(default_factory=dict)
    duration_ms: int | None = None


@dataclass
class ReviewContext:
    """Everything a machine reviewer may look at."""
    episode_id: str
    revision_id: str
    task_instruction: str
    schema: dict
    payload: dict
    payload_sha256: str
    duration_s: float | None
    streams: list[dict] = field(default_factory=list)          # camera, duration_s, fps, width, height, start_offset_s
    sensor_streams: list[dict] = field(default_factory=list)   # name, stats, ...
    frame_provider: object | None = None                       # callable(stream, t) -> jpeg bytes (may be None)
    video_provider: object | None = None                       # callable(stream) -> (local path of the original, start offset s)
    project_settings: dict = field(default_factory=dict)


class MachineReviewer(Protocol):
    name: str

    def available(self) -> tuple[bool, str]:
        """(is usable, reason if not)"""

    def review(self, ctx: ReviewContext) -> ReviewResult: ...


class ReviewerUnavailable(RuntimeError):
    pass
