# itshj-epg2 — Working API EPG Builder

Builds a 7-day XMLTV guide from the providers configured in the existing collector script. The GitHub Actions workflow checks daily and starts a new collection only after **5 full days** have passed since the last successful build. A successful build is then published to GitHub Pages.

## Included providers

| Provider | Collection method |
|---|---|
| Airtel Xstream | Airtel live-channel and EPG endpoints |
| DishTV English + Hindi | DishTV sign-in and channel catalogue; schedule API |
| Singtel | Official programme guide and date-based JSON |
| Sky NZ | Sky channel JSON and GraphQL guide |
| Samsung TV Plus India | Published India XMLTV feed |
| ZEE5 International | ZEE5 channel catalogue and schedule API |

The collectors and provider list in `scripts/build_epg.py` are retained from the supplied V13 project. Provider access, channel catalogues, and programme counts can change at any time.

## Automatic update schedule

- GitHub Actions checks once every day at **00:17 UTC** (05:47 India time).
- The workflow compares the latest successful `build` job with the current time.
- It starts a new build only when at least **5 × 24 hours** have passed since that successful build.
- A skipped daily check does not reset the five-day timer.
- After a successful collection, the workflow deploys the new files to the same GitHub Pages site.
- If collection or XML validation fails, deployment does not run; the last successfully published guide remains online.
- The first run can be started manually once from **GitHub → Actions → Build original API EPG → Run workflow**. After that, the five-day schedule is automatic.

GitHub scheduled workflows run from the repository's default branch. Keep this workflow file on the default branch and enable Pages as described below.

## 7-day guide setting

The workflow sets `EPG_DAYS=7`. The collectors request a seven-day window where their source APIs support it. **The actual future coverage depends on each provider's API/feed**; the workflow cannot make a provider return seven days if that source publishes less.

## TiviMate URL

The build continues to generate both `dist/epg.xml` and `dist/epg.xml.gz`. Keep the EPG URL already configured in TiviMate; the workflow updates the published file at the same repository Pages path and does not require changing TiviMate's 24-hour refresh setting.

The URLs listed in the original V13 package are:

- `https://hj7247.github.io/itshj-epg2/epg.xml.gz`
- `https://hj7247.github.io/itshj-epg2/epg.xml`

Use the URL that matches the GitHub Pages owner/repository currently serving your guide. Do not switch TiviMate to a different owner URL unless your Pages site is actually hosted there.

## Enable GitHub Pages

1. Push/extract this complete project into the `itshj-epg2` repository, keeping the folder structure.
2. Open **Settings → Pages**.
3. Under **Build and deployment → Source**, select **GitHub Actions**.
4. Open **Actions** and run **Build original API EPG** once using **Run workflow**.
5. After the first successful build and deployment, the workflow handles future five-day updates automatically.

The workflow requires the standard GitHub Actions token permissions declared in the YAML (`contents: read`, `actions: read`, `pages: write`, and `id-token: write`). No API key or paid storage service is added by this change.

## Build locally

```bash
python -m pip install -r requirements.txt
python scripts/build_epg.py
```

Outputs:
- `dist/epg.xml` — UTF-8 XMLTV file.
- `dist/epg.xml.gz` — gzip-compressed XMLTV file.
- `dist/collector-report.json` — per-provider channel/programme counts and status.

## Configuration

- `EPG_DAYS=7` controls the requested guide horizon.
- `EPG_PROVIDERS` defaults to `airtel,singtel,skynz,dishtv,samsungtv,zee5intl`.
- `SAMSUNG_TVPLUS_EPG_URL` can override the Samsung India feed URL.

A provider is considered successful only when its collector receives actual programme records. The project does not guarantee that every provider will return data on every scheduled run.
