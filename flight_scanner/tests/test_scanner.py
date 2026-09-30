import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scanner  # noqa: E402


def option(price, segments):
    return {
        "price": price,
        "flights": [
            {"airline": a, "departure_airport": {"id": f}, "arrival_airport": {"id": t}}
            for a, f, t in segments
        ],
    }


class ParseNightsTest(unittest.TestCase):
    def test_single_and_range(self):
        self.assertEqual(scanner.parse_nights("7"), [7])
        self.assertEqual(scanner.parse_nights("5-7"), [5, 6, 7])

    def test_rejects_bad_range(self):
        with self.assertRaises(ValueError):
            scanner.parse_nights("9-5")


class ResolveAirportsTest(unittest.TestCase):
    def test_aliases_and_codes(self):
        self.assertEqual(scanner.resolve_airports("nyc"), "JFK,EWR,LGA")
        self.assertEqual(scanner.resolve_airports(" phl "), "PHL")
        self.assertEqual(scanner.resolve_airports("phl, bos"), "PHL,BOS")

    def test_rejects_city_names(self):
        with self.assertRaises(ValueError):
            scanner.resolve_airports("Philadelphia")


class DatePairsTest(unittest.TestCase):
    def test_pairs_with_step(self):
        pairs = scanner.date_pairs(date(2026, 11, 1), date(2026, 11, 5), [3, 4], step=2)
        self.assertEqual(len(pairs), 6)  # departs on 1st, 3rd, 5th × 2 lengths
        self.assertEqual(pairs[0], (date(2026, 11, 1), date(2026, 11, 4)))
        self.assertEqual(pairs[-1], (date(2026, 11, 5), date(2026, 11, 9)))


class CheapestNonstopTest(unittest.TestCase):
    d, r = date(2026, 11, 1), date(2026, 11, 8)

    def test_picks_cheapest_nonstop_ignoring_connections(self):
        payload = {
            "best_flights": [option(900, [("British Airways", "JFK", "LHR")])],
            "other_flights": [
                option(400, [("TAP", "EWR", "LIS"), ("TAP", "LIS", "LHR")]),  # connection
                option(650, [("Virgin Atlantic", "JFK", "LHR")]),
            ],
        }
        fare = scanner.cheapest_nonstop(payload, self.d, self.r)
        self.assertEqual((fare.price, fare.airline, fare.route), (650, "Virgin Atlantic", "JFK→LHR"))
        self.assertEqual(fare.nights, 7)

    def test_empty_payload(self):
        self.assertIsNone(scanner.cheapest_nonstop({}, self.d, self.r))


class ScanTest(unittest.TestCase):
    def test_sorted_by_price_and_failures_skipped(self):
        class Fake:
            def search(self, d, r):
                if d.day == 2:
                    raise RuntimeError("boom")
                return scanner.Fare(d, r, 1000 - d.day, "X", "JFK→LHR")

        pairs = scanner.date_pairs(date(2026, 11, 1), date(2026, 11, 3), [7])
        fares = scanner.scan(Fake(), pairs)
        self.assertEqual([f.depart.day for f in fares], [3, 1])

    def test_serpapi_uses_custom_airports(self):
        p = scanner.SerpApiProvider("k", "USD", 1, origin="PHL", dest="LHR")
        params = p._params(date(2026, 11, 1), date(2026, 11, 8))
        self.assertEqual((params["departure_id"], params["arrival_id"]), ("PHL", "LHR"))

    def test_demo_end_to_end(self):
        self.assertEqual(scanner.main(["--demo", "--start", "2099-01-01", "--end", "2099-01-05",
                                       "--nights", "6-8", "--grid"]), 0)


    def test_return_window_filters_pairs(self):
        seen = []

        class Recorder:
            def search(self, d, r):
                seen.append((d, r))
                return scanner.Fare(d, r, 500, "X", "JFK→LHR")

        orig = scanner.DemoProvider
        scanner.DemoProvider = lambda *a: Recorder()
        try:
            scanner.main(["--demo", "--start", "2099-03-20", "--end", "2099-03-24", "--nights", "3-10",
                          "--return-from", "2099-03-28", "--return-to", "2099-03-30"])
        finally:
            scanner.DemoProvider = orig
        self.assertTrue(seen)
        self.assertTrue(all(date(2099, 3, 28) <= r <= date(2099, 3, 30) for _, r in seen))
        self.assertEqual(len(seen), 15)  # 5 departure days x 3 valid return days

    def test_demo_from_philadelphia(self):
        self.assertEqual(scanner.main(["--demo", "--from", "PHL", "--start", "2099-01-01",
                                       "--end", "2099-01-03"]), 0)


if __name__ == "__main__":
    unittest.main()
