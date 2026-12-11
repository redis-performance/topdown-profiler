"""CPU-list parsing and the measured scope each collector records."""

import re
from pathlib import Path

SYSFS_CPU_ROOT = Path("/sys/devices/system/cpu")
SYSFS_PMU_ROOT = Path("/sys/devices")

_RANGE = re.compile(r"^(\d+)(?:-(\d+))?$")

# Linux caps NR_CPUS at 8192; the bound stops a typo from expanding a huge range.
MAX_CPU = 8191


def parse_cpu_list(text: str) -> list[int]:
    """Parse a Linux CPU list such as ``0-3,8,10-11`` into sorted unique CPUs."""
    cpus: set[int] = set()
    for part in text.strip().split(","):
        m = _RANGE.match(part.strip())
        if not m:
            raise ValueError(f"Invalid CPU list '{text}': expected e.g. 0-3,8")
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) is not None else start
        if end < start:
            raise ValueError(f"Invalid CPU range '{part.strip()}' in '{text}'")
        if end > MAX_CPU:
            raise ValueError(f"CPU {end} in '{text}' exceeds the Linux maximum of {MAX_CPU}")
        cpus.update(range(start, end + 1))
    return sorted(cpus)


def format_cpu_list(cpus: list[int]) -> str:
    """Format CPUs as a compact Linux CPU list (``0-3,8``)."""
    ordered = sorted(set(cpus))
    parts: list[str] = []
    i = 0
    while i < len(ordered):
        j = i
        while j + 1 < len(ordered) and ordered[j + 1] == ordered[j] + 1:
            j += 1
        parts.append(str(ordered[i]) if i == j else f"{ordered[i]}-{ordered[j]}")
        i = j + 1
    return ",".join(parts)


def validate_online(cpus: list[int], sysfs_root: Path | None = None) -> None:
    """Reject CPUs that are not online, so a typo cannot silently measure nothing."""
    online_file = (sysfs_root or SYSFS_CPU_ROOT) / "online"
    try:
        online = set(parse_cpu_list(online_file.read_text()))
    except OSError:
        return
    missing = [c for c in cpus if c not in online]
    if missing:
        raise ValueError(f"CPU(s) {format_cpu_list(missing)} are not online")


def with_smt_siblings(cpus: list[int], sysfs_root: Path | None = None) -> list[int]:
    """Add each CPU's SMT siblings, read from the host topology.

    toplev attributes core-level TMA slots across both hyperthreads, so a
    CPU list that splits a core would be incomplete.
    """
    root = sysfs_root or SYSFS_CPU_ROOT
    result = set(cpus)
    for cpu in cpus:
        path = root / f"cpu{cpu}" / "topology" / "thread_siblings_list"
        try:
            result.update(parse_cpu_list(path.read_text()))
        except OSError as e:
            raise RuntimeError(f"Cannot read SMT siblings of CPU {cpu} from {path}: {e}") from e
    return sorted(result)


def pmu_cpus(cpu_type: str, sysfs_root: Path | None = None) -> list[int] | None:
    """CPUs covered by a hybrid PMU (``cpu_core`` or ``cpu_atom``); None on non-hybrid hosts."""
    path = (sysfs_root or SYSFS_PMU_ROOT) / f"cpu_{cpu_type}" / "cpus"
    try:
        return parse_cpu_list(path.read_text())
    except OSError:
        return None


def record_measured_scope(run, runner) -> None:
    """Store what the runner counted, so system_wide never describes a PID label."""
    measured_scope = getattr(runner, "measured_scope", None)
    if measured_scope is None:
        return
    labels = measured_scope()
    run.labels.update(labels)
    run.system_wide = labels["measured_scope"] == "system"


def scope_labels(scope: str, cpus: list[int] | None = None) -> dict[str, str]:
    """Labels describing what a collector actually counted.

    ``scope`` is ``system`` (every CPU), ``cpus`` (only ``cpus``) or
    ``process`` (counters follow the target threads on any CPU, so
    ``measured_cpus`` is empty).
    """
    if scope == "system":
        measured = "all"
    elif scope == "cpus":
        measured = format_cpu_list(cpus or [])
    else:
        measured = ""
    return {"measured_scope": scope, "measured_cpus": measured}
