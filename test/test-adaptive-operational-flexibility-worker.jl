module TestMDAdaptiveOperationalFlexibilityWorker

using Test

include(joinpath(@__DIR__, "..", "tools", "repo_utils", "run_adaptive_operational_flexibility_iteration.jl"))

const FLEX_WORKER_FIXED_CONTROLS = [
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

function _flex_worker_state(; changes = Dict("storage_candidates_enabled" => true), fixed = FLEX_WORKER_FIXED_CONTROLS)
    return Dict{String,Any}(
        "iteration" => 2,
        "attempts" => Any[
            Dict{String,Any}(
                "parent_revision" => Dict{String,Any}(
                    "status" => "approved",
                    "revision_type" => "assumption_change",
                    "request" => Dict{String,Any}(
                        "changes" => changes,
                        "unchanged_controls" => fixed,
                    ),
                ),
            ),
        ],
    )
end

@testset "Maryland operational-flexibility adaptive worker guard" begin
    @test _flex_storage_totals(Any[]) == (power_mw = 0.0, energy_mwh = 0.0)
    @test _flex_storage_totals(
        Any[
            Dict(
                "resource_kind" => "storage",
                "build_mw" => 1000.0,
                "build_mwh" => 4000.0,
            ),
        ],
    ) == (power_mw = 1000.0, energy_mwh = 4000.0)

    spec = HOPE.load_holistic_study_spec(
        joinpath(
            @__DIR__,
            "..",
            "configs",
            "adaptive_studies",
            "md_operational_flexibility_feedback_loop_v1.yml",
        ),
    )
    initialized = HOPE.initialize_adaptive_study(spec)
    @test initialized["stage"] == "SPECIFIED"
    @test initialized["spec"]["iteration_budget"] == 2
    @test _flex_iteration_case(Dict("iteration" => 1)) == FLEX_PARENT_CASE
    @test _flex_iteration_case(_flex_worker_state()) == FLEX_CHILD_CASE
    @test_throws ArgumentError _flex_iteration_case(
        _flex_worker_state(fixed = FLEX_WORKER_FIXED_CONTROLS[1:end-1]),
    )
    @test_throws ArgumentError _flex_iteration_case(
        _flex_worker_state(
            changes = Dict(
                "storage_candidates_enabled" => true,
                "load_multiplier" => 1.2,
            ),
        ),
    )
end

end
