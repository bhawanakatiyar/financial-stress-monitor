"""Pull the six financial-stress series from FRED and write data.json.

Uses FRED's public CSV download (no API key needed). Run daily by
.github/workflows/update-data.yml; safe to run by hand: python scripts/update_data.py
"""
import csv
import io
import json
import ssl
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data.json"
URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={id}&cosd={start}"

# python.org builds on macOS ship without trusted root certificates, so HTTPS
# fails with CERTIFICATE_VERIFY_FAILED. Use certifi's bundle when available;
# otherwise (e.g. on GitHub Actions) fall back to the system store.
try:
    import certifi
    SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    SSL_CTX = ssl.create_default_context()


def fetch(series_id, start):
    url = URL.format(id=series_id, start=start.isoformat())
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "financial-stress-monitor/1.0"})
            with urllib.request.urlopen(req, timeout=60, context=SSL_CTX) as resp:
                text = resp.read().decode("utf-8")
            rows = []
            for r in csv.reader(io.StringIO(text)):
                if len(r) < 2 or r[0] in ("observation_date", "DATE"):
                    continue
                v = r[1].strip()
                if v in ("", "."):
                    continue
                rows.append((r[0], float(v)))
            if not rows:
                raise ValueError(f"{series_id}: no rows returned")
            return rows
        except Exception as e:  # network hiccup: back off and retry
            print(f"{series_id} attempt {attempt + 1} failed: {e}", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Could not fetch {series_id}")


def main():
    today = date.today()
    daily_start = today - timedelta(days=365)
    weekly_start = today - timedelta(days=550)

    series = {}
    series["repo"] = [[d, round(v, 3)] for d, v in fetch("RPONTTLD", daily_start)]
    series["hy"] = [[d, v] for d, v in fetch("BAMLH0A0HYM2", daily_start)]
    series["vix"] = [[d, v] for d, v in fetch("VIXCLS", daily_start)]
    series["stress"] = [[d, v] for d, v in fetch("STLFSI4", weekly_start)]
    # Discount window primary credit is reported in $ millions; store $ billions.
    series["dw"] = [[d, round(v / 1000, 3)] for d, v in fetch("WLCFLPCL", weekly_start)]

    # SOFR alongside the top of the Fed's target range on the same day.
    ceiling = dict(fetch("DFEDTARU", daily_start - timedelta(days=10)))
    last_ceiling = None
    sofr = []
    for d, v in fetch("SOFR", daily_start):
        last_ceiling = ceiling.get(d, last_ceiling)
        if last_ceiling is not None:
            sofr.append([d, v, last_ceiling])
    series["sofr"] = sofr

    payload = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "series": series}
    OUT.write_text(json.dumps(payload, separators=(",", ":")))
    print("Wrote", OUT, {k: (len(v), v[-1][0]) for k, v in series.items()})


if __name__ == "__main__":
    main()
