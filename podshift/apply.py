#!/usr/bin/env python3
"""Apply a Whoop recovery offset to saved Eight Sleep Autopilot levels.

Does not turn the Pod on. If a write changes power state, the previous state is restored.

These bands are canonical: 67+ offset 0, 34-66 offset -5, 0-33 offset -10.
The Supabase nightly function follows this file and always writes the three
Autopilot levels on a claimed scored night. That function is still hand-rolled.
This script's Eight Sleep auth and Autopilot reads/writes go through pyEight.
"""

import fcntl
import json
import os
import sys
import time
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from eight_client import open_eight
from home import home
from whoop_recovery import choose_scored_cycle

TOKEN_URL = "https://api.prod.whoop.com/oauth/oauth2/token"
WHOOP_API = "https://api.prod.whoop.com/developer/v2"

def _path(name: str) -> Path:
    return home() / name
TZ = ZoneInfo("America/Chicago")
STAGES = ("bedTimeLevel", "initialSleepLevel", "finalSleepLevel")


def clamp(level: int) -> int:
    return max(-100, min(100, level))


def offset_for(score: float) -> int:
    if score >= 67:
        return 0
    if score >= 34:
        return -5
    return -10


def levels_from(baseline: dict, score: float) -> tuple[dict, int]:
    delta = offset_for(float(score))
    levels = {stage: clamp(int(baseline[stage]) + delta) for stage in STAGES}
    return levels, delta


def disabled() -> bool:
    return os.environ.get("PODSHIFT_DISABLED", "").lower() in {"1", "true", "yes"}


def away() -> bool:
    """Manual switch only. There is no location signal; unset does not skip."""
    return os.environ.get("PODSHIFT_AWAY", "").lower() in {"1", "true", "yes"}


def scheduler_name() -> str:
    if "--scheduler" in sys.argv:
        index = sys.argv.index("--scheduler")
        return sys.argv[index + 1]
    return os.environ.get("PODSHIFT_SCHEDULER", "manual")


def append_scheduler_log(entry: dict) -> None:
    path = _path("scheduler.log")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        handle.write(json.dumps(entry) + "\n")
    path.chmod(0o600)


@contextmanager
def apply_lock():
    path = _path("apply.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def already_applied_tonight(now: datetime | None = None) -> dict | None:
    path = _path("last_run.json")
    if not path.exists():
        return None
    record = json.loads(path.read_text())
    if not record.get("applied") or record.get("dry_run"):
        return None
    stamp = record.get("at")
    if not stamp:
        return None
    applied_at = datetime.fromisoformat(stamp)
    if applied_at.tzinfo is None:
        applied_at = applied_at.replace(tzinfo=TZ)
    current = now or datetime.now(TZ)
    if applied_at.astimezone(TZ).date() != current.astimezone(TZ).date():
        return None
    return record


def save_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    path.chmod(0o600)


def whoop_session() -> dict:
    if not _path("whoop_session.json").exists():
        raise SystemExit("no Whoop session")
    return json.loads(_path("whoop_session.json").read_text())


def refresh_whoop(session: dict) -> dict:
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
        raise SystemExit(f"whoop refresh failed: {response.status_code}")
    updated = response.json()
    updated["obtained_at"] = int(time.time())
    save_json(_path("whoop_session.json"), updated)
    return updated


def whoop_token() -> str:
    session = whoop_session()
    obtained = session.get("obtained_at", 0)
    expires = session.get("expires_in", 0)
    if not obtained or time.time() > obtained + expires - 60:
        session = refresh_whoop(session)
    return session["access_token"]


def whoop_get(path: str, token: str, params: dict | None = None) -> requests.Response:
    return requests.get(
        f"{WHOOP_API}{path}",
        headers={"Authorization": f"Bearer {token}"},
        params=params,
        timeout=30,
    )


def latest_recovery(today: date | None = None) -> dict:
    day = today if today is not None else datetime.now(TZ).date()
    token = whoop_token()
    cycles = whoop_get("/cycle", token, {"limit": 3})
    if cycles.status_code == 401:
        token = refresh_whoop(whoop_session())["access_token"]
        cycles = whoop_get("/cycle", token, {"limit": 3})
    if cycles.status_code != 200:
        raise SystemExit(f"whoop cycle failed: {cycles.status_code}")
    records = cycles.json().get("records") or []
    if not records:
        return {"status": "no_cycle"}

    def fetch_recovery(cycle_id):
        recovery = whoop_get(f"/cycle/{cycle_id}/recovery", token)
        if recovery.status_code == 404:
            return {"status": 404, "body": None}
        if recovery.status_code != 200:
            raise SystemExit(f"whoop recovery failed: {recovery.status_code}")
        return {"status": 200, "body": recovery.json()}

    chosen = choose_scored_cycle(records, fetch_recovery, day)
    if not chosen or not chosen["used"]:
        body = chosen.get("body") if isinstance(chosen, dict) else None
        score = body.get("score") if isinstance(body, dict) else None
        result = {
            "status": "no_recovery",
            "cycle_id": chosen.get("cycle_id") if isinstance(chosen, dict) else None,
        }
        if isinstance(body, dict):
            result["score_state"] = body.get("score_state")
        if isinstance(score, dict):
            result["user_calibrating"] = score.get("user_calibrating")
        return result
    body = chosen["body"] or {}
    score = body.get("score") or {}
    return {
        "status": "ok",
        "cycle_id": chosen["cycle_id"],
        "score_state": body.get("score_state"),
        "recovery_score": score.get("recovery_score"),
        "user_calibrating": score.get("user_calibrating"),
        "hrv_rmssd_milli": score.get("hrv_rmssd_milli"),
        "resting_heart_rate": score.get("resting_heart_rate"),
    }


def power_state(body: dict) -> str | None:
    state = body.get("currentState") or {}
    if isinstance(state, dict):
        return state.get("type")
    return None


def target_levels(recovery: dict) -> tuple[dict, int] | None:
    if recovery.get("status") != "ok":
        return None
    if recovery.get("score_state") != "SCORED" or recovery.get("user_calibrating"):
        return None
    score = recovery.get("recovery_score")
    if score is None:
        return None
    baseline = json.loads(_path("baseline.json").read_text())
    return levels_from(baseline, float(score))


def main() -> None:
    dry_run = "--dry-run" in sys.argv
    now = datetime.now(TZ).isoformat(timespec="seconds")
    recovery = latest_recovery()
    planned = target_levels(recovery)
    if disabled() and not dry_run:
        result = {
            "at": now,
            "dry_run": False,
            "scheduler": scheduler_name(),
            "skipped": "disabled",
            "cycle_id": recovery.get("cycle_id"),
            "recovery_score": recovery.get("recovery_score"),
            "applied": False,
        }
        if planned:
            levels, delta = planned
            result["offset"] = delta
            result["target"] = levels
        save_json(_path("last_run.json"), result)
        print(json.dumps(result))
        return
    if away() and not dry_run:
        result = {
            "at": now,
            "dry_run": False,
            "scheduler": scheduler_name(),
            "skipped": "away",
            "cycle_id": recovery.get("cycle_id"),
            "recovery_score": recovery.get("recovery_score"),
            "applied": False,
        }
        if planned:
            levels, delta = planned
            result["offset"] = delta
            result["target"] = levels
        save_json(_path("last_run.json"), result)
        print(json.dumps(result))
        return
    pod = None
    try:
        with apply_lock():
            prior = already_applied_tonight()
            if prior and not dry_run:
                result = {
                    "at": now,
                    "scheduler": scheduler_name(),
                    "skipped": "already_applied",
                    "handled_by": prior.get("scheduler", "unknown"),
                    "applied": False,
                }
                append_scheduler_log(result)
                print(json.dumps(result))
                return
            pod = open_eight()
            before = pod.read()
        before_power = power_state(before)
        result = {
            "at": now,
            "scheduler": scheduler_name(),
            "dry_run": dry_run,
            "cycle_id": recovery.get("cycle_id"),
            "recovery_score": recovery.get("recovery_score"),
            "score_state": recovery.get("score_state"),
            "before_power": before_power,
            "before_smart": before.get("smart"),
            "applied": False,
        }
        if planned is None:
            result["skipped"] = recovery.get("status") or "unscored"
            if not dry_run:
                save_json(_path("last_run.json"), result)
            print(json.dumps(result))
            return
        levels, delta = planned
        result["offset"] = delta
        result["target"] = levels
        if dry_run:
            save_json(_path("last_dry_run.json"), result)
            print(json.dumps(result))
            return
        with apply_lock():
            prior = already_applied_tonight()
            if prior:
                result = {
                    "at": now,
                    "scheduler": scheduler_name(),
                    "skipped": "already_applied",
                    "handled_by": prior.get("scheduler", "unknown"),
                    "applied": False,
                }
                append_scheduler_log(result)
                print(json.dumps(result))
                return
            pod.write_smart(levels)
            after = pod.read()
            after_power = power_state(after)
            if before_power and after_power and after_power != before_power:
                pod.set_power(before_power)
                after = pod.read()
                result["power_restored"] = True
            result["applied"] = True
            result["after_power"] = power_state(after)
            result["after_smart"] = after.get("smart")
            save_json(_path("last_run.json"), result)
            append_scheduler_log({"at": now, "scheduler": scheduler_name(), "action": "applied"})
        print(json.dumps(result))
    finally:
        if pod is not None:
            pod.close()


if __name__ == "__main__":
    main()
