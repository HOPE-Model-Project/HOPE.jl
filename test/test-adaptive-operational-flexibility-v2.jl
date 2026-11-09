using HOPE
using DataFrames
using HiGHS
using JuMP
using Test

const ADAPTIVE_FLEXIBILITY_V2_EXAMPLE = joinpath(
    @__DIR__,
    "fixtures",
    "adaptive_study_v2",
    "md_operational_flexibility_study.yml",
)

const ADAPTIVE_FLEXIBILITY_VARIANTS =
    ["balanced_permitting", "least_cost", "environmental_caution", "grid_ready"]

function _solve_flexibility_v2_pcm(; storage_power_mw::Float64, storage_energy_mwh::Float64)
    gendata = DataFrame(
        :Zone => ["PEPCO"],
        :Type => ["NGCC"],
        Symbol("Pmax (MW)") => [200.0],
        Symbol("Pmin (MW)") => [0.0],
        Symbol("Cost (\$/MWh)") => [30.0],
        :FOR => [0.0],
        :Flag_UC => [0],
        :Flag_thermal => [1],
        :Flag_mustrun => [0],
        :Min_up_time => [1],
        :Min_down_time => [1],
        Symbol("Start_up_cost (\$/MW)") => [0.0],
        :RM_SPIN => [0.0],
        :RU => [0.1],
        :RD => [1.0],
        :EF => [0.4],
        :CC => [0.95],
        :AF => [1.0],
    )
    storagedata = DataFrame(
        :Zone => ["PEPCO"],
        :Type => ["Battery_4h"],
        Symbol("Capacity (MWh)") => [storage_energy_mwh],
        Symbol("Max Power (MW)") => [storage_power_mw],
        Symbol("Charging Rate") => [1.0],
        Symbol("Discharging Rate") => [1.0],
        Symbol("Charging efficiency") => [0.95],
        Symbol("Discharging efficiency") => [0.95],
        Symbol("Cost (\$/MWh)") => [0.0],
        :CC => [0.9],
    )
    input_data = Dict(
        "Gendata" => gendata,
        "Storagedata" => storagedata,
        "Loaddata" => DataFrame(
            Symbol("Time Period") => fill(1, 4),
            :Hours => collect(1:4),
            :PEPCO => [0.25, 0.25, 0.25, 0.75],
            :NI => zeros(4),
        ),
        "Winddata" => DataFrame(:PEPCO => zeros(4)),
        "Solardata" => DataFrame(:PEPCO => zeros(4)),
        "Zonedata" => DataFrame(
            :Zone_id => ["PEPCO"],
            :State => ["MD"],
            Symbol("Demand (MW)") => [200.0],
        ),
        "Linedata" => DataFrame(
            :From_zone => String[],
            :To_zone => String[],
            Symbol("Forward Capacity (MW)") => Float64[],
            Symbol("Reverse Capacity (MW)") => Float64[],
        ),
        "CBPdata" => DataFrame(
            Symbol("Time Period") => [1],
            :State => ["MD"],
            Symbol("Allowance (tons)") => [1.0e9],
        ),
        "RPSdata" => DataFrame(
            :From_state => String[],
            :To_state => String[],
            :RPS => Float64[],
        ),
        "Singlepar" => DataFrame(
            :VOLL => [100_000.0],
            :PT_RPS => [1.0e13],
            :PT_emis => [1.0e13],
            :reg_up_requirement => [0.0],
            :reg_dn_requirement => [0.0],
            :spin_requirement => [0.0],
            :nspin_requirement => [0.0],
            :delta_reg => [1.0 / 12.0],
            :delta_spin => [1.0 / 6.0],
            :delta_nspin => [0.5],
        ),
        "NIdata" => zeros(4),
    )
    config = Dict(
        "model_mode" => "PCM",
        "network_model" => 0,
        "unit_commitment" => 0,
        "operation_reserve_mode" => 0,
        "carbon_policy" => 0,
        "clean_energy_policy" => 0,
        "flexible_demand" => 0,
        "transmission_loss" => 0,
        "solver" => "highs",
        "write_shadow_prices" => 0,
        "summary_table" => 0,
        "debug" => 0,
    )
    optimizer = JuMP.optimizer_with_attributes(HiGHS.Optimizer, "output_flag" => false)
    model = HOPE.create_PCM_model(config, input_data, optimizer)
    optimize!(model)
    status = termination_status(model)
    status in (JuMP.MOI.OPTIMAL, JuMP.MOI.LOCALLY_SOLVED) ||
        error("Compact flexibility PCM did not solve successfully: $(status)")
    shedding = value.(model[:p_LS])
    dispatch = value.(model[:p])
    storage_discharge = value.(model[:dc])
    storage_charge = value.(model[:c])
    return Dict{String,Any}(
        "termination_status" => string(status),
        "load_shedding_mwh" => sum(shedding),
        "maximum_hourly_shortfall_mw" => maximum(shedding),
        "generator_dispatch_mwh" => sum(dispatch),
        "storage_discharge_mwh" => sum(storage_discharge),
        "storage_charge_mwh" => sum(storage_charge),
        "generator_dispatch" => vec(dispatch),
        "load_shedding" => vec(shedding),
    )
end

function _flexibility_v2_artifacts(pcm_solution::AbstractDict; storage_enabled::Bool)
    load_shedding_mwh = Float64(pcm_solution["load_shedding_mwh"])
    maximum_shortfall_mw = Float64(pcm_solution["maximum_hourly_shortfall_mw"])
    accepted = storage_enabled && load_shedding_mwh <= 1.0e-6
    storage_power_mw = storage_enabled ? 100.0 : 0.0
    storage_energy_mwh = storage_enabled ? 400.0 : 0.0
    gtep = Dict{String,Any}(
        "artifact_type" => "HOPE.capacity_plan",
        "schema_version" => 1,
        "termination_status" => "OPTIMAL",
        "objective_usd" => storage_enabled ? 6.4e6 : 6.0e6,
        "load_shedding_mwh" => 0.0,
        "reserve_position_mw" => storage_enabled ? 140.0 : 50.0,
        "new_generation_mw" => 200.0,
        "project_count" => 1,
        "build_zones" => ["PEPCO"],
        "resource_types" => ["NGCC"],
        "new_storage_mw" => storage_power_mw,
        "new_storage_mwh" => storage_energy_mwh,
        "storage_project_count" => storage_enabled ? 1 : 0,
        "storage_build_zones" => storage_enabled ? ["PEPCO"] : String[],
        "storage_resource_types" => storage_enabled ? ["Battery_4h"] : String[],
        "binding_constraints" => ["planning_reserve_margin"],
        "planning_result_path" =>
            storage_enabled ? "iteration-02/planning_result.yml" :
            "iteration-01/planning_result.yml",
        "capacity_plan_path" =>
            storage_enabled ? "iteration-02/unitized_capacity_plan.csv" :
            "iteration-01/unitized_capacity_plan.csv",
    )
    realization = Dict{String,Any}(
        "artifact_type" => "HOPE.realization_set",
        "schema_version" => 1,
        "planned_capacity_mw" => 200.0,
        "placed_capacity_mw" => 200.0,
        "unplaced_capacity_mw" => 0.0,
        "planned_storage_mw" => storage_power_mw,
        "placed_storage_mw" => storage_power_mw,
        "unplaced_storage_mw" => 0.0,
        "planned_storage_mwh" => storage_energy_mwh,
        "placed_storage_mwh" => storage_energy_mwh,
        "unplaced_storage_mwh" => 0.0,
        "variants" => deepcopy(ADAPTIVE_FLEXIBILITY_VARIANTS),
        "selected_sites" =>
            storage_enabled ?
            [
                Dict(
                    "resource" => "Battery_4h",
                    "zone" => "PEPCO",
                    "power_mw" => storage_power_mw,
                    "energy_mwh" => storage_energy_mwh,
                ),
            ] : Any[],
        "rejection_reasons" => Any[],
        "siting_flags" => Dict("all_capacity_placed" => true),
        "allocations_path" =>
            storage_enabled ? "iteration-02/realization_allocations.csv" :
            "iteration-01/realization_allocations.csv",
        "screening_path" =>
            storage_enabled ? "iteration-02/realization_screening.csv" :
            "iteration-01/realization_screening.csv",
        "candidate_catalog_path" => "candidate_project_catalog.csv",
    )
    findings = [
        Dict{String,Any}(
            "Variant" => variant,
            "Classification" => accepted ? "ACCEPTED" : "ACCEPTANCE_FAILED",
            "Accepted" => accepted,
            "LoadSheddingMWh" => load_shedding_mwh,
            "ReserveShortageMWh" => 0.0,
            "TerminationStatus" => pcm_solution["termination_status"],
        ) for variant in ADAPTIVE_FLEXIBILITY_VARIANTS
    ]
    pcm = Dict{String,Any}(
        "artifact_type" => "HOPE.pcm_realization_ensemble_assessment",
        "schema_version" => 1,
        "findings" => findings,
        "findings_path" =>
            storage_enabled ? "iteration-02/ensemble_findings.csv" :
            "iteration-01/ensemble_findings.csv",
        "load_shedding_mwh_min" => load_shedding_mwh,
        "load_shedding_mwh_max" => load_shedding_mwh,
        "affected_zones" => load_shedding_mwh > 1.0e-6 ? ["PEPCO"] : String[],
        "load_shedding_hours" =>
            count(value -> value > 1.0e-6, pcm_solution["load_shedding"]),
        "maximum_hourly_shortfall_mw" => maximum_shortfall_mw,
        "reserve_shortage_mwh" => 0.0,
        "flexibility" => Dict(
            "upward_ramp_shortage_mwh" => load_shedding_mwh,
            "maximum_upward_ramp_shortfall_mw" => maximum_shortfall_mw,
            "shortage_hours" =>
                count(value -> value > 1.0e-6, pcm_solution["load_shedding"]),
            "affected_zones" => load_shedding_mwh > 1.0e-6 ? ["PEPCO"] : String[],
        ),
        "congestion" => Dict{String,Any}(),
        "policy_violations" => Any[],
        "new_generation_dispatch_mwh_min" => pcm_solution["generator_dispatch_mwh"],
        "new_generation_dispatch_mwh_max" => pcm_solution["generator_dispatch_mwh"],
        "storage_dispatch_mwh_min" => pcm_solution["storage_discharge_mwh"],
        "storage_dispatch_mwh_max" => pcm_solution["storage_discharge_mwh"],
    )
    return gtep, realization, pcm, findings
end

function _record_flexibility_v2_iteration(
    state,
    pcm_solution::AbstractDict;
    storage_enabled::Bool,
)
    gtep, realization, pcm, findings =
        _flexibility_v2_artifacts(pcm_solution; storage_enabled = storage_enabled)
    result = HOPE.record_adaptive_stage(state, "GTEP_SOLVED", gtep)
    result = HOPE.record_adaptive_stage(result, "REALIZED", realization)
    result = HOPE.record_adaptive_stage(result, "PCM_SOLVED", pcm)
    return HOPE.verify_adaptive_study(result, findings)
end

@testset "Adaptive operational-flexibility benchmark v2" begin
    parent_pcm = _solve_flexibility_v2_pcm(storage_power_mw = 0.0, storage_energy_mwh = 0.0)
    child_pcm =
        _solve_flexibility_v2_pcm(storage_power_mw = 100.0, storage_energy_mwh = 400.0)
    @test parent_pcm["termination_status"] == "OPTIMAL"
    @test child_pcm["termination_status"] == "OPTIMAL"
    @test parent_pcm["load_shedding_mwh"] > 1.0e-6
    @test child_pcm["load_shedding_mwh"] <= 1.0e-6
    @test child_pcm["storage_discharge_mwh"] > 0.0

    spec = HOPE.load_holistic_study_spec(ADAPTIVE_FLEXIBILITY_V2_EXAMPLE)
    parent_state = _record_flexibility_v2_iteration(
        HOPE.initialize_adaptive_study(spec),
        parent_pcm;
        storage_enabled = false,
    )
    parent_evidence = HOPE.build_adaptive_evidence_v2(parent_state)

    @test parent_evidence["planning"]["planning_load_shedding_mwh"] == 0.0
    @test parent_evidence["planning"]["reserve_position_mw"] == 50.0
    @test parent_evidence["planning"]["capacity_additions"]["zones"] == ["PEPCO"]
    @test parent_evidence["planning"]["storage_additions"]["power_mw"] == 0.0
    @test parent_evidence["realization"]["unplaced_capacity_mw"] == 0.0
    @test parent_evidence["pcm"]["load_shedding"]["maximum_mwh"] ≈
          parent_pcm["load_shedding_mwh"]
    @test parent_evidence["pcm"]["load_shedding"]["maximum_mwh"] ≈ 80.0 atol = 1.0e-6
    @test parent_evidence["pcm"]["reserve_shortage_mwh"] == 0.0
    @test parent_evidence["pcm"]["flexibility"]["upward_ramp_shortage_mwh"] ≈ 80.0

    legacy_v2 = deepcopy(parent_evidence)
    delete!(legacy_v2["planning"], "storage_additions")
    delete!(legacy_v2["realization"], "storage")
    delete!(legacy_v2["pcm"], "storage_dispatch_mwh")
    normalized_legacy = HOPE.validate_adaptive_evidence_v2(legacy_v2)
    @test normalized_legacy["planning"]["storage_additions"]["power_mw"] === nothing
    @test normalized_legacy["realization"]["storage"]["placed_power_mw"] === nothing
    @test normalized_legacy["pcm"]["storage_dispatch_mwh"]["maximum"] === nothing

    diagnosis = HOPE.diagnose_adaptive_failure_v2(parent_evidence)
    @test diagnosis["classification"] == "OPERATIONAL_FLEXIBILITY_DEFICIT"
    @test diagnosis["rule"] == "pcm_flexibility_or_reserve_shortage_evidence_present"
    @test diagnosis["responsible_layer"] == "gtep"

    held_fixed = [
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
    proposal = HOPE.build_adaptive_revision_proposal_v2(
        diagnosis,
        parent_evidence;
        action = "enable_storage_flexibility_candidate",
        old_value = false,
        proposed_value = true,
        held_fixed = held_fixed,
        expected_causal_effect = "Provide fast upward response during the stressed ramp hour without moving generation or relaxing the acceptance gates.",
        stop_condition = "Stop after one child if ramp-induced load shedding does not fall or no realization is accepted.",
        maximum_iterations = spec["iteration_budget"],
    )
    @test proposal["change"] == Dict(
        "parameter" => "storage_candidates_enabled",
        "old_value" => false,
        "proposed_value" => true,
    )
    @test proposal["approval_required"]
    @test "allowed_generation_candidate_zones" in proposal["held_fixed"]

    @test_throws ArgumentError HOPE.build_adaptive_revision_proposal_v2(
        diagnosis,
        parent_evidence;
        action = "change_generation_candidate_zone_eligibility",
        old_value = ["PEPCO"],
        proposed_value = ["BGE"],
        held_fixed = filter(!=("allowed_generation_candidate_zones"), held_fixed),
        expected_causal_effect = "Move capacity despite no spatial mismatch.",
        stop_condition = "Stop after one child.",
        maximum_iterations = spec["iteration_budget"],
    )

    requested = HOPE.request_adaptive_revision(parent_state, proposal)
    approved = HOPE.record_adaptive_revision_decision(
        requested,
        "approved";
        approver = "benchmark-human-reviewer",
        rationale = "Approve one bounded storage-eligibility test; all adequacy and acceptance controls remain fixed.",
    )
    child_state = HOPE.start_adaptive_child_iteration(approved)
    child_state =
        _record_flexibility_v2_iteration(child_state, child_pcm; storage_enabled = true)
    child_evidence = HOPE.build_adaptive_evidence_v2(child_state)

    @test child_evidence["planning"]["capacity_additions"]["zones"] == ["PEPCO"]
    @test child_evidence["planning"]["storage_additions"]["power_mw"] == 100.0
    @test child_evidence["planning"]["storage_additions"]["energy_mwh"] == 400.0
    @test child_evidence["realization"]["storage"]["placed_power_mw"] == 100.0
    @test child_evidence["realization"]["storage"]["unplaced_power_mw"] == 0.0
    @test child_evidence["pcm"]["storage_dispatch_mwh"]["minimum"] ≈
          child_pcm["storage_discharge_mwh"]
    @test child_evidence["pcm"]["storage_dispatch_mwh"]["minimum"] > 0.0
    @test child_evidence["pcm"]["reserve_shortage_mwh"] == 0.0
    @test child_evidence["pcm"]["accepted_variants"] == ADAPTIVE_FLEXIBILITY_VARIANTS

    progress = HOPE.assess_adaptive_progress_v2(
        parent_evidence,
        child_evidence;
        proposal = proposal,
    )
    @test progress["status"] == "TARGET_MET"
    @test progress["primary_metrics"] ==
          ["reserve_shortage_mwh", "pcm_load_shedding_mwh_max"]
    @test progress["metric_changes"]["pcm_load_shedding_mwh_max"]["improvement"] ≈
          parent_pcm["load_shedding_mwh"]
    @test progress["child_failure_classification"] === nothing

    guarded = HOPE.apply_adaptive_progress_guard_v2(child_state, progress)
    @test guarded["terminal_status"] == "ACTIVE"
    @test guarded["attempts"][2]["progress_assessment"]["status"] == "TARGET_MET"
    @test !haskey(guarded["attempts"][2], "rollback")

    selected = HOPE.select_adaptive_realization(
        guarded,
        "least_cost";
        rationale = "It is an accepted contract member with zero ramp-induced shedding and recorded storage dispatch.",
        evidence = Dict(
            "reserve_shortage_mwh" => 0.0,
            "storage_dispatch_mwh" => child_pcm["storage_discharge_mwh"],
        ),
    )
    @test selected["terminal_status"] == "ACCEPTED"
    @test selected["iteration"] == 2
    @test selected["attempts"][2]["selection"]["selected_variant"] == "least_cost"
end
