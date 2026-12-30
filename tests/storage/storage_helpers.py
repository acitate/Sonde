"""Plain helpers shared by the storage tests (importable, unlike conftest)."""

import sqlite3
from datetime import datetime, timedelta, timezone

from sonde.models.latency import ProbeResult
from sonde.models.speed import SpeedTestResult

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def at(minutes: float) -> datetime:
    """A UTC timestamp ``minutes`` after ``T0``."""
    return T0 + timedelta(minutes=minutes)


def probe_result(
    *,
    endpoint: str = "https://example.com",
    route: str = "direct",
    method: str = "http",
    timestamp: datetime = T0,
    reachable: bool = True,
    latency_ms: float | None = 12.5,
    error: str | None = None,
) -> ProbeResult:
    return ProbeResult(
        endpoint=endpoint,
        route=route,
        method=method,
        timestamp=timestamp,
        reachable=reachable,
        latency_ms=latency_ms,
        error=error,
    )


def speed_result(
    *,
    timestamp: datetime = T0,
    route: str = "direct",
    median: float = 100.0,
    runs: list[float] | None = None,
    successful: int = 3,
    total: int = 3,
) -> SpeedTestResult:
    return SpeedTestResult(
        median_speed_mbps=median,
        run_speeds_mbps=[90.0, 100.0, 110.0] if runs is None else runs,
        route=route,
        timestamp=timestamp,
        successful_connections=successful,
        total_connections=total,
    )


def count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
