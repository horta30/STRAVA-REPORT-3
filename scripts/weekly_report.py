import os
import requests
from datetime import datetime, timedelta, timezone
from dateutil import parser as date_parser
from zoneinfo import ZoneInfo
from typing import Optional, List


STRAVA_TOKEN_URL = "https://www.strava.com/oauth/token"
STRAVA_API_BASE = "https://www.strava.com/api/v3"


# ----------------------------
# Utils
# ----------------------------

def env(name: str) -> str:
    v = os.getenv(name)
    if not v:
        raise RuntimeError(f"Missing env var: {name}")
    return v


def refresh_access_token(client_id: str, client_secret: str, refresh_token: str) -> str:
    r = requests.post(
        STRAVA_TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if r.status_code != 200:
        raise RuntimeError(f"Token refresh failed: {r.status_code} {r.text}")
    return r.json()["access_token"]


# ----------------------------
# Domain
# ----------------------------

class Activity:
    def __init__(self, name, distance_km, elevation_m, moving_time_s, start_date):
        self.name = name
        self.distance_km = distance_km
        self.elevation_m = elevation_m
        self.moving_time_s = moving_time_s
        self.start_date = start_date


def parse_activity(raw: dict, tz: ZoneInfo) -> Optional[Activity]:
    start_raw = raw.get("start_date")
    if not start_raw:
        return None

    try:
        start_utc = date_parser.isoparse(start_raw)
    except Exception:
        return None

    start_local = start_utc.astimezone(tz)

    return Activity(
        name=raw.get("name", "Actividad"),
        distance_km=(raw.get("distance") or 0) / 1000,
        elevation_m=raw.get("total_elevation_gain") or 0,
        moving_time_s=raw.get("moving_time") or 0,
        start_date=start_local,
    )


# ----------------------------
# Fetching
# ----------------------------

def fetch_club_activities(access_token: str, club_id: int, start_utc: datetime, tz: ZoneInfo) -> List[Activity]:
    headers = {"Authorization": f"Bearer {access_token}"}
    page = 1
    per_page = 200
    activities: List[Activity] = []

    while True:
        r = requests.get(
            f"{STRAVA_API_BASE}/clubs/{club_id}/activities",
            headers=headers,
            params={"page": page, "per_page": per_page},
            timeout=30,
        )
        r.raise_for_status()

        raw_items = r.json()
        if not raw_items:
            break

        for item in raw_items:
            a = parse_activity(item, tz)
            if a is None:
                continue

            if a.start_date < start_utc:
                return activities

            activities.append(a)

        page += 1

    return activities


# ----------------------------
# Report
# ----------------------------

def generate_report(activities: List[Activity]) -> str:
    if not activities:
        return "🚴‍♂️🌲 Guardianes del Bosque MTB\n\nEsta semana no se registraron salidas en el club."

    total_km = sum(a.distance_km for a in activities)
    total_elev = sum(a.elevation_m for a in activities)
    total_acts = len(activities)

    top = sorted(activities, key=lambda a: a.distance_km, reverse=True)[:3]

    lines = [
        "🚴‍♂️🌲 *Guardianes del Bosque MTB*",
        "",
        f"📊 *Resumen semanal*",
        f"- 🚴 Salidas: {total_acts}",
        f"- 📏 Distancia total: {total_km:.1f} km",
        f"- ⛰️ Desnivel acumulado: {int(total_elev)} m",
        "",
        "🏆 *Top 3 distancias:*",
    ]

    for i, a in enumerate(top, start=1):
        lines.append(f"{i}. {a.name} — {a.distance_km:.1f} km")

    lines.append("")
    lines.append("🌲 Andar es conservar.")

    return "\n".join(lines)


# ----------------------------
# Main
# ----------------------------

def main():
    client_id = env("STRAVA_CLIENT_ID")
    client_secret = env("STRAVA_CLIENT_SECRET")
    refresh_token = env("STRAVA_REFRESH_TOKEN")
    club_id = int(env("STRAVA_CLUB_ID"))

    tz = ZoneInfo("America/Santiago")

    access_token = refresh_access_token(client_id, client_secret, refresh_token)

    now = datetime.now(tz)
    start_utc = (now - timedelta(days=7)).astimezone(timezone.utc)

    activities = fetch_club_activities(access_token, club_id, start_utc, tz)

    report = generate_report(activities)

    os.makedirs("output", exist_ok=True)
    with open("output/weekly_copy.txt", "w", encoding="utf-8") as f:
        f.write(report)

    print(report)


if __name__ == "__main__":
    main()
