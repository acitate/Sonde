from dataclasses import dataclass


@dataclass
class Proxy:
    id: int | None
    url: str
