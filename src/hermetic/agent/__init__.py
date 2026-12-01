"""Agent stage: the Claude-backed implementations of the generator's interfaces."""

from __future__ import annotations

from hermetic.agent.claude import PROMPT_VERSION, ClaudeAuthor
from hermetic.agent.infer import INFER_PROMPT_VERSION, ClaudeInferrer
from hermetic.agent.model import DEFAULT_MODEL, choose_model

__all__ = [
    "DEFAULT_MODEL",
    "INFER_PROMPT_VERSION",
    "PROMPT_VERSION",
    "ClaudeAuthor",
    "ClaudeInferrer",
    "choose_model",
]
