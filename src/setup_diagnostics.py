"""Fixed field vocabulary for setup diagnostics and their offline evidence export."""
import re


NATIVE_SETUP_STAGES = frozenset({
    "control_connect", "authentication", "admission", "tcp_connect", "tcp_token",
    "tcp_accept", "tcp_configure", "udp_bind", "udp_join", "join_control",
    "udp_challenge", "ready_control",
})
NATIVE_SETUP_CAUSES = frozenset({
    "timeout", "refused", "reset", "eof", "broken_pipe", "aborted", "unreachable",
    "io_error", "protocol_error", "authentication_failed", "capacity_rejected",
    "overload_rejected", "ports_exhausted",
})
STARTUP_CAUSES = frozenset({
    "run_deadline", "setup_timeout", "engine_exit", "invalid_diagnostic",
    "operator_stop", "engine_launch_failed", "setup_interrupted",
    "legacy_peer_offline", "legacy_data_setup_timeout",
})
ATTEMPT_ID = re.compile(r"[0-9a-f]{32}")


def _integer(n, minimum):
    return type(n) is int and minimum <= n < 2**63


def export_setup_attempt(row):
    """Select public diagnostic fields. Reject invalid rows without echoing input."""
    if not isinstance(row, dict):
        raise ValueError("invalid setup attempt")
    for key in ("attempt_id", "client_attempt_id"):
        value = row.get(key)
        if not isinstance(value, str) or not ATTEMPT_ID.fullmatch(value):
            raise ValueError("invalid setup attempt identifier")
    if (not _integer(row.get("attempt"), 1) or not _integer(row.get("at_ms"), 0)
            or not _integer(row.get("elapsed_ms"), 0) or type(row.get("retryable")) is not bool):
        raise ValueError("invalid setup attempt fields")
    stage, cause = row.get("stage"), row.get("cause")
    if not isinstance(stage, str) or not isinstance(cause, str):
        raise ValueError("invalid setup stage or cause")
    if row.get("status") == "ready":
        valid = stage == cause == "ready" and _integer(row.get("session"), 1) and not row["retryable"]
    elif row.get("status") == "setup_failure":
        valid = row.get("session") is None and (
            (stage == "startup" and cause in STARTUP_CAUSES)
            or (stage in NATIVE_SETUP_STAGES and cause in NATIVE_SETUP_CAUSES)
        )
    else:
        valid = False
    if not valid:
        raise ValueError("invalid setup outcome")
    safe = {key: row[key] for key in (
        "attempt", "client_attempt_id", "attempt_id", "status", "session", "at_ms",
        "elapsed_ms", "stage", "cause", "retryable",
    )}
    if "os_error" in row:
        code = row["os_error"]
        if row["status"] != "setup_failure" or type(code) is not int or not -(2**31) <= code < 2**31:
            raise ValueError("invalid setup OS error")
        safe["os_error"] = code
    return safe
