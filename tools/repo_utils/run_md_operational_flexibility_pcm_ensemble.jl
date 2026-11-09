include(joinpath(@__DIR__, "run_md_compact_rps_pcm_ensemble.jl"))

function operational_flexibility_usage(io::IO = stdout)
    println(
        io,
        "Usage: julia --project=. " *
        "tools/repo_utils/run_md_operational_flexibility_pcm_ensemble.jl " *
        "<scenario_directory> <solved_planning_case> <output_directory> [solver]",
    )
end

function operational_flexibility_main(args::Vector{String} = ARGS)
    length(args) in (3, 4) || begin
        operational_flexibility_usage(stderr)
        return 2
    end
    example = abspath(args[1])
    isfile(joinpath(example, "scenario.yml")) || begin
        println(stderr, "Scenario directory has no scenario.yml: $(example)")
        return 2
    end
    return run_compact_pcm_ensemble(example, args[2:end])
end

if abspath(PROGRAM_FILE) == @__FILE__
    exit(operational_flexibility_main())
end
