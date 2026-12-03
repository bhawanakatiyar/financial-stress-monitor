"""Pull the dashboard's series and write data.json, then prerender today's readings into index.html.

FRED (public CSV, no key): the four financial-system gauges, plus VIX, the high-yield spread and the S&P 500.
Tiingo (optional, free key in TIINGO_API_KEY): SPY, RSP, IWM and HYG prices for breadth and junk bonds.
Without the key, those parts show "not connected" and everything else still updates.

Run daily by .github/workflows/update-data.yml; safe to run by hand: python scripts/update_data.py
"""
import csv
import html as htmllib
import io
import json
import os
import re
import ssl
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data.json"
PAGE = ROOT / "index.html"
SITEMAP = ROOT / "sitemap.xml"
LEVELS = ROOT / "levels.json"
URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={id}&cosd={start}"
TIINGO = "https://api.tiingo.com/tiingo/daily/{t}/prices?startDate={start}"
ETFS = ["SPY", "RSP", "IWM", "HYG"]

# python.org builds on macOS ship without trusted root certificates, so HTTPS
# fails with CERTIFICATE_VERIFY_FAILED. Use certifi's bundle when available;
# otherwise (e.g. on GitHub Actions) fall back to the system store.
try:
    import certifi
    SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    SSL_CTX = ssl.create_default_context()

# ---- Rules. Keep in step with GAUGES and MARKET in index.html. ----
ZONES = {"repo": (5, 50), "sofr": (-10, 0), "dw": (10, 50), "stress": (0, 1)}
NAMES = {"repo": "Fed repo borrowing", "sofr": "SOFR vs the Fed ceiling", "dw": "Discount window loans",
         "stress": "St. Louis Fed Financial Stress Index"}
FMT = {"repo": lambda v: f"${v:.1f}B", "sofr": lambda v: f"{v:+d} bps" if v else "0 bps",
       "dw": lambda v: f"${v:.1f}B", "stress": lambda v: f"{v:.2f}"}


def get(url, headers=None):
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "financial-stress-monitor/1.0", **(headers or {})})
            with urllib.request.urlopen(req, timeout=60, context=SSL_CTX) as resp:
                return resp.read().decode("utf-8")
        except Exception as e:  # network hiccup: back off and retry
            print(f"{url.split('?')[0]} attempt {attempt + 1} failed: {e}", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Could not fetch {url.split('?')[0]}")


def fetch(series_id, start):
    rows = []
    for r in csv.reader(io.StringIO(get(URL.format(id=series_id, start=start.isoformat())))):
        if len(r) < 2 or r[0] in ("observation_date", "DATE"):
            continue
        v = r[1].strip()
        if v not in ("", "."):
            rows.append((r[0], float(v)))
    if not rows:
        raise ValueError(f"{series_id}: no rows returned")
    return rows


def fetch_etfs(start):
    """Adjusted closes from Tiingo, or None if the key is missing or the call fails.
    These raw prices stay in memory only: derive_etfs() turns them into the published numbers."""
    key = os.environ.get("TIINGO_API_KEY", "").strip()
    if not key:
        print("TIINGO_API_KEY not set: breadth and HYG stay as before", file=sys.stderr)
        return None
    out = {}
    try:
        for t in ETFS:
            rows = json.loads(get(TIINGO.format(t=t, start=start.isoformat()), {"Authorization": f"Token {key}"}))
            out[t] = [(r["date"][:10], r["adjClose"]) for r in rows if r.get("adjClose") is not None]
            if len(out[t]) < 60:
                raise ValueError(f"{t}: only {len(out[t])} rows")
        return out
    except Exception as e:
        print(f"Tiingo failed, keeping previous breadth and HYG: {e}", file=sys.stderr)
        return None


def derive_etfs(raw):
    """Publish only derived figures, never raw prices (data-licence friendly):
    breadth = 1-month return gap of RSP and IWM vs SPY, plus 6-month performance indexed to 100;
    hyg = % above or below its 50-day average."""
    ret = {t: (raw[t][-1][1] / raw[t][-22][1] - 1) * 100 for t in ("SPY", "RSP", "IWM")}
    idx = {}
    for t in ("SPY", "RSP", "IWM"):
        rows = raw[t][-126:]
        base = rows[0][1]
        idx[t] = [[d, round(v / base * 100, 2)] for d, v in rows]
    h = [v for _, v in raw["HYG"]]
    return {
        "breadth": {"date": raw["SPY"][-1][0], "lag": {t: round(ret[t] - ret["SPY"], 2) for t in ("RSP", "IWM")}, "idx": idx},
        "hyg": {"date": raw["HYG"][-1][0], "vs50": round((h[-1] / (sum(h[-50:]) / 50) - 1) * 100, 2)},
    }


def sma(values, n):
    return [None if i + 1 < n else sum(values[i + 1 - n:i + 1]) / n for i in range(len(values))]


def main():
    today = date.today()
    daily_start = today - timedelta(days=365)
    weekly_start = today - timedelta(days=550)
    previous = json.loads(OUT.read_text()) if OUT.exists() else {}

    series = {}
    series["repo"] = [[d, round(v, 3)] for d, v in fetch("RPONTTLD", daily_start)]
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

    series["hy"] = [[d, v] for d, v in fetch("BAMLH0A0HYM2", daily_start)]
    series["vix"] = [[d, v] for d, v in fetch("VIXCLS", daily_start)]

    # S&P 500 close with its 200-day average (needs ~10 months of history before the window).
    spx = fetch("SP500", today - timedelta(days=730))
    ma = sma([v for _, v in spx], 200)
    series["spx"] = [[d, round(v, 2), round(m, 2) if m else None] for (d, v), m in zip(spx, ma) if d >= daily_start.isoformat()]

    raw = fetch_etfs(daily_start - timedelta(days=100))
    derived = derive_etfs(raw) if raw else {k: previous.get("series", {}).get(k) for k in ("breadth", "hyg")}
    series.update({k: v for k, v in derived.items() if v})

    payload = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "series": series}
    OUT.write_text(json.dumps(payload, separators=(",", ":")))
    update_page(series, json.loads(LEVELS.read_text()), datetime.now(timezone.utc).date())
    print("Wrote", OUT, {k: (len(v), v[-1][0]) if isinstance(v, list) else v["date"] for k, v in series.items()})


# ---------------- market signal rules (mirror of MARKET in index.html) ----------------

def vix_signal(rows):
    vals = [v for _, v in rows]
    v, avg = vals[-1], sum(vals[-20:]) / len(vals[-20:])
    rising = v > avg
    if v > 30 or (v >= 20 and rising):
        lvl, desc = "stress", "Spiking" if v > 30 else "Rising"
    elif v < 20 and not rising:
        lvl, desc = "calm", "Low and settling"
    else:
        lvl, desc = "watch", "Low but rising" if rising else "Falling after a spike"
    return lvl, f"{v:.2f}, {desc.lower()} (20-day average {avg:.1f})", rows[-1][0]


def breadth_signal(b):
    if not b:
        return None
    lag = b["lag"]
    keep = sum(1 for t in lag if lag[t] >= -1)
    lvl, desc = {2: ("calm", "broad"), 1: ("watch", "mixed"), 0: ("stress", "narrow")}[keep]
    return lvl, f"{desc}: over 1 month RSP {lag['RSP']:+.1f} pts and IWM {lag['IWM']:+.1f} pts vs the S&P 500", b["date"]


def trend_signal(rows):
    d, c, m = rows[-1]
    pct = (c / m - 1) * 100
    lvl, desc = ("calm", "above trend") if pct > 1 else ("stress", "below trend") if pct < -1 else ("watch", "on the edge")
    return lvl, f"{c:,.0f}, {pct:+.1f}% vs its 200-day average of {m:,.0f} ({desc})", d


def junk_signal(rows, hyg):
    v, chg = rows[-1][1], rows[-1][1] - rows[-21][1]
    if v > 5.5 or chg >= 0.5:
        lvl, desc = "stress", "early warning: spreads widening"
    elif v >= 4 or chg >= 0.25:
        lvl, desc = "watch", "softening"
    else:
        lvl, desc = "calm", "recovering, confirming the rally" if chg < 0 else "steady"
    txt = f"high-yield spread {v:.2f}% ({chg:+.2f} pts over 20 days), {desc}"
    if hyg:
        txt += f"; HYG {hyg['vs50']:+.1f}% vs its 50-day average"
    return lvl, txt, rows[-1][0]


def levels_signal(rows, lv):
    d, c, _ = rows[-1]
    f, b = lv["floor"]["level"], lv["breakout"]["level"]
    if c > b:
        lvl, desc = "calm", f"above the {b:,.0f} breakout line"
    elif c < f:
        lvl, desc = "stress", f"below the {f:,.0f} floor"
    else:
        lvl, desc = "watch", f"inside the {f:,.0f}–{b:,.0f} range"
    return lvl, f"S&P 500 {c:,.0f}, {desc}", d


def nice_date(iso):
    d = date.fromisoformat(iso)
    return f"{d:%b} {d.day}, {d.year}"


def note(level):
    return f" ({level['note']})" if level.get("note") else ""


def tally(counts):
    return f"<b>{counts['stress']}</b> in stress, <b>{counts['watch']}</b> on watch, <b>{counts['calm']}</b> calm"


def update_page(series, lv, today):
    """Write the latest readings into index.html as plain text, so search engines
    and AI answer engines that don't run JavaScript still see today's numbers."""
    sys_counts = {"calm": 0, "watch": 0, "stress": 0}
    sys_parts = []
    for g in ZONES:
        r = series[g][-1]
        v = round((r[1] - r[2]) * 100) if g == "sofr" else r[1]
        calm, stress = ZONES[g]
        lvl = "calm" if v < calm else "stress" if v > stress else "watch"
        sys_counts[lvl] += 1
        sys_parts.append(f"{NAMES[g]} {FMT[g](v)} ({lvl}, {nice_date(r[0])})")

    signals = [("Fear gauge (VIX)", vix_signal(series["vix"])), ("Breadth", breadth_signal(series.get("breadth"))),
               ("S&P 500 vs 200-day average", trend_signal(series["spx"])), ("Junk bonds", junk_signal(series["hy"], series.get("hyg"))),
               ("Floor and ceiling", levels_signal(series["spx"], lv))]
    mk_counts = {"calm": 0, "watch": 0, "stress": 0}
    mk_parts = []
    for name, s in signals:
        if s is None:
            continue
        mk_counts[s[0]] += 1
        mk_parts.append(f"{name}: {s[1]} ({s[0]}, {nice_date(s[2])})")
    n_mk = sum(mk_counts.values())

    sys_verdict = ("Several gauges are flashing together. Check your cash buffer and leverage." if sys_counts["stress"] >= 2
                   else "Some gauges are elevated, but not enough together to signal a crisis." if sys_counts["watch"] + sys_counts["stress"]
                   else "Nothing is flashing.")
    mk_verdict = ("Several market signals are flashing warnings." if mk_counts["stress"] >= 2
                  else "The market's trend looks healthy across the board." if mk_counts["calm"] == n_mk
                  else "Market signals are mixed; watch for them to line up.")
    pending = "" if n_mk == 5 else " (breadth not connected yet)"

    f, b = lv["floor"], lv["breakout"]
    snaps = {
        "take": (f'<span class="tk">Financial system: {tally(sys_counts)}. {sys_verdict}</span> '
                 f'<span class="tk">Market signals: {tally(mk_counts)}{pending}. {mk_verdict}</span>'),
        "today": (f"As of {nice_date(today.isoformat())}: financial system health has {sys_counts['stress']} of 4 gauges in stress, "
                  f"{sys_counts['watch']} on watch and {sys_counts['calm']} calm. {sys_verdict} "
                  f"Market signals: {mk_counts['calm']} of {n_mk} calm, {mk_counts['watch']} on watch, {mk_counts['stress']} in stress{pending}. "
                  f"{mk_verdict} Latest readings: " + "; ".join(sys_parts + mk_parts) + "."),
        "levels": (f"The floor is {f['level']:,.0f}{note(f)} and the breakout line is {b['level']:,.0f}{note(b)}. "
                   "A close above the breakout line is Calm, between the two is Watch, and below the floor is Stress. "
                   "These levels are set by hand and updated as the chart changes."),
    }
    page = PAGE.read_text()
    for key, text in snaps.items():
        page = re.sub(rf"(<!--SNAP:{key}-->).*?(<!--/SNAP-->)", lambda m: m.group(1) + text + m.group(2), page, flags=re.S)
    page = re.sub(r'"dateModified": "[0-9-]+"', f'"dateModified": "{today.isoformat()}"', page)
    page = sync_faq_schema(page)
    PAGE.write_text(page)
    SITEMAP.write_text(re.sub(r"<lastmod>[0-9-]+</lastmod>", f"<lastmod>{today.isoformat()}</lastmod>", SITEMAP.read_text()))


def sync_faq_schema(page):
    """Rebuild the FAQPage structured data from the visible Q&A, so the two never drift apart."""
    faq = re.search(r'<section class="faq" id="faq">(.*?)</section>', page, re.S).group(1)
    text = lambda s: htmllib.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s))).strip()
    pairs = [(text(q), text(a)) for q, a in re.findall(r"<h3>(.*?)</h3>\s*<p[^>]*>(.*?)</p>", faq, re.S)]
    m = re.search(r'(<script type="application/ld\+json">\n)(.*?)(\n</script>)', page, re.S)
    ld = json.loads(m.group(2))
    for node in ld["@graph"]:
        if node["@type"] == "FAQPage":
            node["mainEntity"] = [{"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in pairs]
    return page[:m.start(2)] + json.dumps(ld, ensure_ascii=False, indent=1) + page[m.end(2):]


if __name__ == "__main__":
    main()
