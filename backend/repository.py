"""SQLite storage for normalized Taipei bus route and stop data."""

from __future__ import annotations

import sqlite3
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_DB_PATH = Path("data") / "bus_optimizer.sqlite3"


def _localized(value: Any, language: str = "Zh_tw") -> str:
    if isinstance(value, dict):
        return str(value.get(language) or value.get("En") or "")
    return str(value or "")


def _position(value: Any) -> tuple[float | None, float | None]:
    if not isinstance(value, dict):
        return None, None
    try:
        lon = float(value["PositionLon"]) if value.get("PositionLon") is not None else None
        lat = float(value["PositionLat"]) if value.get("PositionLat") is not None else None
        return lon, lat
    except (TypeError, ValueError):
        return None, None


class BusRepository:
    def __init__(self, path: str | Path = DEFAULT_DB_PATH):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def _connection(self):
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._connection() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS routes (
                    route_uid TEXT PRIMARY KEY,
                    route_id TEXT NOT NULL,
                    name_zh TEXT NOT NULL,
                    name_en TEXT NOT NULL DEFAULT '',
                    departure_zh TEXT NOT NULL DEFAULT '',
                    destination_zh TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_routes_name ON routes(name_zh);

                CREATE TABLE IF NOT EXISTS stops (
                    stop_uid TEXT PRIMARY KEY,
                    stop_id TEXT NOT NULL DEFAULT '',
                    name_zh TEXT NOT NULL,
                    name_en TEXT NOT NULL DEFAULT '',
                    station_id TEXT NOT NULL DEFAULT '',
                    longitude REAL,
                    latitude REAL,
                    address TEXT NOT NULL DEFAULT '',
                    bearing TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_stops_name ON stops(name_zh);

                CREATE TABLE IF NOT EXISTS route_directions (
                    subroute_uid TEXT NOT NULL,
                    direction INTEGER NOT NULL,
                    route_uid TEXT NOT NULL,
                    route_id TEXT NOT NULL DEFAULT '',
                    subroute_id TEXT NOT NULL DEFAULT '',
                    route_name TEXT NOT NULL DEFAULT '',
                    subroute_name TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (subroute_uid, direction)
                );
                CREATE INDEX IF NOT EXISTS idx_direction_route_name ON route_directions(route_name);

                CREATE TABLE IF NOT EXISTS route_stops (
                    subroute_uid TEXT NOT NULL,
                    direction INTEGER NOT NULL,
                    stop_sequence INTEGER NOT NULL,
                    stop_uid TEXT NOT NULL DEFAULT '',
                    stop_id TEXT NOT NULL DEFAULT '',
                    stop_name TEXT NOT NULL DEFAULT '',
                    longitude REAL,
                    latitude REAL,
                    PRIMARY KEY (subroute_uid, direction, stop_sequence)
                );
                CREATE INDEX IF NOT EXISTS idx_route_stops_stop_uid ON route_stops(stop_uid);

                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS schedule_cache (
                    route_name TEXT PRIMARY KEY,
                    fetched_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
            """)

    def save_schedule(self, route_name: str, payload: Any) -> int:
        """Cache the unmodified TDX schedule response for one route."""
        rows = payload if isinstance(payload, list) else [payload]
        if not rows or not all(isinstance(row, dict) and row for row in rows):
            raise ValueError("TDX Schedule 回傳格式不是預期的 JSON 物件或陣列；未更新快取。")
        fetched_at = datetime.now(timezone.utc).isoformat()
        serialized = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
        with self._connection() as conn:
            conn.execute("""
                INSERT INTO schedule_cache(route_name, fetched_at, payload_json)
                VALUES (?, ?, ?)
                ON CONFLICT(route_name) DO UPDATE SET
                    fetched_at=excluded.fetched_at, payload_json=excluded.payload_json
            """, (route_name, fetched_at, serialized))
        return len(rows)

    def get_schedule(self, route_name: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute("""
                SELECT route_name, fetched_at, payload_json
                FROM schedule_cache WHERE route_name = ?
            """, (route_name,)).fetchone()
        if row is None:
            return None
        return {"route_name": row["route_name"], "fetched_at": row["fetched_at"],
                "rows": json.loads(row["payload_json"])}

    @staticmethod
    def _require_rows(name: str, rows: Any) -> list[dict[str, Any]]:
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"TDX {name} 回傳空資料或格式不是陣列；為避免清掉舊快取，取消同步")
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError(f"TDX {name} 含有非物件資料；取消同步")
        return rows

    def replace_static_snapshot(self, routes: Any, route_patterns: Any,
                                stops: Any, *, city: str = "Taipei") -> dict[str, int]:
        """Atomically replace static data. Empty/invalid responses never erase the cache."""
        routes = self._require_rows("Route", routes)
        route_patterns = self._require_rows("StopOfRoute", route_patterns)
        stops = self._require_rows("Stop", stops)
        stop_lookup = {
            str(row.get("StopUID")): row for row in stops if row.get("StopUID")
        }
        if not stop_lookup:
            raise ValueError("TDX Stop 沒有 StopUID；取消同步")

        with self._connection() as conn:
            conn.execute("DELETE FROM route_stops")
            conn.execute("DELETE FROM route_directions")
            conn.execute("DELETE FROM routes")
            conn.execute("DELETE FROM stops")

            conn.executemany("""
                INSERT INTO routes
                (route_uid, route_id, name_zh, name_en, departure_zh, destination_zh, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, [(
                str(row.get("RouteUID") or row.get("RouteID") or ""),
                str(row.get("RouteID") or ""),
                _localized(row.get("RouteName")),
                _localized(row.get("RouteName"), "En"),
                _localized(row.get("DepartureStopNameZh")),
                _localized(row.get("DestinationStopNameZh")),
                str(row.get("UpdateTime") or ""),
            ) for row in routes if row.get("RouteUID") or row.get("RouteID")])

            conn.executemany("""
                INSERT INTO stops
                (stop_uid, stop_id, name_zh, name_en, station_id, longitude, latitude, address, bearing)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, [(
                str(row.get("StopUID")), str(row.get("StopID") or ""),
                _localized(row.get("StopName")), _localized(row.get("StopName"), "En"),
                str(row.get("StationID") or ""), *_position(row.get("StopPosition")),
                str(row.get("StopAddress") or ""), str(row.get("Bearing") or ""),
            ) for row in stops if row.get("StopUID")])

            direction_rows: dict[tuple[str, int], tuple[Any, ...]] = {}
            route_stop_rows: dict[tuple[str, int, int], tuple[Any, ...]] = {}
            for pattern in route_patterns:
                route_uid = str(pattern.get("RouteUID") or "")
                route_id = str(pattern.get("RouteID") or "")
                subroute_uid = str(pattern.get("SubRouteUID") or route_uid)
                if not route_uid or not subroute_uid or pattern.get("Direction") is None:
                    continue
                direction = int(pattern["Direction"])
                direction_key = (subroute_uid, direction)
                direction_rows[direction_key] = (
                    subroute_uid, direction, route_uid, route_id,
                    str(pattern.get("SubRouteID") or ""),
                    _localized(pattern.get("RouteName")),
                    _localized(pattern.get("SubRouteName")),
                    str(pattern.get("UpdateTime") or ""),
                )
                pattern_stops = pattern.get("Stops") or []
                if not isinstance(pattern_stops, list):
                    continue
                for fallback_sequence, route_stop in enumerate(pattern_stops, start=1):
                    if not isinstance(route_stop, dict):
                        continue
                    stop_uid = str(route_stop.get("StopUID") or "")
                    stop_id = str(route_stop.get("StopID") or "")
                    if not stop_uid and not stop_id:
                        continue
                    try:
                        sequence = int(route_stop.get("StopSequence", fallback_sequence))
                    except (TypeError, ValueError):
                        sequence = fallback_sequence
                    master_stop = stop_lookup.get(stop_uid, {})
                    route_stop_name = _localized(route_stop.get("StopName"))
                    lon, lat = _position(route_stop.get("StopPosition"))
                    if lon is None or lat is None:
                        lon, lat = _position(master_stop.get("StopPosition"))
                    key = (subroute_uid, direction, sequence)
                    route_stop_rows[key] = (
                        subroute_uid, direction, sequence, stop_uid, stop_id,
                        route_stop_name or _localized(master_stop.get("StopName")), lon, lat,
                    )

            conn.executemany("""
                INSERT INTO route_directions
                (subroute_uid, direction, route_uid, route_id, subroute_id,
                 route_name, subroute_name, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, list(direction_rows.values()))
            conn.executemany("""
                INSERT INTO route_stops
                (subroute_uid, direction, stop_sequence, stop_uid, stop_id,
                 stop_name, longitude, latitude)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, list(route_stop_rows.values()))
            conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
                         (f"{city}_static_synced_at", datetime.now(timezone.utc).isoformat()))

            if not direction_rows or not route_stop_rows:
                raise ValueError("TDX 路線站序沒有可用方向或站點；已取消同步")

        return {
            "routes": len(routes), "directions": len(direction_rows),
            "route_stops": len(route_stop_rows), "stops": len(stop_lookup),
        }

    def summary(self) -> dict[str, str | int]:
        with self._connection() as conn:
            counts = {
                table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in ("routes", "route_directions", "route_stops", "stops")
            }
            synced = conn.execute(
                "SELECT value FROM metadata WHERE key = 'Taipei_static_synced_at'"
            ).fetchone()
        counts["last_synced_at"] = synced[0] if synced else "尚未同步"
        return counts

    def search_stops(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        query = query.strip()
        if not query:
            return []
        variants = [query]
        if "台" in query:
            variants.append(query.replace("台", "臺"))
        if "臺" in query:
            variants.append(query.replace("臺", "台"))
        variants = list(dict.fromkeys(variants))
        needles = []
        for variant in variants:
            escaped = variant.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            needles.append(f"%{escaped}%")
        conditions = " OR ".join(
            "(name_zh LIKE ? ESCAPE '\\' OR name_en LIKE ? ESCAPE '\\')"
            for _ in variants
        )
        order_exact = " ".join("WHEN name_zh = ? THEN 0" if index == 0 else "WHEN name_zh = ? THEN 1"
                               for index, _ in enumerate(variants))
        params: list[Any] = []
        for needle in needles:
            params.extend((needle, needle))
        params.extend(variants)
        params.append(max(1, min(limit, 100)))
        with self._connection() as conn:
            rows = conn.execute(f"""
                SELECT stop_uid, stop_id, name_zh, name_en, station_id,
                       longitude, latitude, address, bearing
                FROM stops
                WHERE {conditions}
                ORDER BY CASE {order_exact} ELSE 2 END, name_zh, stop_id
                LIMIT ?
            """, params).fetchall()
        return [dict(row) for row in rows]

    def map_stops(self) -> list[dict[str, Any]]:
        """Return one map point per station ID and physical coordinate.

        TDX contains multiple route-bound StopUID records for one physical pole.
        Grouping by station ID and coordinates avoids drawing those records as
        overlapping markers while keeping opposite-side poles separate.
        """
        with self._connection() as conn:
            rows = conn.execute("""
                SELECT MIN(stop_uid) AS stop_uid,
                       GROUP_CONCAT(stop_uid, ',') AS source_stop_uids,
                       MIN(name_zh) AS name_zh,
                       MIN(station_id) AS station_id,
                       ROUND(AVG(longitude), 6) AS longitude,
                       ROUND(AVG(latitude), 6) AS latitude,
                       COUNT(*) AS source_record_count
                FROM stops
                WHERE latitude IS NOT NULL AND longitude IS NOT NULL
                GROUP BY CASE WHEN station_id IS NULL OR station_id = ''
                              THEN 'coordinate-only' ELSE station_id END,
                         ROUND(latitude, 5), ROUND(longitude, 5)
                ORDER BY MIN(name_zh), MIN(stop_uid)
            """).fetchall()
        return [dict(row) for row in rows]

    def stop_names(self) -> list[str]:
        """Return distinct local stop names, including stops without coordinates."""
        with self._connection() as conn:
            rows = conn.execute("""
                SELECT DISTINCT name_zh
                FROM stops
                WHERE TRIM(COALESCE(name_zh, '')) <> ''
                ORDER BY name_zh
            """).fetchall()
        return [str(row["name_zh"]) for row in rows]

    def route_directions(self, route_name: str) -> list[dict[str, Any]]:
        with self._connection() as conn:
            patterns = conn.execute("""
                SELECT d.subroute_uid, d.direction, d.route_uid, d.route_id,
                       d.subroute_id, d.route_name, d.subroute_name
                FROM route_directions d
                WHERE d.route_name = ? OR d.subroute_name = ? OR d.route_id = ? OR d.subroute_id = ?
                ORDER BY d.direction, d.subroute_uid
            """, (route_name, route_name, route_name, route_name)).fetchall()
            results = []
            for pattern in patterns:
                stops = conn.execute("""
                    SELECT rs.stop_sequence, rs.stop_uid, rs.stop_id,
                           COALESCE(NULLIF(rs.stop_name, ''), s.name_zh, '') AS stop_name,
                           COALESCE(rs.longitude, s.longitude) AS longitude,
                           COALESCE(rs.latitude, s.latitude) AS latitude
                    FROM route_stops rs
                    LEFT JOIN stops s ON s.stop_uid = rs.stop_uid
                    WHERE rs.subroute_uid = ? AND rs.direction = ?
                    ORDER BY rs.stop_sequence
                """, (pattern["subroute_uid"], pattern["direction"])).fetchall()
                results.append({**dict(pattern), "stops": [dict(stop) for stop in stops]})
        return results

    def static_graph(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return directed bus segments and stop coordinates for static routing."""
        with self._connection() as conn:
            rows = conn.execute("""
                SELECT rs.subroute_uid, rs.direction, d.route_name, rs.stop_sequence,
                       rs.stop_uid, rs.stop_name,
                       COALESCE(rs.longitude, s.longitude) AS longitude,
                       COALESCE(rs.latitude, s.latitude) AS latitude,
                       s.station_id
                FROM route_stops rs
                JOIN route_directions d
                  ON d.subroute_uid = rs.subroute_uid AND d.direction = rs.direction
                LEFT JOIN stops s ON s.stop_uid = rs.stop_uid
                WHERE rs.stop_uid <> ''
                ORDER BY rs.subroute_uid, rs.direction, rs.stop_sequence
            """).fetchall()
        nodes: dict[str, dict[str, Any]] = {}
        segments: list[dict[str, Any]] = []
        previous_key = None
        previous = None
        for row in rows:
            item = dict(row)
            uid = item["stop_uid"]
            if uid:
                nodes.setdefault(uid, {key: item[key] for key in
                    ("stop_uid", "stop_name", "longitude", "latitude", "station_id")})
            key = (item["subroute_uid"], item["direction"])
            if previous_key == key and previous is not None:
                segments.append({"origin": previous["stop_uid"], "destination": uid,
                                 "route": item["route_name"],
                                 "subroute_uid": item["subroute_uid"],
                                 "direction": item["direction"]})
            previous_key, previous = key, item
        return list(nodes.values()), segments

    def find_static_candidates(self, origin_query: str, destination_query: str,
                               *, max_transfers: int = 1, limit: int = 10) -> list[dict[str, Any]]:
        """Find topology-only direct/transfer options; this does not estimate travel time."""
        origins = self.search_stops(origin_query, limit=50)
        destinations = self.search_stops(destination_query, limit=50)
        origin_uids = {row["stop_uid"] for row in origins}
        destination_uids = {row["stop_uid"] for row in destinations}
        if not origin_uids or not destination_uids:
            return []

        with self._connection() as conn:
            rows = conn.execute("""
                SELECT d.subroute_uid, d.direction, d.route_uid, d.route_id,
                       d.route_name, d.subroute_name, rs.stop_sequence,
                       rs.stop_uid, rs.stop_name, s.station_id
                FROM route_directions d
                JOIN route_stops rs
                  ON rs.subroute_uid = d.subroute_uid AND rs.direction = d.direction
                LEFT JOIN stops s ON s.stop_uid = rs.stop_uid
                ORDER BY d.subroute_uid, d.direction, rs.stop_sequence
            """).fetchall()

        patterns: dict[tuple[str, int], dict[str, Any]] = {}
        for row in rows:
            key = (row["subroute_uid"], row["direction"])
            pattern = patterns.setdefault(key, {
                "subroute_uid": row["subroute_uid"],
                "route_uid": row["route_uid"], "route_id": row["route_id"],
                "route_name": row["route_name"], "subroute_name": row["subroute_name"],
                "stops": [],
            })
            pattern["stops"].append({
                "sequence": row["stop_sequence"], "stop_uid": row["stop_uid"],
                "stop_name": row["stop_name"], "station_id": row["station_id"] or "",
            })

        destination_positions: dict[tuple[str, int], list[int]] = {}
        boardings_by_station: dict[str, list[tuple[tuple[str, int], int]]] = {}
        for key, pattern in patterns.items():
            stops = pattern["stops"]
            destination_positions[key] = [i for i, stop in enumerate(stops)
                                           if stop["stop_uid"] in destination_uids]
            for index, stop in enumerate(stops):
                if stop["station_id"]:
                    boardings_by_station.setdefault(stop["station_id"], []).append((key, index))

        candidates: dict[tuple[Any, ...], dict[str, Any]] = {}
        for first_key, first in patterns.items():
            first_stops = first["stops"]
            origin_positions = [i for i, stop in enumerate(first_stops)
                                if stop["stop_uid"] in origin_uids]
            for origin_index in origin_positions:
                origin_stop = first_stops[origin_index]
                for destination_index in destination_positions[first_key]:
                    if destination_index <= origin_index:
                        continue
                    destination_stop = first_stops[destination_index]
                    leg = self._candidate_leg(first, first_stops, origin_index, destination_index, first_key[1])
                    key = (first_key, origin_stop["stop_uid"], destination_stop["stop_uid"])
                    candidates[key] = {"transfers": 0, "legs": [leg],
                                       "stop_count": destination_index - origin_index}

                if max_transfers < 1:
                    continue
                for transfer_index in range(origin_index + 1, len(first_stops)):
                    transfer_stop = first_stops[transfer_index]
                    station_id = transfer_stop["station_id"]
                    if not station_id:
                        continue
                    for second_key, board_index in boardings_by_station.get(station_id, []):
                        if second_key == first_key:
                            continue
                        second = patterns[second_key]
                        second_stops = second["stops"]
                        for destination_index in destination_positions[second_key]:
                            if destination_index <= board_index:
                                continue
                            board_stop = second_stops[board_index]
                            destination_stop = second_stops[destination_index]
                            leg1 = self._candidate_leg(first, first_stops, origin_index,
                                                       transfer_index, first_key[1])
                            leg2 = self._candidate_leg(second, second_stops, board_index,
                                                       destination_index, second_key[1])
                            candidate_key = (
                                first_key, origin_stop["stop_uid"], transfer_stop["stop_uid"],
                                second_key, board_stop["stop_uid"], destination_stop["stop_uid"],
                            )
                            candidates[candidate_key] = {
                                "transfers": 1, "legs": [leg1, leg2],
                                "transfer_station_id": station_id,
                                "transfer_arrival_stop": transfer_stop["stop_name"],
                                "transfer_boarding_stop": board_stop["stop_name"],
                                "stop_count": (transfer_index - origin_index)
                                              + (destination_index - board_index),
                            }

        # Collapse route-specific stop poles and repeated transfer platforms into
        # one representative per route sequence and endpoint station pair. This
        # keeps the top results diverse instead of filling them with duplicates.
        diverse: dict[tuple[Any, ...], dict[str, Any]] = {}
        for candidate in candidates.values():
            legs = candidate["legs"]
            first_leg, last_leg = legs[0], legs[-1]
            logical_key = (
                candidate["transfers"],
                tuple((leg["route_uid"], leg["route_name"], leg["direction"]) for leg in legs),
                first_leg["board_station_id"] or first_leg["board_stop_uid"],
                last_leg["alight_station_id"] or last_leg["alight_stop_uid"],
            )
            previous = diverse.get(logical_key)
            if previous is None or candidate["stop_count"] < previous["stop_count"]:
                diverse[logical_key] = candidate

        ordered = sorted(diverse.values(), key=lambda item: (
            item["transfers"], item["stop_count"],
            tuple(leg["route_name"] for leg in item["legs"]),
        ))
        return ordered[:max(1, min(limit, 50))]

    @staticmethod
    def _candidate_leg(pattern: dict[str, Any], stops: list[dict[str, Any]],
                       board_index: int, alight_index: int, direction: int) -> dict[str, Any]:
        return {
            "route_name": pattern["route_name"],
            "subroute_name": pattern["subroute_name"],
            "route_uid": pattern["route_uid"],
            "subroute_uid": pattern["subroute_uid"],
            "direction": direction,
            "board_stop": stops[board_index]["stop_name"],
            "board_stop_uid": stops[board_index]["stop_uid"],
            "alight_stop": stops[alight_index]["stop_name"],
            "alight_stop_uid": stops[alight_index]["stop_uid"],
            "board_station_id": stops[board_index]["station_id"],
            "alight_station_id": stops[alight_index]["station_id"],
            "stops": alight_index - board_index,
        }
