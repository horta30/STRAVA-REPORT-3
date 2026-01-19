#!/usr/bin/env python3
"""Guardianes Weekly Strava Report

This script:
1) Refreshes Strava OAuth token using refresh_token.
2) Pulls club activities for the last ISO week window in REPORT_TIMEZONE.
3) Classifies activities into XC or DH using simple keyword rules.
4) Computes weekly KPIs:
   - XC: total ascent (elevation gain), total distance, consistency (days active)
   - DH: total descent (elevation loss), max speed, consistency (days active)
5) Persists weekly summaries into:
   - data/guardianes.sqlite (canonical store)
   - output/history.json (portable store)
6) Produces a WhatsApp-ready copy:
   - output/weekly_copy_whatsapp.txt

Notes about DH descent:
- Strava activities provide total_elevation_gain, but not total descent.
- To compute descent, we optionally call the Strava Streams API for each DH activity
  and sum negative altitude deltas.
- This requires scope: activity:read_all.

Required env vars:
- STRAVA_CLUB_ID
- STRAVA_CLIENT_ID
- STRAVA_CLIENT_SECRET
- STRAVA_REFRESH_TOKEN

Optional env vars:
- REPORT_TIMEZONE (default: America/Santiago)
- STRAVA_API_BASE (default: https://www.strava.com/api/v3)
- CONFIG_PATH (default: ./config.yaml)
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pytz
import requests
import yaml
from dateutil import parser as date_parser

# -----------------------------
# Config / constants
# -----------------------------

DEFAULT_TZ = "America/Santiago"
DEFAULT_API_BASE = "https://www.strava.com/api/v3"
DEFAULT_CONFIG_PATH = "config.yaml"

OUTPUT_DIR = "output"
DATA_DIR = "data"
DB_PATH = os.path.join(DATA_DIR, "guardianes.sqlite")
HISTORY_JSON_PATH = os.path.join(OUTPUT_DIR, "history.json")
SUMMARY_JSON_PATH = os.path.join(OUTPUT_DIR, "weekly_summary.json")
WHATSAPP_TXT_PATH = os.path.join(OUTPUT_DIR, "weekly_copy_whatsapp.txt")

REQUEST_TIMEOUT = 30
MAX_PAGES = 20
PER_PAGE = 200


@dataclass
class Window:
    week_key: str
    start_local: datetime
    end_local: datetime
    timezone: str


@dataclass
class Activity:
    id: int
    athlete_id: int
    athlete_name: str
    name: str
    description: str
    start_date: datetime  # UTC
    start_local: datetime
    distance_m: float
    moving_time_s: int
    total_elev_gain_m: float
    max_speed_mps: float
    sport_type: str


# -----------------------------
# Helpers
# -----------------------------


def _env_required(name: str) -> str:
    val = os.getenv(name)
    if not val:
        raise RuntimeError(f"Missing required env var: {name}")
    return val


def load_config(config_path: str) -> Dict[str, Any]:
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}

    # Defaults if config.yaml is missing
    return {
        "timezone": DEFAULT_TZ,
        "classification": {
            "xc_keywords": ["[xc]", " xc ", "xco", "cross country", "maraton", "marathon", "endurance", "ruta"],
            "dh_keywords": ["[dh]", " dh ", "downhill", "bikepark", "gravity", "enduro", "cerro abajo"],
        },
        "streams": {
            "enable_activity_altitude_stream": True,
        },
        "report": {
            "top_n": 5,
        },
    }


def ensure_dirs() -> None:
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)


def iso_week_window(now_utc: datetime, tz_name: str) -> Window:
    tz = pytz.timezone(tz_name)
    now_local = now_utc.astimezone(tz)

    # Last completed ISO week (Mon-Sun) in local time
    # Find Monday of current ISO week, then go back 7 days.
    weekday = now_local.isoweekday()  # Mon=1..Sun=7
    this_monday = (now_local - timedelta(days=weekday - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    start_local = this_monday - timedelta(days=7)
    end_local = this_monday - timedelta(seconds=1)

    iso_year, iso_week, _ = start_local.isocalendar()
    week_key = f"{iso_year}-W{iso_week:02d}"

    return Window(
        week_key=week_key,
        start_local=start_local,
        end_local=end_local,
        timezone=tz_name,
    )


def refresh_access_token(api_base: str, client_id: str, client_secret: str, refresh_token: str) -> str:
    url = "https://www.strava.com/oauth/token"
    payload = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }

    r = requests.post(url, data=payload, timeout=REQUEST_TIMEOUT)
    if r.status_code != 200:
        raise RuntimeError(f"Token refresh failed: {r.status_code} {r.text}")

    data = r.json()
    access_token = data.get("access_token")
    if not access_token:
        raise RuntimeError("Token refresh response missing access_token")
    return access_token


def request_json_with_retry(
    method: str,
    url: str,
    headers: Dict[str, str],
    params: Optional[Dict[str, Any]] = None,
    retries: int = 5,
) -> Any:
    backoff = 2.0
    for attempt in range(1, retries + 1):
        try:
            r = requests.request(
                method,
                url,
                headers=headers,
                params=params,
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as e:
            if attempt == retries:
                raise
            time.sleep(backoff)
            backoff *= 2
            continue

        if r.status_code == 200:
            return r.json()

        # Rate limits or transient errors
        if r.status_code in (429, 500, 502, 503, 504):
            if attempt == retries:
                raise RuntimeError(f"Request failed after retries: {r.status_code} {r.text}")

            # Respect Retry-After if present
            retry_after = r.headers.get("Retry-After")
            if retry_after:
                try:
                    time.sleep(float(retry_after))
                except ValueError:
                    time.sleep(backoff)
            else:
                time.sleep(backoff)
            backoff *= 2
            continue

        # Non-retryable
        raise RuntimeError(f"Request failed: {r.status_code} {r.text}")

    raise RuntimeError("Unreachable")


def classify_activity(name: str, description: str, cfg: Dict[str, Any]) -> Optional[str]:
    rules = cfg.get("classification", {})
    xc_keywords = [k.lower() for k in rules.get("xc_keywords", [])]
    dh_keywords = [k.lower() for k in rules.get("dh_keywords", [])]

    blob = f" {name or ''} {description or ''} ".lower()

    # Prefer explicit DH tag if both present
    if any(k in blob for k in dh_keywords):
        return "DH"
    if any(k in blob for k in xc_keywords):
        return "XC"
    return None


def parse_activity(raw: Dict[str, Any], tz_name: str) -> Activity:
    tz = pytz.timezone(tz_name)

    start_utc = date_parser.isoparse(raw.get("start_date"))
    if start_utc.tzinfo is None:
        start_utc = start_utc.replace(tzinfo=pytz.UTC)
    start_local = start_utc.astimezone(tz)

    athlete = raw.get("athlete", {}) or {}
    athlete_id = int(athlete.get("id", 0))

    # In club feed, athlete name is often included as "athlete" object only.
    # Some endpoints include "firstname"/"lastname" under athlete. If not present, keep ID.
    athlete_name = ""
    if isinstance(athlete, dict):
        fn = athlete.get("firstname") or ""
        ln = athlete.get("lastname") or ""
        athlete_name = (fn + " " + ln).strip()
    if not athlete_name:
        athlete_name = f"Athlete {athlete_id}"

    return Activity(
        id=int(raw.get("id")),
        athlete_id=athlete_id,
        athlete_name=athlete_name,
        name=str(raw.get("name") or ""),
        description=str(raw.get("description") or ""),
        start_date=start_utc,
        start_local=start_local,
        distance_m=float(raw.get("distance") or 0.0),
        moving_time_s=int(raw.get("moving_time") or 0),
        total_elev_gain_m=float(raw.get("total_elevation_gain") or 0.0),
        max_speed_mps=float(raw.get("max_speed") or 0.0),
        sport_type=str(raw.get("sport_type") or raw.get("type") or ""),
    )


def activity_in_window(a: Activity, w: Window) -> bool:
    return w.start_local <= a.start_local <= w.end_local


def meters_to_km(m: float) -> float:
    return m / 1000.0


def seconds_to_hms(s: int) -> str:
    h = s // 3600
    m = (s % 3600) // 60
    return f"{h}h {m:02d}m"


def compute_total_descent_m(api_base: str, access_token: str, activity_id: int) -> float:
    """Compute total descent using altitude stream (sum of negative deltas).

    Returns 0.0 if stream unavailable.
    """
    url = f"{api_base}/activities/{activity_id}/streams"
    headers = {"Authorization": f"Bearer {access_token}"}
    params = {"keys": "altitude", "key_by_type": "true"}

    try:
        data = request_json_with_retry("GET", url, headers=headers, params=params, retries=3)
    except Exception:
        return 0.0

    alt = None
    if isinstance(data, dict):
        alt_obj = data.get("altitude")
        if isinstance(alt_obj, dict):
            alt = alt_obj.get("data")

    if not alt or len(alt) < 2:
        return 0.0

    descent = 0.0
    prev = float(alt[0])
    for x in alt[1:]:
        cur = float(x)
        diff = cur - prev
        if diff < 0:
            descent += abs(diff)
        prev = cur

    return float(descent)


# -----------------------------
# Persistence layer (sqlite + json)
# -----------------------------


def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def db_init(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS weekly_summary (
          week_key TEXT PRIMARY KEY,
          timezone TEXT NOT NULL,
          window_start TEXT NOT NULL,
          window_end TEXT NOT NULL,
          generated_at_utc TEXT NOT NULL,

          xc_ascent_m REAL NOT NULL,
          xc_distance_km REAL NOT NULL,
          xc_activities INTEGER NOT NULL,
          xc_athletes INTEGER NOT NULL,

          dh_descent_m REAL NOT NULL,
          dh_activities INTEGER NOT NULL,
          dh_athletes INTEGER NOT NULL
        );
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS athlete_weekly (
          week_key TEXT NOT NULL,
          discipline TEXT NOT NULL, -- 'XC' or 'DH'
          athlete_id INTEGER NOT NULL,
          athlete_name TEXT NOT NULL,

          activities INTEGER NOT NULL,
          days_active INTEGER NOT NULL,
          distance_km REAL NOT NULL,
          ascent_m REAL NOT NULL,
          descent_m REAL NOT NULL,
          max_speed_kph REAL NOT NULL,

          PRIMARY KEY (week_key, discipline, athlete_id),
          FOREIGN KEY (week_key) REFERENCES weekly_summary(week_key) ON DELETE CASCADE
        );
        """
    )

    conn.commit()


def upsert_week(conn: sqlite3.Connection, week: Dict[str, Any]) -> None:
    ws = week["window"]
    sum_ = week["summary"]
    gen = week["generated_at_utc"]

    conn.execute(
        """
        INSERT INTO weekly_summary (
          week_key, timezone, window_start, window_end, generated_at_utc,
          xc_ascent_m, xc_distance_km, xc_activities, xc_athletes,
          dh_descent_m, dh_activities, dh_athletes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(week_key) DO UPDATE SET
          timezone=excluded.timezone,
          window_start=excluded.window_start,
          window_end=excluded.window_end,
          generated_at_utc=excluded.generated_at_utc,
          xc_ascent_m=excluded.xc_ascent_m,
          xc_distance_km=excluded.xc_distance_km,
          xc_activities=excluded.xc_activities,
          xc_athletes=excluded.xc_athletes,
          dh_descent_m=excluded.dh_descent_m,
          dh_activities=excluded.dh_activities,
          dh_athletes=excluded.dh_athletes;
        """,
        (
            week["week_key"],
            ws["timezone"],
            ws["start_local"],
            ws["end_local"],
            gen,
            float(sum_["xc_ascent_m"]),
            float(sum_["xc_distance_km"]),
            int(sum_["xc_activities"]),
            int(sum_["xc_athletes"]),
            float(sum_["dh_descent_m"]),
            int(sum_["dh_activities"]),
            int(sum_["dh_athletes"]),
        ),
    )

    # Clear athlete rows for this week then insert fresh (idempotent)
    conn.execute("DELETE FROM athlete_weekly WHERE week_key=?;", (week["week_key"],))

    rows = week["athletes"]
    for r in rows:
        conn.execute(
            """
            INSERT INTO athlete_weekly (
              week_key, discipline, athlete_id, athlete_name,
              activities, days_active, distance_km, ascent_m, descent_m, max_speed_kph
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                week["week_key"],
                r["discipline"],
                int(r["athlete_id"]),
                r["athlete_name"],
                int(r["activities"]),
                int(r["days_active"]),
                float(r["distance_km"]),
                float(r["ascent_m"]),
                float(r["descent_m"]),
                float(r["max_speed_kph"]),
            ),
        )

    conn.commit()


def load_history_json(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {"weeks": []}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_history_json(path: str, history: Dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def upsert_history_week(history: Dict[str, Any], week_obj: Dict[str, Any]) -> Dict[str, Any]:
    weeks: List[Dict[str, Any]] = history.get("weeks", [])
    week_key = week_obj["week_key"]

    replaced = False
    for i, w in enumerate(weeks):
        if w.get("week_key") == week_key:
            weeks[i] = week_obj
            replaced = True
            break
    if not replaced:
        weeks.append(week_obj)

    # Sort ascending by week_key
    weeks = sorted(weeks, key=lambda x: x.get("week_key", ""))
    history["weeks"] = weeks
    history["updated_at_utc"] = datetime.utcnow().replace(tzinfo=pytz.UTC).isoformat()
    return history


# -----------------------------
# Aggregation
# -----------------------------


def aggregate_activities(
    api_base: str,
    access_token: str,
    cfg: Dict[str, Any],
    window: Window,
    activities: List[Activity],
) -> Dict[str, Any]:
    enable_streams = bool(cfg.get("streams", {}).get("enable_activity_altitude_stream", True))

    # Per athlete per discipline buckets
    per: Dict[Tuple[str, int], Dict[str, Any]] = {}

    def get_bucket(discipline: str, a: Activity) -> Dict[str, Any]:
        key = (discipline, a.athlete_id)
        if key not in per:
            per[key] = {
                "discipline": discipline,
                "athlete_id": a.athlete_id,
                "athlete_name": a.athlete_name,
                "activities": 0,
                "days": set(),
                "distance_m": 0.0,
                "ascent_m": 0.0,
                "descent_m": 0.0,
                "max_speed_mps": 0.0,
            }
        return per[key]

    for a in activities:
        discipline = classify_activity(a.name, a.description, cfg)
        if discipline not in ("XC", "DH"):
            continue

        b = get_bucket(discipline, a)
        b["activities"] += 1
        b["days"].add(a.start_local.date().isoformat())
        b["distance_m"] += a.distance_m
        b["ascent_m"] += a.total_elev_gain_m
        if a.max_speed_mps and a.max_speed_mps > b["max_speed_mps"]:
            b["max_speed_mps"] = a.max_speed_mps

        if discipline == "DH":
            if enable_streams:
                b["descent_m"] += compute_total_descent_m(api_base, access_token, a.id)

    athletes_rows: List[Dict[str, Any]] = []
    for b in per.values():
        athletes_rows.append(
            {
                "discipline": b["discipline"],
                "athlete_id": b["athlete_id"],
                "athlete_name": b["athlete_name"],
                "activities": int(b["activities"]),
                "days_active": int(len(b["days"])),
                "distance_km": round(meters_to_km(b["distance_m"]), 2),
                "ascent_m": round(b["ascent_m"], 0),
                "descent_m": round(b["descent_m"], 0),
                "max_speed_kph": round(b["max_speed_mps"] * 3.6, 1),
            }
        )

    # Weekly summary totals
    xc_rows = [r for r in athletes_rows if r["discipline"] == "XC"]
    dh_rows = [r for r in athletes_rows if r["discipline"] == "DH"]

    summary = {
        "xc_ascent_m": round(sum(r["ascent_m"] for r in xc_rows), 0),
        "xc_distance_km": round(sum(r["distance_km"] for r in xc_rows), 2),
        "xc_activities": int(sum(r["activities"] for r in xc_rows)),
        "xc_athletes": int(len({r["athlete_id"] for r in xc_rows})),
        "dh_descent_m": round(sum(r["descent_m"] for r in dh_rows), 0),
        "dh_activities": int(sum(r["activities"] for r in dh_rows)),
        "dh_athletes": int(len({r["athlete_id"] for r in dh_rows})),
    }

    # Awards
    def top_by(rows: List[Dict[str, Any]], key: str, n: int) -> List[Dict[str, Any]]:
        return sorted(rows, key=lambda r: (r.get(key, 0), r.get("activities", 0)), reverse=True)[:n]

    top_n = int(cfg.get("report", {}).get("top_n", 5))

    awards = {
        "xc_ascent_m": top_by(xc_rows, "ascent_m", top_n),
        "xc_distance_km": top_by(xc_rows, "distance_km", top_n),
        "xc_consistency": top_by(xc_rows, "days_active", top_n),
        "dh_descent_m": top_by(dh_rows, "descent_m", top_n),
        "dh_max_speed_kph": top_by(dh_rows, "max_speed_kph", top_n),
        "dh_consistency": top_by(dh_rows, "days_active", top_n),
    }

    return {
        "week_key": window.week_key,
        "window": {
            "timezone": window.timezone,
            "start_local": window.start_local.isoformat(),
            "end_local": window.end_local.isoformat(),
        },
        "summary": summary,
        "awards": awards,
        "athletes": athletes_rows,
        "generated_at_utc": datetime.utcnow().replace(tzinfo=pytz.UTC).isoformat(),
    }


def format_whatsapp_copy(week_obj: Dict[str, Any]) -> str:
    wk = week_obj["week_key"]
    ws = week_obj["window"]
    s = week_obj["summary"]
    a = week_obj["awards"]

    def line_top(rows: List[Dict[str, Any]], metric: str, suffix: str = "") -> str:
        if not rows:
            return "- (sin datos)"
        parts = []
        for r in rows[:3]:
            parts.append(f"{r['athlete_name']} ({r[metric]}{suffix})")
        return "- " + ", ".join(parts)

    txt = []
    txt.append(f"🚴‍♂️🌲 Guardianes del Bosque MTB - Reporte Semanal ({wk})")
    txt.append("")
    txt.append(f"📅 Ventana: {ws['start_local'][:10]} a {ws['end_local'][:10]} ({ws['timezone']})")
    txt.append("")

    txt.append("🏁 RESUMEN")
    txt.append(f"• XC: {int(s['xc_activities'])} actividades | {int(s['xc_athletes'])} atletas | {s['xc_distance_km']} km | +{int(s['xc_ascent_m'])} m")
    txt.append(f"• DH: {int(s['dh_activities'])} actividades | {int(s['dh_athletes'])} atletas | -{int(s['dh_descent_m'])} m (descenso)")
    txt.append("")

    txt.append("🏆 DESTACADOS XC")
    txt.append("• +Desnivel acumulado:")
    txt.append(line_top(a.get("xc_ascent_m", []), "ascent_m", "m"))
    txt.append("• +Distancia:")
    txt.append(line_top(a.get("xc_distance_km", []), "distance_km", "km"))
    txt.append("• Constancia (dias activos):")
    txt.append(line_top(a.get("xc_consistency", []), "days_active", "d"))
    txt.append("")

    txt.append("🏆 DESTACADOS DH")
    txt.append("• -Desnivel negativo acumulado (descenso):")
    txt.append(line_top(a.get("dh_descent_m", []), "descent_m", "m"))
    txt.append("• Max speed:")
    txt.append(line_top(a.get("dh_max_speed_kph", []), "max_speed_kph", "km/h"))
    txt.append("• Constancia (dias activos):")
    txt.append(line_top(a.get("dh_consistency", []), "days_active", "d"))
    txt.append("")

    txt.append("🔥 Andar es conservar. Si ves humo o fuego, reportalo de inmediato.")
    return "\n".join(txt)


# -----------------------------
# Strava fetch
# -----------------------------


def fetch_club_activities(api_base: str, access_token: str, club_id: str, window: Window) -> List[Activity]:
    url = f"{api_base}/clubs/{club_id}/activities"
    headers = {"Authorization": f"Bearer {access_token}"}

    tz = pytz.timezone(window.timezone)
    start_utc = window.start_local.astimezone(pytz.UTC)

    out: List[Activity] = []

    for page in range(1, MAX_PAGES + 1):
        params = {"per_page": PER_PAGE, "page": page}
        raw = request_json_with_retry("GET", url, headers=headers, params=params, retries=5)
        if not isinstance(raw, list) or not raw:
            break

        stop = False
        for item in raw:
            a = parse_activity(item, window.timezone)

            # If activity is older than the start window, we can stop paging (club feed is newest-first)
            if a.start_date < start_utc:
                stop = True
                continue

            if activity_in_window(a, window):
                out.append(a)

        if stop:
            break

    return out


# -----------------------------
# Main
# -----------------------------


def main() -> int:
    ensure_dirs()

    cfg_path = os.getenv("CONFIG_PATH", DEFAULT_CONFIG_PATH)
    cfg = load_config(cfg_path)

    tz_name = os.getenv("REPORT_TIMEZONE", cfg.get("timezone") or DEFAULT_TZ)
    api_base = os.getenv("STRAVA_API_BASE", DEFAULT_API_BASE)

    club_id = _env_required("STRAVA_CLUB_ID")
    client_id = _env_required("STRAVA_CLIENT_ID")
    client_secret = _env_required("STRAVA_CLIENT_SECRET")
    refresh_token = _env_required("STRAVA_REFRESH_TOKEN")

    access_token = refresh_access_token(api_base, client_id, client_secret, refresh_token)

    now_utc = datetime.utcnow().replace(tzinfo=pytz.UTC)
    window = iso_week_window(now_utc, tz_name)

    activities = fetch_club_activities(api_base, access_token, club_id, window)

    week_obj = aggregate_activities(api_base, access_token, cfg, window, activities)

    # Persist
    conn = db_connect()
    db_init(conn)
    upsert_week(conn, week_obj)
    conn.close()

    # Summary file
    with open(SUMMARY_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(week_obj, f, ensure_ascii=False, indent=2)

    # History JSON (portable)
    history = load_history_json(HISTORY_JSON_PATH)
    history = upsert_history_week(history, week_obj)
    save_history_json(HISTORY_JSON_PATH, history)

    # WhatsApp copy
    whatsapp = format_whatsapp_copy(week_obj)
    with open(WHATSAPP_TXT_PATH, "w", encoding="utf-8") as f:
        f.write(whatsapp)

    print(f"Generated weekly report for {week_obj['week_key']}")
    print(f"Activities in window: {len(activities)}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        raise
