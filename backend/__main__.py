from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import quote

from .planner import (Connection, StaticEdge, Transfer, earliest_journey,
                      estimate_headway_wait, evaluate_live_path, first_missing_live_wait,
                      first_missing_live_wait_detail,
                      find_live_eta, find_live_etas, haversine_m,
                      static_dijkstra, wait_for_bus_after_missed)
from .repository import BusRepository
from .sync import sync_static_data
from .tdx import TDXClient


LIVE_STATIC_EXTRA_FACTOR = 0.35
LIVE_STATIC_MIN_EXTRA_SECONDS = 5 * 60


def run_check() -> int:
    client = TDXClient()
    if not client.configured:
        print("尚未設定 TDX 憑證。請設定 TDX_CLIENT_ID、TDX_CLIENT_SECRET 後再執行。")
        print("本次未送出任何 API 請求。可先執行: python -m backend demo")
        return 2
    results = client.probe()
    print("TDX 臺北市公車資料可用性檢查")
    for result in results:
        print(f"\n[{result.status}] {result.name}: /{result.path}")
        if result.count is not None:
            print(f"  回傳筆數: {result.count}")
            print(f"  樣本欄位: {', '.join(result.sample_keys or [])}")
            print(f"  樣本內容: {result.sample}")
        elif result.detail:
            print(f"  說明: {result.detail}")
    okay = sum(r.status == "OK" for r in results)
    attempted = len(results)
    total = 7
    if attempted < total:
        print(f"\n收到 HTTP 429，已停止後續請求以避免繼續消耗額度（本次檢查 {attempted}/{total} 個端點）。")
    else:
        print(f"\n結果: {okay}/{attempted} 項端點成功。")
    return 0 if okay == attempted else 1


def run_demo() -> int:
    start = datetime(2026, 12, 11, 8, 0, 0)
    # First bus reaches transfer stop after the 08:12 departure; planner must wait for 08:32.
    connections = [
        Connection("208", "A", "B", start + timedelta(minutes=2), start + timedelta(minutes=14)),
        Connection("251", "B2", "C", start + timedelta(minutes=12), start + timedelta(minutes=25)),
        Connection("251", "B2", "C", start + timedelta(minutes=32), start + timedelta(minutes=45)),
    ]
    result = earliest_journey("A", "C", start, connections,
                              [Transfer("B", "B2", walk_seconds=60, buffer_seconds=60)])
    if result is None:
        print("找不到可行路線")
        return 1
    print("Bus Journey Optimizer — 轉乘失敗重算示範")
    print("起點 A，終點 C，出發 08:00")
    for leg in result.legs:
        print(f"{leg.start:%H:%M}–{leg.end:%H:%M}  {leg.kind:4} {leg.route:>4}  {leg.origin} → {leg.destination} ({leg.seconds // 60} 分)")
    print(f"抵達時間: {result.arrival:%H:%M}")
    print(f"總旅行時間: {result.total_seconds // 60} 分鐘；候車: {result.waiting_seconds // 60} 分鐘")
    print(f"轉乘: {result.transfers} 次；錯過班次: {result.missed_departures} 班；錯過後額外等待: {result.extra_wait_seconds // 60} 分鐘")
    return 0


def run_sync() -> int:
    client = TDXClient()
    if not client.configured:
        print("尚未設定 TDX 憑證。請設定 TDX_CLIENT_ID、TDX_CLIENT_SECRET 後再執行。")
        return 2
    repository = BusRepository()
    print("同步臺北市靜態公車資料到 SQLite…")
    try:
        counts = sync_static_data(client, repository)
    except Exception as exc:
        print(f"同步失敗：{exc}")
        return 1
    print(f"路線 {counts['routes']:,} 筆；路線方向 {counts['directions']:,} 組；"
          f"路線站序 {counts['route_stops']:,} 筆；站牌 {counts['stops']:,} 筆")
    print(f"資料庫：{repository.path.resolve()}")
    return 0


def run_summary() -> int:
    summary = BusRepository().summary()
    if not summary["routes"]:
        print("本機尚無路線資料，請先執行 python -m backend sync")
        return 1
    print("本機臺北公車資料摘要")
    print(f"路線：{summary['routes']:,} 筆")
    print(f"路線方向：{summary['route_directions']:,} 組")
    print(f"路線站序：{summary['route_stops']:,} 筆")
    print(f"站牌：{summary['stops']:,} 筆")
    print(f"上次同步（UTC）：{summary['last_synced_at']}")
    return 0


def run_stop_search(query: str) -> int:
    matches = BusRepository().search_stops(query)
    if not matches:
        print(f"找不到「{query}」；請先同步資料，或改用較短的站名關鍵字。")
        return 1
    print(f"站牌搜尋「{query}」：{len(matches)} 筆")
    for stop in matches:
        point = "座標未知"
        if stop["latitude"] is not None and stop["longitude"] is not None:
            point = f"{stop['latitude']:.6f}, {stop['longitude']:.6f}"
        print(f"{stop['name_zh']}  StopUID={stop['stop_uid']}  StationID={stop['station_id']}  {point}")
    return 0


def run_route(route_name: str) -> int:
    directions = BusRepository().route_directions(route_name)
    if not directions:
        print(f"本機找不到路線「{route_name}」；請先執行 sync 或確認路線名稱。")
        return 1
    for item in directions:
        direction_name = "去程" if item["direction"] == 0 else "返程" if item["direction"] == 1 else str(item["direction"])
        print(f"\n{item['route_name']} {direction_name} — {item['subroute_name']} "
              f"(RouteUID={item['route_uid']}, SubRouteUID={item['subroute_uid']})")
        for stop in item["stops"]:
            print(f"{stop['stop_sequence']:>3}. {stop['stop_name']}  StopUID={stop['stop_uid']}")
    return 0


def run_candidates(origin_query: str, destination_query: str) -> int:
    repository = BusRepository()
    origin_matches = repository.search_stops(origin_query, limit=50)
    destination_matches = repository.search_stops(destination_query, limit=50)
    if not origin_matches or not destination_matches:
        print("找不到起點或終點站牌。請先同步資料，並使用 stops <站名> 確認可用站名。")
        return 1
    candidates = repository.find_static_candidates(origin_query, destination_query, limit=10)
    if not candidates:
        print("靜態站序中找不到直達或一段轉乘候選路線。")
        return 1
    print(f"靜態路線候選：{origin_query} → {destination_query}")
    print("排序依轉乘次數及路線站數；目前尚未估算候車、步行或抵達時間。")
    for index, candidate in enumerate(candidates, start=1):
        transfer_label = "直達" if candidate["transfers"] == 0 else "轉乘 1 次"
        print(f"\n{index}. {transfer_label}（約 {candidate['stop_count']} 個站間）")
        for leg_index, leg in enumerate(candidate["legs"], start=1):
            direction = "去程" if leg["direction"] == 0 else "返程" if leg["direction"] == 1 else str(leg["direction"])
            print(f"   搭 {leg['route_name']} {direction}：{leg['board_stop']} → {leg['alight_stop']} "
                  f"({leg['stops']} 站間)")
            if leg_index == 1 and candidate["transfers"]:
                print(f"   轉乘站位：{candidate['transfer_arrival_stop']} → "
                      f"{candidate['transfer_boarding_stop']} (StationID={candidate['transfer_station_id']})")
    return 0


def _build_static_graph(repository: BusRepository):
    nodes, segments = repository.static_graph()
    by_uid = {node["stop_uid"]: node for node in nodes}
    edges: list[StaticEdge] = []
    for segment in segments:
        a, b = by_uid.get(segment["origin"]), by_uid.get(segment["destination"])
        if not a or not b or None in (a["latitude"], a["longitude"], b["latitude"], b["longitude"]):
            continue
        distance = haversine_m(a["latitude"], a["longitude"], b["latitude"], b["longitude"])
        seconds = max(30, round(distance * 1.35 / (16_000 / 3_600)) + 15)
        edges.append(StaticEdge(segment["origin"], segment["destination"], seconds,
                                "bus", segment["route"], distance, segment["direction"]))
    buckets: dict[tuple[int, int], list[dict]] = {}
    for node in nodes:
        lat, lon = node["latitude"], node["longitude"]
        if lat is not None and lon is not None:
            buckets.setdefault((int(lat / 0.003), int(lon / 0.0035)), []).append(node)
    walk_pairs: set[tuple[str, str]] = set()
    for node in nodes:
        lat, lon = node["latitude"], node["longitude"]
        if lat is None or lon is None:
            continue
        y, x = int(lat / 0.003), int(lon / 0.0035)
        nearby = []
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for other in buckets.get((y + dy, x + dx), ()):
                    if other["stop_uid"] == node["stop_uid"]:
                        continue
                    distance = haversine_m(lat, lon, other["latitude"], other["longitude"])
                    if distance <= 350:
                        nearby.append((distance, other))
        for distance, other in sorted(nearby, key=lambda pair: pair[0])[:4]:
            pair = tuple(sorted((node["stop_uid"], other["stop_uid"])))
            if pair in walk_pairs:
                continue
            walk_pairs.add(pair)
            seconds = max(30, round(distance / 1.2))
            edges.extend((StaticEdge(pair[0], pair[1], seconds, "walk", distance_m=distance),
                          StaticEdge(pair[1], pair[0], seconds, "walk", distance_m=distance)))
    return by_uid, edges, walk_pairs


def _attach_candidate_route_patterns(repository: BusRepository, candidate: dict) -> dict:
    """Copy candidates and attach directed stop patterns for upstream ETA search."""
    prepared = {**candidate, "legs": [dict(leg) for leg in candidate["legs"]]}
    patterns_by_route: dict[str, list[dict]] = {}
    for leg in prepared["legs"]:
        route = str(leg["route_name"])
        if route not in patterns_by_route:
            route_directions = getattr(repository, "route_directions", None)
            patterns_by_route[route] = route_directions(route) if route_directions else []
        matches = [pattern for pattern in patterns_by_route[route]
                   if int(pattern["direction"]) == int(leg["direction"])
                   and (not leg.get("route_uid") or str(pattern["route_uid"]) == str(leg["route_uid"]))
                   and (not leg.get("subroute_uid") or str(pattern["subroute_uid"]) == str(leg["subroute_uid"]))]
        for pattern in matches:
            board_indexes = [index for index, stop in enumerate(pattern["stops"])
                             if str(stop.get("stop_uid") or "") == str(leg["board_stop_uid"])]
            alight_indexes = [index for index, stop in enumerate(pattern["stops"])
                              if str(stop.get("stop_uid") or "") == str(leg["alight_stop_uid"])]
            valid_indexes = [(board, alight) for board in board_indexes for alight in alight_indexes
                             if alight > board]
            if not valid_indexes:
                continue
            board_index, _ = valid_indexes[0]
            leg["_pattern_stops"] = pattern["stops"]
            leg["_board_pattern_index"] = board_index
            leg["_route_cycle_patterns"] = [
                item for item in patterns_by_route[route]
                if str(item.get("route_uid") or "") == str(pattern.get("route_uid") or "")
                and str(item.get("subroute_id") or "") == str(pattern.get("subroute_id") or "")
                and int(item["direction"]) in (0, 1)
            ]
            break
    return prepared


def _run_candidate_live_plan(origin_query: str, destination_query: str, *,
             route_filter: list[str] | None = None,
             via_filter: list[str] | None = None,
             limit: int = 3,
             complete_only: bool = False,
             json_output: bool = False) -> int:
    """Score candidates using one live ETA snapshot and static ride estimates."""
    repository = BusRepository()
    if not repository.search_stops(origin_query, limit=50):
        print("\u627e\u4e0d\u5230\u8d77\u9ede\u7ad9\u724c\uff1b\u8acb\u5148\u7528 stops \u78ba\u8a8d\u7ad9\u540d\u3002")
        return 1
    if not repository.search_stops(destination_query, limit=50):
        print("\u627e\u4e0d\u5230\u7d42\u9ede\u7ad9\u724c\uff1b\u8acb\u5148\u7528 stops \u78ba\u8a8d\u7ad9\u540d\u3002")
        return 1

    # Candidate generation remains delegated to the existing candidates logic.
    candidates = repository.find_static_candidates(
        origin_query, destination_query, max_transfers=1, limit=50,
    )
    route_filter = route_filter or []
    via_filter = via_filter or []
    if route_filter:
        candidates = [candidate for candidate in candidates
                      if [leg["route_name"] for leg in candidate["legs"]] == route_filter]
    if via_filter:
        def visits(candidate: dict, query: str) -> bool:
            needle = query.casefold()
            names = [candidate.get("transfer_arrival_stop", ""),
                     candidate.get("transfer_boarding_stop", "")]
            return any(needle in str(name).casefold() for name in names)
        candidates = [candidate for candidate in candidates
                      if all(visits(candidate, query) for query in via_filter)]
    if not candidates:
        print("\u5019\u9078\u4e2d\u6c92\u6709\u7b26\u5408\u6307\u5b9a\u8def\u7dda\uff0f\u8f49\u4e58\u7ad9\u7684\u8d70\u6cd5\uff1b\u53ef\u5148\u7528 candidates \u6aa2\u67e5\u53ef\u884c\u7d44\u5408\u3002")
        return 1

    by_uid, edges, _ = _build_static_graph(repository)
    prepared = [_attach_candidate_route_patterns(repository, candidate)
                for candidate in candidates]
    movement_options = []
    static_unavailable = 0
    for candidate in prepared:
        legs = candidate["legs"]
        rides = [_ride_seconds_for_candidate(leg, edges) for leg in legs]
        if any(seconds is None for seconds in rides):
            static_unavailable += 1
            continue
        walks = [0]
        for leg_index in range(1, len(legs)):
            walks.append(_walk_seconds_between_stops(
                by_uid.get(legs[leg_index - 1]["alight_stop_uid"]),
                by_uid.get(legs[leg_index]["board_stop_uid"]),
            ))
        movement_options.append((sum(rides) + sum(walks), candidate, rides, walks))
    if not movement_options:
        print("\u5019\u9078\u8def\u7dda\u90fd\u7f3a\u5c11\u53ef\u7528\u8def\u6bb5\u5ea7\u6a19\uff0c\u7121\u6cd5\u8a08\u7b97\u975c\u614b\u79fb\u52d5\u6642\u9593\u3002\u8acb\u5148\u91cd\u65b0\u540c\u6b65\u975c\u614b\u8cc7\u6599\u3002")
        return 1
    fastest_static = min(item[0] for item in movement_options)
    static_cutoff = fastest_static + max(
        LIVE_STATIC_MIN_EXTRA_SECONDS,
        round(fastest_static * LIVE_STATIC_EXTRA_FACTOR),
    )
    retained = [item for item in movement_options if item[0] <= static_cutoff]
    if not retained:
        retained = [min(movement_options, key=lambda item: item[0])]

    client = TDXClient()
    if not client.configured:
        print("live \u7684\u5373\u6642\u5019\u8eca\u4f30\u7b97\u9700\u8981 TDX_CLIENT_ID \u8207 TDX_CLIENT_SECRET\uff1b\u8acb\u8a2d\u5b9a\u74b0\u5883\u8b8a\u6578\u6216 .env\u3002")
        return 2
    try:
        payload = client.get("EstimatedTimeOfArrival/City/Taipei", max_429_retries=0)
    except HTTPError as exc:
        code = exc.code
        detail = exc.read().decode("utf-8", errors="replace")[:240]
        exc.close()
        print(f"TDX \u5373\u6642 ETA \u67e5\u8a62\u5931\u6557\uff08HTTP {code}\uff09\uff1a{detail or '\u7121\u932f\u8aa4\u8aaa\u660e'}")
        return 1
    except Exception as exc:
        print(f"TDX \u5373\u6642 ETA \u67e5\u8a62\u5931\u6557\uff1a{exc}")
        return 1

    fetched_at = datetime.now().astimezone()
    rows = payload if isinstance(payload, list) else [payload]
    eta_by_route = _index_citywide_eta(
        [row for row in rows if isinstance(row, dict)],
        [candidate for _, candidate, _, _ in retained], fetched_at,
    )
    start_at = datetime.now().astimezone()
    boarding_points = {
        (str(leg.get("route_uid") or ""), str(leg["board_stop_uid"]), int(leg["direction"]), str(leg["route_name"]))
        for _, candidate, _, _ in retained for leg in candidate["legs"]
    }
    eta_coverage = 0
    for route_uid, stop_uid, direction, route_name in boarding_points:
        snapshot = eta_by_route.get(route_name)
        if snapshot and find_live_eta(snapshot[0], stop_uid, direction, snapshot[1],
                                      route_uid=route_uid or None):
            eta_coverage += 1
    print(f"\u5019\u9078\u5373\u6642\u884c\u7a0b\uff1a{origin_query} \u2192 {destination_query}\uff1b\u51fa\u767c {start_at:%H:%M:%S}")
    print(f"\u5019\u9078 {len(candidates)} \u689d\uff1b\u975c\u614b\u9580\u6abb\u4fdd\u7559 {len(retained)}/{len(movement_options)} \u689d\uff1b"
          f"\u79fb\u52d5\u4e0b\u9650 {fastest_static // 60}\u5206{fastest_static % 60:02d}\u79d2\uff0c"
          f"\u622a\u6b62 {static_cutoff // 60}\u5206{static_cutoff % 60:02d}\u79d2\uff08\u6700\u5c11\u591a 5 \u5206\u6216 35%\uff09\u3002")
    if static_unavailable:
        print(f"{static_unavailable} \u689d\u5019\u9078\u56e0\u975c\u614b\u8def\u6bb5\u7121\u6cd5\u4f30\u6642\u800c\u7565\u904e\u3002")
    print(f"\u53ef\u7528 ETA \u7684\u4e0a\u8eca\u7ad9 {eta_coverage}/{len(boarding_points)} \u7d44\uff08\u4e00\u6b21\u53f0\u5317\u5168\u5e02\u6279\u6b21\uff09\u3002")
    print("\u53ea\u8a55\u4f30 candidates \u7522\u751f\u7684\u8def\u7dda\uff1bETA \u4f9d\u8a72\u6bb5 RouteUID\u3001StopUID \u8207\u65b9\u5411\u6bd4\u5c0d\u3002")
    print("\u884c\u99db\u6642\u9593\u6cbf\u7528\u5ea7\u6a19\u4f30\u503c\uff08\u8def\u5f91\u500d\u7387 1.35\u3001\u5e73\u5747 16 km/h\u3001\u6bcf\u7ad9\u505c\u9760 15 \u79d2\uff09\uff1b\u6b65\u884c\u901f\u5ea6 1.2 m/s\u3002")

    schedule_cache: dict[str, list[dict]] = {}
    for _, candidate, _, _ in retained:
        for leg in candidate["legs"]:
            route = leg["route_name"]
            if route not in schedule_cache:
                cached = repository.get_schedule(route)
                schedule_cache[route] = cached["rows"] if cached else []

    scored = []
    for movement, candidate, rides, walks in retained:
        legs = candidate["legs"]
        route_chain = " \u2192 ".join(leg["route_name"] for leg in legs)
        local_eta = {route: (list(snapshot[0]), snapshot[1])
                     for route, snapshot in eta_by_route.items()}
        upstream = None
        if len(legs) > 1:
            prefix = evaluate_live_path(
                legs[:1], rides[:1], walks[:1], local_eta, schedule_cache, start_at,
            )
            if prefix is None:
                upstream = {"checked": [], "projected": None,
                            "transfer_arrival": None, "prefix_missing": True}
            else:
                transfer_arrival = prefix.arrival_at + timedelta(seconds=walks[1])
                leg = legs[1]
                snapshot = local_eta.get(leg["route_name"])
                direct = find_live_etas(
                    snapshot[0], leg["board_stop_uid"], leg["direction"], snapshot[1],
                    route_uid=leg.get("route_uid"),
                ) if snapshot else []
                if not any(eta.arrival_at >= transfer_arrival for eta in direct):
                    if snapshot and leg.get("_pattern_stops"):
                        projected, checked = _search_upstream_eta(
                            leg, snapshot[0], snapshot[1], transfer_arrival,
                        )
                        upstream = {"checked": checked, "projected": projected,
                                    "transfer_arrival": transfer_arrival}
                        if projected:
                            snapshot[0].append(projected)
                    else:
                        upstream = {"checked": [], "projected": None,
                                    "transfer_arrival": transfer_arrival,
                                    "no_pattern": True}
        estimate = evaluate_live_path(legs, rides, walks, local_eta, schedule_cache, start_at)
        missing = None if estimate else first_missing_live_wait(
            legs, rides, walks, local_eta, schedule_cache, start_at,
        )
        scored.append((estimate, candidate, route_chain, rides, walks, missing,
                       None, upstream, movement))

    # Rank complete forecasts by arrival; incomplete candidates follow without
    # a fabricated total arrival time.
    scored.sort(key=lambda item: (
        item[0] is None,
        item[0].arrival_at.timestamp() if item[0] is not None else float("inf"),
        item[8],
    ))
    incomplete_count = sum(item[0] is None for item in scored)
    if complete_only:
        scored = [item for item in scored if item[0] is not None]
        print(f"\u5b8c\u6574\u5019\u8eca\u6642\u9593\u65b9\u6848 {len(scored)} \u689d\uff1b\u5df2\u96b1\u85cf {incomplete_count} \u689d ETA/\u73ed\u8ddd\u8cc7\u6599\u4e0d\u8db3\u7684\u5019\u9078\u3002")
        if not scored:
            print("\u6c92\u6709\u5019\u9078\u80fd\u4f9d\u5373\u6642 ETA \u6216\u53ef\u7528\u73ed\u8ddd\u5b8c\u6574\u8a08\u7b97\u62b5\u9054\u6642\u9593\u3002")
            return 1
    shown = scored[:max(1, min(limit, 50))]
    if json_output:
        output_candidates = []
        for index, (estimate, candidate, route_chain, rides, walks, missing, error,
                    upstream, movement) in enumerate(shown, start=1):
            legs_data = []
            for leg_index, leg in enumerate(candidate["legs"]):
                pattern = leg.get("_pattern_stops", [])
                board_index = leg.get("_board_pattern_index", 0)
                alight_index = next((i for i in range(board_index, len(pattern))
                                     if pattern[i].get("stop_uid") == leg["alight_stop_uid"]), None)
                segment = pattern[board_index:alight_index + 1] if alight_index is not None else []
                detail = estimate.leg_details[leg_index] if estimate else {}
                legs_data.append({
                    "route": leg["route_name"],
                    "direction": "去程" if leg["direction"] == 0 else "返程",
                    "board_stop": leg["board_stop"],
                    "alight_stop": leg["alight_stop"],
                    "board_stop_uid": leg["board_stop_uid"],
                    "alight_stop_uid": leg["alight_stop_uid"],
                    "ride_seconds": rides[leg_index],
                    "wait_seconds": detail.get("wait_expected_seconds"),
                    "path_stops": [{
                        "stop_uid": stop.get("stop_uid"),
                        "name": stop.get("stop_name"),
                        "latitude": stop.get("latitude"),
                        "longitude": stop.get("longitude"),
                    } for stop in segment],
                })
            elapsed = int((estimate.arrival_at - start_at).total_seconds()) if estimate else None
            output_candidates.append({
                "number": index,
                "route_chain": route_chain,
                "transfers": candidate["transfers"],
                "movement_seconds": movement,
                "arrival": estimate.arrival_at.isoformat() if estimate else None,
                "total_seconds": elapsed,
                "wait_seconds": estimate.wait_expected_seconds if estimate else None,
                "legs": legs_data,
                "missing": f"{missing[0]}／{missing[1]}" if missing else None,
            })
        result = {
            "origin": origin_query,
            "destination": destination_query,
            "departure": start_at.isoformat(),
            "candidate_count": len(candidates),
            "retained_count": len(retained),
            "eta_coverage": eta_coverage,
            "boarding_point_count": len(boarding_points),
            "candidates": output_candidates,
        }
        print("__BUS_OPTIMIZER_JSON__" + json.dumps(result, ensure_ascii=False))
        return 0
    for index, (estimate, candidate, route_chain, rides, walks, missing, error,
                upstream, movement) in enumerate(shown, start=1):
        legs = candidate["legs"]
        print(f"\n{index}. {route_chain}\uff1b\u8f49\u4e58 {candidate['transfers']} \u6b21\uff1b"
              f"\u79fb\u52d5\u4f30\u7b97 {movement // 60} \u5206 {movement % 60} \u79d2")
        if upstream:
            if upstream.get("projected"):
                source = upstream["projected"]
                projected_at = datetime.fromisoformat(source["DataTime"]) + timedelta(seconds=source["EstimateTime"])
                source_direction = "\u53bb\u7a0b" if source.get("_ProjectedFromDirection", legs[1]["direction"]) == 0 else "\u8fd4\u7a0b"
                print(f"   \u8f49\u4e58\u4e0a\u6e38 ETA \u88dc\u4f30\uff1a{source['_ProjectedFromStop']} {source_direction} \u2192 {legs[1]['board_stop']}"
                      f"\uff1b\u6295\u5c04 {projected_at:%H:%M:%S}\uff1b\u641c\u67e5 {len(upstream['checked'])} \u7ad9")
                checked_stops = upstream["checked"]
                checked_preview = " \u2192 ".join(
                    item["stop"] + (" (\u53bb\u7a0b)" if item.get("direction", legs[1]["direction"]) == 0 else " (\u8fd4\u7a0b)")
                    for item in checked_stops[:5]
                )
                if len(checked_stops) > 5:
                    checked_preview += f" \u2192 … ({len(checked_stops)} \u7ad9)"
                print(f"      \u5411\u524d\u6aa2\u67e5\uff1a{checked_preview}")
            elif upstream.get("prefix_missing"):
                print("   \u672a\u641c\u4e0a\u6e38 ETA\uff1a\u7b2c\u4e00\u6bb5\u884c\u7a0b\u7121\u6cd5\u63a8\u4f30\u5230\u7ad9\u6642\u9593\u3002")
            elif upstream.get("no_pattern"):
                print("   \u672a\u641c\u4e0a\u6e38 ETA\uff1a\u7121\u6cd5\u5c0d\u61c9\u5230\u8def\u7dda\u65b9\u5411\u7ad9\u5e8f\u3002")
            elif upstream.get("checked"):
                print(f"   \u4e0a\u6e38 ETA \u6c92\u6709\u53ef\u8d95\u4e0a\u7684\u73ed\u8eca\uff1b\u5df2\u6aa2\u67e5 {len(upstream['checked'])} \u7ad9\u3002")
        if error:
            print(f"   {error}")
            continue
        if estimate is None:
            if missing:
                print(f"   \u7121\u6cd5\u8a08\u7b97\u5b8c\u6574\u62b5\u9054\u6642\u9593\uff1a{missing[0]}\uff0f{missing[1]} \u6c92\u6709\u53ef\u7528 ETA \u6216\u9069\u7528\u73ed\u8ddd\u3002")
            for leg_index, leg in enumerate(legs):
                direction = "\u53bb\u7a0b" if leg["direction"] == 0 else "\u8fd4\u7a0b"
                print(f"   {leg['route_name']} {direction}\uff1a{leg['board_stop']} \u2192 {leg['alight_stop']}\uff1b"
                      f"\u884c\u99db\u7d04 {rides[leg_index] // 60} \u5206")
            continue

        elapsed = int((estimate.arrival_at - start_at).total_seconds())
        print(f"   \u9810\u8a08\u62b5\u9054 {estimate.arrival_at:%H:%M:%S}\uff1b\u7e3d\u8a08 {elapsed // 60} \u5206 "
              f"{elapsed % 60} \u79d2\uff1b\u5019\u8eca\u671f\u671b {estimate.wait_expected_seconds // 60} \u5206 "
              f"{estimate.wait_expected_seconds % 60} \u79d2\u3002")
        for leg, detail in zip(legs, estimate.leg_details):
            direction = "\u53bb\u7a0b" if leg["direction"] == 0 else "\u8fd4\u7a0b"
            print(f"   {detail['route_name']} {direction}\uff1a\u7b49 {detail['wait_expected_seconds'] // 60} \u5206 "
                  f"{detail['wait_expected_seconds'] % 60} \u79d2 [{detail['wait_source']}]\uff1b"
                  f"\u642d\u4e58\u7d04 {detail['ride_seconds'] // 60} \u5206")
            if detail.get("missed_buses"):
                selected = detail.get("selected_eta")
                selected_text = f" {selected.arrival_at:%H:%M:%S}" if selected else ""
                print(f"      預估到達時已錯過 {detail['missed_buses']} 班 ETA；改搭下一班可趕上的車{selected_text}")
    print(f"\n\u5df2\u8a55\u5206 {len(scored)} \u689d\u7b26\u5408\u975c\u614b\u9580\u6abb\u7684\u5019\u9078\uff1b\u986f\u793a {len(shown)} \u689d\u3002")
    print("TDX ETA \u662f\u672c\u6b21\u5feb\u7167\uff1b\u884c\u99db\u6642\u9593\u4ecd\u662f\u5ea7\u6a19\u4f30\u503c\uff0c\u65b9\u5411\u7531 candidates \u7ad9\u5e8f\u6c7a\u5b9a\u3002")
    return 0


def _positions_for_requested_stop(repository: BusRepository, by_uid: dict[str, dict],
                                   pattern: dict, query: str) -> list[int]:
    hits = repository.search_stops(query, limit=100)
    if not hits:
        return []
    normalized = query.strip().casefold()
    exact = [row for row in hits if str(row.get("name_zh") or "").strip().casefold() == normalized]
    preferred = exact or hits
    stop_uids = {str(row["stop_uid"]) for row in preferred}
    station_ids = {str(row.get("station_id") or "") for row in preferred
                   if row.get("station_id")}
    positions = []
    for index, stop in enumerate(pattern.get("stops", [])):
        uid = str(stop.get("stop_uid") or "")
        stop_name = str(stop.get("stop_name") or "")
        node = by_uid.get(uid, {})
        if (uid in stop_uids or
                (node.get("station_id") and str(node["station_id"]) in station_ids) or
                normalized in stop_name.casefold()):
            positions.append(index)
    return positions


def _ride_seconds_for_pattern(pattern: dict, start_index: int, end_index: int,
                              *, cyclic: bool = False) -> int | None:
    stops = pattern.get("stops", [])
    if not stops or start_index == end_index:
        return 0
    seconds = 0
    if cyclic:
        edge_count = (end_index - start_index) % len(stops)
        edge_indexes = ((start_index + offset) % len(stops) for offset in range(edge_count))
    else:
        edge_indexes = range(start_index, end_index)
    for index in edge_indexes:
        first, second = stops[index], stops[(index + 1) % len(stops)]
        if None in (first.get("latitude"), first.get("longitude"),
                    second.get("latitude"), second.get("longitude")):
            return None
        distance = haversine_m(first["latitude"], first["longitude"],
                               second["latitude"], second["longitude"])
        seconds += max(30, round(distance * 1.35 / (16_000 / 3_600)) + 15)
    return seconds


def _route_cycle_for_leg(leg: dict) -> tuple[list[tuple[dict, int]], int]:
    """Join the paired directions into one vehicle cycle and locate the board stop."""
    patterns = leg.get("_route_cycle_patterns") or []
    board_uid = str(leg.get("board_stop_uid") or "")
    direction = int(leg.get("direction", 0))
    current = next((pattern for pattern in patterns
                    if int(pattern.get("direction", -1)) == direction
                    and any(str(stop.get("stop_uid") or "") == board_uid
                            for stop in pattern.get("stops", []))), None)
    if current is None:
        patterns = [{"direction": direction, "stops": leg.get("_pattern_stops") or []}]
        current = patterns[0]
    opposite = next((pattern for pattern in patterns
                     if pattern is not current
                     and int(pattern.get("direction", -1)) != direction), None)
    ordered_patterns = [current] + ([opposite] if opposite else [])
    cycle = [(stop, int(pattern["direction"]))
             for pattern in ordered_patterns for stop in pattern.get("stops", [])]
    board_index = next((index for index, (stop, stop_direction) in enumerate(cycle)
                        if stop_direction == direction
                        and str(stop.get("stop_uid") or "") == board_uid), 0)
    return cycle, board_index


def _resolve_fixed_route_leg(repository: BusRepository, by_uid: dict[str, dict],
                             start_query: str, route_query: str,
                             end_query: str) -> tuple[dict | None, str | None]:
    patterns = repository.route_directions(route_query)
    if not patterns:
        return None, f"\u627e\u4e0d\u5230\u516c\u8eca\u8def\u7dda\uff1a{route_query}"
    options = []
    for pattern in patterns:
        starts = _positions_for_requested_stop(repository, by_uid, pattern, start_query)
        ends = _positions_for_requested_stop(repository, by_uid, pattern, end_query)
        for start_index in starts:
            for end_index in ends:
                if end_index <= start_index:
                    continue
                first, last = pattern["stops"][start_index], pattern["stops"][end_index]
                ride_seconds = _ride_seconds_for_pattern(pattern, start_index, end_index)
                leg = {
                    "route_name": pattern["route_name"],
                    "subroute_name": pattern["subroute_name"],
                    "route_uid": pattern["route_uid"],
                    "subroute_uid": pattern["subroute_uid"],
                    "direction": int(pattern["direction"]),
                    "board_stop": first["stop_name"],
                    "board_stop_uid": str(first["stop_uid"]),
                    "alight_stop": last["stop_name"],
                    "alight_stop_uid": str(last["stop_uid"]),
                    "stops": end_index - start_index,
                    "_pattern_stops": pattern["stops"],
                    "_board_pattern_index": start_index,
                    "_route_cycle_patterns": [
                        item for item in patterns
                        if str(item.get("route_uid") or "") == str(pattern.get("route_uid") or "")
                        and str(item.get("subroute_id") or "") == str(pattern.get("subroute_id") or "")
                        and int(item["direction"]) in (0, 1)
                    ],
                }
                options.append((ride_seconds is None, ride_seconds or 0, leg, ride_seconds))
    if not options:
        return None, (f"{route_query} \u7121\u6cd5\u4f9d\u7ad9\u5e8f\u5f9e\u300c{start_query}\u300d"
                      f"\u642d\u5230\u300c{end_query}\u300d\uff1b\u8acb\u78ba\u8a8d\u5169\u7ad9\u540c\u5728\u53ef\u884c\u65b9\u5411\u3002")
    options.sort(key=lambda item: (item[0], item[1], item[2]["direction"],
                                   item[2]["subroute_uid"]))
    _, _, leg, ride_seconds = options[0]
    leg["estimated_ride_seconds"] = ride_seconds
    return leg, None


def _search_upstream_eta(leg: dict, rows: list[dict], fetched_at: datetime,
                         transfer_arrival: datetime, *,
                         catch_buffer_seconds: int = 45) -> tuple[dict | None, list[dict]]:
    """Project ETA rows from upstream stops to this leg's boarding stop."""
    cycle, board_index = _route_cycle_for_leg(leg)
    cycle_stops = [stop for stop, _ in cycle]
    checked: list[dict] = []
    stop_count = len(cycle)
    # Walk backward through this direction and its paired direction, wrapping
    # at the route terminals. This still uses one citywide ETA snapshot.
    for distance in range(1, stop_count):
        index = (board_index - distance) % stop_count
        stop, stop_direction = cycle[index]
        stop_uid = str(stop.get("stop_uid") or "")
        stop_name = str(stop.get("stop_name") or stop_uid)
        source_etas = find_live_etas(
            rows, stop_uid, stop_direction, fetched_at,
            route_uid=leg.get("route_uid"),
        )
        if not source_etas:
            checked.append({"stop": stop_name, "direction": stop_direction,
                            "etas": (), "reason": "no_valid_eta"})
            continue
        ride_seconds = _ride_seconds_for_pattern(
            {"stops": cycle_stops}, index, board_index, cyclic=True,
        )
        if ride_seconds is None:
            checked.append({"stop": stop_name, "direction": stop_direction,
                            "etas": tuple(source_etas),
                            "reason": "missing_coordinates"})
            continue
        projections = [(eta, eta.arrival_at + timedelta(seconds=ride_seconds))
                       for eta in source_etas]
        eligible = [item for item in projections
                    if item[1] >= transfer_arrival + timedelta(seconds=catch_buffer_seconds)]
        checked.append({"stop": stop_name, "direction": stop_direction,
                        "etas": tuple(source_etas),
                        "ride_seconds": ride_seconds,
                        "wrapped": index > board_index,
                        "projected": tuple(projected for _, projected in projections),
                        "reason": "projected"})
        if eligible:
            source_eta, projected = min(eligible, key=lambda item: item[1])
            estimate = round((projected - fetched_at).total_seconds())
            if estimate < 0:
                continue
            return {
                "RouteUID": leg.get("route_uid"),
                "RouteName": {"Zh_tw": leg["route_name"]},
                "StopUID": leg["board_stop_uid"],
                "Direction": leg["direction"],
                "StopStatus": 0,
                "EstimateTime": estimate,
                "DataTime": fetched_at.isoformat(),
                "_ProjectedFromStop": stop_name,
                "_ProjectedFromDirection": stop_direction,
                "_SourceEtaAt": source_eta.arrival_at.isoformat(),
            }, checked
    return None, checked


def run_plan(route_plan: list[str]) -> int:
    """Estimate a user-fixed stop/route sequence; never substitute other routes."""
    if len(route_plan) < 3 or len(route_plan) % 2 != 1:
        print('Usage: plan "start stop" "bus 1" "transfer stop" ["bus 2" "end stop"]')
        return 2
    stops = route_plan[0::2]
    requested_routes = route_plan[1::2]
    repository = BusRepository()
    by_uid, _, _ = _build_static_graph(repository)
    legs = []
    rides = []
    for index, route in enumerate(requested_routes):
        leg, error = _resolve_fixed_route_leg(
            repository, by_uid, stops[index], route, stops[index + 1],
        )
        if error:
            print(error)
            return 1
        legs.append(leg)
        rides.append(leg["estimated_ride_seconds"])
    if any(ride is None for ride in rides):
        print("\u81f3\u5c11\u4e00\u6bb5\u8def\u7dda\u7f3a\u5c11\u7ad9\u724c\u5ea7\u6a19\uff0c\u7121\u6cd5\u8a08\u7b97\u884c\u99db\u6642\u9593\u3002\u8acb\u5148\u91cd\u65b0\u540c\u6b65\u975c\u614b\u8cc7\u6599\u3002")
        return 1

    walks = [0]
    for index in range(1, len(legs)):
        walks.append(_walk_seconds_between_stops(
            by_uid.get(legs[index - 1]["alight_stop_uid"]),
            by_uid.get(legs[index]["board_stop_uid"]),
        ))
    schedules = {}
    for leg in legs:
        cache = repository.get_schedule(leg["route_name"])
        schedules[leg["route_name"]] = cache["rows"] if cache else []

    client = TDXClient()
    if not client.configured:
        print("\u5373\u6642 plan \u9700\u8981 TDX_CLIENT_ID \u8207 TDX_CLIENT_SECRET\uff1b\u8acb\u8a2d\u5b9a\u74b0\u5883\u8b8a\u6578\u6216\u5c08\u6848 .env\u3002")
        return 2
    try:
        payload = client.get("EstimatedTimeOfArrival/City/Taipei", max_429_retries=0)
    except HTTPError as exc:
        code = exc.code
        detail = exc.read().decode("utf-8", errors="replace")[:240]
        exc.close()
        print(f"TDX \u5373\u6642 ETA \u67e5\u8a62\u5931\u6557\uff08HTTP {code}\uff09\uff1a{detail or '\u7121\u932f\u8aa4\u8aaa\u660e'}")
        return 1
    except Exception as exc:
        print(f"TDX \u5373\u6642 ETA \u67e5\u8a62\u5931\u6557\uff1a{exc}")
        return 1

    fetched_at = datetime.now().astimezone()
    payload_rows = payload if isinstance(payload, list) else [payload]
    rows = [row for row in payload_rows if isinstance(row, dict)]
    eta_by_route = _index_citywide_eta(rows, [{"legs": legs}], fetched_at)
    start_at = datetime.now().astimezone()
    boarding_eta_lists = []
    for leg in legs:
        snapshot = eta_by_route.get(leg["route_name"])
        arrivals = find_live_etas(
            snapshot[0], leg["board_stop_uid"], leg["direction"], snapshot[1],
            route_uid=leg.get("route_uid"),
        ) if snapshot else []
        boarding_eta_lists.append(arrivals)

    print(f"\u56fa\u5b9a\u8def\u7dda plan\uff1a{' \u2192 '.join(route_plan)}")
    print(f"\u51fa\u767c {start_at:%H:%M:%S}\uff1b\u56fa\u5b9a {len(legs)} \u6bb5\u516c\u8eca\uff0c\u4e0d\u6703\u66ff\u63db\u8def\u7dda\u3002")
    print(f"\u5373\u6642 ETA \u6279\u6b21\u8cc7\u6599 {len(rows)} \u7b46\uff1b\u6709\u6548\u4e0a\u8eca\u7ad9 ETA {sum(bool(x) for x in boarding_eta_lists)}/{len(legs)} \u6bb5\u3002")
    print("ETA \u4f9d RouteUID\u3001StopUID\u3001Direction \u914d\u5c0d\uff1bTDX \u55ae\u7ad9\u8cc7\u6599\u53ef\u80fd\u53ea\u6709\u6700\u8fd1\u4e00\u73ed\uff0c\u8f49\u4e58\u6642\u6703\u6cbf\u540c\u65b9\u5411\u5f80\u4e0a\u6e38\u641c\u5c0b\u3002")
    for leg, arrivals in zip(legs, boarding_eta_lists):
        direction = "\u53bb\u7a0b" if leg["direction"] == 0 else "\u8fd4\u7a0b"
        print(f"ETA {leg['board_stop']}\uff0f{leg['route_name']} {direction}\uff1a", end="")
        route_uids = {str(leg["route_uid"])} if leg.get("route_uid") else set()
        matching_rows = [row for row in rows if _route_eta_matches(
            row, {leg["board_stop_uid"]}, route_uids,
            {str(leg["route_name"])}, leg["direction"],
        )]
        if not arrivals:
            if matching_rows:
                statuses = sorted({str(row.get("StopStatus", "?")) for row in matching_rows})
                print(f"TDX \u56de\u50b3 {len(matching_rows)} \u7b46\uff0c\u4f46\u6c92\u6709\u65b0\u9bae\u4e14\u72c0\u614b\u6b63\u5e38\u7684 ETA\uff08StopStatus={','.join(statuses)}\uff09")
            else:
                print("\u5168\u5e02 ETA \u5feb\u7167\u6c92\u6709\u6b64 RouteUID\uff0fStopUID\uff0f\u65b9\u5411\u7684\u8cc7\u6599")
            continue
        print("\uff1b".join(
            f"{item.plate_numb or '\u8eca\u8f1b'} \u7d04 {item.arrival_at:%H:%M:%S}"
            for item in arrivals
        ))

    upstream_sources: dict[int, dict] = {}
    for index in range(1, len(legs)):
        leg = legs[index]
        prefix = evaluate_live_path(
            legs[:index], rides[:index], walks[:index],
            eta_by_route, schedules, start_at,
        )
        if prefix is None:
            print(f"\u4e0a\u6e38 ETA \u641c\u5c0b\u7121\u6cd5\u9032\u884c\uff1a\u524d\u4e00\u6bb5\u884c\u7a0b\u5c1a\u7121\u6cd5\u63a8\u4f30\u5230\u7ad9\u6642\u9593\uff08{leg['route_name']}\uff0f{leg['board_stop']}\uff09")
            continue
        transfer_arrival = prefix.arrival_at + timedelta(seconds=walks[index])
        snapshot = eta_by_route.get(leg["route_name"])
        direct_etas = find_live_etas(
            snapshot[0], leg["board_stop_uid"], leg["direction"], snapshot[1],
            route_uid=leg.get("route_uid"),
        ) if snapshot else []
        if any(eta.arrival_at >= transfer_arrival for eta in direct_etas):
            continue
        if not snapshot:
            print(f"\u4e0a\u6e38 ETA \u641c\u5c0b\u5931\u6557\uff1a{leg['route_name']}\uff0f{leg['board_stop']} \u6c92\u6709\u6b64\u8def\u7dda\u5feb\u7167\u3002")
            continue
        synthetic, checked = _search_upstream_eta(
            leg, snapshot[0], snapshot[1], transfer_arrival,
        )
        direction = "\u53bb\u7a0b" if leg["direction"] == 0 else "\u8fd4\u7a0b"
        cycle_count = len(_route_cycle_for_leg(leg)[0])
        print(f"\u4e0a\u6e38 ETA \u641c\u5c0b\uff1a{leg['route_name']} {direction} \u2192 {leg['board_stop']}\uff1b"
              f"\u9810\u8a08\u62b5\u9054\u8f49\u4e58\u7ad9 {transfer_arrival:%H:%M:%S}\uff1b"
              f"\u6cbf\u516c\u8eca\u5b8c\u6574\u8def\u7dda\u5faa\u74b0\u6aa2\u67e5 {len(checked)}/{max(0, cycle_count - 1)} \u7ad9\uff08\u542b\u53bb\u8fd4\u7a0b\uff1b\u540c\u4e00\u6b21 ETA \u6279\u6b21\uff09\u3002")
        for item in checked:
            checked_direction = "\u53bb\u7a0b" if item.get("direction", leg["direction"]) == 0 else "\u8fd4\u7a0b"
            stop_label = f"{item['stop']} {checked_direction}"
            if item["reason"] == "no_valid_eta":
                print(f"  {stop_label}\uff1a\u6c92\u6709\u72c0\u614b\u6b63\u5e38\u4e14\u65b0\u9bae\u7684 ETA\u3002")
            elif item["reason"] == "missing_coordinates":
                print(f"  {stop_label}\uff1a\u6709 ETA\uff0c\u4f46\u7ad9\u724c\u5ea7\u6a19\u4e0d\u8db3\uff0c\u7121\u6cd5\u6295\u5c04\u81f3\u8f49\u4e58\u7ad9\u3002")
            else:
                for eta, projected in zip(item["etas"], item["projected"]):
                    state = "\u53ef\u80fd\u8d95\u4e0a" if projected >= transfer_arrival + timedelta(seconds=45) else "\u6295\u5c04\u5f8c\u5df2\u665a\u65bc\u62b5\u9054"
                    wrap_note = "\uff1b\u5df2\u7e5e\u904e\u8def\u7dda\u7d42\u9ede" if item.get("wrapped") else ""
                    print(f"  {stop_label}\uff1aETA {eta.arrival_at:%H:%M:%S} + \u4f30 {item['ride_seconds'] // 60}\u5206{item['ride_seconds'] % 60:02d}\u79d2"
                          f" = {projected:%H:%M:%S}\uff08{state}{wrap_note}\uff09")
        if synthetic:
            upstream_sources[index] = synthetic
            print(f"  \u5df2\u63a1\u7528\u4e0a\u6e38\u7ad9 {synthetic['_ProjectedFromStop']} \u7684 ETA \u6295\u5c04\uff1a"
                  f"{datetime.fromisoformat(synthetic['_SourceEtaAt']):%H:%M:%S} \u2192 \u8f49\u4e58\u7ad9"
                  f" {transfer_arrival:%H:%M:%S} \u5f8c\uff0c\u53ef\u80fd\u73ed\u8eca {datetime.fromisoformat(synthetic['DataTime']) + timedelta(seconds=synthetic['EstimateTime']):%H:%M:%S}\u3002")
            snapshot[0].append(synthetic)
        elif checked:
            print(f"  \u5df2\u5faa\u74b0\u641c\u5c0b\u5b8c\u6574\u65b9\u5411\u7ad9\u5e8f\uff08{len(checked)} \u500b\u4e0a\u6e38\u7ad9\uff09\uff0c\u4ecd\u7121\u53ef\u8d95\u4e0a ETA\uff1b\u53ef\u80fd\u662f\u524d\u65b9\u7121\u8eca\u56de\u5831\u6216 TDX \u5c1a\u672a\u63d0\u4f9b\u8cc7\u6599\u3002")

    estimate = evaluate_live_path(legs, rides, walks, eta_by_route, schedules, start_at)
    movement = sum(rides) + sum(walks)
    if estimate is None:
        missing = first_missing_live_wait_detail(
            legs, rides, walks, eta_by_route, schedules, start_at,
        )
        print(f"\u79fb\u52d5\u6642\u9593\uff1a{movement // 60} \u5206 {movement % 60} \u79d2\uff08\u6b65\u884c {sum(walks)} \u79d2\uff1b\u516c\u8eca\u884c\u99db {sum(rides)} \u79d2\uff09")
        if missing:
            print(f"\u9810\u8a08\u5230\u9054\u4e0a\u8eca\u7ad9 {missing['stop']}\uff1a{missing['reached_at']:%H:%M:%S}\uff08\u8def\u7dda {missing['route']}\uff09")
            if missing["etas"]:
                eta_list = "\uff1b".join(f"{eta.arrival_at:%H:%M:%S}" for eta in missing["etas"])
                passed = [eta for eta in missing["etas"] if eta.arrival_at < missing["reached_at"]]
                if passed:
                    last_eta = passed[-1]
                    late_seconds = round((missing["reached_at"] - last_eta.arrival_at).total_seconds())
                    print(f"\u7ad9\u9ede ETA \u5feb\u7167\u53ea\u5217\u51fa {eta_list}\uff1b\u6295\u5c04\u5230\u7ad9\u6642\u9019\u4e9b\u8eca\u90fd\u5df2\u904e\uff0c\u6700\u5f8c\u4e00\u73ed\u5df2\u904e {late_seconds // 60} \u5206 {late_seconds % 60} \u79d2\u3002")
                    print("TDX \u9019\u6b21\u6c92\u6709\u56de\u50b3\u66f4\u5f8c\u73ed\u8eca ETA\uff0c\u4e14\u672c\u5730\u6c92\u6709\u53ef\u7528\u73ed\u8ddd\u5feb\u53d6\uff1b\u56e0\u6b64\u7121\u6cd5\u8a08\u7b97\u9019\u4e00\u6bb5\u5019\u8eca\u8207\u5b8c\u6574\u62b5\u9054\u6642\u9593\u3002")
                else:
                    print(f"\u672a\u4f7f\u7528\u7684 ETA \u8cc7\u6599\uff1a{eta_list}")
            else:
                print(f"\u7121\u6b64\u7ad9\u724c\u3001\u8def\u7dda\u8207\u65b9\u5411\u7684\u6709\u6548 ETA\uff1b\u4e14\u6c92\u6709\u53ef\u7528\u73ed\u8ddd\u5feb\u53d6\uff0c\u7121\u6cd5\u8a08\u7b97\u5019\u8eca\u3002")
        return 1

    total = int((estimate.arrival_at - start_at).total_seconds())
    print(f"\\n\u9810\u4f30\u7e3d\u6642\u9593\uff1a{total // 60} \u5206 {total % 60} \u79d2\uff1b\u62b5\u9054 {estimate.arrival_at:%H:%M:%S}")
    print(f"\u7d44\u6210\uff1a\u6b65\u884c {estimate.walking_seconds // 60} \u5206 {estimate.walking_seconds % 60} \u79d2 + "
          f"\u5019\u8eca {estimate.wait_expected_seconds // 60} \u5206 {estimate.wait_expected_seconds % 60} \u79d2 + "
          f"\u884c\u99db {estimate.moving_seconds // 60} \u5206 {estimate.moving_seconds % 60} \u79d2")
    for index, (leg, detail) in enumerate(zip(legs, estimate.leg_details)):
        direction = "\u53bb\u7a0b" if leg["direction"] == 0 else "\u8fd4\u7a0b"
        print(f"{index + 1}. {leg['route_name']} {direction}\uff1a{leg['board_stop']} \u2192 {leg['alight_stop']}")
        if index:
            print(f"   \u62b5\u9054\u8f49\u4e58\u7ad9\u724c {detail['reached_stop_at']:%H:%M:%S}\uff1b\u6b65\u884c {detail['walk_before_seconds']} \u79d2")
        if detail["missed_buses"]:
            print(f"   \u62b5\u9054\u6642\u5df2\u932f\u904e ETA \u4e0a {detail['missed_buses']} \u73ed\uff1b\u63a1\u7528\u5176\u5f8c\u53ef\u8d95\u4e0a\u7684\u8eca\u6b21\u3002")
        print(f"   \u5019\u8eca {detail['wait_expected_seconds'] // 60} \u5206 {detail['wait_expected_seconds'] % 60} \u79d2 "
              f"[{detail['wait_source']}]\uff1b\u9810\u8a08\u4e0a\u8eca {detail['board_at']:%H:%M:%S}\uff1b"
              f"\u884c\u99db {detail['ride_seconds'] // 60} \u5206 {detail['ride_seconds'] % 60} \u79d2\uff1b"
              f"\u9810\u8a08\u4e0b\u8eca {detail['alight_at']:%H:%M:%S}")
    return 0


def _ride_seconds_for_candidate(leg: dict, edges: list[StaticEdge]) -> int | None:
    route_edges = [edge for edge in edges if edge.kind == "bus"
                   and edge.route == leg["route_name"] and edge.direction == leg["direction"]]
    ride = static_dijkstra([leg["board_stop_uid"]], [leg["alight_stop_uid"]], route_edges,
                           max_transfers=0)
    return ride.total_seconds if ride else None


def _walk_seconds_between_stops(first: dict | None, second: dict | None) -> int:
    if not first or not second or first["stop_uid"] == second["stop_uid"]:
        return 0
    if None in (first["latitude"], first["longitude"], second["latitude"], second["longitude"]):
        return 90
    distance = haversine_m(first["latitude"], first["longitude"],
                           second["latitude"], second["longitude"])
    return max(30, round(distance / 1.2))


def _index_citywide_eta(rows: list[dict], candidates: list[dict],
                        fetched_at: datetime) -> dict[str, tuple[list[dict], datetime]]:
    """Index one Taipei-wide TDX ETA snapshot by the routes used by candidates."""
    name_by_uid: dict[str, str] = {}
    for candidate in candidates:
        for leg in candidate["legs"]:
            if leg.get("route_uid"):
                name_by_uid[str(leg["route_uid"])] = str(leg["route_name"])

    candidate_names = set(name_by_uid.values())
    by_route: dict[str, list[dict]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        route_name = row.get("RouteName") or {}
        if isinstance(route_name, dict):
            route_name = route_name.get("Zh_tw") or route_name.get("En") or ""
        route = name_by_uid.get(str(row.get("RouteUID") or ""), str(route_name))
        if route in candidate_names:
            by_route.setdefault(route, []).append(row)
    return {route: (route_rows, fetched_at) for route, route_rows in by_route.items()}


def _route_eta_matches(row: dict, stop_uids: set[str], route_uids: set[str],
                       route_names: set[str], direction: int | None = None) -> bool:
    if str(row.get("StopUID") or "") not in stop_uids:
        return False
    if direction is not None:
        try:
            if int(row.get("Direction")) != direction:
                return False
        except (TypeError, ValueError):
            return False
    row_uid = str(row.get("RouteUID") or "")
    route_name = row.get("RouteName") or {}
    if isinstance(route_name, dict):
        route_name = route_name.get("Zh_tw") or route_name.get("En") or ""
    if route_uids and row_uid:
        return row_uid in route_uids
    return str(route_name) in route_names


def _select_route_stops(patterns: list[dict], stop_uids: set[str],
                        direction: int | None = None) -> list[dict]:
    """Resolve a station-name match to exact route/direction StopUID records."""
    selected: dict[tuple[str, int, str], dict] = {}
    for pattern in patterns:
        pattern_direction = int(pattern["direction"])
        if direction is not None and pattern_direction != direction:
            continue
        for stop in pattern.get("stops", []):
            stop_uid = str(stop.get("stop_uid") or "")
            if stop_uid not in stop_uids:
                continue
            key = (str(pattern.get("route_uid") or ""), pattern_direction, stop_uid)
            selected[key] = {
                "route_uid": key[0], "route_name": pattern.get("route_name", ""),
                "direction": pattern_direction, "stop_uid": stop_uid,
                "stop_name": stop.get("stop_name", ""),
            }
    return list(selected.values())


def run_live_eta(stop_query: str, requested_routes: list[str],
                 direction: int | None = None) -> int:
    """Print current TDX ETAs for selected routes at matching local stops."""
    repository = BusRepository()
    stops = repository.search_stops(stop_query, limit=100)
    if not stops:
        print(f"找不到站牌「{stop_query}」；可先用 stops 查詢本站名稱。")
        return 1

    stop_uids = {str(stop["stop_uid"]) for stop in stops}
    stop_by_uid = {str(stop["stop_uid"]): stop for stop in stops}
    resolved_routes: list[tuple[str, set[str], set[str], list[dict]]] = []
    for requested in requested_routes:
        patterns = repository.route_directions(requested)
        route_uids = {str(item["route_uid"]) for item in patterns if item.get("route_uid")}
        route_names = {str(item[key]) for item in patterns for key in ("route_name", "subroute_name")
                       if item.get(key)}
        route_stops = _select_route_stops(patterns, stop_uids, direction)
        if not patterns:
            route_names.add(requested)
            route_stops = [{"route_uid": "", "route_name": requested,
                            "direction": None, "stop_uid": stop_uid,
                            "stop_name": stop_by_uid[stop_uid]["name_zh"]}
                           for stop_uid in stop_uids]
        if not route_stops:
            suffix = f"方向 {direction}" if direction is not None else "所選方向"
            print(f"路線 {requested} 未經過符合「{stop_query}」的站牌（{suffix}）。")
        resolved_routes.append((requested, route_uids, route_names, route_stops))
    if not any(route_stops for _, _, _, route_stops in resolved_routes):
        return 1

    client = TDXClient()
    if not client.configured:
        print("即時 ETA 需要 TDX_CLIENT_ID 與 TDX_CLIENT_SECRET；請設定環境變數或 .env。")
        return 2
    fetched_at = datetime.now().astimezone()
    try:
        payload = client.get("EstimatedTimeOfArrival/City/Taipei", max_429_retries=0)
    except HTTPError as exc:
        status_code = exc.code
        detail = exc.read().decode("utf-8", errors="replace")[:240]
        exc.close()
        print(f"TDX 即時 ETA 查詢失敗（HTTP {status_code}）：{detail or '無錯誤說明'}")
        return 1
    except Exception as exc:
        print(f"TDX 即時 ETA 查詢失敗：{exc}")
        return 1

    rows = payload if isinstance(payload, list) else [payload]
    rows = [row for row in rows if isinstance(row, dict)]
    direction_text = "去程" if direction == 0 else "返程" if direction == 1 else "雙方向"
    print(f"即時站牌 ETA：{stop_query}；查詢 {len(requested_routes)} 條路線（{direction_text}）；" 
          f"臺北市批次資料 {len(rows)} 筆，抓取時間 {fetched_at:%H:%M:%S}。")
    matched_count = 0
    status_labels = {
        0: "正常預估", 1: "尚未發車", 2: "交管不停靠",
        3: "末班車已過", 4: "今日有營運資料", 5: "其他狀態",
    }
    for requested, route_uids, route_names, route_stops in resolved_routes:
        for route_stop in route_stops:
            stop = stop_by_uid.get(route_stop["stop_uid"], {})
            print(f"\n站牌：{route_stop['stop_name']}（StopUID={route_stop['stop_uid']}，"
                  f"StationID={stop.get('station_id', '')}）")
            matches = [row for row in rows if _route_eta_matches(
                row, {route_stop["stop_uid"]}, route_uids, route_names,
                route_stop["direction"],
            )]
            matches.sort(key=lambda row: (
                int(row.get("EstimateTime")) if str(row.get("EstimateTime", "")).lstrip("-").isdigit()
                and int(row.get("EstimateTime")) >= 0 else 10**12,
            ))
            if not matches:
                suffix = f"方向 {route_stop['direction']}" if route_stop["direction"] is not None else ""
                print(f"  {requested} {suffix}：此路線方向在此站沒有回傳 ETA。")
                continue
            for row in matches:
                matched_count += 1
                route_name = row.get("RouteName") or requested
                if isinstance(route_name, dict):
                    route_name = route_name.get("Zh_tw") or route_name.get("En") or requested
                try:
                    status = int(row.get("StopStatus", 0))
                except (TypeError, ValueError):
                    status = -1
                try:
                    seconds = int(row.get("EstimateTime"))
                except (TypeError, ValueError):
                    seconds = -1
                row_direction = row.get("Direction", "?")
                if status == 0 and seconds >= 0:
                    eta_at = fetched_at + timedelta(seconds=seconds)
                    eta_text = f"約 {seconds // 60} 分 {seconds % 60} 秒後（約 {eta_at:%H:%M:%S}）"
                else:
                    eta_text = status_labels.get(status, "狀態未知")
                    if seconds >= 0:
                        eta_text += f"；資料 ETA {seconds // 60} 分 {seconds % 60} 秒"
                data_time = row.get("DataTime") or row.get("UpdateTime") or row.get("SrcUpdateTime")
                freshness = f"；資料時間 {data_time}" if data_time else ""
                print(f"  {route_name} 方向 {row_direction}：{eta_text}{freshness}")
    if matched_count == 0:
        print("指定站牌與路線沒有符合的 ETA 資料；也可能是目前無車、該方向未營運或 TDX 尚未更新。")
        return 1
    print("時間是 TDX 預估值；狀態非「正常預估」的資料不應視為可搭班車。")
    return 0


def run_live_plan(origin_query: str, destination_query: str, *,
                 route_filter: list[str] | None = None,
                 via_filter: list[str] | None = None,
                 limit: int = 3,
                 complete_only: bool = False,
                 json_output: bool = False) -> int:
    return _run_candidate_live_plan(origin_query, destination_query,
                                    route_filter=route_filter,
                                    via_filter=via_filter, limit=limit,
                                    complete_only=complete_only,
                                    json_output=json_output)


def run_schedule(route_name: str, *, refresh: bool = False) -> int:
    """Fetch and cache one route's TDX schedule, exposing its actual format."""
    repository = BusRepository()
    cached = repository.get_schedule(route_name)
    if cached and not refresh:
        rows = cached["rows"]
        fetched_at = cached["fetched_at"]
        print("使用本機班表快取；加 --refresh 可重新向 TDX 取得。")
    else:
        client = TDXClient()
        if not client.configured:
            print("請先設定 TDX_CLIENT_ID 與 TDX_CLIENT_SECRET（環境變數或專案 .env）。")
            return 2
        path = f"Schedule/City/Taipei/{quote(route_name, safe='')}"
        try:
            payload = client.get(path)
            count = repository.save_schedule(route_name, payload)
            rows = payload if isinstance(payload, list) else [payload]
            fetched_at = repository.get_schedule(route_name)["fetched_at"]
        except Exception as exc:
            print(f"取得班表失敗：{type(exc).__name__}: {exc}")
            print("如果是 HTTP 403，通常代表此 API 不在目前金鑰方案權限內；HTTP 429 則是頻率限制。")
            return 1
    rows = [row for row in rows if isinstance(row, dict)]
    if not rows:
        print(f"路線 {route_name} 沒有可用班表資料；未覆蓋先前快取。")
        return 1
    timetables = [trip for row in rows for trip in row.get("Timetables", [])
                  if isinstance(trip, dict)]
    frequencies = [period for row in rows for period in row.get("Frequencys", [])
                   if isinstance(period, dict)]
    stop_times = [stop_time for trip in timetables for stop_time in trip.get("StopTimes", [])
                  if isinstance(stop_time, dict)]
    stop_uids = {str(row.get("StopUID")) for row in stop_times if row.get("StopUID")}
    trip_ids = {str(trip.get("TripID")) for trip in timetables if trip.get("TripID")}
    day_names = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    service_days = {day for item in [*timetables, *frequencies]
                    for day, active in (item.get("ServiceDay") or {}).items() if active}
    print(f"TDX 路線班表：{route_name}")
    print(f"路線方向資料列：{len(rows)}；固定時刻班次：{len(timetables)}；班距時段：{len(frequencies)}")
    print(f"固定時刻涵蓋站牌：{len(stop_uids)}；班次代碼：{len(trip_ids)}")
    print("資料涵蓋星期：" + (", ".join(day for day in day_names if day in service_days) or "未標示"))
    for row in rows:
        route_name_value = row.get("SubRouteName", {})
        if isinstance(route_name_value, dict):
            route_name_value = route_name_value.get("Zh_tw", "")
        print(f"方向 {row.get('Direction', '?')}／子路線 {route_name_value}；外層欄位：{', '.join(sorted(row))}")
    if timetables:
        trip = timetables[0]
        stops = trip.get("StopTimes", [])
        print(f"固定時刻樣本：TripID={trip.get('TripID')}，此班次資料含 {len(stops)} 個站序時間")
        if stops:
            stop = stops[0]
            print(f"  StopSequence={stop.get('StopSequence')} StopUID={stop.get('StopUID')} "
                  f"ArrivalTime={stop.get('ArrivalTime')} DepartureTime={stop.get('DepartureTime')}")
    if frequencies:
        frequency = frequencies[0]
        active = [day for day in day_names if (frequency.get("ServiceDay") or {}).get(day)]
        print(f"班距樣本：{frequency.get('StartTime')}–{frequency.get('EndTime')}，"
              f"{frequency.get('MinHeadwayMins')}–{frequency.get('MaxHeadwayMins')} 分鐘，"
              f"適用：{', '.join(active) or '未標示'}")
    try:
        fetched = datetime.fromisoformat(fetched_at)
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=timezone.utc)
        age_seconds = max(0, int((datetime.now(timezone.utc) - fetched.astimezone(timezone.utc)).total_seconds()))
        age_hours, remainder = divmod(age_seconds, 3600)
        age_minutes = remainder // 60
        age_label = f"約 {age_hours} 小時 {age_minutes} 分鐘前"
    except (TypeError, ValueError):
        age_label = "時間無法解析"
    source_updates = sorted({str(row["UpdateTime"]) for row in rows if row.get("UpdateTime")})
    print(f"本機抓取時間（UTC）：{fetched_at}（{age_label}）")
    if source_updates:
        print("TDX 資料來源 UpdateTime：" + ", ".join(source_updates))
    print("快取時間只代表本機何時抓取；班表是靜態資料，數小時未刷新不等於資料已過期。")
    if frequencies:
        print("候車可先依班距估算；固定時刻若只含起站，還需站間時間才能推估中途站到站班次。")
    elif not timetables:
        print("班表內容未辨識；原始 JSON 已保留，尚不計算候車時間。")
    return 0


def run_wait_estimate(route_name: str, at_text: str | None = None) -> int:
    repository = BusRepository()
    cached = repository.get_schedule(route_name)
    if not cached:
        print(f"找不到路線 {route_name} 的本機班表；請先執行 python -m backend schedule {route_name}")
        return 1
    try:
        at = datetime.fromisoformat(at_text) if at_text else datetime.now().astimezone()
    except ValueError:
        print("時間格式無效；請使用 YYYY-MM-DDTHH:MM，例如 2026-12-14T08:10。")
        return 2
    if at.tzinfo is None:
        at = at.astimezone()
    estimates = estimate_headway_wait(cached["rows"], at)
    print(f"路線 {route_name} 的班距候車估算（本機快取；時間 {at.isoformat()}）：")
    if not estimates:
        print("這個星期與時段沒有符合的班距資料；可能是未營運時段或來源未提供班距。")
        return 1
    for estimate in estimates:
        def minutes(seconds: int) -> str:
            return f"{seconds // 60} 分 {seconds % 60} 秒"
        print(f"方向 {estimate.direction}，適用班距 {estimate.start_time}–{estimate.end_time}："
              f"每班 {estimate.min_headway_mins:g}–{estimate.max_headway_mins:g} 分鐘")
        print(f"  理論候車範圍：{minutes(estimate.min_wait_seconds)}–{minutes(estimate.max_wait_seconds)}；"
              f"期望候車：約 {minutes(estimate.expected_wait_seconds)}")
    print("此為依班距推算的期望值，不是下一班車的確切發車或到站時間；不含延誤與班車不均。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Taipei bus journey optimizer MVP")
    parser.add_argument("command", choices=["check", "demo", "sync", "summary", "stops", "route", "candidates", "plan", "schedule", "wait", "eta", "live"],
                        help="check TDX, sync local data, inspect stops/routes, or run a demo")
    parser.add_argument("query", nargs="*", help="stop keyword(s), or route name")
    parser.add_argument("--refresh", action="store_true", help="force-refresh the route schedule from TDX")
    parser.add_argument("--at", help="local date/time for offline headway analysis (wait command only)")
    parser.add_argument("--direction", choices=("0", "1"), help="ETA 查詢方向：0=去程，1=返程")
    parser.add_argument("--route", dest="route_filter", action="append",
                        help="限制 live 的公車路線；可重複輸入並依順序指定轉乘路線")
    parser.add_argument("--via", dest="via_filter", action="append",
                        help="限制 live 經過的轉乘站；可重複輸入")
    parser.add_argument("--alternatives", type=int, default=50,
                        help="live 顯示幾個 candidates 方案（預設 50，上限 50）")
    parser.add_argument("--eta-only", "--complete-only", dest="complete_only",
                        action="store_true",
                        help="live 只顯示 ETA 或班距足以完整計算抵達時間的候選")
    parser.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.command == "check":
        return run_check()
    if args.command == "demo":
        return run_demo()
    if args.command == "sync":
        return run_sync()
    if args.command == "summary":
        return run_summary()
    if args.command == "stops":
        if len(args.query) != 1:
            parser.error('stops 命令需要一個站名關鍵字，例如：stops "台北車站(公園)"')
        return run_stop_search(args.query[0])
    if args.command == "route":
        if len(args.query) != 1:
            parser.error("route 命令需要路線名稱，例如：route 234")
        return run_route(args.query[0])
    if args.command == "candidates":
        if len(args.query) != 2:
            parser.error('candidates 命令需要起點和終點站名，例如：candidates "台北車站(公園)" "市政府"')
        return run_candidates(args.query[0], args.query[1])
    if args.command == "plan":
        if len(args.query) < 3 or len(args.query) % 2 != 1:
            parser.error('plan expects "start" "bus1" "transfer stop" ["bus2" ... "end"] (odd number of arguments, at least 3).')
        if args.at:
            parser.error("plan uses current live ETA and does not accept --at.")
        if args.direction:
            parser.error("plan infers direction from stop order; do not pass --direction.")
        if args.route_filter or args.via_filter:
            parser.error("plan route and transfer stops are specified positionally; --route/--via apply to live only.")
        if args.complete_only:
            parser.error("--eta-only/--complete-only only applies to live.")
        return run_plan(args.query)
    if args.command == "live":
        if len(args.query) != 2:
            parser.error('live 需要起點與終點站名，例如：live "起點站牌" "終點站牌"')
        if args.at:
            parser.error("live 使用即時 ETA，出發時間固定為現在，不接受 --at。")
        if args.direction:
            parser.error("live 會依 candidates 每段路線的站序自動決定方向，不接受 --direction。")
        return run_live_plan(args.query[0], args.query[1], route_filter=args.route_filter,
                             via_filter=args.via_filter, limit=args.alternatives,
                             complete_only=args.complete_only, json_output=args.json)
    if args.command == "schedule":
        if len(args.query) != 1:
            parser.error("schedule 需要一個路線名稱或路線編號，例如：schedule 284")
        return run_schedule(args.query[0], refresh=args.refresh)
    if args.command == "wait":
        if len(args.query) != 1:
            parser.error("wait 需要一個已快取班表的路線，例如：wait 284 --at 2026-12-14T08:10")
        return run_wait_estimate(args.query[0], args.at)
    if args.command == "eta":
        if len(args.query) < 2:
            parser.error('eta 需要站牌名稱及至少一條路線，例如：eta "站牌名稱" 284 611')
        if args.at:
            parser.error("eta 使用目前的即時 ETA，不接受 --at。")
        return run_live_eta(args.query[0], args.query[1:],
                            int(args.direction) if args.direction is not None else None)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
