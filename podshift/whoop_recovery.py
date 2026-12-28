#!/usr/bin/env python3
"""Print the latest Whoop recovery score. Refreshes the access token if needed."""

import json
import math
import os
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from home import home

TOKEN_URL = "https://api.prod.whoop.com/oauth/oauth2/token"
API = "https://api.prod.whoop.com/developer/v2"
TZ = ZoneInfo("America/Chicago")
def session_path() -> Path:
    return home() / "whoop_session.json"


def load() -> dict:
    if not session_path().exists():
        raise SystemExit("no Whoop session; run whoop_auth.py first")
    return json.loads(session_path().read_text())


def save(payload: dict) -> None:
    session_path().write_text(json.dumps(payload))
    session_path().chmod(0o600)


def refresh(session: dict) -> dict:
    response = requests.post(
        TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": session["refresh_token"],
            "client_id": os.environ["WHOOP_CLIENT_ID"],
            "client_secret": os.environ["WHOOP_CLIENT_SECRET"],
            "scope": "offline",
        },
        timeout=30,
    )
    if response.status_code != 200:
        raise SystemExit(f"refresh failed: {response.status_code}")
    updated = response.json()
    updated["obtained_at"] = int(time.time())
    save(updated)
    return updated


def token(session: dict) -> str:
    obtained = session.get("obtained_at", 0)
    expires = session.get("expires_in", 0)
    if obtained and time.time() > obtained + expires - 60 and session.get("refresh_token"):
        session = refresh(session)
    return session["access_token"]


def get(path: str, access: str, params: dict | None = None) -> requests.Response:
    return requests.get(
        f"{API}{path}",
        headers={"Authorization": f"Bearer {access}"},
        params=params,
        timeout=30,
    )


def usable_score(body: dict | None):
    """Scored recovery from 0 through 100, or None when this cycle is not usable."""
    if not isinstance(body, dict) or body.get("score_state") != "SCORED":
        return None
    score = body.get("score")
    if not isinstance(score, dict) or score.get("user_calibrating"):
        return None
    value = score.get("recovery_score")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if value < 0 or value > 100:
        return None
    return value


def cycle_started_on(cycle: dict, day: date) -> bool:
    start = cycle.get("start") if isinstance(cycle, dict) else None
    if not isinstance(start, str) or not start:
        return False
    try:
        parsed = datetime.fromisoformat(start.replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        return False
    return parsed.astimezone(TZ).date() == day


def choose_scored_cycle(records: list, fetch_recovery, today: date) -> dict | None:
    """Choose the recovery that counts as now.

    `records` are newest first. `fetch_recovery(cycle_id)` returns
    `{"status", "body"}`. A 404 body is empty. Tonight's sleep starts a cycle
    with no score; when that start is today's Chicago date, the previous
    cycle is the one to use, and only if its own recovery is scored.
    """
    if not records:
        return None
    newest = records[0] if isinstance(records[0], dict) else None
    if newest is None:
        return {"used": False, "cycle_id": None, "body": None}
    fetched = fetch_recovery(newest.get("id"))
    unused = {"used": False, "cycle_id": newest.get("id"), "body": fetched.get("body")}
    if usable_score(fetched.get("body")) is not None:
        return {"used": True, "cycle_id": newest.get("id"), "body": fetched.get("body")}
    previous = records[1] if len(records) > 1 and isinstance(records[1], dict) else None
    if previous is None or not cycle_started_on(newest, today):
        return unused
    older = fetch_recovery(previous.get("id"))
    if usable_score(older.get("body")) is not None:
        return {"used": True, "cycle_id": previous.get("id"), "body": older.get("body")}
    return unused


def _print_recovery(chosen: dict) -> None:
    body = chosen["body"] or {}
    score = body.get("score") or {}
    print(
        json.dumps(
            {
                "cycle_id": chosen["cycle_id"],
                "score_state": body.get("score_state"),
                "recovery_score": score.get("recovery_score"),
                "hrv_rmssd_milli": score.get("hrv_rmssd_milli"),
                "resting_heart_rate": score.get("resting_heart_rate"),
                "user_calibrating": score.get("user_calibrating"),
            }
        )
    )


def main(today: date | None = None) -> None:
    day = today if today is not None else datetime.now(TZ).date()
    session = load()
    if "obtained_at" not in session:
        session["obtained_at"] = int(time.time())
        save(session)
    access = token(session)
    cycles = get("/cycle", access, {"limit": 3})
    if cycles.status_code == 401 and session.get("refresh_token"):
        access = token(refresh(load()))
        cycles = get("/cycle", access, {"limit": 3})
    if cycles.status_code != 200:
        raise SystemExit(f"cycle lookup failed: {cycles.status_code} {cycles.text[:200]}")
    records = cycles.json().get("records") or []
    if not records:
        raise SystemExit("no Whoop cycle yet")

    def fetch_recovery(cycle_id):
        recovery = get(f"/cycle/{cycle_id}/recovery", access)
        if recovery.status_code == 404:
            return {"status": 404, "body": None}
        if recovery.status_code != 200:
            raise SystemExit(f"recovery lookup failed: {recovery.status_code} {recovery.text[:200]}")
        return {"status": 200, "body": recovery.json()}

    chosen = choose_scored_cycle(records, fetch_recovery, day)
    if not chosen or not chosen["used"]:
        cycle_id = chosen.get("cycle_id") if isinstance(chosen, dict) else None
        print(json.dumps({"cycle_id": cycle_id, "recovery": None}))
        return
    _print_recovery(chosen)


if __name__ == "__main__":
    main()
