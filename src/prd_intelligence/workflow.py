from __future__ import annotations

import re
from collections.abc import Callable
from difflib import SequenceMatcher
from importlib.resources import files
from typing import TYPE_CHECKING, TypedDict

from langgraph.graph import END, START, StateGraph

from .llm import invoke_structured
from .models import (
    AnalystReport,
    ClarificationQuestion,
    EngineeringOutput,
    IssueType,
    SemanticFindingType,
    SemanticVerificationFinding,
    SourceStatement,
    StatementClassification,
    ValidationAssessment,
    ValidationResult,
)
from .rubric import PASS_THRESHOLD, calculate_score

if TYPE_CHECKING:
    from .storage import RunStore

MAX_VALIDATION_ROUNDS = 3
MAX_ANALYST_QUOTE_ATTEMPTS = 3

_SECTION_HEADINGS = {
    "purpose and overview": (1, "Purpose and Overview"),
    "scope": (2, "Scope"),
    "stakeholders roles and permissions": (3, "Stakeholders, Roles, and Permissions"),
    "roles and permissions matrix": (3, "Stakeholders, Roles, and Permissions"),
    "roles and permissions": (3, "Stakeholders, Roles, and Permissions"),
    "functional requirements": (4, "Functional Requirements"),
    "business rules": (5, "Business Rules"),
    "use cases": (6, "Use Cases"),
    "data requirements": (7, "Data Requirements"),
    "interfaces": (8, "Interfaces and Compatibility"),
    "interfaces and compatibility": (8, "Interfaces and Compatibility"),
    "non functional requirements": (9, "Non-Functional Requirements"),
    "security and privacy": (9, "Non-Functional Requirements"),
    "error handling and exception flows": (10, "Error Handling and Exception Flows"),
    "acceptance criteria": (11, "Acceptance Criteria"),
    "assumptions dependencies and stakeholder decisions": (
        12,
        "Assumptions, Dependencies, and Stakeholder Decisions",
    ),
    "assumptions and dependencies": (12, "Assumptions and Dependencies"),
    "stakeholder decisions": (12, "Stakeholder Decisions"),
    "glossary": (13, "Glossary"),
    "traceability and change control": (14, "Traceability and Change Control"),
    "traceability change control": (14, "Traceability and Change Control"),
}

_NUMERIC_CLAIM_PATTERN = re.compile(
    r"(?<![\w-])(?P<value>\d[\d,]*(?:\.\d+)?)"
    r"(?P<qualifier>\s*(?:%|/\s*\d[\d,]*(?:\.\d+)?|"
    r"-?\s*(?:milliseconds?|ms|seconds?|secs?|sec|s|minutes?|mins?|min|"
    r"hours?|hrs?|hr|h|days?|weeks?|months?|years?|km|kilometers?|"
    r"meters?|miles?|users?|students?|concurrent(?:\s+users?)?|"
    r"ghz|mhz|gb|mb|tb|kb|g)\b))?"
    r"(?![\w-])",
    re.IGNORECASE,
)


class PipelineState(TypedDict, total=False):
    original_prd: str
    chunks: list[str]
    analyst_report: AnalystReport
    lineage_findings: list[SemanticVerificationFinding]
    engineer_output: EngineeringOutput
    validator_result: ValidationResult
    round: int
    human_escalation: list[str]
    clarification_answers: list[dict[str, str | bool | None]]
    continue_on_clarifications: bool
    run_id: str
    resume_at: str
    source_filename: str
    source_extraction: dict[str, object]


def chunk_prd(prd: str, max_chars: int = 8_000) -> list[str]:
    if max_chars <= 0:
        raise ValueError("max_chars must be greater than zero.")
    if len(prd) <= max_chars:
        return [prd]

    chunks: list[str] = []
    start = 0
    while start < len(prd):
        end = min(start + max_chars, len(prd))
        if end < len(prd):
            boundary = prd.rfind("\n", start, end)
            if boundary >= start:
                end = boundary + 1
        chunks.append(prd[start:end])
        start = end
    return chunks


class HumanClarificationRequired(RuntimeError):
    def __init__(self, questions: list[ClarificationQuestion]):
        super().__init__("Human clarification is required")
        self.questions = questions


def _prompt(name: str) -> str:
    return (
        files("prd_intelligence").joinpath("prompts", name).read_text(encoding="utf-8")
    )


def _normalize_section_headings(markdown: str) -> str:
    normalized_lines = []
    for line in markdown.splitlines():
        stripped = line.strip()
        heading = re.match(r"^#{1,3}\s+(.+)$", stripped)
        title = heading.group(1) if heading else stripped
        if not heading:
            numbered = re.match(r"^\d+(?:\.\d+)*(?:[.)])?\s+(.+)$", stripped)
            if not numbered:
                normalized_lines.append(line)
                continue
            title = numbered.group(1)
        title = re.sub(r"^\d+(?:\.\d+)*(?:[.)])?\s+", "", title)
        normalized_title = title.lower().replace("&", " and ").replace("/", " and ")
        key = re.sub(r"[^a-z0-9]+", " ", normalized_title).strip()
        section = _SECTION_HEADINGS.get(key)
        if section:
            number, canonical_title = section
            normalized_lines.append(f"## {number}. {canonical_title}")
        else:
            normalized_lines.append(line)
    return "\n".join(normalized_lines)


def _single_line(value: str) -> str:
    return " ".join(value.split())


def _append_requirement_register(output: EngineeringOutput) -> EngineeringOutput:
    prd = _normalize_section_headings(output.final_prd).rstrip()
    register_heading = "## Detailed Requirements Traceability Register"
    existing_register = prd.find(register_heading)
    if existing_register >= 0:
        prd = prd[:existing_register].rstrip()
    if output.requirements:
        register = [register_heading, ""]
        for requirement in output.requirements:
            criteria = (
                "; ".join(
                    _single_line(item) for item in requirement.acceptance_criteria
                )
                or "[TBC - stakeholder]"
            )
            tags = ", ".join(_single_line(tag) for tag in requirement.tags) or "None"
            original_ids = (
                ", ".join(
                    _single_line(item) for item in requirement.original_requirement_ids
                )
                or "New requirement; no original requirement ID"
            )
            register.extend(
                [
                    f"### {_single_line(requirement.requirement_id)}",
                    "",
                    f"- **Classification:** {_single_line(requirement.classification)}",
                    f"- **Requirement:** {_single_line(requirement.requirement)}",
                    f"- **Priority:** {_single_line(requirement.priority)}",
                    f"- **Priority source:** {_single_line(requirement.priority_source)}",
                    f"- **Original requirement IDs:** {original_ids}",
                    f"- **Source location:** {_single_line(requirement.source_location)}",
                    f"- **Exact original statement:** {_single_line(requirement.source_text)}",
                    f"- **Refined statement:** {_single_line(requirement.requirement)}",
                    f"- **Changes and reason:** {_single_line(requirement.changes_made)}",
                    f"- **Meaning preserved:** {'Yes' if requirement.meaning_preserved else 'No'}",
                    (
                        "- **Stakeholder confirmation required:** "
                        f"{'Yes' if requirement.stakeholder_confirmation_required else 'No'}"
                    ),
                    f"- **Acceptance criteria:** {criteria}",
                    f"- **Verification method:** {_single_line(requirement.verification_method)}",
                    f"- **Tags:** {tags}",
                    "",
                ]
            )
        if output.requirement_dispositions:
            register.extend(["### Consolidation and Change Log", ""])
            for disposition in output.requirement_dispositions:
                resulting_ids = (
                    ", ".join(disposition.resulting_requirement_ids)
                    or "None (rejected)"
                )
                register.extend(
                    [
                        f"#### {_single_line(disposition.original_requirement_id)}",
                        "",
                        f"- **Disposition:** {_single_line(disposition.disposition)}",
                        f"- **Canonical requirement IDs:** {resulting_ids}",
                        f"- **Rationale:** {_single_line(disposition.rationale)}",
                        "",
                    ]
                )
        prd = f"{prd}\n\n" + "\n".join(register).rstrip()
    return output.model_copy(update={"final_prd": prd})


_REQUIREMENT_CLASSIFICATIONS = {
    StatementClassification.FUNCTIONAL_REQUIREMENT,
    StatementClassification.NON_FUNCTIONAL_REQUIREMENT,
    StatementClassification.BUSINESS_RULE,
    StatementClassification.CONSTRAINT,
}


def _normalized_text_with_spans(text: str) -> tuple[str, list[tuple[int, int]]]:
    characters: list[str] = []
    spans: list[tuple[int, int]] = []
    index = 0
    while index < len(text):
        if text[index].isspace():
            start = index
            while index < len(text) and text[index].isspace():
                index += 1
            if characters and index < len(text):
                characters.append(" ")
                spans.append((start, index))
            continue
        characters.append(text[index])
        spans.append((index, index + 1))
        index += 1
    return "".join(characters), spans


def _remove_review_annotation_lines(text: str) -> tuple[str, list[int]]:
    characters: list[str] = []
    source_indexes: list[int] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        ambiguity = re.search(r"\bAmb\b", line, re.IGNORECASE)
        confirmation = re.search(r"\bConf\b", line, re.IGNORECASE)
        if ambiguity and confirmation and ambiguity.start() < confirmation.start():
            marker_positions = [
                position
                for position in (
                    line.rfind(marker, 0, ambiguity.start())
                    for marker in ("[", "{", "|")
                )
                if position >= 0 and ambiguity.start() - position <= 12
            ]
            start = min(marker_positions) if marker_positions else ambiguity.start()
            while start > 0 and line[start - 1].isspace():
                start -= 1
            end = confirmation.end()
            while end < len(line) and line[end] in " \t|]}":
                end += 1
            cleaned_line = line[:start] + " " + line[end:]
            cleaned_indexes = (
                list(range(offset, offset + start))
                + [offset + start]
                + list(range(offset + end, offset + len(line)))
            )
            characters.extend(cleaned_line)
            source_indexes.extend(cleaned_indexes)
        else:
            characters.extend(line)
            source_indexes.extend(range(offset, offset + len(line)))
        offset += len(line)
    return "".join(characters), source_indexes


def _matching_source_span(
    source: str,
    excerpt_offset: int,
    normalized_excerpt: str,
    spans: list[tuple[int, int]],
    normalized_quote: str,
    used_spans: set[tuple[int, int]] | None,
    source_indexes: list[int] | None = None,
) -> tuple[str, int, int] | None:
    start = normalized_excerpt.find(normalized_quote)
    while start >= 0:
        end = start + len(normalized_quote)
        excerpt_start = spans[start][0]
        excerpt_end = spans[end - 1][1]
        if source_indexes is None:
            source_start = excerpt_offset + excerpt_start
            source_end = excerpt_offset + excerpt_end
        else:
            source_start = excerpt_offset + source_indexes[excerpt_start]
            source_end = excerpt_offset + source_indexes[excerpt_end - 1] + 1
        if used_spans is None or (source_start, source_end) not in used_spans:
            return source[source_start:source_end], source_start, source_end
        start = normalized_excerpt.find(normalized_quote, start + 1)
    return None


def _fuzzy_matching_source_span(
    source: str,
    excerpt_offset: int,
    normalized_excerpt: str,
    spans: list[tuple[int, int]],
    normalized_quote: str,
    used_spans: set[tuple[int, int]] | None,
    source_indexes: list[int] | None = None,
) -> tuple[str, int, int] | None:
    quote_tokens = normalized_quote.split()
    if len(quote_tokens) < 5 or len(normalized_quote) < 24:
        return None

    source_tokens = list(re.finditer(r"\S+", normalized_excerpt))
    tolerance = max(2, int(len(quote_tokens) * 0.15))
    candidate_scores: dict[int, tuple[float, int]] = {}
    min_window = max(1, len(quote_tokens) - tolerance)
    max_window = min(len(source_tokens), len(quote_tokens) + tolerance)
    for token_start in range(len(source_tokens)):
        for token_count in range(min_window, max_window + 1):
            token_end = token_start + token_count
            if token_end > len(source_tokens):
                break
            candidate = [
                match.group(0) for match in source_tokens[token_start:token_end]
            ]
            score = SequenceMatcher(
                None,
                quote_tokens,
                candidate,
                autojunk=False,
            ).ratio()
            previous = candidate_scores.get(token_start)
            if previous is None or score > previous[0]:
                candidate_scores[token_start] = (score, token_end)

    ranked = sorted(candidate_scores.items(), key=lambda item: item[1][0], reverse=True)
    if not ranked or ranked[0][1][0] < 0.9:
        return None
    best_start, (best_score, best_end) = ranked[0]
    distinct_matches = [
        score
        for token_start, (score, _) in ranked[1:]
        if abs(token_start - best_start) > 1
    ]
    if distinct_matches and best_score - max(distinct_matches) < 0.05:
        return None

    normalized_start = source_tokens[best_start].start()
    normalized_end = source_tokens[best_end - 1].end()
    if source_indexes is None:
        source_start = excerpt_offset + spans[normalized_start][0]
        source_end = excerpt_offset + spans[normalized_end - 1][1]
    else:
        source_start = excerpt_offset + source_indexes[spans[normalized_start][0]]
        source_end = (
            excerpt_offset + source_indexes[spans[normalized_end - 1][1] - 1] + 1
        )
    if used_spans is not None and (source_start, source_end) in used_spans:
        return None
    return source[source_start:source_end], source_start, source_end


def _find_source_quote(
    source: str,
    excerpt: str,
    excerpt_offset: int,
    quote: str,
    used_spans: set[tuple[int, int]] | None = None,
) -> tuple[str, int, int]:
    normalized_excerpt, spans = _normalized_text_with_spans(excerpt)
    normalized_quote = " ".join(quote.split())
    if not normalized_quote:
        raise ValueError("An extracted source statement cannot be empty.")

    match = _matching_source_span(
        source,
        excerpt_offset,
        normalized_excerpt,
        spans,
        normalized_quote,
        used_spans,
    )
    if match is not None:
        return match

    excerpt_without_annotations, source_indexes = _remove_review_annotation_lines(
        excerpt
    )
    normalized_excerpt, spans = _normalized_text_with_spans(excerpt_without_annotations)
    match = _matching_source_span(
        source,
        excerpt_offset,
        normalized_excerpt,
        spans,
        normalized_quote,
        used_spans,
        source_indexes,
    )
    if match is not None:
        return match

    match = _fuzzy_matching_source_span(
        source,
        excerpt_offset,
        normalized_excerpt,
        spans,
        normalized_quote,
        used_spans,
        source_indexes,
    )
    if match is not None:
        return match

    raise ValueError(
        "The Analyst quoted text that does not exactly match the supplied PRD."
    )


def _unmatched_source_quotes(
    source: str,
    excerpt: str,
    excerpt_offset: int,
    report: AnalystReport,
) -> list[dict[str, str]]:
    used_spans: set[tuple[int, int]] = set()
    unmatched: list[dict[str, str]] = []
    for statement in report.source_statements:
        try:
            _, start, end = _find_source_quote(
                source,
                excerpt,
                excerpt_offset,
                statement.original_text,
                used_spans,
            )
        except ValueError:
            unmatched.append(
                {
                    "source_id": statement.source_id,
                    "quoted_text": statement.original_text,
                }
            )
        else:
            used_spans.add((start, end))
    return unmatched


def _source_location(source: str, offset: int) -> str:
    page_markers = list(
        re.finditer(r"\[Source page (\d+)\]\s*", source[:offset], re.IGNORECASE)
    )
    if page_markers:
        marker = page_markers[-1]
        page = marker.group(1)
        page_start = marker.end()
        line = source[page_start:offset].count("\n") + 1
        page_prefix = source[page_start:offset]
        location = f"Source page {page}, line {line}"
    else:
        line = source[:offset].count("\n") + 1
        page_prefix = source[:offset]
        location = f"Line {line}"

    headings = re.findall(
        r"(?m)^\s*(?:#{1,6}\s+|\d+(?:\.\d+)*[.)]?\s+)(.+?)\s*$",
        page_prefix,
    )
    if headings:
        location += f", section {headings[-1]}"
    return location


def analyst_node(state: PipelineState) -> PipelineState:
    chunks = state.get("chunks") or chunk_prd(state["original_prd"])
    answers = state.get("clarification_answers", [])
    chunk_reports: list[AnalystReport] = []
    chunk_offsets: list[int] = []
    source_offset = 0
    start_line = 1
    for index, chunk in enumerate(chunks, start=1):
        chunk_offsets.append(source_offset)
        payload = {
            "original_prd_excerpt": chunk,
            "chunk_index": index,
            "chunk_count": len(chunks),
            "source_start_line": start_line,
            "source_start_offset": source_offset,
            "stakeholder_clarifications": answers,
        }
        for correction_attempt in range(MAX_ANALYST_QUOTE_ATTEMPTS):
            report = invoke_structured(_prompt("analyst.md"), payload, AnalystReport)
            if not report.source_statements:
                raise RuntimeError(
                    f"Agent 1 extracted no source statements from chunk {index}."
                )
            unmatched_quotes = _unmatched_source_quotes(
                state["original_prd"],
                chunk,
                source_offset,
                report,
            )
            if not unmatched_quotes:
                break
            if correction_attempt == MAX_ANALYST_QUOTE_ATTEMPTS - 1:
                statement_ids = ", ".join(
                    quote["source_id"] for quote in unmatched_quotes
                )
                raise RuntimeError(
                    "Agent 1 could not provide verbatim source text for "
                    f"statement ID(s): {statement_ids}."
                )
            payload["quote_validation_errors"] = unmatched_quotes
        chunk_reports.append(report)
        start_line += chunk.count("\n")
        source_offset += len(chunk)

    if "".join(chunks) != state["original_prd"]:
        raise RuntimeError("PRD chunking changed the source text.")

    located_statements: list[tuple[int, int, SourceStatement, str, str]] = []
    local_ids_by_chunk: list[dict[str, str]] = [{} for _ in range(len(chunk_reports))]
    for chunk_index, (chunk, report, offset) in enumerate(
        zip(chunks, chunk_reports, chunk_offsets, strict=True)
    ):
        used_spans: set[tuple[int, int]] = set()
        local_ids = set()
        for statement in report.source_statements:
            if statement.source_id in local_ids:
                raise RuntimeError(
                    f"Agent 1 reused a source ID in chunk {chunk_index + 1}."
                )
            local_ids.add(statement.source_id)
            exact_text, start, end = _find_source_quote(
                state["original_prd"],
                chunk,
                offset,
                statement.original_text,
                used_spans,
            )
            used_spans.add((start, end))
            located_statements.append(
                (
                    start,
                    chunk_index,
                    statement,
                    exact_text,
                    _source_location(state["original_prd"], start),
                )
            )

    located_statements.sort(key=lambda item: item[0])
    source_statements: list[SourceStatement] = []
    seen_requirement_ids: set[str] = set()
    generated_requirement_number = 1
    for source_number, (
        _,
        chunk_index,
        statement,
        exact_text,
        location,
    ) in enumerate(located_statements, start=1):
        source_id = f"SRC-{source_number:03d}"
        original_requirement_id = None
        if statement.classification in _REQUIREMENT_CLASSIFICATIONS:
            candidate = statement.original_requirement_id
            if (
                candidate
                and candidate in exact_text
                and candidate not in seen_requirement_ids
            ):
                original_requirement_id = candidate
            else:
                while True:
                    generated = f"ORIG-REQ-{generated_requirement_number:03d}"
                    generated_requirement_number += 1
                    if generated not in seen_requirement_ids:
                        original_requirement_id = generated
                        break
            seen_requirement_ids.add(original_requirement_id)
        local_ids_by_chunk[chunk_index][statement.source_id] = (
            original_requirement_id or source_id
        )
        source_statements.append(
            statement.model_copy(
                update={
                    "source_id": source_id,
                    "original_requirement_id": original_requirement_id,
                    "original_text": exact_text,
                    "source_location": location,
                }
            )
        )

    merged_issues = []
    merged_questions = []
    for chunk_number, report in enumerate(chunk_reports, start=1):
        id_map = local_ids_by_chunk[chunk_number - 1]
        for issue_number, issue in enumerate(report.issues, start=1):
            updates: dict[str, object] = {
                "issue_id": f"ISSUE-{chunk_number:03d}-{issue_number:03d}",
                "requirement_id": id_map.get(
                    issue.requirement_id, issue.requirement_id
                ),
            }
            if issue.original_text is not None:
                exact_text, start, _ = _find_source_quote(
                    state["original_prd"],
                    chunks[chunk_number - 1],
                    chunk_offsets[chunk_number - 1],
                    issue.original_text,
                )
                updates["original_text"] = exact_text
                updates["source_location"] = _source_location(
                    state["original_prd"], start
                )
            merged_issues.append(issue.model_copy(update=updates))

        for question_number, question in enumerate(
            report.clarification_questions, start=1
        ):
            merged_questions.append(
                question.model_copy(
                    update={
                        "question_id": f"Q-{chunk_number:03d}-{question_number:03d}",
                        "requirement_id": id_map.get(
                            question.requirement_id, question.requirement_id
                        ),
                    }
                )
            )
    merged = AnalystReport(
        issues=merged_issues,
        missing_sections=list(
            dict.fromkeys(
                section
                for report in chunk_reports
                for section in report.missing_sections
            )
        ),
        clarification_questions=merged_questions,
        source_statements=source_statements,
        vague_terms=list(
            dict.fromkeys(
                term for report in chunk_reports for term in report.vague_terms
            )
        ),
    )
    return {**state, "chunks": chunks, "analyst_report": merged}


def clarification_gate(state: PipelineState) -> PipelineState:
    questions = _unresolved_clarification_questions(state)
    if questions:
        if state.get("continue_on_clarifications", False):
            return state
        raise HumanClarificationRequired(questions)
    return state


def merge_clarification_answers(
    state: PipelineState,
    answers: list[dict[str, str | bool | None]],
) -> PipelineState:
    questions = state.get(
        "analyst_report", AnalystReport(issues=[])
    ).clarification_questions
    question_ids = {question.question_id for question in questions}
    for answer in answers:
        question_id = answer.get("question_id")
        skipped = answer.get("skipped")
        response = answer.get("answer")
        if not isinstance(question_id, str) or question_id not in question_ids:
            raise ValueError("A clarification answer references an unknown question.")
        if not isinstance(skipped, bool):
            raise TypeError(
                "A clarification answer must specify whether it was skipped."
            )
        if skipped and response is not None:
            raise ValueError("A skipped clarification cannot include an answer.")
        if not skipped and (not isinstance(response, str) or not response.strip()):
            raise ValueError("A clarification answer cannot be empty.")

    merged_answers = {
        answer["question_id"]: answer
        for answer in state.get("clarification_answers", [])
        if isinstance(answer.get("question_id"), str)
    }
    merged_answers.update(
        {
            answer["question_id"]: answer
            for answer in answers
            if isinstance(answer.get("question_id"), str)
        }
    )
    unanswered_ids = question_ids - merged_answers.keys()
    if unanswered_ids:
        raise ValueError("Answer or explicitly skip every outstanding clarification.")
    return {
        **state,
        "clarification_answers": list(merged_answers.values()),
        "continue_on_clarifications": True,
        "resume_at": "engineer",
    }


def _unresolved_clarification_questions(
    state: PipelineState,
) -> list[ClarificationQuestion]:
    questions = state.get(
        "analyst_report", AnalystReport(issues=[])
    ).clarification_questions
    answers = {
        answer.get("question_id"): answer
        for answer in state.get("clarification_answers", [])
        if isinstance(answer.get("question_id"), str)
    }
    unresolved = []
    for question in questions:
        answer = answers.get(question.question_id)
        if (
            answer is None
            or answer.get("skipped") is not False
            or not isinstance(answer.get("answer"), str)
            or not answer["answer"].strip()
        ):
            unresolved.append(question)
    return unresolved


def _numeric_claims(text: str) -> set[str]:
    return {
        " ".join(match.group(0).casefold().replace("-", " ").split())
        for match in _NUMERIC_CLAIM_PATTERN.finditer(text)
    }


def _canonicalize_engineering_source_ids(
    output: EngineeringOutput,
    source_statements: list[SourceStatement],
) -> EngineeringOutput:
    source_id_aliases = {
        statement.source_id: statement.original_requirement_id
        for statement in source_statements
        if statement.original_requirement_id
    }
    if not source_id_aliases:
        return output

    requirements = [
        requirement.model_copy(
            update={
                "original_requirement_ids": list(
                    dict.fromkeys(
                        source_id_aliases.get(source_id, source_id)
                        for source_id in requirement.original_requirement_ids
                    )
                )
            }
        )
        for requirement in output.requirements
    ]
    dispositions = [
        disposition.model_copy(
            update={
                "original_requirement_id": source_id_aliases.get(
                    disposition.original_requirement_id,
                    disposition.original_requirement_id,
                )
            }
        )
        for disposition in output.requirement_dispositions
    ]
    return output.model_copy(
        update={
            "requirements": requirements,
            "requirement_dispositions": dispositions,
        }
    )


def _hydrate_engineering_source_evidence(
    output: EngineeringOutput,
    source_statements: list[SourceStatement],
) -> EngineeringOutput:
    sources = {
        statement.original_requirement_id: statement
        for statement in source_statements
        if statement.original_requirement_id
    }
    requirements = []
    for requirement in output.requirements:
        source_ids = list(dict.fromkeys(requirement.original_requirement_ids))
        source_records = [sources[source_id] for source_id in source_ids if source_id in sources]
        if source_ids and len(source_records) == len(source_ids):
            requirement = requirement.model_copy(
                update={
                    "source_text": "\n".join(
                        source.original_text for source in source_records
                    ),
                    "source_location": "; ".join(
                        source.source_location for source in source_records
                    ),
                }
            )
        requirements.append(requirement)
    return output.model_copy(update={"requirements": requirements})


def engineer_node(state: PipelineState) -> PipelineState:
    output = invoke_structured(
        _prompt("engineer.md"),
        {
            "original_prd": state["original_prd"],
            "analyst_report": state["analyst_report"].model_dump(mode="json"),
            "source_statements": [
                statement.model_dump(mode="json")
                for statement in state["analyst_report"].source_statements
            ],
            "required_original_requirement_ids": [
                statement.original_requirement_id
                for statement in state["analyst_report"].source_statements
                if statement.original_requirement_id
            ],
            "stakeholder_clarifications": state.get("clarification_answers", []),
            "previous_final_prd": (
                state["engineer_output"].final_prd
                if "engineer_output" in state
                else None
            ),
            "previous_validation": (
                state["validator_result"].model_dump(mode="json")
                if "validator_result" in state
                else None
            ),
        },
        EngineeringOutput,
    )
    output = _canonicalize_engineering_source_ids(
        output,
        state["analyst_report"].source_statements,
    )
    output = _hydrate_engineering_source_evidence(
        output,
        state["analyst_report"].source_statements,
    )
    output = _append_requirement_register(output)
    lineage_findings = _check_requirement_lineage(
        state["analyst_report"].source_statements,
        output,
    )
    return {
        **state,
        "engineer_output": output,
        "lineage_findings": lineage_findings,
    }


def _check_requirement_lineage(
    source_statements: list[SourceStatement],
    output: EngineeringOutput,
) -> list[SemanticVerificationFinding]:
    sources = {
        statement.original_requirement_id: statement
        for statement in source_statements
        if statement.original_requirement_id
    }
    source_inventory = {
        statement.source_id: statement for statement in source_statements
    }
    findings: list[SemanticVerificationFinding] = []
    dispositions = {
        item.original_requirement_id: item for item in output.requirement_dispositions
    }
    refined_ids = {item.requirement_id for item in output.requirements}

    for source_id, source in sources.items():
        disposition = dispositions.get(source_id)
        if disposition is None:
            findings.append(
                SemanticVerificationFinding(
                    finding_type=SemanticFindingType.MISSING_SOURCE_REQUIREMENT,
                    source_requirement_id=source_id,
                    evidence=f"{source_id} was extracted but has no disposition.",
                    required_correction=(
                        "Add a traceable refined requirement or explain why this "
                        "source item is a true duplicate without dropping its meaning."
                    ),
                )
            )
            continue
        if disposition.disposition.value == "rejected":
            findings.append(
                SemanticVerificationFinding(
                    finding_type=SemanticFindingType.MISSING_SOURCE_REQUIREMENT,
                    source_requirement_id=source_id,
                    evidence=f"{source_id} was rejected and has no refined requirement.",
                    required_correction=(
                        "Preserve the stakeholder requirement as a refined requirement; "
                        "do not reject it without stakeholder evidence."
                    ),
                )
            )

    for source_id in dispositions.keys() - sources.keys():
        findings.append(
            SemanticVerificationFinding(
                finding_type=SemanticFindingType.INVALID_TRACEABILITY,
                source_requirement_id=source_id,
                evidence=f"{source_id} is not present in Agent 1's source inventory.",
                required_correction=(
                    "Remove the unsupported source reference or restore the exact "
                    "source statement to Agent 1's inventory."
                ),
            )
        )

    for requirement in output.requirements:
        if not requirement.original_requirement_ids:
            is_proposed = (
                "[PROPOSED]" in requirement.requirement
                and requirement.requirement in output.proposed_items
            )
            if not is_proposed:
                findings.append(
                    SemanticVerificationFinding(
                        finding_type=SemanticFindingType.UNSUPPORTED_REQUIREMENT,
                        refined_requirement_ids=[requirement.requirement_id],
                        evidence=(
                            f"{requirement.requirement_id} has no original source "
                            "requirement and is not explicitly identified as proposed."
                        ),
                        required_correction=(
                            "Trace this requirement to an original requirement or "
                            "remove it; do not introduce unsupported functionality."
                        ),
                    )
                )
        for source_id in requirement.original_requirement_ids:
            source = sources.get(source_id)
            if source is None:
                context_statement = source_inventory.get(source_id)
                if (
                    context_statement is not None
                    and context_statement.original_requirement_id is None
                ):
                    findings.append(
                        SemanticVerificationFinding(
                            finding_type=SemanticFindingType.UNSUPPORTED_REQUIREMENT,
                            source_requirement_id=source_id,
                            refined_requirement_ids=[requirement.requirement_id],
                            evidence=(
                                f"{requirement.requirement_id} treats source statement "
                                f"{source_id} ({context_statement.classification.value}) "
                                "as an approved requirement, but that source statement "
                                "has no original requirement ID."
                            ),
                            required_correction=(
                                "Remove it from approved requirements. Retain the "
                                "source statement only in its proper context, or "
                                "identify a genuinely source-supported requirement."
                            ),
                        )
                    )
                continue
            normalized_source = " ".join(source.original_text.split())
            normalized_record = " ".join(requirement.source_text.split())
            if normalized_source not in normalized_record:
                findings.append(
                    SemanticVerificationFinding(
                        finding_type=SemanticFindingType.INVALID_TRACEABILITY,
                        source_requirement_id=source_id,
                        refined_requirement_ids=[requirement.requirement_id],
                        evidence=(
                            f"{requirement.requirement_id} does not preserve the exact "
                            f"source statement for {source_id} in its source_text."
                        ),
                        required_correction=(
                            "Copy the exact original statement into source_text and "
                            "retain the correct source location."
                        ),
                    )
                )
            normalized_location = " ".join(source.source_location.split()).casefold()
            normalized_record_location = " ".join(
                requirement.source_location.split()
            ).casefold()
            if normalized_location not in normalized_record_location:
                findings.append(
                    SemanticVerificationFinding(
                        finding_type=SemanticFindingType.INVALID_TRACEABILITY,
                        source_requirement_id=source_id,
                        refined_requirement_ids=[requirement.requirement_id],
                        evidence=(
                            f"{requirement.requirement_id} does not preserve the "
                            f"source location for {source_id}."
                        ),
                        required_correction=(
                            "Copy the exact source location into the refined "
                            "requirement record."
                        ),
                    )
                )
        is_proposed = (
            "[PROPOSED]" in requirement.requirement
            and requirement.requirement in output.proposed_items
        )
        if requirement.original_requirement_ids and not is_proposed:
            supported_numeric_claims = {
                claim
                for source_id in requirement.original_requirement_ids
                if source_id in sources
                for claim in _numeric_claims(sources[source_id].original_text)
            }
            refined_numeric_claims = {
                claim
                for text in [
                    requirement.requirement,
                    *requirement.acceptance_criteria,
                    requirement.verification_method,
                ]
                for claim in _numeric_claims(text)
            }
            for claim in sorted(refined_numeric_claims - supported_numeric_claims):
                source_ids = ", ".join(requirement.original_requirement_ids)
                findings.append(
                    SemanticVerificationFinding(
                        finding_type=SemanticFindingType.UNSUPPORTED_REQUIREMENT,
                        source_requirement_id=requirement.original_requirement_ids[0],
                        refined_requirement_ids=[requirement.requirement_id],
                        evidence=(
                            f"{requirement.requirement_id} introduces numeric value "
                            f"'{claim}' that does not appear in its source "
                            f"requirement(s) {source_ids}."
                        ),
                        required_correction=(
                            "Remove the unsupported numeric value. If the threshold "
                            "is needed, mark the value [TBC - stakeholder] without "
                            "including a guessed number."
                        ),
                    )
                )
        if not requirement.meaning_preserved:
            findings.append(
                SemanticVerificationFinding(
                    finding_type=SemanticFindingType.MEANING_CHANGED,
                    source_requirement_id=(
                        requirement.original_requirement_ids[0]
                        if requirement.original_requirement_ids
                        else None
                    ),
                    refined_requirement_ids=[requirement.requirement_id],
                    evidence=(
                        f"{requirement.requirement_id} is explicitly marked as not "
                        "meaning-preserving."
                    ),
                    required_correction=(
                        "Restore the original intent or keep the unresolved change "
                        "explicitly marked for stakeholder confirmation."
                    ),
                )
            )

    for source_id, disposition in dispositions.items():
        if any(
            refined_id not in refined_ids
            for refined_id in disposition.resulting_requirement_ids
        ):
            findings.append(
                SemanticVerificationFinding(
                    finding_type=SemanticFindingType.INVALID_TRACEABILITY,
                    source_requirement_id=source_id,
                    evidence=(
                        f"The disposition for {source_id} references a missing "
                        "refined requirement."
                    ),
                    required_correction=(
                        "Correct the disposition so every resulting ID exists."
                    ),
                )
            )
    return findings


def _validate_agent3_references(
    findings: list[SemanticVerificationFinding],
    valid_source_ids: set[str],
    valid_requirement_ids: set[str],
) -> list[SemanticVerificationFinding]:
    validated: list[SemanticVerificationFinding] = []
    invalid_references: list[str] = []
    for finding in findings:
        invalid_source = (
            finding.source_requirement_id is not None
            and finding.source_requirement_id not in valid_source_ids
        )
        invalid_refined = [
            requirement_id
            for requirement_id in finding.refined_requirement_ids
            if requirement_id not in valid_requirement_ids
        ]
        if invalid_source or invalid_refined:
            if invalid_source:
                invalid_references.append(
                    f"unknown source ID {finding.source_requirement_id}"
                )
            if invalid_refined:
                invalid_references.append(
                    "unknown refined requirement ID(s) " + ", ".join(invalid_refined)
                )
            continue
        validated.append(finding)

    if invalid_references:
        validated.append(
            SemanticVerificationFinding(
                finding_type=SemanticFindingType.INVALID_TRACEABILITY,
                evidence="Agent 3 referenced " + "; ".join(invalid_references) + ".",
                required_correction=(
                    "Use only source and refined requirement IDs present in the "
                    "provided inventories."
                ),
            )
        )
    return validated


def validator_node(state: PipelineState) -> PipelineState:
    engineer_output = state["engineer_output"]
    source_statements = state["analyst_report"].source_statements
    assessment = invoke_structured(
        _prompt("validator.md"),
        {
            "original_prd": state["original_prd"],
            "analyst_report": state["analyst_report"].model_dump(mode="json"),
            "source_statements": [
                statement.model_dump(mode="json") for statement in source_statements
            ],
            "refined_requirements": [
                requirement.model_dump(mode="json")
                for requirement in engineer_output.requirements
            ],
            "requirement_dispositions": [
                item.model_dump(mode="json")
                for item in engineer_output.requirement_dispositions
            ],
            "deterministic_lineage_findings": [
                finding.model_dump(mode="json")
                for finding in state.get("lineage_findings", [])
            ],
            "final_prd": engineer_output.final_prd,
            "stakeholder_clarifications": state.get("clarification_answers", []),
        },
        ValidationAssessment,
    )
    source_ids = {
        identifier
        for statement in source_statements
        for identifier in (statement.source_id, statement.original_requirement_id)
        if identifier
    }
    refined_ids = {
        requirement.requirement_id for requirement in engineer_output.requirements
    }
    agent3_findings = _validate_agent3_references(
        assessment.semantic_findings,
        source_ids,
        refined_ids,
    )
    issue_ids_from_agent3 = {issue.issue_id for issue in state["analyst_report"].issues}
    valid_report_ids = source_ids | refined_ids | issue_ids_from_agent3
    invalid_report_ids = [
        issue_id
        for issue_id in assessment.issue_ids
        if issue_id not in valid_report_ids
    ]
    semantic_findings = [
        *state.get("lineage_findings", []),
        *agent3_findings,
    ]
    if invalid_report_ids:
        semantic_findings.append(
            SemanticVerificationFinding(
                finding_type=SemanticFindingType.INVALID_TRACEABILITY,
                evidence=(
                    "Agent 3 reported unknown issue ID(s): "
                    + ", ".join(invalid_report_ids)
                    + "."
                ),
                required_correction=(
                    "Use only IDs present in the source inventory, refined "
                    "requirements, and Analyst issues."
                ),
            )
        )
    issue_types = list(assessment.issue_types)
    issue_types_by_finding = {
        SemanticFindingType.MISSING_SOURCE_REQUIREMENT: [
            IssueType.COMPLETENESS,
            IssueType.TRACEABILITY,
        ],
        SemanticFindingType.MEANING_CHANGED: [IssueType.AUTHORITY],
        SemanticFindingType.CONDITION_OR_RESTRICTION_LOST: [
            IssueType.AUTHORITY,
            IssueType.EXCEPTIONS,
        ],
        SemanticFindingType.UNSUPPORTED_REQUIREMENT: [IssueType.AUTHORITY],
        SemanticFindingType.INVALID_TRACEABILITY: [IssueType.TRACEABILITY],
        SemanticFindingType.AMBIGUITY_NOT_PRESERVED: [IssueType.AMBIGUITY],
        SemanticFindingType.OTHER: [IssueType.AUTHORITY],
    }
    for finding in semantic_findings:
        issue_types.extend(issue_types_by_finding[finding.finding_type])
    issue_types = list(dict.fromkeys(issue_types))
    score = calculate_score([issue_type.value for issue_type in issue_types])
    issue_ids = [
        issue_id for issue_id in assessment.issue_ids if issue_id in valid_report_ids
    ]
    for finding in semantic_findings:
        if finding.source_requirement_id:
            issue_ids.append(finding.source_requirement_id)
        issue_ids.extend(finding.refined_requirement_ids)
    result = ValidationResult(
        passed=score >= PASS_THRESHOLD and not semantic_findings,
        score=score,
        issue_types=issue_types,
        issue_ids=list(dict.fromkeys(issue_ids)),
        unsupported_assumptions=assessment.unsupported_assumptions,
        unresolved_tbcs=assessment.unresolved_tbcs,
        semantic_findings=semantic_findings,
    )
    return {
        **state,
        "round": state.get("round", 0) + 1,
        "validator_result": result,
    }


def route_after_validation(state: PipelineState) -> str:
    result = state["validator_result"]
    if result.semantic_findings:
        if state.get("round", 0) >= MAX_VALIDATION_ROUNDS:
            return "human"
        return "engineer"
    questions = _unresolved_clarification_questions(state)
    if state.get("continue_on_clarifications", False) and questions:
        return "human"
    unresolved = result.unresolved_tbcs or result.unsupported_assumptions
    if unresolved:
        return "human"
    if result.passed and result.score >= PASS_THRESHOLD:
        return "end"
    if state.get("round", 0) >= MAX_VALIDATION_ROUNDS:
        return "human"
    return "engineer"


def human_escalation_node(state: PipelineState) -> PipelineState:
    result = state["validator_result"]
    items = result.unresolved_tbcs + result.unsupported_assumptions
    items.extend(
        (f"{finding.source_requirement_id}: " if finding.source_requirement_id else "")
        + finding.evidence
        + f" Required correction: {finding.required_correction}"
        for finding in result.semantic_findings
    )
    if state.get("continue_on_clarifications", False):
        items.extend(
            f"{question.requirement_id}: {question.ambiguity_or_missing_information}"
            for question in _unresolved_clarification_questions(state)
        )
    if not items:
        items = [
            (
                f"Validation did not pass after {state.get('round', 0)} rounds "
                f"(score: {result.score:g}/100)."
            )
        ]
    return {**state, "human_escalation": list(dict.fromkeys(items))}


def _checkpointed_node(
    name: str,
    node: Callable[[PipelineState], PipelineState],
    run_store: RunStore | None,
) -> Callable[[PipelineState], PipelineState]:
    next_stage_by_node = {
        "chunk": "analyst",
        "analyst": "clarification",
        "clarification": "engineer",
        "engineer": "validator",
        "human": "done",
    }

    def invoke(state: PipelineState) -> PipelineState:
        try:
            updates = node(state)
        except HumanClarificationRequired:
            run_id = state.get("run_id")
            if run_store is not None and run_id is not None:
                run_store.save_checkpoint(
                    run_id,
                    state,
                    next_stage="engineer",
                    status="awaiting_clarification",
                )
            raise

        if run_store is not None:
            run_id = state.get("run_id")
            if run_id is not None:
                merged_state = {**state, **updates}
                if name == "validator":
                    next_stage = route_after_validation(merged_state)
                    if next_stage == "end":
                        next_stage = "done"
                    status = "running"
                else:
                    next_stage = next_stage_by_node[name]
                    status = "running"
                run_store.save_checkpoint(
                    run_id, merged_state, next_stage=next_stage, status=status
                )
        return updates

    return invoke


def build_pipeline(run_store: RunStore | None = None):
    graph = StateGraph(PipelineState)
    graph.add_node(
        "chunk",
        _checkpointed_node(
            "chunk",
            lambda state: {**state, "chunks": chunk_prd(state["original_prd"])},
            run_store,
        ),
    )
    graph.add_node("analyst", _checkpointed_node("analyst", analyst_node, run_store))
    graph.add_node(
        "clarification",
        _checkpointed_node("clarification", clarification_gate, run_store),
    )
    graph.add_node("engineer", _checkpointed_node("engineer", engineer_node, run_store))
    graph.add_node(
        "validator", _checkpointed_node("validator", validator_node, run_store)
    )
    graph.add_node(
        "human",
        _checkpointed_node("human", human_escalation_node, run_store),
    )

    def resume_entry(state: PipelineState) -> str:
        stage = state.get("resume_at", "chunk")
        allowed_stages = {
            "chunk",
            "analyst",
            "clarification",
            "engineer",
            "validator",
            "human",
        }
        if stage not in allowed_stages:
            raise ValueError(f"Unknown workflow resume stage: {stage}")
        return stage

    graph.add_conditional_edges(
        START,
        resume_entry,
        {
            "chunk": "chunk",
            "analyst": "analyst",
            "clarification": "clarification",
            "engineer": "engineer",
            "validator": "validator",
            "human": "human",
        },
    )
    graph.add_edge("chunk", "analyst")
    graph.add_edge("analyst", "clarification")
    graph.add_edge("clarification", "engineer")
    graph.add_edge("engineer", "validator")
    graph.add_conditional_edges(
        "validator",
        route_after_validation,
        {"engineer": "engineer", "human": "human", "end": END},
    )
    graph.add_edge("human", END)
    return graph.compile()
