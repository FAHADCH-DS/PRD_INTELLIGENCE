import argparse
import base64
import json
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files

from .pdf_io import MAX_PDF_BYTES, extract_prd_text, generate_prd_pdf
from .workflow import HumanClarificationRequired, build_pipeline

MAX_REQUEST_BYTES = MAX_PDF_BYTES + 64 * 1024


def parse_pdf_upload(
    content_type: str, body: bytes
) -> tuple[str, bytes, list[dict[str, str]]]:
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
    answers: list[dict[str, str]] = []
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
            if not isinstance(decoded_answers, list) or any(
                not isinstance(answer, dict)
                or not isinstance(answer.get("question"), str)
                or not isinstance(answer.get("answer"), str)
                for answer in decoded_answers
            ):
                raise ValueError("Clarification answers have an invalid format.")
            answers = decoded_answers

    if not filename or not pdf_bytes:
        raise ValueError("Choose a non-empty PDF file to upload.")
    if len(pdf_bytes) > MAX_PDF_BYTES:
        raise ValueError("The PDF exceeds the 10 MB upload limit.")
    return filename, pdf_bytes, answers


def analyze_pdf(pdf_bytes: bytes, answers: list[dict[str, str]]) -> dict:
    source_text = extract_prd_text(pdf_bytes)
    try:
        result = build_pipeline().invoke(
            {
                "original_prd": source_text,
                "clarification_answers": answers,
                "continue_on_clarifications": True,
            }
        )
    except HumanClarificationRequired as exc:
        return {"status": "clarification", "questions": exc.questions}

    engineering = result["engineer_output"]
    validation = result["validator_result"]
    human_escalation = result.get("human_escalation", [])
    report = {
        "status": "complete",
        "analyst_report": result["analyst_report"].model_dump(mode="json"),
        "engineering_output": engineering.model_dump(mode="json"),
        "validation_result": validation.model_dump(mode="json"),
        "rounds": result["round"],
        "human_escalation": human_escalation,
        "requires_human_review": not validation.passed or bool(human_escalation),
        "improved_pdf_base64": base64.b64encode(
            generate_prd_pdf(
                engineering.final_prd,
                validation_score=validation.score,
                validation_passed=validation.passed and not human_escalation,
                human_escalation=human_escalation,
            )
        ).decode("ascii"),
    }
    return report


class Handler(BaseHTTPRequestHandler):
    server_version = "PRDIntelligenceLocal/1.0"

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
        if self.path != "/":
            self._respond(404, b"Not found", "text/plain; charset=utf-8")
            return
        page = files("prd_intelligence").joinpath("web", "index.html").read_bytes()
        self._respond(200, page, "text/html; charset=utf-8")

    def do_POST(self) -> None:
        if self.path != "/api/analyze":
            self._respond_json(404, {"error": "Not found."})
            return
        if not self._is_local_request():
            self._respond_json(
                403, {"error": "Only local browser requests are allowed."}
            )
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
        try:
            filename, pdf_bytes, answers = parse_pdf_upload(
                self.headers.get("Content-Type", ""),
                self.rfile.read(length),
            )
            result = analyze_pdf(pdf_bytes, answers)
        except (OSError, ValueError) as exc:
            self._respond_json(400, {"error": str(exc)})
            return
        except RuntimeError as exc:
            self._respond_json(502, {"error": str(exc)})
            return
        result["source_filename"] = filename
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
    if args.host not in {"127.0.0.1", "localhost"}:
        parser.error("The web interface only supports a local loopback bind address.")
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


if __name__ == "__main__":
    main()
