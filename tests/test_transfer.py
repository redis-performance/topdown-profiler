"""Export/import of Linux TMA runs, on both storage backends."""

import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

from topdown import transfer
from topdown.analysis.compare import compare_runs, summarize_comparison
from topdown.analysis.funnel import build_funnel, format_funnel_text
from topdown.storage.models import Run, Sample
from topdown.transfer import export_run, import_run, validate_document

from tests.conftest import INTEL_RUN_A, INTEL_RUN_B, load_intel_runs
from tests.test_storage_units import backend  # noqa: F401  (sqlite + PostgreSQL when TOPDOWN_TEST_DSN is set)


def _strip(metrics):
    return sorted((m["metric_name"], m["unit"], round(m["avg_value"], 9), m["sample_count"]) for m in metrics)


def _document(**run_overrides):
    run = {
        "run_id": "client-run-1",
        "process_name": "redis-server",
        "level": 2,
        "system_wide": False,
        "started_at": "2026-01-02T03:04:05+00:00",
        "ended_at": "2026-01-02T03:04:35+00:00",
        "duration_seconds": 30.0,
        "labels": {"test_name": "set-get", "git_branch": "unstable"},
    }
    run.update(run_overrides)
    return {
        "format": "topdown-run",
        "version": 1,
        "run": run,
        "samples": [
            {"timestamp": 1.0, "cpu": None, "metric_name": "Backend_Bound", "value": 40.0, "unit": "% Slots",
             "status": ""},
            {"timestamp": 1.0, "cpu": 3, "metric_name": "Retiring", "value": 35.5, "unit": "% Slots <",
             "status": "<"},
        ],
    }


def test_round_trip_answers_queries_like_the_original(backend, tmp_path):  # noqa: F811
    load_intel_runs(backend)
    doc_a, doc_b = export_run(backend, INTEL_RUN_A), export_run(backend, INTEL_RUN_B)
    # The document is plain JSON.
    doc_a, doc_b = json.loads(json.dumps(doc_a)), json.loads(json.dumps(doc_b))
    assert doc_a["format"] == "topdown-run" and doc_a["version"] == 1
    assert doc_a["run"]["run_id"] == INTEL_RUN_A and len(doc_a["samples"]) == 6

    new_a, new_b = import_run(backend, doc_a), import_run(backend, doc_b)
    assert new_a["duplicate"] is False and new_a["samples"] == 6
    assert new_a["run_id"] not in (INTEL_RUN_A, INTEL_RUN_B)

    original, imported = backend.get_run(INTEL_RUN_A), backend.get_run(new_a["run_id"])
    assert (imported.process_name, imported.level, imported.system_wide) == (
        original.process_name, original.level, original.system_wide)
    assert abs((imported.started_at - original.started_at).total_seconds()) < 1e-3
    assert imported.labels["source_run_id"] == INTEL_RUN_A
    assert imported.labels["imported"] == "true"
    assert len(imported.labels["import_sha256"]) == 64

    metrics = {rid: backend.get_aggregated_metrics(rid) for rid in (INTEL_RUN_A, INTEL_RUN_B, new_a["run_id"],
                                                                      new_b["run_id"])}
    assert _strip(metrics[INTEL_RUN_A]) == _strip(metrics[new_a["run_id"]])
    assert format_funnel_text(build_funnel(metrics[INTEL_RUN_A], max_level=4)) == format_funnel_text(
        build_funnel(metrics[new_a["run_id"]], max_level=4))
    assert summarize_comparison(compare_runs(metrics[INTEL_RUN_A], metrics[INTEL_RUN_B])) == summarize_comparison(
        compare_runs(metrics[new_a["run_id"]], metrics[new_b["run_id"]]))
    assert compare_runs(metrics[INTEL_RUN_A], metrics[new_a["run_id"]]) == []

    # Re-exporting the imported run gives the same samples.
    assert export_run(backend, new_a["run_id"])["samples"] == doc_a["samples"]


def test_duplicate_import_returns_existing_run(backend):  # noqa: F811
    first = import_run(backend, _document())
    second = import_run(backend, _document())
    assert second == {**first, "duplicate": True}
    assert len(backend.list_runs(labels={"source_run_id": "client-run-1"})) == 1

    # Changing the content is a different document.
    changed = _document()
    changed["samples"][0]["value"] = 41.0
    assert import_run(backend, changed)["duplicate"] is False

    # The producer block is not content.
    produced = _document()
    produced["producer"] = {"name": "topdown-profiler", "version": "9.9.9"}
    assert import_run(backend, produced)["run_id"] == first["run_id"]


def test_duplicates_are_scoped_by_operator_labels(backend):  # noqa: F811
    a = import_run(backend, _document(), {"tenant": "team-a"})
    b = import_run(backend, _document(), {"tenant": "team-b"})
    assert not a["duplicate"] and not b["duplicate"] and a["run_id"] != b["run_id"]
    again = import_run(backend, _document(), {"tenant": "team-a"})
    assert again["duplicate"] and again["run_id"] == a["run_id"]


def test_label_precedence(backend):  # noqa: F811
    doc = _document(labels={"tenant": "spoofed", "imported": "false", "source_run_id": "x",
                            "import_sha256": "0" * 64, "git_branch": "mine"})
    result = import_run(backend, doc, {"tenant": "team-a", "host_group": "lab"})
    labels = backend.get_run(result["run_id"]).labels
    assert labels["tenant"] == "team-a"
    assert labels["host_group"] == "lab"
    assert labels["git_branch"] == "mine"
    assert labels["imported"] == "true"
    assert labels["source_run_id"] == "client-run-1"
    assert labels["import_sha256"] == transfer.document_sha256(validate_document(doc))
    with pytest.raises(ValueError, match="must not set"):
        import_run(backend, _document(), {"import_sha256": "x"})


def test_export_rejects_missing_and_native_runs(sqlite_backend):
    with pytest.raises(ValueError, match="not found"):
        export_run(sqlite_backend, "missing")
    sqlite_backend.insert_run(Run(run_id="apple-1", labels={"collector": "apple"}))
    with pytest.raises(ValueError, match="Only Linux TMA"):
        export_run(sqlite_backend, "apple-1")


def _set(path, value):
    def mutate(doc):
        target = doc
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        return doc
    return mutate


def _delete(path):
    def mutate(doc):
        target = doc
        for key in path[:-1]:
            target = target[key]
        del target[path[-1]]
        return doc
    return mutate


BIG = "A" * 100_000
FUTURE = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()

INVALID = {
    "not an object": (lambda doc: [doc], "must be a JSON object"),
    "unknown top-level": (_set(["extra"], BIG), "unknown field"),
    "unknown huge key": (_set([BIG], 1), "non-identifier keys"),
    "missing samples": (_delete(["samples"]), "missing samples"),
    "wrong format": (_set(["format"], "other"), "format must be"),
    "wrong version": (_set(["version"], 2), "version must be"),
    "bool version": (_set(["version"], True), "version must be"),
    "run not object": (_set(["run"], "x"), "run must be an object"),
    "unknown run field": (_set(["run", "sql"], 1), "unknown field"),
    "missing run field": (_delete(["run", "level"]), "missing level"),
    "level type": (_set(["run", "level"], "2"), "level must be an integer"),
    "level range": (_set(["run", "level"], 99), "level must be between"),
    "level bool": (_set(["run", "level"], True), "level must be an integer"),
    "system_wide type": (_set(["run", "system_wide"], 1), "system_wide must be a boolean"),
    "naive start": (_set(["run", "started_at"], "2026-01-02T03:04:05"), "UTC offset"),
    "bad start": (_set(["run", "started_at"], "yesterday"), "ISO-8601"),
    "future start": (_set(["run", "started_at"], FUTURE), "in the future"),
    "bad end": (_set(["run", "ended_at"], 5), "must be a string"),
    "nan duration": (_set(["run", "duration_seconds"], float("nan")), "must be finite"),
    "negative duration": (_set(["run", "duration_seconds"], -1), "duration_seconds must be between"),
    "huge int duration": (_set(["run", "duration_seconds"], 10**400), "out of range"),
    "empty process": (_set(["run", "process_name"], ""), "must not be empty"),
    "long process": (_set(["run", "process_name"], BIG), "longer than"),
    "nul process": (_set(["run", "process_name"], "redis\x00"), "control characters"),
    "surrogate process": (_set(["run", "process_name"], "redis\ud800"), "invalid Unicode"),
    "run id chars": (_set(["run", "run_id"], "a b"), "outside the allowed set"),
    "labels type": (_set(["run", "labels"], ["a"]), "labels must be an object"),
    "too many labels": (_set(["run", "labels"], {f"k{i}": "v" for i in range(200)}), "more than"),
    "label key chars": (_set(["run", "labels"], {"bad key": "v"}), "outside the allowed set"),
    "label key length": (_set(["run", "labels"], {"k" * 65: "v"}), "longer than"),
    "label value type": (_set(["run", "labels"], {"k": 1}), "must be a string"),
    "label value length": (_set(["run", "labels"], {"k": BIG}), "longer than"),
    "apple collector": (_set(["run", "labels"], {"collector": "apple"}), "native Apple"),
    "samples type": (_set(["samples"], {}), "samples must be an array"),
    "no samples": (_set(["samples"], []), "must not be empty"),
    "sample type": (_set(["samples", 0], "x"), r"samples\[0\] must be an object"),
    "sample unknown field": (_set(["samples", 1, "run_id"], "x"), r"samples\[1\] has 1 unknown"),
    "sample missing value": (_delete(["samples", 0, "value"]), "missing value"),
    "sample nan": (_set(["samples", 0, "value"], float("inf")), "must be finite"),
    "sample string value": (_set(["samples", 0, "value"], "1"), "must be a number"),
    "sample timestamp": (_set(["samples", 0, "timestamp"], None), "must be a number"),
    "sample cpu": (_set(["samples", 0, "cpu"], -1), "cpu must be between"),
    "sample cpu float": (_set(["samples", 0, "cpu"], 1.5), "cpu must be an integer"),
    "metric chars": (_set(["samples", 0, "metric_name"], "Backend_Bound'; DROP"), "outside the allowed set"),
    "metric length": (_set(["samples", 0, "metric_name"], "A" * 201), "longer than"),
    "unit chars": (_set(["samples", 0, "unit"], "%\n"), "control characters"),
    "unit non-ascii": (_set(["samples", 0, "unit"], "%é"), "outside the allowed set"),
}


@pytest.mark.parametrize("case", sorted(INVALID))
def test_invalid_documents_are_rejected_without_echo(sqlite_backend, case):
    mutate, message = INVALID[case]
    doc = mutate(copy.deepcopy(_document()))
    with pytest.raises(ValueError, match=message) as error:
        import_run(sqlite_backend, doc)
    assert len(str(error.value)) < 200
    assert sqlite_backend.list_runs() == []


def test_sample_cap(sqlite_backend, monkeypatch):
    monkeypatch.setattr(transfer, "MAX_SAMPLES", 3)
    doc = _document()
    doc["samples"] = doc["samples"] * 2
    with pytest.raises(ValueError, match="more than 3"):
        import_run(sqlite_backend, doc)
    assert validate_document(_document())["samples"]


def test_default_sample_cap():
    assert transfer.MAX_SAMPLES == 200_000


def test_imported_run_with_old_start_keeps_its_time(sqlite_backend):
    result = import_run(sqlite_backend, _document())
    assert result["started_at"] == "2026-01-02T03:04:05+00:00"
    assert sqlite_backend.list_runs(last_hours=24) == []
    assert [r.run_id for r in sqlite_backend.list_runs()] == [result["run_id"]]


def test_cli_export_import_round_trip(tmp_path):
    from typer.testing import CliRunner

    from topdown.cli import app
    from topdown.storage.sqlite_backend import SQLiteBackend

    source, target = tmp_path / "a.db", tmp_path / "b.db"
    db = SQLiteBackend(source)
    db.initialize()
    load_intel_runs(db)
    db.insert_run(Run(run_id="r-cpu", process_name="p", level=1))
    db.insert_samples([Sample(run_id="r-cpu", timestamp=0.5, cpu=7, metric_name="Retiring", value=1.0)])
    db.close()

    runner = CliRunner()
    exported = runner.invoke(app, ["export", "--run-id", INTEL_RUN_A, "--db", str(source)])
    assert exported.exit_code == 0, exported.output
    document = json.loads(exported.stdout)
    assert document["run"]["run_id"] == INTEL_RUN_A

    out = tmp_path / "run.json"
    assert runner.invoke(app, ["export", "-r", INTEL_RUN_A, "--db", str(source), "-o", str(out)]).exit_code == 0
    imported = runner.invoke(app, ["import", str(out), "--db", str(target), "--json"])
    assert imported.exit_code == 0, imported.output
    result = json.loads(imported.stdout)
    assert result["duplicate"] is False and result["samples"] == 6

    again = runner.invoke(app, ["import", "-", "--db", str(target), "--json"], input=out.read_text())
    assert json.loads(again.stdout)["duplicate"] is True

    missing = runner.invoke(app, ["export", "-r", "nope", "--db", str(source)])
    assert missing.exit_code == 1 and "not found" in missing.output

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"format": "topdown-run", "version": 1, "run": {}, "samples": [], "x": 1}))
    rejected = runner.invoke(app, ["import", str(bad), "--db", str(target)])
    assert rejected.exit_code == 1 and "unknown field" in rejected.output

    garbage = tmp_path / "garbage.json"
    garbage.write_text("{not json")
    assert runner.invoke(app, ["import", str(garbage), "--db", str(target)]).exit_code == 1

    cpu_doc = runner.invoke(app, ["export", "-r", "r-cpu", "--db", str(source)])
    assert json.loads(cpu_doc.stdout)["samples"][0]["cpu"] == 7


def test_failed_sample_insert_leaves_nothing_and_retry_succeeds(backend, monkeypatch):  # noqa: F811
    original = backend.insert_samples
    calls = []

    def fail_once(samples):
        calls.append(len(samples))
        if len(calls) == 1:
            original(samples[:1])  # part of the rows reach the open transaction first
            raise RuntimeError("disk full")
        return original(samples)

    monkeypatch.setattr(backend, "insert_samples", fail_once)
    with pytest.raises(RuntimeError, match="disk full"):
        import_run(backend, _document())
    assert backend.list_runs() == []

    retry = import_run(backend, _document())
    assert retry["duplicate"] is False and retry["samples"] == 2
    assert len(backend.get_samples(retry["run_id"])) == 2
    assert import_run(backend, _document())["duplicate"] is True


def test_partial_run_with_same_hash_is_replaced(backend):  # noqa: F811
    doc = _document()
    digest = transfer.document_sha256(validate_document(doc))
    partial = Run(process_name="redis-server", labels={"import_sha256": digest, "imported": "true"})
    backend.insert_run(partial)
    backend.insert_samples([Sample(run_id=partial.run_id, timestamp=1.0, metric_name="Backend_Bound", value=40.0)])

    result = import_run(backend, doc)
    assert result["duplicate"] is False and result["samples"] == 2
    assert backend.get_run(partial.run_id) is None
    assert [r.run_id for r in backend.list_runs()] == [result["run_id"]]
