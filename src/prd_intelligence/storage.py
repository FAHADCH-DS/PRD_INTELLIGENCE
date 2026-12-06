import json
import os
import sqlite3
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel

from .models import (
    AnalystReport,
    EngineeringOutput,
    SemanticVerificationFinding,
    ValidationResult,
)

_STAGES = {
    "chunk",
    "analyst",
    "clarification",
    "engineer",
    "validator",
    "human",
    "done",
}


@dataclass(frozen=True)
class StoredRun:
    run_id: str
    source_filename: str
    status: str
    next_stage: str
    state: dict[str, object]
    report: dict[str, object] | None
    created_at: str
    updated_at: str


def default_run_store_path() -> Path:
    data_dir = os.environ.get("PRD_INTELLIGENCE_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "runs.sqlite3"

    appdata = os.environ.get("APPDATA")
    if appdata:
        data_dir = Path(appdata)
    elif os.name == "nt":
        data_dir = Path.home() / "AppData" / "Roaming"
    else:
        data_dir = Path(
            os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")
        )
    return data_dir / "prd-intelligence" / "runs.sqlite3"


class RunStore:
    def __init__(self, path: Path | None = None):
        self.path = path or default_run_store_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            self.path.parent.chmod(0o700)
        with self._connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    source_filename TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    next_stage TEXT NOT NULL,
                    state_json TEXT NOT NULL,
                    report_json TEXT
                )
                """
            )
        if os.name != "nt":
            self.path.chmod(0o600)

    def create_run(
        self, source_filename: str, initial_state: Mapping[str, object]
    ) -> str:
        run_id = str(uuid4())
        state = {**initial_state, "run_id": run_id}
        now = _timestamp()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO runs (
                    run_id, source_filename, created_at, updated_at, status,
                    next_stage, state_json
                ) VALUES (?, ?, ?, ?, 'running', 'chunk', ?)
                """,
                (run_id, source_filename, now, now, _encode_state(state)),
            )
        return run_id

    def save_checkpoint(
        self,
        run_id: str,
        state: Mapping[str, object],
        next_stage: str,
        status: str = "running",
    ) -> None:
        if next_stage not in _STAGES:
            raise ValueError(f"Unknown workflow stage: {next_stage}")
        persisted_state = {
            key: value for key, value in state.items() if key != "resume_at"
        }
        persisted_state["run_id"] = run_id
        now = _timestamp()
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE runs
                SET updated_at = ?, status = ?, next_stage = ?, state_json = ?
                WHERE run_id = ?
                """,
                (now, status, next_stage, _encode_state(persisted_state), run_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"Saved PRD run not found: {run_id}")

    def save_report(self, run_id: str, report: dict[str, object]) -> None:
        now = _timestamp()
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE runs
                SET updated_at = ?, status = 'completed', next_stage = 'done',
                    report_json = ?
                WHERE run_id = ?
                """,
                (now, json.dumps(report, ensure_ascii=False), run_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"Saved PRD run not found: {run_id}")

    def get_run(self, run_id: str) -> StoredRun | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT run_id, source_filename, status, next_stage, state_json,
                       report_json, created_at, updated_at
                FROM runs WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        report_data = json.loads(row["report_json"]) if row["report_json"] else None
        if report_data is not None and not isinstance(report_data, dict):
            raise ValueError(f"Saved PRD report has invalid data: {run_id}")
        return StoredRun(
            run_id=row["run_id"],
            source_filename=row["source_filename"],
            status=row["status"],
            next_stage=row["next_stage"],
            state=_decode_state(row["state_json"]),
            report=report_data,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def list_resumable_runs(self) -> list[StoredRun]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT run_id, source_filename, status, next_stage, state_json,
                       report_json, created_at, updated_at
                FROM runs
                WHERE status IN ('running', 'awaiting_clarification', 'failed')
                ORDER BY updated_at DESC
                """
            ).fetchall()
        runs = []
        for row in rows:
            report_data = json.loads(row["report_json"]) if row["report_json"] else None
            if report_data is not None and not isinstance(report_data, dict):
                raise ValueError(f"Saved PRD report has invalid data: {row['run_id']}")
            runs.append(
                StoredRun(
                    run_id=row["run_id"],
                    source_filename=row["source_filename"],
                    status=row["status"],
                    next_stage=row["next_stage"],
                    state=_decode_state(row["state_json"]),
                    report=report_data,
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                )
            )
        return runs

    @contextmanager
    def _connection(self) -> Generator[sqlite3.Connection, None, None]:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()


def _timestamp() -> str:
    return datetime.now(UTC).isoformat()


def _encode_state(state: Mapping[str, object]) -> str:
    serialized = _json_compatible(state)
    return json.dumps(serialized, ensure_ascii=False)


def _json_compatible(value: object) -> object:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return {key: _json_compatible(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_compatible(item) for item in value]
    return value


def _decode_state(serialized: str) -> dict[str, object]:
    state = json.loads(serialized)
    if not isinstance(state, dict):
        raise TypeError("Saved PRD workflow state has an invalid format.")
    model_types: dict[str, type[BaseModel]] = {
        "analyst_report": AnalystReport,
        "engineer_output": EngineeringOutput,
        "validator_result": ValidationResult,
    }
    for key, model_type in model_types.items():
        value = state.get(key)
        if value is not None:
            if not isinstance(value, dict):
                raise ValueError(f"Saved PRD workflow field is invalid: {key}")
            state[key] = model_type.model_validate(value)
    findings = state.get("lineage_findings")
    if findings is not None:
        if not isinstance(findings, list):
            raise ValueError("Saved PRD workflow field is invalid: lineage_findings")
        state["lineage_findings"] = [
            SemanticVerificationFinding.model_validate(item) for item in findings
        ]
    return state
