import unittest
import ssl
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
from contextlib import redirect_stdout
from io import StringIO

from bus_optimizer.planner import (Connection, StaticEdge, Transfer, earliest_journey,
                                   estimate_headway_wait, evaluate_live_path, find_live_eta,
                                   first_missing_live_wait, static_dijkstra,
                                   wait_for_bus_after_missed)
from bus_optimizer.tdx import TDXClient, _compact, create_tdx_ssl_context
from bus_optimizer.__main__ import (_index_citywide_eta, _route_eta_matches,
                                    _resolve_fixed_route_leg, _select_route_stops,
                                    _run_candidate_live_plan, run_plan)


class PlannerTests(unittest.TestCase):
    def test_tdx_tls_keeps_verification_enabled(self):
        context = create_tdx_ssl_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        strict_flag = getattr(ssl, "VERIFY_X509_STRICT", 0)
        if strict_flag:
            self.assertFalse(context.verify_flags & strict_flag)

    def test_tdx_probe_stops_after_rate_limit(self):
        client = TDXClient("id", "secret")
        rate_limited = HTTPError("https://tdx.example", 429, "rate limited", {}, None)
        with patch.object(client, "get", side_effect=rate_limited) as mock_get:
            results = client.probe()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "HTTP 429")
        mock_get.assert_called_once()

    def test_citywide_eta_snapshot_is_partitioned_and_reused_by_route(self):
        fetched_at = datetime(2026, 12, 12, 8, tzinfo=timezone.utc)
        candidates = [
            {"legs": [{"route_uid": "R284", "route_name": "284"}]},
            {"legs": [{"route_uid": "R284", "route_name": "284"},
                      {"route_uid": "R611", "route_name": "611"}]},
        ]
        snapshot = _index_citywide_eta([
            {"RouteUID": "R284", "StopUID": "S1", "Direction": 0, "EstimateTime": 120},
            {"RouteUID": "R611", "StopUID": "S2", "Direction": 1, "EstimateTime": 180},
            {"RouteUID": "OTHER", "StopUID": "S3", "Direction": 0, "EstimateTime": 60},
        ], candidates, fetched_at)
        self.assertEqual(set(snapshot), {"284", "611"})
        self.assertEqual(snapshot["284"][0][0]["StopUID"], "S1")
        self.assertIs(snapshot["284"][1], fetched_at)

    def test_stop_eta_filter_matches_stop_and_route_identity(self):
        row = {"StopUID": "S1", "RouteUID": "R284", "Direction": 0,
               "RouteName": {"Zh_tw": "284"}}
        self.assertTrue(_route_eta_matches(row, {"S1"}, {"R284"}, {"284"}, 0))
        self.assertFalse(_route_eta_matches(row, {"S2"}, {"R284"}, {"284"}))
        self.assertFalse(_route_eta_matches(row, {"S1"}, {"R611"}, {"284"}))
        self.assertFalse(_route_eta_matches(row, {"S1"}, {"R284"}, {"284"}, 1))
        no_uid = {"StopUID": "S1", "RouteName": {"Zh_tw": "611"}}
        self.assertTrue(_route_eta_matches(no_uid, {"S1"}, set(), {"611"}))

    def test_eta_stop_resolution_uses_route_stops_and_direction(self):
        patterns = [{
            "route_uid": "R284", "route_name": "284", "direction": 0,
            "stops": [{"stop_uid": "S1", "stop_name": "永春"},
                      {"stop_uid": "S2", "stop_name": "市政府"}],
        }, {
            "route_uid": "R284", "route_name": "284", "direction": 1,
            "stops": [{"stop_uid": "S3", "stop_name": "永春"}],
        }]
        self.assertEqual([row["stop_uid"] for row in _select_route_stops(patterns, {"S1", "S3"}, 0)], ["S1"])
        self.assertEqual([row["stop_uid"] for row in _select_route_stops(patterns, {"S1", "S3"}, 1)], ["S3"])

    def test_tdx_probe_uses_taipei_batch_vehicle_endpoint(self):
        client = TDXClient("id", "secret")
        route = [{"RouteName": {"Zh_tw": "234"}}]
        with patch.object(client, "get", side_effect=[route, [], [], [], [], [], []]) as mock_get:
            results = client.probe()
        self.assertEqual(len(results), 7)
        called_paths = [call.args[0] for call in mock_get.call_args_list]
        self.assertIn("RealTimeByFrequency/City/Taipei", called_paths)
        self.assertFalse(any("Streaming" in path for path in called_paths))

    def test_probe_sample_truncates_large_shape_fields(self):
        compacted = _compact({"Geometry": "x" * 300, "Coordinates": [1, 2, 3, 4]})
        self.assertIn("chars)", compacted["Geometry"])
        self.assertEqual(compacted["Coordinates"][-1], "… 1 more items")

    def test_tdx_request_waits_for_retry_after_before_retrying(self):
        client = TDXClient("id", "secret")
        rate_limited = HTTPError(
            "https://tdx.example", 429, "rate limited", {"Retry-After": "43"}, BytesIO(b"{}")
        )
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b'{"ok": true}'
        with patch("bus_optimizer.tdx.urlopen", side_effect=[rate_limited, response]) as mock_urlopen:
            with patch("bus_optimizer.tdx.time.sleep") as mock_sleep:
                result = client._request_json("https://tdx.example")
        self.assertEqual(result, {"ok": True})
        mock_sleep.assert_called_once_with(43)
        self.assertEqual(mock_urlopen.call_count, 2)

    def test_tdx_request_can_fail_fast_on_rate_limit(self):
        client = TDXClient("id", "secret")
        rate_limited = HTTPError("https://tdx.example", 429, "rate limited", {}, None)
        with patch.object(client, "_get_token", return_value="token"):
            with patch("bus_optimizer.tdx.urlopen", side_effect=rate_limited) as mock_urlopen:
                with self.assertRaises(HTTPError):
                    client.get("EstimatedTimeOfArrival/City/Taipei/284", max_429_retries=0)
        mock_urlopen.assert_called_once()

    def test_missed_transfer_takes_next_bus(self):
        start = datetime(2026, 12, 11, 8, 0)
        conns = [
            Connection("208", "A", "B", start + timedelta(minutes=2), start + timedelta(minutes=14)),
            Connection("251", "B2", "C", start + timedelta(minutes=12), start + timedelta(minutes=25)),
            Connection("251", "B2", "C", start + timedelta(minutes=32), start + timedelta(minutes=45)),
        ]
        journey = earliest_journey("A", "C", start, conns,
                                   [Transfer("B", "B2", 60, 60)])
        self.assertIsNotNone(journey)
        self.assertEqual(journey.arrival, start + timedelta(minutes=45))
        self.assertEqual(journey.missed_departures, 1)
        self.assertEqual(journey.extra_wait_seconds, 20 * 60)
        self.assertEqual(journey.waiting_seconds, 18 * 60)
        self.assertEqual(journey.transfers, 1)

    def test_direct_trip_beats_late_transfer(self):
        start = datetime(2026, 12, 11, 8, 0)
        conns = [
            Connection("Direct", "A", "C", start + timedelta(minutes=8), start + timedelta(minutes=25)),
            Connection("X", "A", "B", start + timedelta(minutes=1), start + timedelta(minutes=6)),
            Connection("Y", "B", "C", start + timedelta(minutes=30), start + timedelta(minutes=40)),
        ]
        journey = earliest_journey("A", "C", start, conns)
        self.assertEqual(journey.arrival, start + timedelta(minutes=25))
        self.assertEqual(journey.transfers, 0)

    def test_no_connection_returns_none(self):
        self.assertIsNone(earliest_journey("A", "C", datetime(2026, 12, 11, 8), []))

    def test_static_dijkstra_prefers_time_over_fewer_stops(self):
        edges = [
            StaticEdge("A", "B", 60, "bus", "284"),
            StaticEdge("B", "D", 600, "bus", "KLB"),  # loop around before rejoining
            StaticEdge("A", "C", 180, "bus", "611"),
            StaticEdge("C", "D", 180, "bus", "611"),
        ]
        journey = static_dijkstra(["A"], ["D"], edges)
        self.assertEqual(journey.total_seconds, 360)
        self.assertEqual([edge.route for edge in journey.edges], ["611", "611"])
        self.assertEqual(journey.transfers, 0)

    def test_static_dijkstra_respects_transfer_limit(self):
        edges = [StaticEdge("A", "B", 10, "bus", "1"),
                 StaticEdge("B", "C", 10, "bus", "2"),
                 StaticEdge("C", "D", 10, "bus", "3")]
        self.assertIsNone(static_dijkstra(["A"], ["D"], edges, max_transfers=1))
        journey = static_dijkstra(["A"], ["D"], edges, max_transfers=2)
        self.assertEqual(journey.transfers, 2)

    def test_frequency_wait_uses_weekday_period_and_headway_range(self):
        row = {"Direction": 0, "Frequencys": [
            {"StartTime": "08:00", "EndTime": "15:00", "MinHeadwayMins": 12,
             "MaxHeadwayMins": 15,
             "ServiceDay": {"Monday": 1, "Tuesday": 0, "Wednesday": 0,
                            "Thursday": 0, "Friday": 0, "Saturday": 0, "Sunday": 0}},
            {"StartTime": "05:30", "EndTime": "21:30", "MinHeadwayMins": 15,
             "MaxHeadwayMins": 20,
             "ServiceDay": {"Monday": 0, "Tuesday": 0, "Wednesday": 0,
                            "Thursday": 0, "Friday": 0, "Saturday": 0, "Sunday": 1}},
        ]}
        estimate = estimate_headway_wait([row], datetime(2026, 12, 14, 8, 10))[0]
        self.assertEqual(estimate.min_wait_seconds, 6 * 60)
        self.assertEqual(estimate.expected_wait_seconds, 6 * 60 + 45)
        self.assertEqual(estimate.max_wait_seconds, 7 * 60 + 30)
        sunday = estimate_headway_wait([row], datetime(2026, 12, 13, 6, 0))[0]
        self.assertEqual(sunday.expected_wait_seconds, 8 * 60 + 45)

    def test_live_eta_filters_direction_and_stale_values(self):
        now = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
        rows = [
            {"StopUID": "S1", "Direction": 1, "EstimateTime": 30,
             "UpdateTime": "2026-12-14T08:00:00+00:00"},
            {"StopUID": "S1", "Direction": 0, "EstimateTime": 180,
             "StopStatus": 0,
             "UpdateTime": "2026-12-14T07:59:00+00:00"},
            {"StopUID": "S1", "Direction": 0, "EstimateTime": 10,
             "StopStatus": 3, "UpdateTime": "2026-12-14T08:00:00+00:00"},
            {"StopUID": "S1", "Direction": 0, "EstimateTime": 60,
             "UpdateTime": "2026-12-14T07:50:00+00:00"},
            {"StopUID": "S1", "Direction": 0, "EstimateTime": -1,
             "UpdateTime": "2026-12-14T08:00:00+00:00"},
        ]
        eta = find_live_eta(rows, "S1", 0, now)
        self.assertEqual(eta.estimate_seconds, 180)
        self.assertEqual(eta.arrival_at, now + timedelta(minutes=2))

    def test_live_eta_requires_exact_route_uid_when_provided(self):
        now = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
        rows = [
            {"RouteUID": "R284", "StopUID": "S1", "Direction": 0,
             "StopStatus": 0, "EstimateTime": 600,
             "UpdateTime": "2026-12-14T08:00:00+00:00"},
            {"RouteUID": "R611", "StopUID": "S1", "Direction": 0,
             "StopStatus": 0, "EstimateTime": 60,
             "UpdateTime": "2026-12-14T08:00:00+00:00"},
        ]
        eta = find_live_eta(rows, "S1", 0, now, route_uid="R284")
        self.assertEqual(eta.estimate_seconds, 600)

    def test_missed_bus_uses_headway_for_next_expected_wait(self):
        first_bus = datetime(2026, 12, 14, 8, 10)
        arrival = datetime(2026, 12, 14, 8, 25)
        low, expected, high = wait_for_bus_after_missed(first_bus, arrival, 12, 15)
        self.assertEqual(low, 9 * 60)
        self.assertEqual(expected, 12 * 60)
        self.assertEqual(high, 15 * 60)

    def test_live_path_uses_eta_for_origin_and_transfer(self):
        now = datetime(2026, 12, 14, 8, 10, tzinfo=timezone.utc)
        service_day = {day: int(day == "Monday") for day in
                       ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")}
        schedules = {"B": [{"Direction": 0, "Frequencys": [{
            "StartTime": "08:00", "EndTime": "15:00", "MinHeadwayMins": 12,
            "MaxHeadwayMins": 15, "ServiceDay": service_day,
        }]}]}
        etas = {
            "A": ([{"StopUID": "S1", "Direction": 0, "EstimateTime": 60,
                    "UpdateTime": "2026-12-14T08:10:00+00:00"}], now),
            "B": ([{"StopUID": "S3", "Direction": 0, "EstimateTime": 15 * 60,
                    "UpdateTime": "2026-12-14T08:10:00+00:00"}], now),
        }
        result = evaluate_live_path([
            {"route_name": "A", "direction": 0, "board_stop_uid": "S1", "alight_stop": "S2"},
            {"route_name": "B", "direction": 0, "board_stop_uid": "S3", "alight_stop": "S4"},
        ], [600, 300], [0, 30], etas, schedules, now)
        self.assertEqual(result.wait_expected_seconds, 60 + 210)
        self.assertEqual(result.arrival_at, now + timedelta(minutes=20))
        self.assertEqual(result.missed_connections, 0)

    def test_live_path_uses_next_vehicle_after_transfer_eta_is_missed(self):
        now = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
        eta_rows = {
            "First": ([
                {"RouteUID": "R1", "StopUID": "S1", "Direction": 0,
                 "StopStatus": 0, "EstimateTime": 60, "PlateNumb": "AAA-001",
                 "DataTime": "2026-12-14T08:00:00+00:00"},
            ], now),
            "Second": ([
                {"RouteUID": "R2", "StopUID": "S3", "Direction": 0,
                 "StopStatus": 0, "EstimateTime": 120, "PlateNumb": "BBB-001",
                 "DataTime": "2026-12-14T08:00:00+00:00"},
                {"RouteUID": "R2", "StopUID": "S3", "Direction": 0,
                 "StopStatus": 0, "EstimateTime": 600, "PlateNumb": "BBB-002",
                 "DataTime": "2026-12-14T08:00:00+00:00"},
            ], now),
        }
        result = evaluate_live_path([
            {"route_name": "First", "route_uid": "R1", "direction": 0,
             "board_stop_uid": "S1", "alight_stop": "Mid"},
            {"route_name": "Second", "route_uid": "R2", "direction": 0,
             "board_stop_uid": "S3", "alight_stop": "End"},
        ], [120, 60], [0, 0], eta_rows, {}, now)
        self.assertEqual(result.missed_connections, 1)
        self.assertEqual(result.leg_details[1]["missed_buses"], 1)
        self.assertEqual(result.leg_details[1]["wait_expected_seconds"], 600 - 60 - 120)
        self.assertEqual(result.leg_details[1]["selected_eta"].plate_numb, "BBB-002")

    def test_live_path_without_eta_or_headway_is_incomplete(self):
        now = datetime(2026, 12, 14, 8, 10, tzinfo=timezone.utc)
        self.assertIsNone(evaluate_live_path([
            {"route_name": "NoData", "direction": 0, "board_stop_uid": "S1"}
        ], [600], [0], {}, {}, now))

    def test_missing_wait_reports_exact_route_stop(self):
        now = datetime(2026, 12, 14, 8, 10, tzinfo=timezone.utc)
        missing = first_missing_live_wait([
            {"route_name": "NoData", "direction": 1, "board_stop_uid": "S1",
             "board_stop": "永春站"}
        ], [600], [0], {}, {}, now)
        self.assertEqual(missing, ("NoData", "永春站"))

    def test_fixed_route_leg_direction_is_derived_from_stop_order(self):
        nodes = {"S": {"station_id": "A"}, "M": {"station_id": "B"},
                 "E": {"station_id": "C"}}
        def pattern(direction, stops):
            return {"route_name": "R1", "subroute_name": "R1",
                    "route_uid": "UID1", "subroute_uid": f"SUB{direction}",
                    "direction": direction, "stops": stops}
        stops_forward = [
            {"stop_uid": "S", "stop_name": "Start", "latitude": 25.0, "longitude": 121.0},
            {"stop_uid": "M", "stop_name": "Mid", "latitude": 25.0, "longitude": 121.0035},
        ]
        stops_reverse = list(reversed(stops_forward))
        class FakeRepository:
            def search_stops(self, query, limit=100):
                mapping = {"Start": ("S", "A"), "Mid": ("M", "B")}
                uid, station = mapping[query]
                return [{"stop_uid": uid, "station_id": station, "name_zh": query}]
            def route_directions(self, route):
                return [pattern(0, stops_forward), pattern(1, stops_reverse)]
        leg, error = _resolve_fixed_route_leg(FakeRepository(), nodes, "Start", "R1", "Mid")
        self.assertIsNone(error)
        self.assertEqual(leg["direction"], 0)
        self.assertEqual((leg["board_stop_uid"], leg["alight_stop_uid"]), ("S", "M"))

    def test_plan_is_strict_route_chain_and_fetches_one_eta_snapshot(self):
        now = datetime.now().astimezone()
        def pattern(route, route_uid, direction, stop_rows):
            return {"route_name": route, "subroute_name": route, "route_uid": route_uid,
                    "subroute_uid": route_uid + str(direction), "direction": direction,
                    "stops": stop_rows}
        r1_stops = [
            {"stop_uid": "S0", "stop_name": "Start", "latitude": 25.0, "longitude": 121.0},
            {"stop_uid": "S1", "stop_name": "Mid", "latitude": 25.0, "longitude": 121.0035},
        ]
        r2_stops = [
            {"stop_uid": "S2", "stop_name": "Mid", "latitude": 25.0, "longitude": 121.004},
            {"stop_uid": "S3", "stop_name": "End", "latitude": 25.0, "longitude": 121.006},
        ]
        nodes = {
            "S0": {"stop_uid": "S0", "latitude": 25.0, "longitude": 121.0, "station_id": "A"},
            "S1": {"stop_uid": "S1", "latitude": 25.0, "longitude": 121.0035, "station_id": "M"},
            "S2": {"stop_uid": "S2", "latitude": 25.0, "longitude": 121.004, "station_id": "M"},
            "S3": {"stop_uid": "S3", "latitude": 25.0, "longitude": 121.006, "station_id": "E"},
        }
        class FakeRepository:
            def search_stops(self, query, limit=100):
                values = {"Start": ("S0", "A"), "Mid": ("S1", "M"), "End": ("S3", "E")}
                uid, station = values[query]
                return [{"stop_uid": uid, "station_id": station, "name_zh": query}]
            def route_directions(self, route):
                if route == "R1":
                    return [pattern("R1", "R1UID", 0, r1_stops),
                            pattern("R1", "R1UID", 1, list(reversed(r1_stops)))]
                if route == "R2":
                    return [pattern("R2", "R2UID", 0, r2_stops),
                            pattern("R2", "R2UID", 1, list(reversed(r2_stops)))]
                return []
            def get_schedule(self, route):
                return None
        eta_rows = [
            {"RouteUID": "R1UID", "RouteName": {"Zh_tw": "R1"}, "StopUID": "S0",
             "Direction": 0, "StopStatus": 0, "EstimateTime": 60,
             "PlateNumb": "AAA-001", "DataTime": now.isoformat()},
            {"RouteUID": "R2UID", "RouteName": {"Zh_tw": "R2"}, "StopUID": "S2",
             "Direction": 0, "StopStatus": 0, "EstimateTime": 120,
             "PlateNumb": "BBB-001", "DataTime": now.isoformat()},
            {"RouteUID": "R2UID", "RouteName": {"Zh_tw": "R2"}, "StopUID": "S2",
             "Direction": 0, "StopStatus": 0, "EstimateTime": 600,
             "PlateNumb": "BBB-002", "DataTime": now.isoformat()},
        ]
        fake_client = MagicMock(configured=True)
        fake_client.get.return_value = eta_rows
        output = StringIO()
        with patch("bus_optimizer.__main__.BusRepository", return_value=FakeRepository()):
            with patch("bus_optimizer.__main__.TDXClient", return_value=fake_client):
                with patch("bus_optimizer.__main__._build_static_graph", return_value=(nodes, [], set())):
                    with redirect_stdout(output):
                        result = run_plan(["Start", "R1", "Mid", "R2", "End"])
        self.assertEqual(result, 0)
        fake_client.get.assert_called_once_with("EstimatedTimeOfArrival/City/Taipei", max_429_retries=0)
        self.assertLess(output.getvalue().index("R1"), output.getvalue().index("R2"))
        self.assertIn("AAA-001", output.getvalue())
        self.assertIn("BBB-002", output.getvalue())
        self.assertIn("missed_then_live_eta", output.getvalue())
        self.assertNotIn("candidates", output.getvalue())

    def test_live_candidate_plan_projects_transfer_eta_from_upstream_stop(self):
        now = datetime.now().astimezone()
        candidates = [{
            "transfers": 1,
            "legs": [
                {"route_name": "First", "route_uid": "R1", "subroute_uid": "S1",
                 "direction": 0, "board_stop_uid": "START", "alight_stop_uid": "MID",
                 "board_stop": "Start", "alight_stop": "Mid", "stops": 1},
                {"route_name": "Second", "route_uid": "R2", "subroute_uid": "S2",
                 "direction": 1, "board_stop_uid": "XFER", "alight_stop_uid": "END",
                 "board_stop": "Transfer", "alight_stop": "End", "stops": 1},
            ],
        }]
        second_pattern = {
            "route_name": "Second", "route_uid": "R2", "subroute_uid": "S2",
            "direction": 1,
            "stops": [
                {"stop_uid": "UP", "stop_name": "Upstream", "latitude": 25.0, "longitude": 121.0},
                {"stop_uid": "XFER", "stop_name": "Transfer", "latitude": 25.0, "longitude": 121.001},
                {"stop_uid": "END", "stop_name": "End", "latitude": 25.0, "longitude": 121.002},
            ],
        }
        class FakeRepository:
            def search_stops(self, query, limit=50):
                return [{"stop_uid": query}]
            def find_static_candidates(self, *args, **kwargs):
                return candidates
            def route_directions(self, route):
                return [second_pattern] if route == "Second" else []
            def get_schedule(self, route):
                return None

        eta_rows = [
            {"RouteUID": "R1", "RouteName": {"Zh_tw": "First"}, "StopUID": "START",
             "Direction": 0, "StopStatus": 0, "EstimateTime": 60},
            {"RouteUID": "R2", "RouteName": {"Zh_tw": "Second"}, "StopUID": "XFER",
             "Direction": 1, "StopStatus": 0, "EstimateTime": 120},
            {"RouteUID": "R2", "RouteName": {"Zh_tw": "Second"}, "StopUID": "UP",
             "Direction": 1, "StopStatus": 0, "EstimateTime": 240},
        ]
        fake_client = MagicMock(configured=True)
        fake_client.get.return_value = eta_rows
        output = StringIO()
        with patch("bus_optimizer.__main__.BusRepository", return_value=FakeRepository()):
            with patch("bus_optimizer.__main__.TDXClient", return_value=fake_client):
                with patch("bus_optimizer.__main__._build_static_graph", return_value=({}, [], set())):
                    with patch("bus_optimizer.__main__._ride_seconds_for_candidate", return_value=120):
                        with redirect_stdout(output):
                            result = _run_candidate_live_plan("Start", "End")
        self.assertEqual(result, 0)
        fake_client.get.assert_called_once_with("EstimatedTimeOfArrival/City/Taipei", max_429_retries=0)
        self.assertIn("上游 ETA 補估", output.getvalue())
        self.assertIn("Upstream", output.getvalue())
        self.assertIn("missed_then_upstream_projected_eta", output.getvalue())

    def test_live_candidate_plan_uses_static_cutoff_eta_filter_and_one_citywide_call(self):
        candidates = []
        eta_rows = []
        for route, route_uid, stop_uid, seconds in (("284", "R284", "S284", 360),
                                                    ("611", "R611", "S611", 60),
                                                    ("207", "R207", "S207", 180)):
            candidates.append({"transfers": 0, "legs": [{
                "route_name": route, "route_uid": route_uid, "direction": 0,
                "board_stop_uid": stop_uid, "alight_stop_uid": f"D{stop_uid}",
                "board_stop": "\u8d77\u9ede", "alight_stop": "\u7d42\u9ede", "stops": 4,
            }]})
            eta_rows.append({"RouteUID": route_uid, "RouteName": {"Zh_tw": route},
                             "StopUID": stop_uid, "Direction": 0, "StopStatus": 0,
                             "EstimateTime": seconds})

        class FakeRepository:
            def search_stops(self, query, limit=50):
                return [{"stop_uid": query}]
            def find_static_candidates(self, *args, **kwargs):
                return candidates
            def get_schedule(self, route):
                return None

        fake_client = MagicMock(configured=True)
        fake_client.get.return_value = eta_rows
        output = StringIO()
        with patch("bus_optimizer.__main__.BusRepository", return_value=FakeRepository()):
            with patch("bus_optimizer.__main__.TDXClient", return_value=fake_client):
                with patch("bus_optimizer.__main__._build_static_graph", return_value=({}, [], set())):
                    with patch("bus_optimizer.__main__._ride_seconds_for_candidate",
                               side_effect=lambda leg, _edges: {
                                   "611": 300, "284": 600, "207": 5_000,
                               }[leg["route_name"]]):
                        with redirect_stdout(output):
                            result = _run_candidate_live_plan("Start", "End")
        self.assertEqual(result, 0)
        fake_client.get.assert_called_once_with("EstimatedTimeOfArrival/City/Taipei", max_429_retries=0)
        self.assertIn("2/3", output.getvalue())
        self.assertEqual(output.getvalue().count("live_eta"), 2)
        self.assertNotIn("\n2. 207", output.getvalue())
        ordered = [output.getvalue().index(f"\n{rank}. {route}")
                   for rank, route in enumerate(("611", "284"), start=1)]
        self.assertEqual(ordered, sorted(ordered))

        fake_client.get.return_value = [eta_rows[1]]
        complete_output = StringIO()
        with patch("bus_optimizer.__main__.BusRepository", return_value=FakeRepository()):
            with patch("bus_optimizer.__main__.TDXClient", return_value=fake_client):
                with patch("bus_optimizer.__main__._build_static_graph", return_value=({}, [], set())):
                    with patch("bus_optimizer.__main__._ride_seconds_for_candidate",
                               side_effect=lambda leg, _edges: {
                                   "611": 300, "284": 600, "207": 5_000,
                               }[leg["route_name"]]):
                        with redirect_stdout(complete_output):
                            result = _run_candidate_live_plan("Start", "End", complete_only=True)
        self.assertEqual(result, 0)
        self.assertEqual(fake_client.get.call_count, 2)
        self.assertIn("完整候車時間方案 1 條", complete_output.getvalue())
        self.assertNotIn("\n2. 284", complete_output.getvalue())


if __name__ == "__main__":
    unittest.main()
