"""MCP (Model Context Protocol) server for topdown-profiler.

Exposes TMA collection, querying, and analysis as MCP tools and resources
for AI-assisted CPU and GPU performance analysis.

Auth modes (via TOPDOWN_AUTH_MODE env var):
- "none" (default): no auth, suitable for stdio transport / local use
- "api-key": bearer token auth, use `topdown setup` to generate a key
- "oauth": JWT validation against an external authorization server
"""


import contextvars
import functools
import inspect
import logging
import os
import re
import traceback
import uuid
from typing import Any, Literal

from mcp.server.fastmcp import Context, FastMCP
from pydantic import StrictFloat, StrictInt

from topdown.config import get_config
from topdown.storage import get_backend

logger = logging.getLogger(__name__)

_MCP_INSTRUCTIONS = (
    "You are connected to the topdown-profiler MCP server. "
    "This tool collects, stores, and queries Top-Down Microarchitecture "
    "Analysis (TMA) data using pmu-tools/toplev on Intel or perf stat "
    "--topdown on ARM Neoverse. Use the available tools to profile "
    "processes, query bottlenecks, compare runs, and explain CPU "
    "performance metrics. Move Linux TMA runs between databases with export_topdown_run "
    "and import_topdown_run. Apple silicon uses native results: use apple_doctor, "
    "collect_apple_profile or import_apple_result, query_apple_result, and get_apple_hotspots. "
    "Apple runs share the run list and labels, while retaining native units, scope and integer precision. "
    "Apple bottleneck shares and sample-frequency hotspots are separate from Linux slot TMA."
    " For Apple GPU replay use collect_apple_gpu_profile (packaged Metal controls), profile_apple_gpu_trace "
    "(existing server-local .gputrace), query_apple_result(section='encoders'), and get_apple_gpu_report. "
    "For optional Stax sampling on macOS/Linux use stax_doctor, collect_stax_profile, import_stax_result, "
    "query_stax_result, get_stax_hotspots, get_stax_thread_waits and get_stax_target_spans. Stax sample counts, scheduler intervals "
    "and synthetic target spans retain distinct units and do not form TMA percentages. "
    "Replay requires Apple silicon M3/A17 Pro+ and Xcode. GPU limiters overlap and may exceed 100%; "
    "retain native sampling coverage and compare matched replay settings."
)

_HOSTED_INSTRUCTIONS = (
    "You are connected to a shared topdown-profiler MCP server. It stores Linux Top-Down "
    "Microarchitecture Analysis (TMA) runs that people collected on their own machines and pushed here; "
    "it does not profile anything itself. To add a run, export it locally with `topdown export --run-id ID` "
    "(or the local server's export_topdown_run) and pass the JSON document to import_topdown_run. "
    "Use list_profiling_runs (widen last_hours for older runs), query_bottlenecks, query_by_bottleneck, "
    "get_funnel, compare_funnel, compare_runs and compare_by_labels to analyse stored runs, and "
    "explain_metric for what a TMA node means. Imported runs carry the labels imported=true, "
    "source_run_id and import_sha256."
)

PROFILE_ENV = "TOPDOWN_MCP_PROFILE"
PROFILES = ("full", "hosted")
# Tools a remote, untrusted caller may use: none starts a process, profiles the host or takes a server path.
HOSTED_TOOLS = frozenset({
    "import_topdown_run",
    "list_profiling_runs",
    "query_bottlenecks",
    "query_by_bottleneck",
    "get_funnel",
    "compare_funnel",
    "compare_runs",
    "compare_by_labels",
    "explain_metric",
})
ALLOWED_HOSTS_ENV = "TOPDOWN_MCP_ALLOWED_HOSTS"
ALLOWED_ORIGINS_ENV = "TOPDOWN_MCP_ALLOWED_ORIGINS"
TENANT_HEADER_ENV = "TOPDOWN_MCP_TENANT_HEADER"
TENANT_LABEL = "tenant"
TENANT_PATTERN = re.compile(r"[a-z][a-z0-9-]{0,31}")
_HEADER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
_HOST_ENTRY = re.compile(r"[A-Za-z0-9.\-\[\]:*]{1,255}")
_ORIGIN_ENTRY = re.compile(r"https?://[A-Za-z0-9.\-\[\]:*]{1,255}")
# The SDK's own defaults for a loopback bind; kept so local clients still work when the list is extended.
_LOOPBACK_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
_LOOPBACK_ORIGINS = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]


def mcp_profile() -> str:
    """The tool profile named by TOPDOWN_MCP_PROFILE; an unknown value is a start-up error."""
    value = os.environ.get(PROFILE_ENV, "").strip().lower() or "full"
    if value not in PROFILES:
        raise ValueError(f"{PROFILE_ENV} must be one of {', '.join(PROFILES)} (got '{value[:40]}')")
    return value


def _env_list(name: str, pattern: re.Pattern) -> list[str]:
    entries = [e.strip() for e in os.environ.get(name, "").split(",") if e.strip()]
    for entry in entries:
        if not pattern.fullmatch(entry):
            raise ValueError(f"{name}: invalid entry '{entry[:80]}'")
    return entries


def transport_security_settings(host: str):
    """Host/Origin checks for streamable HTTP, extended by TOPDOWN_MCP_ALLOWED_HOSTS/ORIGINS.

    Returns None (the SDK default) when neither variable is set: the SDK then
    enables DNS-rebinding protection for loopback binds only.
    """
    hosts = _env_list(ALLOWED_HOSTS_ENV, _HOST_ENTRY)
    origins = _env_list(ALLOWED_ORIGINS_ENV, _ORIGIN_ENTRY)
    if not hosts and not origins:
        return None
    from mcp.server.transport_security import TransportSecuritySettings

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_LOOPBACK_HOSTS + hosts,
        allowed_origins=_LOOPBACK_ORIGINS + origins,
    )


def tenant_header() -> str | None:
    """Request header that carries the caller's tenant, set by the reverse proxy (TOPDOWN_MCP_TENANT_HEADER)."""
    name = os.environ.get(TENANT_HEADER_ENV, "").strip()
    if not name:
        return None
    if not _HEADER_NAME.fullmatch(name):
        raise ValueError(f"{TENANT_HEADER_ENV} must be an HTTP header name of letters, digits and '-'")
    return name


def check_server_settings() -> str:
    """Validate every server environment variable at start-up; returns the profile."""
    profile = mcp_profile()
    transport_security_settings("127.0.0.1")
    tenant_header()
    return profile


def _create_mcp(host: str = "localhost", port: int = 8000, profile: str = "full") -> FastMCP:
    """Create FastMCP instance, with auth if configured."""
    from topdown.auth import AuthConfig, get_mcp_auth_kwargs

    auth_config = AuthConfig.from_env()
    auth_kwargs = get_mcp_auth_kwargs(auth_config, host=host, port=port)
    security = transport_security_settings(host)
    if security is not None:
        auth_kwargs["transport_security"] = security

    return FastMCP(
        "topdown-profiler",
        instructions=_HOSTED_INSTRUCTIONS if profile == "hosted" else _MCP_INSTRUCTIONS,
        host=host,
        port=port,
        **auth_kwargs,
    )


# Default instance (no auth) for tool/resource registration.
# Replaced at server start time if auth is enabled.
mcp = FastMCP("topdown-profiler", instructions=_MCP_INSTRUCTIONS)


def _comparison_mux_note(metrics_a: list[dict], metrics_b: list[dict]) -> str:
    """MUX note for a comparison, using the noisier of the two runs."""
    from topdown.units import lowest_mux, mux_note

    muxes = [m for m in (lowest_mux(metrics_a), lowest_mux(metrics_b)) if m is not None]
    return f"\n\n{mux_note(min(muxes))}" if muxes else ""


def _get_backend():
    config = get_config()
    return get_backend(config)


# True while a hosted-profile tool or resource runs, so shared helpers do not name unregistered tools.
_HOSTED_CALL = contextvars.ContextVar("topdown_hosted_call", default=False)
_URL_PASSWORD = re.compile(r"(?i)\b(postgres(?:ql)?(?:\+\w+)?://[^:/@\s]*:)[^@\s]*@")
_KEYWORD_PASSWORD = re.compile(r"(?i)\b(password\s*=\s*)('(?:[^'\\]|\\.)*'|\S+)")
INTERNAL_ERROR = "Internal error; the operator can find details in the server log under reference {ref}."


def redact(text: str) -> str:
    """Remove passwords from PostgreSQL URLs (user:password@) and keyword DSNs (password=...)."""
    return _KEYWORD_PASSWORD.sub(r"\1***", _URL_PASSWORD.sub(r"\1***@", text))


def install_log_redaction() -> None:
    """Redact DSN passwords from every log record, including formatted tracebacks.

    Records without a password are left untouched (uvicorn's access formatter needs its args).
    """
    previous = logging.getLogRecordFactory()
    if getattr(previous, "_topdown_redacting", False):
        return

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        try:
            message = record.getMessage()
        except Exception:
            return record
        if record.exc_info:
            text = "".join(traceback.format_exception(*record.exc_info))
            if redact(text) != text:
                message = f"{message}\n{text}"
                record.exc_info, record.exc_text = None, None
        redacted = redact(message)
        if redacted != message:
            record.msg, record.args = redacted, None
        return record

    factory._topdown_redacting = True
    logging.setLogRecordFactory(factory)


def _hosted(function):
    """Run a tool/resource for remote callers: unexpected exceptions become a generic message.

    The full traceback, passwords redacted, is logged under a short reference the caller sees.
    """
    returns_dict = inspect.signature(function).return_annotation in (dict, "dict")

    def failure():
        reference = uuid.uuid4().hex[:12]
        logger.error("%s failed (reference %s):\n%s", function.__name__, reference, redact(traceback.format_exc()))
        message = INTERNAL_ERROR.format(ref=reference)
        return {"error": message} if returns_dict else message

    if inspect.iscoroutinefunction(function):
        @functools.wraps(function)
        async def call_async(*args, **kwargs):
            token = _HOSTED_CALL.set(True)
            try:
                return await function(*args, **kwargs)
            except Exception:
                return failure()
            finally:
                _HOSTED_CALL.reset(token)
        return call_async

    @functools.wraps(function)
    def call(*args, **kwargs):
        token = _HOSTED_CALL.set(True)
        try:
            return function(*args, **kwargs)
        except Exception:
            return failure()
        finally:
            _HOSTED_CALL.reset(token)
    return call


def _apple_run_guidance(*runs):
    native = [run for run in runs if run.labels.get("collector") in ("stax", "apple")]
    if native and _HOSTED_CALL.get():
        return ("This run holds native Apple or Stax measurements, which this server's tools cannot analyse; "
                "they analyse Linux slot-TMA runs only.")
    if any(run.labels.get("collector") == "stax" for run in runs):
        return ("This run contains Stax samples and scheduler intervals. Use query_stax_result, "
                "get_stax_hotspots or get_stax_thread_waits; slot-TMA analysis and comparisons are unavailable.")
    if any(run.labels.get("collector") == "apple" for run in runs):
        report = "get_apple_gpu_report" if any(run.labels.get("processor") == "gpu" for run in runs) else "get_apple_hotspots"
        return (f"This run contains native Apple measurements. Use query_apple_result or {report}; "
                "Linux slot-TMA analysis and comparisons are unavailable for Apple results.")
    return None


def _apple_tool(*, capture=False):
    from topdown.collector.apple_runtime import worker

    def register(function):
        mcp.tool()(worker(function, capture=capture))
        return function
    return register


# ──────────────────────────── Tools ────────────────────────────


@_apple_tool()
def stax_doctor() -> dict:
    """Inspect optional Stax executables and platform permission hints without installation."""
    from topdown.collector.stax import doctor

    return doctor()


def _stax_query(function, *args, **kwargs):
    from topdown.collector.apple import AppleProfileError
    from topdown.stax_archive import StaxError

    backend = _get_backend()
    try:
        return function(backend, *args, **kwargs)
    except (AppleProfileError, StaxError, OSError, ValueError) as exc:
        return {"error": str(exc), "collector": "stax"}
    finally:
        backend.close()


@_apple_tool()
def import_stax_result(path: str, process_name: str | None = None, labels: dict[str, str] | None = None) -> dict:
    """Import a server-local v3 Stax bundle or directory as a labeled sampling run.

    Does not require Stax executables and does not create slot-TMA measurements.
    """
    from topdown.stax_storage import query_stax_result, store_stax_result

    def store(backend):
        run = store_stax_result(backend, path, process_name, labels)
        return query_stax_result(backend, run.run_id)
    return _stax_query(store)


@_apple_tool(capture=True)
def collect_stax_profile(
    pid: StrictInt | None = None, command: list[str] | None = None,
    duration_seconds: StrictInt = 5, frequency_hz: StrictInt = 99,
    process_name: str | None = None, labels: dict[str, str] | None = None,
) -> dict:
    """Attach to an existing server-host PID or launch an argv list with an owned Stax server.

    Stax must be installed separately; macOS requires its signed privileged helper.
    Retains artifacts in stax-captures beside the configured SQLite path; cancellation stops only the owned capture.
    CPU samples, scheduler waits and cooperating target spans retain distinct units.
    Exactly one PID or command is required. Launched targets inherit the private socket and stop
    after capture; initialization before the attachment can be missed. Attached targets remain alive.
    """
    from pathlib import Path
    from uuid import uuid4
    from topdown.apple_storage import validate_run_options
    from topdown.collector.stax import record_profile
    from topdown.stax_storage import query_stax_result, store_stax_result

    output = Path(get_config().db_path).parent / "stax-captures" / uuid4().hex
    try:
        validate_run_options(process_name, labels)
        path, metadata = record_profile(pid=pid, command=command, output=output,
                                        duration_seconds=duration_seconds, frequency_hz=frequency_hz)

        def store(backend):
            run = store_stax_result(backend, path, process_name, labels, metadata)
            return query_stax_result(backend, run.run_id)
        return {**_stax_query(store), "artifacts": str(output)}
    except Exception as exc:
        return {"error": str(exc), "collector": "stax", "artifacts": str(output)}


@_apple_tool()
def query_stax_result(run_id: str, section: str = "summary", offset: StrictInt = 0, limit: StrictInt = 100) -> dict:
    """Read a Stax summary or page of threads, samples, intervals, wakeups, target_lanes or application_records."""
    from topdown.stax_storage import query_stax_result as query

    return _stax_query(query, run_id, section, offset, limit)


@_apple_tool()
def get_stax_hotspots(
    run_id: str, tid: StrictInt | None = None, stack: Literal["user", "kernel"] = "user",
    sort: Literal["self", "total"] = "self", limit: StrictInt = 20,
) -> dict:
    """Rank archived functions by self/inclusive samples; shares use observed sample counts, not CPU time."""
    from topdown.stax_storage import get_stax_hotspots as query

    return _stax_query(query, run_id, tid, stack, sort, limit)


@_apple_tool()
def get_stax_thread_waits(run_id: str, tid: StrictInt | None = None, limit: StrictInt = 20) -> dict:
    """Group off-CPU durations in nanoseconds by thread, stack and waking thread; retain target spans separately."""
    from topdown.stax_storage import get_stax_thread_waits as query

    return _stax_query(query, run_id, tid, limit)


@_apple_tool()
def get_stax_target_spans(run_id: str, tid: StrictInt | None = None, limit: StrictInt = 20) -> dict:
    """Rank cooperating executor/Metal span durations in ns, separately from CPU samples and GPU utilization.

    Target timestamps come from the instrumented producer; a Metal lane name does not establish
    hardware measurement provenance. Includes origin-link and ingest diagnostics.
    """
    from topdown.stax_storage import get_stax_target_spans as query

    return _stax_query(query, run_id, tid, limit)


@_apple_tool()
def apple_doctor() -> dict:
    """Inspect Apple profiling capabilities on the MCP server host without recording a workload."""
    from topdown.collector.apple import doctor

    return doctor()


@_apple_tool()
def import_apple_result(path: str, process_name: str | None = None, labels: dict[str, str] | None = None) -> dict:
    """Store a native Apple profile.json/stat.json/soc.json file or capture directory from the server host.

    Retains counters as integers and keeps native Apple categories, scopes and trace gaps.
    Each import creates a labeled run, visible in list_profiling_runs. Does not create Linux TMA samples.
    """
    from pathlib import Path
    from topdown.apple_storage import query_apple_result as query, store_apple_result
    from topdown.collector.apple import AppleProfileError

    backend = _get_backend()
    try:
        run = store_apple_result(backend, Path(path), process_name, labels)
        return query(backend, run.run_id)
    except (AppleProfileError, OSError, ValueError) as exc:
        return {"error": str(exc)}
    finally:
        backend.close()


@_apple_tool(capture=True)
def collect_apple_profile(
    mode: str = "stat", command: list[str] | None = None, pid: StrictInt | None = None,
    duration_seconds: StrictFloat = 5, process_name: str | None = None, labels: dict[str, str] | None = None,
) -> dict:
    """Capture and store native Apple results on this MCP server's macOS host.

    stat accepts exactly one executable argv list or existing PID. For a PID, duration is the
    observation interval; for a launched stat command it is the timeout. fixed/counters/cpu/time/trace
    and experimental m1/m1-map/m1-fetch modes launch a command, require Instruments and whole seconds.
    soc accepts no target and observes all processes at system/cluster scope. Duration is bounded to
    300 seconds. Failed captures retain local artifacts and are not automatically stored.
    """
    import uuid
    from pathlib import Path
    from topdown.apple_storage import collect_apple_result, query_apple_result as query, store_apple_result, validate_run_options

    root = Path(get_config().db_path).parent / "apple-captures"
    output = root / str(uuid.uuid4())
    try:
        validate_run_options(process_name, labels)
        root.mkdir(parents=True, exist_ok=True)
        path = collect_apple_result(output, mode, command, pid, duration_seconds)
        from topdown.collector.apple_runtime import check_cancelled

        check_cancelled()
        backend = _get_backend()
        try:
            run = store_apple_result(backend, path, process_name, labels)
            return {**query(backend, run.run_id), "artifacts": str(output)}
        finally:
            backend.close()
    except Exception as exc:
        return {"error": str(exc), "artifacts": str(output)}


@_apple_tool()
def query_apple_result(run_id: str, section: str = "summary", offset: StrictInt = 0, limit: StrictInt = 100) -> dict:
    """Read a stored native Apple result by run ID, on any server OS.

    summary returns native totals/categories, scope and provenance without bulk observations.
    Read samples, intervals, gaps, channels, leaf_sample_counts or GPU encoders in pages (limit 1–1000).
    Native integer precision, GPU counter strings, histogram units and unavailable Intel TMA are retained.
    """
    from topdown.apple_storage import query_apple_result as query
    from topdown.collector.apple import AppleProfileError

    backend = _get_backend()
    try:
        return query(backend, run_id, section, offset, limit)
    except AppleProfileError as exc:
        return {"error": str(exc)}
    finally:
        backend.close()


@_apple_tool()
def get_apple_hotspots(run_id: str, limit: StrictInt = 20) -> dict:
    """Rank stored Apple stack samples by function frequency; shares are sample fractions, not CPU-time/TMA percentages."""
    from topdown.apple_storage import stored_apple_hotspots
    from topdown.collector.apple import AppleProfileError

    backend = _get_backend()
    try:
        return stored_apple_hotspots(backend, run_id, limit)
    except AppleProfileError as exc:
        return {"error": str(exc)}
    finally:
        backend.close()


def _collect_gpu(trace, mode, passes, items, execution, process_name, labels, gpu_state="default"):
    import uuid
    from pathlib import Path
    from topdown.apple_storage import query_apple_result as query, store_apple_result, validate_run_options
    from topdown.collector.apple_gpu import collect, record

    output = Path(get_config().db_path).parent / "apple-gpu-captures" / str(uuid.uuid4())
    try:
        validate_run_options(process_name, labels)
        if trace is None:
            record(output, mode, passes, items, execution, gpu_state)
        else:
            collect(Path(trace), output, execution, gpu_state)
        from topdown.collector.apple_runtime import check_cancelled

        check_cancelled()
        backend = _get_backend()
        try:
            run = store_apple_result(backend, output / "profile.json", process_name, labels)
            return {**query(backend, run.run_id), "artifacts": str(output)}
        finally:
            backend.close()
    except Exception as exc:
        return {"error": str(exc), "artifacts": str(output)}


@_apple_tool(capture=True)
def collect_apple_gpu_profile(
    mode: str = "compute", passes: StrictInt = 4, items: StrictInt = 16384, execution: str = "overlapping",
    process_name: str | None = None, labels: dict[str, str] | None = None,
    gpu_state: Literal["default", "low", "medium", "high"] = "default",
) -> dict:
    """Capture a checksum-verified packaged Metal control, replay it, and store native GPU counters.

    Runs on the MCP server's Apple silicon macOS host with Xcode (replay requires M3/A17 Pro+).
    Modes: compute, alu (reduced loop overhead), memory, stream (64 floats/thread).
    Bounds: passes 1–500, items 1–16777216, product <=268435456; stream items divisible by 64.
    Compilation/capture timeouts are 90/60 seconds; replay budget 300 seconds plus session cleanup.
    Replay execution is overlapping or serial; gpu_state selects default/low/medium/high replay state.
    State selection does not control the original capture. Failed captures retain artifacts.
    """
    return _collect_gpu(None, mode, passes, items, execution, process_name, labels, gpu_state)


@_apple_tool(capture=True)
def profile_apple_gpu_trace(
    path: str, execution: str = "overlapping", process_name: str | None = None, labels: dict[str, str] | None = None,
    gpu_state: Literal["default", "low", "medium", "high"] = "default",
) -> dict:
    """Replay an existing server-local .gputrace and store its native GPU counters (M3/A17 Pro+, Xcode).

    Only the captured Metal workload is replayed; this does not launch or profile an arbitrary process.
    Retains native counters, overlapping limiters and sampling coverage. Replay budget: 300 seconds.
    gpu_state selects default/low/medium/high; native min/max labels remain unchanged in the timeline.
    """
    return _collect_gpu(path, None, None, None, execution, process_name, labels, gpu_state)


@_apple_tool()
def get_apple_gpu_report(run_id: str, limit: StrictInt = 20, offset: StrictInt = 0) -> dict:
    """Rank stored Apple GPU encoders by replay cost with native limiter values and sampling coverage.

    Works on any server OS. Pages up to 1000 encoders without renormalizing their original cost shares.
    New captures include timeline bandwidth, occupancy, active-core and F32 metrics with native units
    and explicit observation availability; their definitions remain in the stored native result.
    Timeline counters can include other GPU activity; sampled cores and consistent-state flags are retained.
    Native limiters overlap and values above 100% are retained and flagged; these are not CPU slot TMA.
    """
    from topdown.apple_storage import stored_apple_gpu_report
    from topdown.collector.apple import AppleProfileError

    backend = _get_backend()
    try:
        return stored_apple_gpu_report(backend, run_id, limit, offset)
    except AppleProfileError as exc:
        return {"error": str(exc)}
    finally:
        backend.close()


@mcp.tool()
def collect_topdown(
    process_name: str,
    level: int = 2,
    duration_seconds: int = 30,
    system_wide: bool = False,
    labels: dict[str, str] | None = None,
    cpus: str | None = None,
) -> str:
    """Collect Top-Down Microarchitecture Analysis data for a process.

    Uses pmu-tools/toplev on Intel or perf stat --topdown on ARM Neoverse.
    Returns a summary of the collection run with top bottlenecks.

    Args:
        process_name: Process name to profile (e.g. 'redis-server')
        level: TMA analysis level 1-6 (default 2, ARM is L1 only)
        duration_seconds: How long to collect data
        system_wide: If true, profile all CPUs system-wide
        labels: Optional dict of labels (e.g. {"git_branch": "unstable", "test_name": "set-get-100"})
        cpus: Optional CPU list to count, e.g. "2-5" for the server's pinned CPUs
            (toplev adds SMT siblings). The run records measured_scope and measured_cpus.
    """
    import time
    from datetime import datetime, timezone
    from topdown.collector import make_runner, resolve_collector
    from topdown.collector.toplev import check_toplev_available, check_perf_permissions
    from topdown.collector.process_resolver import resolve_pids
    from topdown.collector.labels import collect_auto_labels, merge_labels
    from topdown.storage.models import Run, Sample
    from topdown.analysis.bottleneck import find_bottlenecks, find_detail_bottlenecks, summarize_bottlenecks
    from topdown.units import lowest_mux

    config = get_config()
    collector = resolve_collector(config)

    cpu_list = None
    if cpus is not None:
        from topdown.collector.cpus import parse_cpu_list, validate_online

        if system_wide:
            return "Error: use either cpus or system_wide, not both"
        try:
            cpu_list = parse_cpu_list(cpus)
            validate_online(cpu_list)
        except ValueError as e:
            return f"Error: {e}"

    if collector == "stax":
        return "Stax collects sampling and scheduler data. Use collect_stax_profile with a PID; slot TMA is unavailable."
    if collector == "apple":
        from topdown.collector.apple import APPLE_COLLECTION_MESSAGE

        return APPLE_COLLECTION_MESSAGE + " Use collect_apple_profile to capture and store native Apple results through MCP."

    ok, msg = check_perf_permissions()
    if not ok:
        return f"Error: {msg}"

    if collector == "toplev":
        if not check_toplev_available(config.toplev_path):
            return f"Error: toplev not found at '{config.toplev_path}'. Install pmu-tools."
    else:
        from topdown.collector.perf_stat import check_perf_topdown_supported
        ok, msg = check_perf_topdown_supported()
        if not ok:
            return f"Error: {msg}"

    pids = []
    if not system_wide:
        pids = resolve_pids(process_name)
        if not pids:
            return f"Error: No process found matching '{process_name}'"

    auto_labels = collect_auto_labels(
        process_name, pids, level,
        collector=collector,
        toplev_path=config.toplev_path,
    )
    all_labels = merge_labels(auto_labels, labels or {})

    run = Run(process_name=process_name, level=level, system_wide=system_wide, labels=all_labels)
    try:
        runner = make_runner(config, pids=pids or None, system_wide=system_wide, level=level, cpus=cpu_list)
    except RuntimeError as e:
        return f"Error: {e}"

    start_time = time.time()
    try:
        toplev_samples = runner.run_and_parse(duration_seconds)
        from topdown.collector.csv_parser import sample_scope_labels
        from topdown.collector.cpus import record_measured_scope

        run.labels.update(sample_scope_labels(toplev_samples, config.toplev_cpu_type if collector == "toplev" else None))
        record_measured_scope(run, runner)
    except RuntimeError as e:
        return f"Error running collection: {e}"

    elapsed = time.time() - start_time
    run.ended_at = datetime.now(timezone.utc)
    run.duration_seconds = elapsed

    if not toplev_samples:
        return "Warning: No samples collected. Check toplev configuration."

    backend = _get_backend()
    try:
        backend.insert_run(run)
        samples = [
            Sample(
                run_id=run.run_id, timestamp=s.timestamp or 0.0, cpu=s.cpu,
                metric_name=s.metric_name, value=s.value, unit=s.unit, status=s.status,
            )
            for s in toplev_samples
        ]
        backend.insert_samples(samples)
        backend.update_run(run.run_id, run.ended_at, run.duration_seconds)

        metrics = backend.get_aggregated_metrics(run.run_id)
        summary = summarize_bottlenecks(
            find_bottlenecks(metrics, top_n=5), find_detail_bottlenecks(metrics, top_n=5), lowest_mux(metrics)
        )

        return (
            f"Collection complete.\n"
            f"Run ID: {run.run_id}\n"
            f"Process: {process_name} | Level: {level} | Duration: {elapsed:.1f}s\n"
            f"Samples: {len(samples)}\n"
            f"Labels: {len(all_labels)}\n\n"
            f"{summary}"
        )
    finally:
        backend.close()


@mcp.tool()
def query_bottlenecks(
    process_name: str | None = None,
    labels: dict[str, str] | None = None,
    last_hours: float = 24.0,
    min_percentage: float = 5.0,
    top_n: int = 10,
) -> str:
    """Query stored Top-Down data to find ranked CPU bottlenecks.

    Args:
        process_name: Filter by process name
        labels: Filter by labels (e.g. {"git_branch": "unstable", "test_name": "set-get-100"})
        last_hours: Time window in hours
        min_percentage: Minimum bottleneck percentage to include
        top_n: Maximum number of results
    """
    from topdown.analysis.bottleneck import (
        find_bottlenecks,
        find_detail_bottlenecks,
        summarize_bottlenecks,
    )
    from topdown.units import lowest_mux, mux_note

    backend = _get_backend()
    try:
        runs = backend.list_runs(process_name=process_name, labels=labels, last_hours=last_hours, limit=1)
        if not runs:
            return "No runs found matching filters."

        run = runs[0]
        if guidance := _apple_run_guidance(run):
            return guidance
        metrics = backend.get_aggregated_metrics(run.run_id)
        found = find_bottlenecks(metrics, top_n=top_n, min_percentage=min_percentage)
        details = find_detail_bottlenecks(metrics, top_n=top_n, min_percentage=min_percentage)

        if not found and not details:
            message = f"No bottlenecks above {min_percentage}% found."
            mux = lowest_mux(metrics)
            return message + (f"\n{mux_note(mux)}" if mux is not None else "")

        lines = [
            f"Run: {run.run_id} | {run.process_name} | L{run.level} | {run.started_at.strftime('%Y-%m-%d %H:%M')}",
            f"Labels: {', '.join(f'{k}={v}' for k, v in run.labels.items() if k in ('git_branch', 'test_name', 'topology', 'build_variant'))}",
            "",
            summarize_bottlenecks(found, details, lowest_mux(metrics)),
        ]
        return "\n".join(lines)
    finally:
        backend.close()


@mcp.tool()
def query_by_bottleneck(
    metric_name: str,
    min_pct: float = 5.0,
    labels: dict[str, str] | None = None,
    last_hours: float = 24.0,
) -> str:
    """Find which benchmarks/runs hit a specific TMA bottleneck.

    Returns runs where the specified metric exceeds the threshold, with their labels.

    Args:
        metric_name: TMA node name, matched exactly at any depth (e.g. 'DRAM_Bound',
            'L3_Bound', 'Backend_Bound.Memory_Bound'). If no node has that exact name,
            falls back to a case-insensitive substring match and says so.
        min_pct: Minimum value, in the node's own unit (slots, clocks, stalls...)
        labels: Optional label filters
        last_hours: Time window in hours
    """
    import json

    from topdown.storage.base import DEFAULT_NODE_LIMIT, MATCH_SUBSTRING
    from topdown.units import format_value, node_query_empty_message, node_query_header, truncated_note

    if not metric_name:
        return "metric_name is required (e.g. 'DRAM_Bound')."
    backend = _get_backend()
    try:
        results, match, truncated = backend.find_runs_by_node(
            metric_name, min_pct=min_pct, labels=labels, last_hours=last_hours,
        )
        substring = match == MATCH_SUBSTRING
        if not results:
            return node_query_empty_message(metric_name, min_pct, substring)

        lines = [node_query_header(metric_name, min_pct, substring) + "\n"]
        for r in results:
            run_labels = r.get("labels", "{}")
            if isinstance(run_labels, str):
                run_labels = json.loads(run_labels)
            interesting = {k: v for k, v in run_labels.items()
                          if k in ("git_branch", "git_hash", "test_name", "topology", "build_variant", "client_tool")}
            label_str = ", ".join(f"{k}={v}" for k, v in interesting.items())
            lines.append(
                f"  {r['run_id']} | {r.get('metric_name', '')} "
                f"{format_value(r.get('avg_value', 0), r.get('unit'))} | "
                f"{r.get('process_name', '')} | {label_str}"
            )
        if truncated:
            lines.append("\n" + truncated_note(DEFAULT_NODE_LIMIT))
        return "\n".join(lines)
    finally:
        backend.close()


@mcp.tool()
def get_funnel(
    run_id: str | None = None,
    process_name: str | None = None,
    labels: dict[str, str] | None = None,
    level: int = 3,
) -> str:
    """Get VTune-style pipeline slot funnel showing where 100% of CPU slots go.

    Shows the hierarchical breakdown: what percentage is useful work (Retiring)
    vs wasted in Frontend_Bound, Bad_Speculation, Backend_Bound.

    Args:
        run_id: Specific run ID (or use process_name/labels to find latest)
        process_name: Filter by process name
        labels: Filter by labels
        level: Max TMA level to drill down to (1-6)
    """
    from topdown.analysis.funnel import build_funnel, format_funnel_text

    backend = _get_backend()
    try:
        if run_id:
            run = backend.get_run(run_id)
            if not run:
                return f"Run '{run_id}' not found."
        else:
            runs = backend.list_runs(process_name=process_name, labels=labels, limit=1)
            if not runs:
                return "No runs found matching filters."
            run = runs[0]

        if guidance := _apple_run_guidance(run):
            return guidance
        metrics = backend.get_aggregated_metrics(run.run_id)
        if not metrics:
            return "No metrics found for this run."

        result = build_funnel(metrics, max_level=level)
        header = f"Run: {run.run_id} | {run.process_name} | L{run.level}\n\n"
        return header + format_funnel_text(result)
    finally:
        backend.close()


@mcp.tool()
def compare_funnel(
    run_id_a: str,
    run_id_b: str,
    label_a: str = "Baseline",
    label_b: str = "Comparison",
    level: int = 2,
) -> str:
    """Compare two runs as a side-by-side TMA funnel with deltas.

    Shows the full pipeline slot breakdown for both runs in columns,
    with a delta column highlighting what changed. This is the best
    view for understanding how an optimization shifted CPU behavior.

    Args:
        run_id_a: Baseline run ID
        run_id_b: Comparison run ID
        label_a: Column label for baseline (default "Baseline")
        label_b: Column label for comparison (default "Comparison")
        level: Max TMA level to drill down to (1-6, default 2)
    """
    from topdown.analysis.funnel import build_funnel, format_funnel_comparison

    backend = _get_backend()
    try:
        run_a = backend.get_run(run_id_a)
        run_b = backend.get_run(run_id_b)
        if not run_a:
            return f"Run '{run_id_a}' not found."
        if not run_b:
            return f"Run '{run_id_b}' not found."

        if guidance := _apple_run_guidance(run_a, run_b):
            return guidance
        metrics_a = backend.get_aggregated_metrics(run_a.run_id)
        metrics_b = backend.get_aggregated_metrics(run_b.run_id)

        funnel_a = build_funnel(metrics_a, max_level=level)
        funnel_b = build_funnel(metrics_b, max_level=level)

        header = (
            f"A: {run_a.run_id} | {run_a.labels.get('git_branch', '?')} | "
            f"{run_a.labels.get('test_name', '?')}\n"
            f"B: {run_b.run_id} | {run_b.labels.get('git_branch', '?')} | "
            f"{run_b.labels.get('test_name', '?')}\n\n"
        )
        return header + format_funnel_comparison(funnel_a, funnel_b, label_a, label_b)
    finally:
        backend.close()


@mcp.tool()
def compare_runs(run_id_a: str, run_id_b: str) -> str:
    """Compare two profiling runs and show metric deltas.

    Shows what got better/worse between two runs.

    Args:
        run_id_a: First run ID (baseline)
        run_id_b: Second run ID (comparison)
    """
    from topdown.analysis.compare import compare_runs as do_compare, summarize_comparison

    backend = _get_backend()
    try:
        run_a = backend.get_run(run_id_a)
        run_b = backend.get_run(run_id_b)
        if not run_a:
            return f"Run '{run_id_a}' not found."
        if not run_b:
            return f"Run '{run_id_b}' not found."

        if guidance := _apple_run_guidance(run_a, run_b):
            return guidance
        metrics_a = backend.get_aggregated_metrics(run_a.run_id)
        metrics_b = backend.get_aggregated_metrics(run_b.run_id)

        deltas = do_compare(metrics_a, metrics_b)
        if not deltas:
            return "No significant differences found." + _comparison_mux_note(metrics_a, metrics_b)

        return (
            f"Comparing {run_a.run_id} (baseline) vs {run_b.run_id}\n\n"
            + summarize_comparison(deltas)
            + _comparison_mux_note(metrics_a, metrics_b)
        )
    finally:
        backend.close()


@mcp.tool()
def compare_by_labels(
    label_a: dict[str, str],
    label_b: dict[str, str],
    process_name: str | None = None,
) -> str:
    """Compare the latest runs matching two different label sets.

    Useful for A/B comparisons like release vs debug, or branch A vs branch B.

    Args:
        label_a: Labels for baseline run (e.g. {"build_variant": "release"})
        label_b: Labels for comparison run (e.g. {"build_variant": "debug"})
        process_name: Optional process name filter
    """
    from topdown.analysis.compare import compare_runs as do_compare, summarize_comparison

    backend = _get_backend()
    try:
        runs_a = backend.list_runs(process_name=process_name, labels=label_a, limit=1)
        runs_b = backend.list_runs(process_name=process_name, labels=label_b, limit=1)

        if not runs_a:
            return f"No run found matching labels: {label_a}"
        if not runs_b:
            return f"No run found matching labels: {label_b}"

        run_a, run_b = runs_a[0], runs_b[0]
        if guidance := _apple_run_guidance(run_a, run_b):
            return guidance
        metrics_a = backend.get_aggregated_metrics(run_a.run_id)
        metrics_b = backend.get_aggregated_metrics(run_b.run_id)

        deltas = do_compare(metrics_a, metrics_b)
        if not deltas:
            return "No significant differences found." + _comparison_mux_note(metrics_a, metrics_b)

        label_str_a = ", ".join(f"{k}={v}" for k, v in label_a.items())
        label_str_b = ", ".join(f"{k}={v}" for k, v in label_b.items())
        return (
            f"Comparing [{label_str_a}] vs [{label_str_b}]\n\n"
            + summarize_comparison(deltas)
            + _comparison_mux_note(metrics_a, metrics_b)
        )
    finally:
        backend.close()


@mcp.tool()
def explain_metric(metric_name: str) -> str:
    """Explain a TMA metric: what it measures, typical causes, and tuning hints.

    Works with full paths (e.g. 'Backend_Bound.Memory_Bound.DRAM_Bound')
    or leaf names (e.g. 'DRAM_Bound').

    Args:
        metric_name: TMA metric name to explain
    """
    from topdown.knowledge import get_metric_info
    from topdown.units import MUX_EXPLANATION, is_quality_metric

    if is_quality_metric(metric_name):
        return f"## {metric_name}\nData-quality indicator, not a TMA node.\n\n{MUX_EXPLANATION}"
    info = get_metric_info(metric_name)
    if not info:
        return f"Unknown metric '{metric_name}'. Use a full path like 'Backend_Bound.Memory_Bound' or a leaf name like 'DRAM_Bound'."

    lines = [
        f"## {metric_name}",
        f"Level: {info.get('level', '?')} | Parent: {info.get('parent', 'None')}",
        "",
        info.get("description", "No description available."),
        "",
    ]

    causes = info.get("typical_causes", [])
    if causes:
        lines.append("### Typical Causes")
        for c in causes:
            lines.append(f"  - {c}")
        lines.append("")

    hints = info.get("tuning_hints", [])
    if hints:
        lines.append("### Tuning Hints")
        for h in hints:
            lines.append(f"  - {h}")

    return "\n".join(lines)


@mcp.tool()
def list_profiling_runs(
    process_name: str | None = None,
    labels: dict[str, str] | None = None,
    last_hours: float = 24.0,
) -> str:
    """List recent Top-Down profiling runs.

    Args:
        process_name: Filter by process name
        labels: Filter by labels
        last_hours: Time window in hours (default 24)
    """
    backend = _get_backend()
    try:
        runs = backend.list_runs(process_name=process_name, labels=labels, last_hours=last_hours, limit=20)
        if not runs:
            return "No runs found."

        lines = ["Recent profiling runs:\n"]
        for r in runs:
            interesting = {k: v for k, v in r.labels.items()
                          if k in ("git_branch", "test_name", "topology", "build_variant")}
            label_str = ", ".join(f"{k}={v}" for k, v in interesting.items()) if interesting else ""
            kind = "Stax samples/waits" if r.labels.get("collector") == "stax" else f"Apple {r.labels.get('measurement_kind', 'native')}" if r.labels.get("collector") == "apple" else f"L{r.level}"
            lines.append(
                f"  {r.run_id} | {r.started_at.strftime('%Y-%m-%d %H:%M')} | "
                f"{r.process_name} | {kind} | {r.duration_seconds:.1f}s"
                + (f" | {label_str}" if label_str else "")
            )
        return "\n".join(lines)
    finally:
        backend.close()


@mcp.tool()
def export_topdown_run(run_id: str) -> dict:
    """Export a stored Linux TMA run, with all its samples, as a self-describing JSON document.

    The result has the shape {"format": "topdown-run", "version": 1, "producer": {...},
    "run": {...metadata and labels...}, "samples": [...]}. Pass it unchanged to
    import_topdown_run on another topdown MCP server (or save it and run
    `topdown import FILE`) to copy the run there. Apple and Stax runs cannot be exported.
    Returns {"error": ...} if the run does not exist.

    Args:
        run_id: ID of the run to export (see list_profiling_runs)
    """
    from topdown.transfer import export_run

    backend = _get_backend()
    try:
        return export_run(backend, run_id)
    except ValueError as exc:
        return {"error": str(exc)}
    finally:
        backend.close()


def _tenant_labels(ctx: Context | None) -> dict[str, str]:
    """The tenant label taken from the proxy-set request header; refuses the request without it."""
    header = tenant_header()
    if header is None:
        return {}
    request = None
    if ctx is not None:
        try:
            request = ctx.request_context.request
        except ValueError:
            request = None
    values = request.headers.getlist(header) if request is not None and hasattr(request, "headers") else []
    if len(values) != 1 or not TENANT_PATTERN.fullmatch(values[0]):
        raise ValueError(
            "Import refused: this server requires a tenant set by its reverse proxy, and the request "
            "carried no valid tenant header. Connect through the server's public URL."
        )
    return {TENANT_LABEL: values[0]}


def _import_document(document, extra_labels: dict[str, str]) -> dict:
    from topdown.transfer import import_run

    try:
        backend = _get_backend()
    except Exception:
        logger.exception("import_topdown_run: storage unavailable")
        return {"error": "Import failed: the server's storage is unavailable."}
    try:
        return import_run(backend, document, extra_labels)
    except ValueError as exc:
        return {"error": str(exc)}
    except Exception:
        logger.exception("import_topdown_run: storage error")
        return {"error": "Import failed because of a storage error on the server."}
    finally:
        backend.close()


@mcp.tool()
async def import_topdown_run(run: dict[str, Any], ctx: Context = None) -> dict:
    """Store a Linux TMA run that was collected on another machine.

    Pass the whole document produced by `topdown export --run-id ID` or by
    export_topdown_run: {"format": "topdown-run", "version": 1, "run": {...}, "samples": [...]}.
    The server validates it, assigns a new run_id (the original is kept as the
    label source_run_id) and adds the labels imported=true and import_sha256.
    Importing the same document again does not create a second run: the result
    then has duplicate=true and the run_id of the existing run.

    Returns {"run_id", "samples", "duplicate", "source_run_id", "process_name",
    "started_at", "labels"} or {"error": "..."} explaining what is wrong with the
    document. The run keeps its original started_at, so pass a large enough
    last_hours to list_profiling_runs/query_bottlenecks to see older runs, or use
    the returned run_id with get_funnel/compare_runs.

    Args:
        run: The topdown-run JSON document (an object, not a string or file path)
    """
    import anyio

    try:
        extra = _tenant_labels(ctx)
    except ValueError as exc:
        return {"error": str(exc)}
    return await anyio.to_thread.run_sync(_import_document, run, extra)


# ──────────────────────────── Resources ────────────────────────────


@mcp.resource("topdown://runs/{run_id}/tree")
def run_tree(run_id: str) -> str:
    """Full hierarchical TMA tree for a specific run."""
    from topdown.analysis.topdown_tree import build_tree, format_tree_text

    backend = _get_backend()
    try:
        run = backend.get_run(run_id)
        if run is not None and (guidance := _apple_run_guidance(run)):
            return guidance
        metrics = backend.get_aggregated_metrics(run_id)
        if not metrics:
            return f"No metrics for run {run_id}"
        from topdown.units import lowest_mux, mux_note

        text = format_tree_text(build_tree(metrics))
        mux = lowest_mux(metrics)
        return f"{text}\n\n{mux_note(mux)}" if mux is not None else text
    finally:
        backend.close()


@mcp.resource("topdown://metrics")
def all_metrics() -> str:
    """List of all known TMA metrics with short descriptions.

    Selects the Intel or AMD knowledge base automatically via
    ``/proc/cpuinfo`` vendor_id.
    """
    from topdown.knowledge import active_vendor, list_all_metrics, get_metric_info

    vendor = active_vendor()
    names = list_all_metrics()
    header = f"All known TMA metrics (vendor={vendor}):\n"
    lines = [header]
    for name in names:
        info = get_metric_info(name)
        if not isinstance(info, dict) or "description" not in info:
            continue
        desc = info.get("description", "")[:80]
        lines.append(f"  L{info.get('level', '?')} {name}: {desc}")
    return "\n".join(lines)


@mcp.resource("topdown://methodology")
def methodology() -> str:
    """CPU/GPU profiling methodology, including native Apple scopes and measurement limits."""
    from topdown.knowledge.methodology import get_methodology
    return get_methodology()


# ──────────────────────────── Server entry ────────────────────────────


def _register_tools_and_resources(target: FastMCP, profile: str = "full"):
    """Register the profile's tools, and the resources, on a new FastMCP instance.

    Tools outside the profile are never registered, so a client cannot call them.
    """
    from topdown.collector.apple_runtime import worker

    # (tool, None) registers it directly; (tool, capture) runs it on the Apple/Stax worker pool.
    tools = [
        (collect_topdown, None),
        (stax_doctor, False),
        (import_stax_result, False),
        (collect_stax_profile, True),
        (query_stax_result, False),
        (get_stax_hotspots, False),
        (get_stax_thread_waits, False),
        (get_stax_target_spans, False),
        (apple_doctor, False),
        (import_apple_result, False),
        (collect_apple_profile, True),
        (query_apple_result, False),
        (get_apple_hotspots, False),
        (collect_apple_gpu_profile, True),
        (profile_apple_gpu_trace, True),
        (get_apple_gpu_report, False),
        (query_bottlenecks, None),
        (query_by_bottleneck, None),
        (get_funnel, None),
        (compare_funnel, None),
        (compare_runs, None),
        (compare_by_labels, None),
        (explain_metric, None),
        (list_profiling_runs, None),
        (export_topdown_run, None),
        (import_topdown_run, None),
    ]
    hosted = profile == "hosted"
    for function, capture in tools:
        if hosted and function.__name__ not in HOSTED_TOOLS:
            continue
        if hosted:
            function = _hosted(function)
        target.tool()(function if capture is None else worker(function, capture=capture))
    # Resources. topdown://metrics reads the server's /proc/cpuinfo, which says nothing about stored runs.
    target.resource("topdown://runs/{run_id}/tree")(_hosted(run_tree) if hosted else run_tree)
    if not hosted:
        target.resource("topdown://metrics")(all_metrics)
    target.resource("topdown://methodology")(_hosted(methodology) if hosted else methodology)


def build_server(profile: str = "full", host: str = "localhost", port: int = 8000) -> FastMCP:
    """A FastMCP instance with auth/transport settings from the environment and the profile's tools."""
    server = _create_mcp(host=host, port=port, profile=profile)
    _register_tools_and_resources(server, profile)
    return server


def run_server(transport: str = "stdio", host: str = "localhost", port: int = 8000):
    """Start the MCP server. Raises ValueError for invalid server settings before serving."""
    from topdown.auth import AuthConfig
    from topdown.mcp_runtime import run_stdio, serve_stdio

    profile = check_server_settings()
    if profile == "hosted":
        install_log_redaction()
    auth_config = AuthConfig.from_env()

    if transport == "http":
        # Create a new MCP instance with auth for HTTP transport
        build_server(profile, host=host, port=port).run(transport="streamable-http")
        return
    if auth_config.is_enabled:
        logging.getLogger(__name__).warning(
            "Auth mode '%s' is enabled but stdio transport doesn't use HTTP auth. "
            "Auth is only enforced on HTTP transport.",
            auth_config.mode,
        )
    server = mcp if profile == "full" else build_server(profile)
    run_stdio(lambda: serve_stdio(server))
