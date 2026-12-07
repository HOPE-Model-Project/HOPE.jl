using CSV
using DataFrames
using HOPE
using SHA
using YAML

include(joinpath(@__DIR__, "adaptive_study_cli.jl"))

module AdaptiveFlexibilityPCMRunner
include(joinpath(@__DIR__, "run_md_compact_rps_pcm_ensemble.jl"))
end

module AdaptiveFlexibilityPlanningRunner
include(joinpath(@__DIR__, "run_md_compact_rps_planning.jl"))
end

const FLEX_MODEL_CASES = joinpath(dirname(dirname(@__DIR__)), "ModelCases")
const FLEX_PARENT_CASE =
    joinpath(FLEX_MODEL_CASES, "MD_COMPACT_OPERATIONAL_FLEXIBILITY_REALIZATION_EXAMPLE_V1")
const FLEX_CHILD_CASE =
    joinpath(FLEX_MODEL_CASES, "MD_COMPACT_OPERATIONAL_FLEXIBILITY_STORAGE_FEEDBACK_V1")

function _flex_worker_usage(io::IO = stdout)
    println(
        io,
        "Usage: julia --project=. " *
        "tools/repo_utils/run_adaptive_operational_flexibility_iteration.jl " *
        "<workspace> [planning_solver] [pcm_solver]",
    )
end

function _flex_iteration_case(state::AbstractDict)
    iteration = Int(state["iteration"])
    iteration == 1 && return FLEX_PARENT_CASE
    iteration == 2 || throw(
        ArgumentError("The Maryland flexibility profile supports two iterations only."),
    )
    attempt = state["attempts"][end]
    revision = get(attempt, "parent_revision", nothing)
    revision isa AbstractDict || throw(
        ArgumentError("Iteration 2 requires an approved parent revision."),
    )
    string(get(revision, "status", "")) == "approved" || throw(
        ArgumentError("Iteration 2 parent revision is not approved."),
    )
    string(get(revision, "revision_type", "")) == "assumption_change" || throw(
        ArgumentError("The validated child action is an assumption_change."),
    )
    request = get(revision, "request", Dict{String,Any}())
    changes = get(request, "changes", Dict{String,Any}())
    Set(string.(keys(changes))) == Set(["storage_candidates_enabled"]) || throw(
        ArgumentError("The validated child may change only storage_candidates_enabled."),
    )
    get(changes, "storage_candidates_enabled", false) === true || throw(
        ArgumentError("The validated child action must enable storage candidates."),
    )
    held_fixed = Set(String.(get(request, "unchanged_controls", String[])))
    required_fixed = Set([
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
    ])
    issubset(required_fixed, held_fixed) || throw(
        ArgumentError("The storage child must preserve every declared held-fixed control."),
    )
    return FLEX_CHILD_CASE
end

function _flex_iteration_manifest(
    state::AbstractDict,
    iteration_directory::AbstractString,
    planning_case::AbstractString,
    ensemble_directory::AbstractString;
    status::AbstractString,
    error_message = nothing,
)
    manifest = Dict{String,Any}(
        "artifact_type" => "HOPE.adaptive_iteration_manifest",
        "schema_version" => 1,
        "study_id" => state["study_id"],
        "iteration" => state["iteration"],
        "status" => String(status),
        "stage" => state["stage"],
        "terminal_status" => state["terminal_status"],
        "planning_case" => abspath(planning_case),
        "pcm_ensemble" => abspath(ensemble_directory),
    )
    error_message === nothing || (manifest["error"] = String(error_message))
    path = joinpath(iteration_directory, "manifest.yml")
    YAML.write_file(path, manifest)
    return path
end

function _flex_storage_totals(storage_additions::AbstractVector)
    power_mw = sum(
        (Float64(get(item, "build_mw", 0.0)) for item in storage_additions);
        init = 0.0,
    )
    energy_mwh = sum(
        (Float64(get(item, "build_mwh", 0.0)) for item in storage_additions);
        init = 0.0,
    )
    return (power_mw = power_mw, energy_mwh = energy_mwh)
end

function _flex_enrich_state(state::AbstractDict, scenario_directory::AbstractString)
    current = deepcopy(state)
    attempt = current["attempts"][end]
    artifacts = attempt["artifacts"]
    gtep = artifacts["gtep"]
    realization = artifacts["realization"]
    pcm = artifacts["pcm"]
    planning_result = YAML.load_file(gtep["planning_result_path"])
    scenario = YAML.load_file(joinpath(scenario_directory, "scenario.yml"))
    storage_additions = [
        item for item in get(scenario, "declared_plan_additions", Any[]) if
        lowercase(string(get(item, "resource_kind", ""))) == "storage"
    ]

    gtep["reserve_position_mw"] = 0.0
    gtep["binding_constraints"] = String[]
    storage_totals = _flex_storage_totals(storage_additions)
    gtep["new_storage_mw"] = storage_totals.power_mw
    gtep["new_storage_mwh"] = storage_totals.energy_mwh
    gtep["storage_build_zones"] =
        sort(unique([string(get(item, "zone", "")) for item in storage_additions]))
    gtep["storage_resource_types"] =
        sort(unique([string(get(item, "type", "")) for item in storage_additions]))
    gtep["storage_project_count"] = length(storage_additions)
    gtep["load_shedding_mwh"] = get(planning_result, "load_shedding_mwh", 0.0)
    realization["planned_storage_mw"] = gtep["new_storage_mw"]
    realization["planned_storage_mwh"] = gtep["new_storage_mwh"]
    realization["unplaced_storage_mw"] = max(
        gtep["new_storage_mw"] - Float64(realization["placed_storage_mw"]),
        0.0,
    )
    realization["unplaced_storage_mwh"] = max(
        gtep["new_storage_mwh"] - Float64(realization["placed_storage_mwh"]),
        0.0,
    )
    realization["selected_sites"] = Any[]
    realization["rejection_reasons"] = Any[]
    realization["siting_flags"] = Dict{String,Any}()
    pcm["reserve_shortage_mwh"] = 0.0
    pcm["congestion"] = Dict{String,Any}()
    pcm["policy_violations"] = Any[]
    pcm["flexibility"] = attempt["verification"]["accepted"] === true ?
        Dict{String,Any}() :
        Dict{String,Any}(
            "classification" => "ramp_limited_shortfall",
            "upward_ramp_shortage_mwh" => pcm["load_shedding_mwh_max"],
            "declared_thermal_ramp_fraction_per_hour" => 0.001,
        )

    evidence = HOPE.build_adaptive_evidence_v2(current)
    diagnosis = HOPE.diagnose_adaptive_failure_v2(evidence)
    attempt["evidence_v2"] = evidence
    attempt["diagnosis_v2"] = diagnosis
    return current
end

function run_adaptive_operational_flexibility_iteration(args::Vector{String} = ARGS)
    length(args) in (1, 2, 3) || begin
        _flex_worker_usage(stderr)
        return 2
    end
    workspace = abspath(args[1])
    planning_solver = length(args) >= 2 ? args[2] : "highs"
    pcm_solver = length(args) == 3 ? args[3] : "gurobi"
    state = _load_adaptive_state(workspace)
    state["terminal_status"] == "ACTIVE" || begin
        println(stderr, "Adaptive study is terminal: $(state["terminal_status"])")
        return 2
    end
    state["stage"] == "SPECIFIED" || begin
        println(stderr, "Adaptive iteration requires SPECIFIED, not $(state["stage"]).")
        return 2
    end
    iteration_directory = joinpath(workspace, "iterations", lpad(string(state["iteration"]), 2, '0'))
    planning_case =
        state["iteration"] == 1 ? joinpath(iteration_directory, "planning_case") :
        joinpath(workspace, "iterations", "01", "planning_case")
    ensemble_directory = joinpath(iteration_directory, "pcm_ensemble")
    ispath(iteration_directory) && begin
        println(stderr, "Adaptive iteration output already exists: $(iteration_directory)")
        return 2
    end
    mkpath(iteration_directory)
    try
        scenario = _flex_iteration_case(state)
        if state["iteration"] == 1
            planning_code = AdaptiveFlexibilityPlanningRunner.run_compact_planning(
                scenario,
                [planning_case, planning_solver],
            )
            planning_code == 0 || error(
                "Compact planning failed with exit code $(planning_code).",
            )
        else
            isdir(planning_case) || error(
                "Published parent planning case is unavailable: $(planning_case)",
            )
        end
        pcm_code = AdaptiveFlexibilityPCMRunner.run_compact_pcm_ensemble(
            scenario,
            [planning_case, ensemble_directory, pcm_solver],
        )
        pcm_code == 0 || error("PCM ensemble failed with exit code $(pcm_code).")
        updated = HOPE.advance_adaptive_study_from_compact_artifacts(
            state,
            planning_case,
            ensemble_directory,
        )
        updated = _flex_enrich_state(updated, scenario)
        _write_adaptive_state_atomic(updated, workspace)
        manifest = _flex_iteration_manifest(
            updated,
            iteration_directory,
            planning_case,
            ensemble_directory;
            status = "PUBLISHED",
        )
        println("HOPE_ADAPTIVE_ITERATION_STATUS=PUBLISHED")
        println("HOPE_ADAPTIVE_ITERATION=", updated["iteration"])
        println("HOPE_ADAPTIVE_STAGE=", updated["stage"])
        println("HOPE_ADAPTIVE_TERMINAL_STATUS=", updated["terminal_status"])
        println("HOPE_ADAPTIVE_ITERATION_MANIFEST=", manifest)
        return 0
    catch error
        message = sprint(showerror, error, catch_backtrace())
        _flex_iteration_manifest(
            state,
            iteration_directory,
            planning_case,
            ensemble_directory;
            status = "FAILED",
            error_message = message,
        )
        println(stderr, message)
        return 1
    end
end

if abspath(PROGRAM_FILE) == @__FILE__
    exit(run_adaptive_operational_flexibility_iteration())
end
