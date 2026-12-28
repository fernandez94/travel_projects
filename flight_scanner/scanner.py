#!/usr/bin/env python3
"""Scan for the cheapest nonstop round-trip dates between two cities (default NYC ⇄ London).

Uses SerpApi's Google Flights engine (https://serpapi.com/google-flights-api).
Every (departure date, trip length) combination costs one API search, so the
scanner caches responses on disk and refuses to exceed --max-searches.

Usage:
    export SERPAPI_KEY=...
    python scanner.py --start 2026-11-01 --end 2026-12-15 --nights 5-9
    python scanner.py --from PHL --start 2026-11-01   # from Philadelphia instead
    python scanner.py --one-way --from PAR --to NYC --start 2027-03-30 --end 2027-04-02
    python scanner.py --demo          # fake prices, no API key needed
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

NYC_AIRPORTS = "JFK,EWR,LGA"
LONDON_AIRPORTS = "LHR,LGW,LCY,STN,LTN"
PARIS_AIRPORTS = "CDG,ORY"
# Shortcuts for multi-airport cities; anything else is passed through as airport codes.
CITY_ALIASES = {"NYC": NYC_AIRPORTS, "LON": LONDON_AIRPORTS, "PAR": PARIS_AIRPORTS}
SERPAPI_URL = "https://serpapi.com/search.json"
CACHE_DIR = Path(__file__).parent / ".cache"


@dataclass(frozen=True)
class Fare:
    depart: date
    ret: date | None  # None for a one-way fare
    price: int
    airline: str
    route: str

    @property
    def nights(self) -> int | None:
        return None if self.ret is None else (self.ret - self.depart).days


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


def cheapest_nonstop(payload: dict, depart: date, ret: date | None) -> Fare | None:
    """Pick the cheapest nonstop itinerary out of a SerpApi Google Flights response.

    For round trips, the listed price is the full round-trip fare; for one-way
    searches (ret=None) it is the one-way fare. We request
    stops=1 (nonstop only) but still double-check each option has one segment.
    """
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
            )
    return best


class SerpApiProvider:
    def __init__(self, api_key: str, currency: str, adults: int, use_cache: bool = True,
                 origin: str = NYC_AIRPORTS, dest: str = LONDON_AIRPORTS):
        self.api_key = api_key
        self.origin = origin
        self.dest = dest
        self.currency = currency
        self.adults = adults
        self.use_cache = use_cache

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

    def search(self, depart: date, ret: date | None) -> Fare | None:
        params = self._params(depart, ret)
        key = hashlib.sha1(json.dumps(params, sort_keys=True).encode()).hexdigest()
        cache_file = CACHE_DIR / f"{key}.json"
        if self.use_cache and cache_file.exists():
            payload = json.loads(cache_file.read_text())
        else:
            url = SERPAPI_URL + "?" + urllib.parse.urlencode({**params, "api_key": self.api_key})
            with urllib.request.urlopen(url, timeout=60) as resp:
                payload = json.load(resp)
            if "error" in payload:
                # "no results" is a normal outcome for dates with no nonstop service
                if "hasn't returned any results" in payload["error"]:
                    payload = {}
                else:
                    raise RuntimeError(f"SerpApi error: {payload['error']}")
            CACHE_DIR.mkdir(exist_ok=True)
            cache_file.write_text(json.dumps(payload))
        return cheapest_nonstop(payload, depart, ret)


class DemoProvider:
    """Deterministic fake fares so the tool can be tried without an API key."""

    def __init__(self, origin: str = NYC_AIRPORTS, dest: str = LONDON_AIRPORTS):
        self.route = f"{origin.split(',')[0]}→{dest.split(',')[0]}"

    def search(self, depart: date, ret: date | None) -> Fare | None:
        rng = random.Random(f"{depart}{ret}")
        base = (520 if ret else 260) + 180 * (depart.month in (6, 7, 8, 12))
        weekday_bump = 60 if depart.weekday() in (4, 5, 6) else 0
        price = base + weekday_bump + rng.randint(0, 250)
        airline = rng.choice(["British Airways", "Virgin Atlantic", "JetBlue", "American", "Delta"])
        return Fare(depart, ret, price, airline, self.route)


def scan(provider, pairs: list[tuple[date, date]], workers: int = 4) -> list[Fare]:
    def one(pair):
        try:
            return provider.search(*pair)
        except Exception as exc:  # keep scanning if a single date fails
            print(f"  ! {pair[0]}{f' → {pair[1]}' if pair[1] else ''}: {exc}", file=sys.stderr)
            return None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(one, pairs))
    return sorted((f for f in results if f), key=lambda f: (f.price, f.depart))


def format_table(fares: list[Fare], currency: str, top: int) -> str:
    if fares and fares[0].ret is None:
        lines = [f"{'#':>3}  {'Depart':<15}  {'Price':>9}  Airline / route"]
        for i, f in enumerate(fares[:top], 1):
            lines.append(f"{i:>3}  {f.depart:%a %d %b %Y}  {f.price:>5} {currency}  {f.airline} {f.route}")
        return "\n".join(lines)
    lines = [f"{'#':>3}  {'Depart':<15} {'Return':<15} {'Nights':>6}  {'Price':>9}  Airline / route"]
    for i, f in enumerate(fares[:top], 1):
        lines.append(
            f"{i:>3}  {f.depart:%a %d %b %Y} {f.ret:%a %d %b %Y} {f.nights:>6}  "
            f"{f.price:>5} {currency}  {f.airline} {f.route}"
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


def main(argv: list[str] | None = None) -> int:
    today = date.today()
    ap = argparse.ArgumentParser(description="Find the cheapest nonstop flight dates (default: NYC ⇄ London round trips).")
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
    ap.add_argument("--no-cache", action="store_true", help="ignore cached API responses")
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
        api_key = os.environ.get("SERPAPI_KEY")
        if not api_key:
            ap.error("set SERPAPI_KEY (free key at https://serpapi.com) or run with --demo")
        if len(pairs) > args.max_searches:
            ap.error(f"this scan needs {len(pairs)} searches (> --max-searches {args.max_searches}); "
                     "narrow the dates, use --step, or raise --max-searches")
        provider = SerpApiProvider(api_key, args.currency, args.adults, use_cache=not args.no_cache,
                                   origin=origin, dest=dest)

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
    return 0


if __name__ == "__main__":
    sys.exit(main())
