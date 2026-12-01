"""What the model calls that wrote a run's tests used.

It imports nothing from Hermetic, so the agent stage and run history can both depend on it.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class GenerationUsage(BaseModel):
    """What authoring the tests of a run took, as the Agent SDK reported it.

    The cost is the SDK's own estimate, not an invoice. `models` are the models that answered,
    which shows what an alias such as `sonnet` resolved to. A call that failed or got no reply
    (one that timed out, say) is in none of these figures. A run record can arrive through the
    web API, so no figure may be negative, infinite or not a number.
    """

    model_config = ConfigDict(frozen=True)

    models: list[str] = Field(default_factory=list)
    calls: int = Field(default=0, ge=0)  # replies from the model, retries included
    # Calls made again after the validator refused a test.
    retries: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cached_tokens: int = Field(default=0, ge=0)  # read from or written to the prompt cache
    # None unless every reply reported one.
    cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    # Time the model took, summed over calls (they overlap).
    seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False)
