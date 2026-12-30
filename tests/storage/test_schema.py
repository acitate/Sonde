"""Characterization tests for ``storage.database`` and the DB-level invariants
(architecture §4.3, "Invariants enforced by the DB").

Rows are inserted with raw SQL so the constraints themselves are tested, not
the Repository's input handling.
"""

import sqlite3

import pytest

from sonde.storage.database import create_database, initialize_database

from storage_helpers import count

TS = "2026-01-01T12:00:00.000000+00:00"

TABLES = {
    "proxies",
    "latency_checkpoints",
    "latency_probes",
    "speed_test_configs",
    "speed_test_urls",
    "speed_tests",
    "speed_test_runs",
}


def insert_checkpoint(conn, method="http", proxy_id=None, enabled=1) -> int:
    return conn.execute(
        "INSERT INTO latency_checkpoints (endpoint, method, timeout, proxy_id, enabled)"
        " VALUES ('example.com', ?, 5, ?, ?)",
        (method, proxy_id, enabled),
    ).lastrowid


def insert_probe(conn, checkpoint_id, route="direct", proxy_id=None, reachable=1, latency=10.0):
    return conn.execute(
        "INSERT INTO latency_probes (checkpoint_id, endpoint, route, method, timestamp,"
        " reachable, latency_ms, proxy_id) VALUES (?, 'example.com', ?, 'http', ?, ?, ?, ?)",
        (checkpoint_id, route, TS, reachable, latency, proxy_id),
    ).lastrowid


def insert_config(conn, runs=1, connections=1, nbytes=1, timeout=1.0, active=0) -> int:
    return conn.execute(
        "INSERT INTO speed_test_configs (runs, connections, bytes_per_connection, timeout, active)"
        " VALUES (?, ?, ?, ?, ?)",
        (runs, connections, nbytes, timeout, active),
    ).lastrowid


def insert_speed_test(conn, config_id, successful=1, total=1, median=1.0, route="direct", proxy_id=None):
    return conn.execute(
        "INSERT INTO speed_tests (config_id, timestamp, route, proxy_id, median_speed_mbps,"
        " successful_connections, total_connections) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (config_id, TS, route, proxy_id, median, successful, total),
    ).lastrowid


@pytest.fixture
def raw(conn):
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


class TestCreateAndInitialize:
    def test_create_database_makes_parent_dirs_and_uses_row_factory(self, tmp_path):
        path = tmp_path / "nested" / "dir" / "storage.db"
        connection = create_database(path)
        try:
            assert path.parent.is_dir()
            assert connection.row_factory is sqlite3.Row
        finally:
            connection.close()

    def test_initialize_creates_all_tables(self, conn):
        names = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert TABLES <= names

    def test_initialize_is_idempotent(self, conn):
        initialize_database(conn)
        initialize_database(conn)

    def test_initialize_refuses_open_transaction(self):
        connection = sqlite3.connect(":memory:")
        try:
            connection.execute("CREATE TABLE t (x)")
            connection.execute("INSERT INTO t VALUES (1)")
            assert connection.in_transaction
            with pytest.raises(RuntimeError):
                initialize_database(connection)
        finally:
            connection.close()

    def test_schema_version_is_not_set_yet(self, conn):
        """Changes in M3: the v1 baseline sets ``user_version = 1`` (ADR-29)."""
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0


class TestCheckpointInvariants:
    def test_icmp_checkpoint_cannot_have_proxy(self, raw):
        proxy_id = raw.execute("INSERT INTO proxies (url) VALUES ('socks5://p:1')").lastrowid
        with pytest.raises(sqlite3.IntegrityError):
            insert_checkpoint(raw, method="icmp", proxy_id=proxy_id)

    def test_http_checkpoint_may_have_proxy(self, raw):
        proxy_id = raw.execute("INSERT INTO proxies (url) VALUES ('socks5://p:1')").lastrowid
        insert_checkpoint(raw, method="http", proxy_id=proxy_id)

    @pytest.mark.parametrize("method", ["tcp", "HTTP", ""])
    def test_method_is_restricted(self, raw, method):
        with pytest.raises(sqlite3.IntegrityError):
            insert_checkpoint(raw, method=method)

    def test_timeout_must_be_positive(self, raw):
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(
                "INSERT INTO latency_checkpoints (endpoint, method, timeout, enabled)"
                " VALUES ('x', 'http', 0, 1)"
            )

    def test_enabled_must_be_boolean(self, raw):
        with pytest.raises(sqlite3.IntegrityError):
            insert_checkpoint(raw, enabled=2)

    def test_enabled_accepts_null(self, raw):
        """Changes in M3: ``enabled`` becomes NOT NULL in the v1 baseline (R-8)."""
        insert_checkpoint(raw, enabled=None)

    def test_plain_http_endpoint_is_accepted(self, raw):
        """Changes in M3: HTTP checkpoints must be ``https://`` (ADR-35)."""
        raw.execute(
            "INSERT INTO latency_checkpoints (endpoint, method, timeout, enabled)"
            " VALUES ('http://example.com', 'http', 5, 1)"
        )

    def test_unknown_proxy_is_rejected(self, raw):
        with pytest.raises(sqlite3.IntegrityError):
            insert_checkpoint(raw, proxy_id=999)


class TestProbeInvariants:
    def test_direct_route_has_no_proxy(self, raw):
        proxy_id = raw.execute("INSERT INTO proxies (url) VALUES ('socks5://p:1')").lastrowid
        cp = insert_checkpoint(raw)
        with pytest.raises(sqlite3.IntegrityError):
            insert_probe(raw, cp, route="direct", proxy_id=proxy_id)

    def test_proxy_route_needs_proxy(self, raw):
        cp = insert_checkpoint(raw)
        with pytest.raises(sqlite3.IntegrityError):
            insert_probe(raw, cp, route="proxy", proxy_id=None)

    def test_reachable_probe_needs_latency(self, raw):
        cp = insert_checkpoint(raw)
        with pytest.raises(sqlite3.IntegrityError):
            insert_probe(raw, cp, reachable=1, latency=None)

    def test_unreachable_probe_may_have_no_latency(self, raw):
        cp = insert_checkpoint(raw)
        insert_probe(raw, cp, reachable=0, latency=None)

    def test_error_is_free_text(self, raw):
        """Changes in M3: ``error`` is restricted to fixed codes (ADR-32)."""
        cp = insert_checkpoint(raw)
        raw.execute(
            "INSERT INTO latency_probes (checkpoint_id, endpoint, route, method, timestamp,"
            " reachable, latency_ms, error) VALUES (?, 'x', 'direct', 'http', ?, 0, NULL, 'anything')",
            (cp, TS),
        )

    def test_probe_needs_existing_checkpoint(self, raw):
        with pytest.raises(sqlite3.IntegrityError):
            insert_probe(raw, 999)

    def test_checkpoint_with_probes_cannot_be_deleted(self, raw):
        cp = insert_checkpoint(raw)
        insert_probe(raw, cp)
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute("DELETE FROM latency_checkpoints WHERE id = ?", (cp,))


class TestSpeedInvariants:
    def test_at_most_one_active_config(self, raw):
        insert_config(raw, active=1)
        with pytest.raises(sqlite3.IntegrityError):
            insert_config(raw, active=1)

    def test_many_inactive_configs(self, raw):
        for _ in range(3):
            insert_config(raw, active=0)

    @pytest.mark.parametrize(
        "kwargs",
        [{"runs": 0}, {"connections": 0}, {"nbytes": 0}, {"timeout": 0}, {"active": 2}],
    )
    def test_config_values_are_checked(self, raw, kwargs):
        with pytest.raises(sqlite3.IntegrityError):
            insert_config(raw, **kwargs)

    def test_successful_cannot_exceed_total(self, raw):
        cfg = insert_config(raw)
        with pytest.raises(sqlite3.IntegrityError):
            insert_speed_test(raw, cfg, successful=2, total=1)

    def test_median_cannot_be_negative(self, raw):
        cfg = insert_config(raw)
        with pytest.raises(sqlite3.IntegrityError):
            insert_speed_test(raw, cfg, median=-1.0)

    def test_speed_test_route_matches_proxy(self, raw):
        cfg = insert_config(raw)
        with pytest.raises(sqlite3.IntegrityError):
            insert_speed_test(raw, cfg, route="proxy", proxy_id=None)

    def test_url_position_and_url_unique_per_config(self, raw):
        cfg = insert_config(raw)
        raw.execute("INSERT INTO speed_test_urls (config_id, url, position) VALUES (?, 'a', 0)", (cfg,))
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute("INSERT INTO speed_test_urls (config_id, url, position) VALUES (?, 'b', 0)", (cfg,))
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute("INSERT INTO speed_test_urls (config_id, url, position) VALUES (?, 'a', 1)", (cfg,))

    def test_run_number_starts_at_one_and_is_unique(self, raw):
        cfg = insert_config(raw)
        st = insert_speed_test(raw, cfg)
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute("INSERT INTO speed_test_runs (speed_test_id, run_number, speed_mbps) VALUES (?, 0, 1)", (st,))
        raw.execute("INSERT INTO speed_test_runs (speed_test_id, run_number, speed_mbps) VALUES (?, 1, 1)", (st,))
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute("INSERT INTO speed_test_runs (speed_test_id, run_number, speed_mbps) VALUES (?, 1, 2)", (st,))

    def test_deleting_config_cascades_urls(self, raw):
        cfg = insert_config(raw)
        raw.execute("INSERT INTO speed_test_urls (config_id, url, position) VALUES (?, 'a', 0)", (cfg,))
        raw.execute("DELETE FROM speed_test_configs WHERE id = ?", (cfg,))
        assert count(raw, "speed_test_urls") == 0

    def test_deleting_speed_test_cascades_runs(self, raw):
        cfg = insert_config(raw)
        st = insert_speed_test(raw, cfg)
        raw.execute("INSERT INTO speed_test_runs (speed_test_id, run_number, speed_mbps) VALUES (?, 1, 1)", (st,))
        raw.execute("DELETE FROM speed_tests WHERE id = ?", (st,))
        assert count(raw, "speed_test_runs") == 0

    def test_config_with_results_cannot_be_deleted(self, raw):
        cfg = insert_config(raw)
        insert_speed_test(raw, cfg)
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute("DELETE FROM speed_test_configs WHERE id = ?", (cfg,))
