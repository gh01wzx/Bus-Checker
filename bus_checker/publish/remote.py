"""Publish the dashboard marts to a remote PostgreSQL database (e.g. Supabase free tier).

The publication runs in a single remote transaction, so the online dashboard always sees
one complete publication. Date-partitioned marts are synchronised incrementally: the last
``BUS_PUBLISH_LOOKBACK_DAYS`` are always replaced, older dates only when their content
differs. When the published marts exceed ``BUS_PUBLISH_MAX_MB`` the oldest service dates
are deleted first, so the free tier's storage limit is never reached. Small tables are
replaced in full, and skipped when unchanged.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any

from bus_checker.config import ConfigError, Settings
from bus_checker.ids import canonical_json, new_uuid
from bus_checker.publish.contract import (
    MARTS,
    MARTS_SCHEMA,
    PUBLICATION_INFO,
    PUBLICATION_INFO_DDL,
    PUBLICATION_LOG,
    MartTable,
    ddl_type,
    pg_type,
)
from bus_checker.publish.records import record_publication
from bus_checker.warehouse import (
    PostgresWarehouse,
    Warehouse,
    open_dashboard_source,
    open_url,
    quote_identifier,
)

logger = logging.getLogger(__name__)
PUBLICATION_LOG_KEEP = 500
PUBLICATION_STATE = "publication_state"


def _columns(warehouse: Warehouse, table: str) -> list[tuple[str, str]]:
    rows = warehouse.fetchall(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = :schema AND table_name = :table ORDER BY ordinal_position",
        {"schema": MARTS_SCHEMA, "table": table},
    )
    return [(name, pg_type(kind)) for name, kind in rows]


def _ref(table: str) -> str:
    return f"{quote_identifier(MARTS_SCHEMA)}.{quote_identifier(table)}"


def _create(target: Warehouse, table: MartTable, columns: list[tuple[str, str]]) -> None:
    definition = ", ".join(f"{quote_identifier(name)} {ddl_type(target.kind, kind)}" for name, kind in columns)
    target.execute(f"DROP TABLE IF EXISTS {_ref(table.name)}")
    target.execute(f"CREATE TABLE {_ref(table.name)} ({definition})")
    if table.date_column and target.kind == "postgres":
        target.execute(
            f"CREATE INDEX {quote_identifier('ix_' + table.name + '_' + table.date_column)} "
            f"ON {_ref(table.name)} ({quote_identifier(table.date_column)})"
        )


def _window_days(settings: Settings, table: MartTable) -> int:
    return {
        "daily": settings.publish_daily_days,
        "hourly": settings.publish_hourly_days,
        "detail": settings.publish_detail_days,
    }[table.window or "daily"]


def _copy(
    source: Warehouse,
    target: Warehouse,
    table: MartTable,
    names: list[str],
    where: str = "",
    params: dict[str, Any] | None = None,
) -> int:
    column_list = ", ".join(quote_identifier(n) for n in names)
    total = 0
    for rows in source.iterate(f"SELECT {column_list} FROM {_ref(table.name)} {where}", params):
        total += target.copy_rows(_ref(table.name), names, rows)
    return total


def _load_state(target: Warehouse) -> dict[str, str]:
    ddl = "table_name text PRIMARY KEY, fingerprint text NOT NULL"
    if target.kind == "duckdb":
        ddl = "table_name VARCHAR PRIMARY KEY, fingerprint VARCHAR NOT NULL"
    target.execute(f"CREATE TABLE IF NOT EXISTS {_ref(PUBLICATION_STATE)} ({ddl})")
    return dict(target.fetchall(f"SELECT table_name, fingerprint FROM {_ref(PUBLICATION_STATE)}"))


def _save_state(target: Warehouse, state: dict[str, str]) -> None:
    target.execute(f"DELETE FROM {_ref(PUBLICATION_STATE)}")
    if state:
        target.copy_rows(_ref(PUBLICATION_STATE), ["table_name", "fingerprint"], sorted(state.items()))


def _sync_small(
    source: Warehouse,
    target: Warehouse,
    table: MartTable,
    names: list[str],
    fresh: bool,
    state: dict[str, str],
) -> dict[str, Any]:
    """Replace a small table, skipping the write when its content is unchanged."""
    column_list = ", ".join(quote_identifier(n) for n in names)
    order = ", ".join(str(i + 1) for i in range(len(names)))
    digest = hashlib.sha256()
    rows: list[tuple] = []
    for chunk in source.iterate(f"SELECT {column_list} FROM {_ref(table.name)} ORDER BY {order}"):
        rows.extend(chunk)
        for row in chunk:
            digest.update(repr(tuple(str(v) for v in row)).encode("utf-8"))
    fingerprint = f"{len(rows)}:{digest.hexdigest()}"
    if not fresh and state.get(table.name) == fingerprint:
        return {"rows": 0, "unchanged": True}
    target.execute(f"DELETE FROM {_ref(table.name)}")
    copied = target.copy_rows(_ref(table.name), names, rows) if rows else 0
    state[table.name] = fingerprint
    return {"rows": copied, "replaced": True}


def _as_date(value: Any) -> date:
    return value.date() if isinstance(value, datetime) else value


def _partition_fingerprints(
    source: Warehouse, table: MartTable, column: str, names: list[str], start: date
) -> dict[date, str]:
    fields = ", ".join(quote_identifier(name) for name in names)
    order = ", ".join(str(index + 2) for index, name in enumerate(names) if name != table.date_column)
    ordered = f"1, {order}" if order else "1"
    digests = {}
    for chunk in source.iterate(
        f"SELECT {column}, {fields} FROM {_ref(table.name)} WHERE {column} >= :start ORDER BY {ordered}",
        {"start": start},
    ):
        for day, *values in chunk:
            key = _as_date(day)
            if key not in digests:
                digests[key] = hashlib.sha256()
            digests[key].update((canonical_json(values) + "\n").encode("utf-8"))
    return {day: digest.hexdigest() for day, digest in digests.items()}


def _sync_partitioned(
    settings: Settings,
    source: Warehouse,
    target: Warehouse,
    table: MartTable,
    names: list[str],
    fresh: bool,
    floor: date | None,
    state: dict[str, str],
) -> dict[str, Any]:
    """Synchronise one date-partitioned mart. Dates before ``floor`` (trimmed by the size
    cap) or outside the optional day window are never published again."""
    assert table.date_column
    column = quote_identifier(table.date_column)
    prefix = f"partition:{table.name}:"
    previous = {key: state.pop(key) for key in list(state) if key.startswith(prefix)}
    latest = source.scalar(f"SELECT max({column}) FROM {_ref(table.name)}")
    if latest is None:
        removed = target.execute(f"DELETE FROM {_ref(table.name)}")
        return {"rows": 0, "dates": 0, "removed": removed}
    latest = _as_date(latest)
    bounds = [floor] if floor else []
    if _window_days(settings, table) > 0:
        bounds.append(latest - timedelta(days=_window_days(settings, table) - 1))
    start: date = max(bounds) if bounds else date.min
    lookback: date = latest - timedelta(days=settings.publish_lookback_days - 1)

    checking = time.monotonic()
    local = _partition_fingerprints(source, table, column, names, start)
    fingerprint_sec = time.monotonic() - checking
    remote = {} if fresh else dict(target.fetchall(f"SELECT {column}, count(*) FROM {_ref(table.name)} GROUP BY 1"))
    remote = {_as_date(k): v for k, v in remote.items()}

    removed = target.execute(f"DELETE FROM {_ref(table.name)} WHERE {column} < :start", {"start": start})
    stale = [d for d in remote if d >= start and d not in local]
    changed = sorted(
        day
        for day, digest in local.items()
        if day >= lookback or day not in remote or previous.get(prefix + day.isoformat()) != digest
    )
    copying = time.monotonic()
    rows = 0
    for day in sorted(set(stale) | set(changed)):
        removed += target.execute(f"DELETE FROM {_ref(table.name)} WHERE {column} = :day", {"day": day})
    for day in changed:
        rows += _copy(source, target, table, names, f"WHERE {column} = :day", {"day": day})
    state.update((prefix + day.isoformat(), digest) for day, digest in local.items())
    return {
        "rows": rows,
        "dates": len(changed),
        "removed": removed,
        "window_start": start.isoformat(),
        "fingerprint_sec": round(fingerprint_sec, 3),
        "copy_sec": round(time.monotonic() - copying, 3),
    }


# Per-row overhead on top of pg_column_size(row): heap tuple header and line pointer (~28 B)
# plus one service_date index entry (~20 B).
ROW_OVERHEAD_BYTES = 48
FLOOR_KEY = "__floor__"


def _enforce_size_cap(settings: Settings, target: Warehouse, state: dict[str, str]) -> dict[str, Any]:
    """Keep the published marts under BUS_PUBLISH_MAX_MB by deleting the oldest service dates.

    Size is estimated from live rows (pg_column_size plus per-row overhead), because deleted
    rows keep occupying disk until VACUUM makes their space reusable. The newest date is never
    deleted. The cut-off is stored as a floor so trimmed dates are not re-published.
    """
    cap = settings.publish_max_mb * 1024 * 1024
    if cap <= 0 or target.kind != "postgres":
        return {"enabled": False}
    fixed = 0
    per_date: dict[date, int] = {}
    for table in MARTS:
        ref = _ref(table.name)
        size = f"sum(pg_column_size(t.*)) + count(*) * {ROW_OVERHEAD_BYTES}"
        if table.date_column is None:
            fixed += int(target.scalar(f"SELECT coalesce({size}, 0) FROM {ref} AS t") or 0)
            continue
        column = quote_identifier(table.date_column)
        for day, used in target.fetchall(f"SELECT {column}, {size} FROM {ref} AS t GROUP BY 1"):
            per_date[_as_date(day)] = per_date.get(_as_date(day), 0) + int(used or 0)
    for extra in (PUBLICATION_LOG, PUBLICATION_STATE):
        if not target.table_exists(MARTS_SCHEMA, extra):
            continue
        fixed += int(target.scalar(f"SELECT coalesce(sum(pg_column_size(t.*)), 0) FROM {_ref(extra)} AS t") or 0)

    total = fixed + sum(per_date.values())
    report: dict[str, Any] = {
        "enabled": True,
        "cap_mb": settings.publish_max_mb,
        "estimated_mb": round(total / 2**20, 1),
    }
    if total <= cap:
        return report
    floor: date | None = None
    for day in sorted(per_date)[:-1]:  # never drop the newest date
        if total <= cap:
            break
        total -= per_date[day]
        floor = day + timedelta(days=1)
    if floor is None:
        logger.warning("Published marts exceed the size cap but only one date remains")
        return report
    removed = 0
    for table in MARTS:
        if table.date_column:
            removed += target.execute(
                f"DELETE FROM {_ref(table.name)} WHERE {quote_identifier(table.date_column)} < :floor",
                {"floor": floor},
            )
    previous = state.get(FLOOR_KEY)
    state[FLOOR_KEY] = max(floor, date.fromisoformat(previous)).isoformat() if previous else floor.isoformat()
    for key in list(state):
        if key.startswith("partition:") and key.rsplit(":", 1)[1] < state[FLOOR_KEY]:
            del state[key]
    logger.info("Size cap: removed %s rows before %s; ~%.1f MB remain", removed, floor, total / 2**20)
    report.update(floor=state[FLOOR_KEY], rows_removed=removed, estimated_mb_after=round(total / 2**20, 1))
    return report


def _vacuum(url: str) -> None:
    """Make space freed by deletes reusable (VACUUM cannot run inside a transaction)."""
    from bus_checker.config import normalise_postgres_url
    from bus_checker.warehouse import PostgresWarehouse

    warehouse = PostgresWarehouse(normalise_postgres_url(url), autocommit=True)
    try:
        for table in MARTS:
            if table.date_column:
                warehouse.execute(f"VACUUM (ANALYZE) {_ref(table.name)}")
    finally:
        warehouse.close()


def sync_remote(settings: Settings, *, full: bool = False) -> dict[str, Any]:
    if not settings.publish_url:
        raise ConfigError("BUS_PUBLISH_URL is not set")
    publication_id = new_uuid()
    started = datetime.now(UTC)
    report: dict[str, Any] = {}
    # DuckDB: read the published snapshot (never contends with the writer).
    # PostgreSQL: a read-only transaction, so large tables stream via a server-side cursor.
    source = (
        open_dashboard_source(settings)
        if settings.backend == "duckdb"
        else PostgresWarehouse(settings.postgres_dsn, read_only=True, isolation_level="REPEATABLE READ")
    )
    try:
        target = open_url(settings.publish_url)
    except Exception as error:
        source.close()
        record_publication(settings, publication_id, "remote", started, "failed", report, error)
        raise
    try:
        # CREATE SCHEMA IF NOT EXISTS needs CREATE on the database even when the schema exists;
        # the publisher role (deploy/supabase/setup.sql) owns marts but cannot create schemas.
        if not target.scalar(
            "SELECT count(*) FROM information_schema.schemata WHERE schema_name = :schema",
            {"schema": MARTS_SCHEMA},
        ):
            target.execute(f"CREATE SCHEMA {quote_identifier(MARTS_SCHEMA)}")
        state = _load_state(target)
        floor = date.fromisoformat(state[FLOOR_KEY]) if state.get(FLOOR_KEY) else None
        for table in MARTS:
            columns = _columns(source, table.name)
            if not columns:
                raise RuntimeError(f"Source mart {table.name} does not exist; build and publish first")
            names = [name for name, _ in columns]
            fresh = full or _columns(target, table.name) != columns
            if fresh:
                _create(target, table, columns)
            if table.date_column is None:
                report[table.name] = _sync_small(source, target, table, names, fresh, state)
            else:
                report[table.name] = _sync_partitioned(settings, source, target, table, names, fresh, floor, state)
            report[table.name]["recreated"] = fresh

        size_cap = _enforce_size_cap(settings, target, state)
        _save_state(target, state)
        data_through, latest_ingested = (
            source.fetchall(f"SELECT max(service_date), max(ingested_at) FROM {_ref('network_daily')} WHERE events > 0")
            or [(None, None)]
        )[0]
        published_at = datetime.now(UTC)
        target.execute(f"DROP TABLE IF EXISTS {_ref(PUBLICATION_INFO)}")
        target.execute(f"CREATE TABLE {_ref(PUBLICATION_INFO)} ({PUBLICATION_INFO_DDL[target.kind]})")
        target.execute(
            f"INSERT INTO {_ref(PUBLICATION_INFO)} VALUES (:id, 'remote', :backend, :published, :through, :ingested)",
            {
                "id": publication_id,
                "backend": settings.backend,
                "published": published_at,
                "through": data_through,
                "ingested": latest_ingested,
            },
        )
        log_ddl = "publication_id text, published_at timestamptz, details text"
        if target.kind == "duckdb":
            log_ddl = "publication_id VARCHAR, published_at TIMESTAMPTZ, details VARCHAR"
        target.execute(f"CREATE TABLE IF NOT EXISTS {_ref(PUBLICATION_LOG)} ({log_ddl})")
        target.execute(
            f"INSERT INTO {_ref(PUBLICATION_LOG)} VALUES (:id, :published, :details)",
            {"id": publication_id, "published": published_at, "details": json.dumps(report, default=str)},
        )
        target.execute(
            f"DELETE FROM {_ref(PUBLICATION_LOG)} WHERE published_at < ("
            f"SELECT min(published_at) FROM (SELECT published_at FROM {_ref(PUBLICATION_LOG)} "
            f"ORDER BY published_at DESC LIMIT {PUBLICATION_LOG_KEEP}) AS recent)"
        )
        target.commit()
    except Exception as error:
        target.rollback()
        record_publication(settings, publication_id, "remote", started, "failed", report, error)
        raise
    finally:
        target.close()
        source.close()
    total = sum(item.get("rows", 0) for item in report.values())
    freed = size_cap.get("rows_removed", 0) + sum(item.get("removed", 0) for item in report.values())
    if freed and settings.publish_url.startswith(("postgres://", "postgresql")):
        try:
            _vacuum(settings.publish_url)
        except Exception:  # the publication itself already committed
            logger.exception("VACUUM after publication failed")
    record_publication(settings, publication_id, "remote", started, "success", {**report, "size_cap": size_cap})
    logger.info("Remote publication %s committed: %s rows copied", publication_id, total)
    return {"publication_id": publication_id, "rows_copied": total, "size_cap": size_cap, "tables": report}
