#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["duckdb>=1.0", "pytz", "tzdata"]
# ///
"""Query Agents Live logs across current JSONL and archived records.

Default ordering is newest-first (ORDER BY ts DESC). Use --asc to reverse.
The `ts` column in the `log` view is typed TIMESTAMP WITH TIME ZONE, so
time math in --sql works: e.g. `WHERE ts > now() - INTERVAL 1 HOUR`.

Quick recipes
-------------
Last 20 entries for one agent (newest first):
    qlog.py taskflow-email-sync -n 20

Recent errors for one agent:
    qlog.py taskflow-email-sync --errors --since 1h

Errors across every log in the last hour (correlated):
    qlog.py --all --errors --since 1h

Slow runs (duration > 30s) in the last day:
    qlog.py --slow 30 --since 1d

Custom SQL (filters in WHERE; --sql is exclusive with filter flags):
    qlog.py --sql "SELECT agent_name, COUNT(*) FROM log
                   WHERE ts > now() - INTERVAL 1 HOUR
                   GROUP BY 1 ORDER BY 2 DESC"

--since/--until are independently optional and accept ISO-8601 or relative
forms: 30m, 2h, 1d, "1 hour ago", "2 days ago". ISO timestamps without an
offset use the Agents Live legacy UTC convention. qlog normalizes all accepted
forms to UTC before filtering and display.

Schema of the `log` view
------------------------
    ts             TIMESTAMP WITH TIME ZONE  -- parsed from the JSON `ts` field
    _src           VARCHAR                   -- source filename
    _jsonl         BOOLEAN                   -- source is JSONL (plaintext logs are FALSE)
    run_id         VARCHAR                   -- one run.py execution
    event_id       VARCHAR                   -- one physical JSONL event
    agent_name     VARCHAR
    phase          VARCHAR  (start|done|pre-processor|post-processor|activate|watcher|...)
    status         VARCHAR  (ok|error|skipped|start|...)
    trigger        VARCHAR  (cron|file-change|manual|...)
    duration_s     DOUBLE
    cost_usd       DOUBLE
    credits        DOUBLE
    premium_requests DOUBLE
    log_schema     INTEGER
    level          VARCHAR  (info|warning|error|...)
    message        VARCHAR
    error_category VARCHAR  (auto-injected into --columns when --errors is set)
    traceback      VARCHAR  -- printed separately under "-- Tracebacks --" in table mode
    _files         VARCHAR  -- basename list derived from changed_files (if present)

Other fields from the JSON (account, output, stderr, etc.) are exposed
as VARCHAR columns and addressable via --columns or --sql.
"""
from __future__ import annotations

import argparse
import glob as _glob
import json
import sys
from datetime import datetime
from collections.abc import Iterable
from pathlib import Path

import duckdb

# Dispatched standalone, so the package root goes on sys.path and imports stay
# absolute: a flat re-entry re-imports the package from outside and breaks it.
PACKAGE_PARENT = Path(__file__).resolve().parents[2]
if str(PACKAGE_PARENT) not in sys.path:
    sys.path.append(str(PACKAGE_PARENT))
from agents_live import preflight  # noqa: E402
from agents_live.obs import query, clock  # noqa: E402
from agents_live.paths import (  # noqa: E402
    host_logs_dir,
    repo_state_dir,
    resolve_root,
)


def logs_dir() -> Path:
    """This repo's log directory, resolved when it is asked for.

    Resolving at import time would make a missing project root a
    traceback from the import statement instead of this command's own
    sentence about what is wrong (#202).

    Read-only: the registry fallback is safe here (#192).
    """
    return repo_state_dir(resolve_root(allow_sole_registered=True)) / "logs"


def archive_dir() -> Path:
    return logs_dir() / "archive"


def archive_dirs() -> tuple[Path, ...]:
    return archive_dir(), host_logs_dir() / "archive"


def all_log_globs() -> list[str]:
    """This repo's logs unioned with the host-level logs.

    The host logs hold the built-in health-check loop and other
    repo-less operations; other repos are a --repo away.
    """
    return [
        str(logs_dir() / "*.jsonl"),
        str(logs_dir() / "*.log"),
        str(host_logs_dir() / "*.jsonl"),
        str(host_logs_dir() / "*.log"),
    ]

NORMALIZED_COLUMN_TYPES = {
    "duration_s": "DOUBLE",
    "cost_usd": "DOUBLE",
    "credits": "DOUBLE",
    "premium_requests": "DOUBLE",
    "log_schema": "INTEGER",
    "exit_code": "INTEGER",
}
REQUIRED_SCHEMA_FIELDS = ("ts", "agent_name", "log_schema")
MAX_SCHEMA_SAMPLES = 5

def _resolve_ts(value: str | None) -> str | None:
    """Normalize a bound through the decoder every reader shares."""
    return query.resolve_since(value)


def _expand(patterns: list[str]) -> list[str]:
    files: list[str] = []
    for p in patterns:
        files.extend(_glob.glob(p) if any(c in p for c in "*?[") else [p])
    return sorted(f for f in files if Path(f).is_file())


def _sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _is_jsonl(path: str) -> bool:
    """True when the file's first non-blank line looks like a JSON object.

    Plaintext logs (heartbeat, spawn stderr, transcript dumps) share the
    .log suffix; read_json_auto(ignore_errors=true) loads their lines as
    all-NULL rows. Each source is tagged so schema validation can scope
    itself to JSONL sources while plaintext stays queryable for
    diagnostics.
    """
    return query.is_jsonl(Path(path))


def build_view(
    con: duckdb.DuckDBPyConnection,
    patterns: list[str],
    archives: Path | Iterable[Path] | None = None,
    *,
    repositories: Iterable[str] = (),
    since: str | None = None,
    until: str | None = None,
    sql: str | None = None,
) -> None:
    """Create a `log` view over the given files plus retained archives.

    Each file is read separately (read_json_auto infers schema per file)
    and the results are unioned by name so schema drift across files
    doesn't collapse rows into a raw JSON column.

    `archives` names directories holding framework JSONL segments or legacy
    monthly Parquet archives. The caller knows which archives match its globs.

    `sql` selects optional clock views using parsed table references. `since`
    and `until` bound expected-slot work, not the underlying log view.

    Adds `_src` (filename) for provenance.
    """
    # Agents Live JSONL timestamps are UTC. DuckDB infers homogeneous ISO
    # strings as naive TIMESTAMP values in its session timezone, so pin the
    # session to UTC before ingestion to preserve aware instants and give
    # offset-free legacy rows a deterministic UTC interpretation.
    con.sql("SET TimeZone='UTC'")
    archive_paths = (
        ()
        if archives is None
        else (archives,) if isinstance(archives, Path)
        else tuple(archives)
    )
    def sources() -> tuple[list[str], list[str], list[Path]]:
        return (
            _expand(patterns),
            sorted({
                str(item)
                for directory in archive_paths
                if directory.is_dir()
                for pattern in ("*.jsonl", "*.log")
                for item in directory.glob(pattern)
            }),
            sorted({
                item
                for directory in archive_paths
                if directory.is_dir()
                for item in directory.glob("*.parquet")
            }),
        )

    def signature(items: tuple[list[str], list[str], list[Path]]) -> tuple:
        result = []
        for item in (*items[0], *items[1], *items[2]):
            try:
                stat = Path(item).stat()
            except FileNotFoundError:
                result.append((str(item), None))
            else:
                result.append((str(item), stat.st_dev, stat.st_ino,
                               stat.st_size, stat.st_mtime_ns))
        return tuple(result)

    for attempt in range(3):
        current_sources = sources()
        before = signature(current_sources)
        files, archived_logs, unified_files = current_sources
        selects = []
        try:
            for f in [*files, *archived_logs]:
                options = (
                    "format='newline_delimited', ignore_errors=true, "
                    "maximum_object_size=16777216"
                )
                read_expr = (
                    f"read_json_auto({_sql_string(f)}, {options})"
                )
                # Normalize inferred JSON columns before unioning schema drift.
                per_file_cols = con.sql(
                    f"DESCRIBE SELECT * FROM {read_expr}").fetchall()
                if per_file_cols:
                    columns = ", ".join(
                        f"{_sql_string(name)}: {_sql_string(dtype)}"
                        for name, dtype, *_ in per_file_cols)
                    read_expr = (
                        f"read_json_auto({_sql_string(f)}, {options}, "
                        f"columns={{{columns}}})")
                projection_parts: list[str] = []
                for name, dtype, *_ in per_file_cols:
                    identifier = '"' + name.replace('"', '""') + '"'
                    if name in {"usage", "attributes", "attempts"}:
                        projection_parts.append(
                            f"CAST(to_json({identifier}) AS VARCHAR) AS {identifier}")
                    elif dtype == "JSON":
                        projection_parts.append(
                            f"CAST({identifier} AS VARCHAR) AS {identifier}")
                    else:
                        projection_parts.append(identifier)
                cols_sql = ", ".join(projection_parts) if projection_parts else "*"
                jsonl_sql = "TRUE" if _is_jsonl(f) else "FALSE"
                archive_sql = "TRUE" if f in archived_logs else "FALSE"
                selects.append(
                    f"SELECT {cols_sql}, {_sql_string(Path(f).name)} AS _src, "
                    f"{jsonl_sql} AS _jsonl, {archive_sql} AS _archive FROM {read_expr}"
                )
            for parquet in unified_files:
                read_expr = f"read_parquet({_sql_string(str(parquet))})"
                parquet_columns = con.sql(
                    f"DESCRIBE SELECT * FROM {read_expr}").fetchall()
                replacements = []
                for name, dtype, *_ in parquet_columns:
                    if name not in {"usage", "attributes", "attempts"} or dtype == "VARCHAR":
                        continue
                    identifier = '"' + name.replace('"', '""') + '"'
                    value = identifier
                    if dtype == "VARCHAR[][]":
                        value = (
                            "[[COALESCE(TRY_CAST(item AS JSON), to_json(item)) "
                            f"FOR item IN pair] FOR pair IN {identifier}]")
                    replacements.append(
                        f"CAST(to_json({value}) AS VARCHAR) AS {identifier}")
                projection = "*"
                if replacements:
                    projection += f" REPLACE ({', '.join(replacements)})"
                source = (
                    f", {_sql_string(parquet.name)} AS _src"
                    if not files and not archived_logs
                    and not any(name == "_src" for name, *_ in parquet_columns)
                    else "")
                selects.append(
                    f"SELECT {projection}{source}, TRUE AS _jsonl, TRUE AS _archive "
                    f"FROM {read_expr}"
                )
            if not selects:
                raise SystemExit(f"no log files matched: {patterns}")
            union = " UNION ALL BY NAME ".join(selects)
            con.sql(f"CREATE VIEW _log_raw AS {union}")
        except duckdb.Error:
            if attempt == 2 or before == signature(sources()):
                raise
        else:
            break

    # DuckDB's read_json_auto types all-null columns as JSON. When the
    # union spans heterogeneous logs (some with values, some all-null),
    # querying rows whose value is a bare string (e.g. "parse-tracking")
    # raises `Malformed JSON at byte 0`. Cast every inferred JSON column
    # to VARCHAR so SELECTs are safe.
    raw_cols = con.sql("DESCRIBE _log_raw").fetchall()
    raw_names = {name for name, *_ in raw_cols}
    canonical = {
        "ts", "agent_name", "phase", "status", "trigger", "log_schema",
        "has_transcript",
    }
    accounting_types = {
        "duration_s": "DOUBLE", "pre_duration_s": "DOUBLE",
        "agent_duration_s": "DOUBLE", "post_duration_s": "DOUBLE",
        "attempt": "INTEGER", "model_called": "BOOLEAN",
        "transcript_state": "VARCHAR", "attempts": "VARCHAR",
        "no_content_logs": "BOOLEAN", "correlation_id": "VARCHAR",
        "subscription_key": "VARCHAR",
        "completion_reason": "VARCHAR", "processor_record": "VARCHAR",
        "operation": "VARCHAR", "waited_s": "DOUBLE",
        "holder_operation": "VARCHAR", "holder_run_id": "VARCHAR",
        "holder_agent": "VARCHAR", "holder_repository": "VARCHAR",
        "holder_pid": "INTEGER", "holder_acquired_at": "VARCHAR",
        "retry_count": "INTEGER", "retry_wait_s": "DOUBLE",
        "lock_kind": "VARCHAR", "lock_id": "VARCHAR", "acquisition_id": "VARCHAR",
        "lock_wait_s": "DOUBLE", "lock_hold_s": "DOUBLE",
        "lock_acquired_at": "TIMESTAMP WITH TIME ZONE",
        "gate_wait_s": "DOUBLE", "planned_at": "TIMESTAMP WITH TIME ZONE",
        "actual_start_at": "TIMESTAMP WITH TIME ZONE", "arrival_at": "TIMESTAMP WITH TIME ZONE",
        "launch_lag_s": "DOUBLE", "fire_status": "VARCHAR", "planned_source": "VARCHAR",
        "runtime_version": "VARCHAR", "runtime_generation": "VARCHAR",
        "schedules": "VARCHAR", "schedule_timezone": "VARCHAR",
        "watcher_pid": "BIGINT", "subscription_id": "VARCHAR",
        "stop_reason": "VARCHAR", "stderr_tail": "VARCHAR", "stderr_bytes": "BIGINT",
        "stderr_truncated": "BOOLEAN", "stderr_complete": "BOOLEAN",
        "capture_error": "VARCHAR", "target_agent": "VARCHAR",
    }
    projections: list[str] = []
    for name, dtype, *_ in raw_cols:
        if name in canonical or name in accounting_types:
            continue
        if name in NORMALIZED_COLUMN_TYPES:
            target_type = NORMALIZED_COLUMN_TYPES[name]
            projections.append(
                f'TRY_CAST("{name}" AS {target_type}) AS "{name}"'
            )
        elif dtype == "JSON":
            projections.append(f'CAST("{name}" AS VARCHAR) AS "{name}"')
        else:
            projections.append(f'"{name}"')

    def source(*names: str, fallback: str = "NULL") -> str:
        available = [f'CAST("{name}" AS VARCHAR)' for name in names
                     if name in raw_names]
        if not available:
            return fallback
        return available[0] if len(available) == 1 else (
            f"COALESCE({', '.join(available)})")

    timestamp = source("ts", "timestamp")
    for name, dtype in accounting_types.items():
        attribute = (
            f"json_extract_string(_agent_live_attributes.attribute_map, '$.{name}')"
            if "attributes" in raw_names else "NULL"
        )
        projections.append(
            f'COALESCE(TRY_CAST({source(name)} AS {dtype}), '
            f'TRY_CAST({attribute} AS {dtype})) AS "{name}"'
        )
    projections.extend((
        "TRY_CAST(regexp_replace("
        f"{timestamp}, ' UTCZ$', 'Z') AS TIMESTAMP WITH TIME ZONE) AS \"ts\"",
        f'{source("agent_name", "agent")} AS "agent_name"',
        "CASE WHEN " + source("event", fallback="''") + " = 'run' THEN 'done' "
        f'ELSE {source("phase", "event")} END AS "phase"',
        "CASE " + source("status", fallback="''") + " WHEN 'success' THEN 'ok' "
        "WHEN 'failed' THEN 'error' ELSE " + source("status") + " END AS \"status\"",
        f'{source("trigger", "origin")} AS "trigger"',
        "TRY_CAST(" + source("log_schema", "spec")
        + ' AS INTEGER) AS "log_schema"',
    ))

    # Optional derived column: render `changed_files` as a compact
    # basename list when the inferred type is actually a LIST. (Skipped
    # if the column is absent or scalar - the lambda would otherwise
    # fail to bind.)
    changed_files_type = next(
        (dtype for name, dtype, *_ in raw_cols if name == "changed_files"),
        None,
    )
    if changed_files_type and changed_files_type.endswith("[]"):
        projections.append(
            "CASE WHEN changed_files IS NOT NULL "
            "THEN array_to_string("
            "[regexp_replace(x, '^.*/', '') FOR x IN changed_files], "
            "', ') ELSE NULL END AS _files"
        )
    else:
        projections.append("NULL AS _files")
    projections.append(
        f"({source('transcript')} IS NOT NULL) AS has_transcript"
    )

    # Backfill the standard columns the CLI references (default --columns
    # and the --errors / --slow queries). When the unioned logs happen to
    # contain none of a given field (e.g. no file has `status` or
    # `message`), that column is simply absent from _log_raw and any query
    # naming it raises a Binder Error. Project a typed NULL for each
    # standard column not already present so queries always bind.
    present = set(raw_names)
    present.update(accounting_types)
    present.update(("_files", "has_transcript"))  # derived above
    STANDARD_COLUMNS = (
        "ts", "run_id", "agent_name", "phase", "status", "trigger", "level",
        "message", "error_category", "traceback", "duration_s", "transcript",
        "repository",
    )
    for col in STANDARD_COLUMNS:
        if col not in present:
            target_type = NORMALIZED_COLUMN_TYPES.get(col, "VARCHAR")
            projections.append(f'CAST(NULL AS {target_type}) AS "{col}"')

    attribute_join = (
        " LEFT JOIN LATERAL ("
        "SELECT json_group_object(pair_key, pair_value) AS attribute_map FROM ("
        "SELECT json_extract_string(item.value, '$[0]') AS pair_key, "
        "first(json_extract(item.value, '$[1]')) AS pair_value "
        "FROM unnest(COALESCE(TRY_CAST(_log_raw.attributes AS JSON[]), "
        "[json_extract(_log_raw.attributes, "
        "'/' || replace(replace(key, '~', '~0'), '/', '~1')) "
        "FOR key IN json_keys(TRY_CAST(_log_raw.attributes AS JSON))])) "
        "AS item(value) "
        "WHERE json_extract_string(item.value, '$[0]') IS NOT NULL "
        "GROUP BY pair_key)"
        ") AS _agent_live_attributes ON TRUE"
        if "attributes" in raw_names else ""
    )
    con.sql(
        f"CREATE VIEW log AS SELECT {', '.join(projections)} "
        f"FROM _log_raw{attribute_join}")
    # Use DuckDB's parser rather than SQL text matching: CTEs, quoted names,
    # joins and query_table all retain the public arbitrary-SQL contract.
    try:
        references = {name.casefold().split(".")[-1]
                      for name in con.get_table_names(sql)} if sql else set()
    except duckdb.Error:
        references = set()  # The actual query reports its original SQL error.
    if references & {"clock_fires", "clock_coverage"}:
        _clock_view(con, tuple(repositories), since=since, until=until,
                    project_expected="clock_fires" in references)


def _clock_view(con, repositories: tuple[str, ...], *, since=None, until=None,
                project_expected=True) -> None:
    con.sql(
        "CREATE TABLE _clock_expected (repository VARCHAR, agent_name VARCHAR, "
        "planned_at TIMESTAMP WITH TIME ZONE, runtime_version VARCHAR, runtime_generation VARCHAR)")
    snapshots = con.sql(
        "SELECT CAST(ts AS VARCHAR), repository, agent_name, schedules, runtime_version, runtime_generation, schedule_timezone "
        "FROM log WHERE phase = 'clock-schedule' AND ts IS NOT NULL "
        "AND repository IN (SELECT unnest(?))", params=[list(repositories)]
    ).fetchall() if repositories else []
    damaged = con.sql(
        "SELECT count(*) FROM log WHERE _jsonl AND "
        "(ts IS NULL OR agent_name IS NULL)"
    ).fetchall()[0][0]
    con.sql(
        "CREATE TABLE clock_coverage (repository VARCHAR, status VARCHAR, "
        "known_from TIMESTAMP WITH TIME ZONE, detail VARCHAR)"
    )
    for repository in repositories:
        starts = [row[0] for row in snapshots if row[1] == repository]
        unknown = any(row[1] == repository and (
            row[3] is None or row[6] != clock.timezone_signature()) for row in snapshots)
        con.execute("INSERT INTO clock_coverage VALUES (?, ?, ?, ?)", [
            repository, "unavailable" if damaged else "partial" if unknown
            else "retained" if starts else "unobserved",
            min(starts) if starts else None,
            "damaged structured records; missed-fire inference disabled" if damaged else
            "unknown convergence or changed host timezone; affected intervals are not audited" if unknown else
            "expected slots use retained schedule intent and this host's local timezone",
        ])
    lower = datetime.fromisoformat(query.resolve_since(since)) if since else None
    upper = datetime.fromisoformat(query.resolve_since(until)) if until else None
    if project_expected:
        batch = []
        for item in clock.expected(snapshots if not damaged else (), since=lower, before=upper):
            batch.append(item)
            if len(batch) == 1000:
                _insert_expected(con, batch)
                batch.clear()
        if batch:
            _insert_expected(con, batch)
    # Arrival records prevent a still-waiting fire from being called missed;
    # the terminal outcome replaces its arrival, rather than counting twice.
    con.sql("""
        CREATE VIEW clock_fires AS
        WITH observed AS (
            SELECT repository, agent_name, planned_at, ts AS observed_at,
                   actual_start_at, launch_lag_s,
                   gate_wait_s, COALESCE(fire_status, CASE WHEN phase = 'clock-arrival'
                       THEN 'received' ELSE 'unmeasured' END) AS fire_status,
                   run_id, message, runtime_version, runtime_generation
            FROM log
            WHERE trigger = 'clock'
              AND phase IN ('clock-arrival', 'done', 'firing')
            QUALIFY row_number() OVER (
                PARTITION BY repository, run_id
                ORDER BY CASE WHEN phase = 'clock-arrival' THEN 1 ELSE 0 END, ts DESC) = 1
        )
        SELECT * FROM observed
        UNION ALL
        SELECT e.repository, e.agent_name, e.planned_at,
               NULL, NULL, NULL, NULL, 'missed', NULL,
               'no recorded firing after 120s grace',
               e.runtime_version, e.runtime_generation
        FROM _clock_expected e
        WHERE NOT EXISTS (
            SELECT 1 FROM observed o WHERE o.repository = e.repository
              AND o.agent_name = e.agent_name AND o.planned_at = e.planned_at)
    """)


def _insert_expected(con, batch) -> None:
    # One JSON parameter avoids per-cell Python type inference on large nested
    # lists; decoding stays vectorized inside DuckDB and needs no extra package.
    con.execute(
        "INSERT INTO _clock_expected SELECT "
        "json_extract_string(value, '$[0]'), json_extract_string(value, '$[1]'), "
        "TRY_CAST(json_extract_string(value, '$[2]') AS TIMESTAMP WITH TIME ZONE), "
        "json_extract_string(value, '$[3]'), json_extract_string(value, '$[4]') "
        "FROM unnest(TRY_CAST(? AS JSON[])) AS item(value)",
        [json.dumps([[repository, identifier, planned.isoformat(), version, generation]
                     for repository, identifier, planned, version, generation in batch])],
    )


def _schema_violations(patterns: list[str]) -> tuple[int, list[str]]:
    count = 0
    samples: list[str] = []
    for filename in _expand(patterns):
        if not _is_jsonl(filename):
            continue
        path = Path(filename)
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line_number, line in enumerate(handle, start=1):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        record = json.loads(stripped)
                    except ValueError:
                        issue = "invalid JSON"
                    else:
                        issue = query.normalization_issue(record)
                    if issue:
                        count += 1
                        if len(samples) < MAX_SCHEMA_SAMPLES:
                            samples.append(
                                f"{path}: line {line_number}: {issue}"
                            )
        except OSError:
            continue
    return count, samples


def check_schema(con: duckdb.DuckDBPyConnection,
                 patterns: list[str] | None = None) -> list[str]:
    """Return contract violations for normalized columns in the log view."""
    actual = {
        name: dtype
        for name, dtype, *_ in con.sql("DESCRIBE log").fetchall()
    }
    violations = []
    for required in REQUIRED_SCHEMA_FIELDS:
        if required not in actual:
            violations.append(f"missing required column: {required}")
    for name, expected_type in NORMALIZED_COLUMN_TYPES.items():
        actual_type = actual.get(name)
        if actual_type is not None and actual_type != expected_type:
            violations.append(
                f"{name}: expected {expected_type}, got {actual_type}"
            )
    if not violations:
        # Row-level contract applies to JSONL sources only; plaintext
        # logs (heartbeat, spawn stderr, transcripts) load as all-NULL
        # rows by design and are exempt.
        live_invalid_count, samples = (
            _schema_violations(patterns) if patterns else (0, [])
        )
        archive_invalid_count = con.sql(
            "SELECT count(*) FROM log "
            "WHERE _archive AND _jsonl AND (ts IS NULL OR agent_name IS NULL "
            "OR log_schema IS NULL OR log_schema NOT IN (1, 5))"
        ).fetchall()[0][0]
        invalid_count = live_invalid_count + archive_invalid_count
        if invalid_count:
            detail = (
                f"{invalid_count} JSONL row(s) violate the supported log schema"
            )
            if samples:
                detail += "; samples: " + "; ".join(samples)
            violations.append(detail)
    return violations


MAX_CELL_WIDTH = 80


def show(rel: duckdb.DuckDBPyRelation) -> None:
    """Print a result set as a table, in a form its reader can read.

    DuckDB draws its table in box-drawing characters. Written to a
    console those are decoded as the UTF-8 they are; captured into a
    pipe by a shell whose console codepage is the Windows default, they
    are decoded as OEM bytes and every line becomes noise. Nothing
    reports it, so the sanctioned way to read runtime state degrades
    silently in the one case - a pipe - where the reader is a program
    (#186). Off a terminal the same rows are printed with ASCII rules,
    which no codepage rewrites.
    """
    if sys.stdout.isatty():
        rel.show(max_col_width=MAX_CELL_WIDTH, max_width=500)
        return
    columns = list(rel.columns)
    rows = [[_cell(value) for value in row] for row in rel.fetchall()]
    widths = [
        max(len(column), *(len(row[index]) for row in rows)) if rows
        else len(column)
        for index, column in enumerate(columns)
    ]
    print(" | ".join(name.ljust(width)
                     for name, width in zip(columns, widths, strict=True)))
    print("-+-".join("-" * width for width in widths))
    for row in rows:
        print(" | ".join(cell.ljust(width)
                         for cell, width in zip(row, widths, strict=True)))
    print(f"({len(rows)} row{'' if len(rows) == 1 else 's'})")


def _cell(value: object) -> str:
    """One value as a single line, cut to the column cap."""
    text = "" if value is None else str(value).replace("\n", " ")
    return text if len(text) <= MAX_CELL_WIDTH else text[:MAX_CELL_WIDTH - 3] + "..."


def _agent_filter(value: str) -> str:
    """Rows for an agent, including admin events that name it (#591)."""
    return (f"(agent_name LIKE '%{value}%' "
            f"OR target_agent LIKE '%{value}%')")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("name", nargs="?",
                    help="agent name; resolves to <name>.log in this repo's "
                         "log directory if that file exists, otherwise used "
                         "as --agent substring filter")
    ap.add_argument("--log", default=None,
                    help="log file or glob (default: every log this "
                         "repository has written)")
    ap.add_argument("--all", action="store_true",
                    help="union this repo's logs with the host-level logs")
    ap.add_argument("--agent", help="filter by agent name (substring match)")
    ap.add_argument("--since", help="ts >= this (ISO-8601 or relative; UTC)")
    ap.add_argument("--until", help="ts < this (ISO-8601 or relative; UTC)")
    ap.add_argument("--phase", help="filter by phase (start|done|watcher|activate|...)")
    ap.add_argument("--status", help="filter by status (ok|error|skipped|...)")
    ap.add_argument("--trigger", help="filter by trigger (cron|file-change|...)")
    ap.add_argument("--slow", type=float, metavar="SEC",
                    help="only runs with duration_s > SEC")
    ap.add_argument("--errors", action="store_true",
                    help="only level=error OR status=error")
    ap.add_argument("-n", "--limit", "--tail", type=int, default=200,
                    dest="limit",
                    help="max rows (default 200; 0=unlimited). "
                         "Aliases: -n, --tail")
    ap.add_argument("--columns", default="ts,_src,run_id,agent_name,phase,status,trigger,duration_s,has_transcript,message",
                    help="comma-separated columns to show")
    ap.add_argument("--order-by", dest="order_by", default="ts",
                    help="column to order by (default: ts)")
    direction = ap.add_mutually_exclusive_group()
    direction.add_argument("--desc", dest="direction", action="store_const",
                           const="DESC", help="newest first (default)")
    direction.add_argument("--asc", dest="direction", action="store_const",
                           const="ASC", help="oldest first")
    ap.set_defaults(direction="DESC")
    ap.add_argument("--sql", help="run custom SQL against the `log` view. "
                    "Mutually exclusive with filter flags (--agent, --since, "
                    "--until, --phase, --status, --trigger, --slow, --errors); "
                    "put those conditions in your WHERE clause.")
    ap.add_argument("--format", choices=["table", "jsonl", "csv"], default="table",
                    help="table (default; ASCII rules when not a terminal), "
                         "or csv/jsonl, which are the forms to parse")
    ap.add_argument("--check-schema", action="store_true",
                    help="validate normalized columns and sample row errors")
    args = ap.parse_args()

    try:
        since = _resolve_ts(args.since)
        until = _resolve_ts(args.until)
    except ValueError as exc:
        preflight.emit_failure("logs", str(exc), code="usage_error")
        return 2

    # Resolve positional `name`: if <name>.log exists in this repo's log
    # directory, point --log at it; otherwise fall through to an --agent
    # substring filter. With --all there is no single file to prefer, so
    # the name always narrows the union as an agent filter (#89).
    try:
        if args.name and args.log is None:
            if args.all:
                if not args.agent:
                    args.agent = args.name
            else:
                candidates = (
                    logs_dir() / f"{args.name}.jsonl",
                    logs_dir() / f"{args.name}.log",
                )
                candidate = next(
                    (path for path in candidates if path.is_file()), None)
                if candidate is not None:
                    args.log = str(candidate)
                elif not args.agent:
                    args.agent = args.name
        # A question with no file named is a question about the
        # repository, not about one file. There is no single log to fall
        # back to: agents write one file each, so defaulting to a name
        # answered "nothing matched" while the records sat next to it.
        span_everything = args.all or args.log is None
        patterns = all_log_globs() if span_everything else [args.log]
        archives = archive_dirs()
    except ValueError as exc:
        preflight.emit_failure("logs", str(exc), code="no_project_root")
        return 2

    con = duckdb.connect(":memory:")
    build_view(con, patterns, archives=archives,
               repositories=[str(resolve_root(allow_sole_registered=True))], sql=args.sql)

    if args.check_schema:
        violations = check_schema(con, patterns)
        if violations:
            preflight.emit_failure(
                "logs", "; ".join(violations), code="schema_error")
            return 2
        print("schema OK")
        return 0

    if args.sql:
        # Hard-fail when filter flags are mixed with --sql. Silently
        # ignoring them produces deterministically wrong counts. Show
        # the equivalent WHERE fragment the user can paste into their
        # SQL.
        filter_map = [
            ("--agent", args.agent, _agent_filter),
            ("--since", since, lambda v: f"ts >= '{v}'"),
            ("--until", until, lambda v: f"ts < '{v}'"),
            ("--phase", args.phase, lambda v: f"phase = '{v}'"),
            ("--status", args.status, lambda v: f"status = '{v}'"),
            ("--trigger", args.trigger, lambda v: f"trigger = '{v}'"),
            ("--slow", args.slow, lambda v: f"duration_s > {v}"),
            ("--errors", args.errors,
             lambda v: "(level='error' OR status='error')"),
        ]
        conflicting = [(flag, render(val)) for flag, val, render in filter_map if val]
        if conflicting:
            flags = ", ".join(flag for flag, _ in conflicting)
            where_frag = " AND ".join(frag for _, frag in conflicting)
            preflight.emit_failure(
                "logs",
                f"--sql is exclusive with filter flags ({flags}); move them "
                f"into the SQL WHERE clause, for example: WHERE {where_frag}",
                code="usage_error")
            return 2
        q = args.sql
    else:
        where = []
        if args.agent:   where.append(_agent_filter(args.agent))
        if since:        where.append(f"ts >= '{since}'")
        if until:        where.append(f"ts < '{until}'")
        if args.phase:   where.append(f"phase = '{args.phase}'")
        if args.status:  where.append(f"status = '{args.status}'")
        if args.trigger: where.append(f"trigger = '{args.trigger}'")
        if args.slow:    where.append(f"duration_s > {args.slow}")
        if args.errors:  where.append("(level='error' OR status='error')")
        wsql = "WHERE " + " AND ".join(where) if where else ""
        # When showing errors, inject error_category after status if not already present
        col_list = args.columns.split(",")
        if args.errors and "error_category" not in col_list:
            idx = col_list.index("status") + 1 if "status" in col_list else len(col_list)
            col_list.insert(idx, "error_category")
        cols = ", ".join(col_list)
        lim = f"LIMIT {args.limit}" if args.limit else ""
        q = (f"SELECT {cols} FROM log {wsql} "
             f"ORDER BY {args.order_by} {args.direction} {lim}")

    try:
        rel = con.sql(q)
        if args.format == "jsonl":
            import json
            cols = rel.columns
            for row in rel.fetchall():
                record = dict(zip(cols, row, strict=True))
                if isinstance(record.get("usage"), str):
                    try:
                        record["usage"] = json.loads(record["usage"])
                    except json.JSONDecodeError:
                        pass
                print(json.dumps(record, default=str))
        elif args.format == "csv":
            print(",".join(rel.columns))
            for row in rel.fetchall():
                print(",".join("" if v is None else str(v).replace(",", ";") for v in row))
        else:
            # Widen display so columns aren't hidden or truncated.
            # max_width=500 lets the table exceed terminal width (wraps
            # naturally) when there is a terminal to wrap in.
            show(rel)
    except duckdb.Error as exc:
        preflight.emit_failure(
            "logs", f"{exc}; sql: {q}", code="query_error")
        return 2

    # When --errors is active and format is table, show tracebacks separately
    if args.errors and args.format == "table" and not args.sql:
        try:
            tb_rel = con.sql(
                f"SELECT ts, agent_name, traceback "
                f"FROM log {wsql} AND traceback IS NOT NULL "
                f"ORDER BY {args.order_by} {args.direction} {lim}"
            )
            rows = tb_rel.fetchall()
            if rows:
                print("\n-- Tracebacks --")
                for ts, agent_name, tb in rows:
                    # Show last 20 lines of traceback
                    lines = tb.strip().splitlines()
                    tail = "\n".join(lines[-20:])
                    print(f"\n[{ts}] {agent_name}:")
                    print(tail)
        except duckdb.Error:
            pass  # traceback column may not exist in older logs

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
