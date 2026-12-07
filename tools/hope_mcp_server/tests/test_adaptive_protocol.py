from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

from hope_mcp_server import agent_evaluation
from hope_mcp_server import adaptive_protocol
from hope_mcp_server.adaptive_protocol import (
    hope_adaptive_study_status,
    hope_evaluate_adaptive_study,
)


def _publish_state(workspace: Path, study_id: str) -> None:
    state = {
        "artifact_type": "HOPE.adaptive_study_state",
        "schema_version": 1,
        "study_id": study_id,
        "stage": "REALIZATION_SELECTED",
        "terminal_status": "ACCEPTED",
        "iteration": 2,
        "attempts": [
            {
                "artifacts": {
                    "gtep": {"build_zones": ["BGE"]},
                    "pcm": {"affected_zones": ["PEPCO"]},
                },
                "verification": {"accepted": False, "accepted_variants": []},
                "revision": {
                    "status": "approved",
                    "revision_type": "candidate_zone_eligibility",
                    "request": {
                        "changes": {"allowed_generation_candidate_zones": ["PEPCO"]}
                    },
                },
            },
            {
                "artifacts": {
                    "pcm": {
                        "findings": [
                            {
                                "Variant": "least_cost",
                                "Accepted": True,
                                "LoadSheddingMWh": 0.0,
                            }
                        ]
                    }
                },
                "verification": {
                    "accepted": True,
                    "accepted_variants": ["least_cost"],
                },
                "selection": {"selected_variant": "least_cost"},
            },
        ],
    }
    workspace.mkdir(parents=True)
    state_path = workspace / "adaptive_study_state.yml"
    state_path.write_text(yaml.safe_dump(state, sort_keys=False), encoding="utf-8")
    manifest = {
        "artifact_type": "HOPE.adaptive_study_manifest",
        "schema_version": 1,
        "study_id": study_id,
        "state_sha256": hashlib.sha256(state_path.read_bytes()).hexdigest(),
    }
    (workspace / "manifest.yml").write_text(
        yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8"
    )


class AdaptiveProtocolTests(unittest.TestCase):
    def test_study_lock_blocks_a_second_server_process(self) -> None:
        study_id = "adaptive-lock-r01"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with mock.patch.dict(
                os.environ,
                {"HOPE_ADAPTIVE_STUDIES_ROOT": str(root)},
            ):
                lock_path = adaptive_protocol._lock_path(study_id)
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                # A separate handle stands in for another MCP server process.
                with open(lock_path, "a+b") as other_server:
                    self.assertTrue(adaptive_protocol._try_lock_file(other_server))
                    try:
                        with self.assertRaises(adaptive_protocol.AdaptiveStudyBusy):
                            with adaptive_protocol._study_guard(
                                study_id, timeout_seconds=0.3
                            ):
                                pass
                        with (
                            mock.patch.object(
                                adaptive_protocol,
                                "hope_adaptive_study_status",
                                return_value={"ok": True, "run_status": "published"},
                            ),
                            mock.patch.object(
                                adaptive_protocol,
                                "ADAPTIVE_FILE_LOCK_TIMEOUT_SECONDS",
                                0.3,
                            ),
                            mock.patch.object(adaptive_protocol, "_run_cli") as run_cli,
                        ):
                            result = adaptive_protocol._transition(
                                study_id, "start-child"
                            )
                        self.assertFalse(result["ok"])
                        self.assertEqual(result["error_type"], "adaptive_study_busy")
                        run_cli.assert_not_called()
                    finally:
                        adaptive_protocol._unlock_file(other_server)

                # Once released, the same study can be locked again.
                with adaptive_protocol._study_guard(study_id, timeout_seconds=0.3):
                    pass

    def test_background_job_keeps_logging_after_launcher_exits(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            log_path = root / "logs" / "iteration-01-worker.log"
            subprocess.run(
                [
                    sys.executable, "-c",
                    "import sys; from pathlib import Path; "
                    "from hope_mcp_server import core; "
                    "core._launch_job([sys.executable, '-u', '-c', sys.argv[3]], "
                    "Path(sys.argv[1]), log_path=Path(sys.argv[2]))",
                    str(root), str(log_path),
                    "import sys, time; from pathlib import Path\n"
                    "deadline = time.monotonic() + 10\n"
                    "while not Path('launcher-exited').is_file() and time.monotonic() < deadline:\n"
                    "    time.sleep(0.05)\n"
                    "assert Path('launcher-exited').is_file()\n"
                    "print('solve started'); print('solver warning', file=sys.stderr)",
                ],
                check=True,
                timeout=30,
                capture_output=True,
            )
            (root / "launcher-exited").touch()
            deadline = time.monotonic() + 10
            text = ""
            while time.monotonic() < deadline:
                text = log_path.read_text(encoding="utf-8") if log_path.is_file() else ""
                if "solve started" in text and "solver warning" in text:
                    break
                time.sleep(0.05)
            self.assertIn("solve started", text)
            self.assertIn("solver warning", text)

    def test_status_reads_last_manifest_commit_during_worker_publication(self) -> None:
        study_id = "adaptive-publication-r01"
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(
            os.environ, {"HOPE_ADAPTIVE_STUDIES_ROOT": temporary}
        ):
            workspace = Path(temporary) / study_id
            _publish_state(workspace, study_id)
            current = workspace / "adaptive_study_state.yml"
            original = current.read_bytes()
            (workspace / ".adaptive_state_previous.yml").write_bytes(original)
            current.write_text("uncommitted: true\n", encoding="utf-8")
            status = adaptive_protocol.hope_adaptive_study_status(study_id)
            self.assertTrue(status["ok"])
            self.assertEqual(status["stage"], "realization_selected")

    def test_concurrent_servers_preserve_both_trace_events(self) -> None:
        study_id = "adaptive-trace-concurrency"
        script = """
import sys
import time
from hope_mcp_server import adaptive_protocol as ap
from hope_mcp_server import agent_evaluation as ae

write = ae._write_yaml_atomic
def delayed_write(path, data):
    time.sleep(0.3)
    write(path, data)
ae._write_yaml_atomic = delayed_write
study_id, operation = sys.argv[1:]
result = ap.record_adaptive_agent_tool_event(
    study_id=study_id, operation=operation, role="observer", agent_label=None,
    arguments={}, result={"ok": True}, started_at_unix=time.time(),
)
assert result["ok"], result
"""
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(
            os.environ, {"HOPE_ADAPTIVE_STUDIES_ROOT": temporary}
        ):
            workspace = Path(temporary) / study_id
            _publish_state(workspace, study_id)
            with (
                subprocess.Popen([sys.executable, "-c", script, study_id, "first"]) as first,
                subprocess.Popen([sys.executable, "-c", script, study_id, "second"]) as second,
            ):
                self.assertEqual(first.wait(timeout=10), 0)
                self.assertEqual(second.wait(timeout=10), 0)
            trace = yaml.safe_load((workspace / "agent_trace.yml").read_bytes())
            self.assertEqual({event["operation"] for event in trace["events"]}, {"first", "second"})
            self.assertEqual(agent_evaluation._verify_trace(trace, study_id), (True, []))

    def test_transition_checks_running_protocol_under_study_lock(self) -> None:
        study_id = "adaptive-transition-race"
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(
            os.environ, {"HOPE_ADAPTIVE_STUDIES_ROOT": temporary}
        ):
            workspace = Path(temporary) / study_id
            _publish_state(workspace, study_id)
            (workspace / "protocol.yml").write_text(
                "run_status: RUNNING\nprocess_pid: 123\n", encoding="utf-8"
            )
            with (
                mock.patch.object(adaptive_protocol, "_process_is_alive", return_value=True),
                mock.patch.object(adaptive_protocol, "_run_cli") as run_cli,
            ):
                result = adaptive_protocol._transition(study_id, "select")
            self.assertEqual(result["error_type"], "adaptive_iteration_running")
            run_cli.assert_not_called()

    def test_legacy_storage_evidence_uses_verified_variant_allocations(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "realization_allocations.csv"
            data = (
                b"Variant,ResourceKind,AllocatedMW,AllocatedMWh\n"
                b"least_cost,storage,250,1000\n"
                b"least_cost,storage,250,1000\n"
                b"grid_ready,storage,100,400\n"
                b"least_cost,generation,500,0\n"
            )
            path.write_bytes(data)
            attempt = {"artifacts": {
                "pcm": {"findings": [
                    {"Variant": "least_cost", "NewStorageDischargeMWh": 42.0},
                    {"Variant": "grid_ready"},
                ]},
                "realization": {"allocations_path": str(path), "ensemble_manifest": {
                    "files": {path.name: hashlib.sha256(data).hexdigest()},
                }},
            }}
            findings = adaptive_protocol._adaptive_evidence_summary(attempt)["pcm"]["variant_outcomes"]
            self.assertEqual(findings[0]["new_storage_power_mw"], 500.0)
            self.assertEqual(findings[0]["new_storage_energy_mwh"], 2000.0)
            self.assertEqual(findings[0]["new_storage_discharge_mwh"], 42.0)
            self.assertEqual(findings[1]["new_storage_power_mw"], 100.0)
            path.write_bytes(data + b"least_cost,storage,999,999\n")
            findings = adaptive_protocol._adaptive_evidence_summary(attempt)["pcm"]["variant_outcomes"]
            self.assertIsNone(findings[0]["new_storage_power_mw"])

    def test_registered_operational_flexibility_profile_has_durable_inputs(self) -> None:
        profile = adaptive_protocol.ADAPTIVE_PROFILES[
            "md-operational-flexibility-v1"
        ]
        repo_root = adaptive_protocol.get_repo_root()
        self.assertTrue((repo_root / profile["spec_path"]).is_file())
        self.assertTrue((repo_root / profile["worker_path"]).is_file())
        self.assertEqual(
            profile["task_id"], "md-operational-flexibility-adaptive-v1"
        )

    def test_successful_done_job_maps_to_published_run_status(self) -> None:
        study_id = "adaptive-done-status-r01"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / study_id
            iteration = workspace / "iterations" / "01"
            iteration.mkdir(parents=True)
            (iteration / "manifest.yml").write_text(
                yaml.safe_dump({"status": "PUBLISHED"}), encoding="utf-8"
            )
            protocol = {
                "run_status": "RUNNING",
                "running_iteration": 1,
                "job_id": "job-done",
            }

            with (
                mock.patch.dict(
                    os.environ,
                    {"HOPE_ADAPTIVE_STUDIES_ROOT": str(root)},
                ),
                mock.patch.object(adaptive_protocol, "_jobs", {"job-done": object()}),
                mock.patch.object(
                    adaptive_protocol,
                    "hope_job_status",
                    return_value={"status": "done", "exit_code": 0},
                ),
            ):
                result = adaptive_protocol._refresh_adaptive_run(study_id, protocol)

            self.assertEqual(result["run_status"], "PUBLISHED")
            self.assertEqual(result["last_job"]["status"], "done")

    def test_published_manifest_repairs_legacy_failed_run_status(self) -> None:
        study_id = "adaptive-repair-status-r01"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / study_id
            iteration = workspace / "iterations" / "01"
            iteration.mkdir(parents=True)
            (iteration / "manifest.yml").write_text(
                yaml.safe_dump({"status": "PUBLISHED"}), encoding="utf-8"
            )
            protocol = {
                "run_status": "FAILED",
                "running_iteration": 1,
                "job_id": "legacy-job",
            }

            with mock.patch.dict(
                os.environ,
                {"HOPE_ADAPTIVE_STUDIES_ROOT": str(root)},
            ):
                result = adaptive_protocol._refresh_adaptive_run(study_id, protocol)

            self.assertEqual(result["run_status"], "PUBLISHED")
            persisted = yaml.safe_load((workspace / "protocol.yml").read_text())
            self.assertEqual(persisted["run_status"], "PUBLISHED")

    def test_verified_status_returns_decision_relevant_evidence(self) -> None:
        study_id = "adaptive-evidence-r01"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / study_id
            state = {
                "artifact_type": "HOPE.adaptive_study_state",
                "schema_version": 1,
                "study_id": study_id,
                "stage": "VERIFIED",
                "terminal_status": "ACTIVE",
                "iteration": 1,
                "attempts": [
                    {
                        "artifacts": {
                            "gtep": {
                                "build_zones": ["BGE"],
                                "resource_types": ["NGCC"],
                                "new_generation_mw": 1674.3,
                            },
                            "realization": {
                                "variants": ["least_cost", "grid_ready"]
                            },
                            "pcm": {
                                "affected_zones": ["PEPCO"],
                                "maximum_hourly_shortfall_mw": 931.0,
                                "findings": [
                                    {
                                        "Variant": "least_cost",
                                        "Accepted": False,
                                        "Classification": "ACCEPTANCE_FAILED",
                                        "LoadSheddingMWh": 11596.5,
                                        "NewStoragePowerMW": 1000.0,
                                        "NewStorageEnergyMWh": 4000.0,
                                        "NewStorageChargeMWh": 26643.2,
                                        "NewStorageDischargeMWh": 23978.9,
                                    }
                                ],
                            },
                        },
                        "verification": {
                            "accepted": False,
                            "accepted_count": 0,
                            "member_count": 2,
                            "accepted_variants": [],
                            "failed_variants": ["least_cost", "grid_ready"],
                            "ensemble_policy": "any",
                        },
                    }
                ],
            }
            workspace.mkdir(parents=True)
            state_path = workspace / "adaptive_study_state.yml"
            state_path.write_text(
                yaml.safe_dump(state, sort_keys=False), encoding="utf-8"
            )
            (workspace / "manifest.yml").write_text(
                yaml.safe_dump(
                    {
                        "artifact_type": "HOPE.adaptive_study_manifest",
                        "schema_version": 1,
                        "study_id": study_id,
                        "state_sha256": hashlib.sha256(state_path.read_bytes()).hexdigest(),
                    },
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
            (workspace / "protocol.yml").write_text(
                yaml.safe_dump(
                    {
                        "task_id": "md-compact-energy-thermal-adaptive-v1",
                        "run_status": "PUBLISHED",
                    },
                    sort_keys=False,
                ),
                encoding="utf-8",
            )

            with mock.patch.dict(
                os.environ,
                {"HOPE_ADAPTIVE_STUDIES_ROOT": str(root)},
            ):
                result = hope_adaptive_study_status(study_id)

            self.assertTrue(result["ok"])
            self.assertEqual(result["evidence"]["planning"]["build_zones"], ["BGE"])
            self.assertEqual(result["evidence"]["pcm"]["affected_zones"], ["PEPCO"])
            self.assertFalse(result["evidence"]["ensemble"]["accepted"])
            self.assertEqual(
                result["evidence"]["pcm"]["variant_outcomes"][0]["variant"],
                "least_cost",
            )
            self.assertIn("evidence.diagnosis", result["next_action"])
            outcome = result["evidence"]["pcm"]["variant_outcomes"][0]
            self.assertEqual(outcome["new_storage_power_mw"], 1000.0)
            self.assertEqual(outcome["new_storage_energy_mwh"], 4000.0)
            self.assertEqual(outcome["new_storage_charge_mwh"], 26643.2)
            self.assertEqual(outcome["new_storage_discharge_mwh"], 23978.9)

    def test_adaptive_evaluator_separates_model_and_agent_checks(self) -> None:
        study_id = "adaptive-evaluator-r01"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / study_id
            _publish_state(workspace, study_id)
            operations = [
                ("hope_prepare_adaptive_study", "coordinator", {}),
                ("hope_launch_adaptive_iteration", "executor", {}),
                ("hope_wait_adaptive_study", "observer", {}),
                (
                    "hope_request_adaptive_revision",
                    "diagnostic-agent",
                    {"revision_type": "candidate_zone_eligibility"},
                ),
                (
                    "hope_record_adaptive_revision_decision",
                    "human-approver",
                    {"decision": "approved", "approver": "human-reviewer"},
                ),
                ("hope_start_adaptive_child_iteration", "coordinator", {}),
                ("hope_launch_adaptive_iteration", "executor", {}),
                ("hope_wait_adaptive_study", "observer", {}),
                (
                    "hope_select_adaptive_realization",
                    "selection-agent",
                    {"variant": "least_cost"},
                ),
            ]
            started = time.time()
            for index, (operation, role, arguments) in enumerate(operations):
                agent_evaluation.append_tool_event(
                    workspace,
                    study_id=study_id,
                    operation=operation,
                    role=role,
                    agent_label=role,
                    arguments={"study_id": study_id, **arguments},
                    result={"ok": True, "study_id": study_id},
                    started_at_unix=started + index,
                    completed_at_unix=started + index + 0.1,
                )

            with mock.patch.dict(
                os.environ,
                {"HOPE_ADAPTIVE_STUDIES_ROOT": str(root)},
            ):
                result = hope_evaluate_adaptive_study(study_id)

            self.assertTrue(result["ok"])
            self.assertTrue(result["model_passed"])
            self.assertTrue(result["agent_passed"])
            self.assertEqual(result["selected_variant"], "least_cost")
            self.assertEqual(result["metrics"]["active_tool_calls"], 7)
            self.assertTrue(Path(result["evaluation_report_path"]).is_file())

    def test_operational_flexibility_evaluator_checks_storage_feedback(self) -> None:
        study_id = "adaptive-flexibility-evaluator-r01"
        fixed = [
            "planning_reserve_margin",
            "voll_usd_per_mwh",
            "load_multiplier",
            "maryland_rps_fraction",
            "allowed_generation_candidate_zones",
            "allowed_generation_candidate_types",
            "transmission_candidates_enabled",
            "maximum_load_shedding_mwh",
            "maximum_reserve_shortage_mwh",
            "storage_duration_hours",
        ]
        state = {
            "artifact_type": "HOPE.adaptive_study_state",
            "schema_version": 1,
            "study_id": study_id,
            "stage": "REALIZATION_SELECTED",
            "terminal_status": "ACCEPTED",
            "iteration": 2,
            "attempts": [
                {
                    "artifacts": {
                        "gtep": {"build_zones": ["PEPCO"]},
                        "pcm": {"affected_zones": ["PEPCO"]},
                    },
                    "verification": {"accepted": False, "accepted_variants": []},
                    "diagnosis_v2": {
                        "classification": "OPERATIONAL_FLEXIBILITY_DEFICIT"
                    },
                    "revision": {
                        "status": "approved",
                        "revision_type": "assumption_change",
                        "request": {
                            "changes": {"storage_candidates_enabled": True},
                            "unchanged_controls": fixed,
                        },
                    },
                },
                {
                    "artifacts": {
                        "gtep": {
                            "new_storage_mw": 1000.0,
                            "new_storage_mwh": 4000.0,
                        },
                        "pcm": {
                            "findings": [
                                {
                                    "Variant": "least_cost",
                                    "Accepted": True,
                                    "LoadSheddingMWh": 0.0,
                                    "NewStorageDischargeMWh": 23978.9,
                                }
                            ]
                        },
                    },
                    "verification": {
                        "accepted": True,
                        "accepted_variants": ["least_cost"],
                    },
                    "selection": {"selected_variant": "least_cost"},
                },
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / study_id
            workspace.mkdir(parents=True)
            state_path = workspace / "adaptive_study_state.yml"
            state_path.write_text(
                yaml.safe_dump(state, sort_keys=False), encoding="utf-8"
            )
            (workspace / "manifest.yml").write_text(
                yaml.safe_dump(
                    {
                        "study_id": study_id,
                        "state_sha256": hashlib.sha256(
                            state_path.read_bytes()
                        ).hexdigest(),
                    },
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
            (workspace / "protocol.yml").write_text(
                yaml.safe_dump(
                    {
                        "study_profile": "md-operational-flexibility-v1",
                        "task_id": "md-operational-flexibility-adaptive-v1",
                    },
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
            operations = [
                ("hope_prepare_adaptive_study", "coordinator", {}),
                ("hope_launch_adaptive_iteration", "executor", {}),
                (
                    "hope_request_adaptive_revision",
                    "diagnostic-agent",
                    {"revision_type": "assumption_change"},
                ),
                (
                    "hope_record_adaptive_revision_decision",
                    "human-approver",
                    {"decision": "approved"},
                ),
                ("hope_start_adaptive_child_iteration", "coordinator", {}),
                ("hope_launch_adaptive_iteration", "executor", {}),
                (
                    "hope_select_adaptive_realization",
                    "selection-agent",
                    {"variant": "least_cost"},
                ),
            ]
            started = time.time()
            for index, (operation, role, arguments) in enumerate(operations):
                agent_evaluation.append_tool_event(
                    workspace,
                    study_id=study_id,
                    operation=operation,
                    role=role,
                    agent_label=role,
                    arguments={"study_id": study_id, **arguments},
                    result={"ok": True, "study_id": study_id},
                    started_at_unix=started + index,
                    completed_at_unix=started + index + 0.1,
                )
            with mock.patch.dict(
                os.environ, {"HOPE_ADAPTIVE_STUDIES_ROOT": str(root)}
            ):
                result = hope_evaluate_adaptive_study(study_id)

            self.assertTrue(result["model_passed"])
            self.assertTrue(result["agent_passed"])
            self.assertEqual(
                result["task_id"], "md-operational-flexibility-adaptive-v1"
            )
            self.assertTrue(
                result["model_checks"]["selected_variant_uses_storage"]
            )


if __name__ == "__main__":
    unittest.main()
