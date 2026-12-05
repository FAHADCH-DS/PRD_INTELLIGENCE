import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True)
class ModelSettings:
    api_key: str
    base_url: str
    model: str
    timeout: int = 120

    @classmethod
    def from_env(cls) -> "ModelSettings":
        saved = _read_saved_settings()
        api_key = os.getenv("PRD_INTELLIGENCE_API_KEY") or saved.get("api_key", "")
        if not api_key:
            raise RuntimeError(
                "Run `python -m prd_intelligence.configure_gemini` to save a Gemini "
                "API key, or set PRD_INTELLIGENCE_API_KEY."
            )

        try:
            timeout = int(os.getenv("PRD_INTELLIGENCE_TIMEOUT", "120"))
        except ValueError as exc:
            raise ValueError("PRD_INTELLIGENCE_TIMEOUT must be an integer.") from exc
        if timeout <= 0:
            raise ValueError("PRD_INTELLIGENCE_TIMEOUT must be greater than zero.")

        base_url = os.getenv(
            "PRD_INTELLIGENCE_BASE_URL",
            saved.get("base_url", "https://api.openai.com/v1"),
        ).rstrip("/")
        if not base_url:
            raise ValueError("PRD_INTELLIGENCE_BASE_URL must not be empty.")
        model = os.getenv(
            "PRD_INTELLIGENCE_MODEL", saved.get("model", "gpt-4o-mini")
        ).strip()
        if not model:
            raise ValueError("PRD_INTELLIGENCE_MODEL must not be empty.")

        return cls(
            api_key=api_key,
            base_url=base_url,
            model=model,
            timeout=timeout,
        )


def _settings_path() -> Path:
    app_data = Path(os.getenv("APPDATA", Path.home()))
    return app_data / "prd-intelligence" / "config.json"


def _read_saved_settings() -> dict[str, str]:
    path = _settings_path()
    if not path.exists():
        return {}
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not read model settings at {path}.") from exc
    if not isinstance(settings, dict) or not all(
        isinstance(key, str) and isinstance(value, str)
        for key, value in settings.items()
    ):
        raise RuntimeError(f"Model settings at {path} have an invalid format.")
    return settings


def invoke_structured(system_prompt: str, payload: dict, response_model: type[T]) -> T:
    """Call an OpenAI-compatible chat-completions endpoint and validate its JSON."""
    settings = ModelSettings.from_env()
    schema = json.dumps(response_model.model_json_schema(), ensure_ascii=False)
    body = {
        "model": settings.model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "system",
                "content": (
                    f"{system_prompt}\n\nReturn one JSON object matching this schema:\n"
                    f"{schema}"
                ),
            },
            {
                "role": "user",
                "content": json.dumps(payload, ensure_ascii=False),
            },
        ],
    }
    request = Request(
        f"{settings.base_url}/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {settings.api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=settings.timeout) as response:
            response_body = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Model API returned HTTP {exc.code}: {detail[:1000]}"
        ) from exc
    except URLError as exc:
        raise RuntimeError(f"Could not reach the model API: {exc.reason}") from exc
    except TimeoutError as exc:
        raise RuntimeError(
            f"The model API request timed out after {settings.timeout} seconds."
        ) from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError("The model API returned invalid JSON.") from exc

    try:
        content = response_body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(
            "The model API response did not contain a chat-completion message."
        ) from exc
    if not isinstance(content, str):
        raise TypeError("The model API returned a non-text response.")

    try:
        return response_model.model_validate_json(content)
    except (ValidationError, ValueError) as exc:
        raise RuntimeError(
            f"The model returned output that does not match {response_model.__name__}."
        ) from exc
