# Nonstop flight scanner (default NYC ⇄ London round trips)

Finds the cheapest **nonstop round-trip** dates from New York (JFK/EWR/LGA) to
London (LHR/LGW/LCY/STN/LTN). It checks every departure date and trip length
you give it, then ranks the fares from cheapest to most expensive.

Prices come from Google Flights through [SerpApi](https://serpapi.com/google-flights-api).
It uses only the Python standard library (Python 3.10+).

## Setup

1. Get a free API key at https://serpapi.com. The free plan covers a limited
   number of searches per month.
2. `export SERPAPI_KEY=your_key`

## Usage

```bash
# 7-night trips departing any day in the next month (default window)
python scanner.py

# Departures Nov 1 – Dec 15, trips of 5 to 9 nights, checking every 2nd day, with a price grid
python scanner.py --start 2026-11-01 --end 2026-12-15 --nights 5-9 --step 2 --grid --max-searches 200

# Fly from Philadelphia instead (use airport codes; separate several with commas)
python scanner.py --from PHL --start 2026-12-01 --end 2026-12-14

# Must be in London Mar 25-28: leave Mar 18-24, come back Mar 28-Apr 4
python scanner.py --start 2027-03-18 --end 2027-03-24 --nights 4-17 \
    --return-from 2027-03-28 --return-to 2027-04-04 --step 2 --grid

# One-way flights, e.g. into London and home from Paris (open-jaw): run one scan per direction
python scanner.py --one-way --from NYC --to LON --start 2027-03-20 --end 2027-03-24
python scanner.py --one-way --from PAR --to NYC --start 2027-03-30 --end 2027-04-02

# Try it without an API key (fake prices)
python scanner.py --demo --grid --nights 6-8
```

Each (departure date, trip length) pair costs **one API search**. For example,
30 departure days × 5 trip lengths = 150 searches. The scanner:
- refuses to run if a scan needs more than `--max-searches` searches (default 100)
- caches responses in `.cache/`, so running the same query again is free
  (use `--no-cache` to get fresh prices)

| Flag | Default | Meaning |
|---|---|---|
| `--one-way` | off | Search one-way flights (one search per departure day) instead of round trips |
| `--from` | `NYC` (JFK,EWR,LGA) | Departure airport code(s), e.g. `PHL` or `PHL,EWR`; `NYC`, `LON`, `PAR` are shortcuts |
| `--to` | `LON` (all London airports) | Destination airport code(s), e.g. `LHR` or `PAR` |
| `--start` / `--end` | today+14d / start+30d | Range of departure dates |
| `--return-from` / `--return-to` | none | Only keep trips that come back within this window (e.g. a fixed event) |
| `--nights` | `7` | Trip length, e.g. `7` or `5-9` |
| `--step` | `1` | Check every Nth departure day |
| `--currency` | `USD` | Currency for prices |
| `--adults` | `1` | Number of passengers |
| `--top` | `10` | How many of the cheapest options to list |
| `--grid` | off | Also print a departure-date × nights price grid |

## Tests

```bash
python -m unittest discover -s tests -v
```
