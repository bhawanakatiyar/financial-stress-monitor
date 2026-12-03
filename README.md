# US Financial Stress Monitor

A one-page dashboard of six public gauges of stress in the US financial system, updated each weekday from FRED.

| Gauge | FRED series | Calm | Watch | Stress |
|---|---|---|---|---|
| Fed repo borrowing ($B) | RPONTTLD | < 5 | 5–50 | > 50 |
| SOFR vs Fed ceiling (bps) | SOFR, DFEDTARU | < −10 | −10 to 0 | > 0 |
| Discount window loans ($B) | WLCFLPCL | < 10 | 10–50 | > 50 |
| High-yield spread (%) | BAMLH0A0HYM2 | < 4 | 4–5.5 | > 5.5 |
| VIX | VIXCLS | < 20 | 20–30 | > 30 |
| St. Louis Fed stress index | STLFSI4 | < 0 | 0–1 | > 1 |

Zones are rules of thumb, set in `GAUGES` near the top of the script in `index.html` (and the table above).

## How it works

- `index.html`: the page. A single static file that reads `data.json`.
- `scripts/update_data.py`: downloads the series from FRED's public CSV endpoint (no API key) and rewrites `data.json`.
- The script also writes today's readings as plain text into `index.html` (between `<!--SNAP:...-->` markers) and bumps `sitemap.xml`, so search engines and AI answer engines see current numbers without running JavaScript.
- `robots.txt`, `sitemap.xml`, `llms.txt`, `og-image.png`: search, AI-crawler and social-share files for https://forge7.ai/.
- `.github/workflows/update-data.yml`: runs the script every weekday at 13:17 UTC and commits the new `data.json`. GitHub Pages then republishes the site.

## Setup (one time)

1. Create a new **public** repository on GitHub (e.g. `financial-stress-monitor`) and upload these files, keeping the `.github` and `scripts` folders.
2. **Settings → Pages**: Source = *Deploy from a branch*, Branch = `main`, folder `/ (root)`. Save.
3. **Settings → Actions → General → Workflow permissions**: choose *Read and write permissions*. Save.
4. **Actions** tab → *Update FRED data* → *Run workflow* once to pull fresh data.

The site appears at `https://<your-username>.github.io/financial-stress-monitor/` within a couple of minutes.

If GitHub ever pauses the schedule after a long quiet stretch, re-enable it from the Actions tab.

For education only; not investment advice.
