import json

import pytest
from prd_intelligence.models import (
    AnalystReport,
    EngineeringOutput,
    RequirementRecord,
    ValidationResult,
)
from prd_intelligence.workflow import (
    HumanClarificationRequired,
    build_pipeline,
    chunk_prd,
)
from pypdf import PdfReader

from prd_intelligence import cli, configure_gemini, llm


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
        missing_sections=[],
        clarification_questions=[],
        vague_terms=[],
    )


def test_model_call_requires_api_key(monkeypatch, tmp_path):
    monkeypatch.delenv("PRD_INTELLIGENCE_API_KEY", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    with pytest.raises(RuntimeError, match="PRD_INTELLIGENCE_API_KEY"):
        llm.invoke_structured("Analyze.", {}, AnalystReport)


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

    def fake_invoke(_prompt, payload, response_model):
        calls.append((response_model, payload))
        if response_model is AnalystReport:
            return AnalystReport(issues=[])
        if response_model is EngineeringOutput:
            return EngineeringOutput(final_prd="# Improved", requirements=[])
        if response_model is ValidationResult:
            return ValidationResult(passed=True, score=90)
        raise AssertionError(f"Unexpected model: {response_model}")

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    result = build_pipeline().invoke({"original_prd": "# Source"})

    assert result["engineer_output"].final_prd == "# Improved"
    assert result["validator_result"].passed
    assert result["round"] == 1
    validator_payload = next(
        payload for model, payload in calls if model is ValidationResult
    )
    assert set(validator_payload) == {"original_prd", "analyst_report", "final_prd"}


def test_pipeline_pauses_for_stakeholder_clarification(monkeypatch):
    def fake_invoke(_prompt, _payload, response_model):
        if response_model is AnalystReport:
            return AnalystReport(
                issues=[],
                clarification_questions=["What is the required retention period?"],
            )
        raise AssertionError("Later agents must not run before clarification.")

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    with pytest.raises(HumanClarificationRequired, match="clarification"):
        build_pipeline().invoke({"original_prd": "Store data."})


def test_web_mode_generates_draft_and_escalates_missing_facts(monkeypatch):
    question = "What is the maximum title length?"

    def fake_invoke(_prompt, _payload, response_model):
        if response_model is AnalystReport:
            return AnalystReport(issues=[], clarification_questions=[question])
        if response_model is EngineeringOutput:
            return EngineeringOutput(
                final_prd="# Draft\n\nTitle limit: [TBC - stakeholder].",
                requirements=[],
            )
        if response_model is ValidationResult:
            return ValidationResult(passed=True, score=90)
        raise AssertionError(f"Unexpected model: {response_model}")

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    result = build_pipeline().invoke(
        {"original_prd": "Users can create tasks.", "continue_on_clarifications": True}
    )

    assert result["engineer_output"].final_prd.startswith("# Draft")
    assert result["human_escalation"] == [question]


def test_missing_requirement_priority_is_marked_tbc():
    requirement = RequirementRecord(
        requirement_id="REQ-1",
        source_location="line 1",
        source_text="The system shall create a task.",
        acceptance_criteria=["A task is created."],
        verification_method="Functional test",
    )

    assert requirement.priority == "TBC - stakeholder"


def test_pipeline_escalates_after_three_failed_validation_rounds(monkeypatch):
    calls = {"validation": 0}

    def fake_invoke(_prompt, _payload, response_model):
        if response_model is AnalystReport:
            return AnalystReport(issues=[])
        if response_model is EngineeringOutput:
            return EngineeringOutput(final_prd="# Draft", requirements=[])
        if response_model is ValidationResult:
            calls["validation"] += 1
            return ValidationResult(passed=False, score=70)
        raise AssertionError(f"Unexpected model: {response_model}")

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    result = build_pipeline().invoke({"original_prd": "# Source"})

    assert calls["validation"] == 3
    assert result["round"] == 3
    assert result["human_escalation"] == [
        "Validation did not pass after 3 rounds (score: 70/100)."
    ]


def test_cli_writes_improved_prd_and_json_report(tmp_path, monkeypatch):
    source = tmp_path / "source.txt"
    output = tmp_path / "improved.md"
    report_path = tmp_path / "report.json"
    source.write_text("# Source", encoding="utf-8")
    result = {
        "analyst_report": AnalystReport(issues=[]),
        "engineer_output": EngineeringOutput(final_prd="# Improved", requirements=[]),
        "validator_result": ValidationResult(passed=True, score=90),
        "round": 1,
        "human_escalation": [],
    }

    class FakePipeline:
        def invoke(self, _state):
            return result

    monkeypatch.setattr(cli, "build_pipeline", FakePipeline)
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
        ),
        "validator_result": ValidationResult(passed=True, score=90),
        "round": 1,
        "human_escalation": [],
    }

    class FakePipeline:
        def invoke(self, state):
            assert "Source requirements." in state["original_prd"]
            return result

    monkeypatch.setattr(cli, "build_pipeline", FakePipeline)
    cli.main([str(source)])

    output = tmp_path / "source.improved.pdf"
    extracted = "\n".join(page.extract_text() or "" for page in PdfReader(output).pages)
    assert "Improved PRD" in extracted
    assert "Preserve approved details" in extracted
