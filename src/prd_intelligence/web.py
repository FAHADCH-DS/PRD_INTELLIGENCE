import argparse
import base64
import hmac
import json
import os
import re
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import urlsplit

from .models import AnalystReport
from .pdf_io import (
    MAX_PDF_BYTES,
    extract_pdf_document,
    generate_prd_pdf,
    ocr_review_warnings,
    pdf_extraction_report,
)
from .storage import RunStore, StoredRun
from .workflow import (
    HumanClarificationRequired,
    build_pipeline,
    merge_clarification_answers,
)

MAX_REQUEST_BYTES = MAX_PDF_BYTES + 64 * 1024


def get_run_store() -> RunStore:
    return RunStore()


def _decode_clarification_answers(
    value: list[object],
) -> list[dict[str, str | bool | None]]:
    answers: list[dict[str, str | bool | None]] = []
    for item in value:
        if (
            not isinstance(item, dict)
            or set(item) != {"question_id", "answer", "skipped"}
            or not isinstance(item["question_id"], str)
            or not item["question_id"].strip()
            or not isinstance(item["skipped"], bool)
        ):
            raise ValueError("Clarification answers have an invalid format.")
        answer = item["answer"]
        if item["skipped"]:
            if answer is not None:
                raise ValueError("A skipped clarification cannot include an answer.")
        elif not isinstance(answer, str) or not answer.strip():
            raise ValueError("A clarification answer cannot be empty.")
        answers.append(
            {
                "question_id": item["question_id"].strip(),
                "answer": answer.strip() if isinstance(answer, str) else None,
                "skipped": item["skipped"],
            }
        )
    return answers


def parse_pdf_upload(
    content_type: str, body: bytes
) -> tuple[str, bytes, list[dict[str, str | bool | None]]]:
    try:
        message = BytesParser(policy=policy.default).parsebytes(
            f"MIME-Version: 1.0\r\nContent-Type: {content_type}\r\n\r\n".encode("ascii")
            + body
        )
    except (UnicodeEncodeError, ValueError) as exc:
        raise ValueError("The PDF upload form is invalid.") from exc

    if message.get_content_type() != "multipart/form-data":
        raise ValueError("Upload a PDF using the provided form.")

    filename = ""
    pdf_bytes = b""
    answers: list[dict[str, str | bool | None]] = []
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        value = part.get_payload(decode=True) or b""
        if name == "file":
            if filename:
                raise ValueError("Upload one PDF file at a time.")
            raw_filename = part.get_filename() or ""
            filename = raw_filename.replace("\\", "/").rsplit("/", 1)[-1]
            if not filename.lower().endswith(".pdf"):
                raise ValueError("The uploaded file must have a .pdf extension.")
            pdf_bytes = value
        elif name == "answers":
            try:
                decoded_answers = json.loads(value.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("Clarification answers must be valid JSON.") from exc
            if not isinstance(decoded_answers, list):
                raise ValueError("Clarification answers have an invalid format.")
            answers = _decode_clarification_answers(decoded_answers)

    if not filename or not pdf_bytes:
        raise ValueError("Choose a non-empty PDF file to upload.")
    if len(pdf_bytes) > MAX_PDF_BYTES:
        raise ValueError("The PDF exceeds the 10 MB upload limit.")
    return filename, pdf_bytes, answers


def analyze_pdf(
    pdf_bytes: bytes,
    answers: list[dict[str, str | bool | None]],
    filename: str = "uploaded.pdf",
    store: RunStore | None = None,
) -> dict:
    run_store = store or get_run_store()
    extraction = extract_pdf_document(pdf_bytes)
    ocr_warnings = ocr_review_warnings(extraction)
    state: dict[str, object] = {
        "original_prd": extraction.text,
        "source_filename": filename,
        "source_extraction": pdf_extraction_report(extraction, ocr_warnings),
        "clarification_answers": answers,
        "continue_on_clarifications": bool(answers),
    }
    run_id = run_store.create_run(filename, state)
    state["run_id"] = run_id
    run_store.save_checkpoint(run_id, state, next_stage="chunk")
    try:
        result = build_pipeline(run_store).invoke(state)
    except HumanClarificationRequired as exc:
        return {
            "status": "clarification",
            "run_id": run_id,
            "questions": [
                question.model_dump(mode="json") for question in exc.questions
            ],
        }
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        _mark_run_failed(run_id, run_store, exc)
        raise
    try:
        return _complete_analysis(run_id, result, run_store)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        _mark_run_failed(run_id, run_store, exc)
        raise


def resume_saved_run(
    run_id: str,
    answers: list[dict[str, str | bool | None]],
    store: RunStore | None = None,
) -> dict:
    run_store = store or get_run_store()
    run = run_store.get_run(run_id)
    if run is None:
        raise LookupError(f"Saved PRD run not found: {run_id}")
    if run.status == "completed":
        if run.report is None:
            raise ValueError("The completed PRD run has no saved report.")
        return run.report

    state = dict(run.state)
    state.pop("last_error", None)
    next_stage = run.next_stage
    analyst_report = state.get("analyst_report")
    invalid_analyst_checkpoint = next_stage not in {"chunk", "analyst", "done"} and (
        not isinstance(analyst_report, AnalystReport)
        or not analyst_report.source_statements
    )
    if invalid_analyst_checkpoint:
        for key in (
            "analyst_report",
            "engineer_output",
            "lineage_findings",
            "validator_result",
            "human_escalation",
            "round",
        ):
            state.pop(key, None)
        next_stage = "analyst" if state.get("chunks") else "chunk"
    if next_stage == "done":
        return _complete_analysis(run_id, state, run_store)
    if (
        not invalid_analyst_checkpoint
        and run.status == "awaiting_clarification"
        and not answers
    ):
        return _clarification_response(run)
    if not invalid_analyst_checkpoint and run.status == "awaiting_clarification":
        state = merge_clarification_answers(state, answers)
        next_stage = state["resume_at"]
    else:
        if answers:
            raise ValueError("Clarification answers require a run awaiting answers.")
        if not invalid_analyst_checkpoint:
            next_stage = run.next_stage
        state["resume_at"] = next_stage

    state["run_id"] = run_id
    run_store.save_checkpoint(
        run_id,
        state,
        next_stage=next_stage,
        status="running",
    )
    try:
        result = build_pipeline(run_store).invoke(state)
    except HumanClarificationRequired:
        updated_run = run_store.get_run(run_id)
        if updated_run is None:
            raise LookupError(f"Saved PRD run not found: {run_id}")
        return _clarification_response(updated_run)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        _mark_run_failed(run_id, run_store, exc)
        raise
    try:
        return _complete_analysis(run_id, result, run_store)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        _mark_run_failed(run_id, run_store, exc)
        raise


def _mark_run_failed(run_id: str, store: RunStore, error: Exception) -> None:
    run = store.get_run(run_id)
    if run is None:
        raise LookupError(f"Saved PRD run not found: {run_id}")
    state = {**run.state, "last_error": str(error)}
    store.save_checkpoint(
        run_id,
        state,
        next_stage=run.next_stage,
        status="failed",
    )


def _clarification_response(run: StoredRun) -> dict:
    report = run.state.get("analyst_report")
    if not isinstance(report, AnalystReport):
        raise TypeError("The saved run has no clarification questions.")
    if not report.clarification_questions:
        raise ValueError("The saved run has no outstanding clarification questions.")
    return {
        "status": "clarification",
        "run_id": run.run_id,
        "questions": [
            question.model_dump(mode="json")
            for question in report.clarification_questions
        ],
    }


def _complete_analysis(run_id: str, result: dict, store: RunStore) -> dict:
    engineering = result["engineer_output"]
    validation = result["validator_result"]
    human_escalation = list(result.get("human_escalation", []))
    source_extraction = result.get("source_extraction")
    extraction_details = (
        source_extraction if isinstance(source_extraction, dict) else {}
    )
    ocr_warnings = extraction_details.get("warnings", [])
    human_escalation.extend(ocr_warnings)
    report = {
        "status": "complete",
        "run_id": run_id,
        "source_filename": result.get("source_filename", "uploaded.pdf"),
        "source_extraction": source_extraction,
        "analyst_report": result["analyst_report"].model_dump(mode="json"),
        "engineering_output": engineering.model_dump(mode="json"),
        "validation_result": validation.model_dump(mode="json"),
        "rounds": result["round"],
        "clarification_answers": result.get("clarification_answers", []),
        "human_escalation": human_escalation,
        "requires_human_review": not validation.passed or bool(human_escalation),
        "improved_pdf_base64": base64.b64encode(
            generate_prd_pdf(
                engineering.final_prd,
                validation_score=validation.score,
                validation_passed=validation.passed and not human_escalation,
                human_escalation=human_escalation,
                ocr_pages=extraction_details.get("ocr_pages", []),
            )
        ).decode("ascii"),
    }
    store.save_report(run_id, report)
    return report


class Handler(BaseHTTPRequestHandler):
    server_version = "PRDIntelligence/1.0"

    def _respond(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _respond_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._respond(status, body, "application/json; charset=utf-8")

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._respond_json(200, {"status": "ok"})
            return
        if not self._authorize_request(require_origin=False):
            return
        if self.path == "/api/runs":
            runs = []
            for run in get_run_store().list_resumable_runs():
                analyst_report = run.state.get("analyst_report")
                questions = (
                    [
                        question.model_dump(mode="json")
                        for question in analyst_report.clarification_questions
                    ]
                    if isinstance(analyst_report, AnalystReport)
                    else []
                )
                runs.append(
                    {
                        "run_id": run.run_id,
                        "source_filename": run.source_filename,
                        "status": run.status,
                        "next_stage": run.next_stage,
                        "updated_at": run.updated_at,
                        "last_error": run.state.get("last_error"),
                        "questions": questions,
                    }
                )
            self._respond_json(200, {"runs": runs})
            return
        if self.path != "/":
            self._respond(404, b"Not found", "text/plain; charset=utf-8")
            return
        page = files("prd_intelligence").joinpath("web", "index.html").read_bytes()
        self._respond(200, page, "text/html; charset=utf-8")

    def do_POST(self) -> None:
        if not self._authorize_request(require_origin=True):
            return
        resume_match = re.fullmatch(r"/api/runs/([0-9a-fA-F-]{36})/resume", self.path)
        if self.path != "/api/analyze" and resume_match is None:
            self._respond_json(404, {"error": "Not found."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._respond_json(400, {"error": "Invalid request length."})
            return
        if length <= 0 or length > MAX_REQUEST_BYTES:
            self._respond_json(
                413,
                {"error": "Request must contain a PDF no larger than 10 MB."},
            )
            return
        body = self.rfile.read(length)
        if resume_match is not None:
            self._resume_post(resume_match.group(1), body)
            return
        try:
            filename, pdf_bytes, answers = parse_pdf_upload(
                self.headers.get("Content-Type", ""),
                body,
            )
            result = analyze_pdf(pdf_bytes, answers, filename)
        except (OSError, ValueError) as exc:
            self._respond_json(400, {"error": str(exc)})
            return
        except RuntimeError as exc:
            self._respond_json(502, {"error": str(exc)})
            return
        self._respond_json(200, result)

    def _authorize_request(self, require_origin: bool) -> bool:
        if not _public_mode_enabled():
            if self._is_local_request():
                return True
            self._respond_json(
                403, {"error": "Only local browser requests are allowed."}
            )
            return False

        username = os.environ.get("PRD_INTELLIGENCE_AUTH_USERNAME", "")
        password = os.environ.get("PRD_INTELLIGENCE_AUTH_PASSWORD", "")
        authorization = self.headers.get("Authorization", "")
        scheme, separator, token = authorization.partition(" ")
        try:
            supplied = base64.b64decode(token, validate=True)
        except (ValueError, base64.binascii.Error):
            supplied = b""
        expected = f"{username}:{password}".encode()
        if (
            not separator
            or scheme.lower() != "basic"
            or not hmac.compare_digest(supplied, expected)
        ):
            self._respond_basic_challenge()
            return False

        origin = self.headers.get("Origin")
        if require_origin and not origin:
            self._respond_json(403, {"error": "A same-origin request is required."})
            return False
        if origin:
            try:
                parsed_origin = urlsplit(origin)
            except ValueError:
                parsed_origin = None
            host = self.headers.get("Host", "").lower()
            if (
                parsed_origin is None
                or parsed_origin.scheme != "https"
                or parsed_origin.netloc.lower() != host
            ):
                self._respond_json(403, {"error": "A same-origin request is required."})
                return False
        return True

    def _respond_basic_challenge(self) -> None:
        body = json.dumps({"error": "Authentication required."}).encode("utf-8")
        self.send_response(401)
        self.send_header(
            "WWW-Authenticate", 'Basic realm="PRD Intelligence", charset="UTF-8"'
        )
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _resume_post(self, run_id: str, body: bytes) -> None:
        if (
            not self.headers.get("Content-Type", "")
            .lower()
            .startswith("application/json")
        ):
            self._respond_json(415, {"error": "Resume requests must use JSON."})
            return
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._respond_json(400, {"error": "Resume request must be valid JSON."})
            return
        if not isinstance(payload, dict) or set(payload) - {"answers"}:
            self._respond_json(400, {"error": "Resume request has an invalid format."})
            return
        try:
            answers = _decode_clarification_answers(payload.get("answers", []))
            result = resume_saved_run(run_id, answers)
        except LookupError as exc:
            self._respond_json(404, {"error": str(exc)})
            return
        except (OSError, ValueError) as exc:
            self._respond_json(400, {"error": str(exc)})
            return
        except RuntimeError as exc:
            self._respond_json(502, {"error": str(exc)})
            return
        self._respond_json(200, result)

    def _is_local_request(self) -> bool:
        expected_hosts = {
            f"127.0.0.1:{self.server.server_port}",
            f"localhost:{self.server.server_port}",
        }
        if self.headers.get("Host", "").lower() not in expected_hosts:
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin in {
            f"http://127.0.0.1:{self.server.server_port}",
            f"http://localhost:{self.server.server_port}",
        }

    def log_message(self, fmt: str, *args) -> None:
        print(f"[{self.log_date_time_string()}] {fmt % args}", flush=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Run the local PRD Intelligence PDF web interface."
    )
    parser.add_argument(
        "--host", default="127.0.0.1", help="Bind address (default: local only)."
    )
    parser.add_argument(
        "--port", type=int, default=8765, help="Local port (default: 8765)."
    )
    args = parser.parse_args(argv)
    if _public_mode_enabled():
        if args.host != "0.0.0.0":
            parser.error("Public mode must bind to 0.0.0.0.")
        username = os.environ.get("PRD_INTELLIGENCE_AUTH_USERNAME", "")
        password = os.environ.get("PRD_INTELLIGENCE_AUTH_PASSWORD", "")
        if (
            not username
            or ":" in username
            or len(password) < 16
            or any(ord(character) < 32 for character in password)
        ):
            parser.error(
                "Public mode requires PRD_INTELLIGENCE_AUTH_USERNAME and "
                "PRD_INTELLIGENCE_AUTH_PASSWORD of at least 16 characters; "
                "the username must not contain ':'."
            )
    elif args.host not in {"127.0.0.1", "localhost"}:
        parser.error(
            "Non-loopback binding requires PRD_INTELLIGENCE_PUBLIC_MODE=true."
        )
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535.")

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    print(
        f"PRD Intelligence is running locally at http://127.0.0.1:{args.port}/",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping PRD Intelligence local server.", flush=True)
    finally:
        server.server_close()


def _public_mode_enabled() -> bool:
    return os.environ.get("PRD_INTELLIGENCE_PUBLIC_MODE", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


if __name__ == "__main__":
    main()
