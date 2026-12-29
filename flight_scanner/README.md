# Nonstop flight scanner

Finds the cheapest **nonstop** flight dates and tracks prices for trips you save.
Prices come from Google Flights through [SerpApi](https://serpapi.com/google-flights-api).
It uses only the Python standard library (Python 3.10+).

## First-time setup

1. Get a free API key at https://serpapi.com.
2. In Terminal, go to this folder and save the key once:
   ```bash
   python3 scanner.py set-key
   ```
   Paste the key when asked. Nothing shows while you paste, which is normal.
   The key is saved in `~/.flight_scanner/`, so you don't need `export SERPAPI_KEY` any more.

## Check a saved trip

```bash
python3 scanner.py trip            # list saved trips
python3 scanner.py trip wedding    # check one
```

For each leg, a trip check lists the cheapest dates, then shows:
- the cheapest combination, per person and for everyone travelling
- the change since the last check
- whether the total is under your alert price
- a Google Flights link for each flight, to book

Every check is saved, so `python3 scanner.py history wedding` shows how the price has moved.

Saved trips live in `~/.flight_scanner/trips.json` (the `wedding` trip is built in). To add one,
create that file using the same shape as `DEFAULT_TRIPS` in `scanner.py`, for example:

```json
{
  "summer": {
    "description": "Lisbon in June",
    "travelers": 2,
    "alert_below": 1200,
    "legs": [
      {"name": "Flight out",  "from": "NYC", "to": "LIS", "start": "2027-06-10", "end": "2027-06-14"},
      {"name": "Flight home", "from": "LIS", "to": "NYC", "start": "2027-06-20", "end": "2027-06-24"}
    ]
  }
}
```

## Automatic checks (Mac)

```bash
python3 scanner.py schedule wedding                        # every Monday at 9:00
python3 scanner.py schedule wedding --every daily --at 08:30
python3 scanner.py unschedule wedding                      # stop
```

You get a Mac notification when the total drops or goes under the alert price.
If the Mac is asleep at check time, the check runs when it wakes. Each check uses one search
per date in the trip, so the wedding trip uses 9 searches a check (about 36 a month weekly).

## Scan any route

```bash
# 7-night round trips departing any day in the next month (default NYC ⇄ London)
python3 scanner.py

# Round trips with a trip-length range and a price grid
python3 scanner.py --start 2027-03-18 --end 2027-03-24 --nights 4-17 \
    --return-from 2027-03-28 --return-to 2027-04-04 --step 2 --grid

# One-way flights, e.g. into London and home from Paris
python3 scanner.py --one-way --from NYC --to LON --start 2027-03-20 --end 2027-03-24
python3 scanner.py --one-way --from PAR --to NYC --start 2027-03-30 --end 2027-04-02

# Try it without a key (fake prices)
python3 scanner.py --demo
python3 scanner.py trip wedding --demo
```

| Flag | Default | Meaning |
|---|---|---|
| `--one-way` | off | One-way flights (one search per departure day) instead of round trips |
| `--from` | `NYC` (JFK,EWR,LGA) | Departure airport code(s); `NYC`, `LON`, `PAR` are shortcuts |
| `--to` | `LON` (all London airports) | Destination airport code(s), e.g. `LHR` or `PAR` |
| `--start` / `--end` | today+14d / start+30d | Range of departure dates |
| `--return-from` / `--return-to` | none | Only keep round trips that come back within this window |
| `--nights` | `7` | Round-trip length, e.g. `7` or `5-9` |
| `--step` | `1` | Check every Nth departure day |
| `--currency` | `USD` | Currency for prices |
| `--top` | `10` | How many of the cheapest options to list |
| `--grid` | off | Also print a departure-date × nights grid (round trips) |
| `--no-cache` | off | Always fetch new prices (otherwise results under 6 hours old are reused) |

Each date checked costs one API search. Scans stop before starting if they'd need more than
`--max-searches` (default 100).

Where Google Flights says so, results are marked *basic fare*, *carry-on costs extra* or
*often delayed 30+ min*. This is best-effort: no note doesn't guarantee a carry-on is included.

## Updating

```bash
python3 scanner.py update
```

Downloads the latest version over this one and keeps the old one as `scanner.py.bak`.
Your key, trips and price history are stored separately in `~/.flight_scanner/`, so they stay put.

## If something goes wrong

The scanner stops with a plain explanation when a problem affects every search:
- **Key rejected:** run `python3 scanner.py set-key` again with a freshly copied key.
  If you also used `export SERPAPI_KEY` in that window, run `unset SERPAPI_KEY`.
- **No searches left this month:** check your SerpApi dashboard.
- **No internet:** try again once you're connected.

## Tests

```bash
python3 -m unittest discover -s tests -v
```
