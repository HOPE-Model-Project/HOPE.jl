using SHA
using YAML

include(joinpath(@__DIR__, "atomic_file_replace.jl"))

# Lifecycle commands only need the deterministic adaptive-state contract. Loading
# the complete HOPE package here used to initialize JuMP, solver integrations,
# model code, and the rest of the holistic subsystem before a state file could be
# written. On a cold process that took roughly 50 seconds, longer than some MCP
# clients allow for a request. Reuse the authoritative contract source in a small
# module so CLI state and in-process HOPE state cannot drift.
module AdaptiveStateCLIContract
using SHA
using YAML

# The contract supports DataFrames when loaded as part of HOPE. CLI transitions
# operate on YAML mappings only, so a local marker keeps this lightweight module
# independent of DataFrames without changing the shared implementation.
abstract type AbstractDataFrame end

const _HOLISTIC_SOURCE = joinpath(dirname(dirname(@__DIR__)), "src", "holistic")
include(joinpath(_HOLISTIC_SOURCE, "adaptive_primitives.jl"))
include(joinpath(_HOLISTIC_SOURCE, "adaptive_study.jl"))
end

function _adaptive_cli_usage(io::IO = stdout)
    println(
        io,
        "Usage: julia --project=. tools/repo_utils/adaptive_study_cli.jl " *
        "<initialize|request-revision|record-decision|start-child|select|stop> " *
        "<workspace> [payload.yml]",
    )
end

function _adaptive_state_path(workspace::AbstractString)
    return joinpath(abspath(workspace), "adaptive_study_state.yml")
end

function _adaptive_manifest_path(workspace::AbstractString)
    return joinpath(abspath(workspace), "manifest.yml")
end

function _published_adaptive_state_bytes(workspace::AbstractString)
    path = _adaptive_state_path(workspace)
    manifest = YAML.load_file(_adaptive_manifest_path(workspace))
    for candidate in (path, _previous_adaptive_state_path(workspace))
        isfile(candidate) || continue
        bytes = read(candidate)
        bytes2hex(sha256(bytes)) == manifest["state_sha256"] && return bytes
    end
    throw(ArgumentError("Adaptive study state does not match its manifest: $(path)"))
end

function _previous_adaptive_state_path(workspace::AbstractString)
    return joinpath(abspath(workspace), ".adaptive_state_previous.yml")
end

function _load_adaptive_state(workspace::AbstractString)
    return YAML.load(String(_published_adaptive_state_bytes(workspace)))
end

function _load_adaptive_payload(path::AbstractString)
    isfile(path) || throw(ArgumentError("Adaptive command payload not found: $(path)"))
    payload = YAML.load_file(path)
    payload isa AbstractDict || throw(ArgumentError("Adaptive command payload must be a mapping."))
    return Dict{String,Any}(string(key) => value for (key, value) in payload)
end

function _write_adaptive_state_atomic(
    state::AbstractDict,
    workspace::AbstractString;
    replace = _replace_file_with_retry,
)
    directory = abspath(workspace)
    state_path = _adaptive_state_path(directory)
    manifest_path = _adaptive_manifest_path(directory)
    if !isdir(directory)
        # Publish the first state and its manifest together.
        mkpath(dirname(directory))
        mktempdir(dirname(directory)) do staging
            _write_adaptive_state_atomic(state, staging; replace = replace)
            replace(staging, directory)
        end
        return Dict("state" => state_path, "manifest" => manifest_path)
    end
    temporary_state = tempname(directory)
    temporary_manifest = tempname(directory)
    temporary_previous = tempname(directory)
    try
        YAML.write_file(temporary_state, deepcopy(state))
        state_sha256 = bytes2hex(sha256(read(temporary_state)))
        YAML.write_file(
            temporary_manifest,
            Dict(
                "artifact_type" => "HOPE.adaptive_study_manifest",
                "schema_version" => 1,
                "study_id" => state["study_id"],
                "stage" => state["stage"],
                "terminal_status" => state["terminal_status"],
                "iteration" => state["iteration"],
                "state_sha256" => state_sha256,
            ),
        )
        if isfile(manifest_path)
            # Retain the last committed bytes until the manifest commits the
            # new state. Readers hash-check both paths against the manifest.
            write(temporary_previous, _published_adaptive_state_bytes(directory))
            replace(temporary_previous, _previous_adaptive_state_path(directory))
        end
        replace(temporary_state, state_path)
        replace(temporary_manifest, manifest_path)
    finally
        for path in (temporary_state, temporary_manifest, temporary_previous)
            try
                rm(path; force = true)
            catch error
                (error isa Base.IOError || error isa SystemError) || rethrow()
                @warn "Could not remove adaptive temporary file" path error
            end
        end
    end
    return Dict("state" => state_path, "manifest" => manifest_path)
end

function _require_payload(args::Vector{String})
    length(args) == 3 || throw(ArgumentError("This command requires a payload YAML file."))
    return _load_adaptive_payload(args[3])
end

function adaptive_study_cli(args::Vector{String} = ARGS)
    length(args) in (2, 3) || begin
        _adaptive_cli_usage(stderr)
        return 2
    end
    command = lowercase(strip(args[1]))
    workspace = abspath(args[2])
    try
        state = if command == "initialize"
            length(args) == 3 || throw(ArgumentError("initialize requires the study spec path."))
            ispath(workspace) && throw(ArgumentError("Adaptive workspace already exists: $(workspace)"))
            AdaptiveStateCLIContract.initialize_adaptive_study(
                AdaptiveStateCLIContract.load_holistic_study_spec(args[3]),
            )
        elseif command == "request-revision"
            payload = _require_payload(args)
            revision_type = string(get(payload, "revision_type", ""))
            request = get(payload, "request", Dict{String,Any}())
            request isa AbstractDict || throw(ArgumentError("request must be a mapping."))
            AdaptiveStateCLIContract.request_adaptive_revision(
                _load_adaptive_state(workspace),
                revision_type;
                request = request,
            )
        elseif command == "record-decision"
            payload = _require_payload(args)
            AdaptiveStateCLIContract.record_adaptive_revision_decision(
                _load_adaptive_state(workspace),
                string(get(payload, "decision", ""));
                approver = string(get(payload, "approver", "")),
                rationale = string(get(payload, "rationale", "")),
            )
        elseif command == "start-child"
            length(args) == 2 || throw(ArgumentError("start-child does not accept a payload."))
            AdaptiveStateCLIContract.start_adaptive_child_iteration(
                _load_adaptive_state(workspace),
            )
        elseif command == "select"
            payload = _require_payload(args)
            evidence = get(payload, "evidence", Dict{String,Any}())
            evidence isa AbstractDict || throw(ArgumentError("evidence must be a mapping."))
            AdaptiveStateCLIContract.select_adaptive_realization(
                _load_adaptive_state(workspace),
                string(get(payload, "variant", ""));
                rationale = string(get(payload, "rationale", "")),
                evidence = evidence,
            )
        elseif command == "stop"
            payload = _require_payload(args)
            AdaptiveStateCLIContract.stop_adaptive_study(
                _load_adaptive_state(workspace),
                string(get(payload, "terminal_status", ""));
                reason = string(get(payload, "reason", "")),
            )
        else
            throw(ArgumentError("Unknown adaptive command: $(command)"))
        end
        paths = _write_adaptive_state_atomic(state, workspace)
        println("HOPE_ADAPTIVE_STUDY_ID=", state["study_id"])
        println("HOPE_ADAPTIVE_STAGE=", state["stage"])
        println("HOPE_ADAPTIVE_TERMINAL_STATUS=", state["terminal_status"])
        println("HOPE_ADAPTIVE_ITERATION=", state["iteration"])
        println("HOPE_ADAPTIVE_STATE=", paths["state"])
        return 0
    catch error
        showerror(stderr, error, catch_backtrace())
        println(stderr)
        return 1
    end
end

if abspath(PROGRAM_FILE) == @__FILE__
    exit(adaptive_study_cli())
end
