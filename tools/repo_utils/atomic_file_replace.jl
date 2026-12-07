function _replace_file_with_retry(
    source::AbstractString,
    destination::AbstractString;
    attempts::Integer = 8,
    sleep_function = sleep,
)
    attempts > 0 || throw(ArgumentError("attempts must be positive"))
    delay = 0.1
    for attempt in 1:attempts
        # Julia's mv(force=true) can unlink the destination or fall back
        # to copying. Use only the native rename for atomic replacement.
        code = ccall(:jl_fs_rename, Int32, (Cstring, Cstring), source, destination)
        code >= 0 && return destination
        attempt == attempts && Base.uv_error("rename $(source) to $(destination)", code)
        sleep_function(delay)
        delay = min(2 * delay, 2.0)
    end
end
