using HOPE
using CSV
using DataFrames
using SHA
using YAML

const ROOT = dirname(dirname(@__DIR__))
const MODEL_CASES = joinpath(ROOT, "ModelCases")
const RPS_EXAMPLE = joinpath(MODEL_CASES, "MD_COMPACT_RPS_REALIZATION_EXAMPLE_V1")

function _yaml_rows(table::AbstractDataFrame)
    return [
        Dict(string(name) => row[name] for name in propertynames(row)) for
        row in eachrow(table)
    ]
end

function usage(io::IO = stdout)
    println(
        io,
        "Usage: julia --project=. tools/repo_utils/run_md_compact_rps_pcm_ensemble.jl " *
        "<solved_planning_case> <output_directory> [solver]",
    )
end

function _scale_compact_pcm_load!(input::AbstractDict, multiplier::Float64)
    multiplier > 0.0 || throw(ArgumentError("load_multiplier must be positive."))
    multiplier == 1.0 && return input
    zones = input["Zonedata"]
    buses = input["Busdata"]
    maryland_zones = Set(
        strip.(string.(zones.Zone_id[strip.(string.(zones.State)).=="MD"])),
    )
    maryland_buses = Set(
        strip.(string.(buses.Bus_id[strip.(string.(buses.State)).=="MD"])),
    )
    for (key, identifiers) in
        (("Loaddata", maryland_zones), ("NodalLoaddata", maryland_buses))
        haskey(input, key) || throw(ArgumentError("PCM input is missing $(key)."))
        table = input[key]
        columns = intersect(collect(identifiers), names(table))
        isempty(columns) && throw(
            ArgumentError("PCM input $(key) has no Maryland load columns to scale."),
        )
        for name in columns
            table[!, name] = Float64.(table[!, name]) .* multiplier
        end
    end
    return input
end

function _apply_pcm_load_events!(input::AbstractDict, scenario::AbstractDict)
    events = get(scenario, "pcm_load_events", Any[])
    isempty(events) && return input
    regional = input["Loaddata"]
    nodal = input["NodalLoaddata"]
    buses = input["Busdata"]
    for event in events
        zone = String(event["zone"])
        start_hour = Int(event["start_hour_index"])
        duration = Int(event["duration_hours"])
        additional_mw = Float64(event["additional_mw"])
        duration > 0 || throw(ArgumentError("PCM load-event duration must be positive."))
        additional_mw > 0.0 ||
            throw(ArgumentError("PCM load-event additional_mw must be positive."))
        last_hour = start_hour + duration - 1
        1 <= start_hour <= last_hour <= nrow(regional) || throw(
            ArgumentError(
                "PCM load event $(start_hour):$(last_hour) is outside the modeled chronology.",
            ),
        )
        zone in names(regional) ||
            throw(ArgumentError("Regional PCM load has no zone $(zone)."))
        zone_rows = strip.(string.(buses.LoadZone)) .== zone
        zone_buses = strip.(string.(buses.Bus_id[zone_rows]))
        isempty(zone_buses) &&
            throw(ArgumentError("PCM bus table has no load buses for zone $(zone)."))
        missing_buses = setdiff(zone_buses, names(nodal))
        isempty(missing_buses) || throw(
            ArgumentError(
                "Nodal PCM load is missing $(length(missing_buses)) $(zone) bus columns.",
            ),
        )
        zone_peak_basis = sum(Float64.(buses[zone_rows, Symbol("Demand (MW)")]))
        zone_peak_basis > 0.0 ||
            throw(ArgumentError("PCM zone $(zone) has no positive demand basis."))
        delta_factor = additional_mw / zone_peak_basis
        regional[start_hour:last_hour, zone] .+= delta_factor
        for bus in zone_buses
            nodal[start_hour:last_hour, bus] .+= delta_factor
        end
    end
    return input
end

function _apply_pcm_interchange_events!(input::AbstractDict, scenario::AbstractDict)
    events = get(scenario, "pcm_interchange_events", Any[])
    isempty(events) && return input
    haskey(input, "NodalNITargetdata") || throw(
        ArgumentError("PCM interchange events require NodalNITargetdata."),
    )
    haskey(input, "NodalNICapdata") || throw(
        ArgumentError("PCM interchange events require NodalNICapdata."),
    )
    target = input["NodalNITargetdata"]
    cap = input["NodalNICapdata"]
    nrow(target) == nrow(cap) || throw(
        ArgumentError("Nodal NI target and cap chronologies have different lengths."),
    )
    bus_columns = intersect(strip.(string.(input["Busdata"].Bus_id)), names(cap))
    bus_columns = intersect(bus_columns, names(target))
    isempty(bus_columns) && throw(
        ArgumentError("Nodal NI target/cap inputs have no shared PCM bus columns."),
    )
    for event in events
        start_hour = Int(event["start_hour_index"])
        duration = Int(event["duration_hours"])
        cap_multiplier = Float64(get(event, "cap_multiplier", 1.0))
        target_multiplier = Float64(get(event, "target_multiplier", cap_multiplier))
        duration > 0 || throw(
            ArgumentError("PCM interchange-event duration must be positive."),
        )
        0.0 <= cap_multiplier <= 1.0 || throw(
            ArgumentError("PCM interchange-event cap_multiplier must be in [0, 1]."),
        )
        0.0 <= target_multiplier <= cap_multiplier || throw(
            ArgumentError(
                "PCM interchange-event target_multiplier must be in [0, cap_multiplier].",
            ),
        )
        last_hour = start_hour + duration - 1
        1 <= start_hour <= last_hour <= nrow(cap) || throw(
            ArgumentError(
                "PCM interchange event $(start_hour):$(last_hour) is outside the modeled chronology.",
            ),
        )
        for bus in bus_columns
            cap[start_hour:last_hour, bus] .*= cap_multiplier
            target[start_hour:last_hour, bus] .*= target_multiplier
        end
    end
    return input
end

function _apply_declared_plan_additions!(
    plan::DataFrame,
    scenario::AbstractDict,
)
    additions = get(scenario, "declared_plan_additions", Any[])
    isempty(additions) && return plan
    required = [
        "plan_item_id",
        "resource_kind",
        "zone",
        "type",
        "build_mw",
        "build_mwh",
    ]
    existing_ids = Set(String.(plan.Plan_Item_ID))
    for addition in additions
        missing_keys = setdiff(required, string.(collect(keys(addition))))
        isempty(missing_keys) || throw(
            ArgumentError(
                "declared_plan_additions row is missing: $(join(missing_keys, ", ")).",
            ),
        )
        plan_item_id = String(addition["plan_item_id"])
        plan_item_id in existing_ids && throw(
            ArgumentError("Duplicate declared Plan_Item_ID: $(plan_item_id)."),
        )
        push!(
            plan,
            (
                Plan_Item_ID = plan_item_id,
                Resource_Kind = String(addition["resource_kind"]),
                Zone = String(addition["zone"]),
                Type = String(addition["type"]),
                Build_MW = Float64(addition["build_mw"]),
                Build_MWh = Float64(addition["build_mwh"]),
            ),
        )
        push!(existing_ids, plan_item_id)
    end
    return plan
end

function _apply_operational_template_overrides!(
    templates::DataFrame,
    scenario::AbstractDict,
)
    overrides = get(scenario, "operational_template_overrides", Any[])
    isempty(overrides) && return templates
    for override in overrides
        haskey(override, "match") ||
            throw(ArgumentError("Operational-template override is missing match."))
        haskey(override, "set") ||
            throw(ArgumentError("Operational-template override is missing set."))
        selector = override["match"]
        selected = trues(nrow(templates))
        for (column, expected) in selector
            name = String(column)
            name in names(templates) || throw(
                ArgumentError("Operational-template selector column $(name) is missing."),
            )
            selected .&= strip.(string.(templates[!, name])) .== strip(string(expected))
        end
        count(selected) > 0 || throw(
            ArgumentError("Operational-template override matched no rows: $(selector)."),
        )
        for (column, value) in override["set"]
            name = String(column)
            name in names(templates) || throw(
                ArgumentError("Operational-template override column $(name) is missing."),
            )
            templates[selected, name] .= value
        end
    end
    return templates
end

function _apply_declared_table_overrides!(
    table::DataFrame,
    scenario::AbstractDict,
    key::AbstractString,
)
    overrides = get(scenario, key, Any[])
    isempty(overrides) && return table
    for override in overrides
        haskey(override, "match") ||
            throw(ArgumentError("$(key) row is missing match."))
        haskey(override, "set") ||
            throw(ArgumentError("$(key) row is missing set."))
        selected = trues(nrow(table))
        for (column, expected) in override["match"]
            name = String(column)
            name in names(table) ||
                throw(ArgumentError("$(key) selector column $(name) is missing."))
            selected .&= strip.(string.(table[!, name])) .== strip(string(expected))
        end
        count(selected) > 0 ||
            throw(ArgumentError("$(key) row matched no resources."))
        for (column, value) in override["set"]
            name = String(column)
            name in names(table) ||
                throw(ArgumentError("$(key) override column $(name) is missing."))
            table[selected, name] .= value
        end
    end
    return table
end

function run_compact_pcm_ensemble(example::AbstractString, args::Vector{String})
    length(args) in (2, 3) || begin
        usage(stderr)
        return 2
    end
    planning_case = abspath(args[1])
    output_directory = abspath(args[2])
    solver = length(args) == 3 ? args[3] : "highs"
    ispath(output_directory) && begin
        println(stderr, "Output already exists: $(output_directory)")
        return 2
    end
    try
        scenario = YAML.load_file(joinpath(example, "scenario.yml"))
        scenario_id = String(scenario["scenario_id"])
        pcm_case = joinpath(MODEL_CASES, String(scenario["pcm_parent_case"]))
        plan_path = joinpath(planning_case, "Planning", "unitized_capacity_plan.csv")
        plan = HOPE.load_capacity_plan(plan_path)
        _apply_declared_plan_additions!(plan, scenario)
        gtep = HOPE.validate_hope(planning_case)
        pcm = HOPE.validate_hope(pcm_case)
        pcm_input = HOPE.add_compact_planning_proxies_to_pcm(pcm["input"], gtep["input"])
        _apply_declared_table_overrides!(
            pcm_input["Gendata"],
            scenario,
            "pcm_generation_overrides",
        )
        load_multiplier =
            haskey(scenario, "load_multiplier") ? Float64(scenario["load_multiplier"]) : 1.0
        _scale_compact_pcm_load!(pcm_input, load_multiplier)
        _apply_pcm_load_events!(pcm_input, scenario)
        _apply_pcm_interchange_events!(pcm_input, scenario)
        generation_candidates = gtep["input"]["Gendata_candidate"]
        _apply_declared_table_overrides!(
            generation_candidates,
            scenario,
            "generation_candidate_overrides",
        )
        storage_candidates = gtep["input"]["Estoragedata_candidate"]
        _apply_declared_table_overrides!(
            storage_candidates,
            scenario,
            "storage_candidate_overrides",
        )
        branchdata = pcm_input["Branchdata"]
        topology_catalog = HOPE.build_candidate_site_catalog_from_pcm(
            generation_candidates,
            storage_candidates,
            pcm_input["Gendata"],
            pcm_input["Busdata"];
            branchdata = branchdata,
            sites_per_zone = 20,
        )
        project_catalog = HOPE.build_unitized_project_catalog(
            plan,
            topology_catalog,
            branchdata;
            alternatives_per_group = 18,
            hard_exclusions_per_group = 3,
            review_candidates_per_group = 3,
        )
        policy = HOPE.load_realization_policy(joinpath(example, "realization_policy.yml"))
        templates =
            CSV.read(joinpath(example, "operational_resource_templates.csv"), DataFrame)
        _apply_operational_template_overrides!(templates, scenario)
        physical = HOPE.load_holistic_physical_realization(
            joinpath(planning_case, "Settings", "HOPE_physical_realization.yml"),
        )
        prepared = HOPE.prepare_pcm_realization_ensemble(
            plan,
            project_catalog,
            policy,
            gtep["input"],
            gtep["config"],
            pcm_input,
            pcm["config"];
            physical_realization = physical,
            operational_templates = templates,
        )
        assessment = HOPE.assess_pcm_realization_ensemble(
            prepared,
            pcm["case_path"],
            pcm["config"];
            solver_override = solver,
        )

        mkpath(output_directory)
        catalog_path = joinpath(output_directory, "candidate_project_catalog.csv")
        allocation_path = joinpath(output_directory, "realization_allocations.csv")
        screening_path = joinpath(output_directory, "realization_screening.csv")
        preflight_path = joinpath(output_directory, "ensemble_preflight_summary.csv")
        findings_path = joinpath(output_directory, "ensemble_findings.csv")
        assessment_path = joinpath(output_directory, "ensemble_assessment.yml")
        policy_path = joinpath(output_directory, "realization_policy.yml")
        CSV.write(catalog_path, project_catalog)
        CSV.write(allocation_path, prepared["realization"]["allocations"])
        CSV.write(screening_path, prepared["realization"]["screening"])
        CSV.write(preflight_path, prepared["summary"])
        CSV.write(findings_path, assessment["findings"])
        cp(joinpath(example, "realization_policy.yml"), policy_path; force = false)
        YAML.write_file(
            assessment_path,
            Dict(
                "artifact_type" => assessment["artifact_type"],
                "schema_version" => 1,
                "scenario_id" => scenario_id,
                "planning_case" => planning_case,
                "planning_manifest" => joinpath(planning_case, "Planning", "manifest.yml"),
                "pcm_case" => pcm_case,
                "solver" => solver,
                "load_multiplier" => load_multiplier,
                "pcm_load_events" => get(scenario, "pcm_load_events", Any[]),
                "pcm_interchange_events" =>
                    get(scenario, "pcm_interchange_events", Any[]),
                "declared_plan_additions" =>
                    get(scenario, "declared_plan_additions", Any[]),
                "operational_template_overrides" =>
                    get(scenario, "operational_template_overrides", Any[]),
                "generation_candidate_overrides" =>
                    get(scenario, "generation_candidate_overrides", Any[]),
                "storage_candidate_overrides" =>
                    get(scenario, "storage_candidate_overrides", Any[]),
                "pcm_generation_overrides" =>
                    get(scenario, "pcm_generation_overrides", Any[]),
                "firm_external_contribution_mw" => sum(
                    CSV.read(
                        joinpath(example, "firm_external_contribution.csv"),
                        DataFrame,
                    ).Capacity_MW,
                ),
                "thresholds" => assessment["thresholds"],
                "findings" => _yaml_rows(assessment["findings"]),
            ),
        )
        members_directory = joinpath(output_directory, "members")
        mkpath(members_directory)
        member_files = String[]
        for variant in String.(prepared["summary"].Variant)
            destination = joinpath(members_directory, variant)
            mkpath(destination)
            member = prepared["members"][variant]
            selected_path = joinpath(destination, "selected_projects.csv")
            fast_path = joinpath(destination, "fast_screen.csv")
            transfer_path = joinpath(destination, "transfer_reconciliation.csv")
            shedding_path = joinpath(destination, "load_shedding_diagnostics.csv")
            CSV.write(selected_path, member["selected_projects"])
            CSV.write(fast_path, member["fast_screen"]["checks"])
            CSV.write(transfer_path, member["transfer_reconciliation"]["checks"])
            CSV.write(
                shedding_path,
                assessment["evidence"][variant]["load_shedding_diagnostics"],
            )
            append!(member_files, [selected_path, fast_path, transfer_path, shedding_path])
        end
        files = [
            catalog_path,
            allocation_path,
            screening_path,
            preflight_path,
            findings_path,
            assessment_path,
            policy_path,
            member_files...,
        ]
        manifest_path = joinpath(output_directory, "manifest.yml")
        YAML.write_file(
            manifest_path,
            Dict(
                "artifact_type" => "HOPE.compact_pcm_ensemble_manifest",
                "schema_version" => 1,
                "scenario_id" => scenario_id,
                "files" => Dict(
                    replace(relpath(path, output_directory), '\\' => '/') =>
                        bytes2hex(sha256(read(path))) for path in files
                ),
            ),
        )
        println("HOPE_COMPACT_PCM_ENSEMBLE=completed")
        println("HOPE_COMPACT_PCM_PROJECTS=", nrow(plan))
        println(
            "HOPE_COMPACT_PCM_ELIGIBLE_CANDIDATES=",
            count(prepared["realization"]["screening"].ScreenedIn),
        )
        for row in eachrow(assessment["findings"])
            println(
                "HOPE_COMPACT_VARIANT_",
                uppercase(row.Variant),
                "=",
                row.Classification,
            )
        end
        println("HOPE_COMPACT_PCM_MANIFEST=", manifest_path)
        return 0
    catch error
        showerror(stderr, error, catch_backtrace())
        println(stderr)
        return 1
    end
end

function main(args::Vector{String} = ARGS)
    return run_compact_pcm_ensemble(RPS_EXAMPLE, args)
end

if abspath(PROGRAM_FILE) == @__FILE__
    exit(main())
end
