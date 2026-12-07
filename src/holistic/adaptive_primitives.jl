"""Small shared helpers used by adaptive contracts and their lightweight CLI."""

_feedback_text(value) = ismissing(value) || value === nothing ? "" : strip(string(value))

function _feedback_id(prefix::AbstractString, parts...)
    canonical = join(string.(parts), "|")
    return string(prefix, "-", first(bytes2hex(sha256(canonical)), 16))
end
