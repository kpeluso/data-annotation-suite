from ..config import get_settings
from .argus import ArgusReviewer
from .base import Finding, MachineReviewer, ReviewContext, ReviewerUnavailable, ReviewResult  # noqa: F401
from .deterministic import DeterministicReviewer
from .mock_vlm import MockVLMReviewer
from .sam import SamReviewer
from .vlm import VLMReviewer

REGISTRY = {"deterministic": DeterministicReviewer, "mock_vlm": MockVLMReviewer, "vlm": VLMReviewer, "sam": SamReviewer, "argus": ArgusReviewer}


def configured_reviewers(names: list[str] | None = None) -> list[MachineReviewer]:
    names = names or [n.strip() for n in get_settings().machine_reviewers.split(",") if n.strip()]
    return [REGISTRY[n]() for n in names if n in REGISTRY]
