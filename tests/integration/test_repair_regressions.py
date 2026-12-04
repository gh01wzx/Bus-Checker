from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from conftest import FIXTURES

from bus_checker.gtfs import refresh_gtfs
from bus_checker.maintenance import maintain
from bus_checker.publish.remote import sync_remote
from bus_checker.publish.snapshot import publish_snapshot
from bus_checker.realtime import collector
from bus_checker.realtime.parsing import parse_trip_updates
from bus_checker.transform import build
from bus_checker.warehouse import PostgresWarehouse, open_url, session

pytestmark = pytest.mark.integration


def test_failed_audit_does_not_report_insertions(duckdb_env, feed_bytes, now, monkeypatch):
    original = collector.write_run

    def fail_first(warehouse, record):
        if record["status"] != "failed":
            raise ValueError("audit write failed")
        return original(warehouse, record)

    monkeypatch.setattr(collector, "write_run", fail_first)
    result = collector.ingest_payload(duckdb_env, "trip_updates", feed_bytes("trip_updates", now), now, source="api")
    assert result.failed
    assert result.rows_inserted == 0
    with session(duckdb_env, read_only=True) as wh:
        assert wh.scalar("SELECT count(*) FROM raw.trip_updates") == 0
        assert wh.scalar("SELECT status FROM ops.fetch_runs") == "failed"


def test_stop_status_revision_works_with_legacy_ids(duckdb_env, feed_bytes, now):
    payload = json.loads(feed_bytes("trip_updates", now))
    payload["response"]["entity"] = [payload["response"]["entity"][0]]
    original = json.dumps(payload).encode()
    assert collector.ingest_payload(duckdb_env, "trip_updates", original, now, source="api").rows_inserted == 1
    legacy = parse_trip_updates(payload, now).rows[0]["legacy_update_id"]
    with session(duckdb_env) as wh:
        wh.execute("UPDATE raw.trip_updates SET update_id = :id", {"id": legacy})
    payload["response"]["entity"][0]["trip_update"]["stop_time_update"]["schedule_relationship"] = 1
    revision = json.dumps(payload).encode()
    for content, added in ((revision, 1), (original, 0), (revision, 0)):
        result = collector.ingest_payload(duckdb_env, "trip_updates", content, now, source="replay")
        assert not result.failed
        assert result.rows_inserted == added
    with session(duckdb_env, read_only=True) as wh:
        assert wh.fetchall("SELECT stop_schedule_relationship FROM raw.trip_updates ORDER BY 1") == [
            ("SCHEDULED",),
            ("SKIPPED",),
        ]


def test_incremental_retractions_and_retained_history(duckdb_env, feed_bytes, now, tmp_path):
    def ingest(feed, payload, moment, source="api"):
        result = collector.ingest_payload(duckdb_env, feed, json.dumps(payload).encode(), moment, source=source)
        assert not result.failed, result.error

    def scalar(sql):
        with session(duckdb_env, read_only=True) as wh:
            return wh.scalar(sql)

    refresh_gtfs(duckdb_env, source=str(FIXTURES / "gtfs"))
    trips = json.loads(feed_bytes("trip_updates", now))
    alerts = json.loads(feed_bytes("service_alerts", now))
    vehicles = json.loads(feed_bytes("vehicle_positions", now))
    vehicles["response"]["entity"][1]["vehicle"]["timestamp"] -= 86_400
    ingest("trip_updates", trips, now)
    ingest("service_alerts", alerts, now)
    ingest("vehicle_positions", vehicles, now)
    build(duckdb_env, full_tests=True)
    original_schedule = scalar("SELECT sum(trips_scheduled) FROM core.fct_scheduled_service")
    assert original_schedule > 0
    assert scalar("SELECT count(*) FROM marts.cancelled_trips") == 1
    assert scalar("SELECT count(*) FROM marts.live_vehicles WHERE vehicle_id = 'V2'") == 0

    with session(duckdb_env) as wh:
        wh.execute("DELETE FROM raw.gtfs_trips WHERE trip_id = 'T5'")
    later = now + timedelta(minutes=11)
    restored = trips["response"]["entity"][4]
    restored["trip_update"]["trip"]["schedule_relationship"] = 0
    restored["trip_update"]["timestamp"] = later.timestamp()
    trips["response"]["header"]["timestamp"] = later.timestamp()
    trips["response"]["entity"] = [restored]
    ingest("trip_updates", trips, later)
    ingest("service_alerts", {"header": {"timestamp": later.timestamp()}, "entity": []}, later)
    ingest("service_alerts", alerts, now, source="replay")
    build(duckdb_env, full_tests=True)
    assert scalar("SELECT count(*) FROM marts.cancelled_trips") == 0
    assert scalar("SELECT sum(trips_cancelled) FROM marts.network_daily") == 0
    assert scalar("SELECT count(*) FROM marts.service_alerts WHERE is_published OR is_active") == 0
    assert scalar("SELECT sum(trips_scheduled) FROM core.fct_scheduled_service") == original_schedule
    build(duckdb_env, full_refresh=True, full_tests=True)
    assert scalar("SELECT sum(trips_scheduled) FROM core.fct_scheduled_service") == original_schedule

    remote = str(tmp_path / "remote.duckdb")
    publish_settings = replace(duckdb_env, publish_url=remote)
    with session(duckdb_env) as wh:
        wh.execute(
            "INSERT INTO marts.route_daily SELECT date '2000-01-01' AS service_date, * EXCLUDE(service_date) "
            "FROM marts.route_daily WHERE events > 0 LIMIT 1"
        )
    publish_snapshot(duckdb_env)
    sync_remote(publish_settings)
    with session(duckdb_env) as wh:
        wh.execute("UPDATE marts.route_daily SET delay_max_sec = 40 WHERE service_date = date '2000-01-01'")
    publish_snapshot(duckdb_env)
    sync_remote(publish_settings)
    target = open_url(remote, read_only=True)
    try:
        assert target.scalar("SELECT delay_max_sec FROM marts.route_daily WHERE service_date = date '2000-01-01'") == 40
    finally:
        target.close()
    with session(duckdb_env) as wh:
        wh.execute("DELETE FROM marts.route_daily WHERE service_date = date '2000-01-01'")
    maintain(replace(duckdb_env, raw_retention_days=1), now=now + timedelta(days=2))
    build(duckdb_env, full_tests=True)
    assert scalar("SELECT count(*) FROM core.fct_stop_events") == 4
    with pytest.raises(ValueError, match="could remove retained history"):
        build(duckdb_env, full_refresh=True)


def test_postgres_publish_source_uses_one_snapshot(postgres_env, postgres_database, monkeypatch):
    from bus_checker.publish import remote
    from bus_checker.publish.contract import MartTable

    configured = replace(postgres_env, publish_url=postgres_database)
    with session(configured) as wh:
        wh.execute("CREATE SCHEMA IF NOT EXISTS marts")
        wh.execute("CREATE TABLE marts.a (version integer)")
        wh.execute("CREATE TABLE marts.b (version integer)")
        wh.execute("INSERT INTO marts.a VALUES (1)")
        wh.execute("INSERT INTO marts.b VALUES (1)")
        wh.execute("CREATE TABLE marts.network_daily (service_date date, ingested_at timestamptz, events integer)")
    original = remote._sync_small

    def update_after_a(source, target, table, names, fresh, state):
        result = original(source, target, table, names, fresh, state)
        if table.name == "a":
            with session(configured) as writer:
                writer.execute("UPDATE marts.a SET version = 2")
                writer.execute("UPDATE marts.b SET version = 2")
        return result

    baseline = PostgresWarehouse(configured.postgres_dsn, read_only=True, isolation_level="READ COMMITTED")
    try:
        assert baseline.scalar("SELECT version FROM marts.a") == 1
        with session(configured) as writer:
            writer.execute("UPDATE marts.a SET version = 0")
            writer.execute("UPDATE marts.b SET version = 0")
        assert baseline.scalar("SELECT version FROM marts.b") == 0
    finally:
        baseline.close()
    monkeypatch.setattr(remote, "MARTS", (MartTable("a"), MartTable("b")))
    monkeypatch.setattr(remote, "_sync_small", update_after_a)
    for expected in (0, 2):
        sync_remote(configured)
        target = open_url(postgres_database, read_only=True)
        try:
            assert target.scalar("SELECT version FROM marts.a") == expected
            assert target.scalar("SELECT version FROM marts.b") == expected
        finally:
            target.close()
