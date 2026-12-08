"""CLI entry point for topdown-profiler."""

import re
import time
from datetime import datetime, timezone
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text
from typing_extensions import Annotated

from topdown import __version__
from topdown.apple_cli import app as apple_app
from topdown.stax_cli import app as stax_app
from topdown.config import get_config
from topdown.storage import get_backend
from topdown.storage.models import Run, Sample
from topdown.collector.labels import collect_auto_labels, merge_labels, parse_label_args

app = typer.Typer(
    name="topdown",
    help="Top-Down Microarchitecture Analysis, native Apple profiles and optional Stax sampling.",
    no_args_is_help=True,
)
console = Console()

app.add_typer(apple_app, name="apple")
app.add_typer(stax_app, name="stax")


# Below this width a table with a full run ID column has no room for the rest.
WIDE_TABLE_COLUMNS = 120


def emit(text: str) -> None:
    """Machine-readable output (JSON/CSV) straight to stdout: no Rich wrapping or markup."""
    typer.echo(text.rstrip("\n"))


def emit_note(text: str | None) -> None:
    """A caveat that goes with machine-readable output: stderr, so stdout stays parseable."""
    if text:
        typer.echo(text, err=True)


def parse_duration(s: str) -> int:
    """Parse duration string like '30s', '5m', '1h' to seconds."""
    m = re.match(r"^(\d+)(s|m|h)$", s.strip())
    if not m:
        raise typer.BadParameter(f"Invalid duration '{s}', expected format: 30s, 5m, 1h")
    value, unit = int(m.group(1)), m.group(2)
    return value * {"s": 1, "m": 60, "h": 3600}[unit]


def parse_time_window(s: str) -> float:
    """Parse time window like '24h', '7d', '30m' to hours."""
    m = re.match(r"^(\d+)(m|h|d)$", s.strip())
    if not m:
        raise typer.BadParameter(f"Invalid time window '{s}', expected format: 30m, 24h, 7d")
    value, unit = int(m.group(1)), m.group(2)
    return value * {"m": 1 / 60, "h": 1.0, "d": 24.0}[unit]


@app.command()
def collect(
    process: Annotated[str, typer.Option("--process", "-p", help="Process name to profile")],
    level: Annotated[int, typer.Option("--level", "-l", help="TMA level (1-6)")] = 2,
    duration: Annotated[str, typer.Option("--duration", "-d", help="Duration (e.g. 30s, 5m)")] = "30s",
    label: Annotated[Optional[list[str]], typer.Option("--label", "-L", help="Label key=value")] = None,
    system_wide: Annotated[bool, typer.Option("--system-wide", help="System-wide profiling")] = False,
    cpus: Annotated[Optional[str], typer.Option("--cpus", help="Count only these CPUs, e.g. 0-3,8 (toplev adds SMT siblings)")] = None,
    db_path: Annotated[Optional[str], typer.Option("--db", help="Database path")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
):
    """Collect Top-Down analysis data for a process."""
    from topdown.collector import make_runner, resolve_collector
    from topdown.collector.cpus import parse_cpu_list, record_measured_scope, validate_online
    from topdown.collector.toplev import check_toplev_available, check_perf_permissions
    from topdown.collector.process_resolver import resolve_pids

    duration_secs = parse_duration(duration)
    user_labels = parse_label_args(label)
    config = get_config(db_path)

    cpu_list = None
    if cpus is not None:
        if system_wide:
            raise typer.BadParameter("Use either --cpus or --system-wide, not both")
        try:
            cpu_list = parse_cpu_list(cpus)
            validate_online(cpu_list)
        except ValueError as e:
            raise typer.BadParameter(str(e))

    # Determine collector (auto-detect from arch or use config override)
    collector = resolve_collector(config)

    if collector == "stax":
        console.print("Stax collects samples and scheduler waits. Use 'topdown stax record --pid PID --output DIR'; slot TMA is unavailable.", markup=False)
        raise typer.Exit(1)
    if collector == "apple":
        from topdown.collector.apple import APPLE_COLLECTION_MESSAGE

        console.print(APPLE_COLLECTION_MESSAGE, markup=False)
        raise typer.Exit(1)

    # Pre-flight checks
    ok, msg = check_perf_permissions()
    if not ok:
        console.print(f"[red]Error:[/red] {msg}")
        raise typer.Exit(1)

    if collector == "toplev":
        if not check_toplev_available(config.toplev_path):
            console.print(f"[red]Error:[/red] toplev not found at '{config.toplev_path}'")
            console.print("Install: pip install pmu-tools  or  export TOPDOWN_TOPLEV_PATH=/path/to/toplev.py")
            raise typer.Exit(1)
    elif collector == "uprof_pcm":
        from topdown.collector.uprof_pcm import check_uprof_pcm_available
        ok, msg = check_uprof_pcm_available(config.uprof_pcm_path)
        if not ok:
            console.print(f"[red]Error:[/red] {msg}")
            console.print("Install AMD uProf: https://www.amd.com/en/developer/uprof.html")
            console.print("or  export TOPDOWN_UPROF_PCM_PATH=/opt/AMDuProf_X.Y-ZZZ/bin/AMDuProfPcm")
            raise typer.Exit(1)
    elif collector == "perf_stat_amd":
        from topdown.collector.perf_stat_amd import check_perf_stat_amd_supported
        ok, msg = check_perf_stat_amd_supported()
        if not ok:
            console.print(f"[red]Error:[/red] {msg}")
            raise typer.Exit(1)
    else:
        from topdown.collector.perf_stat import check_perf_topdown_supported
        ok, msg = check_perf_topdown_supported()
        if not ok:
            console.print(f"[red]Error:[/red] {msg}")
            raise typer.Exit(1)

    # Resolve PIDs
    if not system_wide:
        pids = resolve_pids(process)
        if not pids:
            console.print(f"[red]Error:[/red] No process found matching '{process}'")
            raise typer.Exit(1)
        console.print(f"Found {len(pids)} PID(s) for '{process}': {pids}")
    else:
        pids = []

    # Collect auto labels
    auto_labels = collect_auto_labels(
        process, pids, level,
        collector=collector,
        toplev_path=config.toplev_path,
    )
    all_labels = merge_labels(auto_labels, user_labels)

    # Create run record
    run = Run(
        process_name=process,
        level=level,
        system_wide=system_wide,
        labels=all_labels,
    )

    # Run collection (toplev on Intel, perf stat on ARM)
    try:
        runner = make_runner(config, pids=pids if pids else None, system_wide=system_wide, level=level, cpus=cpu_list)
    except RuntimeError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1)

    console.print(f"Collecting level {level} data for {duration} (collector: {collector})...")
    start_time = time.time()

    try:
        toplev_samples = runner.run_and_parse(duration_secs)
        from topdown.collector.csv_parser import sample_scope_labels

        run.labels.update(sample_scope_labels(toplev_samples, config.toplev_cpu_type if collector == "toplev" else None))
        record_measured_scope(run, runner)
    except RuntimeError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1)

    elapsed = time.time() - start_time
    run.ended_at = datetime.now(timezone.utc)
    run.duration_seconds = elapsed

    if not toplev_samples:
        console.print(f"[yellow]Warning:[/yellow] No samples collected. Check {collector} output and perf_event_paranoid.")
        raise typer.Exit(1)

    # Store results
    backend = get_backend(config)
    try:
        backend.insert_run(run)

        samples = [
            Sample(
                run_id=run.run_id,
                timestamp=s.timestamp or 0.0,
                cpu=s.cpu,
                metric_name=s.metric_name,
                value=s.value,
                unit=s.unit,
                status=s.status,
            )
            for s in toplev_samples
        ]
        count = backend.insert_samples(samples)
        backend.update_run(run.run_id, run.ended_at, run.duration_seconds)

        if json_output:
            import json

            result = {
                "run_id": run.run_id,
                "samples": count,
                "duration": elapsed,
                "labels": all_labels,
            }
            emit(json.dumps(result, indent=2))
        else:
            console.print(f"[green]Done.[/green] Run ID: {run.run_id}")
            console.print(f"  Samples: {count} | Duration: {elapsed:.1f}s")
            console.print(f"  Labels: {len(all_labels)} ({len(user_labels)} user-supplied)")

    finally:
        backend.close()


@app.command(name="list")
def list_runs(
    process: Annotated[Optional[str], typer.Option("--process", "-p", help="Filter by process name")] = None,
    label: Annotated[Optional[list[str]], typer.Option("--label", "-L", help="Filter by label key=value")] = None,
    last: Annotated[str, typer.Option("--last", help="Time window (e.g. 24h, 7d)")] = "24h",
    limit: Annotated[int, typer.Option("--limit", help="Max runs to show")] = 20,
    db_path: Annotated[Optional[str], typer.Option("--db", help="Database path")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
):
    """List recent profiling runs."""
    last_hours = parse_time_window(last)
    filter_labels = parse_label_args(label)
    config = get_config(db_path)
    backend = get_backend(config)

    try:
        runs = backend.list_runs(
            process_name=process,
            labels=filter_labels if filter_labels else None,
            last_hours=last_hours,
            limit=limit,
        )

        if not runs:
            console.print("No runs found.")
            return

        if json_output:
            import json

            data = [
                {
                    "run_id": r.run_id,
                    "started_at": r.started_at.isoformat(),
                    "process_name": r.process_name,
                    "level": r.level,
                    "duration": r.duration_seconds,
                    "labels": r.labels,
                }
                for r in runs
            ]
            emit(json.dumps(data, indent=2))
            return

        def label_str(r):
            # Show a subset of interesting labels
            interesting = {
                k: v
                for k, v in r.labels.items()
                if k in ("git_branch", "git_hash", "test_name", "topology", "build_variant", "client_tool")
            }
            return ", ".join(f"{k}={v}" for k, v in interesting.items()) if interesting else "-"

        if console.width < WIDE_TABLE_COLUMNS:
            # A full run ID leaves no room for the other columns: one record per run.
            console.print(f"Recent Runs (last {last})", style="bold")
            for r in runs:
                kind = "Stax" if r.labels.get("collector") == "stax" else "Apple" if r.labels.get("collector") == "apple" else f"L{r.level}"
                console.print(Text.assemble((r.run_id, "cyan"), "  ", r.started_at.strftime("%Y-%m-%d %H:%M")))
                console.print(
                    f"    {r.process_name} {kind} {r.duration_seconds:.1f}s; {label_str(r)}",
                    style="dim",
                    markup=False,
                )
            return

        table = Table(title=f"Recent Runs (last {last})")
        table.add_column("Run ID", style="cyan", no_wrap=True)
        table.add_column("Started", style="green")
        table.add_column("Process", style="yellow")
        table.add_column("Kind")
        table.add_column("Duration")
        table.add_column("Key Labels", max_width=50)

        for r in runs:
            table.add_row(
                r.run_id,
                r.started_at.strftime("%Y-%m-%d %H:%M"),
                Text(r.process_name),
                "Stax" if r.labels.get("collector") == "stax" else "Apple" if r.labels.get("collector") == "apple" else str(r.level),
                f"{r.duration_seconds:.1f}s",
                Text(label_str(r)),
            )

        console.print(table)

    finally:
        backend.close()


@app.command()
def query(
    process: Annotated[Optional[str], typer.Option("--process", "-p", help="Filter by process name")] = None,
    label: Annotated[Optional[list[str]], typer.Option("--label", "-L", help="Filter by label key=value")] = None,
    last: Annotated[str, typer.Option("--last", help="Time window (e.g. 24h, 7d)")] = "24h",
    run_id: Annotated[Optional[str], typer.Option("--run-id", "-r", help="Specific run ID")] = None,
    bottlenecks: Annotated[bool, typer.Option("--bottlenecks", "-b", help="Show top bottlenecks")] = False,
    tree: Annotated[bool, typer.Option("--tree", "-t", help="Show full TMA tree")] = False,
    funnel: Annotated[bool, typer.Option("--funnel", "-f", help="VTune-style pipeline slot funnel")] = False,
    bottleneck: Annotated[Optional[str], typer.Option("--bottleneck", "-B", help="Find runs with this bottleneck")] = None,
    min_pct: Annotated[float, typer.Option("--min-pct", help="Minimum percentage threshold")] = 5.0,
    top_n: Annotated[int, typer.Option("--top-n", help="Number of bottlenecks to show")] = 10,
    level: Annotated[Optional[int], typer.Option("--level", "-l", help="Max TMA level for tree/funnel")] = None,
    db_path: Annotated[Optional[str], typer.Option("--db", help="Database path")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    csv_output: Annotated[bool, typer.Option("--csv", help="Output as CSV")] = False,
):
    """Query stored Top-Down analysis data."""
    from topdown.analysis.topdown_tree import build_tree
    from topdown.analysis.bottleneck import (
        find_bottlenecks,
        find_deepest_bottlenecks,
        find_detail_bottlenecks,
    )
    from topdown.analysis.funnel import build_funnel
    from topdown.output.terminal import (
        print_bottlenecks,
        print_by_bottleneck_results,
        print_funnel,
        print_mux_note,
        print_tree,
    )
    from topdown.storage.base import DEFAULT_NODE_LIMIT, MATCH_SUBSTRING
    from topdown.units import (
        DETAIL_TITLE,
        lowest_mux,
        mux_note,
        node_query_empty_message,
        node_query_header,
        truncated_note,
    )
    from topdown.output.export import export_json, export_csv

    filter_labels = parse_label_args(label)
    config = get_config(db_path)
    backend = get_backend(config)

    try:
        # Mode: find runs matching a specific bottleneck
        if bottleneck:
            results, match, truncated = backend.find_runs_by_node(
                bottleneck,
                min_pct=min_pct,
                labels=filter_labels if filter_labels else None,
                last_hours=parse_time_window(last),
            )
            substring = match == MATCH_SUBSTRING
            if json_output or csv_output:
                rows = [{**r, "match": match, "truncated": truncated} for r in results]
                emit(export_json(rows) if json_output else export_csv(rows))
                if not results:
                    emit_note(node_query_empty_message(bottleneck, min_pct, substring))
                if truncated:
                    emit_note(truncated_note(DEFAULT_NODE_LIMIT))
                return
            if not results:
                console.print(node_query_empty_message(bottleneck, min_pct, substring), markup=False)
                return
            console.print(node_query_header(bottleneck, min_pct, substring), markup=False)
            print_by_bottleneck_results(results)
            if truncated:
                console.print(f"[dim]{truncated_note(DEFAULT_NODE_LIMIT)}[/dim]")
            return

        if csv_output and (funnel or tree):
            typer.echo("Error: --csv is supported for --bottlenecks, --bottleneck and the default view", err=True)
            raise typer.Exit(2)

        # For tree/bottleneck/funnel modes, we need a specific run
        if run_id:
            run = backend.get_run(run_id)
            if not run:
                console.print(f"[red]Error:[/red] Run '{run_id}' not found")
                raise typer.Exit(1)
        else:
            # Get most recent matching run
            runs = backend.list_runs(
                process_name=process,
                labels=filter_labels if filter_labels else None,
                last_hours=parse_time_window(last),
                limit=1,
            )
            if not runs:
                console.print("No runs found matching filters.")
                return
            run = runs[0]

        if run.labels.get("collector") == "stax":
            message = f"Stax samples require 'topdown stax query {run.run_id}', 'topdown stax hotspots' or 'topdown stax waits'; slot TMA is unavailable."
            if json_output or csv_output:
                emit_note(message)
                raise typer.Exit(1)
            console.print(message, markup=False)
            return
        if run.labels.get("collector") == "apple":
            if json_output or csv_output:
                emit_note(f"Native Apple results require 'topdown apple query {run.run_id}'; Linux TMA output is unavailable.")
                raise typer.Exit(1)
            report_command = 'gpu report' if run.labels.get('processor') == 'gpu' else 'report'
            console.print(f"Native Apple result. Use 'topdown apple query {run.run_id}' or 'topdown apple {report_command} --run-id {run.run_id}'.")
            return
        metrics = backend.get_aggregated_metrics(run.run_id)
        if not metrics:
            console.print(f"No metrics found for run {run.run_id}")
            return

        if not (json_output or csv_output):
            console.print(
                f"[dim]Run: {run.run_id} | {run.process_name} | L{run.level} | "
                f"{run.started_at.strftime('%Y-%m-%d %H:%M')}[/dim]"
            )
        mux = lowest_mux(metrics)

        if funnel:
            result = build_funnel(metrics, max_level=level or 3)
            if json_output:
                emit(export_json(result.to_dict()))
            else:
                print_funnel(result)

        elif tree:
            tree_root = build_tree(metrics)
            if json_output:
                emit(export_json(tree_root.to_dict()))
                emit_note(mux_note(mux) if mux is not None else None)
            else:
                print_tree(tree_root, title=f"TMA Tree - {run.process_name}")
                print_mux_note(mux)

        elif bottlenecks:
            found = find_bottlenecks(metrics, top_n=top_n, min_percentage=min_pct, max_level=level)
            details = find_detail_bottlenecks(metrics, top_n=top_n, min_percentage=min_pct, max_level=level)
            if json_output:
                emit(export_json([b.to_dict() for b in found + details]))
                emit_note(mux_note(mux) if mux is not None else None)
            elif csv_output:
                emit(export_csv([b.to_dict() for b in found + details]))
                emit_note(mux_note(mux) if mux is not None else None)
            else:
                print_bottlenecks(found)
                if details:
                    print_bottlenecks(details, title=DETAIL_TITLE)
                print_mux_note(mux)

        else:
            # Default: show deepest bottlenecks (most actionable)
            found = find_deepest_bottlenecks(metrics, top_n=top_n, min_percentage=min_pct)
            details = find_detail_bottlenecks(metrics, top_n=top_n, min_percentage=min_pct)
            if json_output:
                emit(export_json([b.to_dict() for b in found + details]))
                emit_note(mux_note(mux) if mux is not None else None)
            elif csv_output:
                emit(export_csv([b.to_dict() for b in found + details]))
                emit_note(mux_note(mux) if mux is not None else None)
            else:
                print_bottlenecks(found, title="Deepest Bottlenecks")
                if details:
                    print_bottlenecks(details, title=DETAIL_TITLE)
                print_mux_note(mux)

    finally:
        backend.close()


@app.command()
def compare(
    run_a: Annotated[Optional[str], typer.Argument(help="First run ID (baseline)")] = None,
    run_b: Annotated[Optional[str], typer.Argument(help="Second run ID (comparison)")] = None,
    label_a: Annotated[Optional[list[str]], typer.Option("--label-a", help="Labels for baseline run")] = None,
    label_b: Annotated[Optional[list[str]], typer.Option("--label-b", help="Labels for comparison run")] = None,
    process: Annotated[Optional[str], typer.Option("--process", "-p", help="Process name filter")] = None,
    threshold: Annotated[float, typer.Option("--threshold", help="Min delta to show")] = 1.0,
    db_path: Annotated[Optional[str], typer.Option("--db", help="Database path")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
):
    """Compare two profiling runs and show deltas."""
    from topdown.analysis.compare import compare_runs as do_compare
    from topdown.output.terminal import print_comparison, print_mux_note
    from topdown.units import lowest_mux, mux_note
    from topdown.output.export import export_json

    config = get_config(db_path)
    backend = get_backend(config)

    try:
        # Resolve run A
        if run_a:
            found_a = backend.get_run(run_a)
            if not found_a:
                console.print(f"[red]Error:[/red] Run '{run_a}' not found")
                raise typer.Exit(1)
        elif label_a:
            labels = parse_label_args(label_a)
            runs = backend.list_runs(process_name=process, labels=labels, limit=1)
            if not runs:
                console.print("[red]Error:[/red] No run found matching --label-a")
                raise typer.Exit(1)
            found_a = runs[0]
        else:
            console.print("[red]Error:[/red] Provide run IDs or --label-a / --label-b")
            raise typer.Exit(1)

        # Resolve run B
        if run_b:
            found_b = backend.get_run(run_b)
            if not found_b:
                console.print(f"[red]Error:[/red] Run '{run_b}' not found")
                raise typer.Exit(1)
        elif label_b:
            labels = parse_label_args(label_b)
            runs = backend.list_runs(process_name=process, labels=labels, limit=1)
            if not runs:
                console.print("[red]Error:[/red] No run found matching --label-b")
                raise typer.Exit(1)
            found_b = runs[0]
        else:
            console.print("[red]Error:[/red] Provide run IDs or --label-a / --label-b")
            raise typer.Exit(1)

        if any(run.labels.get("collector") == "stax" for run in (found_a, found_b)):
            message = "Stax samples require 'topdown stax hotspots' or 'topdown stax waits'; slot-TMA comparisons are unavailable."
            if json_output:
                emit_note(message)
                raise typer.Exit(1)
            console.print(message, markup=False)
            return
        if any(run.labels.get("collector") == "apple" for run in (found_a, found_b)):
            if json_output:
                emit_note("Native Apple results require 'topdown apple query'; Linux TMA comparisons are unavailable.")
                raise typer.Exit(1)
            console.print("Native Apple results require 'topdown apple query', 'topdown apple report' or 'topdown apple gpu report'; Linux TMA comparisons are unavailable.")
            return
        metrics_a = backend.get_aggregated_metrics(found_a.run_id)
        metrics_b = backend.get_aggregated_metrics(found_b.run_id)

        deltas = do_compare(metrics_a, metrics_b, threshold=threshold)

        muxes = [m for m in (lowest_mux(metrics_a), lowest_mux(metrics_b)) if m is not None]
        mux = min(muxes) if muxes else None
        if json_output:
            emit(export_json([d.to_dict() for d in deltas]))
            emit_note(mux_note(mux) if mux is not None else None)
            return
        if not deltas:
            console.print("No significant differences found.")
        else:
            print_comparison(deltas, label_a=found_a.run_id, label_b=found_b.run_id)
        print_mux_note(mux)

    finally:
        backend.close()


@app.command()
def explain(
    metric: Annotated[str, typer.Argument(help="Metric name (e.g. 'Backend_Bound.Memory_Bound' or 'DRAM_Bound')")],
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
):
    """Explain a TMA metric with causes and tuning hints.

    Auto-selects the Intel or AMD knowledge base based on CPU vendor.
    """
    from topdown.knowledge import get_metric_info
    from topdown.output.terminal import print_metric_explanation
    from topdown.output.export import export_json

    from topdown.units import MUX_EXPLANATION, is_quality_metric

    if is_quality_metric(metric):
        if json_output:
            emit(export_json({"metric": metric, "kind": "data-quality", "description": MUX_EXPLANATION}))
        else:
            console.print(f"[bold]{metric}[/bold]: data-quality indicator, not a TMA node.\n\n{MUX_EXPLANATION}")
        return
    info = get_metric_info(metric)
    if not info:
        typer.echo(f"Error: Unknown metric '{metric}'", err=True)
        typer.echo("Use a full path like 'Backend_Bound.Memory_Bound' or a leaf name like 'DRAM_Bound'", err=True)
        raise typer.Exit(1)

    if json_output:
        emit(export_json({"metric": metric, **info}))
    else:
        print_metric_explanation(metric, info)


@app.command()
def agent(
    process: Annotated[str, typer.Option("--process", "-p", help="Process name to profile")],
    level: Annotated[int, typer.Option("--level", "-l", help="TMA level (1-6)")] = 2,
    every: Annotated[str, typer.Option("--every", "-e", help="Collection interval (e.g. 5m, 1h)")] = "5m",
    duration: Annotated[str, typer.Option("--duration", "-d", help="Per-collection duration")] = "30s",
    label: Annotated[Optional[list[str]], typer.Option("--label", "-L", help="Label key=value")] = None,
    db_path: Annotated[Optional[str], typer.Option("--db", help="Database path")] = None,
):
    """Run as continuous collection agent (daemon mode)."""
    from topdown.service.agent import CollectionAgent
    from topdown.collector import resolve_collector
    from topdown.collector.toplev import check_toplev_available, check_perf_permissions

    config = get_config(db_path)
    collector = resolve_collector(config)

    ok, msg = check_perf_permissions()
    if not ok:
        console.print(f"[red]Error:[/red] {msg}")
        raise typer.Exit(1)

    if collector == "toplev":
        if not check_toplev_available(config.toplev_path):
            console.print(f"[red]Error:[/red] toplev not found at '{config.toplev_path}'")
            raise typer.Exit(1)
    elif collector == "uprof_pcm":
        from topdown.collector.uprof_pcm import check_uprof_pcm_available
        ok, msg = check_uprof_pcm_available(config.uprof_pcm_path)
        if not ok:
            console.print(f"[red]Error:[/red] {msg}")
            raise typer.Exit(1)
    else:
        from topdown.collector.perf_stat import check_perf_topdown_supported
        ok, msg = check_perf_topdown_supported()
        if not ok:
            console.print(f"[red]Error:[/red] {msg}")
            raise typer.Exit(1)

    interval_secs = parse_duration(every)
    duration_secs = parse_duration(duration)
    user_labels = parse_label_args(label)

    console.print(f"Starting agent: process={process} level={level} every={every} duration={duration}")
    console.print("Press Ctrl+C to stop.\n")

    agent_instance = CollectionAgent(
        process_name=process,
        level=level,
        interval_seconds=interval_secs,
        duration_seconds=duration_secs,
        config=config,
        custom_labels=user_labels,
    )
    agent_instance.run()


@app.command(name="export")
def export_run_command(
    run_id: Annotated[str, typer.Option("--run-id", "-r", help="Run ID to export")],
    db_path: Annotated[Optional[str], typer.Option("--db", help="Database path")] = None,
    output: Annotated[Optional[str], typer.Option("--output", "-o", help="Write JSON here instead of stdout")] = None,
):
    """Export a Linux TMA run and its samples as a JSON document for 'topdown import'."""
    import json
    from pathlib import Path

    from topdown.transfer import export_run

    backend = get_backend(get_config(db_path))
    try:
        document = export_run(backend, run_id)
    except ValueError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)
    finally:
        backend.close()
    text = json.dumps(document, separators=(",", ":"), allow_nan=False)
    if output:
        Path(output).write_text(text + "\n", encoding="utf-8")
        typer.echo(f"Exported {len(document['samples'])} samples of run {run_id} to {output}", err=True)
    else:
        emit(text)


@app.command(name="import")
def import_run_command(
    path: Annotated[str, typer.Argument(help="JSON document from 'topdown export' ('-' reads stdin)")],
    db_path: Annotated[Optional[str], typer.Option("--db", help="Database path")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
):
    """Import a run exported with 'topdown export' under a new run ID (idempotent)."""
    import json
    import sys
    from pathlib import Path

    from topdown.transfer import import_run

    try:
        text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
        document = json.loads(text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        typer.echo(f"Error: cannot read a JSON document: {e}", err=True)
        raise typer.Exit(1)

    backend = get_backend(get_config(db_path))
    try:
        result = import_run(backend, document)
    except ValueError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)
    finally:
        backend.close()
    if json_output:
        emit(json.dumps(result, indent=2))
    elif result["duplicate"]:
        console.print(f"Already imported as run {result['run_id']} ({result['samples']} samples); nothing stored.")
    else:
        console.print(f"[green]Imported.[/green] Run ID: {result['run_id']}")
        console.print(f"  Samples: {result['samples']} | Source run: {result['source_run_id']}", markup=False)


@app.command(name="install-service")
def install_service(
    process: Annotated[str, typer.Option("--process", "-p", help="Process name")],
    level: Annotated[int, typer.Option("--level", "-l", help="TMA level")] = 2,
    every: Annotated[str, typer.Option("--every", "-e", help="Collection interval")] = "5m",
    duration: Annotated[str, typer.Option("--duration", "-d", help="Per-collection duration")] = "30s",
    service_name: Annotated[str, typer.Option("--service-name", help="Systemd service name")] = "topdown-agent",
    preview: Annotated[bool, typer.Option("--preview", help="Show unit file without installing")] = False,
):
    """Generate and install a systemd unit file for continuous collection."""
    from topdown.service.systemd import generate_unit_file, install_service as do_install

    unit_content = generate_unit_file(
        process_name=process,
        level=level,
        every=every,
        duration=duration,
        service_name=service_name,
    )

    if preview:
        console.print(unit_content)
        return

    try:
        path = do_install(unit_content, service_name=service_name)
        console.print(f"[green]Installed:[/green] {path}")
        console.print(f"  Start: sudo systemctl start {service_name}")
        console.print(f"  Logs:  journalctl -u {service_name} -f")
    except PermissionError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1)


@app.command(name="install-mcp-service")
def install_mcp_service(
    host: Annotated[str, typer.Option("--host", help="Bind host")] = "0.0.0.0",
    port: Annotated[int, typer.Option("--port", help="Bind port")] = 8000,
    service_name: Annotated[str, typer.Option("--service-name", help="Systemd service name")] = "topdown-mcp",
    auth: Annotated[Optional[str], typer.Option("--auth", help="Auth mode: api-key or oauth")] = None,
    api_key: Annotated[Optional[str], typer.Option("--api-key", help="API key (reads from env/file if not set)")] = None,
    backend: Annotated[Optional[str], typer.Option("--backend", help="Storage backend: sqlite or postgresql")] = None,
    dsn: Annotated[Optional[str], typer.Option("--dsn", help="PostgreSQL DSN")] = None,
    db_path: Annotated[Optional[str], typer.Option("--db", help="SQLite database path")] = None,
    preview: Annotated[bool, typer.Option("--preview", help="Show unit file without installing")] = False,
):
    """Install MCP server as a systemd service."""
    from topdown.service.systemd import generate_mcp_unit_file, install_service as do_install

    unit_content = generate_mcp_unit_file(
        host=host,
        port=port,
        service_name=service_name,
        auth_mode=auth,
        api_key=api_key,
        backend=backend,
        dsn=dsn,
        db_path=db_path,
    )

    if preview:
        console.print(unit_content)
        return

    try:
        path = do_install(unit_content, service_name=service_name)
        console.print(f"[green]Installed:[/green] {path}")
        console.print(f"  Start:   sudo systemctl start {service_name}")
        console.print(f"  Status:  sudo systemctl status {service_name}")
        console.print(f"  Logs:    journalctl -u {service_name} -f")
        console.print(f"  Restart: sudo systemctl restart {service_name}")
    except PermissionError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1)


@app.command()
def setup(
    auth: Annotated[str, typer.Option("--auth", help="Auth mode: api-key or oauth")] = "api-key",
    host: Annotated[str, typer.Option("--host", help="MCP server host")] = "localhost",
    port: Annotated[int, typer.Option("--port", help="MCP server port")] = 8000,
    oauth_issuer: Annotated[Optional[str], typer.Option("--oauth-issuer", help="OAuth issuer URL")] = None,
    oauth_audience: Annotated[Optional[str], typer.Option("--oauth-audience", help="OAuth audience")] = None,
    show_config: Annotated[bool, typer.Option("--show-config", help="Print MCP client config")] = True,
):
    """Set up production MCP server with authentication.

    Generates credentials and prints the config for Claude Code/Desktop.
    """
    import json as json_mod
    from topdown.auth import setup_api_key_auth, get_client_config_snippet

    if auth == "api-key":
        api_key, key_path = setup_api_key_auth()
        console.print(f"[green]API key generated and saved to:[/green] {key_path}")
        console.print(f"[green]API key:[/green] {api_key}")
        console.print()
        console.print("[bold]To start the server:[/bold]")
        console.print(f"  TOPDOWN_AUTH_MODE=api-key topdown mcp-serve --transport http --host {host} --port {port}")
        console.print()

        if show_config:
            config = get_client_config_snippet(host=host, port=port, auth_mode="api-key", api_key=api_key)
            console.print("[bold]Add to your Claude Code/Desktop MCP config:[/bold]")
            console.print_json(json_mod.dumps(config))

        console.print()
        console.print("[bold]Environment variables:[/bold]")
        console.print("  export TOPDOWN_AUTH_MODE=api-key")
        console.print(f"  export TOPDOWN_API_KEY={api_key}")
        console.print()
        console.print("[dim]Or the key is auto-read from {key_path}[/dim]".format(key_path=key_path))

    elif auth == "oauth":
        if not oauth_issuer:
            console.print("[red]Error:[/red] --oauth-issuer is required for OAuth mode")
            raise typer.Exit(1)

        console.print("[green]OAuth configured:[/green]")
        console.print(f"  Issuer:   {oauth_issuer}")
        console.print(f"  Audience: {oauth_audience or '(not set)'}")
        console.print()
        console.print("[bold]To start the server:[/bold]")
        console.print("  TOPDOWN_AUTH_MODE=oauth \\")
        console.print(f"  TOPDOWN_OAUTH_ISSUER={oauth_issuer} \\")
        if oauth_audience:
            console.print(f"  TOPDOWN_OAUTH_AUDIENCE={oauth_audience} \\")
        console.print(f"  topdown mcp-serve --transport http --host {host} --port {port}")
        console.print()

        if show_config:
            config = get_client_config_snippet(host=host, port=port, auth_mode="oauth")
            console.print("[bold]MCP client config:[/bold]")
            console.print_json(json_mod.dumps(config))

        console.print()
        console.print("[bold]Required: pip install 'topdown-profiler[oauth]'[/bold]")

    else:
        console.print(f"[red]Error:[/red] Unknown auth mode '{auth}'. Use 'api-key' or 'oauth'")
        raise typer.Exit(1)


@app.command(name="mcp-serve")
def mcp_serve(
    transport: Annotated[str, typer.Option("--transport", help="Transport: stdio or http")] = "stdio",
    host: Annotated[str, typer.Option("--host", help="HTTP host")] = "localhost",
    port: Annotated[int, typer.Option("--port", help="HTTP port")] = 8000,
):
    """Start MCP server for AI-assisted querying."""
    from topdown.auth import AuthConfig
    from topdown.mcp_server import check_server_settings, run_server

    try:
        profile = check_server_settings()
    except ValueError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(2)
    if transport == "http":
        console.print(f"Tool profile: {profile}", markup=False)
        auth_config = AuthConfig.from_env()
        if not auth_config.is_enabled:
            console.print("[yellow]Warning:[/yellow] HTTP transport with no auth. Run 'topdown setup' for production use.")
        else:
            console.print(f"[green]Auth:[/green] {auth_config.mode}")

    run_server(transport=transport, host=host, port=port)


@app.command()
def version():
    """Show version."""
    console.print(f"topdown-profiler {__version__}")


def app_main():
    """Entry point for pyproject.toml scripts."""
    app()


if __name__ == "__main__":
    app_main()
