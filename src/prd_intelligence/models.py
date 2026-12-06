from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, model_validator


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


class DefectType(StrEnum):
    AMBIGUOUS = "ambiguous"
    MISSING = "missing"
    INCORRECT = "incorrect"
    CONFLICTING = "conflicting"


class PrioritySource(StrEnum):
    STAKEHOLDER_CONFIRMED = "stakeholder-confirmed"
    AI_SUGGESTED = "AI-suggested"
    TBC = "TBC - stakeholder"


class RequirementDisposition(StrEnum):
    RETAINED = "retained"
    MERGED = "merged"
    SPLIT = "split"
    REPLACED = "replaced"
    REJECTED = "rejected"
    DUPLICATE = "duplicate"


class StatementClassification(StrEnum):
    FUNCTIONAL_REQUIREMENT = "functional_requirement"
    NON_FUNCTIONAL_REQUIREMENT = "non_functional_requirement"
    BUSINESS_RULE = "business_rule"
    CONSTRAINT = "constraint"
    ASSUMPTION = "assumption"
    SUGGESTION = "suggestion"
    BACKGROUND = "background"
    EXPLANATORY = "explanatory"
    OTHER = "other"


class SemanticFindingType(StrEnum):
    MISSING_SOURCE_REQUIREMENT = "missing_source_requirement"
    MEANING_CHANGED = "meaning_changed"
    CONDITION_OR_RESTRICTION_LOST = "condition_or_restriction_lost"
    UNSUPPORTED_REQUIREMENT = "unsupported_requirement"
    INVALID_TRACEABILITY = "invalid_traceability"
    AMBIGUITY_NOT_PRESERVED = "ambiguity_not_preserved"
    OTHER = "other"


class SourceStatement(BaseModel):
    source_id: str = Field(min_length=1)
    original_requirement_id: str | None = None
    classification: StatementClassification
    original_text: str = Field(min_length=1)
    source_location: str = Field(min_length=1)
    classification_reason: str = Field(min_length=1)


class Issue(BaseModel):
    issue_id: str = Field(min_length=1)
    requirement_id: str | None = None
    source_location: str = Field(min_length=1)
    original_text: str | None
    defect_type: DefectType
    issue_type: IssueType
    severity: IssueSeverity
    description: str = Field(min_length=1)
    business_impact: str = Field(min_length=1)
    technical_impact: str = Field(min_length=1)
    suggestion: str = Field(min_length=1)
    stakeholder_clarification_required: bool


class RequirementRecord(BaseModel):
    requirement_id: str = Field(min_length=1)
    classification: StatementClassification
    requirement: str = Field(min_length=1)
    priority: Literal["Must", "Should", "Could", "Won't", "TBC - stakeholder"] = (
        "TBC - stakeholder"
    )
    priority_source: PrioritySource = PrioritySource.TBC
    original_requirement_ids: list[str] = Field(default_factory=list)
    source_location: str = Field(min_length=1)
    source_text: str = Field(min_length=1)
    acceptance_criteria: list[str] = Field(min_length=1)
    verification_method: str = Field(min_length=1)
    changes_made: str = Field(min_length=1)
    meaning_preserved: bool
    stakeholder_confirmation_required: bool
    tags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_priority_source(self):
        if self.priority == "TBC - stakeholder":
            if self.priority_source != PrioritySource.TBC:
                raise ValueError("An unresolved priority must have a TBC source.")
        elif self.priority_source == PrioritySource.TBC:
            raise ValueError("A decided priority must identify its source.")
        return self


class RequirementDispositionRecord(BaseModel):
    original_requirement_id: str = Field(min_length=1)
    disposition: RequirementDisposition
    resulting_requirement_ids: list[str]
    rationale: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_resulting_requirements(self):
        if self.disposition == RequirementDisposition.REJECTED:
            if self.resulting_requirement_ids:
                raise ValueError("A rejected requirement cannot have a resulting ID.")
        elif not self.resulting_requirement_ids:
            raise ValueError("This disposition must identify resulting requirements.")
        return self


class ClarificationQuestion(BaseModel):
    question_id: str = Field(min_length=1)
    requirement_id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    ambiguity_or_missing_information: str = Field(min_length=1)
    why_needed: str = Field(min_length=1)
    suggested_answer_options: list[str]
    allows_custom_answer: bool
    skippable: bool


class AnalystReport(BaseModel):
    issues: list[Issue]
    source_statements: list[SourceStatement] = Field(default_factory=list)
    missing_sections: list[str] = Field(default_factory=list)
    clarification_questions: list[ClarificationQuestion] = Field(default_factory=list)
    vague_terms: list[str] = Field(default_factory=list)


class EngineeringOutput(BaseModel):
    final_prd: str = Field(min_length=1)
    requirements: list[RequirementRecord]
    requirement_dispositions: list[RequirementDispositionRecord]
    unresolved_tbcs: list[str] = Field(default_factory=list)
    proposed_items: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_requirement_lineage(self):
        requirements_by_id = {item.requirement_id: item for item in self.requirements}
        if len(requirements_by_id) != len(self.requirements):
            raise ValueError("Canonical requirement IDs must be unique.")

        dispositions = {
            item.original_requirement_id: item for item in self.requirement_dispositions
        }
        if len(dispositions) != len(self.requirement_dispositions):
            raise ValueError("Each original requirement must have one disposition.")

        for item in self.requirement_dispositions:
            if any(
                requirement_id not in requirements_by_id
                for requirement_id in item.resulting_requirement_ids
            ):
                raise ValueError("A disposition references an unknown canonical ID.")
            for requirement_id in item.resulting_requirement_ids:
                if (
                    item.original_requirement_id
                    not in requirements_by_id[requirement_id].original_requirement_ids
                ):
                    raise ValueError(
                        "Canonical requirement records must preserve each source ID."
                    )

        for item in self.requirements:
            for original_id in item.original_requirement_ids:
                disposition = dispositions.get(original_id)
                if disposition is None:
                    raise ValueError("Every source ID must have a disposition record.")
                if item.requirement_id not in disposition.resulting_requirement_ids:
                    raise ValueError(
                        "Source disposition must reference its canonical requirement."
                    )
        return self


class SemanticVerificationFinding(BaseModel):
    finding_type: SemanticFindingType
    source_requirement_id: str | None = None
    refined_requirement_ids: list[str] = Field(default_factory=list)
    evidence: str = Field(min_length=1)
    required_correction: str = Field(min_length=1)


class ValidationResult(BaseModel):
    passed: bool
    score: float = Field(ge=0, le=100)
    issue_types: list[IssueType] = Field(default_factory=list)
    issue_ids: list[str] = Field(default_factory=list)
    unsupported_assumptions: list[str] = Field(default_factory=list)
    unresolved_tbcs: list[str] = Field(default_factory=list)
    semantic_findings: list[SemanticVerificationFinding] = Field(
        default_factory=list
    )


class ValidationAssessment(BaseModel):
    issue_types: list[IssueType]
    issue_ids: list[str]
    unsupported_assumptions: list[str]
    unresolved_tbcs: list[str]
    semantic_findings: list[SemanticVerificationFinding] = Field(
        default_factory=list
    )
