"""Fetch and persist the three static TDX datasets needed for a directed route graph."""

from __future__ import annotations

from typing import Any

from .repository import BusRepository
from .tdx import TDXClient


def sync_static_data(client: TDXClient, repository: BusRepository,
                     city: str = "Taipei") -> dict[str, int]:
    routes: Any = client.get(f"Route/City/{city}")
    route_patterns: Any = client.get(f"StopOfRoute/City/{city}")
    stops: Any = client.get(f"Stop/City/{city}")
    return repository.replace_static_snapshot(routes, route_patterns, stops, city=city)
