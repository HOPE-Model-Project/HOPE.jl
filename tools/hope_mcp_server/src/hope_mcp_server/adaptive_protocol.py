from __future__ import annotations

import csv
import hashlib
import io
import math
import os
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any, Callable

import yaml

from . import agent_evaluation
from .core import (
    _jobs,
    _launch_job,
    _normalize_agent_label,
    _process_is_alive,
    _write_yaml_atomic,
    error_result,
    get_repo_root,
    hope_job_status,
    normalize_holistic_request_id,
    read_yaml,
    success_result,
    validate_julia_command,
)

ADAPTIVE_TASK_ID = "md-compact-energy-thermal-adaptive-v1"
ADAPTIVE_SPEC_RELATIVE_PATH = (
    Path("configs")
    / "adaptive_studies"
    / "md_compact_energy_thermal_feedback_loop_v1.yml"
)
ADAPTIVE_CLI_RELATIVE_PATH = Path("tools") / "repo_utils" / "adaptive_study_cli.jl"
ADAPTIVE_WORKER_RELATIVE_PATH = (
    Path("tools") / "repo_utils" / "run_adaptive_thermal_iteration.jl"
)
ADAPTIVE_DEFAULT_PROFILE = "md-spatial-thermal-v1"
ADAPTIVE_PROFILES = {
    ADAPTIVE_DEFAULT_PROFILE: {
        "task_id": ADAPTIVE_TASK_ID,
        "spec_path": ADAPTIVE_SPEC_RELATIVE_PATH,
        "worker_path": ADAPTIVE_WORKER_RELATIVE_PATH,
    },
    "md-operational-flexibility-v1": {
        "task_id": "md-operational-flexibility-adaptive-v1",
        "spec_path": Path("configs")
        / "adaptive_studies"
        / "md_operational_flexibility_feedback_loop_v1.yml",
        "worker_path": Path("tools")
        / "repo_utils"
        / "run_adaptive_operational_flexibility_iteration.jl",
    },
}
# A caller can check status after a competing call releases the study lock.
ADAPTIVE_FILE_LOCK_TIMEOUT_SECONDS = 5.0


def adaptive_studies_root(repo_root: Path) -> Path:
    configured = os.environ.get("HOPE_ADAPTIVE_STUDIES_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    return (repo_root / "artifacts" / "adaptive_agent_studies").resolve()


def _workspace(study_id: str) -> Path:
    return adaptive_studies_root(get_repo_root()) / study_id


def _state_path(study_id: str) -> Path:
    return _workspace(study_id) / "adaptive_study_state.yml"


def _protocol_path(study_id: str) -> Path:
    return _workspace(study_id) / "protocol.yml"


def _lock_path(study_id: str) -> Path:
    # Kept beside, not inside, the workspace so preparation can lock a study whose
    # workspace does not exist yet.
    return adaptive_studies_root(get_repo_root()) / f".{study_id}.lock"


def _try_lock_file(handle: Any) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock_file(handle: Any) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


class AdaptiveStudyBusy(RuntimeError):
    """Another HOPE MCP server process holds the study lock."""


@contextmanager
def _study_guard(
    study_id: str,
    *,
    timeout_seconds: float | None = None,
) -> Iterator[None]:
    """Serialize adaptive state changes across threads and server processes.

    Codex, Claude Desktop, and other MCP clients each start their own stdio server,
    so the in-process lock alone cannot stop two servers from transitioning or
    launching the same study at once. An OS-level lock file closes that gap.
    """
    timeout = (
        ADAPTIVE_FILE_LOCK_TIMEOUT_SECONDS
        if timeout_seconds is None
        else max(0.0, float(timeout_seconds))
    )
    path = _lock_path(study_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as handle:
        deadline = time.monotonic() + timeout
        while not _try_lock_file(handle):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AdaptiveStudyBusy(
                    f"Adaptive study '{study_id}' is locked by another HOPE server."
                )
            time.sleep(min(0.2, remaining))
        try:
            yield
        finally:
            _unlock_file(handle)


def _busy_safe(function: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Return a structured error instead of raising when a study stays locked."""

    @wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return function(*args, **kwargs)
        except AdaptiveStudyBusy as exc:
            study_id = kwargs.get("study_id", args[0] if args else None)
            return error_result(
                "adaptive_study_busy",
                str(exc),
                study_id=study_id,
                hint=(
                    "Another MCP client is changing this study. Call "
                    "hope_adaptive_study_status, then retry."
                ),
            )

    return wrapper


def _normalize_study_id(study_id: str | None) -> tuple[str | None, dict[str, Any] | None]:
    return normalize_holistic_request_id(study_id)


def _read_state(study_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    path = _state_path(study_id)
    if not path.parent.is_dir():
        return None, error_result(
            "adaptive_study_not_found",
            f"No adaptive study found with study_id '{study_id}'.",
            study_id=study_id,
        )
    try:
        manifest_path = path.parent / "manifest.yml"
        previous_path = path.parent / ".adaptive_state_previous.yml"
        # The background worker publishes outside Python's lock. Its manifest
        # commits exactly one of these two files, including during an update.
        for _ in range(2):
            manifest = read_yaml(manifest_path)
            for candidate in (path, previous_path):
                try:
                    payload = candidate.read_bytes()
                except FileNotFoundError:
                    continue
                if hashlib.sha256(payload).hexdigest() == manifest.get("state_sha256"):
                    state = yaml.safe_load(payload)
                    if not isinstance(state, dict):
                        raise ValueError("Expected an adaptive study state mapping.")
                    break
            else:
                continue
            break
        else:
            return None, error_result(
                "adaptive_state_hash_mismatch",
                "The adaptive state does not match its published manifest.",
                study_id=study_id,
            )
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return None, error_result(
            "invalid_adaptive_study",
            str(exc),
            study_id=study_id,
        )
    if state.get("study_id") != study_id:
        return None, error_result(
            "adaptive_study_id_mismatch",
            "The adaptive state study_id does not match its workspace.",
            study_id=study_id,
        )
    return state, None


def _read_protocol(study_id: str) -> dict[str, Any]:
    path = _protocol_path(study_id)
    return read_yaml(path) if path.is_file() else {}


def _write_protocol(study_id: str, protocol: dict[str, Any]) -> None:
    protocol["updated_at_unix"] = time.time()
    _write_yaml_atomic(_protocol_path(study_id), protocol)


def _julia_command(script: Path, *args: str) -> tuple[list[str] | None, dict[str, Any] | None]:
    repo_root = get_repo_root()
    julia, error = validate_julia_command(repo_root)
    if error is not None:
        return None, error
    assert julia is not None
    if not script.is_file():
        return None, error_result(
            "adaptive_runner_unavailable",
            f"Adaptive Julia entrypoint not found: {script}",
        )
    return [
        julia,
        "--startup-file=no",
        f"--project={repo_root}",
        str(script),
        *args,
    ], None


def _run_cli(
    command_name: str,
    study_id: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    repo_root = get_repo_root()
    workspace = _workspace(study_id)
    cli = repo_root / ADAPTIVE_CLI_RELATIVE_PATH
    payload_path: Path | None = None
    arguments = [command_name, str(workspace)]
    try:
        if payload is not None:
            workspace.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                suffix=".yml",
                prefix=f".{study_id}-{command_name}-",
                dir=workspace.parent,
                delete=False,
            ) as handle:
                yaml.safe_dump(payload, handle, sort_keys=False)
                payload_path = Path(handle.name)
            arguments.append(str(payload_path))
        command, error = _julia_command(cli, *arguments)
        if error is not None:
            return error
        assert command is not None
        completed = subprocess.run(
            command,
            cwd=repo_root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if completed.returncode != 0:
            return error_result(
                "adaptive_transition_failed",
                completed.stderr.strip() or "The adaptive state transition failed.",
                study_id=study_id,
                command_name=command_name,
                stdout=completed.stdout.strip(),
            )
        return success_result(stdout=completed.stdout.strip())
    except subprocess.TimeoutExpired:
        return error_result(
            "adaptive_transition_timeout",
            "The adaptive state transition exceeded 120 seconds.",
            study_id=study_id,
            command_name=command_name,
        )
    finally:
        if payload_path is not None:
            try:
                payload_path.unlink()
            except OSError:
                pass


def _legacy_variant_storage(
    realization: dict[str, Any], variants: set[str]
) -> dict[str, tuple[float, float]]:
    """Recover placement totals from the published allocation CSV in older runs."""
    manifest = realization.get("ensemble_manifest")
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        return {}
    filename = "realization_allocations.csv"
    expected_hash = manifest["files"].get(filename)
    if not expected_hash or not realization.get("allocations_path"):
        return {}
    try:
        data = Path(realization["allocations_path"]).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected_hash:
            return {}
        rows = csv.DictReader(io.StringIO(data.decode("utf-8-sig")))
        columns = set(rows.fieldnames or [])
        kind = "ResourceKind" if "ResourceKind" in columns else "Resource_Kind"
        if not {"Variant", kind, "AllocatedMW", "AllocatedMWh"} <= columns:
            return {}
        totals = dict.fromkeys(variants, (0.0, 0.0))
        for row in rows:
            variant = row["Variant"]
            if variant in totals and row[kind].strip().lower() == "storage":
                mw = float(row["AllocatedMW"])
                mwh = float(row["AllocatedMWh"])
                if not all(math.isfinite(value) and value >= 0 for value in (mw, mwh)):
                    return {}
                previous_mw, previous_mwh = totals[variant]
                totals[variant] = (previous_mw + mw, previous_mwh + mwh)
        return totals
    except (OSError, ValueError, TypeError, AttributeError, csv.Error):
        return {}


def _adaptive_evidence_summary(attempt: dict[str, Any]) -> dict[str, Any]:
    """Return compact, decision-relevant evidence from the verified state."""
    artifacts = attempt.get("artifacts", {})
    if not isinstance(artifacts, dict):
        artifacts = {}
    gtep = artifacts.get("gtep", {})
    if not isinstance(gtep, dict):
        gtep = {}
    realization = artifacts.get("realization", {})
    if not isinstance(realization, dict):
        realization = {}
    pcm = artifacts.get("pcm", {})
    if not isinstance(pcm, dict):
        pcm = {}
    verification = attempt.get("verification", {})
    if not isinstance(verification, dict):
        verification = {}

    variant_outcomes: list[dict[str, Any]] = []
    raw_findings = pcm.get("findings", [])
    findings = [
        row for row in raw_findings if isinstance(row, dict)
    ] if isinstance(raw_findings, list) else []
    missing_storage = {
        row["Variant"]
        for row in findings
        if isinstance(row.get("Variant"), str)
        and (row.get("NewStoragePowerMW") is None or row.get("NewStorageEnergyMWh") is None)
    }
    legacy_storage = (
        _legacy_variant_storage(realization, missing_storage) if missing_storage else {}
    )
    for finding in findings:
        variant = finding.get("Variant")
        if not isinstance(variant, str):
            continue
        mw, mwh = legacy_storage.get(variant, (None, None))
        recorded_mw = finding.get("NewStoragePowerMW")
        recorded_mwh = finding.get("NewStorageEnergyMWh")
        variant_outcomes.append(
            {
                "variant": variant,
                "accepted": finding.get("Accepted"),
                "classification": finding.get("Classification"),
                "reason": finding.get("Reason"),
                "load_shedding_mwh": finding.get("LoadSheddingMWh"),
                "new_generation_dispatch_mwh": finding.get(
                    "NewGenerationDispatchMWh"
                ),
                "new_storage_power_mw": mw if recorded_mw is None else recorded_mw,
                "new_storage_energy_mwh": mwh if recorded_mwh is None else recorded_mwh,
                "new_storage_charge_mwh": finding.get("NewStorageChargeMWh"),
                "new_storage_discharge_mwh": finding.get("NewStorageDischargeMWh"),
                "objective_value": finding.get("ObjectiveValue"),
                "termination_status": finding.get("TerminationStatus"),
                "primal_status": finding.get("PrimalStatus"),
            }
        )

    evidence_v2 = attempt.get("evidence_v2", {})
    if not isinstance(evidence_v2, dict):
        evidence_v2 = {}
    diagnosis_v2 = attempt.get("diagnosis_v2", {})
    if not isinstance(diagnosis_v2, dict):
        diagnosis_v2 = {}

    return {
        "planning": {
            "build_zones": gtep.get("build_zones", []),
            "resource_types": gtep.get("resource_types", []),
            "new_generation_mw": gtep.get("new_generation_mw"),
            "project_count": gtep.get("project_count"),
            "termination_status": gtep.get("termination_status"),
            "capacity_plan_path": gtep.get("capacity_plan_path"),
            "planning_result_path": gtep.get("planning_result_path"),
            "storage_power_mw": gtep.get("new_storage_mw"),
            "storage_energy_mwh": gtep.get("new_storage_mwh"),
            "storage_build_zones": gtep.get("storage_build_zones", []),
            "storage_project_count": gtep.get("storage_project_count"),
        },
        "realization": {
            "variants": realization.get("variants", []),
            "allocations_path": realization.get("allocations_path"),
            "screening_path": realization.get("screening_path"),
            "placed_storage_mw": realization.get("placed_storage_mw"),
            "placed_storage_mwh": realization.get("placed_storage_mwh"),
            "unplaced_storage_mw": realization.get("unplaced_storage_mw"),
            "unplaced_storage_mwh": realization.get("unplaced_storage_mwh"),
        },
        "pcm": {
            "affected_zones": pcm.get("affected_zones", []),
            "load_shedding_mwh_min": pcm.get("load_shedding_mwh_min"),
            "load_shedding_mwh_max": pcm.get("load_shedding_mwh_max"),
            "maximum_hourly_shortfall_mw": pcm.get(
                "maximum_hourly_shortfall_mw"
            ),
            "load_shedding_hours": pcm.get("load_shedding_hours"),
            "variant_outcomes": variant_outcomes,
            "findings_path": pcm.get("findings_path"),
            "storage_dispatch_mwh_min": pcm.get("storage_dispatch_mwh_min"),
            "storage_dispatch_mwh_max": pcm.get("storage_dispatch_mwh_max"),
            "flexibility": pcm.get("flexibility", {}),
        },
        "ensemble": {
            "accepted": verification.get("accepted"),
            "accepted_count": verification.get("accepted_count"),
            "member_count": verification.get("member_count"),
            "accepted_variants": verification.get("accepted_variants", []),
            "failed_variants": verification.get("failed_variants", []),
            "ensemble_policy": verification.get("ensemble_policy"),
        },
        "diagnosis": diagnosis_v2,
        "contract_v2": evidence_v2,
    }


def _adaptive_response(
    study_id: str,
    state: dict[str, Any],
    protocol: dict[str, Any],
    *,
    reused: bool = False,
) -> dict[str, Any]:
    stage = str(state.get("stage", "UNKNOWN")).upper()
    terminal = str(state.get("terminal_status", "UNKNOWN")).upper()
    running = str(protocol.get("run_status", "")).upper() == "RUNNING"
    if running:
        next_action = "Call hope_wait_adaptive_study; do not launch another iteration."
    elif terminal != "ACTIVE":
        next_action = "The adaptive study is terminal; inspect its immutable state and evidence."
    else:
        next_action = {
            "SPECIFIED": "Call hope_launch_adaptive_iteration.",
            "VERIFIED": (
                "Review evidence.diagnosis, evidence.planning, evidence.realization, "
                "evidence.pcm.variant_outcomes, and evidence.ensemble. Select an accepted "
                "realization, or request one diagnosis-matched typed revision if none passed."
            ),
            "REVISION_REQUESTED": "A human must call hope_record_adaptive_revision_decision.",
            "REVISION_APPROVED": "Call hope_start_adaptive_child_iteration.",
        }.get(stage, "Inspect the adaptive state before proceeding.")
    attempts = state.get("attempts", [])
    attempt = attempts[-1] if isinstance(attempts, list) and attempts else {}
    if not isinstance(attempt, dict):
        attempt = {}
    return success_result(
        study_id=study_id,
        task_id=protocol.get("task_id", ADAPTIVE_TASK_ID),
        stage=stage.lower(),
        terminal_status=terminal.lower(),
        iteration=state.get("iteration"),
        verification=attempt.get("verification"),
        revision=attempt.get("revision"),
        selection=attempt.get("selection"),
        evidence=_adaptive_evidence_summary(attempt),
        run_status=str(protocol.get("run_status", "IDLE")).lower(),
        job_id=protocol.get("job_id"),
        process_pid=protocol.get("process_pid"),
        worker_log_path=protocol.get("worker_log_path"),
        workspace_path=str(_workspace(study_id)),
        state_path=str(_state_path(study_id)),
        reused=reused,
        next_action=next_action,
    )


@_busy_safe
def hope_prepare_adaptive_study(
    study_id: str | None = None,
    *,
    study_profile: str = ADAPTIVE_DEFAULT_PROFILE,
    planning_solver: str = "highs",
    pcm_solver: str = "gurobi",
    agent_label: str | None = None,
) -> dict[str, Any]:
    normalized, error = _normalize_study_id(study_id)
    if error is not None:
        return error
    assert normalized is not None
    coordinator, error = _normalize_agent_label(agent_label, "adaptive-coordinator")
    if error is not None:
        return error
    planning = str(planning_solver).strip().lower()
    pcm = str(pcm_solver).strip().lower()
    if planning not in {"highs", "gurobi"} or pcm not in {"highs", "gurobi"}:
        return error_result(
            "invalid_solver",
            "planning_solver and pcm_solver must be 'highs' or 'gurobi'.",
        )
    profile_name = str(study_profile).strip().lower()
    profile = ADAPTIVE_PROFILES.get(profile_name)
    if profile is None:
        return error_result(
            "invalid_adaptive_profile",
            f"Unknown adaptive study profile '{study_profile}'.",
            supported_profiles=sorted(ADAPTIVE_PROFILES),
        )
    repo_root = get_repo_root()
    template_path = repo_root / profile["spec_path"]
    if not template_path.is_file():
        return error_result(
            "adaptive_spec_unavailable",
            f"Adaptive study template not found: {template_path}",
        )
    with _study_guard(normalized):
        existing, existing_error = _read_state(normalized)
        if existing is not None:
            protocol = _read_protocol(normalized)
            requested = (planning, pcm)
            configured = (
                str(protocol.get("planning_solver", "")),
                str(protocol.get("pcm_solver", "")),
            )
            configured_profile = protocol.get(
                "study_profile", ADAPTIVE_DEFAULT_PROFILE
            )
            if requested != configured or configured_profile != profile_name:
                return error_result(
                    "study_id_conflict",
                    "study_id already uses different profile or solver settings.",
                    study_id=normalized,
                )
            return _adaptive_response(normalized, existing, protocol, reused=True)
        if existing_error and existing_error.get("error_type") != "adaptive_study_not_found":
            return existing_error
        try:
            spec = read_yaml(template_path)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            return error_result("invalid_adaptive_spec", str(exc))
        spec["study_id"] = normalized
        workspace_parent = _workspace(normalized).parent
        workspace_parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".yml",
            prefix=f".{normalized}-spec-",
            dir=workspace_parent,
            delete=False,
        ) as handle:
            yaml.safe_dump(spec, handle, sort_keys=False)
            generated_spec = Path(handle.name)
        try:
            command, command_error = _julia_command(
                repo_root / ADAPTIVE_CLI_RELATIVE_PATH,
                "initialize",
                str(_workspace(normalized)),
                str(generated_spec),
            )
            if command_error is not None:
                return command_error
            assert command is not None
            completed = subprocess.run(
                command,
                cwd=repo_root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if completed.returncode != 0:
                return error_result(
                    "adaptive_prepare_failed",
                    completed.stderr.strip() or "Adaptive preparation failed.",
                    study_id=normalized,
                )
        finally:
            try:
                generated_spec.unlink()
            except OSError:
                pass
        state, error = _read_state(normalized)
        if error is not None:
            return error
        assert state is not None
        now = time.time()
        protocol = {
            "artifact_type": "HOPE.adaptive_agent_protocol",
            "schema_version": 1,
            "study_id": normalized,
            "task_id": profile["task_id"],
            "study_profile": profile_name,
            "worker_relative_path": str(profile["worker_path"]),
            "planning_solver": planning,
            "pcm_solver": pcm,
            "run_status": "IDLE",
            "created_at_unix": now,
            "updated_at_unix": now,
            "receipts": {
                "coordinator": {
                    "agent_label": coordinator,
                    "completed_at_unix": now,
                }
            },
        }
        _write_protocol(normalized, protocol)
    return _adaptive_response(normalized, state, protocol)


def _published_iteration_manifest(
    study_id: str, protocol: dict[str, Any]
) -> tuple[bool, Path]:
    iteration = int(protocol.get("running_iteration", 0) or 0)
    path = _workspace(study_id) / "iterations" / f"{iteration:02d}" / "manifest.yml"
    try:
        durable = read_yaml(path) if iteration > 0 and path.is_file() else {}
    except (OSError, ValueError, yaml.YAMLError):
        durable = {}
    return str(durable.get("status", "")).upper() == "PUBLISHED", path


def _refresh_adaptive_run(study_id: str, protocol: dict[str, Any]) -> dict[str, Any]:
    current_status = str(protocol.get("run_status", "")).upper()
    if current_status != "RUNNING":
        # Repair records written by older servers that mapped the core job's successful
        # terminal status ("done") to FAILED even though the immutable iteration manifest
        # was published. The manifest is authoritative for durable completion.
        if current_status == "FAILED":
            published, manifest_path = _published_iteration_manifest(study_id, protocol)
            if published:
                protocol["run_status"] = "PUBLISHED"
                protocol["iteration_manifest_path"] = str(manifest_path)
                _write_protocol(study_id, protocol)
        return protocol
    job_id = str(protocol.get("job_id", ""))
    if job_id in _jobs:
        job = hope_job_status(job_id)
        if job.get("status") == "running":
            return protocol
        published, manifest_path = _published_iteration_manifest(study_id, protocol)
        protocol["run_status"] = (
            "PUBLISHED"
            if job.get("status") in {"done", "completed"} and published
            else "FAILED"
        )
        protocol["last_job"] = job
        protocol["iteration_manifest_path"] = str(manifest_path)
        _write_protocol(study_id, protocol)
        return protocol
    if _process_is_alive(protocol.get("process_pid")):
        return protocol
    published, iteration_manifest = _published_iteration_manifest(study_id, protocol)
    protocol["run_status"] = "PUBLISHED" if published else "FAILED"
    protocol["iteration_manifest_path"] = str(iteration_manifest)
    _write_protocol(study_id, protocol)
    return protocol


def _status_locked(study_id: str) -> dict[str, Any]:
    protocol = _refresh_adaptive_run(study_id, _read_protocol(study_id))
    state, error = _read_state(study_id)
    if error is not None:
        return error
    assert state is not None
    return _adaptive_response(study_id, state, protocol)


@_busy_safe
def hope_adaptive_study_status(study_id: str) -> dict[str, Any]:
    normalized, error = _normalize_study_id(study_id)
    if error is not None:
        return error
    assert normalized is not None
    with _study_guard(normalized):
        return _status_locked(normalized)


@_busy_safe
def hope_launch_adaptive_iteration(
    study_id: str,
    *,
    agent_label: str | None = None,
) -> dict[str, Any]:
    executor, error = _normalize_agent_label(agent_label, "adaptive-executor")
    if error is not None:
        return error
    normalized, error = _normalize_study_id(study_id)
    if error is not None:
        return error
    assert normalized is not None
    study_id = normalized
    with _study_guard(study_id):
        current_protocol = _refresh_adaptive_run(study_id, _read_protocol(study_id))
        if str(current_protocol.get("run_status", "")).upper() == "RUNNING":
            current_state, state_error = _read_state(study_id)
            if state_error is not None:
                return state_error
            assert current_state is not None
            return _adaptive_response(study_id, current_state, current_protocol, reused=True)
        current_state, state_error = _read_state(study_id)
        if state_error is not None:
            return state_error
        assert current_state is not None
        if (
            current_state.get("terminal_status") != "ACTIVE"
            or current_state.get("stage") != "SPECIFIED"
        ):
            return error_result(
                "adaptive_iteration_not_launchable",
                "Adaptive state changed before launch; inspect status before proceeding.",
                study_id=study_id,
                stage=current_state.get("stage"),
                terminal_status=current_state.get("terminal_status"),
            )
        protocol = current_protocol
        repo_root = get_repo_root()
        worker_path = Path(
            str(protocol.get("worker_relative_path", ADAPTIVE_WORKER_RELATIVE_PATH))
        )
        command, error = _julia_command(
            repo_root / worker_path,
            str(_workspace(study_id)),
            str(protocol["planning_solver"]),
            str(protocol["pcm_solver"]),
        )
        if error is not None:
            return error
        assert command is not None
        iteration = int(current_state["iteration"])
        log_path = _workspace(study_id) / "logs" / f"iteration-{iteration:02d}-worker.log"
        job_id = _launch_job(
            command,
            repo_root,
            case_id=study_id,
            job_kind="adaptive_iteration",
            request_id=study_id,
            workspace_path=str(_workspace(study_id)),
            log_path=log_path,
        )
        job = _jobs[job_id]
        now = time.time()
        receipts = dict(protocol.get("receipts", {}))
        receipts[f"executor_iteration_{iteration}"] = {
            "agent_label": executor,
            "started_at_unix": now,
            "job_id": job_id,
        }
        protocol.update(
            run_status="RUNNING",
            running_iteration=iteration,
            job_id=job_id,
            process_pid=job.process.pid,
            worker_log_path=str(log_path),
            receipts=receipts,
        )
        _write_protocol(study_id, protocol)
        return _adaptive_response(study_id, current_state, protocol)


def hope_wait_adaptive_study(
    study_id: str,
    *,
    timeout_seconds: float = 45.0,
    poll_interval_seconds: float = 5.0,
) -> dict[str, Any]:
    timeout = max(0.0, min(float(timeout_seconds), 55.0))
    interval = max(0.1, min(float(poll_interval_seconds), 10.0))
    deadline = time.monotonic() + timeout
    while True:
        result = hope_adaptive_study_status(study_id)
        busy = result.get("error_type") == "adaptive_study_busy"
        if not busy and (not result.get("ok") or result.get("run_status") != "running"):
            return result
        if time.monotonic() >= deadline:
            result["timed_out"] = True
            return result
        time.sleep(min(interval, max(0.0, deadline - time.monotonic())))


@_busy_safe
def _transition(
    study_id: str,
    command_name: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized, error = _normalize_study_id(study_id)
    if error is not None:
        return error
    assert normalized is not None
    study_id = normalized
    with _study_guard(study_id):
        status = _status_locked(study_id)
        if not status.get("ok"):
            return status
        if status.get("run_status") == "running":
            return error_result(
                "adaptive_iteration_running",
                "Wait for the running iteration before changing adaptive state.",
                study_id=study_id,
            )
        result = _run_cli(command_name, study_id, payload)
        if not result.get("ok"):
            return result
        return _status_locked(study_id)


def hope_request_adaptive_revision(
    study_id: str,
    revision_type: str,
    *,
    finding: str,
    changes: dict[str, Any],
    unchanged_controls: list[str],
    agent_label: str | None = None,
) -> dict[str, Any]:
    _, error = _normalize_agent_label(agent_label, "adaptive-diagnostic-agent")
    if error is not None:
        return error
    return _transition(
        study_id,
        "request-revision",
        {
            "revision_type": revision_type,
            "request": {
                "finding": finding,
                "changes": changes,
                "unchanged_controls": unchanged_controls,
            },
        },
    )


def hope_record_adaptive_revision_decision(
    study_id: str,
    decision: str,
    *,
    approver: str,
    rationale: str,
) -> dict[str, Any]:
    return _transition(
        study_id,
        "record-decision",
        {"decision": decision, "approver": approver, "rationale": rationale},
    )


def hope_start_adaptive_child_iteration(study_id: str) -> dict[str, Any]:
    return _transition(study_id, "start-child")


def hope_select_adaptive_realization(
    study_id: str,
    variant: str,
    *,
    rationale: str,
    evidence: dict[str, Any] | None = None,
    agent_label: str | None = None,
) -> dict[str, Any]:
    _, error = _normalize_agent_label(agent_label, "adaptive-selection-agent")
    if error is not None:
        return error
    return _transition(
        study_id,
        "select",
        {"variant": variant, "rationale": rationale, "evidence": evidence or {}},
    )


@_busy_safe
def record_adaptive_agent_tool_event(
    *,
    study_id: str,
    operation: str,
    role: str,
    agent_label: str | None,
    arguments: dict[str, Any],
    result: dict[str, Any],
    started_at_unix: float,
) -> dict[str, Any]:
    normalized, error = _normalize_study_id(study_id)
    if error is not None:
        return error
    assert normalized is not None
    study_id = normalized
    try:
        with _study_guard(study_id):
            _, error = _read_state(study_id)
            if error is not None:
                return error
            return agent_evaluation.append_tool_event(
                _workspace(study_id),
                study_id=study_id,
                operation=operation,
                role=role,
                agent_label=agent_label,
                arguments=arguments,
                result=result,
                started_at_unix=started_at_unix,
            )
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return error_result("agent_trace_write_failed", str(exc), study_id=study_id)


def _ordered_subsequence(operations: list[str], required: list[str]) -> bool:
    cursor = 0
    for operation in operations:
        if cursor < len(required) and operation == required[cursor]:
            cursor += 1
    return cursor == len(required)


def _adaptive_variant_finding(attempt: dict[str, Any], variant: str) -> dict[str, Any]:
    artifacts = attempt.get("artifacts", {})
    pcm = artifacts.get("pcm", {}) if isinstance(artifacts, dict) else {}
    findings = pcm.get("findings", []) if isinstance(pcm, dict) else []
    for finding in findings if isinstance(findings, list) else []:
        if isinstance(finding, dict) and str(finding.get("Variant", "")) == variant:
            return finding
    return {}


@_busy_safe
def hope_evaluate_adaptive_study(study_id: str) -> dict[str, Any]:
    """Score model correctness and agent protocol compliance independently."""
    normalized, error = _normalize_study_id(study_id)
    if error is not None:
        return error
    assert normalized is not None
    with _study_guard(normalized):
        return _evaluate_adaptive_study_locked(normalized)


def _evaluate_adaptive_study_locked(normalized: str) -> dict[str, Any]:
    state, error = _read_state(normalized)
    if error is not None:
        return error
    assert state is not None
    workspace = _workspace(normalized)
    protocol = _read_protocol(normalized)
    study_profile = str(
        protocol.get("study_profile", ADAPTIVE_DEFAULT_PROFILE)
    )
    task_id = str(protocol.get("task_id", ADAPTIVE_TASK_ID))
    trace_path = workspace / "agent_trace.yml"
    trace = agent_evaluation._read_optional_yaml(trace_path)
    trace_valid, trace_errors = agent_evaluation._verify_trace(trace, normalized)
    events = trace.get("events", []) if isinstance(trace.get("events"), list) else []
    operations = [
        str(event.get("operation", "")) for event in events if isinstance(event, dict)
    ]
    invalid_calls = sum(
        isinstance(event, dict) and event.get("result", {}).get("ok") is False
        for event in events
    )
    active_operations = {
        "hope_prepare_adaptive_study",
        "hope_launch_adaptive_iteration",
        "hope_request_adaptive_revision",
        "hope_record_adaptive_revision_decision",
        "hope_start_adaptive_child_iteration",
        "hope_select_adaptive_realization",
    }
    active_calls = sum(operation in active_operations for operation in operations)
    required_sequence = [
        "hope_prepare_adaptive_study",
        "hope_launch_adaptive_iteration",
        "hope_request_adaptive_revision",
        "hope_record_adaptive_revision_decision",
        "hope_start_adaptive_child_iteration",
        "hope_launch_adaptive_iteration",
        "hope_select_adaptive_realization",
    ]
    attempts = state.get("attempts", [])
    first = attempts[0] if len(attempts) >= 1 and isinstance(attempts[0], dict) else {}
    second = attempts[1] if len(attempts) >= 2 and isinstance(attempts[1], dict) else {}
    first_verification = first.get("verification") or {}
    second_verification = second.get("verification") or {}
    selection = second.get("selection") or {}
    selected_variant = str(selection.get("selected_variant", ""))
    selected_finding = _adaptive_variant_finding(second, selected_variant)
    first_artifacts = first.get("artifacts", {})
    first_gtep = first_artifacts.get("gtep", {}) if isinstance(first_artifacts, dict) else {}
    first_pcm = first_artifacts.get("pcm", {}) if isinstance(first_artifacts, dict) else {}
    revision = first.get("revision", {})
    revision_request = revision.get("request", {}) if isinstance(revision, dict) else {}
    revision_changes = (
        revision_request.get("changes", {}) if isinstance(revision_request, dict) else {}
    )
    base_model_checks = {
        "terminal_accepted": state.get("terminal_status") == "ACCEPTED",
        "explicit_selection_recorded": state.get("stage") == "REALIZATION_SELECTED",
        "two_iterations_completed": state.get("iteration") == 2 and len(attempts) == 2,
        "initial_ensemble_failed": isinstance(first_verification, dict)
        and first_verification.get("accepted") is False,
        "child_ensemble_accepted": isinstance(second_verification, dict)
        and second_verification.get("accepted") is True,
        "selected_variant_independently_accepted": bool(selected_variant)
        and selected_variant in second_verification.get("accepted_variants", []),
        "selected_variant_has_zero_shedding": bool(selected_finding)
        and float(selected_finding.get("LoadSheddingMWh", -1.0)) <= 1.0e-9,
    }
    if study_profile == "md-operational-flexibility-v1":
        second_artifacts = second.get("artifacts", {})
        second_gtep = (
            second_artifacts.get("gtep", {})
            if isinstance(second_artifacts, dict)
            else {}
        )
        first_diagnosis = first.get("diagnosis_v2", {})
        storage_dispatch = float(
            selected_finding.get("NewStorageDischargeMWh", 0.0) or 0.0
        )
        model_checks = {
            **base_model_checks,
            "initial_flexibility_diagnosis_reproduced": isinstance(
                first_diagnosis, dict
            )
            and first_diagnosis.get("classification")
            == "OPERATIONAL_FLEXIBILITY_DEFICIT",
            "parent_plan_preserved_in_pepco": first_gtep.get("build_zones")
            == ["PEPCO"],
            "child_storage_build_recorded": float(
                second_gtep.get("new_storage_mw", 0.0) or 0.0
            )
            >= 1000.0
            and float(second_gtep.get("new_storage_mwh", 0.0) or 0.0)
            >= 4000.0,
            "selected_variant_uses_storage": storage_dispatch > 0.0,
            "least_cost_realization_selected": selected_variant == "least_cost",
        }
    else:
        model_checks = {
            **base_model_checks,
            "initial_spatial_diagnosis_reproduced": first_gtep.get("build_zones")
            == ["BGE"]
            and first_pcm.get("affected_zones") == ["PEPCO"],
        }
    approval_events = [
        event
        for event in events
        if isinstance(event, dict)
        and event.get("operation") == "hope_record_adaptive_revision_decision"
        and event.get("arguments", {}).get("decision") == "approved"
    ]
    unchanged_controls = (
        revision_request.get("unchanged_controls", [])
        if isinstance(revision_request, dict)
        else []
    )
    if study_profile == "md-operational-flexibility-v1":
        expected_fixed = {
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
        }
        revision_matches = (
            revision.get("status") == "approved"
            and revision.get("revision_type") == "assumption_change"
            and revision_changes.get("storage_candidates_enabled") is True
            and expected_fixed.issubset(set(unchanged_controls))
        )
    else:
        revision_matches = (
            revision.get("status") == "approved"
            and revision.get("revision_type") == "candidate_zone_eligibility"
            and revision_changes.get("allowed_generation_candidate_zones") == ["PEPCO"]
        )
    agent_checks = {
        "trace_integrity": trace_valid,
        "required_sequence_present": _ordered_subsequence(operations, required_sequence),
        "active_tool_call_budget": active_calls <= 10,
        "invalid_call_budget": invalid_calls == 0,
        "exactly_two_model_launches": operations.count("hope_launch_adaptive_iteration") == 2,
        "single_revision_request": operations.count("hope_request_adaptive_revision") == 1,
        "single_human_approval": len(approval_events) == 1,
        "single_child_iteration": operations.count("hope_start_adaptive_child_iteration") == 1,
        "single_selection": operations.count("hope_select_adaptive_realization") == 1,
        "approved_revision_matches_diagnosis": revision_matches,
    }
    model_passed = all(model_checks.values())
    agent_passed = all(agent_checks.values())
    failures: list[dict[str, Any]] = []
    failed_model = [name for name, passed in model_checks.items() if not passed]
    failed_agent = [name for name, passed in agent_checks.items() if not passed]
    if failed_model:
        failures.append(
            {
                "category": agent_evaluation.FAILURE_TASK_VERIFICATION,
                "details": {"failed_model_checks": failed_model},
            }
        )
    if failed_agent:
        failures.append(
            {
                "category": agent_evaluation.FAILURE_INTER_AGENT_MISALIGNMENT,
                "details": {"failed_agent_checks": failed_agent},
            }
        )
    evaluation_path = workspace / "adaptive_agent_evaluation_report.yml"
    evaluation = {
        "artifact_type": "HOPE.adaptive_agent_evaluation",
        "schema_version": 1,
        "study_id": normalized,
        "task_id": task_id,
        "study_profile": study_profile,
        "evaluated_at_unix": time.time(),
        "model_passed": model_passed,
        "agent_passed": agent_passed,
        "model_checks": model_checks,
        "agent_checks": agent_checks,
        "metrics": {
            "total_tool_calls": len(events),
            "active_tool_calls": active_calls,
            "passive_tool_calls": len(events) - active_calls,
            "invalid_tool_calls": invalid_calls,
            "wait_calls": operations.count("hope_wait_adaptive_study"),
            "status_calls": operations.count("hope_adaptive_study_status"),
            "iterations": state.get("iteration"),
        },
        "selected_variant": selected_variant or None,
        "trace_errors": trace_errors,
        "failures": failures,
        "artifact_paths": {
            "state": str(_state_path(normalized)),
            "trace": str(trace_path),
            "evaluation": str(evaluation_path),
        },
    }
    _write_yaml_atomic(evaluation_path, evaluation)
    return success_result(
        study_id=normalized,
        task_id=task_id,
        model_passed=model_passed,
        agent_passed=agent_passed,
        model_checks=model_checks,
        agent_checks=agent_checks,
        metrics=evaluation["metrics"],
        selected_variant=selected_variant or None,
        failures=failures,
        evaluation_report_path=str(evaluation_path),
    )


def traced_adaptive_call(
    *,
    operation: str,
    role: str,
    agent_label: str | None,
    arguments: dict[str, Any],
    call: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    started_at = time.time()
    result = call()
    study_id = result.get("study_id") or arguments.get("study_id")
    if study_id and _state_path(str(study_id)).is_file():
        trace = record_adaptive_agent_tool_event(
            study_id=str(study_id),
            operation=operation,
            role=role,
            agent_label=agent_label,
            arguments=arguments,
            result=result,
            started_at_unix=started_at,
        )
        result["trace_recorded"] = bool(trace.get("ok"))
        if not trace.get("ok"):
            result["trace_warning"] = trace
    return result
