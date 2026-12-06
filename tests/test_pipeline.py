import json
from io import BytesIO

import pytest
from pypdf import PdfReader

from prd_intelligence import cli, configure_gemini, llm
from prd_intelligence.models import (
    AnalystReport,
    ClarificationQuestion,
    EngineeringOutput,
    Issue,
    IssueType,
    RequirementDispositionRecord,
    RequirementRecord,
    SemanticFindingType,
    SemanticVerificationFinding,
    SourceStatement,
    StatementClassification,
    ValidationAssessment,
    ValidationResult,
)
from prd_intelligence.pdf_io import PdfExtraction, generate_prd_pdf
from prd_intelligence.storage import RunStore
from prd_intelligence.workflow import (
    MAX_VALIDATION_ROUNDS,
    HumanClarificationRequired,
    _canonicalize_engineering_source_ids,
    _check_requirement_lineage,
    _hydrate_engineering_source_evidence,
    _validate_agent3_references,
    analyst_node,
    build_pipeline,
    chunk_prd,
    merge_clarification_answers,
    validator_node,
)


def source_statement(
    text: str,
    *,
    source_id: str = "S-001",
    classification: StatementClassification = StatementClassification.FUNCTIONAL_REQUIREMENT,
    original_requirement_id: str | None = None,
) -> SourceStatement:
    return SourceStatement(
        source_id=source_id,
        original_requirement_id=original_requirement_id,
        classification=classification,
        original_text=text,
        source_location="line 1",
        classification_reason="The source states behavior or relevant product context.",
    )


def test_chunking_preserves_all_characters_and_rejects_invalid_size():
    prd = "first \n" + "x" * 20 + "\nlast"
    chunks = chunk_prd(prd, max_chars=8)
    assert "".join(chunks) == prd
    assert max(map(len, chunks)) <= 8
    with pytest.raises(ValueError, match="greater than zero"):
        chunk_prd(prd, max_chars=0)


def test_model_call_parses_and_validates_structured_response(monkeypatch):
    monkeypatch.setenv("PRD_INTELLIGENCE_API_KEY", "test-key")
    monkeypatch.setenv("PRD_INTELLIGENCE_MODEL", "test-model")
    payload = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "issues": [],
                            "source_statements": [],
                            "missing_sections": [],
                            "clarification_questions": [],
                            "vague_terms": [],
                        }
                    )
                }
            }
        ]
    }

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps(payload).encode("utf-8")

    def fake_urlopen(request, timeout):
        assert request.full_url.endswith("/chat/completions")
        assert request.get_header("Authorization") == "Bearer test-key"
        assert timeout == 120
        return FakeResponse()

    monkeypatch.setattr(llm, "urlopen", fake_urlopen)
    result = llm.invoke_structured("Analyze.", {"prd": "text"}, AnalystReport)
    assert result == AnalystReport(
        issues=[],
        source_statements=[],
        missing_sections=[],
        clarification_questions=[],
        vague_terms=[],
    )


def test_model_call_repairs_schema_invalid_priority_without_inventing_source(
    monkeypatch,
):
    monkeypatch.setenv("PRD_INTELLIGENCE_API_KEY", "test-key")
    monkeypatch.setenv("PRD_INTELLIGENCE_MODEL", "test-model")
    requirement = {
        "requirement_id": "REQ-1",
        "classification": "functional_requirement",
        "requirement": "The system shall show the bus location.",
        "priority": "Must",
        "original_requirement_ids": ["SRC-1"],
        "source_location": "Source page 1",
        "source_text": "The system shall show the bus location.",
        "acceptance_criteria": ["The bus location is displayed."],
        "verification_method": "Functional test",
        "changes_made": "Standardized the wording.",
        "meaning_preserved": True,
        "stakeholder_confirmation_required": False,
        "tags": [],
    }
    invalid_output = {
        "final_prd": "# Draft",
        "requirements": [requirement],
        "requirement_dispositions": [
            {
                "original_requirement_id": "SRC-1",
                "disposition": "retained",
                "resulting_requirement_ids": ["REQ-1"],
                "rationale": "The source requirement is retained.",
            }
        ],
    }
    corrected_requirement = {**requirement, "priority": "TBC - stakeholder"}
    corrected_output = {
        **invalid_output,
        "requirements": [corrected_requirement],
    }
    outputs = [invalid_output, corrected_output]
    request_messages = []

    class FakeResponse:
        def __init__(self, value):
            self.value = value

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps(
                {"choices": [{"message": {"content": json.dumps(self.value)}}]}
            ).encode("utf-8")

    def fake_urlopen(request, timeout):
        body = json.loads(request.data)
        request_messages.append(body["messages"])
        return FakeResponse(outputs.pop(0))

    monkeypatch.setattr(llm, "urlopen", fake_urlopen)

    result = llm.invoke_structured(
        "Engineer.", {"source": "Source text"}, EngineeringOutput
    )

    assert result.requirements[0].priority == "TBC - stakeholder"
    assert len(request_messages) == 2
    assert "requirements.0" in request_messages[1][-1]["content"]
    assert "Do not invent missing facts" in request_messages[1][-1]["content"]


def test_model_call_retries_temporary_provider_overload(monkeypatch):
    from io import BytesIO
    from urllib.error import HTTPError

    monkeypatch.setenv("PRD_INTELLIGENCE_API_KEY", "test-key")
    monkeypatch.setenv("PRD_INTELLIGENCE_MODEL", "test-model")
    response_payload = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "issues": [],
                            "source_statements": [],
                            "missing_sections": [],
                            "clarification_questions": [],
                            "vague_terms": [],
                        }
                    )
                }
            }
        ]
    }

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps(response_payload).encode("utf-8")

    calls = 0
    delays = []

    def fake_urlopen(request, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise HTTPError(request.full_url, 503, "Overloaded", {}, BytesIO(b"busy"))
        return FakeResponse()

    monkeypatch.setattr(llm, "urlopen", fake_urlopen)
    monkeypatch.setattr(llm.time, "sleep", delays.append)

    result = llm.invoke_structured("Analyze.", {"prd": "text"}, AnalystReport)

    assert result == AnalystReport(
        issues=[],
        source_statements=[],
        missing_sections=[],
        clarification_questions=[],
        vague_terms=[],
    )
    assert calls == 2
    assert delays == [1]


def test_model_call_reports_persistent_provider_overload_after_retries(monkeypatch):
    from io import BytesIO
    from urllib.error import HTTPError

    monkeypatch.setenv("PRD_INTELLIGENCE_API_KEY", "test-key")
    monkeypatch.setenv("PRD_INTELLIGENCE_MODEL", "test-model")
    calls = 0
    delays = []

    def fake_urlopen(request, timeout):
        assert timeout == 120
        nonlocal calls
        calls += 1
        raise HTTPError(request.full_url, 503, "Overloaded", {}, BytesIO(b"busy"))

    monkeypatch.setattr(llm, "urlopen", fake_urlopen)
    monkeypatch.setattr(llm.time, "sleep", delays.append)

    with pytest.raises(
        RuntimeError,
        match="HTTP 503 after 3 attempts.*temporarily overloaded",
    ):
        llm.invoke_structured("Analyze.", {"prd": "text"}, AnalystReport)

    assert calls == 3
    assert delays == [1, 2]


def test_model_call_requires_api_key(monkeypatch, tmp_path):
    monkeypatch.delenv("PRD_INTELLIGENCE_API_KEY", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    with pytest.raises(RuntimeError, match="PRD_INTELLIGENCE_API_KEY"):
        llm.invoke_structured("Analyze.", {}, AnalystReport)


def test_cli_reports_resume_instructions_when_clarification_input_ends(
    monkeypatch, tmp_path
):
    question = ClarificationQuestion(
        question_id="Q-001-001",
        requirement_id="ORIG-REQ-001",
        question="What is the intended behavior?",
        ambiguity_or_missing_information="The source has two possible meanings.",
        why_needed="The system behavior depends on the answer.",
        suggested_answer_options=[],
        allows_custom_answer=True,
        skippable=True,
    )

    class InteractiveInput:
        def isatty(self):
            return True

    def end_input(_prompt):
        raise EOFError

    monkeypatch.setattr(cli.sys, "stdin", InteractiveInput())
    monkeypatch.setattr("builtins.input", end_input)

    with pytest.raises(RuntimeError, match="prd-intelligence --resume run-id"):
        cli._collect_clarifications(
            [question],
            {},
            "run-id",
            RunStore(tmp_path / "runs.sqlite3"),
        )


def test_gemini_setup_saves_key_outside_project(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr("getpass.getpass", lambda _prompt: "local-test-key")

    configure_gemini.main()

    settings_path = tmp_path / "prd-intelligence" / "config.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings == {
        "api_key": "local-test-key",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-3.5-flash-lite",
    }


def test_pipeline_runs_all_agents_with_typed_results(monkeypatch):
    calls = []
    analyst_report = AnalystReport(
        issues=[
            Issue(
                issue_id="ISSUE-001-001",
                source_location="line 1",
                original_text="Users can submit requests.",
                defect_type="ambiguous",
                issue_type="verifiability",
                severity="medium",
                description="The request-submission outcome is not measurable.",
                business_impact="Users cannot know whether a request was accepted.",
                technical_impact="The implementation has no verifiable completion state.",
                suggestion="Define a visible, testable submission outcome.",
                stakeholder_clarification_required=False,
            )
        ],
        source_statements=[source_statement("Users can submit requests.")],
    )
    clarifications = [
        {
            "question_id": "Q-001-001",
            "answer": "Department heads",
            "skipped": False,
        }
    ]

    def fake_invoke(_prompt, payload, response_model):
        calls.append((response_model, payload))
        if response_model is AnalystReport:
            return analyst_report
        if response_model is EngineeringOutput:
            assert payload["source_statements"][0]["original_text"] == (
                "Users can submit requests."
            )
            assert payload["required_original_requirement_ids"] == ["ORIG-REQ-001"]
            assert payload["stakeholder_clarifications"] == clarifications
            return EngineeringOutput(
                final_prd="# Improved",
                requirements=[
                    RequirementRecord(
                        requirement_id="REQ-1",
                        classification=StatementClassification.FUNCTIONAL_REQUIREMENT,
                        requirement="The system shall allow users to submit requests.",
                        original_requirement_ids=["ORIG-REQ-001"],
                        source_location="Line 1",
                        source_text="Users can submit requests.",
                        acceptance_criteria=["A user can submit a request."],
                        verification_method="Functional test",
                        changes_made="Standardized the wording without changing behavior.",
                        meaning_preserved=True,
                        stakeholder_confirmation_required=False,
                    )
                ],
                requirement_dispositions=[
                    RequirementDispositionRecord(
                        original_requirement_id="ORIG-REQ-001",
                        disposition="retained",
                        resulting_requirement_ids=["REQ-1"],
                        rationale="The source requirement is retained as one canonical requirement.",
                    )
                ],
            )
        if response_model is ValidationAssessment:
            assert payload["source_statements"][0]["original_text"] == (
                "Users can submit requests."
            )
            assert payload["refined_requirements"][0]["requirement_id"] == "REQ-1"
            assert (
                payload["requirement_dispositions"][0]["original_requirement_id"]
                == "ORIG-REQ-001"
            )
            assert payload["deterministic_lineage_findings"] == []
            assert payload["final_prd"].startswith("# Improved")
            assert payload["stakeholder_clarifications"] == clarifications
            return ValidationAssessment(
                issue_types=[],
                issue_ids=[],
                unsupported_assumptions=[],
                unresolved_tbcs=[],
            )
        raise AssertionError(f"Unexpected model: {response_model}")

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    result = build_pipeline().invoke(
        {
            "original_prd": "Users can submit requests.",
            "clarification_answers": clarifications,
            "continue_on_clarifications": True,
        }
    )

    assert result["engineer_output"].final_prd.startswith("# Improved")
    assert result["validator_result"].passed
    assert result["validator_result"].score == 100
    assert result["round"] == 1
    validator_payload = next(
        payload for model, payload in calls if model is ValidationAssessment
    )
    assert set(validator_payload) == {
        "original_prd",
        "analyst_report",
        "source_statements",
        "refined_requirements",
        "requirement_dispositions",
        "deterministic_lineage_findings",
        "final_prd",
        "stakeholder_clarifications",
    }
    assert [model for model, _payload in calls] == [
        AnalystReport,
        EngineeringOutput,
        ValidationAssessment,
    ]


def test_agent3_semantic_finding_routes_requirement_for_correction(monkeypatch):
    source_text = "If payment fails, retain the order and do not charge the customer."
    engineer_calls = 0
    validator_calls = 0

    def fake_invoke(_prompt, payload, response_model):
        nonlocal engineer_calls, validator_calls
        if response_model is AnalystReport:
            return AnalystReport(
                issues=[],
                source_statements=[source_statement(source_text)],
            )
        if response_model is EngineeringOutput:
            engineer_calls += 1
            if engineer_calls == 2:
                previous = payload["previous_validation"]
                assert SemanticFindingType.CONDITION_OR_RESTRICTION_LOST in {
                    finding["finding_type"] for finding in previous["semantic_findings"]
                }
            preserves_meaning = engineer_calls == 2
            requirement_text = (
                "If payment fails, retain the order and do not charge the customer."
                if preserves_meaning
                else "If payment fails, cancel the order."
            )
            return EngineeringOutput(
                final_prd=f"# Requirements\n\n{requirement_text}",
                requirements=[
                    RequirementRecord(
                        requirement_id="REQ-1",
                        classification=StatementClassification.FUNCTIONAL_REQUIREMENT,
                        requirement=requirement_text,
                        original_requirement_ids=["ORIG-REQ-001"],
                        source_location="Line 1",
                        source_text=source_text,
                        acceptance_criteria=[requirement_text],
                        verification_method="Functional test",
                        changes_made="Refined the source wording.",
                        meaning_preserved=preserves_meaning,
                        stakeholder_confirmation_required=False,
                    )
                ],
                requirement_dispositions=[
                    RequirementDispositionRecord(
                        original_requirement_id="ORIG-REQ-001",
                        disposition="retained",
                        resulting_requirement_ids=["REQ-1"],
                        rationale="The source requirement remains represented.",
                    )
                ],
            )
        if response_model is ValidationAssessment:
            validator_calls += 1
            if validator_calls == 1:
                assert payload["deterministic_lineage_findings"]
                return ValidationAssessment(
                    issue_types=[
                        IssueType.AUTHORITY,
                        IssueType.EXCEPTIONS,
                    ],
                    issue_ids=["ORIG-REQ-001"],
                    unsupported_assumptions=[],
                    unresolved_tbcs=[],
                    semantic_findings=[
                        SemanticVerificationFinding(
                            finding_type=SemanticFindingType.CONDITION_OR_RESTRICTION_LOST,
                            source_requirement_id="ORIG-REQ-001",
                            refined_requirement_ids=["REQ-1"],
                            evidence=(
                                "The refined text cancels the order and omits the "
                                "source restriction not to charge the customer."
                            ),
                            required_correction=(
                                "Retain the order and do not charge the customer when "
                                "payment fails."
                            ),
                        )
                    ],
                )
            assert payload["deterministic_lineage_findings"] == []
            return ValidationAssessment(
                issue_types=[],
                issue_ids=[],
                unsupported_assumptions=[],
                unresolved_tbcs=[],
            )
        raise AssertionError(f"Unexpected model: {response_model}")

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    result = build_pipeline().invoke({"original_prd": source_text})

    assert engineer_calls == 2
    assert validator_calls == 2
    assert result["round"] == 2
    assert result["validator_result"].passed is True
    assert not result["validator_result"].semantic_findings
    assert (
        "If payment fails, retain the order and do not charge the customer."
        in result["engineer_output"].final_prd
    )


def test_pipeline_resumes_from_persisted_analysis_without_losing_answers(
    tmp_path, monkeypatch
):
    database_path = tmp_path / "runs.sqlite3"
    question = ClarificationQuestion(
        question_id="Q-001-001",
        requirement_id="S-001",
        question="What does 'resets an account' mean in this requirement?",
        ambiguity_or_missing_information=(
            "The phrase 'resets an account' has multiple plausible meanings."
        ),
        why_needed="The system behavior changes depending on the intended meaning.",
        suggested_answer_options=["Restore the account to active status"],
        allows_custom_answer=True,
        skippable=True,
    )
    source_text = "The system resets an account after approval."
    analyst_report = AnalystReport(
        issues=[],
        clarification_questions=[question],
        source_statements=[source_statement(source_text)],
    )
    answers = [
        {
            "question_id": "Q-001-001",
            "answer": "Restore the account to active status",
            "skipped": False,
        }
    ]
    calls = []

    def fake_invoke(_prompt, payload, response_model):
        calls.append(response_model)
        if response_model is AnalystReport:
            return analyst_report
        if response_model is EngineeringOutput:
            assert payload["stakeholder_clarifications"] == answers
            return EngineeringOutput(
                final_prd="# Account reset: restore account to active status",
                requirements=[
                    RequirementRecord(
                        requirement_id="REQ-1",
                        classification=StatementClassification.FUNCTIONAL_REQUIREMENT,
                        requirement=(
                            "After approval, the system shall restore the account "
                            "to active status."
                        ),
                        original_requirement_ids=["ORIG-REQ-001"],
                        source_location="Line 1",
                        source_text=source_text,
                        acceptance_criteria=[
                            "After approval, the account is restored to active status."
                        ],
                        verification_method="Functional test",
                        changes_made=(
                            "Applied the stakeholder clarification to resolve the "
                            "ambiguous term 'resets'."
                        ),
                        meaning_preserved=True,
                        stakeholder_confirmation_required=False,
                    )
                ],
                requirement_dispositions=[
                    RequirementDispositionRecord(
                        original_requirement_id="ORIG-REQ-001",
                        disposition="retained",
                        resulting_requirement_ids=["REQ-1"],
                        rationale="The clarified source requirement is retained.",
                    )
                ],
            )
        if response_model is ValidationAssessment:
            assert payload["source_statements"][0]["original_text"] == source_text
            assert payload["final_prd"].startswith(
                "# Account reset: restore account to active status"
            )
            assert payload["stakeholder_clarifications"] == answers
            return ValidationAssessment(
                issue_types=[],
                issue_ids=[],
                unsupported_assumptions=[],
                unresolved_tbcs=[],
            )
        raise AssertionError(f"Unexpected model: {response_model}")

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    store = RunStore(database_path)
    run_id = store.create_run(
        "source.pdf",
        {
            "original_prd": source_text,
            "source_filename": "source.pdf",
            "source_extraction": {},
        },
    )
    initial_state = store.get_run(run_id).state

    with pytest.raises(HumanClarificationRequired):
        build_pipeline(store).invoke(initial_state)

    waiting_run = RunStore(database_path).get_run(run_id)
    assert waiting_run.status == "awaiting_clarification"
    assert waiting_run.next_stage == "engineer"
    assert (
        waiting_run.state["analyst_report"].clarification_questions[0].requirement_id
        == "ORIG-REQ-001"
    )

    resumed_state = merge_clarification_answers(waiting_run.state, answers)
    store.save_checkpoint(
        run_id,
        resumed_state,
        next_stage=resumed_state["resume_at"],
        status="running",
    )
    result = build_pipeline(RunStore(database_path)).invoke(resumed_state)

    assert calls == [AnalystReport, EngineeringOutput, ValidationAssessment]
    assert result["engineer_output"].final_prd.startswith(
        "# Account reset: restore account to active status"
    )
    assert result.get("human_escalation", []) == []
    saved_run = RunStore(database_path).get_run(run_id)
    assert saved_run.status == "running"
    assert saved_run.next_stage == "done"
    assert saved_run.state["clarification_answers"] == answers
    store.save_report(run_id, {"status": "complete"})
    assert RunStore(database_path).list_resumable_runs() == []


def test_engineer_outputs_full_numbered_prd_and_requirement_register(monkeypatch):
    requirement = RequirementRecord(
        requirement_id="REQ-1",
        classification=StatementClassification.BUSINESS_RULE,
        requirement="The system shall preserve approved room allocations.",
        original_requirement_ids=["BR-1", "BR-2"],
        source_location="Line 1, Line 2",
        source_text=(
            "BR-1: Keep approved room allocations.\n"
            "BR-2: Keep approved room allocations."
        ),
        acceptance_criteria=["An approved allocation remains unchanged."],
        verification_method="Functional regression test",
        changes_made="Standardized wording and consolidated an exact duplicate.",
        meaning_preserved=True,
        stakeholder_confirmation_required=False,
    )
    source_statements = [
        SourceStatement(
            source_id="S-001",
            original_requirement_id="BR-1",
            classification=StatementClassification.BUSINESS_RULE,
            original_text="BR-1: Keep approved room allocations.",
            source_location="line 1",
            classification_reason="A source business rule.",
        ),
        SourceStatement(
            source_id="S-002",
            original_requirement_id="BR-2",
            classification=StatementClassification.BUSINESS_RULE,
            original_text="BR-2: Keep approved room allocations.",
            source_location="line 2",
            classification_reason="A duplicate source business rule.",
        ),
    ]

    def fake_invoke(_prompt, payload, response_model):
        if response_model is AnalystReport:
            return AnalystReport(issues=[], source_statements=source_statements)
        if response_model is EngineeringOutput:
            return EngineeringOutput(
                final_prd="# Campus PRD\n\n1 Purpose & Overview\n\n1 Scope",
                requirements=[requirement],
                requirement_dispositions=[
                    RequirementDispositionRecord(
                        original_requirement_id="BR-1",
                        disposition="merged",
                        resulting_requirement_ids=["REQ-1"],
                        rationale="BR-1 and BR-2 describe the same room-allocation behavior.",
                    ),
                    RequirementDispositionRecord(
                        original_requirement_id="BR-2",
                        disposition="merged",
                        resulting_requirement_ids=["REQ-1"],
                        rationale="BR-2 is consolidated into canonical requirement REQ-1.",
                    ),
                ],
            )
        if response_model is ValidationAssessment:
            final_prd = payload["final_prd"]
            assert "## 1. Purpose and Overview" in final_prd
            assert "## 2. Scope" in final_prd
            assert "## Detailed Requirements Traceability Register" in final_prd
            assert "BR-1, BR-2" in final_prd
            assert "Consolidation and Change Log" in final_prd
            assert "consolidated into canonical requirement REQ-1" in final_prd
            assert requirement.requirement in final_prd
            assert "Functional regression test" in final_prd
            return ValidationAssessment(
                issue_types=[],
                issue_ids=[],
                unsupported_assumptions=[],
                unresolved_tbcs=[],
            )
        raise AssertionError(f"Unexpected model: {response_model}")

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    result = build_pipeline().invoke(
        {
            "original_prd": (
                "BR-1: Keep approved room allocations.\n"
                "BR-2: Keep approved room allocations."
            )
        }
    )

    assert "## 1. Purpose and Overview" in result["engineer_output"].final_prd
    assert "## 2. Scope" in result["engineer_output"].final_prd
    assert "Priority:** TBC - stakeholder" in result["engineer_output"].final_prd
    assert "Acceptance criteria:" in result["engineer_output"].final_prd
    pdf_text = "\n".join(
        page.extract_text() or ""
        for page in PdfReader(
            BytesIO(generate_prd_pdf(result["engineer_output"].final_prd))
        ).pages
    )
    assert "REQ-1" in pdf_text
    assert "Functional regression test" in pdf_text


def test_analyst_issue_ids_are_unique_across_source_chunks(monkeypatch):
    def fake_invoke(_prompt, payload, response_model):
        assert response_model is AnalystReport
        return AnalystReport(
            source_statements=[
                source_statement(
                    "x",
                    classification=StatementClassification.OTHER,
                )
            ],
            issues=[
                Issue(
                    issue_id="MODEL-GENERATED",
                    source_location="line 1",
                    original_text="x",
                    defect_type="ambiguous",
                    issue_type="verifiability",
                    severity="medium",
                    description="The response-time requirement has no measurable limit.",
                    business_impact="Users cannot assess expected service quality.",
                    technical_impact="The implementation and tests have no timing target.",
                    suggestion="Specify a measurable response-time threshold.",
                    stakeholder_clarification_required=True,
                )
            ],
        )

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    result = analyst_node({"original_prd": "x" * 8_001})

    assert [issue.issue_id for issue in result["analyst_report"].issues] == [
        "ISSUE-001-001",
        "ISSUE-002-001",
    ]


@pytest.mark.parametrize(
    ("original_prd", "statements", "classification"),
    [
        (
            "Users can submit a request.",
            ["Users can submit a request."],
            StatementClassification.FUNCTIONAL_REQUIREMENT,
        ),
        (
            "The service shall process requests quickly.",
            ["The service shall process requests quickly."],
            StatementClassification.NON_FUNCTIONAL_REQUIREMENT,
        ),
        (
            (
                "The service shall allow cancellation.\n"
                "The service shall not allow cancellation."
            ),
            [
                "The service shall allow cancellation.",
                "The service shall not allow cancellation.",
            ],
            StatementClassification.FUNCTIONAL_REQUIREMENT,
        ),
        (
            (
                "The system shall preserve approved terms.\n"
                "The system shall preserve approved terms."
            ),
            [
                "The system shall preserve approved terms.",
                "The system shall preserve approved terms.",
            ],
            StatementClassification.BUSINESS_RULE,
        ),
        (
            "If payment fails, keep the order pending and do not charge the customer.",
            [
                "If payment fails, keep the order pending and do not charge the customer."
            ],
            StatementClassification.FUNCTIONAL_REQUIREMENT,
        ),
        (
            "The system shall send a notification.",
            ["The system shall send a notification."],
            StatementClassification.FUNCTIONAL_REQUIREMENT,
        ),
        (
            "The system shall reset the account.",
            ["The system shall reset the account."],
            StatementClassification.FUNCTIONAL_REQUIREMENT,
        ),
        (
            "When the user is an administrator, allow access unless the account is suspended.",
            [
                "When the user is an administrator, allow access unless the account is suspended."
            ],
            StatementClassification.FUNCTIONAL_REQUIREMENT,
        ),
    ],
)
def test_analyst_inventory_preserves_source_wording_and_duplicates(
    monkeypatch, original_prd, statements, classification
):
    def fake_invoke(_prompt, _payload, response_model):
        assert response_model is AnalystReport
        return AnalystReport(
            issues=[],
            source_statements=[
                source_statement(
                    text,
                    source_id=f"S-{index:03d}",
                    classification=classification,
                )
                for index, text in enumerate(statements, start=1)
            ],
        )

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    result = analyst_node({"original_prd": original_prd})["analyst_report"]

    assert [item.original_text for item in result.source_statements] == statements
    assert [item.source_id for item in result.source_statements] == [
        f"SRC-{index:03d}" for index in range(1, len(statements) + 1)
    ]
    assert all(
        item.original_requirement_id == f"ORIG-REQ-{index:03d}"
        for index, item in enumerate(result.source_statements, start=1)
    )


def test_source_location_uses_pdf_page_and_nearest_heading(monkeypatch):
    original_prd = (
        "[Source page 2]\n## Business Rules\nThe system shall retain records."
    )

    def fake_invoke(_prompt, _payload, response_model):
        assert response_model is AnalystReport
        return AnalystReport(
            issues=[],
            source_statements=[source_statement("The system shall retain records.")],
        )

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    report = analyst_node({"original_prd": original_prd})["analyst_report"]

    assert report.source_statements[0].source_location == (
        "Source page 2, line 2, section Business Rules"
    )


def test_analyst_retries_only_source_quotes_that_fail_exact_matching(monkeypatch):
    source_text = "Students can reserve a seat before departure."
    calls = []

    def fake_invoke(_prompt, payload, response_model):
        assert response_model is AnalystReport
        calls.append(payload)
        quote = (
            source_text
            if len(calls) == 3
            else "Students can reserve a seat after departure."
        )
        return AnalystReport(
            issues=[],
            source_statements=[
                source_statement(quote, source_id="S-001"),
            ],
        )

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)

    report = analyst_node({"original_prd": source_text})["analyst_report"]

    assert len(calls) == 3
    assert calls[1]["quote_validation_errors"] == [
        {
            "source_id": "S-001",
            "quoted_text": "Students can reserve a seat after departure.",
        }
    ]
    assert calls[2]["quote_validation_errors"] == calls[1]["quote_validation_errors"]
    assert report.source_statements[0].original_text == source_text


def test_analyst_traces_requirement_across_scanned_review_annotation(monkeypatch):
    source_text = (
        "Students can reserve a seat at any time\n"
        "[ ] Amb { ]Miss {]Inc [] Conf\n"
        "before departure."
    )
    quote = "Students can reserve a seat at any time before departure."
    calls = 0

    def fake_invoke(_prompt, _payload, response_model):
        nonlocal calls
        calls += 1
        assert response_model is AnalystReport
        return AnalystReport(
            issues=[],
            source_statements=[source_statement(quote)],
        )

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)

    report = analyst_node({"original_prd": source_text})["analyst_report"]

    assert calls == 1
    assert report.source_statements[0].original_text == source_text


def test_analyst_traces_requirement_with_inline_scanned_review_annotation(monkeypatch):
    source_text = (
        "The system shall prevent bus overcrowding by blocking bookings "
        "[ | Amb [ ] Miss[ | Inc | | Conf\n"
        "once seats are full."
    )
    quote = (
        "The system shall prevent bus overcrowding by blocking bookings "
        "once seats are full."
    )

    def fake_invoke(_prompt, _payload, response_model):
        assert response_model is AnalystReport
        return AnalystReport(
            issues=[],
            source_statements=[source_statement(quote)],
        )

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)

    report = analyst_node({"original_prd": source_text})["analyst_report"]

    assert report.source_statements[0].original_text == source_text


def test_analyst_recovers_exact_source_span_from_minor_ocr_quote_error(monkeypatch):
    source_text = "FR-T1\nSul  l       us s       l i s cont\ntime."
    model_quote = "FR-T1\nSul l us s s l i s cont time."

    def fake_invoke(_prompt, _payload, response_model):
        assert response_model is AnalystReport
        return AnalystReport(
            issues=[],
            source_statements=[source_statement(model_quote)],
        )

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)

    report = analyst_node({"original_prd": source_text})["analyst_report"]

    assert report.source_statements[0].original_text == source_text


def test_lineage_check_flags_omitted_and_untraceable_requirements():
    source = source_statement(
        "The system shall retain records.",
        original_requirement_id="ORIG-REQ-001",
    )
    output = EngineeringOutput(
        final_prd="# Draft",
        requirements=[],
        requirement_dispositions=[],
    )

    findings = _check_requirement_lineage([source], output)

    assert [finding.finding_type for finding in findings] == [
        SemanticFindingType.MISSING_SOURCE_REQUIREMENT
    ]


def test_lineage_check_flags_unsupported_numeric_values():
    source = source_statement(
        "The map must load fast and update smoothly for all students during morning rush hour.",
        original_requirement_id="ORIG-REQ-001",
        classification=StatementClassification.NON_FUNCTIONAL_REQUIREMENT,
    )
    output = EngineeringOutput(
        final_prd="# Draft",
        requirements=[
            RequirementRecord(
                requirement_id="NFR-1",
                classification=StatementClassification.NON_FUNCTIONAL_REQUIREMENT,
                requirement=(
                    "The map shall load within 2 seconds and update every 5 seconds "
                    "for up to 5,000 concurrent users during morning rush hour "
                    "[TBC - stakeholder]."
                ),
                original_requirement_ids=["ORIG-REQ-001"],
                source_location=source.source_location,
                source_text=source.original_text,
                acceptance_criteria=[
                    "Then it loads within 2 seconds and updates every 5 seconds."
                ],
                verification_method="Performance testing with 5,000 concurrent users.",
                changes_made="Added measurable thresholds.",
                meaning_preserved=True,
                stakeholder_confirmation_required=True,
            )
        ],
        requirement_dispositions=[
            RequirementDispositionRecord(
                original_requirement_id="ORIG-REQ-001",
                disposition="retained",
                resulting_requirement_ids=["NFR-1"],
                rationale="Retained.",
            )
        ],
    )

    findings = _check_requirement_lineage([source], output)
    numeric_findings = [
        finding
        for finding in findings
        if finding.finding_type == SemanticFindingType.UNSUPPORTED_REQUIREMENT
    ]

    assert len(numeric_findings) == 3
    assert all(finding.refined_requirement_ids == ["NFR-1"] for finding in numeric_findings)
    assert any("'2 seconds'" in finding.evidence for finding in numeric_findings)
    assert any("'5 seconds'" in finding.evidence for finding in numeric_findings)
    assert any(
        "'5,000 concurrent users'" in finding.evidence
        for finding in numeric_findings
    )
    assert all("[TBC - stakeholder]" in finding.required_correction for finding in numeric_findings)


def test_lineage_check_allows_numeric_values_present_in_source():
    source_text = "The app shall be available 24/7 with zero downtime."
    source = source_statement(
        source_text,
        original_requirement_id="ORIG-REQ-001",
        classification=StatementClassification.NON_FUNCTIONAL_REQUIREMENT,
    )
    output = EngineeringOutput(
        final_prd="# Draft",
        requirements=[
            RequirementRecord(
                requirement_id="NFR-1",
                classification=StatementClassification.NON_FUNCTIONAL_REQUIREMENT,
                requirement=source_text,
                original_requirement_ids=["ORIG-REQ-001"],
                source_location=source.source_location,
                source_text=source_text,
                acceptance_criteria=[source_text],
                verification_method="Availability monitoring.",
                changes_made="No semantic changes.",
                meaning_preserved=True,
                stakeholder_confirmation_required=False,
            )
        ],
        requirement_dispositions=[
            RequirementDispositionRecord(
                original_requirement_id="ORIG-REQ-001",
                disposition="retained",
                resulting_requirement_ids=["NFR-1"],
                rationale="Retained.",
            )
        ],
    )

    assert _check_requirement_lineage([source], output) == []


def test_engineering_source_id_aliases_are_canonicalized():
    source_text = "The system shall retain records."
    source = source_statement(
        source_text,
        source_id="SRC-001",
        original_requirement_id="ORIG-REQ-001",
    )
    output = EngineeringOutput(
        final_prd="# Draft",
        requirements=[
            RequirementRecord(
                requirement_id="REQ-1",
                classification=StatementClassification.FUNCTIONAL_REQUIREMENT,
                requirement=source_text,
                original_requirement_ids=["SRC-001"],
                source_location="Line 99",
                source_text="The system shall retain records!",
                acceptance_criteria=[source_text],
                verification_method="Functional test.",
                changes_made="No semantic changes.",
                meaning_preserved=True,
                stakeholder_confirmation_required=False,
            )
        ],
        requirement_dispositions=[
            RequirementDispositionRecord(
                original_requirement_id="SRC-001",
                disposition="retained",
                resulting_requirement_ids=["REQ-1"],
                rationale="Retained.",
            )
        ],
    )

    canonical = _canonicalize_engineering_source_ids(output, [source])
    hydrated = _hydrate_engineering_source_evidence(canonical, [source])

    assert hydrated.requirements[0].original_requirement_ids == ["ORIG-REQ-001"]
    assert hydrated.requirements[0].source_text == source_text
    assert hydrated.requirements[0].source_location == source.source_location
    assert (
        hydrated.requirement_dispositions[0].original_requirement_id
        == "ORIG-REQ-001"
    )
    assert _check_requirement_lineage([source], hydrated) == []


def test_lineage_check_rejects_promoting_an_assumption_to_a_requirement():
    source = source_statement(
        "Assumption: Campus buses use GPS.",
        source_id="SRC-006",
        classification=StatementClassification.ASSUMPTION,
    )
    output = EngineeringOutput(
        final_prd="# Draft",
        requirements=[
            RequirementRecord(
                requirement_id="REQ-1",
                classification=StatementClassification.FUNCTIONAL_REQUIREMENT,
                requirement="Campus buses shall use 5G GPS routers.",
                original_requirement_ids=["SRC-006"],
                source_location=source.source_location,
                source_text=source.original_text,
                acceptance_criteria=["Then 5G GPS routers are used."],
                verification_method="Review the deployed router configuration.",
                changes_made="Converted an assumption into a requirement.",
                meaning_preserved=True,
                stakeholder_confirmation_required=False,
            )
        ],
        requirement_dispositions=[
            RequirementDispositionRecord(
                original_requirement_id="SRC-006",
                disposition="retained",
                resulting_requirement_ids=["REQ-1"],
                rationale="Retained.",
            )
        ],
    )

    findings = _check_requirement_lineage([source], output)

    assert any(
        finding.finding_type == SemanticFindingType.UNSUPPORTED_REQUIREMENT
        and "source statement SRC-006 (assumption)" in finding.evidence
        for finding in findings
    )
    assert any("'5g'" in finding.evidence.casefold() for finding in findings)


def test_validator_fails_when_deterministic_lineage_finds_unsupported_numbers(
    monkeypatch,
):
    source = source_statement(
        "The system shall load quickly.",
        original_requirement_id="ORIG-REQ-001",
    )
    output = EngineeringOutput(
        final_prd="# Draft",
        requirements=[
            RequirementRecord(
                requirement_id="REQ-1",
                classification=StatementClassification.FUNCTIONAL_REQUIREMENT,
                requirement="The system shall load within 2 seconds.",
                original_requirement_ids=["ORIG-REQ-001"],
                source_location=source.source_location,
                source_text=source.original_text,
                acceptance_criteria=["Then it loads within 2 seconds."],
                verification_method="Measure response time.",
                changes_made="Added a threshold.",
                meaning_preserved=True,
                stakeholder_confirmation_required=True,
            )
        ],
        requirement_dispositions=[
            RequirementDispositionRecord(
                original_requirement_id="ORIG-REQ-001",
                disposition="retained",
                resulting_requirement_ids=["REQ-1"],
                rationale="Retained.",
            )
        ],
    )
    report = AnalystReport(issues=[], source_statements=[source])

    def fake_invoke(_prompt, _payload, response_model):
        assert response_model is ValidationAssessment
        return ValidationAssessment(
            issue_types=[],
            issue_ids=[],
            unsupported_assumptions=[],
            unresolved_tbcs=[],
            semantic_findings=[],
        )

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    findings = _check_requirement_lineage([source], output)

    result = validator_node(
        {
            "original_prd": source.original_text,
            "analyst_report": report,
            "engineer_output": output,
            "lineage_findings": findings,
        }
    )["validator_result"]

    assert result.score < 100
    assert result.passed is False
    assert result.semantic_findings
    assert result.semantic_findings[0].finding_type == SemanticFindingType.UNSUPPORTED_REQUIREMENT


def test_lineage_check_flags_inexact_source_location():
    source_text = "The system shall retain records."
    source = source_statement(
        source_text,
        original_requirement_id="ORIG-REQ-001",
    )
    output = EngineeringOutput(
        final_prd="# Draft",
        requirements=[
            RequirementRecord(
                requirement_id="REQ-1",
                classification=StatementClassification.FUNCTIONAL_REQUIREMENT,
                requirement=source_text,
                original_requirement_ids=["ORIG-REQ-001"],
                source_location="Line 99",
                source_text=source_text,
                acceptance_criteria=[source_text],
                verification_method="Functional test",
                changes_made="No semantic changes.",
                meaning_preserved=True,
                stakeholder_confirmation_required=False,
            )
        ],
        requirement_dispositions=[
            RequirementDispositionRecord(
                original_requirement_id="ORIG-REQ-001",
                disposition="retained",
                resulting_requirement_ids=["REQ-1"],
                rationale="Retained.",
            )
        ],
    )

    findings = _check_requirement_lineage([source], output)

    assert len(findings) == 1
    assert findings[0].finding_type == SemanticFindingType.INVALID_TRACEABILITY
    assert findings[0].source_requirement_id == "ORIG-REQ-001"


def test_agent3_references_are_checked_against_both_inventories():
    finding = SemanticVerificationFinding(
        finding_type=SemanticFindingType.MEANING_CHANGED,
        source_requirement_id="ORIG-UNKNOWN",
        refined_requirement_ids=["REQ-UNKNOWN"],
        evidence="An alleged mismatch.",
        required_correction="Check the IDs.",
    )

    validated = _validate_agent3_references(
        [finding],
        valid_source_ids={"ORIG-REQ-001"},
        valid_requirement_ids={"REQ-1"},
    )

    assert len(validated) == 1
    assert validated[0].finding_type == SemanticFindingType.INVALID_TRACEABILITY
    assert "ORIG-UNKNOWN" in validated[0].evidence
    assert "REQ-UNKNOWN" in validated[0].evidence


def test_pipeline_pauses_for_stakeholder_clarification(monkeypatch):
    question = ClarificationQuestion(
        question_id="Q-001-001",
        requirement_id="S-001",
        question="Does 'archive' mean hide the record or move it to long-term storage?",
        ambiguity_or_missing_information=(
            "The source uses 'archive' without making its intended behavior clear."
        ),
        why_needed="These interpretations produce different data lifecycle behavior.",
        suggested_answer_options=["Hide the record", "Move it to long-term storage"],
        allows_custom_answer=True,
        skippable=True,
    )

    def fake_invoke(_prompt, _payload, response_model):
        if response_model is AnalystReport:
            return AnalystReport(
                issues=[],
                clarification_questions=[question],
                source_statements=[
                    source_statement("The system archives completed cases.")
                ],
            )
        raise AssertionError("Later agents must not run before clarification.")

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    with pytest.raises(HumanClarificationRequired, match="clarification"):
        build_pipeline().invoke(
            {"original_prd": "The system archives completed cases."}
        )


def test_web_mode_generates_draft_and_escalates_missing_facts(monkeypatch):
    def fake_invoke(_prompt, _payload, response_model):
        if response_model is AnalystReport:
            return AnalystReport(
                issues=[],
                source_statements=[
                    source_statement(
                        "The PRD covers task management.",
                        classification=StatementClassification.BACKGROUND,
                    )
                ],
            )
        if response_model is EngineeringOutput:
            return EngineeringOutput(
                final_prd="# Draft\n\nTitle limit: [TBC - stakeholder].",
                requirements=[],
                requirement_dispositions=[],
            )
        if response_model is ValidationAssessment:
            return ValidationAssessment(
                issue_types=[],
                issue_ids=[],
                unsupported_assumptions=[],
                unresolved_tbcs=[
                    "REQ-1: The source does not define a title length limit."
                ],
            )
        raise AssertionError(f"Unexpected model: {response_model}")

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    result = build_pipeline().invoke(
        {"original_prd": "The PRD covers task management."}
    )

    assert result["engineer_output"].final_prd.startswith("# Draft")
    assert result["human_escalation"] == [
        "REQ-1: The source does not define a title length limit."
    ]


def test_skipped_clarification_remains_unresolved_and_escalated(monkeypatch):
    question = ClarificationQuestion(
        question_id="Q-001-001",
        requirement_id="S-001",
        question="What does 'resets an account' mean in this requirement?",
        ambiguity_or_missing_information=(
            "The phrase 'resets an account' has multiple plausible meanings."
        ),
        why_needed="The system behavior changes depending on the intended meaning.",
        suggested_answer_options=["Restore the account to active status"],
        allows_custom_answer=True,
        skippable=True,
    )

    def fake_invoke(_prompt, payload, response_model):
        if response_model is AnalystReport:
            return AnalystReport(
                issues=[],
                clarification_questions=[question],
                source_statements=[
                    source_statement(
                        "The system resets an account after approval.",
                        classification=StatementClassification.OTHER,
                    )
                ],
            )
        if response_model is EngineeringOutput:
            assert payload["stakeholder_clarifications"] == [
                {"question_id": "Q-001-001", "answer": None, "skipped": True}
            ]
            return EngineeringOutput(
                final_prd="# Approvers\n\nRoles: [TBC - stakeholder].",
                requirements=[],
                requirement_dispositions=[],
            )
        if response_model is ValidationAssessment:
            return ValidationAssessment(
                issue_types=[],
                issue_ids=[],
                unsupported_assumptions=[],
                unresolved_tbcs=["SRC-001: Confirm the meaning of 'resets'."],
            )
        raise AssertionError(f"Unexpected model: {response_model}")

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    with pytest.raises(HumanClarificationRequired):
        build_pipeline().invoke(
            {"original_prd": "The system resets an account after approval."}
        )

    state = {
        "original_prd": "The system resets an account after approval.",
        "analyst_report": AnalystReport(
            issues=[],
            clarification_questions=[
                question.model_copy(update={"requirement_id": "SRC-001"})
            ],
            source_statements=[
                SourceStatement(
                    source_id="SRC-001",
                    classification=StatementClassification.OTHER,
                    original_text="The system resets an account after approval.",
                    source_location="Line 1",
                    classification_reason="Ambiguous contextual statement.",
                )
            ],
        ),
    }
    resumed_state = merge_clarification_answers(
        state,
        [{"question_id": "Q-001-001", "answer": None, "skipped": True}],
    )
    result = build_pipeline().invoke(resumed_state)

    assert result["validator_result"].passed is True
    assert result["validator_result"].unresolved_tbcs == [
        "SRC-001: Confirm the meaning of 'resets'."
    ]
    assert result["human_escalation"] == [
        "SRC-001: Confirm the meaning of 'resets'.",
        "SRC-001: The phrase 'resets an account' has multiple plausible meanings.",
    ]


def test_missing_requirement_priority_is_marked_tbc():
    requirement = RequirementRecord(
        requirement_id="REQ-1",
        classification=StatementClassification.FUNCTIONAL_REQUIREMENT,
        requirement="The system shall create a task.",
        source_location="line 1",
        source_text="The system shall create a task.",
        acceptance_criteria=["A task is created."],
        verification_method="Functional test",
        changes_made="Standardized the source wording.",
        meaning_preserved=True,
        stakeholder_confirmation_required=False,
    )

    assert requirement.priority == "TBC - stakeholder"


def test_pipeline_escalates_after_max_validation_rounds(tmp_path, monkeypatch):
    calls = {"engineering": 0, "validation": 0}

    def fake_invoke(_prompt, _payload, response_model):
        if response_model is AnalystReport:
            return AnalystReport(
                issues=[],
                source_statements=[
                    source_statement(
                        "# Source",
                        classification=StatementClassification.BACKGROUND,
                    )
                ],
            )
        if response_model is EngineeringOutput:
            calls["engineering"] += 1
            return EngineeringOutput(
                final_prd=f"# Draft round {calls['engineering']}",
                requirements=[],
                requirement_dispositions=[],
            )
        if response_model is ValidationAssessment:
            assert _payload["final_prd"] == f"# Draft round {calls['validation'] + 1}"
            calls["validation"] += 1
            return ValidationAssessment(
                issue_types=[IssueType.AMBIGUITY, IssueType.COMPLETENESS],
                issue_ids=[],
                unsupported_assumptions=[],
                unresolved_tbcs=[],
            )
        raise AssertionError(f"Unexpected model: {response_model}")

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    store = RunStore(tmp_path / "runs.sqlite3")
    run_id = store.create_run(
        "source.txt",
        {"original_prd": "# Source", "source_filename": "source.txt"},
    )
    initial_state = store.get_run(run_id).state
    result = build_pipeline(store).invoke(initial_state)

    assert calls["validation"] == MAX_VALIDATION_ROUNDS
    assert calls["engineering"] == MAX_VALIDATION_ROUNDS
    assert result["round"] == MAX_VALIDATION_ROUNDS
    assert result["human_escalation"] == [
        f"Validation did not pass after {MAX_VALIDATION_ROUNDS} rounds (score: 70/100)."
    ]
    assert result["validator_result"].passed is False
    assert result["validator_result"].issue_types == [
        IssueType.AMBIGUITY,
        IssueType.COMPLETENESS,
    ]
    saved_run = store.get_run(run_id)
    assert saved_run.next_stage == "done"
    assert saved_run.state["round"] == MAX_VALIDATION_ROUNDS
    assert saved_run.state["engineer_output"].final_prd == (
        f"# Draft round {MAX_VALIDATION_ROUNDS}"
    )


def test_cli_generates_draft_without_stakeholder_answers(tmp_path, monkeypatch):
    source = tmp_path / "source.txt"
    output = tmp_path / "improved.md"
    report_path = tmp_path / "report.json"
    source.write_text("Users can submit requests.", encoding="utf-8")
    store = RunStore(tmp_path / "runs.sqlite3")

    class FakePipeline:
        def __init__(self, _run_store):
            pass

        def invoke(self, state):
            assert state["continue_on_clarifications"] is False
            assert state["clarification_answers"] == []
            return {
                "analyst_report": AnalystReport(issues=[]),
                "engineer_output": EngineeringOutput(
                    final_prd="# Improved PRD\n\nApprover roles: [TBC - stakeholder].",
                    requirements=[],
                    requirement_dispositions=[],
                ),
                "validator_result": ValidationResult(passed=True, score=100),
                "round": 1,
                "human_escalation": ["REQ-1: The approval roles are not defined."],
                "clarification_answers": [],
            }

    monkeypatch.setattr(cli, "build_pipeline", FakePipeline)
    monkeypatch.setattr(cli, "get_run_store", lambda: store)

    with pytest.raises(SystemExit) as exit_info:
        cli.main(
            [
                str(source),
                "--output",
                str(output),
                "--report",
                str(report_path),
            ]
        )

    assert exit_info.value.code == 1
    saved_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved_report["clarification_answers"] == []
    assert saved_report["human_escalation"] == [
        "REQ-1: The approval roles are not defined."
    ]
    assert "[TBC - stakeholder]" in output.read_text(encoding="utf-8")


def test_cli_resume_collects_stakeholder_clarification(tmp_path, monkeypatch):
    output = tmp_path / "resumed.md"
    report_path = tmp_path / "resumed.json"
    question = ClarificationQuestion(
        question_id="Q-001-001",
        requirement_id="ORIG-REQ-001",
        question="What does 'resets an account' mean in this requirement?",
        ambiguity_or_missing_information=(
            "The phrase 'resets an account' has multiple plausible meanings."
        ),
        why_needed="The system behavior changes depending on the intended meaning.",
        suggested_answer_options=["Restore the account to active status"],
        allows_custom_answer=True,
        skippable=True,
    )
    store = RunStore(tmp_path / "runs.sqlite3")
    run_id = store.create_run(
        "source.txt",
        {
            "original_prd": "The system resets an account after approval.",
            "source_filename": "source.txt",
            "source_extraction": None,
            "analyst_report": AnalystReport(
                issues=[],
                clarification_questions=[question],
                source_statements=[
                    SourceStatement(
                        source_id="SRC-001",
                        original_requirement_id="ORIG-REQ-001",
                        classification=StatementClassification.FUNCTIONAL_REQUIREMENT,
                        original_text="The system resets an account after approval.",
                        source_location="Line 1",
                        classification_reason="A behavioral requirement.",
                    )
                ],
            ),
        },
    )
    store.save_checkpoint(
        run_id,
        store.get_run(run_id).state,
        next_stage="engineer",
        status="awaiting_clarification",
    )

    class FakePipeline:
        def __init__(self, _store):
            pass

        def invoke(self, state):
            assert state["resume_at"] == "engineer"
            assert state["continue_on_clarifications"] is True
            assert state["clarification_answers"] == [
                {
                    "question_id": "Q-001-001",
                    "answer": "Restore the account to active status",
                    "skipped": False,
                }
            ]
            return {
                "analyst_report": state["analyst_report"],
                "engineer_output": EngineeringOutput(
                    final_prd="# Account reset\n\nRestore the account to active status.",
                    requirements=[],
                    requirement_dispositions=[],
                ),
                "validator_result": ValidationResult(passed=True, score=100),
                "round": 1,
                "human_escalation": [],
                "clarification_answers": state["clarification_answers"],
            }

    class Tty:
        def isatty(self):
            return True

    monkeypatch.setattr(cli, "get_run_store", lambda: store)
    monkeypatch.setattr(cli, "build_pipeline", FakePipeline)
    monkeypatch.setattr(cli.sys, "stdin", Tty())
    monkeypatch.setattr(
        "builtins.input",
        lambda _prompt: "Restore the account to active status",
    )

    cli.main(
        [
            "--resume",
            run_id,
            "--output",
            str(output),
            "--report",
            str(report_path),
        ]
    )

    assert output.read_text(encoding="utf-8") == (
        "# Account reset\n\nRestore the account to active status."
    )
    saved_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved_report["clarification_answers"] == [
        {
            "question_id": "Q-001-001",
            "answer": "Restore the account to active status",
            "skipped": False,
        }
    ]
    assert saved_report["requires_human_review"] is False
    assert store.get_run(run_id).status == "completed"


def test_cli_writes_improved_prd_and_json_report(tmp_path, monkeypatch):
    source = tmp_path / "source.txt"
    output = tmp_path / "improved.md"
    report_path = tmp_path / "report.json"
    source.write_text("# Source", encoding="utf-8")
    result = {
        "analyst_report": AnalystReport(issues=[]),
        "engineer_output": EngineeringOutput(
            final_prd="# Improved",
            requirements=[],
            requirement_dispositions=[],
        ),
        "validator_result": ValidationResult(passed=True, score=90),
        "round": 1,
        "human_escalation": [],
    }

    class FakePipeline:
        def invoke(self, _state):
            return result

    monkeypatch.setattr(
        cli, "get_run_store", lambda: RunStore(tmp_path / "runs.sqlite3")
    )
    monkeypatch.setattr(cli, "build_pipeline", lambda _store: FakePipeline())
    cli.main(
        [
            str(source),
            "--output",
            str(output),
            "--report",
            str(report_path),
        ]
    )

    assert output.read_text(encoding="utf-8") == "# Improved"
    saved_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved_report["validation_result"]["score"] == 90
    assert saved_report["source_extraction"] is None


def test_cli_accepts_pdf_and_writes_generated_pdf(tmp_path, monkeypatch):
    from io import BytesIO

    from reportlab.pdfgen.canvas import Canvas

    source = tmp_path / "source.pdf"
    buffer = BytesIO()
    canvas = Canvas(buffer)
    canvas.drawString(72, 720, "Source requirements.")
    canvas.save()
    source.write_bytes(buffer.getvalue())

    result = {
        "analyst_report": AnalystReport(issues=[]),
        "engineer_output": EngineeringOutput(
            final_prd="# Improved PRD\n\nPreserve approved details.",
            requirements=[],
            requirement_dispositions=[],
        ),
        "validator_result": ValidationResult(passed=True, score=90),
        "round": 1,
        "human_escalation": [],
    }

    class FakePipeline:
        def invoke(self, state):
            assert "Source requirements." in state["original_prd"]
            return result

    monkeypatch.setattr(
        cli, "get_run_store", lambda: RunStore(tmp_path / "runs.sqlite3")
    )
    monkeypatch.setattr(cli, "build_pipeline", lambda _store: FakePipeline())
    cli.main([str(source)])

    output = tmp_path / "source.improved.pdf"
    extracted = "\n".join(page.extract_text() or "" for page in PdfReader(output).pages)
    assert "Improved PRD" in extracted
    assert "Preserve approved details" in extracted
    report = json.loads(
        (tmp_path / "source.improved.report.json").read_text(encoding="utf-8")
    )
    assert report["source_extraction"]["page_count"] == 1
    assert report["source_extraction"]["ocr_used"] is False


def test_cli_marks_ocr_output_for_review_and_does_not_report_pass(
    tmp_path, monkeypatch
):
    from io import BytesIO

    from reportlab.pdfgen.canvas import Canvas

    source = tmp_path / "scanned.pdf"
    buffer = BytesIO()
    canvas = Canvas(buffer)
    canvas.drawString(72, 720, "Scanned source")
    canvas.save()
    source.write_bytes(buffer.getvalue())

    monkeypatch.setattr(
        cli,
        "extract_pdf_document",
        lambda _pdf: PdfExtraction(
            text="[Source page 1]\nOCR text",
            page_count=1,
            ocr_pages=[1],
            ocr_confidence_by_page={1: 0.4},
            unreadable_pages=[],
        ),
    )
    result = {
        "analyst_report": AnalystReport(issues=[]),
        "engineer_output": EngineeringOutput(
            final_prd="# Improved PRD\n\nRequirement from source.",
            requirements=[],
            requirement_dispositions=[],
        ),
        "validator_result": ValidationResult(passed=True, score=100),
        "round": 1,
        "human_escalation": [],
    }

    class FakePipeline:
        def invoke(self, state):
            assert state["original_prd"] == "[Source page 1]\nOCR text"
            return result

    monkeypatch.setattr(
        cli, "get_run_store", lambda: RunStore(tmp_path / "runs.sqlite3")
    )
    monkeypatch.setattr(cli, "build_pipeline", lambda _store: FakePipeline())
    output = tmp_path / "scanned.improved.pdf"

    with pytest.raises(SystemExit) as exc_info:
        cli.main([str(source), "--output", str(output)])

    assert exc_info.value.code == 1
    report = json.loads(
        (tmp_path / "scanned.improved.report.json").read_text(encoding="utf-8")
    )
    assert report["source_extraction"]["ocr_pages"] == [1]
    assert len(report["human_escalation"]) == 2
    extracted = "\n".join(page.extract_text() or "" for page in PdfReader(output).pages)
    assert "HUMAN REVIEW REQUIRED" in extracted


def test_model_call_reports_non_text_response_as_provider_error(monkeypatch):
    monkeypatch.setenv("PRD_INTELLIGENCE_API_KEY", "test-key")
    monkeypatch.setenv("PRD_INTELLIGENCE_MODEL", "test-model")
    payload = {"choices": [{"message": {"content": [{"type": "text"}]}}]}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps(payload).encode("utf-8")

    monkeypatch.setattr(llm, "urlopen", lambda *_args, **_kwargs: FakeResponse())

    with pytest.raises(RuntimeError, match="does not match AnalystReport"):
        llm.invoke_structured("Analyze.", {}, AnalystReport)
