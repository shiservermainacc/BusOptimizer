import tempfile
import unittest
from pathlib import Path

from bus_optimizer.repository import BusRepository


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.repository = BusRepository(Path(self.temp_dir.name) / "bus.sqlite3")
        self.routes = [{
            "RouteUID": "R1", "RouteID": "1", "RouteName": {"Zh_tw": "測試線", "En": "Test"},
            "DepartureStopNameZh": "甲站", "DestinationStopNameZh": "乙站",
            "UpdateTime": "2026-12-12T10:00:00+08:00",
        }]
        self.patterns = [
            {"RouteUID": "R1", "RouteID": "1", "RouteName": {"Zh_tw": "測試線"},
             "SubRouteUID": "R1A", "SubRouteID": "1", "SubRouteName": {"Zh_tw": "測試線"},
             "Direction": 0, "Stops": [
                 {"StopUID": "S1", "StopID": "1", "StopName": {"Zh_tw": "甲站"}, "StopSequence": 1},
                 {"StopUID": "S2", "StopID": "2", "StopName": {"Zh_tw": "乙站"}, "StopSequence": 2},
             ]},
            {"RouteUID": "R1", "RouteID": "1", "RouteName": {"Zh_tw": "測試線"},
             "SubRouteUID": "R1A", "SubRouteID": "1", "SubRouteName": {"Zh_tw": "測試線"},
             "Direction": 1, "Stops": [
                 {"StopUID": "S2", "StopID": "2", "StopName": {"Zh_tw": "乙站"}, "StopSequence": 1},
                 {"StopUID": "S1", "StopID": "1", "StopName": {"Zh_tw": "甲站"}, "StopSequence": 2},
             ]},
        ]
        self.stops = [
            {"StopUID": "S1", "StopID": "1", "StopName": {"Zh_tw": "甲站"},
             "StopPosition": {"PositionLon": 121.5, "PositionLat": 25.0}, "StationID": "ST1"},
            {"StopUID": "S2", "StopID": "2", "StopName": {"Zh_tw": "乙站"},
             "StopPosition": {"PositionLon": 121.6, "PositionLat": 25.1}, "StationID": "ST2"},
            {"StopUID": "S3", "StopID": "3", "StopName": {"Zh_tw": "臺北車站"},
             "StopPosition": {"PositionLon": 121.5, "PositionLat": 25.0}, "StationID": "ST3"},
        ]

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_snapshot_normalizes_routes_directions_stops_and_coordinates(self):
        counts = self.repository.replace_static_snapshot(self.routes, self.patterns, self.stops)
        self.assertEqual(counts, {"routes": 1, "directions": 2, "route_stops": 4, "stops": 3})
        found = self.repository.search_stops("甲站")
        self.assertEqual(found[0]["stop_uid"], "S1")
        self.assertEqual(found[0]["latitude"], 25.0)
        station_matches = self.repository.search_stops("台北車站")
        self.assertEqual(station_matches[0]["name_zh"], "臺北車站")
        directions = self.repository.route_directions("測試線")
        self.assertEqual([item["direction"] for item in directions], [0, 1])
        self.assertEqual([stop["stop_name"] for stop in directions[0]["stops"]], ["甲站", "乙站"])
        self.assertEqual([stop["stop_name"] for stop in directions[1]["stops"]], ["乙站", "甲站"])

    def test_empty_snapshot_does_not_delete_existing_cache(self):
        self.repository.replace_static_snapshot(self.routes, self.patterns, self.stops)
        with self.assertRaises(ValueError):
            self.repository.replace_static_snapshot([], self.patterns, self.stops)
        self.assertEqual(self.repository.summary()["routes"], 1)

    def test_stop_search_escapes_sql_wildcards(self):
        self.repository.replace_static_snapshot(self.routes, self.patterns, self.stops)
        self.assertEqual(self.repository.search_stops("%"), [])
        self.assertEqual(self.repository.search_stops("_"), [])

    def test_schedule_cache_preserves_tdx_rows_as_json(self):
        rows = [{"RouteName": {"Zh_tw": "284"}, "TripID": "T1",
                 "StopUID": "S1", "DepartureTime": "08:10:00", "Monday": 1}]
        self.assertEqual(self.repository.save_schedule("284", rows), 1)
        cached = self.repository.get_schedule("284")
        self.assertEqual(cached["rows"], rows)
        self.assertTrue(cached["fetched_at"])
        with self.assertRaises(ValueError):
            self.repository.save_schedule("284", [])
        self.assertEqual(self.repository.get_schedule("284")["rows"], rows)

    def test_static_candidates_find_direct_and_one_transfer(self):
        route2 = {
            "RouteUID": "R2", "RouteID": "2", "RouteName": {"Zh_tw": "轉乘線", "En": "Transfer"},
        }
        pattern2 = {
            "RouteUID": "R2", "RouteID": "2", "RouteName": {"Zh_tw": "轉乘線"},
            "SubRouteUID": "R2A", "SubRouteID": "2", "SubRouteName": {"Zh_tw": "轉乘線"},
            "Direction": 0, "Stops": [
                {"StopUID": "S2", "StopID": "2", "StopName": {"Zh_tw": "乙站"}, "StopSequence": 1},
                {"StopUID": "S3", "StopID": "3", "StopName": {"Zh_tw": "臺北車站"}, "StopSequence": 2},
            ],
        }
        duplicate_pattern = {**self.patterns[0], "SubRouteUID": "R1B", "SubRouteID": "1B"}
        self.repository.replace_static_snapshot(
            self.routes + [route2], self.patterns + [duplicate_pattern, pattern2], self.stops
        )

        direct = self.repository.find_static_candidates("甲站", "乙站")
        self.assertTrue(direct)
        self.assertEqual(direct[0]["transfers"], 0)
        self.assertEqual(direct[0]["legs"][0]["route_name"], "測試線")

        transfer = self.repository.find_static_candidates("甲站", "台北車站")
        self.assertTrue(transfer)
        self.assertEqual(transfer[0]["transfers"], 1)
        self.assertEqual([leg["route_name"] for leg in transfer[0]["legs"]], ["測試線", "轉乘線"])
        self.assertEqual(transfer[0]["transfer_station_id"], "ST2")
        equivalent_pair = [item for item in transfer
                           if [leg["route_name"] for leg in item["legs"]] == ["測試線", "轉乘線"]]
        self.assertEqual(len(equivalent_pair), 1)


if __name__ == "__main__":
    unittest.main()
