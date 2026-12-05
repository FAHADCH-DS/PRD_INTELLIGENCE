import getpass
import json
import os

from .llm import _settings_path


def main() -> None:
    print(
        "Gemini API key setup. Your key will not be displayed or saved in the project."
    )
    api_key = getpass.getpass("Paste your Gemini API key (input hidden): ").strip()
    if not api_key:
        raise SystemExit("No key entered; settings were not changed.")

    path = _settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    settings = {
        "api_key": api_key,
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-3.5-flash-lite",
    }
    path.write_text(
        json.dumps(settings, indent=2) + "\n",
        encoding="utf-8",
    )
    if os.name != "nt":
        path.chmod(0o600)
    print(f"Gemini settings saved in your user profile: {path}")
    print("You can now run the prd-intelligence command.")


if __name__ == "__main__":
    main()
