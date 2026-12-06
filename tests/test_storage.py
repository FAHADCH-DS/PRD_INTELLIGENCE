from prd_intelligence.models import (
    AnalystReport,
    EngineeringOutput,
    SemanticFindingType,
    SemanticVerificationFinding,
    ValidationResult,
)
from prd_intelligence.storage import RunStore


def test_run_store_uses_configured_data_directory(monkeypatch, tmp_path):
    data_dir = tmp_path / "persistent"
    monkeypatch.setenv("PRD_INTELLIGENCE_DATA_DIR", str(data_dir))

    store = RunStore()

    assert store.path == data_dir / "runs.sqlite3"
    assert store.path.exists()


def test_run_store_persists_typed_agent_outputs_and_status(tmp_path):
    database_path = tmp_path / "runs.sqlite3"
    store = RunStore(database_path)
    report = AnalystReport(issues=[])
    output = EngineeringOutput(
        final_prd="# Draft",
        requirements=[],
        requirement_dispositions=[],
    )
    validation = ValidationResult(
        passed=False,
        score=85,
        unresolved_tbcs=["Confirm the retention period."],
    )
    run_id = store.create_run(
        "source.pdf",
        {
            "original_prd": "Store data.",
            "analyst_report": report,
            "engineer_output": output,
            "validator_result": validation,
        },
    )
    store.save_checkpoint(
        run_id,
        {
            "original_prd": "Store data.",
            "analyst_report": report,
            "engineer_output": output,
            "validator_result": validation,
            "clarification_answers": [
                {
                    "question_id": "Q-001-001",
                    "answer": None,
                    "skipped": True,
                }
            ],
        },
        next_stage="human",
        status="running",
    )

    reopened = RunStore(database_path)
    saved = reopened.get_run(run_id)

    assert saved is not None
    assert saved.status == "running"
    assert saved.next_stage == "human"
    assert saved.state["analyst_report"] == report
    assert saved.state["engineer_output"] == output
    assert saved.state["validator_result"] == validation
    assert saved.state["clarification_answers"] == [
        {"question_id": "Q-001-001", "answer": None, "skipped": True}
    ]
    assert [run.run_id for run in reopened.list_resumable_runs()] == [run_id]

    reopened.save_report(run_id, {"status": "complete"})
    assert reopened.list_resumable_runs() == []
    assert reopened.get_run(run_id).report == {"status": "complete"}


def test_run_store_round_trips_semantic_findings_in_workflow_state(tmp_path):
    store = RunStore(tmp_path / "runs.sqlite3")
    finding = SemanticVerificationFinding(
        finding_type=SemanticFindingType.MEANING_CHANGED,
        source_requirement_id="ORIG-REQ-001",
        refined_requirement_ids=["REQ-001"],
        evidence="The refined requirement changes the source actor.",
        required_correction="Restore the original actor.",
    )
    run_id = store.create_run("source.pdf", {"original_prd": "Source"})

    store.save_checkpoint(
        run_id,
        {
            "original_prd": "Source",
            "lineage_findings": [finding],
            "metadata": {"findings": (finding,)},
        },
        next_stage="validator",
    )

    saved = RunStore(store.path).get_run(run_id)

    assert saved is not None
    assert saved.next_stage == "validator"
    assert saved.state["lineage_findings"] == [finding]
    assert saved.state["metadata"]["findings"] == [finding.model_dump(mode="json")]


def test_run_store_lists_failed_runs_for_retry(tmp_path):
    store = RunStore(tmp_path / "runs.sqlite3")
    run_id = store.create_run("source.pdf", {"original_prd": "Source"})

    store.save_checkpoint(
        run_id,
        {"original_prd": "Source", "last_error": "Model output was invalid."},
        next_stage="engineer",
        status="failed",
    )

    saved_runs = RunStore(store.path).list_resumable_runs()

    assert [run.run_id for run in saved_runs] == [run_id]
    assert saved_runs[0].status == "failed"
    assert saved_runs[0].next_stage == "engineer"
    assert saved_runs[0].state["last_error"] == "Model output was invalid."
