#!/usr/bin/env python3
"""Find the cheapest nonstop flight dates, and track prices for saved trips.

Prices come from Google Flights through SerpApi (https://serpapi.com/google-flights-api).
Every date checked costs one API search, so scans refuse to exceed --max-searches.

Common commands:
    python3 scanner.py set-key                # save your SerpApi key once
    python3 scanner.py trip wedding           # price a saved trip for everyone travelling
    python3 scanner.py history wedding        # past prices for that trip
    python3 scanner.py schedule wedding       # check it automatically every week (Mac)
    python3 scanner.py update                 # download the latest version
    python3 scanner.py --start 2027-03-20 --end 2027-03-24 --nights 7 --grid
    python3 scanner.py --one-way --from PAR --to NYC --start 2027-03-30 --end 2027-04-02
    python3 scanner.py --demo                 # fake prices, no key needed
"""
from __future__ import annotations

import argparse
import csv
import getpass
import hashlib
import itertools
import json
import os
import plistlib
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

VERSION = "2.0"

NYC_AIRPORTS = "JFK,EWR,LGA"
LONDON_AIRPORTS = "LHR,LGW,LCY,STN,LTN"
PARIS_AIRPORTS = "CDG,ORY"
# Shortcuts for multi-airport cities; anything else is passed through as airport codes.
CITY_ALIASES = {"NYC": NYC_AIRPORTS, "LON": LONDON_AIRPORTS, "PAR": PARIS_AIRPORTS}
SERPAPI_URL = "https://serpapi.com/search.json"
KEY_PAGE = "https://serpapi.com/manage-api-key"
UPDATE_BASE = ("https://raw.githubusercontent.com/fernandez94/travel_projects/"
               "claude/nyc-london-flight-scanner-j0nj4d/flight_scanner/")
CACHE_HOURS = 6  # reuse a saved response this long, so an immediate re-run costs no searches

# Saved trips for `scanner.py trip NAME`. Add your own in ~/.flight_scanner/trips.json
# using the same shape; entries there replace or add to these.
DEFAULT_TRIPS = {
    "wedding": {
        "description": "London wedding, then home from Paris",
        "travelers": 2,
        "alert_below": 1700,  # total for everyone, in the scan currency
        "legs": [
            {"name": "Flight out", "from": "NYC", "to": "LON", "start": "2027-03-20", "end": "2027-03-24"},
            {"name": "Flight home", "from": "PAR", "to": "NYC", "start": "2027-03-30", "end": "2027-04-02"},
        ],
    },
}


def app_dir() -> Path:
    """Where the key, history, cache and trips live; outside the download so updates keep them."""
    return Path(os.environ.get("FLIGHT_SCANNER_HOME") or Path.home() / ".flight_scanner")


class ScanAborted(Exception):
    """A problem that affects every search (bad key, no searches left, no internet)."""


@dataclass(frozen=True)
class Fare:
    depart: date
    ret: date | None  # None for a one-way fare
    price: int
    airline: str
    route: str
    notes: str = ""  # e.g. "basic fare, carry-on costs extra" when Google Flights says so
    link: str = ""   # Google Flights page for this search

    @property
    def nights(self) -> int | None:
        return None if self.ret is None else (self.ret - self.depart).days


def money(amount: int, currency: str = "USD") -> str:
    return f"${amount:,}" if currency == "USD" else f"{amount:,} {currency}"


def parse_nights(spec: str) -> list[int]:
    """'7' -> [7]; '5-9' -> [5, 6, 7, 8, 9]."""
    lo, _, hi = spec.partition("-")
    lo_i, hi_i = int(lo), int(hi or lo)
    if lo_i < 1 or hi_i < lo_i:
        raise ValueError(f"bad nights range: {spec!r}")
    return list(range(lo_i, hi_i + 1))


def date_pairs(start: date, end: date, nights: list[int], step: int = 1) -> list[tuple[date, date]]:
    """All (depart, return) pairs with depart in [start, end] every `step` days."""
    pairs = []
    d = start
    while d <= end:
        pairs.extend((d, d + timedelta(days=n)) for n in nights)
        d += timedelta(days=step)
    return pairs


def one_way_dates(start: date, end: date, step: int = 1) -> list[tuple[date, None]]:
    """(depart, None) for every `step`-th day in [start, end]."""
    return [(start + timedelta(days=i), None) for i in range(0, (end - start).days + 1, step)]


def resolve_airports(spec: str) -> str:
    """'nyc' -> 'JFK,EWR,LGA'; ' phl , bos ' -> 'PHL,BOS'."""
    spec = spec.strip().upper()
    if spec in CITY_ALIASES:
        return CITY_ALIASES[spec]
    codes = [c.strip() for c in spec.split(",") if c.strip()]
    if not codes or any(len(c) != 3 or not c.isalpha() for c in codes):
        raise ValueError(f"expected 3-letter airport codes like PHL or JFK,EWR, got {spec!r}")
    return ",".join(codes)


def fare_notes(opt: dict) -> str:
    """Best-effort fare details from Google Flights' extension text; empty when it says nothing."""
    segs = opt.get("flights", [])
    texts = [t.lower() for t in opt.get("extensions", []) if isinstance(t, str)]
    for seg in segs:
        texts += [t.lower() for t in seg.get("extensions", []) if isinstance(t, str)]
    notes = []
    if any("basic economy" in t for t in texts) or any(
            "basic" in str(seg.get("travel_class", "")).lower() for seg in segs):
        notes.append("basic fare")
    if any("carry-on" in t and ("not included" in t or "fee" in t) for t in texts):
        notes.append("carry-on costs extra")
    if any(seg.get("often_delayed_by_over_30_min") for seg in segs):
        notes.append("often delayed 30+ min")
    return ", ".join(notes)


def cheapest_nonstop(payload: dict, depart: date, ret: date | None) -> Fare | None:
    """Pick the cheapest nonstop itinerary out of a SerpApi Google Flights response.

    For round trips, the listed price is the full round-trip fare; for one-way
    searches (ret=None) it is the one-way fare. We request stops=1 (nonstop
    only) but still double-check each option has one segment.
    """
    link = payload.get("search_metadata", {}).get("google_flights_url", "")
    best = None
    for opt in payload.get("best_flights", []) + payload.get("other_flights", []):
        segs = opt.get("flights", [])
        price = opt.get("price")
        if len(segs) != 1 or not isinstance(price, (int, float)):
            continue
        if best is None or price < best.price:
            seg = segs[0]
            best = Fare(
                depart=depart,
                ret=ret,
                price=int(price),
                airline=seg.get("airline", "?"),
                route=f"{seg.get('departure_airport', {}).get('id', '?')}"
                f"→{seg.get('arrival_airport', {}).get('id', '?')}",
                notes=fare_notes(opt),
                link=link,
            )
    return best


# --- API key -----------------------------------------------------------------

def key_file() -> Path:
    return app_dir() / "serpapi_key"


def find_api_key() -> tuple[str | None, str | None]:
    """(key, source): an `export SERPAPI_KEY` in this window wins over the saved key."""
    env = os.environ.get("SERPAPI_KEY", "").strip()
    if env:
        return env, "env"
    try:
        saved = key_file().read_text().strip()
    except OSError:
        saved = ""
    return (saved, "saved") if saved else (None, None)


def prompt_and_save_key() -> str:
    print(f"Paste your SerpApi key (find it at {KEY_PAGE}).")
    key = getpass.getpass("Key (nothing shows while you paste, that's normal): ").strip().strip("'\"")
    if not re.fullmatch(r"[A-Za-z0-9]{20,}", key):
        raise ScanAborted(f"That doesn't look like a SerpApi key. Copy it again from {KEY_PAGE} "
                          "and run: python3 scanner.py set-key")
    path = key_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(key + "\n")
    path.chmod(0o600)
    print(f"Saved. You won't need to enter it again on this Mac (stored in {path}).")
    return key


def require_api_key() -> tuple[str, str]:
    key, source = find_api_key()
    if key:
        return key, source
    if sys.stdin.isatty():
        print("No SerpApi key saved yet. Get a free one at https://serpapi.com")
        return prompt_and_save_key(), "saved"
    raise ScanAborted("No SerpApi key found. Run: python3 scanner.py set-key")


def fatal_api_message(status: int, message: str, key_source: str | None) -> str | None:
    """Errors that would fail every search, worded so the fix is obvious; None for the rest."""
    m = message.lower()
    if status in (401, 403) or "invalid api key" in m:
        if key_source == "env":
            return ("SerpApi rejected the key set with 'export SERPAPI_KEY' in this Terminal window. "
                    f"Copy it again from {KEY_PAGE}, run: python3 scanner.py set-key, "
                    "then run: unset SERPAPI_KEY")
        return f"SerpApi rejected your saved API key. Copy it again from {KEY_PAGE} and run: python3 scanner.py set-key"
    if status == 429 or "run out of searches" in m:
        return "Your SerpApi account has no searches left this month. Check your usage at https://serpapi.com/dashboard"
    return None


# --- price sources -------------------------------------------------------------

class SerpApiProvider:
    def __init__(self, api_key: str, currency: str, adults: int = 1, use_cache: bool = True,
                 origin: str = NYC_AIRPORTS, dest: str = LONDON_AIRPORTS, key_source: str | None = None):
        self.api_key = api_key
        self.origin = origin
        self.dest = dest
        self.currency = currency
        self.adults = adults
        self.use_cache = use_cache
        self.key_source = key_source
        self.fresh_calls = 0  # searches that went to SerpApi rather than the cache
        self._lock = threading.Lock()

    def _params(self, depart: date, ret: date | None) -> dict:
        params = {
            "engine": "google_flights",
            "departure_id": self.origin,
            "arrival_id": self.dest,
            "outbound_date": depart.isoformat(),
            "type": "2" if ret is None else "1",  # 2 = one way, 1 = round trip
            "stops": "1",  # nonstop only
            "currency": self.currency,
            "adults": str(self.adults),
            "hl": "en",
        }
        if ret is not None:
            params["return_date"] = ret.isoformat()
        return params

    def _fetch(self, params: dict) -> dict:
        url = SERPAPI_URL + "?" + urllib.parse.urlencode({**params, "api_key": self.api_key})
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                payload = json.load(resp)
        except urllib.error.HTTPError as exc:
            try:
                message = json.load(exc).get("error", "")
            except Exception:
                message = ""
            fatal = fatal_api_message(exc.code, message, self.key_source)
            if fatal:
                raise ScanAborted(fatal) from None
            raise RuntimeError(f"SerpApi error {exc.code}: {message or exc.reason}") from None
        except urllib.error.URLError as exc:
            raise ScanAborted(f"Couldn't reach SerpApi ({exc.reason}). "
                              "Check your internet connection and try again.") from None
        if "error" in payload:
            # "no results" is a normal outcome for dates with no nonstop service
            if "hasn't returned any results" in payload["error"]:
                return {}
            fatal = fatal_api_message(200, payload["error"], self.key_source)
            if fatal:
                raise ScanAborted(fatal)
            raise RuntimeError(f"SerpApi error: {payload['error']}")
        return payload

    def search(self, depart: date, ret: date | None) -> Fare | None:
        params = self._params(depart, ret)
        key = hashlib.sha1(json.dumps(params, sort_keys=True).encode()).hexdigest()
        cache_file = app_dir() / "cache" / f"{key}.json"
        fresh_enough = (cache_file.exists()
                        and time.time() - cache_file.stat().st_mtime < CACHE_HOURS * 3600)
        if self.use_cache and fresh_enough:
            payload = json.loads(cache_file.read_text())
        else:
            payload = self._fetch(params)
            with self._lock:
                self.fresh_calls += 1
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(payload))
        return cheapest_nonstop(payload, depart, ret)


class DemoProvider:
    """Deterministic fake fares so the tool can be tried without an API key."""

    def __init__(self, origin: str = NYC_AIRPORTS, dest: str = LONDON_AIRPORTS):
        self.route = f"{origin.split(',')[0]}→{dest.split(',')[0]}"

    def search(self, depart: date, ret: date | None) -> Fare | None:
        rng = random.Random(f"{depart}{ret}{self.route}")
        base = (520 if ret else 260) + 180 * (depart.month in (6, 7, 8, 12))
        weekday_bump = 60 if depart.weekday() in (4, 5, 6) else 0
        price = base + weekday_bump + rng.randint(0, 250)
        airline = rng.choice(["British Airways", "Virgin Atlantic", "JetBlue", "American", "Delta"])
        notes = "basic fare, carry-on costs extra" if rng.random() < 0.2 else ""
        return Fare(depart, ret, price, airline, self.route, notes)


def scan(provider, pairs: list[tuple[date, date | None]], workers: int = 4) -> list[Fare]:
    """Search every pair; skip dates that fail, but stop at once on a ScanAborted."""
    results = []
    stop = threading.Event()

    def search(pair):
        if stop.is_set():  # another date already hit a problem every search would hit
            return None
        try:
            return provider.search(*pair)
        except ScanAborted:
            stop.set()
            raise

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(search, pair): pair for pair in pairs}
        try:
            for fut in as_completed(futures):
                pair = futures[fut]
                try:
                    fare = fut.result()
                except ScanAborted:
                    raise
                except Exception as exc:  # keep scanning if a single date fails
                    print(f"  ! {pair[0]}{f' → {pair[1]}' if pair[1] else ''}: {exc}", file=sys.stderr)
                    continue
                if fare:
                    results.append(fare)
        except ScanAborted:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    return sorted(results, key=lambda f: (f.price, f.depart))


# --- price history -------------------------------------------------------------

HISTORY_FIELDS = ["checked_at", "search", "price", "depart", "return", "details"]


def history_file() -> Path:
    return app_dir() / "history.csv"


def read_history(search: str | None = None) -> list[dict]:
    try:
        with open(history_file(), newline="") as fh:
            rows = list(csv.DictReader(fh))
    except FileNotFoundError:
        return []
    return [r for r in rows if search is None or r["search"] == search]


def record_history(search: str, price: int, depart: date, ret: date | None, details: str) -> None:
    path = history_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists()
    with open(path, "a", newline="") as fh:
        writer = csv.DictWriter(fh, HISTORY_FIELDS)
        if is_new:
            writer.writeheader()
        writer.writerow({
            "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "search": search, "price": price, "depart": depart.isoformat(),
            "return": ret.isoformat() if ret else "", "details": details,
        })


def change_line(prev: dict | None, price: int, currency: str) -> str:
    if not prev:
        return "First check of this search. It's saved, so the next run will show the change."
    old = int(prev["price"])
    when = datetime.strptime(prev["checked_at"][:10], "%Y-%m-%d").strftime("%b %d")
    diff = price - old
    if diff == 0:
        return f"Same as your last check ({when})."
    return f"{'Down' if diff < 0 else 'Up'} {money(abs(diff), currency)} since your last check ({when}: {money(old, currency)})."


# --- output --------------------------------------------------------------------

def format_table(fares: list[Fare], currency: str, top: int) -> str:
    def extra(f):
        return f"  ({f.notes})" if f.notes else ""

    if fares and fares[0].ret is None:
        lines = [f"{'#':>3}  {'Depart':<15}  {'Price':>9}  Airline / route"]
        for i, f in enumerate(fares[:top], 1):
            lines.append(f"{i:>3}  {f.depart:%a %d %b %Y}  {f.price:>5} {currency}  {f.airline} {f.route}{extra(f)}")
        return "\n".join(lines)
    lines = [f"{'#':>3}  {'Depart':<15} {'Return':<15} {'Nights':>6}  {'Price':>9}  Airline / route"]
    for i, f in enumerate(fares[:top], 1):
        lines.append(
            f"{i:>3}  {f.depart:%a %d %b %Y} {f.ret:%a %d %b %Y} {f.nights:>6}  "
            f"{f.price:>5} {currency}  {f.airline} {f.route}{extra(f)}"
        )
    return "\n".join(lines)


def format_grid(fares: list[Fare], nights: list[int]) -> str:
    """Departure date × trip length price grid; '*' marks the overall cheapest."""
    by_key = {(f.depart, f.nights): f.price for f in fares}
    cheapest = min(by_key.values())
    departs = sorted({f.depart for f in fares})
    header = "Depart        " + "".join(f"{n:>7}n" for n in nights)
    rows = [header]
    for d in departs:
        cells = []
        for n in nights:
            p = by_key.get((d, n))
            cells.append(f"{'-':>8}" if p is None else f"{p:>7}{'*' if p == cheapest else ' '}")
        rows.append(f"{d:%a %d %b}    " + "".join(cells))
    return "\n".join(rows)


def notify(title: str, message: str) -> None:
    """Print the alert, and show it as a Mac notification when running on a Mac."""
    print(f"\nAlert: {message}")
    if sys.platform == "darwin":
        script = f"display notification {json.dumps(message)} with title {json.dumps(title)} sound name \"Glass\""
        subprocess.run(["osascript", "-e", script], check=False)


# --- commands ------------------------------------------------------------------

def cmd_scan(argv: list[str]) -> int:
    today = date.today()
    ap = argparse.ArgumentParser(
        prog="scanner.py",
        description="Find the cheapest nonstop flight dates (default: NYC ⇄ London round trips). "
                    "Other commands: trip, history, set-key, schedule, unschedule, update.")
    ap.add_argument("--one-way", action="store_true",
                    help="search one-way flights instead of round trips (--nights and return options don't apply)")
    ap.add_argument("--from", dest="origin", default="NYC",
                    help="origin airport code(s), e.g. PHL or JFK,EWR, or NYC / LON / PAR (default: NYC)")
    ap.add_argument("--to", dest="dest", default="LON",
                    help="destination airport code(s), e.g. LHR, or NYC / LON / PAR (default: LON = all London airports)")
    ap.add_argument("--start", type=date.fromisoformat, default=today + timedelta(days=14),
                    help="earliest departure date (YYYY-MM-DD, default: 2 weeks from today)")
    ap.add_argument("--end", type=date.fromisoformat, default=None,
                    help="latest departure date (default: start + 30 days)")
    ap.add_argument("--nights", default="7", help="trip length in nights, e.g. 7 or 5-9 (default: 7)")
    ap.add_argument("--return-from", type=date.fromisoformat, default=None,
                    help="only consider return flights on or after this date (YYYY-MM-DD)")
    ap.add_argument("--return-to", type=date.fromisoformat, default=None,
                    help="only consider return flights on or before this date (YYYY-MM-DD)")
    ap.add_argument("--step", type=int, default=1, help="check every Nth departure day (default: 1)")
    ap.add_argument("--currency", default="USD")
    ap.add_argument("--adults", type=int, default=1)
    ap.add_argument("--top", type=int, default=10, help="how many cheapest options to list")
    ap.add_argument("--max-searches", type=int, default=100,
                    help="abort if the scan needs more API searches than this (default: 100)")
    ap.add_argument("--no-cache", action="store_true",
                    help=f"always fetch new prices (results under {CACHE_HOURS} hours old are reused otherwise)")
    ap.add_argument("--grid", action="store_true", help="also print a date × nights price grid")
    ap.add_argument("--demo", action="store_true", help="use fake prices instead of calling the API")
    args = ap.parse_args(argv)

    end = args.end or args.start + timedelta(days=30)
    nights = parse_nights(args.nights)
    if end < args.start:
        ap.error("--end must be on or after --start")
    if args.start < today:
        ap.error("--start is in the past")

    try:
        origin, dest = resolve_airports(args.origin), resolve_airports(args.dest)
    except ValueError as exc:
        ap.error(str(exc))

    if args.one_way:
        if args.return_from or args.return_to:
            ap.error("--return-from/--return-to don't apply to --one-way searches")
        pairs = one_way_dates(args.start, end, args.step)
    else:
        pairs = [(d, r) for d, r in date_pairs(args.start, end, nights, args.step)
                 if (args.return_from is None or r >= args.return_from)
                 and (args.return_to is None or r <= args.return_to)]
    if not pairs:
        ap.error("no date combinations fit those departure dates, nights and return window")
    if args.demo:
        provider = DemoProvider(origin, dest)
    else:
        if len(pairs) > args.max_searches:
            ap.error(f"this scan needs {len(pairs)} searches (> --max-searches {args.max_searches}); "
                     "narrow the dates, use --step, or raise --max-searches")
        api_key, source = require_api_key()
        provider = SerpApiProvider(api_key, args.currency, args.adults, use_cache=not args.no_cache,
                                   origin=origin, dest=dest, key_source=source)

    kind = f"one-way flights {origin} → {dest}" if args.one_way else f"round trips {origin} ⇄ {dest}"
    trip = "" if args.one_way else f", {args.nights} nights"
    print(f"Scanning {len(pairs)} nonstop {kind} (depart {args.start} … {end}{trip})"
          f"{' [DEMO PRICES]' if args.demo else ''}\n")
    fares = scan(provider, pairs)
    if not fares:
        print("No nonstop fares found for those dates.")
        return 1

    print(format_table(fares, args.currency, args.top))
    if args.grid and not args.one_way:
        print("\n" + format_grid(fares, nights))
    best = fares[0]
    when = (f"{best.depart:%a %d %b} (one way)" if best.ret is None
            else f"{best.depart:%a %d %b} → {best.ret:%a %d %b} ({best.nights} nights)")
    print(f"\nCheapest: {when} for {best.price} {args.currency} on {best.airline}")
    if best.link:
        print(f"See it on Google Flights: {best.link}")

    if isinstance(provider, SerpApiProvider):
        if provider.fresh_calls == 0:
            print(f"(These are saved results from the last {CACHE_HOURS} hours. Add --no-cache for new prices.)")
        else:
            label = (f"{'one-way' if args.one_way else 'round trip'} {origin}>{dest} {args.start}..{end}"
                     + ("" if args.one_way else f" {args.nights}n")
                     + (f" back {args.return_from or ''}..{args.return_to or ''}"
                        if args.return_from or args.return_to else ""))
            prev = (read_history(label) or [None])[-1]
            print(change_line(prev, best.price, args.currency))
            record_history(label, best.price, best.depart, best.ret, f"{best.airline} {best.route}")
    return 0


def load_trips() -> dict:
    trips = json.loads(json.dumps(DEFAULT_TRIPS))  # a copy we can extend
    path = app_dir() / "trips.json"
    if path.exists():
        try:
            trips.update(json.loads(path.read_text()))
        except (OSError, ValueError) as exc:
            raise ScanAborted(f"Couldn't read your saved trips in {path}: {exc}")
    return trips


def best_combination(legs: list[list[Fare]], top: int = 10) -> tuple[Fare, ...] | None:
    """Cheapest pick of one fare per leg with each leg departing on or after the one before."""
    best = None
    for combo in itertools.product(*(fares[:top] for fares in legs)):
        if any(b.depart < a.depart for a, b in zip(combo, combo[1:])):
            continue
        if best is None or sum(f.price for f in combo) < sum(f.price for f in best):
            best = combo
    return best


def cmd_trip(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="scanner.py trip",
                                 description="Price a saved trip, leg by leg, for everyone travelling.")
    ap.add_argument("name", nargs="?", help="saved trip to check; leave out to list saved trips")
    ap.add_argument("--demo", action="store_true", help="use fake prices instead of calling the API")
    ap.add_argument("--notify", action="store_true",
                    help="alert (with a Mac notification) when the total drops or is under the alert price")
    ap.add_argument("--alert-below", type=int, help="alert price for the whole party (overrides the saved one)")
    ap.add_argument("--currency", default="USD")
    ap.add_argument("--top", type=int, default=3, help="options to show per leg (default: 3)")
    args = ap.parse_args(argv)

    trips = load_trips()
    if not args.name:
        print("Saved trips:")
        for name, t in trips.items():
            legs = "; ".join(f"{leg['from']}→{leg['to']} {leg['start']}..{leg.get('end', leg['start'])}"
                             for leg in t["legs"])
            print(f"  {name}: {t.get('description', '')} ({t.get('travelers', 1)} travelers) [{legs}]")
        print(f"\nCheck one with: python3 scanner.py trip NAME. Add your own in {app_dir() / 'trips.json'}.")
        return 0
    trip = trips.get(args.name)
    if trip is None:
        ap.error(f"no saved trip called {args.name!r}. Saved trips: {', '.join(trips)}")

    travelers = int(trip.get("travelers", 1))
    alert = args.alert_below if args.alert_below is not None else trip.get("alert_below")
    today = date.today()
    if not args.demo:
        api_key, source = require_api_key()

    print(f"Trip '{args.name}': {trip.get('description', '')} · {travelers} "
          f"traveler{'s' if travelers != 1 else ''}{' [DEMO PRICES]' if args.demo else ''}")
    results = []
    for leg in trip["legs"]:
        name = leg.get("name", f"{leg['from']} to {leg['to']}")
        try:
            origin, dest = resolve_airports(leg["from"]), resolve_airports(leg["to"])
        except ValueError as exc:
            raise ScanAborted(f"Trip '{args.name}', {name}: {exc}")
        start = max(date.fromisoformat(leg["start"]), today)
        end = date.fromisoformat(leg.get("end", leg["start"]))
        if end < start:
            raise ScanAborted(f"Trip '{args.name}', {name}: those dates have passed.")
        provider = (DemoProvider(origin, dest) if args.demo else
                    SerpApiProvider(api_key, args.currency, 1, use_cache=False,
                                    origin=origin, dest=dest, key_source=source))
        fares = scan(provider, one_way_dates(start, end))
        print(f"\n{name}: {origin} → {dest}, {start:%b %d} – {end:%b %d}")
        if not fares:
            print("  No nonstop flights found for these dates.")
            return 1
        for f in fares[:args.top]:
            print(f"  {f.depart:%a %b %d}  {money(f.price, args.currency):>8}  {f.airline} {f.route}"
                  f"{f'  ({f.notes})' if f.notes else ''}")
        results.append(fares)

    combo = best_combination(results)
    if combo is None:
        print("\nNo combination of these flights is in date order. Check the trip's dates.")
        return 1
    per_person = sum(f.price for f in combo)
    total = per_person * travelers
    print("\nCheapest combination")
    for leg, f in zip(trip["legs"], combo):
        print(f"  {leg.get('name', 'Flight'):<12} {f.depart:%a %b %d}  {money(f.price, args.currency):>8}  "
              f"{f.airline} {f.route}{f'  ({f.notes})' if f.notes else ''}")
    party = f"   Total for {travelers}: {money(total, args.currency)}" if travelers > 1 else ""
    print(f"  Per person: {money(per_person, args.currency)}{party}")

    label = f"trip:{args.name}"
    prev = None if args.demo else (read_history(label) or [None])[-1]
    if not args.demo:
        print("  " + change_line(prev, total, args.currency))
    below = alert is not None and total <= alert
    if alert is not None:
        print(f"  {'Below' if below else 'Above'} your alert price of {money(alert, args.currency)}.")
    links = [(leg.get("name", "Flight"), f.link) for leg, f in zip(trip["legs"], combo) if f.link]
    if links:
        print("\nOpen on Google Flights to book:")
        for name, link in links:
            print(f"  {name}: {link}")
    if not args.demo:
        record_history(label, total, combo[0].depart, combo[-1].depart,
                       "; ".join(f"{f.depart} {f.airline} {f.route}" for f in combo))

    dropped = prev is not None and total < int(prev["price"])
    if args.notify and (dropped or below):
        reasons = []
        if dropped:
            reasons.append(f"down {money(int(prev['price']) - total, args.currency)}")
        if below:
            reasons.append(f"under your {money(alert, args.currency)} alert")
        notify(f"Flights: {args.name}",
               f"{money(total, args.currency)} for {travelers} ({', '.join(reasons)})")
    return 0


def cmd_set_key(argv: list[str]) -> int:
    argparse.ArgumentParser(prog="scanner.py set-key", description="Save your SerpApi key on this computer.").parse_args(argv)
    prompt_and_save_key()
    if os.environ.get("SERPAPI_KEY"):
        print("Note: this Terminal window also has an 'export SERPAPI_KEY' set, which takes priority. "
              "Run 'unset SERPAPI_KEY' or open a new window to use the saved key.")
    return 0


def cmd_history(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="scanner.py history", description="Show past price checks.")
    ap.add_argument("trip", nargs="?", help="only show checks for this saved trip")
    args = ap.parse_args(argv)
    rows = read_history(f"trip:{args.trip}" if args.trip else None)
    if not rows:
        print("No saved price checks yet. They're recorded each time a scan or trip fetches new prices.")
        return 0
    for r in rows:
        dates = r["depart"] + (f" → {r['return']}" if r["return"] else "")
        print(f"{r['checked_at']}  {money(int(r['price'])):>8}  {r['search']}  ({dates})")
    return 0


WEEKDAYS = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]


def schedule_label(name: str) -> str:
    return "com.flightscanner." + re.sub(r"[^a-z0-9-]", "-", name.lower())


def cmd_schedule(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="scanner.py schedule",
                                 description="Check a saved trip automatically and get a notification when it drops.")
    ap.add_argument("name", help="saved trip to check")
    ap.add_argument("--every", choices=["weekly", "daily"], default="weekly")
    ap.add_argument("--day", choices=WEEKDAYS, default="mon", help="day for weekly checks (default: mon)")
    ap.add_argument("--at", default="09:00", help="time of day, 24-hour HH:MM (default: 09:00)")
    args = ap.parse_args(argv)

    trips = load_trips()
    if args.name not in trips:
        ap.error(f"no saved trip called {args.name!r}. Saved trips: {', '.join(trips)}")
    try:
        hour, minute = (int(x) for x in args.at.split(":"))
        assert 0 <= hour < 24 and 0 <= minute < 60
    except (ValueError, AssertionError):
        ap.error("--at must look like 09:00")

    log = app_dir() / f"{args.name}.log"
    searches = sum((date.fromisoformat(leg.get("end", leg["start"])) - date.fromisoformat(leg["start"])).days + 1
                   for leg in trips[args.name]["legs"])
    per_month = searches * (30 if args.every == "daily" else 4)
    when = f"every day at {args.at}" if args.every == "daily" else f"every {args.day.title()} at {args.at}"

    if sys.platform != "darwin":
        dow = "*" if args.every == "daily" else str(WEEKDAYS.index(args.day))
        print("Automatic scheduling is set up for Macs. On this computer, add this line with 'crontab -e':")
        print(f"{minute} {hour} * * {dow} {sys.executable} {Path(__file__).resolve()} trip {args.name} --notify >> {log} 2>&1")
        return 0

    if not key_file().exists():
        raise ScanAborted("Save your key first with: python3 scanner.py set-key "
                          "(scheduled checks can't see keys set with export).")

    # Run a copy kept in ~/.flight_scanner: macOS blocks background jobs from reading Downloads.
    app_dir().mkdir(parents=True, exist_ok=True)
    copy = app_dir() / "scanner.py"
    shutil.copy2(Path(__file__).resolve(), copy)
    interval = {"Hour": hour, "Minute": minute}
    if args.every == "weekly":
        interval["Weekday"] = WEEKDAYS.index(args.day)
    label = schedule_label(args.name)
    plist = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    plist.parent.mkdir(parents=True, exist_ok=True)
    with open(plist, "wb") as fh:
        plistlib.dump({
            "Label": label,
            "ProgramArguments": [sys.executable, str(copy), "trip", args.name, "--notify"],
            "StartCalendarInterval": interval,
            "StandardOutPath": str(log),
            "StandardErrorPath": str(log),
        }, fh)
    subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
    loaded = subprocess.run(["launchctl", "load", "-w", str(plist)], capture_output=True, text=True)
    if loaded.returncode != 0:
        raise ScanAborted(f"macOS didn't accept the schedule: {loaded.stderr.strip() or loaded.returncode}")

    print(f"Scheduled: trip '{args.name}' will be checked {when}.")
    print("You'll get a notification when the total drops or goes under the alert price.")
    print("If your Mac is asleep at that time, the check runs when it wakes up.")
    print(f"Each check uses {searches} searches, about {per_month} a month.")
    print(f"Results are logged to {log}. Past prices: python3 scanner.py history {args.name}")
    print(f"To stop: python3 scanner.py unschedule {args.name}")
    return 0


def cmd_unschedule(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="scanner.py unschedule", description="Stop automatic checks for a trip.")
    ap.add_argument("name")
    args = ap.parse_args(argv)
    plist = Path.home() / "Library" / "LaunchAgents" / f"{schedule_label(args.name)}.plist"
    if not plist.exists():
        print(f"Trip '{args.name}' isn't scheduled.")
        return 0
    subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
    plist.unlink()
    print(f"Stopped automatic checks for '{args.name}'.")
    return 0


def cmd_update(argv: list[str]) -> int:
    argparse.ArgumentParser(prog="scanner.py update", description="Download the latest version.").parse_args(argv)
    here = Path(__file__).resolve()
    try:
        with urllib.request.urlopen(UPDATE_BASE + "scanner.py", timeout=60) as resp:
            new = resp.read().decode("utf-8")
    except (urllib.error.URLError, UnicodeDecodeError) as exc:
        print(f"Couldn't download the update ({exc}). Your current version is unchanged.")
        return 1
    try:
        compile(new, "scanner.py", "exec")
    except SyntaxError:
        print("The downloaded file looks incomplete. Your current version is unchanged; try again later.")
        return 1
    if new == here.read_text():
        print(f"Already up to date (version {VERSION}).")
        return 0
    found = re.search(r'^VERSION = "([^"]+)"', new, re.M)
    backup = here.with_name(here.name + ".bak")
    shutil.copy2(here, backup)
    here.write_text(new)
    try:
        with urllib.request.urlopen(UPDATE_BASE + "README.md", timeout=60) as resp:
            (here.parent / "README.md").write_bytes(resp.read())
    except urllib.error.URLError:
        pass  # the instructions are nice to have; the scanner itself is what matters
    scheduled_copy = app_dir() / "scanner.py"
    if scheduled_copy.exists():
        scheduled_copy.write_text(new)
    print(f"Updated from version {VERSION} to {found.group(1) if found else 'the latest'}. "
          f"The previous version is saved as {backup.name}.")
    return 0


COMMANDS = {
    "trip": cmd_trip,
    "history": cmd_history,
    "set-key": cmd_set_key,
    "schedule": cmd_schedule,
    "unschedule": cmd_unschedule,
    "update": cmd_update,
}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        if argv and argv[0] in COMMANDS:
            return COMMANDS[argv[0]](argv[1:])
        return cmd_scan(argv)
    except ScanAborted as exc:
        print(f"\nStopped: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
