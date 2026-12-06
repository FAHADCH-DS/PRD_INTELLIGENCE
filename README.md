# PRD_INTELLIGENCE

A Python/LangGraph pipeline that analyzes, improves, and independently validates product requirements documents.

## What it does

1. **Analyst** checks PRD quality, completeness, authority, testability, traceability, and ambiguity.
2. **Clarification gate** prevents the CLI from guessing when stakeholders must supply facts. The web app still produces a draft and flags unavailable facts as `[TBC - stakeholder]` for review.
3. **Engineer** produces a structured PRD and requirement records while preserving traceability.
4. **Validator** independently scores the original and final PRDs. Failed validation gets up to three engineering rounds before human escalation.

The pipeline uses Pydantic contracts for agent output, analyzes long source documents in bounded chunks, and marks proposed or unresolved content rather than inventing approved business rules.

## Requirements

- Python 3.11+
- An API key for an OpenAI-compatible chat-completions endpoint

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

To configure Gemini, create a free API key in [Google AI Studio](https://aistudio.google.com/apikey), then run this command from the project folder:

```powershell
.\.venv\Scripts\python.exe -m prd_intelligence.configure_gemini
```

The key is entered with hidden input and saved outside the project in your Windows user profile, not in Git or the project files. The Gemini setup uses the `gemini-3.5-flash-lite` model. After setup, run the CLI as usual. Compatible hosted providers and local servers can instead be configured with the `PRD_INTELLIGENCE_API_KEY`, `PRD_INTELLIGENCE_BASE_URL`, and `PRD_INTELLIGENCE_MODEL` environment variables. The base URL should be the API root, typically ending in `/v1`.

Optional: set `PRD_INTELLIGENCE_TIMEOUT` to change the request timeout in seconds (default: `120`).

## Run the local PDF web app

Start the browser interface from the project folder:

```powershell
prd-intelligence-web
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765), choose a text-based PRD PDF, and select **Analyze and create improved PDF**. The web app follows the documented PRD rules and returns a draft in one run; it does not stop to ask about ordinary details absent from the source. It marks those details `[TBC - stakeholder]` and lists them for review rather than inventing answers. Download the newly typeset improved PRD PDF and its JSON analysis report from the results page. The PDF includes the validation score and any items needing stakeholder review. The server binds to loopback only and processes uploaded files in memory; it does not save the source PDF or generated files to disk.

PDF input is limited to 10 MB, 250 pages, and 500,000 extracted characters. The input must contain selectable text on every page. Scanned or image-only pages require OCR before upload. Output is a clean, newly typeset PDF; it does not preserve the source PDF's original layout or graphics.

The PDF text is sent to the configured model API for analysis and improvement. Do not upload confidential information unless permitted by your organization. Review the validation result and any stakeholder escalations before treating the generated document as approved or correct.

## Run from the command line

```powershell
prd-intelligence .\input-prd.pdf
```

The CLI accepts text files and text-based PDFs. By default, it writes `input-prd.improved.pdf` and `input-prd.improved.report.json` beside the input. To save Markdown instead:

```powershell
prd-intelligence .\input-prd.pdf --output .\improved-prd.md --report .\analysis.json
```

The CLI asks clarification questions interactively. It writes the improved PRD and JSON report even when validation needs human review, then exits with a non-zero status for unresolved escalation or errors.

## Development

```powershell
pytest
ruff check .
```

Tests mock the model endpoint; they do not require API credentials or make network requests.
