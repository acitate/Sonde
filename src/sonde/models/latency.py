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
