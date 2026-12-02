"""PostgreSQL storage backend implementation using psycopg v3."""

import json
import uuid
from datetime import datetime

import psycopg
from psycopg.rows import dict_row

from topdown.storage.base import StorageBackend, escape_like, window_hours
from topdown.apple_json import TEXT_KEY, decode_document, encode_document
from topdown.storage.models import Run, Sample
from topdown.storage.schema import POSTGRESQL_SCHEMA
from topdown.storage.sql_queries import SqlNodeQueries
from topdown.units import normalized_unit_sql


def _is_valid_uuid(val: str) -> bool:
    try:
        uuid.UUID(val)
        return True
    except (ValueError, AttributeError):
        return False


_SAMPLE_UNIT = normalized_unit_sql("unit", pct="%%")


class PostgreSQLBackend(SqlNodeQueries, StorageBackend):
    PH = "%s"
    PCT = "%%"
    RUN_ID = "r.run_id::text AS run_id"
    COLLATE = ' COLLATE "C"'
    # PostgreSQL stores NaN and treats NaN = NaN as true; one NaN sample would
    # otherwise make a node's average NaN. (SQLite stores NaN as NULL, so the
    # NOT NULL value column rejects it.)
    VALUE_FILTER = " AND s.value <> 'NaN'"

    def _time_condition(self, last_hours: float) -> tuple[str, list]:
        return "r.started_at >= NOW() - make_interval(secs => %s)", [window_hours(last_hours) * 3600]

    def _label_condition(self, key: str, value: str) -> tuple[str, list]:
        return "r.labels->>%s = %s", [key, value]

    def _name_filter(self, metric_names: list[str]) -> tuple[str, list]:
        return "s.metric_name = ANY(%s)", [metric_names]

    def __init__(self, dsn: str):
        self.dsn = dsn
        self._conn: psycopg.Connection | None = None

    def _get_conn(self) -> psycopg.Connection:
        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(self.dsn, row_factory=dict_row)
        return self._conn

    def initialize(self) -> None:
        conn = self._get_conn()
        try:
            # IF NOT EXISTS still races on PostgreSQL's catalog during concurrent first use.
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('topdown-profiler schema'), hashtext(current_schema()))")
            with conn.cursor() as cur:
                for statement in POSTGRESQL_SCHEMA.split(";"):
                    statement = statement.strip()
                    if statement:
                        cur.execute(statement)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    def insert_run(self, run: Run) -> str:
        conn = self._get_conn()
        conn.execute(
            """INSERT INTO runs (run_id, started_at, ended_at, duration_seconds,
               process_name, level, system_wide, labels)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
            (
                run.run_id,
                run.started_at,
                run.ended_at,
                run.duration_seconds,
                run.process_name,
                run.level,
                run.system_wide,
                json.dumps(run.labels),
            ),
        )
        conn.commit()
        return run.run_id

    def update_run(self, run_id: str, ended_at: datetime, duration_seconds: float) -> None:
        conn = self._get_conn()
        conn.execute(
            "UPDATE runs SET ended_at = %s, duration_seconds = %s WHERE run_id = %s",
            (ended_at, duration_seconds, run_id),
        )
        conn.commit()

    def insert_samples(self, samples: list[Sample]) -> int:
        if not samples:
            return 0
        conn = self._get_conn()
        with conn.cursor() as cur:
            with cur.copy(
                "COPY samples (run_id, timestamp, cpu, metric_name, value, unit, status) "
                "FROM STDIN"
            ) as copy:
                for s in samples:
                    copy.write_row((s.run_id, s.timestamp, s.cpu, s.metric_name, s.value, s.unit, s.status))
        conn.commit()
        return len(samples)

    def delete_run(self, run_id: str) -> None:
        if not _is_valid_uuid(run_id):
            return
        conn = self._get_conn()
        # A failed COPY leaves the connection in an aborted transaction.
        conn.rollback()
        conn.execute("DELETE FROM runs WHERE run_id = %s", (run_id,))
        conn.commit()

    def get_run(self, run_id: str) -> Run | None:
        if not _is_valid_uuid(run_id):
            return None
        conn = self._get_conn()
        row = conn.execute("SELECT * FROM runs WHERE run_id = %s", (run_id,)).fetchone()
        if not row:
            return None
        return self._row_to_run(row)

    def insert_stax_result(self, run: Run, document: dict) -> str:
        return self._insert_profile_document(run, document, "stax_results")

    def insert_apple_result(self, run: Run, document: dict) -> str:
        return self._insert_profile_document(run, document, "apple_results")

    def _insert_profile_document(self, run: Run, document: dict, table: str) -> str:
        from topdown.collector.apple_runtime import check_cancelled

        check_cancelled()
        payload = encode_document(document)
        kind = document["result"]["measurement_kind"]
        conn = self._get_conn()
        try:
            check_cancelled()
            conn.execute(
                """INSERT INTO runs (run_id, started_at, ended_at, duration_seconds,
                   process_name, level, system_wide, labels) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (run.run_id, run.started_at, run.ended_at, run.duration_seconds,
                 run.process_name, run.level, run.system_wide, json.dumps(run.labels)),
            )
            conn.execute(f"INSERT INTO {table} (run_id, measurement_kind, document) VALUES (%s, %s, %s)",
                         (run.run_id, kind, payload))
            check_cancelled()
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return run.run_id

    def get_stax_result(self, run_id: str) -> dict | None:
        if not _is_valid_uuid(run_id):
            return None
        row = self._get_conn().execute("SELECT document FROM stax_results WHERE run_id = %s", (run_id,)).fetchone()
        return decode_document(row["document"]) if row else None

    def get_apple_result(self, run_id: str) -> dict | None:
        if not _is_valid_uuid(run_id):
            return None
        row = self._get_conn().execute("SELECT document FROM apple_results WHERE run_id = %s", (run_id,)).fetchone()
        return decode_document(row["document"]) if row else None

    def get_stax_result_page(self, run_id: str, omit_fields: tuple[str, ...], section: str | None = None,
                             offset: int = 0, limit: int = 100) -> dict | None:
        return self._get_profile_result_page("stax_results", run_id, omit_fields, section, offset, limit)

    def get_apple_result_page(self, run_id: str, omit_fields: tuple[str, ...], section: str | None = None,
                              offset: int = 0, limit: int = 100) -> dict | None:
        return self._get_profile_result_page("apple_results", run_id, omit_fields, section, offset, limit)

    def _get_profile_result_page(self, table: str, run_id: str, omit_fields: tuple[str, ...], section: str | None,
                                 offset: int, limit: int) -> dict | None:
        if not _is_valid_uuid(run_id):
            return None
        row = self._get_conn().execute(f"""
            SELECT CASE WHEN a.encoded THEN NULL ELSE (a.document - 'result') || jsonb_build_object(
                       'result', (a.document->'result') - %(omit)s::text[]) END AS document,
                   CASE WHEN a.encoded THEN a.document->>%(text_key)s END AS encoded_document,
                   CASE WHEN jsonb_typeof(a.document->'result'->%(section)s::text) = 'array'
                       THEN jsonb_array_length(a.document->'result'->%(section)s::text) END AS total,
                   CASE WHEN jsonb_typeof(a.document->'result'->%(section)s::text) = 'array' THEN (
                       SELECT COALESCE(jsonb_agg(value ORDER BY ordinality), '[]'::jsonb) FROM (
                           SELECT value, ordinality
                           FROM jsonb_array_elements(a.document->'result'->%(section)s::text) WITH ORDINALITY
                           WHERE ordinality > %(offset)s AND ordinality <= %(end)s
                           ORDER BY ordinality
                       ) page
                   ) END AS rows
            FROM (
                SELECT document, jsonb_typeof(document->%(text_key)s) = 'string'
                       AND document - %(text_key)s = '{{}}'::jsonb AS encoded
                FROM {table} WHERE run_id = %(run_id)s
            ) a
        """, {"run_id": run_id, "omit": list(omit_fields), "section": section,
              "text_key": TEXT_KEY,
              "offset": min(offset, 2**63 - 1), "end": min(offset + limit, 2**63 - 1)}).fetchone()
        if row is None:
            return None
        if row["encoded_document"] is not None:
            document = decode_document({TEXT_KEY: row["encoded_document"]})
            result = document["result"]
            rows = result.get(section) if section is not None else None
            return {"metadata": document["metadata"], "result": {k: v for k, v in result.items() if k not in omit_fields},
                    "total": len(rows) if isinstance(rows, list) else None,
                    "rows": rows[offset:offset + limit] if isinstance(rows, list) else None}
        return {"metadata": row["document"]["metadata"], "result": row["document"]["result"],
                "rows": row["rows"], "total": row["total"]}

    def list_runs(
        self,
        process_name: str | None = None,
        labels: dict[str, str] | None = None,
        last_hours: float | None = None,
        limit: int = 50,
    ) -> list[Run]:
        conn = self._get_conn()
        query = "SELECT * FROM runs WHERE TRUE"
        params: list = []

        if process_name:
            query += " AND process_name = %s"
            params.append(process_name)

        if last_hours is not None:
            query += " AND started_at >= NOW() - make_interval(secs => %s)"
            params.append(window_hours(last_hours) * 3600)

        if labels:
            for key, value in labels.items():
                query += " AND labels->>%s = %s"
                params.extend([key, value])

        query += " ORDER BY started_at DESC LIMIT %s"
        params.append(limit)

        rows = conn.execute(query, params).fetchall()
        return [self._row_to_run(r) for r in rows]

    def get_samples(self, run_id: str, metric_name: str | None = None) -> list[Sample]:
        if not _is_valid_uuid(run_id):
            return []
        conn = self._get_conn()
        if metric_name:
            rows = conn.execute(
                "SELECT * FROM samples WHERE run_id = %s AND metric_name LIKE %s ESCAPE '\\' ORDER BY timestamp",
                (run_id, "%" + escape_like(metric_name) + "%"),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM samples WHERE run_id = %s ORDER BY timestamp",
                (run_id,),
            ).fetchall()
        return [self._row_to_sample(r) for r in rows]

    def get_aggregated_metrics(self, run_id: str) -> list[dict]:
        if not _is_valid_uuid(run_id):
            return []
        conn = self._get_conn()
        rows = conn.execute(
            f"""SELECT metric_name, AVG(value) as avg_value, {_SAMPLE_UNIT} as unit,
                      MIN(value) as min_value, MAX(value) as max_value, COUNT(*) as sample_count
               FROM samples WHERE run_id = %s
               GROUP BY metric_name, {_SAMPLE_UNIT}
               ORDER BY avg_value DESC""",
            (run_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        if self._conn and not self._conn.closed:
            self._conn.close()
            self._conn = None

    @staticmethod
    def _row_to_run(row: dict) -> Run:
        labels = row.get("labels", "{}")
        if isinstance(labels, str):
            labels = json.loads(labels)
        return Run(
            run_id=str(row["run_id"]),
            started_at=row["started_at"] if isinstance(row["started_at"], datetime) else datetime.fromisoformat(str(row["started_at"])),
            ended_at=row["ended_at"] if isinstance(row.get("ended_at"), datetime) else (datetime.fromisoformat(str(row["ended_at"])) if row.get("ended_at") else None),
            duration_seconds=float(row.get("duration_seconds", 0)),
            process_name=row.get("process_name", ""),
            level=int(row.get("level", 1)),
            system_wide=bool(row.get("system_wide", False)),
            labels=labels,
        )

    @staticmethod
    def _row_to_sample(row: dict) -> Sample:
        return Sample(
            sample_id=row.get("sample_id"),
            run_id=str(row["run_id"]),
            timestamp=float(row.get("timestamp", 0)),
            cpu=row.get("cpu"),
            metric_name=row.get("metric_name", ""),
            value=float(row.get("value", 0)),
            unit=row.get("unit", "%"),
            status=row.get("status", ""),
        )
