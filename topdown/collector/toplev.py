"""Subprocess wrapper for toplev.py."""

import logging
import signal
import subprocess
from dataclasses import dataclass, field

from topdown.collector.cpus import format_cpu_list, pmu_cpus, scope_labels, with_smt_siblings
from topdown.collector.csv_parser import ToplevSample, parse_output, sample_scope_labels

logger = logging.getLogger(__name__)


@dataclass
class ToplevOptions:
    level: int = 2
    interval_ms: int = 1000
    pids: list[int] | None = None
    system_wide: bool = False
    extra_args: list[str] = field(default_factory=list)
    cpu_type: str | None = None
    cpus: list[int] | None = None


# Only node-set tuning options may be passed through; the TMA level comes from --level so the stored
# run level stays truthful. toplev forwards unknown options to perf (e.g. --tid) and accepts
# abbreviated or bundled forms, so anything outside this list could change what is counted while
# the run records the wrapper's scope. --no-multiplex can rerun the workload once per counter group,
# producing different measurement windows and potentially exceeding the wrapper timeout.
_TUNING_WITH_VALUE = ("--nodes", "--metric-group", "--idle-threshold")
_TUNING_FLAGS = ("--pinned", "--verbose", "-v", "--no-desc")


def _reject_scope_args(extra_args: list[str]) -> None:
    pending = None
    for arg in extra_args:
        if pending:
            if arg.startswith("-"):
                # argparse treats a separate dash-prefixed token as a new option.
                raise RuntimeError(f"TOPDOWN_TOPLEV_EXTRA_ARGS: write {pending}={arg}, not '{pending} {arg}'")
            pending = None
            continue
        name = arg.split("=", 1)[0]
        if name in _TUNING_WITH_VALUE:
            pending = None if "=" in arg else name
        elif arg not in _TUNING_FLAGS:
            raise RuntimeError(
                f"TOPDOWN_TOPLEV_EXTRA_ARGS accepts only node-set options "
                f"({', '.join(_TUNING_WITH_VALUE + _TUNING_FLAGS)}); got {arg}. "
                "Set the level with --level and the scope with --cpus, --system-wide or TOPDOWN_TOPLEV_CPU_TYPE"
            )
    if pending:
        raise RuntimeError(f"TOPDOWN_TOPLEV_EXTRA_ARGS: {pending} needs a value")


class ToplevRunner:
    def __init__(self, toplev_path: str, options: ToplevOptions):
        self.toplev_path = toplev_path
        self.options = options
        self._measured_cpus: list[int] | None = None
        _reject_scope_args(options.extra_args)
        if options.cpus and options.cpu_type:
            covered = pmu_cpus(options.cpu_type)
            outside = sorted(set(options.cpus) - set(covered)) if covered is not None else []
            if outside:
                raise RuntimeError(
                    f"CPU(s) {format_cpu_list(outside)} are not {options.cpu_type} CPUs, "
                    f"so toplev --cputype {options.cpu_type} would not count them"
                )

    def measured_cpus(self) -> list[int] | None:
        """CPUs passed to ``-C``: the requested CPUs plus their SMT siblings."""
        if self.options.cpus:
            if self._measured_cpus is None:
                self._measured_cpus = with_smt_siblings(self.options.cpus)
            return self._measured_cpus
        if self.options.pids:
            return [0]
        return None

    def measured_scope(self) -> dict[str, str]:
        cpus = self.measured_cpus()
        if cpus is not None:
            return scope_labels("cpus", cpus)
        if self.options.system_wide:
            # On a hybrid host --cputype counts only that PMU's CPUs, not the whole machine.
            covered = pmu_cpus(self.options.cpu_type) if self.options.cpu_type else None
            if covered is not None:
                return scope_labels("cpus", covered)
            return scope_labels("system")
        return scope_labels("process")

    def build_command(self) -> list[str]:
        """Build the toplev command line."""
        cmd = [
            self.toplev_path,
            f"-l{self.options.level}",
            f"-I{self.options.interval_ms}",
            "-x,",  # CSV output with comma delimiter
            "--no-desc",  # Skip metric descriptions in output
            "-v",  # Show all nodes, not just bottlenecks above threshold
        ]
        if self.options.cpu_type is not None:
            if self.options.cpu_type not in {"core", "atom"}:
                raise RuntimeError("TOPDOWN_TOPLEV_CPU_TYPE must be core or atom")
            cmd.extend(["--cputype", self.options.cpu_type])

        if self.options.cpus:
            cmd.extend(["-C", format_cpu_list(self.measured_cpus())])
        elif self.options.pids:
            # Use -C 0 (CPU-pinned) instead of --pid for processes running
            # inside Docker containers with cgroup namespaces. toplev's
            # --pid mode fails to find threads for cgroup-scoped processes
            # on many-core systems. -C 0 monitors the CPU where the server
            # process is pinned (coordinator pins redis-server to CPU 0).
            cmd.extend(["-C", "0"])
        elif self.options.system_wide:
            cmd.append("-a")

        cmd.extend(self.options.extra_args)
        return cmd

    def run(self, duration_seconds: int) -> tuple[str, str]:
        """Run toplev for a duration, return (stdout, stderr).

        Appends ``-- sleep <duration>`` so toplev exits naturally after the
        collection window.  The timeout buffer (duration + 120s) handles
        slow PMU event list downloads on first run and perf stat startup
        on many-core systems (96+ cores on Sapphire Rapids).
        """
        cmd = self.build_command()
        # Tell toplev how long to collect by running a sleep workload.
        # Without this, toplev in -C / -a mode runs indefinitely.
        cmd.extend(["--", "sleep", str(duration_seconds)])
        logger.info("Running: %s", " ".join(cmd))

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            try:
                stdout, stderr = proc.communicate(
                    timeout=duration_seconds + 120,
                )
            except subprocess.TimeoutExpired:
                proc.send_signal(signal.SIGINT)
                try:
                    stdout, stderr = proc.communicate(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    stdout, stderr = proc.communicate(timeout=5)

            return stdout, stderr

        except FileNotFoundError:
            raise RuntimeError(
                f"toplev not found at '{self.toplev_path}'. "
                "Install pmu-tools: pip install pmu-tools or clone https://github.com/andikleen/pmu-tools"
            )

    def run_and_parse(self, duration_seconds: int) -> list[ToplevSample]:
        """Run toplev and return parsed samples.

        toplev writes CSV data to stderr (via perf stat) and
        informational text to stdout.
        """
        stdout, stderr = self.run(duration_seconds)

        if stderr:
            for line in stderr.strip().splitlines():
                if "error" in line.lower() or "warning" in line.lower():
                    logger.warning("toplev: %s", line)

        # toplev outputs CSV data on stderr, not stdout
        samples = parse_output(stderr)
        if not samples and stdout:
            # Fallback: some toplev versions may write to stdout
            samples = parse_output(stdout)
        sample_scope_labels(samples, self.options.cpu_type)
        logger.info("Parsed %d samples from toplev output", len(samples))
        return samples


def check_toplev_available(toplev_path: str = "toplev.py") -> bool:
    """Check if toplev is available and runnable."""
    try:
        result = subprocess.run(
            [toplev_path, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def check_perf_permissions() -> tuple[bool, str]:
    """Check if perf_event_paranoid allows PMU access."""
    try:
        with open("/proc/sys/kernel/perf_event_paranoid", "r") as f:
            level = int(f.read().strip())
        if level <= 1:
            return True, f"perf_event_paranoid={level}"
        return False, (
            f"perf_event_paranoid={level} (too restrictive). "
            "Run: sudo sysctl kernel.perf_event_paranoid=1"
        )
    except (FileNotFoundError, PermissionError, ValueError):
        return False, "Cannot read /proc/sys/kernel/perf_event_paranoid"


