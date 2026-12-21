"""The "forms" the LLM must fill in. Pydantic checks every answer against them.

Fixed forms let plain code read the agent's conclusions, e.g. the evaluation in
week 5 checks `cause` and `root_cause_service` against an answer key.
"""

from typing import Literal

from pydantic import BaseModel, Field

Cause = Literal[
    "bad_setting_change",  # a settings change or feature flag broke something
    "slow_external_dependency",  # the external bank is slow or failing
    "service_crashed",  # an application crashed and stopped
    "out_of_memory",  # killed for using more memory than its limit
    "cpu_saturation",  # using all its CPU, e.g. a runaway background job
    "database_errors",  # database failures such as 'database is locked'
    "false_alarm",  # nothing is actually broken (any more)
    "unknown",
]


class Finding(BaseModel):
    summary: str = Field(description="2-3 sentences: what this investigator found")
    evidence: list[str] = Field(
        description="Short facts with numbers and UTC times, e.g. 'payments: 81 x TimeoutError calling bank (limit 10 ms) since 10:16:50'"
    )
    suspected_service: str | None = Field(description="The service that looks like the source of the problem, or null")


class Hypothesis(BaseModel):
    service: str = Field(description="gateway, orders, payments, inventory, bank, or none")
    cause: Cause
    explanation: str
    supporting_evidence: list[str]
    confidence: float = Field(ge=0, le=1)
    check_to_disprove: str = Field(description="One concrete check with the tools that would show this hypothesis is WRONG")
    suggested_fix: str = Field(description="What a human should approve, e.g. 'roll back BANK_TIMEOUT_MS on payments to 2000'")


class Hypotheses(BaseModel):
    hypotheses: list[Hypothesis] = Field(min_length=1, max_length=3, description="Most likely first")


class Verdict(BaseModel):
    holds: bool = Field(description="true if nothing you checked disproved the hypothesis")
    reasoning: str
    evidence: list[str]


class DiagnosisReport(BaseModel):
    """What the single-agent baseline fills in directly."""

    root_cause_service: str = Field(description="gateway, orders, payments, inventory, bank, or none")
    cause: Cause
    summary: str
    evidence: list[str]
    confidence: float = Field(ge=0, le=1)
    suggested_fix: str


class Diagnosis(DiagnosisReport):
    verified: bool = Field(description="true if the verify step tried to disprove it and could not")


Action = Literal["restart_service", "rollback_setting", "no_action", "escalate_to_human"]


class FixPlan(BaseModel):
    action: Action
    service: str | None = Field(description="The service to act on; null for no_action and escalate_to_human")
    setting_key: str | None = Field(default=None, description="Only for rollback_setting: the setting to roll back")
    reason: str
    expected_outcome: str = Field(description="What should be true once it worked, e.g. 'gateway errors below 1% within 2 minutes'")
