"""Environment settings for local adapter subprocesses."""

import os


def subprocess_environment() -> dict[str, str]:
    return {
        **os.environ,
        "DO_NOT_TRACK": "1",
        "LANGCHAIN_TRACING_V2": "false",
        "LANGSMITH_TRACING": "false",
        "OTEL_SDK_DISABLED": "true",
        "OTEL_TRACES_EXPORTER": "none",
        "T3CODE_OTEL_SDK_DISABLED": "true",
        "T3CODE_TELEMETRY_ENABLED": "false",
        "T3CODE_TRACE_TIMING_ENABLED": "false",
    }
