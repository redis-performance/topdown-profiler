"""Export a stored Linux TMA run as JSON and import it into another database.

The import side assumes the document comes from an untrusted client (a shared
MCP server): every field is validated, the server assigns the run ID, and the
same document is stored only once per set of operator-supplied labels.
"""

import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone

from topdown.apple_json import sql_text
from topdown.storage.models import Run, Sample

FORMAT = "topdown-run"
VERSION = 1

MAX_SAMPLES = 200_000
MAX_LABELS = 128
MAX_LABEL_KEY_LENGTH = 64
MAX_LABEL_VALUE_LENGTH = 1024
MAX_PROCESS_NAME_LENGTH = 256
MAX_METRIC_NAME_LENGTH = 200
MAX_UNIT_LENGTH = 32
MAX_LEVEL = 10
MAX_DURATION_SECONDS = 365 * 24 * 3600.0
MAX_CPU = 2**31 - 1
# A future start time would make the run "the latest" for every filter it matches.
MAX_CLOCK_SKEW = timedelta(days=1)

LABEL_IMPORTED = "imported"
LABEL_SOURCE_RUN_ID = "source_run_id"
LABEL_SHA256 = "import_sha256"
RESERVED_LABELS = (LABEL_IMPORTED, LABEL_SOURCE_RUN_ID, LABEL_SHA256)

_TOP_LEVEL = {"format", "version", "producer", "run", "samples"}
_RUN_REQUIRED = {"run_id", "process_name", "level", "system_wide", "started_at", "duration_seconds", "labels"}
_RUN_FIELDS = _RUN_REQUIRED | {"ended_at"}
_SAMPLE_REQUIRED = {"timestamp", "metric_name", "value"}
_SAMPLE_FIELDS = _SAMPLE_REQUIRED | {"cpu", "unit", "status"}

_METRIC_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:\-]*")
_LABEL_KEY = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:\-]*")
_SHORT_TEXT = re.compile(r"[ -~]*")  # printable ASCII: units and status markers ("% Slots", "<")
_RUN_ID = re.compile(r"[A-Za-z0-9_.:\-]{1,128}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def export_run(store, run_id: str) -> dict:
    """Return a JSON-serialisable document holding a stored Linux TMA run and all its samples."""
    run = store.get_run(run_id)
    if run is None:
        raise ValueError(f"Run '{run_id}' not found")
    if run.labels.get("collector") in ("apple", "stax"):
        raise ValueError("Only Linux TMA runs can be exported; Apple and Stax runs keep native documents")
    from topdown import __version__

    return {
        "format": FORMAT,
        "version": VERSION,
        "producer": {"name": "topdown-profiler", "version": __version__},
        "run": {
            "run_id": run.run_id,
            "process_name": run.process_name,
            "level": run.level,
            "system_wide": run.system_wide,
            "started_at": _utc(run.started_at).isoformat(),
            "ended_at": _utc(run.ended_at).isoformat() if run.ended_at else None,
            "duration_seconds": run.duration_seconds,
            "labels": dict(run.labels),
        },
        "samples": [
            {
                "timestamp": s.timestamp,
                "cpu": s.cpu,
                "metric_name": s.metric_name,
                "value": s.value,
                "unit": s.unit,
                "status": s.status,
            }
            for s in store.get_samples(run.run_id)
        ],
    }


def _fail(where: str, problem: str):
    raise ValueError(f"Invalid topdown-run document: {where} {problem}")


def _check_keys(value, where: str, required: set, allowed: set) -> None:
    if not isinstance(value, dict):
        _fail(where, "must be an object")
    unknown = [k for k in value if k not in allowed]
    if unknown:
        names = sorted(k for k in unknown if isinstance(k, str) and len(k) <= 32 and k.isidentifier())
        shown = ", ".join(names[:5]) if names else "non-identifier keys"
        _fail(where, f"has {len(unknown)} unknown field(s) ({shown})")
    missing = sorted(required - value.keys())
    if missing:
        _fail(where, f"is missing {', '.join(missing)}")


def _text(value, where: str, max_length: int, pattern: re.Pattern | None = None, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(where, "must be a string")
    if not value and not allow_empty:
        _fail(where, "must not be empty")
    if len(value) > max_length:
        _fail(where, f"is longer than {max_length} characters")
    if not sql_text(value) or _CONTROL.search(value):
        _fail(where, "contains control characters or invalid Unicode")
    if pattern is not None and value and not pattern.fullmatch(value):
        _fail(where, "contains characters outside the allowed set")
    return value


def _number(value, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(where, "must be a number")
    try:
        number = float(value)
    except OverflowError:
        _fail(where, "is out of range")
    if not math.isfinite(number):
        _fail(where, "must be finite")
    return number


def _integer(value, where: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(where, "must be an integer")
    if not low <= value <= high:
        _fail(where, f"must be between {low} and {high}")
    return value


def _timestamp(value, where: str) -> datetime:
    _text(value, where, 64, _SHORT_TEXT)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        _fail(where, "must be an ISO-8601 timestamp")
    if parsed.tzinfo is None:
        _fail(where, "must include a UTC offset")
    return parsed.astimezone(timezone.utc)


def _labels(value, where: str) -> dict[str, str]:
    if not isinstance(value, dict):
        _fail(where, "must be an object")
    if len(value) > MAX_LABELS:
        _fail(where, f"has more than {MAX_LABELS} entries")
    labels = {}
    for index, (key, item) in enumerate(value.items()):
        _text(key, f"{where} key #{index}", MAX_LABEL_KEY_LENGTH, _LABEL_KEY)
        labels[key] = _text(item, f"{where}[{key}]", MAX_LABEL_VALUE_LENGTH, allow_empty=True)
    return labels


def validate_document(document) -> dict:
    """Validate an untrusted document and return a normalised copy.

    Raises ``ValueError`` with a short message that names the offending field
    but never repeats its value.
    """
    if not isinstance(document, dict):
        _fail("document", "must be a JSON object")
    _check_keys(document, "document", {"format", "version", "run", "samples"}, _TOP_LEVEL)
    if document["format"] != FORMAT:
        _fail("format", f"must be '{FORMAT}'")
    if isinstance(document["version"], bool) or document["version"] != VERSION:
        _fail("version", f"must be {VERSION}")
    producer = document.get("producer")
    if producer is not None:
        _check_keys(producer, "producer", set(), {"name", "version"})
        for key, item in producer.items():
            _text(item, f"producer.{key}", 64, _SHORT_TEXT)

    source = document["run"]
    _check_keys(source, "run", _RUN_REQUIRED, _RUN_FIELDS)
    started_at = _timestamp(source["started_at"], "run.started_at")
    if started_at > datetime.now(timezone.utc) + MAX_CLOCK_SKEW:
        _fail("run.started_at", "is in the future")
    ended_at = source.get("ended_at")
    if ended_at is not None:
        ended_at = _timestamp(ended_at, "run.ended_at")
    if not isinstance(source["system_wide"], bool):
        _fail("run.system_wide", "must be a boolean")
    duration = _number(source["duration_seconds"], "run.duration_seconds")
    if not 0 <= duration <= MAX_DURATION_SECONDS:
        _fail("run.duration_seconds", f"must be between 0 and {MAX_DURATION_SECONDS:.0f}")
    labels = _labels(source["labels"], "run.labels")
    if labels.get("collector") in ("apple", "stax"):
        _fail("run.labels[collector]", "names a native Apple/Stax collector; only Linux TMA runs can be imported")
    run = {
        "run_id": _text(source["run_id"], "run.run_id", 128, _RUN_ID),
        "process_name": _text(source["process_name"], "run.process_name", MAX_PROCESS_NAME_LENGTH),
        "level": _integer(source["level"], "run.level", 0, MAX_LEVEL),
        "system_wide": source["system_wide"],
        "started_at": started_at.isoformat(),
        "ended_at": ended_at.isoformat() if ended_at else None,
        "duration_seconds": duration,
        "labels": labels,
    }

    rows = document["samples"]
    if not isinstance(rows, list):
        _fail("samples", "must be an array")
    if not rows:
        _fail("samples", "must not be empty")
    if len(rows) > MAX_SAMPLES:
        _fail("samples", f"has more than {MAX_SAMPLES} entries")
    samples = []
    for index, row in enumerate(rows):
        where = f"samples[{index}]"
        _check_keys(row, where, _SAMPLE_REQUIRED, _SAMPLE_FIELDS)
        cpu = row.get("cpu")
        samples.append({
            "timestamp": _number(row["timestamp"], f"{where}.timestamp"),
            "cpu": None if cpu is None else _integer(cpu, f"{where}.cpu", 0, MAX_CPU),
            "metric_name": _text(row["metric_name"], f"{where}.metric_name", MAX_METRIC_NAME_LENGTH, _METRIC_NAME),
            "value": _number(row["value"], f"{where}.value"),
            "unit": _text(row.get("unit", "%"), f"{where}.unit", MAX_UNIT_LENGTH, _SHORT_TEXT, allow_empty=True),
            "status": _text(row.get("status", ""), f"{where}.status", MAX_UNIT_LENGTH, _SHORT_TEXT, allow_empty=True),
        })
    return {"format": FORMAT, "version": VERSION, "run": run, "samples": samples}


def document_sha256(validated: dict) -> str:
    """SHA-256 of the run and samples in canonical JSON; the producer block is not part of the content."""
    content = {"format": validated["format"], "version": validated["version"],
               "run": validated["run"], "samples": validated["samples"]}
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def import_run(store, document, extra_labels: dict[str, str] | None = None) -> dict:
    """Store a run exported by ``export_run`` under a new, server-assigned run ID.

    Label precedence, lowest first: the document's labels, ``extra_labels``
    (set by the operator, e.g. a tenant), then the import bookkeeping labels
    (``imported``, ``source_run_id``, ``import_sha256``). A document already
    imported with the same ``extra_labels`` is not stored again; the existing
    run is returned with ``duplicate=True``.
    """
    validated = validate_document(document)
    extra = _labels(extra_labels or {}, "extra_labels")
    if any(key in extra for key in RESERVED_LABELS):
        raise ValueError(f"extra_labels must not set {', '.join(RESERVED_LABELS)}")
    digest = document_sha256(validated)
    source = validated["run"]

    for existing in store.list_runs(labels={LABEL_SHA256: digest, **extra}, limit=10):
        stored = _stored_sample_count(store, existing.run_id)
        if stored == len(validated["samples"]):
            return _result(existing, stored, True, source["run_id"])
        # A partial run left by an interrupted import (e.g. a crash): replace it.
        store.delete_run(existing.run_id)

    labels = {**source["labels"], **extra,
              LABEL_IMPORTED: "true", LABEL_SOURCE_RUN_ID: source["run_id"], LABEL_SHA256: digest}
    run = Run(
        process_name=source["process_name"],
        level=source["level"],
        system_wide=source["system_wide"],
        started_at=datetime.fromisoformat(source["started_at"]),
        ended_at=datetime.fromisoformat(source["ended_at"]) if source["ended_at"] else None,
        duration_seconds=source["duration_seconds"],
        labels=labels,
    )
    samples = [Sample(run_id=run.run_id, **row) for row in validated["samples"]]
    store.insert_run(run)
    try:
        store.insert_samples(samples)
    except BaseException:
        # Run and samples commit separately; never leave a run that would answer later imports as a duplicate.
        try:
            store.delete_run(run.run_id)
        except Exception:
            pass
        raise
    return _result(run, len(samples), False, source["run_id"])


def _stored_sample_count(store, run_id: str) -> int:
    return sum(int(m.get("sample_count") or 0) for m in store.get_aggregated_metrics(run_id))


def _result(run: Run, sample_count: int, duplicate: bool, source_run_id: str) -> dict:
    return {
        "run_id": run.run_id,
        "samples": sample_count,
        "duplicate": duplicate,
        "source_run_id": source_run_id,
        "process_name": run.process_name,
        "started_at": _utc(run.started_at).isoformat(),
        "labels": dict(run.labels),
    }
