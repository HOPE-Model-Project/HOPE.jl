module TestMDOperationalFlexibilityRunner

using Test
using DataFrames

include(joinpath(@__DIR__, "..", "tools", "repo_utils", "run_md_compact_rps_pcm_ensemble.jl"))

@testset "Maryland operational-flexibility runner contracts" begin
    buses = DataFrame(
        :Bus_id => ["P1", "P2", "X1"],
        :LoadZone => ["PEPCO", "PEPCO", "EXT"],
        Symbol("Demand (MW)") => [300.0, 200.0, 100.0],
    )
    input = Dict{String,Any}(
        "Busdata" => buses,
        "Loaddata" => DataFrame(PEPCO = fill(1.0, 4), EXT = fill(1.0, 4)),
        "NodalLoaddata" => DataFrame(P1 = fill(1.0, 4), P2 = fill(1.0, 4)),
        "NodalNITargetdata" =>
            DataFrame(P1 = fill(100.0, 4), P2 = fill(-50.0, 4), X1 = fill(0.0, 4)),
        "NodalNICapdata" =>
            DataFrame(P1 = fill(200.0, 4), P2 = fill(-100.0, 4), X1 = fill(0.0, 4)),
    )
    scenario = Dict{String,Any}(
        "pcm_load_events" => [
            Dict(
                "zone" => "PEPCO",
                "start_hour_index" => 2,
                "duration_hours" => 2,
                "additional_mw" => 250.0,
            ),
        ],
        "pcm_interchange_events" => [
            Dict(
                "start_hour_index" => 2,
                "duration_hours" => 2,
                "cap_multiplier" => 0.0,
                "target_multiplier" => 0.0,
            ),
        ],
    )
    _apply_pcm_load_events!(input, scenario)
    @test input["Loaddata"].PEPCO == [1.0, 1.5, 1.5, 1.0]
    @test input["NodalLoaddata"].P1 == [1.0, 1.5, 1.5, 1.0]
    @test input["NodalLoaddata"].P2 == [1.0, 1.5, 1.5, 1.0]

    _apply_pcm_interchange_events!(input, scenario)
    @test input["NodalNICapdata"].P1 == [200.0, 0.0, 0.0, 200.0]
    @test input["NodalNICapdata"].P2 == [-100.0, -0.0, -0.0, -100.0]
    @test input["NodalNITargetdata"].P1 == [100.0, 0.0, 0.0, 100.0]
    @test input["NodalNITargetdata"].P2 == [-50.0, -0.0, -0.0, -50.0]

    invalid = Dict{String,Any}(
        "pcm_interchange_events" => [
            Dict(
                "start_hour_index" => 1,
                "duration_hours" => 1,
                "cap_multiplier" => 0.25,
                "target_multiplier" => 0.5,
            ),
        ],
    )
    @test_throws ArgumentError _apply_pcm_interchange_events!(deepcopy(input), invalid)

    candidates = DataFrame(
        :Candidate_ID => ["BATTERY_A", "BATTERY_B"],
        Symbol("Max Power (MW)") => [0.0, 0.0],
        Symbol("Capacity (MWh)") => [0.0, 0.0],
    )
    overrides = Dict{String,Any}(
        "storage_candidate_overrides" => [
            Dict(
                "match" => Dict("Candidate_ID" => "BATTERY_A"),
                "set" => Dict("Max Power (MW)" => 1000.0, "Capacity (MWh)" => 4000.0),
            ),
        ],
    )
    _apply_declared_table_overrides!(candidates, overrides, "storage_candidate_overrides")
    @test candidates[1, "Max Power (MW)"] == 1000.0
    @test candidates[1, "Capacity (MWh)"] == 4000.0
    @test candidates[2, "Max Power (MW)"] == 0.0

    plan = DataFrame(
        Plan_Item_ID = ["THERMAL_1"],
        Resource_Kind = ["generation"],
        Zone = ["PEPCO"],
        Type = ["NGCC"],
        Build_MW = [500.0],
        Build_MWh = [0.0],
    )
    additions = Dict{String,Any}(
        "declared_plan_additions" => [
            Dict(
                "plan_item_id" => "BATTERY_1",
                "resource_kind" => "storage",
                "zone" => "PEPCO",
                "type" => "Battery",
                "build_mw" => 250.0,
                "build_mwh" => 1000.0,
            ),
        ],
    )
    _apply_declared_plan_additions!(plan, additions)
    @test nrow(plan) == 2
    @test plan[2, :Plan_Item_ID] == "BATTERY_1"
    @test plan[2, :Build_MWh] == 1000.0
end

end
