"""CPU scope: --cpus reaches each scope-forcing collector and runs record what was counted."""

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from topdown.collector import cpus as cpus_mod
from topdown.collector.cpus import format_cpu_list, parse_cpu_list, scope_labels, validate_online, with_smt_siblings
from topdown.collector.perf_stat import PerfStatOptions, PerfStatRunner
from topdown.collector.toplev import ToplevOptions, ToplevRunner
from topdown.collector.uprof_pcm import UprofPcmOptions, UprofPcmRunner
from topdown.config import TopdownConfig

CAPTURE = (Path(__file__).parent / "test_data/toplev_csv_hybrid_core.csv").read_text()


@pytest.fixture
def sysfs(tmp_path, monkeypatch):
    """Eight online CPUs on four cores; CPU n's sibling is n+4."""
    (tmp_path / "online").write_text("0-7\n")
    for cpu in range(8):
        topo = tmp_path / f"cpu{cpu}" / "topology"
        topo.mkdir(parents=True)
        core = cpu % 4
        topo.joinpath("thread_siblings_list").write_text(f"{core},{core + 4}\n")
    monkeypatch.setattr(cpus_mod, "SYSFS_CPU_ROOT", tmp_path)
    return tmp_path


@pytest.mark.parametrize("text,expected", [
    ("3", [3]), ("0-3,8", [0, 1, 2, 3, 8]), (" 5,1-2,2 ", [1, 2, 5]),
])
def test_cpu_list_round_trips(text, expected):
    assert parse_cpu_list(text) == expected
    assert parse_cpu_list(format_cpu_list(expected)) == expected


@pytest.mark.parametrize("text", ["", "a", "3-1", "1,,2", "-1", "1-", "0-4000000000", "8192"])
def test_invalid_cpu_list_is_rejected(text):
    with pytest.raises(ValueError):
        parse_cpu_list(text)


def test_offline_cpu_is_rejected(sysfs):
    validate_online([0, 7])
    with pytest.raises(ValueError, match="8-9 are not online"):
        validate_online([1, 8, 9])


def test_smt_siblings_come_from_topology(sysfs):
    assert with_smt_siblings([1, 2]) == [1, 2, 5, 6]
    with pytest.raises(RuntimeError, match="SMT siblings of CPU 9"):
        with_smt_siblings([9])


def test_toplev_counts_requested_cpus_with_siblings(sysfs):
    runner = ToplevRunner("toplev.py", ToplevOptions(pids=[42], cpus=[1, 2]))
    cmd = runner.build_command()
    assert cmd[cmd.index("-C") + 1] == "1-2,5-6"
    assert cmd.count("-C") == 1 and "-a" not in cmd
    assert runner.measured_scope() == {"measured_scope": "cpus", "measured_cpus": "1-2,5-6"}


@pytest.mark.parametrize("options,argv,scope", [
    (ToplevOptions(pids=[42]), ["-C", "0"], scope_labels("cpus", [0])),
    (ToplevOptions(system_wide=True), ["-a"], scope_labels("system")),
])
def test_toplev_default_scope_is_unchanged_and_recorded(options, argv, scope):
    runner = ToplevRunner("toplev.py", options)
    cmd = runner.build_command()
    assert cmd[-len(argv):] == argv
    assert runner.measured_scope() == scope


def test_toplev_extra_args_come_from_env(monkeypatch):
    from topdown.collector import make_runner

    monkeypatch.setenv("TOPDOWN_TOPLEV_EXTRA_ARGS", "--nodes '+Frontend_Bound*/3' --no-multiplex")
    config = TopdownConfig.from_env()
    config.collector = "toplev"
    cmd = make_runner(config, [42], False, 2).build_command()
    assert cmd[-3:] == ["--nodes", "+Frontend_Bound*/3", "--no-multiplex"]


@pytest.mark.parametrize("extra", ["-C 8", "-C8", "--cpu=8", "-a", "--core S0-C0", "--pid 7", "-p123",
                                   "--cputype=core", "--cputype atom", "-vC8", "--cput=core", "--al",
                                   "--tid=123", "--import old.csv", "sleep", "-l1", "--level=3"])
def test_toplev_extra_args_cannot_change_the_scope(extra):
    with pytest.raises(RuntimeError, match="accepts only node-set options"):
        ToplevRunner("toplev.py", ToplevOptions(cpus=[2], extra_args=extra.split()))


@pytest.mark.parametrize("extra,message", [
    (["--nodes", "-Frontend_Bound"], "write --nodes=-Frontend_Bound"),
    (["--nodes"], "needs a value"),
])
def test_toplev_extra_args_reject_values_toplev_cannot_parse(extra, message):
    with pytest.raises(RuntimeError, match=message):
        ToplevRunner("toplev.py", ToplevOptions(extra_args=extra))


def test_toplev_extra_args_allow_node_tuning(sysfs):
    extra = ["--nodes=-Frontend_Bound", "--nodes", "+Backend_Bound", "--metric-group", "TopdownL1",
             "--idle-threshold=5", "--no-multiplex", "--pinned", "-v"]
    assert ToplevRunner("toplev.py", ToplevOptions(cpus=[2], extra_args=extra)).build_command()[-len(extra):] == extra


def test_toplev_rejects_cpus_outside_the_selected_hybrid_pmu(sysfs, tmp_path, monkeypatch):
    pmu = tmp_path / "pmu"
    (pmu / "cpu_core").mkdir(parents=True)
    (pmu / "cpu_core" / "cpus").write_text("0-1,4-5\n")
    monkeypatch.setattr(cpus_mod, "SYSFS_PMU_ROOT", pmu)
    ToplevRunner("toplev.py", ToplevOptions(cpus=[1], cpu_type="core"))
    with pytest.raises(RuntimeError, match="2-3 are not core CPUs"):
        ToplevRunner("toplev.py", ToplevOptions(cpus=[1, 2, 3], cpu_type="core"))
    whole = ToplevRunner("toplev.py", ToplevOptions(system_wide=True, cpu_type="core"))
    assert whole.build_command()[-1] == "-a"
    assert whole.measured_scope() == {"measured_scope": "cpus", "measured_cpus": "0-1,4-5"}


@pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
def test_perf_stat_counts_requested_cpus_instead_of_pids(machine, monkeypatch):
    monkeypatch.setattr("platform.machine", lambda: machine)
    runner = PerfStatRunner(PerfStatOptions(pids=[42], cpus=[2, 3, 4, 5]))
    cmd = runner.build_command()
    assert cmd[cmd.index("-a"):cmd.index("-a") + 3] == ["-a", "-C", "2-5"]
    assert "-p" not in cmd
    assert runner.measured_scope() == scope_labels("cpus", [2, 3, 4, 5])


def test_perf_stat_cpu_scope_uses_a_bounded_workload(monkeypatch):
    seen = {}

    class FakeProc:
        def communicate(self, timeout):
            return "", ""

    def fake_popen(cmd, **kwargs):
        seen["cmd"] = cmd
        return FakeProc()

    monkeypatch.setattr("platform.machine", lambda: "aarch64")
    monkeypatch.setattr("subprocess.Popen", fake_popen)
    runner = PerfStatRunner(PerfStatOptions(pids=[42], cpus=[2]))
    monkeypatch.setattr(runner, "probe_arm_process_scope", lambda: pytest.fail("probe must not run"))
    runner.run(3)
    assert seen["cmd"][-3:] == ["--", "sleep", "3"]


@pytest.mark.parametrize("machine,scope", [("x86_64", "process"), ("aarch64", "system")])
def test_perf_stat_records_default_scope(machine, scope, monkeypatch):
    monkeypatch.setattr("platform.machine", lambda: machine)
    assert PerfStatRunner(PerfStatOptions(pids=[42])).measured_scope()["measured_scope"] == scope


def test_uprof_counts_requested_cores(tmp_path):
    fake = tmp_path / "AMDuProfPcm"
    fake.write_text("#!/bin/sh\n")
    scoped = UprofPcmRunner(UprofPcmOptions(uprof_pcm_path=str(fake), pids=[42], cpus=[0, 1, 2, 3]))
    cmd = scoped.build_command("/tmp/out.csv", 5)
    assert cmd[cmd.index("-c") + 1] == "core=0-3" and "-a" not in cmd
    assert scoped.measured_scope() == scope_labels("cpus", [0, 1, 2, 3])
    default = UprofPcmRunner(UprofPcmOptions(uprof_pcm_path=str(fake), pids=[42]))
    assert "-a" in default.build_command("/tmp/out.csv", 5)
    assert default.measured_scope() == scope_labels("system")


def test_make_runner_rejects_unsupported_scope():
    from topdown.collector import make_runner

    with pytest.raises(RuntimeError, match="not both"):
        make_runner(TopdownConfig(collector="toplev"), None, True, 2, cpus=[1])
    with pytest.raises(RuntimeError, match="does not support a CPU list"):
        make_runner(TopdownConfig(collector="perf_stat_amd"), [42], False, 1, cpus=[1])


@pytest.fixture
def collect_env(sysfs, tmp_path, monkeypatch):
    """Run the real CLI/MCP collection path with toplev output replaced by a capture."""
    from topdown import collector

    real_make_runner = collector.make_runner
    calls = []
    env = SimpleNamespace(calls=calls, stub_uprof=True)

    def make_runner(*args, **kwargs):
        runner = real_make_runner(*args, **kwargs)
        calls.append(runner)
        if isinstance(runner, UprofPcmRunner):
            if env.stub_uprof:
                monkeypatch.setattr(runner, "run_and_parse", lambda duration: _parsed())
        else:
            monkeypatch.setattr(runner, "run", lambda duration: ("", CAPTURE))
        return runner

    path = tmp_path / "scope.db"
    monkeypatch.setenv("TOPDOWN_DB_PATH", str(path))
    monkeypatch.setattr("topdown.collector.toplev.check_perf_permissions", lambda: (True, "ok"))
    monkeypatch.setattr("topdown.collector.toplev.check_toplev_available", lambda *a: True)
    monkeypatch.setattr("topdown.collector.uprof_pcm.check_uprof_pcm_available", lambda *a: (True, "ok"))
    monkeypatch.setattr("topdown.collector.perf_stat.check_perf_topdown_supported", lambda: (True, "ok"))
    monkeypatch.setattr("topdown.collector.process_resolver.resolve_pids", lambda *a: [42])
    monkeypatch.setattr("topdown.collector.labels.collect_auto_labels", lambda *a, **k: {})
    monkeypatch.setattr("topdown.collector.make_runner", make_runner)
    env.path = path
    return env


def _parsed():
    from topdown.collector.csv_parser import parse_output

    return parse_output(CAPTURE)


def _stored_run(path):
    from topdown.storage.sqlite_backend import SQLiteBackend

    backend = SQLiteBackend(path)
    backend.initialize()
    try:
        (run,) = backend.list_runs()
        return run
    finally:
        backend.close()


@pytest.mark.parametrize("interface", ["cli", "mcp"])
@pytest.mark.parametrize("collector,cpus,expected_cpus,system_wide", [
    ("toplev", "1-2", "1-2,5-6", False),
    ("toplev", None, "0", False),
    ("uprof_pcm", None, "all", True),
])
def test_stored_run_describes_what_was_counted(interface, collector, cpus, expected_cpus, system_wide,
                                               collect_env, monkeypatch):
    from typer.testing import CliRunner
    from topdown.cli import app
    from topdown import mcp_server

    monkeypatch.setenv("TOPDOWN_COLLECTOR", collector)
    if interface == "cli":
        args = ["collect", "--process", "redis-server", "--duration", "1s"] + (["--cpus", cpus] if cpus else [])
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 0, result.output
    else:
        result = mcp_server.collect_topdown("redis-server", duration_seconds=1, cpus=cpus)
        assert not result.startswith("Error"), result
    run = _stored_run(collect_env.path)
    assert run.labels["measured_cpus"] == expected_cpus
    assert run.system_wide is system_wide


def test_uprof_cpus_run_stores_real_capture_of_requested_core(collect_env, monkeypatch, tmp_path):
    """Real uProf 6.0.1520 capture (EPYC 9R14) of ``-c core=3`` with a busy loop on core 3."""
    from typer.testing import CliRunner
    from topdown.cli import app
    from topdown.storage.sqlite_backend import SQLiteBackend

    capture = (Path(__file__).parent / "test_data/uprof_pcm_6.0_core3_busy.csv").read_text()
    fake = tmp_path / "AMDuProfPcm"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    real_popen = subprocess.Popen
    commands = []

    def popen(cmd, **kwargs):
        if cmd[0] != str(fake):
            return real_popen(cmd, **kwargs)
        commands.append(cmd)
        # uProf 6.x leaves the -o file empty and writes <path>-timeseries.csv.
        Path(cmd[cmd.index("-o") + 1] + "-timeseries.csv").write_text(capture)
        proc = MagicMock(returncode=0)
        proc.communicate.return_value = ("", "")
        return proc

    collect_env.stub_uprof = False
    monkeypatch.setattr("topdown.collector.uprof_pcm.shutil.which", lambda name: str(fake))
    monkeypatch.setenv("TOPDOWN_COLLECTOR", "uprof_pcm")
    monkeypatch.setattr("topdown.collector.uprof_pcm.subprocess.Popen", popen)
    result = CliRunner().invoke(app, ["collect", "--process", "redis-server", "--duration", "1s", "--cpus", "3"])
    assert result.exit_code == 0, result.output

    (cmd,) = commands
    assert cmd[cmd.index("-c") + 1] == "core=3" and "-a" not in cmd
    run = _stored_run(collect_env.path)
    assert run.labels["measured_cpus"] == "3" and run.system_wide is False
    backend = SQLiteBackend(collect_env.path)
    backend.initialize()
    try:
        values = {}
        for s in backend.get_samples(run.run_id):
            values.setdefault(s.metric_name, []).append(s.value)
    finally:
        backend.close()
    assert len(values["Retiring"]) == 9
    means = {k: sum(v) / len(v) for k, v in values.items()}
    assert means["Retiring"] == pytest.approx(36.83, abs=0.05)
    assert means["Backend_Bound"] == pytest.approx(62.83, abs=0.05)
    assert means["Backend_Bound.Memory_Bound"] == pytest.approx(53.40, abs=0.05)
    assert means["Frontend_Bound"] < 1.0


@pytest.mark.parametrize("args,message", [
    (["--cpus", "2", "--system-wide"], "not both"),
    (["--cpus", "3-1"], "Invalid CPU range"),
    (["--cpus", "8"], "not online"),
])
def test_cli_rejects_bad_scope_before_collecting(args, message, collect_env, monkeypatch):
    from typer.testing import CliRunner
    from topdown.cli import app

    monkeypatch.setenv("TOPDOWN_COLLECTOR", "toplev")
    result = CliRunner().invoke(app, ["collect", "--process", "redis-server"] + args)
    assert result.exit_code != 0
    assert message in result.output
    assert collect_env.calls == []
