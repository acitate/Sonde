from dataclasses import dataclass
from datetime import datetime

from sonde.models.latency import Route


@dataclass
class SpeedTestConfig:
    id: int | None
    urls: list[str]
    runs: int
    connections: int
    bytes_per_connection: int
    timeout: float
    proxy_id: int | None
    active: bool


@dataclass
class SpeedTestResult:
    median_speed_mbps: float
    run_speeds_mbps: list[float]
    route: Route
    timestamp: datetime
    successful_connections: int
    total_connections: int


@dataclass
class SpeedTestRecord:
    """A stored result with its ids (ADR-50)."""

    id: int
    config_id: int
    proxy_id: int | None
    result: SpeedTestResult
