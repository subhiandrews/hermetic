"""The model the agent stages use."""

from __future__ import annotations

# An alias with no version; the Agent SDK decides which Sonnet release it means.
DEFAULT_MODEL = "sonnet"


def choose_model(model: str | None) -> str:
    """The model to ask for: `model`, or the default when none was given.

    A blank name is refused. It is usually an unset variable, and taking the default then would
    leave someone believing they had chosen a model.
    """
    if model is None:
        return DEFAULT_MODEL
    if not model.strip():
        raise ValueError(f"a model name must not be blank; leave it out to use {DEFAULT_MODEL}")
    return model
