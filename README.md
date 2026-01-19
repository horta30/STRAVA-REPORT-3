# Guardianes Weekly Strava Report

Automated weekly reporting for a Strava Club.

## What it does
Every Sunday (scheduled in GitHub Actions), the workflow:
- Refreshes Strava OAuth access token using your `refresh_token`
- Pulls club activities for the last ISO week (Mon 00:00 to Sun 23:59) in `REPORT_TIMEZONE` (default: America/Santiago)
- Classifies activities into **XC** and **DH**
- Computes weekly KPIs:
  - **XC**: total ascent (elevation gain), total distance, consistency (days active)
  - **DH**: total descent (elevation loss computed from altitude streams), max speed, consistency (days active)
- Persists results in:
  - `data/guardianes.sqlite` (canonical historical DB)
  - `output/history.json` (portable history)
- Generates a WhatsApp-ready copy:
  - `output/weekly_copy_whatsapp.txt`
- Creates a GitHub Issue with the weekly report (optional but enabled by default) so you get a notification.

## Repo structure
- `.github/workflows/weekly_strava_report.yml` - scheduled automation
- `scripts/weekly_report.py` - main report generator
- `config.example.yaml` - optional classification config
- `data/guardianes.sqlite` - historical DB (committed back by Actions)
- `output/` - report outputs (committed back by Actions)

## Required GitHub configuration
### 1) Repo Variables
Create a repository variable:
- `STRAVA_CLUB_ID` (your club numeric ID)

### 2) Repo Secrets
Create repository secrets:
- `STRAVA_CLIENT_ID`
- `STRAVA_CLIENT_SECRET`
- `STRAVA_REFRESH_TOKEN`

> Note: The refresh token must have enough scope to read activities. If you enable descent via altitude streams (recommended), it must include `activity:read_all`.

### 3) Permissions
The workflow requests:
- `contents: write` (to commit updated history)
- `issues: write` (to create a weekly issue notification)

If your org restricts permissions, enable "Read and write permissions" for GITHUB_TOKEN in repo settings.

## Classification rules (XC vs DH)
Default rules look for keywords in activity **name** or **description** (case-insensitive):
- XC examples: `[XC]`, `XCO`, `cross country`
- DH examples: `[DH]`, `downhill`, `bikepark`, `cerro abajo`

You can customize by copying `config.example.yaml` to `config.yaml` and adjusting keyword lists.

## Local run
```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export STRAVA_CLUB_ID=123
export STRAVA_CLIENT_ID=...
export STRAVA_CLIENT_SECRET=...
export STRAVA_REFRESH_TOKEN=...
export REPORT_TIMEZONE=America/Santiago
python scripts/weekly_report.py
```

## Outputs
- `output/weekly_copy_whatsapp.txt` - copy/paste into WhatsApp
- `output/weekly_summary.json` - machine-readable weekly summary
- `output/history.json` - full historical series
- `data/guardianes.sqlite` - historical DB

