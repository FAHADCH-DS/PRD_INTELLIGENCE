import base64
import io
import json
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
import reportlab
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from prd_intelligence.models import (
    AnalystReport,
    ClarificationQuestion,
    EngineeringOutput,
    Issue,
    RequirementDispositionRecord,
    RequirementRecord,
    SourceStatement,
    StatementClassification,
    ValidationAssessment,
    ValidationResult,
)
from prd_intelligence.pdf_io import (
    PdfExtraction,
    extract_pdf_document,
    extract_prd_text,
    generate_prd_pdf,
    read_prd_file,
)
from prd_intelligence.storage import RunStore
from prd_intelligence.web import (
    Handler,
    analyze_pdf,
    parse_pdf_upload,
    resume_saved_run,
)
from prd_intelligence.web import (
    main as web_main,
)


def make_pdf(text: str | None) -> bytes:
    buffer = io.BytesIO()
    canvas = Canvas(buffer)
    if text:
        canvas.drawString(72, 720, text)
    canvas.showPage()
    canvas.save()
    return buffer.getvalue()


def make_scanned_pdf(text: str, selectable_text: str | None = None) -> bytes:
    image = Image.new("RGB", (1700, 2300), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(
        str(Path(reportlab.__file__).parent / "fonts" / "Vera.ttf"),
        72,
    )
    draw.text((120, 200), text, fill="black", font=font)

    image_buffer = io.BytesIO()
    image.save(image_buffer, format="PNG")
    image_buffer.seek(0)

    pdf_buffer = io.BytesIO()
    canvas = Canvas(pdf_buffer, pagesize=A4)
    canvas.drawImage(ImageReader(image_buffer), 0, 0, width=A4[0], height=A4[1])
    if selectable_text:
        canvas.drawString(2, 2, selectable_text)
    canvas.save()
    return pdf_buffer.getvalue()


def test_extract_text_from_pdf_and_read_pdf_path(tmp_path):
    source_pdf = make_pdf("The system shall preserve approved project details.")
    path = tmp_path / "source.pdf"
    path.write_bytes(source_pdf)

    assert "preserve approved project details" in extract_prd_text(source_pdf)
    assert "preserve approved project details" in read_prd_file(path)


def test_extract_text_from_scanned_pdf_with_local_ocr():
    extraction = extract_pdf_document(
        make_scanned_pdf(
            "The system shall allocate hostel rooms.",
            selectable_text="CamScanner",
        )
    )

    assert "allocate hostel rooms" in extraction.text.lower()
    assert extraction.ocr_pages == [1]
    assert extraction.unreadable_pages == []
    assert extraction.ocr_confidence_by_page[1] > 0.6


def test_sparse_scan_watermark_is_not_mistaken_for_readable_content(monkeypatch):
    source = make_scanned_pdf(
        "The system shall allocate hostel rooms.",
        selectable_text="CamScanner",
    )
    monkeypatch.setattr(
        "prd_intelligence.pdf_io._recognize_page",
        lambda _document, _page_index, _engine: ("", None),
    )

    with pytest.raises(ValueError, match="No readable text"):
        extract_prd_text(source)


def test_reject_invalid_or_unreadable_pdf():
    with pytest.raises(ValueError, match="not a valid PDF"):
        extract_prd_text(b"not a pdf")
    with pytest.raises(ValueError, match="No readable text"):
        extract_prd_text(make_pdf(None))


def test_generate_searchable_clean_pdf_from_markdown_with_validation_notice():
    generated = generate_prd_pdf(
        "# Requirements\n\nA **signed-in user** can create a task.\n\n"
        "- Preserve stakeholder-approved details.\n"
        "- Mark unresolved items as [TBC - stakeholder].",
        validation_score=75,
        validation_passed=False,
        human_escalation=["Confirm the approved title length."],
        ocr_pages=[2, 4],
    )
    extracted = "\n".join(
        page.extract_text() or "" for page in PdfReader(io.BytesIO(generated)).pages
    )

    assert generated.startswith(b"%PDF-")
    assert "Requirements" in extracted
    assert "signed-in user" in extracted
    assert "TBC - stakeholder" in extracted
    assert "HUMAN REVIEW REQUIRED" in extracted
    assert "Confirm the approved title length" in extracted
    assert "Local OCR was applied to source page(s) 2, 4" in extracted


def test_generate_pdf_renders_markdown_tables_without_pipe_markup():
    generated = generate_prd_pdf(
        "# Requirements\n\n"
        "| ID | Requirement | Verification |\n"
        "| --- | --- | --- |\n"
        "| REQ-1 | Preserve approved details. | Functional test |\n"
        "| REQ-2 | Record each decision. | Audit review |\n"
    )
    extracted = "\n".join(
        page.extract_text() or "" for page in PdfReader(io.BytesIO(generated)).pages
    )

    assert "REQ-1" in extracted
    assert "Preserve approved details" in extracted
    assert "Functional test" in extracted
    assert "|" not in extracted


def test_pdf_upload_parser_extracts_pdf_and_answers():
    source_pdf = make_pdf("Original requirements.")
    boundary = "test-boundary"
    body = (
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="source.pdf"\r\n'
            "Content-Type: application/pdf\r\n\r\n"
        ).encode()
        + source_pdf
        + (
            f"\r\n--{boundary}\r\n"
            'Content-Disposition: form-data; name="answers"\r\n'
            "Content-Type: text/plain; charset=utf-8\r\n\r\n"
            '[{"question_id":"Q-001-001","answer":"Admins and users.","skipped":false},'
            '{"question_id":"Q-001-002","answer":null,"skipped":true}]\r\n'
            f"--{boundary}--\r\n"
        ).encode()
    )

    filename, content, answers = parse_pdf_upload(
        f"multipart/form-data; boundary={boundary}", body
    )

    assert filename == "source.pdf"
    assert content == source_pdf
    assert answers == [
        {
            "question_id": "Q-001-001",
            "answer": "Admins and users.",
            "skipped": False,
        },
        {"question_id": "Q-001-002", "answer": None, "skipped": True},
    ]


def test_pdf_upload_parser_rejects_answer_on_skipped_question():
    source_pdf = make_pdf("Original requirements.")
    boundary = "test-boundary"
    body = (
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="source.pdf"\r\n'
            "Content-Type: application/pdf\r\n\r\n"
        ).encode()
        + source_pdf
        + (
            f"\r\n--{boundary}\r\n"
            'Content-Disposition: form-data; name="answers"\r\n'
            "Content-Type: text/plain; charset=utf-8\r\n\r\n"
            '[{"question_id":"Q-001-001","answer":"Ignored answer","skipped":true}]\r\n'
            f"--{boundary}--\r\n"
        ).encode()
    )

    with pytest.raises(ValueError, match="skipped clarification cannot include"):
        parse_pdf_upload(f"multipart/form-data; boundary={boundary}", body)


def test_web_analysis_returns_pdf_and_report(monkeypatch, tmp_path):
    source_pdf = make_pdf("Original requirements.")

    class FakePipeline:
        def __init__(self, _store):
            pass

        def invoke(self, state):
            assert "Original requirements." in state["original_prd"]
            assert state["continue_on_clarifications"] is False
            return {
                "analyst_report": AnalystReport(
                    issues=[
                        Issue(
                            issue_id="ISSUE-001-001",
                            source_location="line 1",
                            original_text="The system shall be fast.",
                            defect_type="ambiguous",
                            issue_type="verifiability",
                            severity="medium",
                            description="The requirement has no measurable outcome.",
                            business_impact="Users cannot predict system responsiveness.",
                            technical_impact="The implementation has no testable latency target.",
                            suggestion="Specify an observable acceptance criterion.",
                            stakeholder_clarification_required=True,
                        )
                    ]
                ),
                "engineer_output": EngineeringOutput(
                    final_prd="# Improved PRD\n\nRequirement from source.",
                    requirements=[],
                    requirement_dispositions=[],
                ),
                "validator_result": ValidationResult(passed=True, score=90),
                "round": 1,
                "human_escalation": [],
                "source_filename": state["source_filename"],
                "source_extraction": state["source_extraction"],
                "clarification_answers": state["clarification_answers"],
            }

    monkeypatch.setattr("prd_intelligence.web.build_pipeline", FakePipeline)
    result = analyze_pdf(
        source_pdf,
        [],
        "source.pdf",
        RunStore(tmp_path / "runs.sqlite3"),
    )
    output_pdf = base64.b64decode(result["improved_pdf_base64"])

    assert result["status"] == "complete"
    assert result["validation_result"]["passed"]
    assert result["requires_human_review"] is False
    assert result["analyst_report"]["issues"][0]["defect_type"] == "ambiguous"
    assert result["source_extraction"]["ocr_used"] is False
    extracted = "\n".join(
        page.extract_text() or "" for page in PdfReader(io.BytesIO(output_pdf)).pages
    )
    assert "Improved PRD" in extracted
    assert "90/100" in extracted


def test_web_analysis_generates_pdf_without_stakeholder_answers(monkeypatch, tmp_path):
    def fake_invoke(_prompt, payload, response_model):
        if response_model is AnalystReport:
            return AnalystReport(
                issues=[],
                source_statements=[
                    SourceStatement(
                        source_id="S-001",
                        classification=StatementClassification.BACKGROUND,
                        original_text="Original requirements.",
                        source_location="line 1",
                        classification_reason="A background description.",
                    )
                ],
            )
        if response_model is EngineeringOutput:
            assert payload["stakeholder_clarifications"] == []
            return EngineeringOutput(
                final_prd="# Approvers\n\nApproval roles: [TBC - stakeholder].",
                requirements=[],
                requirement_dispositions=[],
            )
        if response_model is ValidationAssessment:
            assert "[TBC - stakeholder]" in payload["final_prd"]
            return ValidationAssessment(
                issue_types=[],
                issue_ids=[],
                unsupported_assumptions=[],
                unresolved_tbcs=["REQ-1: Approval roles are not defined."],
            )
        raise AssertionError(f"Unexpected model: {response_model}")

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    store = RunStore(tmp_path / "runs.sqlite3")
    result = analyze_pdf(make_pdf("Original requirements."), [], "source.pdf", store)
    output_pdf = base64.b64decode(result["improved_pdf_base64"])
    extracted_pdf = "\n".join(
        page.extract_text() or "" for page in PdfReader(io.BytesIO(output_pdf)).pages
    )

    assert result["status"] == "complete"
    assert result["clarification_answers"] == []
    assert result["engineering_output"]["final_prd"].endswith(
        "Approval roles: [TBC - stakeholder]."
    )
    assert result["human_escalation"] == ["REQ-1: Approval roles are not defined."]
    assert "[TBC - stakeholder]" in extracted_pdf
    assert store.get_run(result["run_id"]).status == "completed"


def test_web_marks_failed_analysis_for_retry(monkeypatch, tmp_path):
    store = RunStore(tmp_path / "runs.sqlite3")

    class FailedPipeline:
        def __init__(self, _store):
            pass

        def invoke(self, _state):
            raise RuntimeError("The model returned invalid structured output.")

    monkeypatch.setattr("prd_intelligence.web.build_pipeline", FailedPipeline)

    with pytest.raises(RuntimeError, match="invalid structured output"):
        analyze_pdf(make_pdf("Original requirements."), [], "source.pdf", store)

    saved_runs = store.list_resumable_runs()
    assert len(saved_runs) == 1
    assert saved_runs[0].status == "failed"
    assert saved_runs[0].next_stage == "chunk"
    assert (
        saved_runs[0].state["last_error"]
        == "The model returned invalid structured output."
    )


def test_web_resumes_saved_run_and_preserves_clarification_answer(
    monkeypatch, tmp_path
):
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
    source_text = "The system resets an account after approval."
    analyst_report = AnalystReport(
        issues=[],
        clarification_questions=[question],
        source_statements=[
            SourceStatement(
                source_id="SRC-001",
                original_requirement_id="ORIG-REQ-001",
                classification=StatementClassification.FUNCTIONAL_REQUIREMENT,
                original_text=source_text,
                source_location="Line 1",
                classification_reason="A behavioral requirement.",
            )
        ],
    )
    store = RunStore(tmp_path / "runs.sqlite3")
    run_id = store.create_run(
        "source.pdf",
        {
            "original_prd": source_text,
            "source_filename": "source.pdf",
            "source_extraction": {
                "warnings": [],
                "ocr_pages": [],
                "ocr_used": False,
            },
            "clarification_answers": [],
        },
    )
    waiting_state = {
        **store.get_run(run_id).state,
        "analyst_report": analyst_report,
    }
    store.save_checkpoint(
        run_id,
        waiting_state,
        next_stage="engineer",
        status="awaiting_clarification",
    )
    answer = {
        "question_id": "Q-001-001",
        "answer": "Restore the account to active status",
        "skipped": False,
    }

    def fake_invoke(_prompt, payload, response_model):
        if response_model is AnalystReport:
            raise AssertionError("Resuming must not re-run the Analyst.")
        if response_model is EngineeringOutput:
            assert payload["stakeholder_clarifications"] == [answer]
            return EngineeringOutput(
                final_prd=(
                    "# Account reset\n\n"
                    "After approval, restore the account to active status."
                ),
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
                        changes_made="Resolved the ambiguous term using the answer.",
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
            assert (
                "restore the account to active status" in payload["final_prd"].lower()
            )
            assert payload["stakeholder_clarifications"] == [answer]
            return ValidationAssessment(
                issue_types=[],
                issue_ids=[],
                unsupported_assumptions=[],
                unresolved_tbcs=[],
            )
        raise AssertionError(f"Unexpected model: {response_model}")

    monkeypatch.setattr("prd_intelligence.workflow.invoke_structured", fake_invoke)
    result = resume_saved_run(run_id, [answer], store)
    output_pdf = base64.b64decode(result["improved_pdf_base64"])
    extracted_pdf = "\n".join(
        page.extract_text() or "" for page in PdfReader(io.BytesIO(output_pdf)).pages
    )
    saved_run = store.get_run(run_id)

    assert result["status"] == "complete"
    assert result["clarification_answers"] == [answer]
    assert "restore the account to active status" in extracted_pdf.lower()
    assert saved_run.status == "completed"
    assert saved_run.state["clarification_answers"] == [answer]
    assert (
        "After approval, the system shall restore the account to active status."
        in saved_run.report["engineering_output"]["final_prd"]
    )


def test_web_reanalyzes_legacy_checkpoint_without_source_inventory(
    monkeypatch, tmp_path
):
    source_text = "Students can view bus locations."
    store = RunStore(tmp_path / "runs.sqlite3")
    run_id = store.create_run(
        "legacy.pdf",
        {
            "original_prd": source_text,
            "source_filename": "legacy.pdf",
            "source_extraction": {"warnings": [], "ocr_pages": []},
            "chunks": [source_text],
            "analyst_report": AnalystReport(issues=[]),
            "engineer_output": EngineeringOutput(
                final_prd="# Outdated draft",
                requirements=[],
                requirement_dispositions=[],
            ),
        },
    )
    store.save_checkpoint(
        run_id,
        store.get_run(run_id).state,
        next_stage="engineer",
    )

    class FreshPipeline:
        def __init__(self, _store):
            pass

        def invoke(self, state):
            assert state["resume_at"] == "analyst"
            assert "analyst_report" not in state
            assert "engineer_output" not in state
            report = AnalystReport(
                issues=[],
                source_statements=[
                    SourceStatement(
                        source_id="SRC-1",
                        original_requirement_id="SRC-1",
                        classification=StatementClassification.FUNCTIONAL_REQUIREMENT,
                        original_text=source_text,
                        source_location="Source page 1",
                        classification_reason="A student-facing system behavior.",
                    )
                ],
            )
            return {
                "analyst_report": report,
                "engineer_output": EngineeringOutput(
                    final_prd="# Improved PRD\n\nStudents can view bus locations.",
                    requirements=[],
                    requirement_dispositions=[],
                ),
                "validator_result": ValidationResult(passed=True, score=100),
                "round": 1,
                "human_escalation": [],
                "source_filename": "legacy.pdf",
                "source_extraction": {"warnings": [], "ocr_pages": []},
                "clarification_answers": [],
            }

    monkeypatch.setattr("prd_intelligence.web.build_pipeline", FreshPipeline)

    result = resume_saved_run(run_id, [], store)

    assert result["status"] == "complete"
    assert result["analyst_report"]["source_statements"][0]["source_id"] == "SRC-1"
    assert store.get_run(run_id).status == "completed"


def test_web_api_lists_and_restores_incomplete_run(monkeypatch, tmp_path):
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
        "source.pdf",
        {
            "original_prd": "The system resets an account after approval.",
            "source_filename": "source.pdf",
            "source_extraction": {},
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
    monkeypatch.setattr("prd_intelligence.web.get_run_store", lambda: store)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base_url, timeout=5) as response:
            page = response.read()
        assert b"Clarification needed" in page
        assert b"genuinely ambiguous or conflicting intent" in page
        with urlopen(f"{base_url}/api/runs", timeout=5) as response:
            listed = json.loads(response.read())
        request = Request(
            f"{base_url}/api/runs/{run_id}/resume",
            data=b'{"answers":[]}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=5) as response:
            restored = json.loads(response.read())
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()

    assert listed["runs"][0]["run_id"] == run_id
    assert listed["runs"][0]["status"] == "awaiting_clarification"
    assert listed["runs"][0]["questions"][0]["question_id"] == "Q-001-001"
    assert restored["status"] == "clarification"
    assert restored["questions"][0]["question_id"] == "Q-001-001"
    assert "improved_pdf_base64" not in restored
    assert store.get_run(run_id).status == "awaiting_clarification"


def test_public_web_requires_auth_and_same_origin(monkeypatch):
    monkeypatch.setenv("PRD_INTELLIGENCE_PUBLIC_MODE", "true")
    monkeypatch.setenv("PRD_INTELLIGENCE_AUTH_USERNAME", "reviewer")
    password = "a-long-test-password-123"
    monkeypatch.setenv("PRD_INTELLIGENCE_AUTH_PASSWORD", password)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        with pytest.raises(HTTPError) as unauthorized:
            urlopen(base_url, timeout=5)
        assert unauthorized.value.code == 401
        assert unauthorized.value.headers["WWW-Authenticate"].startswith("Basic ")

        with urlopen(f"{base_url}/healthz", timeout=5) as response:
            assert json.loads(response.read()) == {"status": "ok"}

        credentials = base64.b64encode(
            f"reviewer:{password}".encode()
        ).decode("ascii")
        auth_header = {"Authorization": f"Basic {credentials}"}
        with urlopen(Request(base_url, headers=auth_header), timeout=5) as response:
            assert response.status == 200

        request = Request(
            f"{base_url}/api/analyze",
            data=b"{}",
            headers={
                **auth_header,
                "Content-Type": "application/json",
                "Origin": base_url,
            },
            method="POST",
        )
        with pytest.raises(HTTPError) as cross_origin:
            urlopen(request, timeout=5)
        assert cross_origin.value.code == 403

        request = Request(
            f"{base_url}/not-found",
            data=b"{}",
            headers={
                **auth_header,
                "Content-Type": "application/json",
                "Origin": f"https://127.0.0.1:{server.server_port}",
            },
            method="POST",
        )
        with pytest.raises(HTTPError) as same_origin:
            urlopen(request, timeout=5)
        assert same_origin.value.code == 404
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_public_web_rejects_short_auth_password(monkeypatch):
    monkeypatch.setenv("PRD_INTELLIGENCE_PUBLIC_MODE", "true")
    monkeypatch.setenv("PRD_INTELLIGENCE_AUTH_USERNAME", "reviewer")
    monkeypatch.setenv("PRD_INTELLIGENCE_AUTH_PASSWORD", "too-short")

    with pytest.raises(SystemExit) as error:
        web_main(["--host", "0.0.0.0"])

    assert error.value.code == 2


def test_web_finishes_saved_run_without_reexecuting_agents(monkeypatch, tmp_path):
    final_prd = "# Final PRD\n\nThe approved workflow is preserved."
    store = RunStore(tmp_path / "runs.sqlite3")
    run_id = store.create_run(
        "source.pdf",
        {
            "original_prd": "Preserve the approved workflow.",
            "source_filename": "source.pdf",
            "source_extraction": {"warnings": [], "ocr_pages": []},
            "analyst_report": AnalystReport(issues=[]),
            "engineer_output": EngineeringOutput(
                final_prd=final_prd,
                requirements=[],
                requirement_dispositions=[],
            ),
            "validator_result": ValidationResult(passed=True, score=100),
            "round": 1,
            "human_escalation": [],
        },
    )
    store.save_checkpoint(
        run_id,
        store.get_run(run_id).state,
        next_stage="done",
        status="running",
    )

    def unexpected_pipeline(_store):
        raise AssertionError("A completed workflow must not rerun its agents.")

    monkeypatch.setattr("prd_intelligence.web.build_pipeline", unexpected_pipeline)
    result = resume_saved_run(run_id, [], store)
    output_pdf = base64.b64decode(result["improved_pdf_base64"])
    extracted_pdf = "\n".join(
        page.extract_text() or "" for page in PdfReader(io.BytesIO(output_pdf)).pages
    )

    assert result["status"] == "complete"
    assert result["engineering_output"]["final_prd"] == final_prd
    expected_pdf_text = "\n".join(
        line.lstrip("#").strip() for line in final_prd.splitlines() if line.strip()
    )
    assert expected_pdf_text in extracted_pdf
    assert store.get_run(run_id).status == "completed"


def test_web_analysis_reports_ocr_pages_and_requires_review(monkeypatch, tmp_path):
    class FakePipeline:
        def __init__(self, _store):
            pass

        def invoke(self, state):
            assert "Source page 1" in state["original_prd"]
            return {
                "analyst_report": AnalystReport(issues=[]),
                "engineer_output": EngineeringOutput(
                    final_prd="# Improved PRD\n\nRequirement from source.",
                    requirements=[],
                    requirement_dispositions=[],
                ),
                "validator_result": ValidationResult(passed=True, score=90),
                "round": 1,
                "human_escalation": [],
                "source_filename": state["source_filename"],
                "source_extraction": state["source_extraction"],
                "clarification_answers": state["clarification_answers"],
            }

    monkeypatch.setattr(
        "prd_intelligence.web.get_run_store",
        lambda: RunStore(tmp_path / "runs.sqlite3"),
    )
    monkeypatch.setattr(
        "prd_intelligence.web.extract_pdf_document",
        lambda _pdf: PdfExtraction(
            text="[Source page 1]\nOCR text",
            page_count=2,
            ocr_pages=[1, 2],
            ocr_confidence_by_page={1: 0.4},
            unreadable_pages=[2],
        ),
    )
    monkeypatch.setattr("prd_intelligence.web.build_pipeline", FakePipeline)

    result = analyze_pdf(make_pdf("Original requirements."), [], "scan.pdf")
    output_pdf = base64.b64decode(result["improved_pdf_base64"])
    extracted_pdf = "\n".join(
        page.extract_text() or "" for page in PdfReader(io.BytesIO(output_pdf)).pages
    )

    assert result["source_extraction"]["ocr_used"] is True
    assert result["source_extraction"]["ocr_pages"] == [1, 2]
    assert result["requires_human_review"] is True
    assert "verify the extracted wording" in result["human_escalation"][0]
    assert any(
        "confidence was low" in warning for warning in result["human_escalation"]
    )
    assert any(
        "No text could be read" in warning for warning in result["human_escalation"]
    )
    assert "Requirement from source." in extracted_pdf
    assert "HUMAN REVIEW REQUIRED" in extracted_pdf
    assert "Local OCR was applied to source page(s) 1, 2" in extracted_pdf
