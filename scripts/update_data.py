"""Pull the dashboard's series and write data.json, then prerender today's readings into index.html.

Everything comes from FRED's public CSV download (no API key): the four financial-system gauges,
plus VIX, the high-yield spread, the S&P 500, the Nasdaq-100 and the Dow Jones Composite.

Run daily by .github/workflows/update-data.yml; safe to run by hand: python scripts/update_data.py
"""
import csv
import html as htmllib
import io
import json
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


def derive_breadth(spx, ndx, djca):
    """Breadth proxy, "big tech vs the rest": 1-month (21 trading days) return gaps on dates all three share,
    plus 6-month performance indexed to 100 for the chart."""
    a, n, d = dict(spx), dict(ndx), dict(djca)
    days = [x for x, _ in spx if x in n and x in d]
    ret = lambda s: (s[days[-1]] / s[days[-22]] - 1) * 100
    win = days[-126:]
    idx = lambda s: [[x, round(s[x] / s[win[0]] * 100, 2)] for x in win]
    return {"date": days[-1], "rest": round(ret(d) - ret(a), 2), "vs_tech": round(ret(a) - ret(n), 2),
            "idx": {"SPX": idx(a), "NDX": idx(n), "DJCA": idx(d)}}


def sma(values, n):
    return [None if i + 1 < n else sum(values[i + 1 - n:i + 1]) / n for i in range(len(values))]


def main():
    today = date.today()
    daily_start = today - timedelta(days=365)
    weekly_start = today - timedelta(days=550)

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

    # Breadth proxy: does the rest of the market (Dow Jones Composite) keep up, and does the S&P keep up with big tech (Nasdaq-100)?
    wide_start = daily_start - timedelta(days=60)
    series["breadth"] = derive_breadth([r for r in spx if r[0] >= wide_start.isoformat()],
                                       fetch("NASDAQ100", wide_start), fetch("DJCA", wide_start))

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
    return lvl, f"{v:.2f} at the last close, {desc.lower()} (20-day average {avg:.1f})", rows[-1][0]


def breadth_signal(b):
    keep = (b["rest"] >= -1) + (b["vs_tech"] >= -1)
    lvl, desc = {2: ("calm", "broad"), 1: ("watch", "mixed"), 0: ("stress", "narrow")}[keep]
    return lvl, (f"{desc}: over 1 month the Dow Jones Composite is {b['rest']:+.1f} pts vs the S&P 500, "
                 f"and the S&P 500 is {b['vs_tech']:+.1f} pts vs the Nasdaq-100"), b["date"]


def trend_signal(rows):
    d, c, m = rows[-1]
    pct = (c / m - 1) * 100
    lvl, desc = ("calm", "above trend") if pct > 1 else ("stress", "below trend") if pct < -1 else ("watch", "on the edge")
    return lvl, f"{c:,.0f}, {pct:+.1f}% vs its 200-day average of {m:,.0f} ({desc})", d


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

    signals = [("Fear gauge (VIX)", vix_signal(series["vix"])), ("Breadth", breadth_signal(series["breadth"])),
               ("S&P 500 vs 200-day average", trend_signal(series["spx"])), ("Junk bonds", junk_signal(series["hy"])),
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
