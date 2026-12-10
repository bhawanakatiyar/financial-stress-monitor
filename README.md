# US Financial Stress Monitor

A one-page dashboard of US financial stress in two parts, checked for new data every hour. Live at https://forge7.ai/

**Financial system health** (FRED):

| Gauge | FRED series | Calm | Watch | Stress |
|---|---|---|---|---|
| Fed repo borrowing ($B) | RPONTTLD | < 5 | 5–50 | > 50 |
| SOFR vs Fed ceiling (bps) | SOFR, DFEDTARU | < −10 | −10 to 0 | > 0 |
| Discount window loans ($B) | WLCFLPCL | < 10 | 10–50 | > 50 |
| St. Louis Fed stress index | STLFSI4 | < 0 | 0–1 | > 1 |

**Five market signals to watch:**

| Signal | Source | Calm | Watch | Stress |
|---|---|---|---|---|
| 1. Fear gauge (VIX) | FRED VIXCLS, plus Financial Modeling Prep for today (live) and days FRED hasn't posted | < 20 and at/below 20-day avg | falling after a spike, or low but rising | ≥ 20 and rising, or > 30 |
| 2. Breadth: equal-weight S&P 500 (RSP) and small caps (IWM) vs the S&P 500 (SPY), 1-month return incl. today during market hours | Tiingo (fallback: FRED DJCA, SP500, NASDAQ100) | both within 1 pt or better | one lags | both lag |
| 3. S&P 500 vs 200-day average | FRED SP500 | > +1% | within ±1% ("on the edge") | < −1% |
| 4. Junk bonds: high-yield spread | FRED BAMLH0A0HYM2 | < 4% and not widening | ≥ 4% or +0.25 pts in 20 days | > 5.5% or +0.5 pts |
| 5. Floor and ceiling | FRED SP500 + `levels.json` | above breakout | in range | below floor |

Rules live in `GAUGES` and `marketSignals()` in `index.html`, mirrored in `scripts/update_data.py` (for the prerendered text). **Edit the floor and breakout levels in `levels.json`**; no code change needed.

The live VIX uses Financial Modeling Prep's `^VIX` quote with the secret `FMP_KEY`; FRED's official close replaces it once published. Everything else except breadth comes from FRED: the official API using the GitHub Actions secret `FRED_KEY`, falling back to the public CSV download if the key is missing or the API fails. Breadth uses Tiingo daily closes plus today's IEX price, with the key stored as the GitHub Actions secret `TIINGO_KEY` (never in the code). Only derived gaps and indexed lines are published, not raw ETF prices. If the key is missing or Tiingo fails, breadth falls back to a FRED stand-in (Dow Composite and Nasdaq-100 vs the S&P 500).

## How it works

- `index.html`: the page. A single static file that reads `data.json`.
- `scripts/update_data.py`: downloads the series from FRED (API with `FRED_KEY`, else the public CSV) breadth from Tiingo (`TIINGO_KEY`) and the live VIX from Financial Modeling Prep (`FMP_KEY`), and rewrites `data.json`.
- The script also writes today's readings as plain text into `index.html` (between `<!--SNAP:...-->` markers) and bumps `sitemap.xml`, so search engines and AI answer engines see current numbers without running JavaScript.
- **Content section:** edit `reels.json` (newest first; title, one-line description, link, topic). `scripts/build_content.py` renders it into `index.html`, and the workflow reruns automatically when `reels.json` changes on GitHub.
- `robots.txt`, `sitemap.xml`, `llms.txt`, `og-image.png`: search, AI-crawler and social-share files for https://forge7.ai/.
- `.github/workflows/update-data.yml`: runs every hour from 5:17am to 8:17pm US Eastern time (schedule set in America/New_York, so EST/EDT is handled automatically). It commits only when FRED has published new numbers, so a late or skipped run is caught up by the next one. GitHub Pages then republishes the site.

## Setup (one time)

1. Create a new **public** repository on GitHub (e.g. `financial-stress-monitor`) and upload these files, keeping the `.github` and `scripts` folders.
2. **Settings → Pages**: Source = *Deploy from a branch*, Branch = `main`, folder `/ (root)`. Save.
3. **Settings → Actions → General → Workflow permissions**: choose *Read and write permissions*. Save.
4. **Actions** tab → *Update FRED data* → *Run workflow* once to pull fresh data.

The site appears at `https://<your-username>.github.io/financial-stress-monitor/` within a couple of minutes.

If GitHub ever pauses the schedule after a long quiet stretch, re-enable it from the Actions tab.

For education only; not investment advice.
