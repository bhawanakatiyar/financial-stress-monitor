"""Pull the dashboard's series and write data.json, then prerender today's readings into index.html.

Most series come from FRED: the official API when FRED_KEY is set (reliable from GitHub's servers),
otherwise the public CSV download (no key). That covers the four financial-system gauges,
plus VIX, the high-yield spread and the S&P 500. Breadth compares the equal-weight S&P 500 (RSP) and small caps (IWM)
with the S&P 500 (SPY) using Tiingo (needs TIINGO_KEY; daily closes plus today's IEX price during market hours).
Only the derived gaps and indexed lines are published, never raw ETF prices. The VIX adds Financial Modeling Prep's
quote (needs FMP_KEY) for today and any days FRED hasn't posted yet; FRED's close replaces it once published. Without a key, or if Tiingo fails,
breadth falls back to a FRED stand-in (Dow Jones Composite and Nasdaq-100 vs the S&P 500).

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
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data.json"
PAGE = ROOT / "index.html"
SITEMAP = ROOT / "sitemap.xml"
LEVELS = ROOT / "levels.json"
URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={id}&cosd={start}"
API = ("https://api.stlouisfed.org/fred/series/observations?series_id={id}&observation_start={start}"
       "&file_type=json&api_key={key}")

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


DOWN = set()  # hosts that already failed every retry this run; later calls to them fail fast


def get(url, headers=None):
    host = urllib.request.urlparse(url).netloc
    if host in DOWN:
        raise RuntimeError(f"{host} unreachable earlier in this run")
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "financial-stress-monitor/1.0", **(headers or {})})
            with urllib.request.urlopen(req, timeout=30, context=SSL_CTX) as resp:
                return resp.read().decode("utf-8")
        except Exception as e:  # network hiccup: back off and retry
            print(f"{url.split('?')[0]} attempt {attempt + 1} failed: {e}", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    DOWN.add(host)
    raise RuntimeError(f"Could not fetch {url.split('?')[0]}")


def fetch(series_id, start):
    key = os.environ.get("FRED_KEY", "").strip()
    if key:
        try:
            obs = json.loads(get(API.format(id=series_id, start=start.isoformat(), key=key)))["observations"]
            rows = [(o["date"], float(o["value"])) for o in obs if o["value"] not in ("", ".")]
            if rows:
                return rows
            raise ValueError("no rows")
        except Exception as e:  # API trouble: try the public CSV below
            print(f"{series_id}: FRED API failed ({e}); trying the CSV download", file=sys.stderr)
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


FMP = "https://financialmodelingprep.com/stable/{path}?symbol=%5EVIX{extra}&apikey={key}"


def fmp_vix(key, rows):
    """Extend FRED's VIX closes with FMP: daily closes for days FRED hasn't posted, then today's live quote.
    Returns (rows, filled dates, intraday timestamp or None)."""
    have = rows[-1][0]
    eod = json.loads(get(FMP.format(path="historical-price-eod/light", extra=f"&from={have}", key=key)))
    q = json.loads(get(FMP.format(path="quote", extra="", key=key)))[0]
    ts = datetime.fromtimestamp(q["timestamp"], NY)
    today = ts.date().isoformat()
    add = {e["date"]: round(float(e["price"]), 2) for e in eod if have < e["date"] < today}
    if today > have:
        add[today] = round(float(q["price"]), 2)
    live = today in add and ts.hour < 16  # before the 4 pm ET close the quote is still moving
    filled = sorted(add)
    return rows + [[d, add[d]] for d in filled], filled, ts.strftime("%Y-%m-%dT%H:%M%z") if live else None


def derive_breadth(lines, pairs, source, intraday=None):
    """1-month (21 trading days) return gaps on dates all lines share, plus 6-month performance indexed to 100.
    lines: [(key, name, short, rows)], base first. pairs: [(label, key_a, key_b)] -> gap = return(a) - return(b)."""
    data = {k: dict(rows) for k, _, _, rows in lines}
    days = [d for d, _ in lines[0][3] if all(d in v for v in data.values())]
    ret = lambda k: (data[k][days[-1]] / data[k][days[-22]] - 1) * 100
    win = days[-126:]
    return {"source": source, "date": days[-1], "intraday": intraday,
            "pairs": [{"label": label, "gap": round(ret(a) - ret(b), 2)} for label, a, b in pairs],
            "lines": [{"key": k, "name": name, "short": short,
                       "rows": [[d, round(data[k][d] / data[k][win[0]] * 100, 2)] for d in win]} for k, name, short, _ in lines]}


TIINGO = "https://api.tiingo.com"
NY = ZoneInfo("America/New_York")


def tiingo_prices(key, start):
    """Tiingo daily closes for SPY, RSP and IWM, plus today's IEX price while it's today in New York.
    Returns ({ticker: [(date, adjusted close)]}, {ticker: {date: close}}, intraday timestamp or None)."""
    auth = {"Authorization": f"Token {key}"}
    raw = {t: json.loads(get(f"{TIINGO}/tiingo/daily/{t}/prices?startDate={start}", auth)) for t in ("SPY", "RSP", "IWM")}
    rows = {t: [(r["date"][:10], r["adjClose"]) for r in v] for t, v in raw.items()}
    close = {t: {r["date"][:10]: r["close"] for r in v} for t, v in raw.items()}
    intraday = None
    try:
        live = {q["ticker"]: q for q in json.loads(get(f"{TIINGO}/iex/?tickers=SPY,RSP,IWM", auth))}
        stamps = [datetime.fromisoformat(live[t]["timestamp"]).astimezone(NY) for t in rows]
        today = datetime.now(NY).date().isoformat()
        last = {t: live[t].get("tngoLast") or live[t].get("last") for t in rows}
        if all(st.date().isoformat() == today for st in stamps) and all(last.values()) \
                and all(rows[t][-1][0] < today for t in rows):
            for t in rows:
                rows[t].append((today, float(last[t])))
                close[t][today] = float(last[t])
            intraday = min(stamps).strftime("%Y-%m-%dT%H:%M%z")
    except Exception as e:  # live prices are a bonus; daily closes are enough
        print(f"Tiingo IEX skipped: {e}", file=sys.stderr)
    return rows, close, intraday


def tiingo_breadth(rows, intraday):
    """RSP and IWM vs SPY."""
    return derive_breadth(
        [("SPY", "S&P 500 (SPY)", "SPY", rows["SPY"]), ("RSP", "Equal-weight S&P 500 (RSP)", "RSP", rows["RSP"]),
         ("IWM", "Small caps (IWM)", "IWM", rows["IWM"])],
        [("Equal-weight S&P 500 (RSP) vs S&P 500", "RSP", "SPY"), ("Small caps (IWM) vs S&P 500", "IWM", "SPY")],
        "tiingo", intraday)


def extend_spx(spx, spy_close, intraday):
    """FRED posts the S&P 500 a day or more late. For each later day Tiingo has (including today's live price),
    estimate the index as FRED's last official close scaled by SPY's move since that date. Returns (rows, estimated dates)."""
    base_d, base_v = spx[-1]
    if base_d not in spy_close:
        return spx, []
    later = sorted(d for d in spy_close if d > base_d)
    est = [(d, round(base_v * spy_close[d] / spy_close[base_d], 2)) for d in later]
    return spx + est, [d for d, _ in est]


def fred_breadth(spx, start):
    """Stand-in when Tiingo isn't available: does the Dow Jones Composite keep up with the S&P 500,
    and does the S&P 500 keep up with the Nasdaq-100?"""
    return derive_breadth(
        [("SPX", "S&P 500", "S&P", spx), ("NDX", "Nasdaq-100 (big tech)", "NDX", fetch("NASDAQ100", start)),
         ("DJCA", "Dow Composite (the rest)", "Dow", fetch("DJCA", start))],
        [("Dow Jones Composite vs S&P 500", "DJCA", "SPX"), ("S&P 500 vs Nasdaq-100", "SPX", "NDX")], "fred")


def sma(values, n):
    return [None if i + 1 < n else sum(values[i + 1 - n:i + 1]) / n for i in range(len(values))]


def main():
    today = date.today()
    daily_start = today - timedelta(days=365)
    weekly_start = today - timedelta(days=550)
    wide_start = daily_start - timedelta(days=60)
    old = json.loads(OUT.read_text())["series"] if OUT.exists() else {}
    series, stale = {}, []

    def build(key, fn):
        """Fetch one series; if its source is down, keep the last good copy so the rest still update."""
        try:
            series[key] = fn()
        except Exception as e:
            if key not in old:
                raise
            print(f"{key}: kept previous data ({e})", file=sys.stderr)
            series[key] = old[key]
            stale.append(key)

    build("repo", lambda: [[d, round(v, 3)] for d, v in fetch("RPONTTLD", daily_start)])
    build("stress", lambda: [[d, v] for d, v in fetch("STLFSI4", weekly_start)])
    # Discount window primary credit is reported in $ millions; store $ billions.
    build("dw", lambda: [[d, round(v / 1000, 3)] for d, v in fetch("WLCFLPCL", weekly_start)])

    def sofr():  # SOFR alongside the top of the Fed's target range on the same day
        ceiling, last, out = dict(fetch("DFEDTARU", daily_start - timedelta(days=10))), None, []
        for d, v in fetch("SOFR", daily_start):
            last = ceiling.get(d, last)
            if last is not None:
                out.append([d, v, last])
        return out
    build("sofr", sofr)
    build("hy", lambda: [[d, v] for d, v in fetch("BAMLH0A0HYM2", daily_start)])
    # VIX: FRED's official closes, extended with FMP for today (live) and any days FRED hasn't posted.
    try:
        vix = [[d, v] for d, v in fetch("VIXCLS", daily_start)]
    except Exception as e:  # FRED down: keep the previous official closes (drop earlier FMP fill-ins)
        filled_old = set(old.get("vix_live", {}).get("dates", []))
        vix = [r for r in old["vix"] if r[0] not in filled_old]
        print(f"vix: kept previous data ({e})", file=sys.stderr)
        stale.append("vix")
    vix_dates, vix_intraday = [], None
    fmp_key = os.environ.get("FMP_KEY", "").strip()
    if fmp_key:
        try:
            vix, vix_dates, vix_intraday = fmp_vix(fmp_key, vix)
        except Exception as e:
            print(f"FMP unavailable ({e}); VIX from FRED closes only", file=sys.stderr)
    series["vix"] = vix
    series["vix_live"] = {"dates": vix_dates, "intraday": vix_intraday}

    # S&P 500 official closes (FRED; ~2 years so the 200-day average is complete). If FRED is down, rebuild
    # from the last good data.json (official rows only) and reuse its stored 200-day averages.
    old_ma = {}
    try:
        spx = fetch("SP500", today - timedelta(days=730))
    except Exception as e:
        est_old = set(old.get("spx_est", {}).get("dates", []))
        spx = [(r[0], r[1]) for r in old["spx"] if r[0] not in est_old]
        old_ma = {r[0]: r[2] for r in old["spx"] if r[0] not in est_old}
        print(f"spx: kept previous official closes ({e})", file=sys.stderr)
        stale.append("spx")

    # Tiingo (RSP, IWM, SPY): breadth, plus a same-day S&P 500 estimate from SPY.
    key = os.environ.get("TIINGO_KEY", "").strip()
    est_dates, intraday = [], None
    try:
        if not key:
            raise RuntimeError("TIINGO_KEY not set")
        rows, close, intraday = tiingo_prices(key, wide_start.isoformat())
        series["breadth"] = tiingo_breadth(rows, intraday)
        spx, est_dates = extend_spx(spx, close["SPY"], intraday)
    except Exception as e:
        print(f"Tiingo unavailable ({e}); breadth from FRED stand-in, no S&P estimate", file=sys.stderr)
        build("breadth", lambda: fred_breadth([r for r in spx if r[0] >= wide_start.isoformat()], wide_start))

    ma = sma([v for _, v in spx], 200)
    series["spx"] = [[d, round(v, 2), round(m, 2) if m else old_ma.get(d)] for (d, v), m in zip(spx, ma)
                     if d >= daily_start.isoformat()]
    # Which S&P rows are estimates from SPY (not yet published by FRED), and whether the last one is intraday.
    series["spx_est"] = {"dates": est_dates, "intraday": intraday if est_dates and est_dates[-1] == (intraday or "")[:10] else None}

    payload = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "series": series}
    OUT.write_text(json.dumps(payload, separators=(",", ":")))
    update_page(series, json.loads(LEVELS.read_text()), datetime.now(timezone.utc).date())
    print("Wrote", OUT, {k: (len(v), v[-1][0]) if isinstance(v, list) else v.get("date", v.get("dates")) for k, v in series.items()})
    if stale:
        print("Kept previous data for:", ", ".join(stale), file=sys.stderr)


# ---------------- market signal rules (mirror of MARKET in index.html) ----------------

def vix_signal(rows, live=None):
    vals = [v for _, v in rows]
    v, avg = vals[-1], sum(vals[-20:]) / len(vals[-20:])
    rising = v > avg
    if v > 30 or (v >= 20 and rising):
        lvl, desc = "stress", "Spiking" if v > 30 else "Rising"
    elif v < 20 and not rising:
        lvl, desc = "calm", "Low and settling"
    else:
        lvl, desc = "watch", "Low but rising" if rising else "Falling after a spike"
    when = "intraday" if (live or {}).get("intraday") else "at the last close"
    return lvl, f"{v:.2f} {when}, {desc.lower()} (20-day average {avg:.1f})", rows[-1][0]


def breadth_signal(b):
    keep = sum(p["gap"] >= -1 for p in b["pairs"])
    lvl, desc = {2: ("calm", "broad"), 1: ("watch", "mixed"), 0: ("stress", "narrow")}[keep]
    when = "over 1 month, including today so far" if b.get("intraday") else "over 1 month"
    gaps = "; ".join(f"{p['label']} {round(p['gap'], 1) + 0:+.1f} pts" for p in b["pairs"])
    return lvl, f"{desc} ({when}): {gaps}", b["date"]


def spx_label(rows, est):
    """'7,257' for an official FRED close; 'about 7,281 (estimated from SPY, intraday)' for an estimate."""
    d, c = rows[-1][0], rows[-1][1]
    if d not in (est or {}).get("dates", []):
        return f"{c:,.0f}"
    return f"about {c:,.0f} ({'intraday ' if est.get('intraday') else ''}estimate from SPY)"


def trend_signal(rows, est=None):
    d, c, m = rows[-1]
    pct = (c / m - 1) * 100
    lvl, desc = ("calm", "above trend") if pct > 1 else ("stress", "below trend") if pct < -1 else ("watch", "on the edge")
    return lvl, f"{spx_label(rows, est)}, {pct:+.1f}% vs its 200-day average of {m:,.0f} ({desc})", d


def junk_signal(rows):
    v, chg = rows[-1][1], rows[-1][1] - rows[-21][1]
    if v > 5.5 or chg >= 0.5:
        lvl, desc = "stress", "early warning: spreads widening"
    elif v >= 4 or chg >= 0.25:
        lvl, desc = "watch", "softening"
    else:
        lvl, desc = "calm", "recovering, confirming the rally" if chg < 0 else "steady"
    txt = f"high-yield spread {v:.2f}% ({chg:+.2f} pts over 20 days), {desc}"
    return lvl, txt, rows[-1][0]


def levels_signal(rows, lv, est=None):
    d, c, _ = rows[-1]
    f, b = lv["floor"]["level"], lv["breakout"]["level"]
    if c > b:
        lvl, desc = "calm", f"above the {b:,.0f} breakout line"
    elif c < f:
        lvl, desc = "stress", f"below the {f:,.0f} floor"
    else:
        lvl, desc = "watch", f"inside the {f:,.0f}–{b:,.0f} range"
    return lvl, f"S&P 500 {spx_label(rows, est)}, {desc}", d


def nice_date(iso):
    d = date.fromisoformat(iso)
    return f"{d:%b} {d.day}, {d.year}"


def note(level):
    return f" ({level['note']})" if level.get("note") else ""


TL = {"red": "Stress", "amber": "Caution", "green": "All clear"}


def traffic_light(label, c, verdict):
    """Same markup as trafficLight() in index.html: red = 2+ in stress, amber = anything off calm, green = all calm."""
    light = "red" if c["stress"] >= 2 else "amber" if c["stress"] + c["watch"] else "green"
    tally_txt = f"{c['stress']} in stress, {c['watch']} on watch, {c['calm']} calm"
    lamp = lambda cls, k: f'<span class="lamp {cls}{" on" if light == cls else ""}"><b>{c[k]}</b></span>'
    return (f'<div class="tl" role="group" aria-label="{label}: {TL[light]}. {tally_txt}. {verdict}">'
            f'<div class="tl-box" aria-hidden="true">{lamp("red", "stress")}{lamp("amber", "watch")}{lamp("green", "calm")}</div>'
            f'<div class="tl-txt" aria-hidden="true"><p class="tl-h">{label}</p><p class="tl-s {light}">{TL[light]}</p>'
            f'<p class="tl-c">{tally_txt}</p><p class="tl-v">{verdict}</p></div></div>')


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

    signals = [("Fear gauge (VIX)", vix_signal(series["vix"], series.get("vix_live"))), ("Breadth", breadth_signal(series["breadth"])),
               ("S&P 500 vs 200-day average", trend_signal(series["spx"], series.get("spx_est"))), ("Junk bonds", junk_signal(series["hy"])),
               ("Floor and ceiling", levels_signal(series["spx"], lv, series.get("spx_est")))]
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

    f, b = lv["floor"], lv["breakout"]
    snaps = {
        "take": traffic_light("Financial system", sys_counts, sys_verdict) + traffic_light("Market signals", mk_counts, mk_verdict),
        "today": (f"As of {nice_date(today.isoformat())}: financial system health has {sys_counts['stress']} of 4 gauges in stress, "
                  f"{sys_counts['watch']} on watch and {sys_counts['calm']} calm. {sys_verdict} "
                  f"Market signals: {mk_counts['calm']} of {n_mk} calm, {mk_counts['watch']} on watch, {mk_counts['stress']} in stress. "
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
    # The site-wide block is the one with "@graph" (the Content section has its own ItemList block).
    m = next(m for m in re.finditer(r'(<script type="application/ld\+json">\n)(.*?)(\n</script>)', page, re.S) if '"@graph"' in m.group(2))
    ld = json.loads(m.group(2))
    for node in ld["@graph"]:
        if node["@type"] == "FAQPage":
            node["mainEntity"] = [{"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in pairs]
    return page[:m.start(2)] + json.dumps(ld, ensure_ascii=False, indent=1) + page[m.end(2):]


if __name__ == "__main__":
    main()
