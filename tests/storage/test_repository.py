"""Characterization tests for ``storage.repositories.Repository``.

They pin the behaviour as of M0. Tests for behaviour that M3 removes or
changes on purpose say so in their docstring (ADR-15, ADR-25, ADR-49).
"""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from sonde.storage.repositories import (
    UNSET,
    ConstraintError,
    DuplicateError,
    InUseError,
    Repository,
    RepositoryError,
)
from storage_helpers import T0, at, count, probe_result, speed_result


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def make_config(repo: Repository, *, urls=None, runs=3, active=False, proxy_id=None):
    return repo.create_speed_test_config(
        urls=["https://a.example/f", "https://b.example/f"] if urls is None else urls,
        runs=runs,
        connections=3,
        bytes_per_connection=1024,
        timeout=10.0,
        proxy_id=proxy_id,
        active=active,
    )


# --------------------------------------------------------------------------- #
# Construction and transactions
# --------------------------------------------------------------------------- #


class TestConstruction:
    def test_enables_foreign_keys(self, conn):
        conn.execute("PRAGMA foreign_keys = OFF")
        Repository(conn)
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    def test_refuses_connection_inside_transaction_with_fks_off(self, conn):
        """``PRAGMA foreign_keys`` is a no-op inside a transaction, so FKs can't be
        switched on there and the Repository refuses the connection."""
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("INSERT INTO proxies (url) VALUES ('socks5://x:1')")
        assert conn.in_transaction
        with pytest.raises(RepositoryError):
            Repository(conn)

    def test_accepts_connection_inside_transaction_with_fks_already_on(self, conn):
        conn.execute("INSERT INTO proxies (url) VALUES ('socks5://x:1')")
        assert conn.in_transaction
        Repository(conn)

    def test_works_with_any_row_factory(self, conn):
        conn.row_factory = None
        repo = Repository(conn)
        proxy = repo.create_proxy("socks5://x:1")
        assert repo.get_proxy(proxy.id) == proxy


class TestTransactions:
    def test_standalone_write_commits(self, repo, conn):
        repo.create_proxy("socks5://x:1")
        assert not conn.in_transaction

    def test_standalone_failure_rolls_back_everything(self, repo, conn):
        """A failing multi-statement write leaves no partial state."""
        first = make_config(repo, active=True)
        with pytest.raises(ConstraintError):
            make_config(repo, active=True, proxy_id=999)  # FK fails after deactivation
        assert repo.get_active_speed_test_config().id == first.id
        assert count(conn, "speed_test_configs") == 1

    def test_inside_caller_transaction_uses_savepoint(self, repo, conn):
        conn.execute("BEGIN")
        repo.create_proxy("socks5://a:1")
        assert conn.in_transaction  # caller's transaction left open
        conn.rollback()
        assert repo.get_all_proxies() == []

    def test_failure_inside_caller_transaction_keeps_earlier_work(self, repo, conn):
        conn.execute("BEGIN")
        repo.create_proxy("socks5://a:1")
        with pytest.raises(DuplicateError):
            repo.create_proxy("socks5://a:1")
        assert conn.in_transaction
        conn.commit()
        assert [p.url for p in repo.get_all_proxies()] == ["socks5://a:1"]

    def test_non_integrity_error_inside_caller_transaction_propagates(self, repo, conn):
        conn.execute("BEGIN")
        with pytest.raises(ValueError):
            repo.create_latency_probe(
                1, "x", "direct", "http", datetime(2026, 1, 1), True, 1.0
            )
        assert conn.in_transaction
        conn.rollback()


# --------------------------------------------------------------------------- #
# Proxies
# --------------------------------------------------------------------------- #


class TestProxies:
    def test_create_and_get(self, repo):
        proxy = repo.create_proxy("socks5://user:pw@host:1080")
        assert proxy.id is not None
        assert repo.get_proxy(proxy.id) == proxy
        assert repo.get_proxy_by_url("socks5://user:pw@host:1080") == proxy

    def test_missing_returns_none(self, repo):
        assert repo.get_proxy(1) is None
        assert repo.get_proxy_by_url("nope") is None

    def test_duplicate_url(self, repo):
        repo.create_proxy("socks5://x:1")
        with pytest.raises(DuplicateError):
            repo.create_proxy("socks5://x:1")

    def test_duplicate_is_a_constraint_error(self):
        assert issubclass(DuplicateError, ConstraintError)
        assert issubclass(InUseError, ConstraintError)
        assert issubclass(ConstraintError, RepositoryError)

    def test_get_all_ordered_by_id(self, repo):
        urls = ["socks5://c:1", "socks5://a:1", "socks5://b:1"]
        for url in urls:
            repo.create_proxy(url)
        assert [p.url for p in repo.get_all_proxies()] == urls

    def test_get_or_create(self, repo, conn):
        first = repo.get_or_create_proxy("socks5://x:1")
        second = repo.get_or_create_proxy("socks5://x:1")
        assert first == second
        assert count(conn, "proxies") == 1

    def test_get_or_create_lost_race_returns_existing(self, repo, monkeypatch):
        """Another connection created the URL between our read and our insert."""
        existing = repo.create_proxy("socks5://x:1")
        real_lookup = repo.get_proxy_by_url
        lookups = []

        def stale_first_lookup(url):
            lookups.append(url)
            return None if len(lookups) == 1 else real_lookup(url)

        monkeypatch.setattr(repo, "get_proxy_by_url", stale_first_lookup)
        assert repo.get_or_create_proxy("socks5://x:1") == existing
        assert len(lookups) == 2

    def test_update_proxy(self, repo):
        """Removed in M3: proxies become immutable (ADR-25)."""
        proxy = repo.create_proxy("socks5://x:1")
        assert repo.update_proxy(proxy.id, "socks5://y:1") is True
        assert repo.get_proxy(proxy.id).url == "socks5://y:1"
        assert repo.update_proxy(999, "socks5://z:1") is False

    def test_update_proxy_duplicate(self, repo):
        """Removed in M3 (ADR-25)."""
        repo.create_proxy("socks5://x:1")
        other = repo.create_proxy("socks5://y:1")
        with pytest.raises(DuplicateError):
            repo.update_proxy(other.id, "socks5://x:1")

    def test_delete(self, repo):
        proxy = repo.create_proxy("socks5://x:1")
        assert repo.delete_proxy(proxy.id) is True
        assert repo.delete_proxy(proxy.id) is False

    def test_delete_in_use_by_checkpoint(self, repo):
        proxy = repo.create_proxy("socks5://x:1")
        repo.create_latency_checkpoint("https://e", "http", 5.0, proxy_id=proxy.id)
        with pytest.raises(InUseError):
            repo.delete_proxy(proxy.id)

    def test_delete_in_use_by_speed_config(self, repo):
        proxy = repo.create_proxy("socks5://x:1")
        make_config(repo, proxy_id=proxy.id)
        with pytest.raises(InUseError):
            repo.delete_proxy(proxy.id)


# --------------------------------------------------------------------------- #
# Latency checkpoints
# --------------------------------------------------------------------------- #


class TestCheckpoints:
    def test_create_and_get(self, repo):
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0)
        assert cp.id is not None
        assert cp.enabled is True
        assert cp.proxy_id is None
        assert repo.get_latency_checkpoint(cp.id) == cp

    def test_missing_returns_none(self, repo):
        assert repo.get_latency_checkpoint(1) is None

    def test_icmp_with_proxy_rejected(self, repo):
        proxy = repo.create_proxy("socks5://x:1")
        with pytest.raises(ConstraintError):
            repo.create_latency_checkpoint("1.1.1.1", "icmp", 5.0, proxy_id=proxy.id)

    @pytest.mark.parametrize("method, timeout", [("tcp", 5.0), ("http", 0.0), ("http", -1.0)])
    def test_invalid_values_rejected(self, repo, method, timeout):
        with pytest.raises(ConstraintError):
            repo.create_latency_checkpoint("https://e", method, timeout)

    def test_unknown_proxy_rejected(self, repo):
        with pytest.raises(ConstraintError):
            repo.create_latency_checkpoint("https://e", "http", 5.0, proxy_id=999)

    def test_all_and_enabled(self, repo):
        a = repo.create_latency_checkpoint("https://a", "http", 5.0)
        b = repo.create_latency_checkpoint("https://b", "http", 5.0, enabled=False)
        c = repo.create_latency_checkpoint("1.1.1.1", "icmp", 2.0)
        assert repo.get_all_latency_checkpoints() == [a, b, c]
        assert repo.get_enabled_latency_checkpoints() == [a, c]


class TestUpdateCheckpoint:
    """``update_latency_checkpoint`` is narrowed to ``set_latency_checkpoint_enabled``
    in M3 (ADR-15). Only the ``enabled`` behaviour survives."""

    def test_set_enabled(self, repo):
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0)
        assert repo.update_latency_checkpoint(cp.id, enabled=False) is True
        assert repo.get_latency_checkpoint(cp.id).enabled is False

    def test_unset_fields_untouched(self, repo):
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0)
        repo.update_latency_checkpoint(cp.id, timeout=9.0, endpoint=UNSET)
        updated = repo.get_latency_checkpoint(cp.id)
        assert updated.timeout == 9.0
        assert updated.endpoint == "https://e"

    def test_proxy_none_clears_proxy(self, repo):
        proxy = repo.create_proxy("socks5://x:1")
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0, proxy_id=proxy.id)
        repo.update_latency_checkpoint(cp.id, proxy_id=None)
        assert repo.get_latency_checkpoint(cp.id).proxy_id is None

    def test_no_fields(self, repo):
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0)
        with pytest.raises(ValueError):
            repo.update_latency_checkpoint(cp.id)

    def test_missing(self, repo):
        assert repo.update_latency_checkpoint(999, enabled=False) is False

    def test_constraint_violation(self, repo):
        proxy = repo.create_proxy("socks5://x:1")
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0, proxy_id=proxy.id)
        with pytest.raises(ConstraintError):
            repo.update_latency_checkpoint(cp.id, method="icmp")


class TestDeleteCheckpoint:
    def test_delete_without_history(self, repo):
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0)
        assert repo.delete_latency_checkpoint(cp.id) is True
        assert repo.delete_latency_checkpoint(cp.id) is False

    def test_history_refused(self, repo, conn):
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0)
        repo.save_latency_probe(cp.id, probe_result())
        with pytest.raises(InUseError):
            repo.delete_latency_checkpoint(cp.id)
        assert count(conn, "latency_probes") == 1

    def test_delete_history(self, repo, conn):
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0)
        other = repo.create_latency_checkpoint("https://o", "http", 5.0)
        repo.save_latency_probe(cp.id, probe_result())
        repo.save_latency_probe(other.id, probe_result(endpoint="https://o"))
        assert repo.delete_latency_checkpoint(cp.id, delete_history=True) is True
        assert count(conn, "latency_probes") == 1


# --------------------------------------------------------------------------- #
# Latency probes
# --------------------------------------------------------------------------- #


class TestProbes:
    """The per-probe ``create``/``save_latency_probe`` methods give way to
    ``save_latency_cycle`` in M3 (ADR-49). The read methods stay."""

    def test_save_and_get_roundtrip(self, repo):
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0)
        result = probe_result(endpoint="https://e", latency_ms=42.0)
        probe_id = repo.save_latency_probe(cp.id, result)

        record = repo.get_latency_probe(probe_id)
        assert record.id == probe_id
        assert record.checkpoint == cp
        assert record.result.id == probe_id
        assert record.result.checkpoint_id == cp.id
        assert record.result.proxy_id is None
        assert record.result.result == result

    def test_record_is_tuple_compatible(self, repo):
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0)
        probe_id = repo.save_latency_probe(cp.id, probe_result())
        record_id, checkpoint, stored = repo.get_latency_probe(probe_id)
        assert (record_id, checkpoint.id, stored.id) == (probe_id, cp.id, probe_id)

    def test_proxied_probe(self, repo):
        proxy = repo.create_proxy("socks5://x:1")
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0, proxy_id=proxy.id)
        probe_id = repo.save_latency_probe(cp.id, probe_result(route="proxy"), proxy.id)
        assert repo.get_latency_probe(probe_id).result.proxy_id == proxy.id

    def test_unreachable_with_error(self, repo):
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0)
        result = probe_result(reachable=False, latency_ms=None, error="timeout")
        stored = repo.get_latency_probe(repo.save_latency_probe(cp.id, result)).result.result
        assert stored.reachable is False
        assert stored.latency_ms is None
        assert stored.error == "timeout"

    def test_missing_returns_none(self, repo):
        assert repo.get_latency_probe(1) is None

    def test_naive_timestamp_rejected(self, repo):
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0)
        with pytest.raises(ValueError):
            repo.save_latency_probe(cp.id, probe_result(timestamp=datetime(2026, 1, 1)))

    def test_non_utc_timestamp_stored_as_utc(self, repo):
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0)
        plus2 = timezone(timedelta(hours=2))
        local = datetime(2026, 1, 1, 14, 0, tzinfo=plus2)
        probe_id = repo.save_latency_probe(cp.id, probe_result(timestamp=local))
        stored = repo.get_latency_probe(probe_id).result.result.timestamp
        assert stored == local
        assert stored.utcoffset() == timedelta(0)

    def test_microseconds_preserved(self, repo):
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0)
        ts = T0.replace(microsecond=123456)
        probe_id = repo.save_latency_probe(cp.id, probe_result(timestamp=ts))
        assert repo.get_latency_probe(probe_id).result.result.timestamp == ts

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"route": "proxy"},  # proxy route without proxy_id
            {"reachable": True, "latency_ms": None},
        ],
    )
    def test_invariants_surface_as_constraint_error(self, repo, kwargs):
        cp = repo.create_latency_checkpoint("https://e", "http", 5.0)
        with pytest.raises(ConstraintError):
            repo.save_latency_probe(cp.id, probe_result(**kwargs))

    def test_unknown_checkpoint(self, repo):
        with pytest.raises(ConstraintError):
            repo.save_latency_probe(999, probe_result())

    def test_record_shows_current_checkpoint_and_snapshot_endpoint(self, repo):
        """The probe keeps the endpoint it ran against; the joined checkpoint is
        the current one. Irrelevant after M3, when checkpoints are immutable."""
        cp = repo.create_latency_checkpoint("https://old", "http", 5.0)
        probe_id = repo.save_latency_probe(cp.id, probe_result(endpoint="https://old"))
        repo.update_latency_checkpoint(cp.id, endpoint="https://new")
        record = repo.get_latency_probe(probe_id)
        assert record.result.result.endpoint == "https://old"
        assert record.checkpoint.endpoint == "https://new"


class TestProbeQueries:
    @pytest.fixture
    def two_checkpoints(self, repo):
        a = repo.create_latency_checkpoint("https://a", "http", 5.0)
        b = repo.create_latency_checkpoint("https://b", "http", 5.0)
        ids = {
            "a0": repo.save_latency_probe(a.id, probe_result(endpoint="https://a", timestamp=at(0))),
            "a2": repo.save_latency_probe(a.id, probe_result(endpoint="https://a", timestamp=at(2))),
            "a1": repo.save_latency_probe(a.id, probe_result(endpoint="https://a", timestamp=at(1))),
            "b1": repo.save_latency_probe(b.id, probe_result(endpoint="https://b", timestamp=at(1))),
        }
        return a, b, ids

    def test_latest_newest_first(self, repo, two_checkpoints):
        _, _, ids = two_checkpoints
        latest = repo.get_latest_latency_probes()
        assert [r.id for r in latest][:2] == [ids["a2"], ids["b1"]]  # tie at t=1 → higher id first
        assert len(latest) == 4

    def test_latest_limit_and_filter(self, repo, two_checkpoints):
        a, _, ids = two_checkpoints
        assert [r.id for r in repo.get_latest_latency_probes(limit=2, checkpoint_id=a.id)] == [
            ids["a2"],
            ids["a1"],
        ]

    @pytest.mark.parametrize("limit", [0, -1])
    def test_latest_invalid_limit(self, repo, limit):
        with pytest.raises(ValueError):
            repo.get_latest_latency_probes(limit=limit)

    def test_latest_per_checkpoint(self, repo, two_checkpoints):
        a, b, ids = two_checkpoints
        records = repo.get_latest_probe_per_checkpoint()
        assert [(r.checkpoint.id, r.id) for r in records] == [(a.id, ids["a2"]), (b.id, ids["b1"])]

    def test_latest_per_checkpoint_tie_breaks_on_id(self, repo):
        cp = repo.create_latency_checkpoint("https://a", "http", 5.0)
        repo.save_latency_probe(cp.id, probe_result(timestamp=at(5)))
        second = repo.save_latency_probe(cp.id, probe_result(timestamp=at(5)))
        assert [r.id for r in repo.get_latest_probe_per_checkpoint()] == [second]

    def test_latest_per_checkpoint_skips_checkpoints_without_probes(self, repo):
        repo.create_latency_checkpoint("https://a", "http", 5.0)
        assert repo.get_latest_probe_per_checkpoint() == []

    def test_range_inclusive_and_oldest_first(self, repo, two_checkpoints):
        a, _, ids = two_checkpoints
        records = repo.get_range_latency_probes(a.id, at(1), at(2))
        assert [r.id for r in records] == [ids["a1"], ids["a2"]]

    def test_range_empty(self, repo, two_checkpoints):
        a, _, _ = two_checkpoints
        assert repo.get_range_latency_probes(a.id, at(10), at(20)) == []

    def test_range_start_after_end(self, repo):
        with pytest.raises(ValueError):
            repo.get_range_latency_probes(1, at(2), at(1))

    def test_range_naive_bound(self, repo):
        with pytest.raises(ValueError):
            repo.get_range_latency_probes(1, datetime(2026, 1, 1), at(1))

    def test_range_bounds_in_other_timezone(self, repo, two_checkpoints):
        a, _, ids = two_checkpoints
        plus2 = timezone(timedelta(hours=2))
        start = at(1).astimezone(plus2)
        end = at(1).astimezone(plus2)
        assert [r.id for r in repo.get_range_latency_probes(a.id, start, end)] == [ids["a1"]]

    def test_delete_before(self, repo, conn, two_checkpoints):
        assert repo.delete_latency_probes_before(at(1)) == 1  # strictly older only
        assert count(conn, "latency_probes") == 3

    def test_delete_before_naive(self, repo):
        with pytest.raises(ValueError):
            repo.delete_latency_probes_before(datetime(2026, 1, 1))


# --------------------------------------------------------------------------- #
# Speed test configs
# --------------------------------------------------------------------------- #


class TestSpeedConfigs:
    def test_create_and_get(self, repo):
        cfg = make_config(repo, urls=["https://z/1", "https://a/2", "https://m/3"])
        assert cfg.id is not None
        assert cfg.active is False
        assert repo.get_speed_test_config(cfg.id) == cfg
        assert repo.get_speed_test_config(cfg.id).urls == ["https://z/1", "https://a/2", "https://m/3"]

    def test_missing_returns_none(self, repo):
        assert repo.get_speed_test_config(1) is None
        assert repo.get_active_speed_test_config() is None

    def test_empty_urls(self, repo):
        with pytest.raises(ValueError):
            make_config(repo, urls=[])

    def test_duplicate_urls(self, repo):
        with pytest.raises(ValueError):
            make_config(repo, urls=["https://a", "https://a"])

    def test_invalid_numbers(self, repo):
        with pytest.raises(ConstraintError):
            make_config(repo, runs=0)

    def test_unknown_proxy(self, repo):
        with pytest.raises(ConstraintError):
            make_config(repo, proxy_id=999)

    def test_caller_url_list_not_aliased(self, repo):
        urls = ["https://a"]
        cfg = make_config(repo, urls=urls)
        urls.append("https://b")
        assert cfg.urls == ["https://a"]

    def test_create_active_replaces_active(self, repo):
        first = make_config(repo, active=True)
        second = make_config(repo, active=True)
        assert repo.get_active_speed_test_config().id == second.id
        assert repo.get_speed_test_config(first.id).active is False

    def test_set_active(self, repo):
        first = make_config(repo, active=True)
        second = make_config(repo)
        assert repo.set_active_speed_test_config(second.id) is True
        assert repo.get_active_speed_test_config().id == second.id
        assert repo.get_speed_test_config(first.id).active is False

    def test_set_active_missing_changes_nothing(self, repo):
        first = make_config(repo, active=True)
        assert repo.set_active_speed_test_config(999) is False
        assert repo.get_active_speed_test_config().id == first.id

    def test_get_all(self, repo):
        a = make_config(repo, urls=["https://a"])
        b = make_config(repo, urls=["https://b", "https://c"])
        assert repo.get_all_speed_test_configs() == [a, b]

    def test_get_all_many_configs_beyond_chunk_size(self, repo):
        for i in range(501):
            make_config(repo, urls=[f"https://h/{i}"])
        configs = repo.get_all_speed_test_configs()
        assert len(configs) == 501
        assert configs[-1].urls == ["https://h/500"]

    def test_delete(self, repo, conn):
        cfg = make_config(repo)
        assert repo.delete_speed_test_config(cfg.id) is True
        assert repo.delete_speed_test_config(cfg.id) is False
        assert count(conn, "speed_test_urls") == 0

    def test_delete_with_history_refused(self, repo):
        cfg = make_config(repo)
        repo.save_speed_test(cfg.id, speed_result())
        with pytest.raises(InUseError):
            repo.delete_speed_test_config(cfg.id)

    def test_delete_with_history(self, repo, conn):
        cfg = make_config(repo)
        repo.save_speed_test(cfg.id, speed_result())
        assert repo.delete_speed_test_config(cfg.id, delete_history=True) is True
        assert count(conn, "speed_tests") == 0
        assert count(conn, "speed_test_runs") == 0


# --------------------------------------------------------------------------- #
# Speed test results
# --------------------------------------------------------------------------- #


class TestSpeedResults:
    def test_save_and_get_roundtrip(self, repo):
        cfg = make_config(repo)
        result = speed_result()
        test_id = repo.save_speed_test(cfg.id, result)

        record = repo.get_speed_test_result(test_id)
        assert record.id == test_id
        assert record.config == cfg
        assert record.result.config_id == cfg.id
        assert record.result.proxy_id is None
        assert record.result.result == result

    def test_missing_returns_none(self, repo):
        assert repo.get_speed_test_result(1) is None

    def test_fewer_runs_than_config_allowed(self, repo):
        """Partially failed tests are stored (fix 5086f58)."""
        cfg = make_config(repo, runs=3)
        test_id = repo.save_speed_test(cfg.id, speed_result(runs=[50.0]))
        assert repo.get_speed_test_result(test_id).result.result.run_speeds_mbps == [50.0]

    def test_no_runs(self, repo):
        cfg = make_config(repo)
        test_id = repo.save_speed_test(cfg.id, speed_result(runs=[], median=0.0, successful=0))
        assert repo.get_speed_test_result(test_id).result.result.run_speeds_mbps == []

    def test_more_runs_than_config_rejected(self, repo, conn):
        cfg = make_config(repo, runs=1)
        with pytest.raises(ValueError):
            repo.save_speed_test(cfg.id, speed_result(runs=[1.0, 2.0]))
        assert count(conn, "speed_tests") == 0

    def test_run_speeds_none(self, repo):
        cfg = make_config(repo)
        test_id = repo.save_speed_test_result(
            cfg.id, T0, "direct", 10.0, 1, 1, run_speeds=None
        )
        assert repo.get_speed_test_result(test_id).result.result.run_speeds_mbps == []

    def test_unknown_config(self, repo):
        with pytest.raises(ConstraintError):
            repo.save_speed_test(999, speed_result())

    def test_successful_over_total(self, repo):
        cfg = make_config(repo)
        with pytest.raises(ConstraintError):
            repo.save_speed_test(cfg.id, speed_result(successful=4, total=3))

    def test_naive_timestamp(self, repo):
        cfg = make_config(repo)
        with pytest.raises(ValueError):
            repo.save_speed_test(cfg.id, speed_result(timestamp=datetime(2026, 1, 1)))

    def test_proxied(self, repo):
        proxy = repo.create_proxy("socks5://x:1")
        cfg = make_config(repo, proxy_id=proxy.id)
        test_id = repo.save_speed_test(cfg.id, speed_result(route="proxy"), proxy.id)
        assert repo.get_speed_test_result(test_id).result.proxy_id == proxy.id

    def test_records_get_independent_url_lists(self, repo):
        cfg = make_config(repo, urls=["https://a"])
        repo.save_speed_test(cfg.id, speed_result(timestamp=at(0)))
        repo.save_speed_test(cfg.id, speed_result(timestamp=at(1)))
        first, second = repo.get_latest_speed_test_results()
        first.config.urls.append("https://mutated")
        assert second.config.urls == ["https://a"]

    def test_latest_order_limit_and_filter(self, repo):
        a = make_config(repo, urls=["https://a"])
        b = make_config(repo, urls=["https://b"])
        a0 = repo.save_speed_test(a.id, speed_result(timestamp=at(0)))
        b1 = repo.save_speed_test(b.id, speed_result(timestamp=at(1)))
        a2 = repo.save_speed_test(a.id, speed_result(timestamp=at(2)))
        assert [r.id for r in repo.get_latest_speed_test_results()] == [a2, b1, a0]
        assert [r.id for r in repo.get_latest_speed_test_results(limit=1)] == [a2]
        assert [r.id for r in repo.get_latest_speed_test_results(config_id=a.id)] == [a2, a0]

    def test_latest_invalid_limit(self, repo):
        with pytest.raises(ValueError):
            repo.get_latest_speed_test_results(limit=0)

    def test_latest_many_results_beyond_chunk_size(self, repo):
        cfg = make_config(repo, runs=1)
        for i in range(501):
            repo.save_speed_test(cfg.id, speed_result(timestamp=at(i), runs=[float(i)]))
        records = repo.get_latest_speed_test_results(limit=600)
        assert len(records) == 501
        assert records[0].result.result.run_speeds_mbps == [500.0]
        assert records[-1].result.result.run_speeds_mbps == [0.0]

    def test_range(self, repo):
        cfg = make_config(repo)
        ids = [repo.save_speed_test(cfg.id, speed_result(timestamp=at(i))) for i in range(4)]
        assert [r.id for r in repo.get_range_speed_test_results(cfg.id, at(1), at(2))] == ids[1:3]

    def test_range_start_after_end(self, repo):
        with pytest.raises(ValueError):
            repo.get_range_speed_test_results(1, at(2), at(1))

    def test_delete_before_cascades_runs(self, repo, conn):
        cfg = make_config(repo)
        repo.save_speed_test(cfg.id, speed_result(timestamp=at(0)))
        repo.save_speed_test(cfg.id, speed_result(timestamp=at(1)))
        assert repo.delete_speed_tests_before(at(1)) == 1
        assert count(conn, "speed_tests") == 1
        assert count(conn, "speed_test_runs") == 3


# --------------------------------------------------------------------------- #
# File-backed database (exercises create_database + a real file, as the app will)
# --------------------------------------------------------------------------- #


def test_file_database_persists_across_connections(tmp_path):
    from sonde.storage.database import create_database, initialize_database

    path = tmp_path / "data" / "storage.db"
    first = create_database(path)
    initialize_database(first)
    proxy = Repository(first).create_proxy("socks5://x:1")
    first.close()

    second = sqlite3.connect(path)
    try:
        assert Repository(second).get_proxy(proxy.id) == proxy
    finally:
        second.close()
