import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scanner  # noqa: E402


class TempHome(unittest.TestCase):
    """Point the scanner's key/history/cache folder at a temp dir and clear SERPAPI_KEY."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        patcher = mock.patch.dict(os.environ, {"FLIGHT_SCANNER_HOME": str(self.home)})
        patcher.start()
        os.environ.pop("SERPAPI_KEY", None)
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)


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

    def test_paris_alias(self):
        self.assertEqual(scanner.resolve_airports("par"), "CDG,ORY")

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


class ScanTest(TempHome):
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

    def test_serpapi_one_way_params(self):
        p = scanner.SerpApiProvider("k", "USD", 1, origin="CDG,ORY", dest="JFK,EWR,LGA")
        params = p._params(date(2027, 4, 1), None)
        self.assertEqual(params["type"], "2")
        self.assertNotIn("return_date", params)

    def test_one_way_dates_and_fare(self):
        pairs = scanner.one_way_dates(date(2027, 3, 30), date(2027, 4, 2))
        self.assertEqual(pairs, [(date(2027, 3, 30) + scanner.timedelta(days=i), None) for i in range(4)])
        payload = {"best_flights": [option(415, [("French Bee", "ORY", "EWR")])]}
        fare = scanner.cheapest_nonstop(payload, date(2027, 4, 1), None)
        self.assertEqual((fare.price, fare.nights, fare.route), (415, None, "ORY→EWR"))

    def test_demo_one_way_end_to_end(self):
        self.assertEqual(scanner.main(["--demo", "--one-way", "--from", "PAR", "--to", "NYC",
                                       "--start", "2099-03-30", "--end", "2099-04-02", "--grid"]), 0)

    def test_one_way_rejects_return_window(self):
        with self.assertRaises(SystemExit):
            scanner.main(["--demo", "--one-way", "--start", "2099-03-30", "--return-from", "2099-04-01"])

    def test_demo_from_philadelphia(self):
        self.assertEqual(scanner.main(["--demo", "--from", "PHL", "--start", "2099-01-01",
                                       "--end", "2099-01-03"]), 0)


class ErrorHandlingTest(TempHome):
    def test_fatal_messages(self):
        self.assertIn("set-key", scanner.fatal_api_message(401, "", "saved"))
        self.assertIn("unset SERPAPI_KEY", scanner.fatal_api_message(401, "", "env"))
        self.assertIn("rejected", scanner.fatal_api_message(200, "Invalid API key.", "saved"))
        self.assertIn("no searches left", scanner.fatal_api_message(429, "", "saved"))
        self.assertIsNone(scanner.fatal_api_message(500, "server busy", "saved"))

    def test_401_aborts_whole_scan(self):
        err = urllib.error.HTTPError("u", 401, "Unauthorized", {}, io.BytesIO(b'{"error": "Invalid API key."}'))
        p = scanner.SerpApiProvider("bad", "USD", origin="JFK", dest="LHR", key_source="saved")
        with mock.patch("urllib.request.urlopen", side_effect=err) as urlopen:
            with self.assertRaises(scanner.ScanAborted) as ctx:
                scanner.scan(p, scanner.one_way_dates(date(2099, 3, 20), date(2099, 3, 30)), workers=1)
        self.assertIn("rejected your saved API key", str(ctx.exception))
        self.assertLess(urlopen.call_count, 11)  # stopped early instead of trying every date

    def test_main_reports_stop_reason(self):
        (self.home / "serpapi_key").write_text("x" * 30)
        err = urllib.error.HTTPError("u", 401, "Unauthorized", {}, io.BytesIO(b"{}"))
        with mock.patch("urllib.request.urlopen", side_effect=err), redirect_stdout(io.StringIO()):
            with mock.patch("sys.stderr", new=io.StringIO()) as stderr:
                code = scanner.main(["--one-way", "--start", "2099-03-20", "--end", "2099-03-21"])
        self.assertEqual(code, 2)
        self.assertIn("Stopped: SerpApi rejected", stderr.getvalue())


class ApiKeyTest(TempHome):
    def test_saved_key_used_and_env_wins(self):
        self.assertEqual(scanner.find_api_key(), (None, None))
        (self.home / "serpapi_key").write_text("saved123\n")
        self.assertEqual(scanner.find_api_key(), ("saved123", "saved"))
        with mock.patch.dict(os.environ, {"SERPAPI_KEY": "env456"}):
            self.assertEqual(scanner.find_api_key(), ("env456", "env"))

    def test_set_key_saves_privately(self):
        with mock.patch("getpass.getpass", return_value=" " + "a1" * 16 + " "), redirect_stdout(io.StringIO()):
            self.assertEqual(scanner.main(["set-key"]), 0)
        path = self.home / "serpapi_key"
        self.assertEqual(path.read_text().strip(), "a1" * 16)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_set_key_rejects_garbage(self):
        with mock.patch("getpass.getpass", return_value="not a key"), redirect_stdout(io.StringIO()), \
                mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(scanner.main(["set-key"]), 2)
        self.assertFalse((self.home / "serpapi_key").exists())


class CacheTest(TempHome):
    def test_reuses_recent_results_and_refetches_old_ones(self):
        p = scanner.SerpApiProvider("k", "USD", origin="JFK", dest="LHR")
        payload = {"best_flights": [option(400, [("Delta", "JFK", "LHR")])]}
        with mock.patch.object(p, "_fetch", return_value=payload) as fetch:
            p.search(date(2099, 3, 20), None)
            p.search(date(2099, 3, 20), None)
            self.assertEqual(fetch.call_count, 1)
            for f in (self.home / "cache").iterdir():
                old = time.time() - (scanner.CACHE_HOURS + 1) * 3600
                os.utime(f, (old, old))
            p.search(date(2099, 3, 20), None)
            self.assertEqual(fetch.call_count, 2)
        self.assertEqual(p.fresh_calls, 2)


class FareDetailsTest(unittest.TestCase):
    def test_link_and_notes(self):
        opt = option(409, [("United", "EWR", "LHR")])
        opt["extensions"] = ["Carry-on bag not included"]
        opt["flights"][0]["travel_class"] = "Basic Economy"
        opt["flights"][0]["often_delayed_by_over_30_min"] = True
        payload = {"search_metadata": {"google_flights_url": "https://g.co/f"}, "best_flights": [opt]}
        fare = scanner.cheapest_nonstop(payload, date(2099, 3, 22), None)
        self.assertEqual(fare.link, "https://g.co/f")
        self.assertEqual(fare.notes, "basic fare, carry-on costs extra, often delayed 30+ min")

    def test_no_notes_when_nothing_said(self):
        self.assertEqual(scanner.fare_notes(option(409, [("KLM", "JFK", "LHR")])), "")


class HistoryTest(TempHome):
    def test_record_and_compare(self):
        self.assertIn("First check", scanner.change_line(None, 900, "USD"))
        scanner.record_history("trip:x", 1654, date(2099, 3, 22), date(2099, 4, 1), "a; b")
        prev = scanner.read_history("trip:x")[-1]
        self.assertEqual(prev["price"], "1654")
        self.assertIn("Down $24 since your last check", scanner.change_line(prev, 1630, "USD"))
        self.assertIn("Up $6", scanner.change_line(prev, 1660, "USD"))
        self.assertIn("Same as", scanner.change_line(prev, 1654, "USD"))
        self.assertEqual(scanner.read_history("trip:other"), [])


class TripTest(TempHome):
    def setUp(self):
        super().setUp()
        (self.home / "trips.json").write_text(json.dumps({"test": {
            "description": "Test trip", "travelers": 2, "alert_below": 99999,
            "legs": [{"name": "Out", "from": "NYC", "to": "LON", "start": "2099-03-20", "end": "2099-03-22"},
                     {"name": "Home", "from": "PAR", "to": "NYC", "start": "2099-03-30", "end": "2099-04-01"}]}}))

    def test_best_combination_respects_order(self):
        f = lambda d, p: scanner.Fare(date(2099, 3, d), None, p, "X", "A→B")
        legs = [[f(25, 100), f(20, 300)], [f(22, 100), f(28, 150)]]
        combo = scanner.best_combination(legs)
        self.assertEqual([(x.depart.day, x.price) for x in combo], [(25, 100), (28, 150)])

    def test_list_includes_default_and_custom(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(scanner.main(["trip"]), 0)
        self.assertIn("wedding:", out.getvalue())
        self.assertIn("test:", out.getvalue())

    def test_demo_trip_totals_for_party_and_alerts(self):
        with redirect_stdout(io.StringIO()) as out, mock.patch("subprocess.run"):
            self.assertEqual(scanner.main(["trip", "test", "--demo", "--notify"]), 0)
        text = out.getvalue()
        self.assertIn("Total for 2:", text)
        self.assertIn("Below your alert price", text)
        self.assertIn("Alert:", text)
        self.assertFalse((self.home / "history.csv").exists())  # demo prices aren't recorded

    def test_live_trip_records_history_and_links(self):
        (self.home / "serpapi_key").write_text("k" * 30)
        payload = {"search_metadata": {"google_flights_url": "https://g.co/x"},
                   "best_flights": [option(400, [("Delta", "JFK", "LHR")])]}
        with mock.patch.object(scanner.SerpApiProvider, "_fetch", return_value=payload), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(scanner.main(["trip", "test"]), 0)
        self.assertIn("Total for 2: $1,600", out.getvalue())
        self.assertIn("https://g.co/x", out.getvalue())
        self.assertEqual(scanner.read_history("trip:test")[-1]["price"], "1600")

    def test_unknown_trip(self):
        with self.assertRaises(SystemExit), mock.patch("sys.stderr", new=io.StringIO()):
            scanner.main(["trip", "nope", "--demo"])


class UpdateTest(TempHome):
    def test_update_replaces_file_and_keeps_backup(self):
        target = self.home / "scanner.py"
        target.write_text('VERSION = "1.0"\n')
        new = 'VERSION = "9.9"\nprint("hi")\n'

        def fake_urlopen(url, timeout=60):
            body = new.encode() if url.endswith("scanner.py") else b"# readme"
            return io.BytesIO(body)

        with mock.patch.object(scanner, "__file__", str(target)), \
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(scanner.main(["update"]), 0)
        self.assertEqual(target.read_text(), new)
        self.assertEqual((self.home / "scanner.py.bak").read_text(), 'VERSION = "1.0"\n')
        self.assertIn("to 9.9", out.getvalue())

    def test_update_refuses_broken_download(self):
        target = self.home / "scanner.py"
        target.write_text("ok = 1\n")
        with mock.patch.object(scanner, "__file__", str(target)), \
                mock.patch("urllib.request.urlopen", return_value=io.BytesIO(b"def broken(:")), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(scanner.main(["update"]), 1)
        self.assertEqual(target.read_text(), "ok = 1\n")


if __name__ == "__main__":
    unittest.main()
