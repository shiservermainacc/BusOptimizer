"""Time-dependent earliest-arrival search over scheduled bus connections."""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable


@dataclass(frozen=True)
class Connection:
    route: str
    origin: str
    destination: str
    departure: datetime
    arrival: datetime


@dataclass(frozen=True)
class Transfer:
    from_stop: str
    to_stop: str
    walk_seconds: int = 0
    buffer_seconds: int = 0


@dataclass
class Leg:
    kind: str
    origin: str
    destination: str
    start: datetime
    end: datetime
    route: str = ""

    @property
    def seconds(self) -> int:
        return int((self.end - self.start).total_seconds())


@dataclass
class Journey:
    legs: list[Leg]
    transfers: int
    missed_departures: int
    extra_wait_seconds: int
    arrival: datetime

    @property
    def total_seconds(self) -> int:
        return sum(leg.seconds for leg in self.legs)

    @property
    def waiting_seconds(self) -> int:
        return sum(leg.seconds for leg in self.legs if leg.kind == "wait")


@dataclass
class _State:
    stop: str
    at: datetime
    legs: list[Leg] = field(default_factory=list)
    transfers: int = 0
    missed: int = 0
    extra_wait: int = 0
    last_route: str = ""
    last_departure: datetime | None = None


def earliest_journey(origin: str, destination: str, start_time: datetime,
                     connections: Iterable[Connection], transfers: Iterable[Transfer] = (),
                     *, max_transfers: int = 3) -> Journey | None:
    """Find the earliest arrival. Waiting through a departure is explicit in the result."""
    conns = list(connections)
    transfer_map: dict[str, list[Transfer]] = {}
    for item in transfers:
        transfer_map.setdefault(item.from_stop, []).append(item)
    queue: list[tuple[datetime, int, _State]] = []
    serial = 0
    heapq.heappush(queue, (start_time, serial, _State(origin, start_time)))
    best: dict[tuple[str, str, int], datetime] = {}
    while queue:
        _, _, state = heapq.heappop(queue)
        if state.stop == destination:
            return Journey(state.legs, state.transfers, state.missed, state.extra_wait, state.at)
        key = (state.stop, state.last_route, state.transfers)
        previous_best = best.get(key)
        if previous_best is not None and previous_best <= state.at:
            continue
        best[key] = state.at

        for conn in conns:
            if conn.origin != state.stop or conn.departure < state.at or conn.arrival < conn.departure:
                continue
            is_transfer = bool(state.last_route and conn.route != state.last_route)
            ntransfers = state.transfers + int(is_transfer)
            if ntransfers > max_transfers:
                continue
            legs = list(state.legs)
            if conn.departure > state.at:
                legs.append(Leg("wait", state.stop, state.stop, state.at, conn.departure))
            legs.append(Leg("bus", conn.origin, conn.destination, conn.departure, conn.arrival, conn.route))
            next_state = _State(conn.destination, conn.arrival, legs, ntransfers,
                                state.missed, state.extra_wait, conn.route, conn.departure)
            serial += 1
            heapq.heappush(queue, (next_state.at, serial, next_state))

        if state.transfers >= max_transfers:
            continue
        for walk in transfer_map.get(state.stop, []):
            duration = max(0, walk.walk_seconds) + max(0, walk.buffer_seconds)
            end = state.at + timedelta(seconds=duration)
            legs = list(state.legs)
            if duration:
                legs.append(Leg("walk", walk.from_stop, walk.to_stop, state.at, end))
            # If a route departure existed inside the transfer walk/buffer window, record
            # the missed connection and its incremental wait until the next departure.
            departures = sorted(c.departure for c in conns if c.origin == walk.to_stop)
            # A departure can be missed while riding the incoming bus or walking.
            missed_departures = [d for d in departures
                                 if state.last_departure is not None
                                 and state.last_departure < d < end]
            missed = len(missed_departures)
            extra = 0
            if missed:
                next_departure = next((d for d in departures if d >= end), None)
                if next_departure:
                    extra = int((next_departure - missed_departures[-1]).total_seconds())
            next_state = _State(walk.to_stop, end, legs, state.transfers,
                                state.missed + missed, state.extra_wait + extra, state.last_route,
                                state.last_departure)
            serial += 1
            heapq.heappush(queue, (next_state.at, serial, next_state))
    return None


@dataclass(frozen=True)
class StaticEdge:
    origin: str
    destination: str
    seconds: int
    kind: str
    route: str = ""
    distance_m: float = 0.0
    direction: int = 0


@dataclass
class StaticJourney:
    edges: list[StaticEdge]
    total_seconds: int
    transfers: int


@dataclass(frozen=True)
class HeadwayWaitEstimate:
    direction: int
    start_time: str
    end_time: str
    min_headway_mins: float
    max_headway_mins: float
    min_wait_seconds: int
    expected_wait_seconds: int
    max_wait_seconds: int


@dataclass(frozen=True)
class LiveETA:
    arrival_at: datetime
    estimate_seconds: int
    update_time: datetime
    plate_numb: str | None = None
    projected_from_stop: str | None = None


@dataclass(frozen=True)
class LivePathEstimate:
    arrival_at: datetime
    moving_seconds: int
    walking_seconds: int
    wait_min_seconds: int
    wait_expected_seconds: int
    wait_max_seconds: int
    missed_connections: int
    leg_details: tuple[dict, ...]


def find_live_etas(rows: Iterable[dict], stop_uid: str, direction: int,
                   fetched_at: datetime, *, route_uid: str | None = None,
                   stale_after_seconds: int = 300) -> list[LiveETA]:
    """Return every fresh, usable vehicle ETA for one directed route stop."""
    matches: dict[tuple[str, datetime], LiveETA] = {}
    for row in rows:
        if not isinstance(row, dict) or str(row.get("StopUID") or "") != stop_uid:
            continue
        if route_uid and str(row.get("RouteUID") or "") != route_uid:
            continue
        try:
            if int(row.get("Direction")) != direction:
                continue
            if int(row.get("StopStatus", 0)) != 0:
                continue
            estimate = int(row.get("EstimateTime"))
        except (TypeError, ValueError):
            continue
        if estimate < 0:
            continue
        updated = fetched_at
        raw_update = row.get("DataTime") or row.get("UpdateTime") or row.get("SrcUpdateTime")
        if raw_update:
            try:
                updated = datetime.fromisoformat(str(raw_update))
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=fetched_at.tzinfo)
            except ValueError:
                continue
        if abs((fetched_at - updated).total_seconds()) > stale_after_seconds:
            continue
        arrival = updated + timedelta(seconds=estimate)
        plate = str(row.get("PlateNumb") or "")
        projected_from = str(row.get("_ProjectedFromStop") or "")
        matches[(plate, arrival)] = LiveETA(
            arrival, estimate, updated, plate or None, projected_from or None,
        )
    return sorted(matches.values(), key=lambda item: item.arrival_at)


def find_live_eta(rows: Iterable[dict], stop_uid: str, direction: int,
                  fetched_at: datetime, *, route_uid: str | None = None,
                  stale_after_seconds: int = 300) -> LiveETA | None:
    """Return the soonest usable ETA; use find_live_etas when later vehicles matter."""
    matches = find_live_etas(rows, stop_uid, direction, fetched_at,
                             route_uid=route_uid,
                             stale_after_seconds=stale_after_seconds)
    return matches[0] if matches else None


def wait_for_bus_after_missed(first_bus_at: datetime, arrival_at: datetime,
                              min_headway_mins: float,
                              max_headway_mins: float) -> tuple[int, int, int]:
    """Return min/expected/max wait after a live-ETA bus is already missed."""
    if arrival_at <= first_bus_at:
        return (0, 0, 0)

    def residual(headway_mins: float) -> int:
        headway = max(1, round(headway_mins * 60))
        delta = (arrival_at - first_bus_at).total_seconds()
        departures_missed = int(delta // headway) + 1
        next_departure = first_bus_at + timedelta(seconds=departures_missed * headway)
        return max(0, round((next_departure - arrival_at).total_seconds()))

    low = residual(max_headway_mins)
    expected = residual((min_headway_mins + max_headway_mins) / 2)
    high = residual(min_headway_mins)
    return min(low, high), expected, max(low, high)


def _wait_from_live_etas(etas: list[LiveETA], at: datetime,
                         periods: list[HeadwayWaitEstimate], *,
                         allow_recent_arrival: bool) -> tuple[int, int, int, str, int, LiveETA | None] | None:
    """Select the next vehicle after arrival, accounting for already missed ETAs."""
    past = [eta for eta in etas if eta.arrival_at < at]
    upcoming = [eta for eta in etas if eta.arrival_at >= at]
    if upcoming:
        chosen = upcoming[0]
        missed = len(past)
        if allow_recent_arrival and missed == len(etas) and at - etas[-1].arrival_at <= timedelta(seconds=60):
            return 0, 0, 0, "live_eta_arriving", 0, etas[-1]
        seconds = max(0, round((chosen.arrival_at - at).total_seconds()))
        if chosen.projected_from_stop:
            source = "missed_then_upstream_projected_eta" if missed else "upstream_projected_eta"
        else:
            source = "missed_then_live_eta" if missed else "live_eta"
        return seconds, seconds, seconds, source, missed, chosen
    if allow_recent_arrival and etas and at - etas[-1].arrival_at <= timedelta(seconds=60):
        return 0, 0, 0, "live_eta_arriving", 0, etas[-1]
    if periods:
        period = periods[0]
        if etas:
            low, expected, high = wait_for_bus_after_missed(
                etas[-1].arrival_at, at,
                period.min_headway_mins, period.max_headway_mins,
            )
            return low, expected, high, "missed_then_headway", len(etas), None
        return (period.min_wait_seconds, period.expected_wait_seconds,
                period.max_wait_seconds, "headway_fallback", 0, None)
    return None


def evaluate_live_path(legs: list[dict], ride_seconds: list[int],
                       walk_before_leg: list[int],
                       eta_by_route: dict[str, tuple[list[dict], datetime]],
                       schedule_by_route: dict[str, list[dict]],
                       start_at: datetime) -> LivePathEstimate | None:
    """Evaluate a directed path with all current vehicle ETAs and headway fallback."""
    if not legs or len(ride_seconds) != len(legs) or len(walk_before_leg) != len(legs):
        return None
    at = start_at
    moving = walking = wait_min = wait_expected = wait_max = missed = 0
    details: list[dict] = []
    for index, leg in enumerate(legs):
        walk = max(0, int(walk_before_leg[index]))
        at += timedelta(seconds=walk)
        walking += walk
        route = str(leg["route_name"])
        direction = int(leg["direction"])
        board_uid = str(leg["board_stop_uid"])
        snapshot = eta_by_route.get(route)
        etas = find_live_etas(snapshot[0], board_uid, direction, snapshot[1],
                              route_uid=leg.get("route_uid")) if snapshot else []
        periods = estimate_headway_wait(schedule_by_route.get(route, []), at, direction=direction)
        wait = _wait_from_live_etas(etas, at, periods, allow_recent_arrival=(index == 0))
        if wait is None:
            return None
        low, expected, high, wait_source, missed_this, selected_eta = wait
        reached_stop_at = at
        board_at = at + timedelta(seconds=expected)
        wait_min += low
        wait_expected += expected
        wait_max += high
        missed += int(index > 0 and missed_this > 0)
        at += timedelta(seconds=expected)
        ride = max(0, int(ride_seconds[index]))
        moving += ride
        details.append({
            "route_name": route,
            "board_stop": leg.get("board_stop", board_uid),
            "alight_stop": leg.get("alight_stop", leg.get("alight_stop_uid", "")),
            "wait_min_seconds": low,
            "wait_expected_seconds": expected,
            "wait_max_seconds": high,
            "wait_source": wait_source,
            "ride_seconds": ride,
            "walk_before_seconds": walk,
            "missed_connection": missed_this > 0,
            "missed_buses": missed_this,
            "live_etas": tuple(etas),
            "selected_eta": selected_eta,
            "reached_stop_at": reached_stop_at,
            "board_at": board_at,
            "alight_at": board_at + timedelta(seconds=ride),
        })
        at += timedelta(seconds=ride)
    return LivePathEstimate(at, moving, walking, wait_min, wait_expected, wait_max,
                            missed, tuple(details))


def first_missing_live_wait(legs: list[dict], ride_seconds: list[int],
                            walk_before_leg: list[int],
                            eta_by_route: dict[str, tuple[list[dict], datetime]],
                            schedule_by_route: dict[str, list[dict]],
                            start_at: datetime) -> tuple[str, str] | None:
    """Identify the first exact route/stop where ETA and headway cannot estimate wait."""
    detail = first_missing_live_wait_detail(
        legs, ride_seconds, walk_before_leg, eta_by_route, schedule_by_route, start_at,
    )
    return (detail["route"], detail["stop"]) if detail else None


def first_missing_live_wait_detail(legs: list[dict], ride_seconds: list[int],
                                   walk_before_leg: list[int],
                                   eta_by_route: dict[str, tuple[list[dict], datetime]],
                                   schedule_by_route: dict[str, list[dict]],
                                   start_at: datetime) -> dict | None:
    """Explain the first boarding point whose future wait cannot be predicted."""
    if not legs or len(ride_seconds) != len(legs) or len(walk_before_leg) != len(legs):
        return None
    at = start_at
    for index, leg in enumerate(legs):
        walk = max(0, int(walk_before_leg[index]))
        at += timedelta(seconds=walk)
        route = str(leg["route_name"])
        direction = int(leg["direction"])
        board_uid = str(leg["board_stop_uid"])
        snapshot = eta_by_route.get(route)
        etas = find_live_etas(snapshot[0], board_uid, direction, snapshot[1],
                              route_uid=leg.get("route_uid")) if snapshot else []
        periods = estimate_headway_wait(schedule_by_route.get(route, []), at, direction=direction)
        wait = _wait_from_live_etas(etas, at, periods, allow_recent_arrival=(index == 0))
        if wait is None:
            return {
                "route": route,
                "stop": str(leg.get("board_stop", board_uid)),
                "reached_at": at,
                "walk_seconds": walk,
                "etas": tuple(etas),
                "has_headway": bool(periods),
                "is_transfer": index > 0,
            }
        at += timedelta(seconds=wait[1] + max(0, int(ride_seconds[index])))
    return None


def _clock_minutes(value: str) -> int | None:
    try:
        hours, minutes = value.split(":", 1)
        return int(hours) * 60 + int(minutes[:2])
    except (AttributeError, TypeError, ValueError):
        return None


def estimate_headway_wait(schedule_rows: Iterable[dict], at: datetime,
                          *, direction: int | None = None) -> list[HeadwayWaitEstimate]:
    """Estimate random-arrival wait from TDX frequency windows active at ``at``.

    Given a headway range, the wait range is half the min/max headway. The
    expected value assumes arrivals are independent of a regular service pattern.
    It is an expectation, not the exact departure time of the next bus.
    """
    day_name = at.strftime("%A")
    at_minutes = at.hour * 60 + at.minute
    estimates: list[HeadwayWaitEstimate] = []
    for route_row in schedule_rows:
        if not isinstance(route_row, dict):
            continue
        try:
            row_direction = int(route_row.get("Direction"))
        except (TypeError, ValueError):
            continue
        if direction is not None and row_direction != direction:
            continue
        matches = []
        for period in route_row.get("Frequencys", []):
            if not isinstance(period, dict):
                continue
            service_day = period.get("ServiceDay") or {}
            if not service_day.get(day_name):
                continue
            start = _clock_minutes(period.get("StartTime"))
            end = _clock_minutes(period.get("EndTime"))
            if start is None or end is None or not start <= at_minutes < end:
                continue
            try:
                minimum = float(period["MinHeadwayMins"])
                maximum = float(period["MaxHeadwayMins"])
            except (KeyError, TypeError, ValueError):
                continue
            if minimum < 0 or maximum < minimum:
                continue
            matches.append((start, end, minimum, maximum))
        if not matches:
            continue
        # If source periods overlap, prefer the narrowest matching window.
        start, end, minimum, maximum = min(matches, key=lambda item: item[1] - item[0])
        estimates.append(HeadwayWaitEstimate(
            direction=row_direction,
            start_time=f"{start // 60:02d}:{start % 60:02d}",
            end_time=f"{end // 60:02d}:{end % 60:02d}",
            min_headway_mins=minimum,
            max_headway_mins=maximum,
            min_wait_seconds=round(minimum * 30),
            expected_wait_seconds=round((minimum + maximum) * 15),
            max_wait_seconds=round(maximum * 30),
        ))
    return estimates


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in meters."""
    radius = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def static_dijkstra(origin_uids: Iterable[str], destination_uids: Iterable[str],
                    edges: Iterable[StaticEdge], *, max_transfers: int = 3) -> StaticJourney | None:
    """Find the least-time path on a directed static graph.

    Edge costs are seconds. Route changes count as transfers; walking links do not
    replace the previous bus route, so a walking connection between platforms is
    represented explicitly without losing transfer accounting.
    """
    adjacency: dict[str, list[StaticEdge]] = {}
    for edge in edges:
        if edge.seconds < 0:
            continue
        adjacency.setdefault(edge.origin, []).append(edge)
    targets = set(destination_uids)
    if not targets:
        return None
    queue: list[tuple[int, int, str, str, int, tuple[StaticEdge, ...]]] = []
    serial = 0
    for origin in dict.fromkeys(origin_uids):
        heapq.heappush(queue, (0, serial, origin, "", 0, ()))
        serial += 1
    best: dict[tuple[str, str, int], int] = {}
    while queue:
        cost, _, stop, last_route, transfers, path = heapq.heappop(queue)
        state = (stop, last_route, transfers)
        if best.get(state, cost) < cost:
            continue
        if stop in targets:
            return StaticJourney(list(path), cost, transfers)
        for edge in adjacency.get(stop, ()):
            next_route = last_route
            next_transfers = transfers
            if edge.kind == "bus":
                if last_route and edge.route != last_route:
                    next_transfers += 1
                if next_transfers > max_transfers:
                    continue
                next_route = edge.route
            next_cost = cost + edge.seconds
            next_state = (edge.destination, next_route, next_transfers)
            if next_cost >= best.get(next_state, math.inf):
                continue
            best[next_state] = next_cost
            heapq.heappush(queue, (next_cost, serial, edge.destination, next_route,
                                   next_transfers, path + (edge,)))
            serial += 1
    return None
