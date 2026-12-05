# PRD_INTELLIGENCE

A Python/LangGraph pipeline that analyzes, improves, and independently validates product requirements documents.

## What it does

1. **Analyst** checks PRD quality, completeness, authority, testability, traceability, and ambiguity.
2. **Clarification gate** pauses when stakeholders must supply facts instead of allowing the system to guess.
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

## Run

```powershell
prd-intelligence .\input-prd.txt
```

By default, the command writes `input-prd.improved.md` and `input-prd.improved.report.json` beside the input. Set output paths explicitly with:

```powershell
prd-intelligence .\input-prd.txt --output .\improved-prd.md --report .\analysis.json
```

The CLI asks clarification questions interactively. It writes the improved PRD and JSON report even when validation needs human review, then exits with a non-zero status for unresolved escalation or errors.

## Development

```powershell
pytest
ruff check .
```

Tests mock the model endpoint; they do not require API credentials or make network requests.
