from dataclasses import dataclass
from datetime import datetime
from typing import Literal

Method = Literal["icmp", "http"]
Route = Literal["direct", "proxy"]


@dataclass
class LatencyCheckpoint:
    id: int | None
    endpoint: str
    method: Method
    timeout: float
    proxy_id: int | None
    enabled: bool


@dataclass
class ProbeResult:
    endpoint: str
    route: Route
    method: Method
    timestamp: datetime
    reachable: bool
    latency_ms: float | None
    error: str | None = None


@dataclass
class ProbeRecord:
    """A stored result with its ids (ADR-50)."""

    id: int
    checkpoint_id: int
    proxy_id: int | None
    result: ProbeResult
