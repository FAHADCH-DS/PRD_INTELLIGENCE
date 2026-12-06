from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


class IssueType(StrEnum):
    AMBIGUITY = "ambiguity"
    COMPLETENESS = "completeness"
    VERIFIABILITY = "verifiability"
    ATOMICITY = "atomicity"
    CONSISTENCY = "consistency"
    FEASIBILITY = "feasibility"
    AUTHORITY = "authority"
    TRACEABILITY = "traceability"
    EXCEPTIONS = "exceptions"
    TERMINOLOGY = "terminology"


class IssueSeverity(StrEnum):
    BLOCKER = "blocker"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Issue(BaseModel):
    requirement_id: str | None = None
    source_location: str
    issue_type: IssueType
    severity: IssueSeverity
    description: str
    suggestion: str


class RequirementRecord(BaseModel):
    requirement_id: str
    priority: Literal["Must", "Should", "Could", "Won't", "TBC - stakeholder"] = (
        "TBC - stakeholder"
    )
    source_location: str
    source_text: str
    acceptance_criteria: list[str]
    verification_method: str
    tags: list[str] = Field(default_factory=list)


class AnalystReport(BaseModel):
    issues: list[Issue]
    missing_sections: list[str] = Field(default_factory=list)
    clarification_questions: list[str] = Field(default_factory=list)
    vague_terms: list[str] = Field(default_factory=list)


class EngineeringOutput(BaseModel):
    final_prd: str = Field(min_length=1)
    requirements: list[RequirementRecord]
    unresolved_tbcs: list[str] = Field(default_factory=list)
    proposed_items: list[str] = Field(default_factory=list)


class ValidationResult(BaseModel):
    passed: bool
    score: float = Field(ge=0, le=100)
    issue_ids: list[str] = Field(default_factory=list)
    unsupported_assumptions: list[str] = Field(default_factory=list)
    unresolved_tbcs: list[str] = Field(default_factory=list)
