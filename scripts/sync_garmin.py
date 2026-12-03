"""Pull activities and daily wellness from Garmin's official Personal API.

Everything comes from the Personal API (API key, exchanged for a 24h bearer
token at the start of each run): activities, resting HR, stress, Body
Battery, sleep, HRV, VO2 max, fitness age, and each recent activity's
original FIT file.

The FIT files are read for three values the activity list doesn't always
carry: anaerobic training effect (documented session field), and Garmin's
recovery time and primary benefit (undocumented message 140). Only those
numbers are kept; the files themselves never touch disk.

Garmin's training readiness, training status and load balance are not in
any official API. scripts/assessment.py works out acute load, ACWR, a
28-day load split, recovery time and the readiness inputs from the data
above instead. The old unofficial garminconnect login is gone.

Privacy model: WHITELIST ONLY. Every field written to the repo is named
explicitly below. Anything Garmin returns that is not whitelisted
(GPS, location names, activity names, owner names, device IDs, user IDs)
never touches disk. If you want a new field on the dashboard, add it
here deliberately.

Local testing (nothing touches docs/data):
    python scripts/sync_garmin.py --debug          fetch and print, write nothing
    python scripts/sync_garmin.py --out /tmp/new   write all outputs to /tmp/new
Then compare against the live site data:
    python scripts/compare_sync.py /tmp/new
"""

import argparse
import datetime as dt
import getpass
import io
import json
import os
import sys
import time
import zipfile
from pathlib import Path

import fitdecode
from garmin_personal_api import (
    GarminPersonalApiClient,
    GarminPersonalApiError,
    PersonalApiAuthenticator,
    resolve_api_key,
)

import assessment

REPO_DATA_DIR = Path(__file__).resolve().parent.parent / "docs" / "data"

LOOKBACK_DAYS = 200         # how much history to retain in activities.json / daily.json
SYNC_DAYS = 7               # how far back each normal sync fetches
FIT_DAYS = 35               # read FIT files for activities this recent (28-day balance + margin)
MAX_FIT_PER_RUN = 60        # bound one run's downloads; the rest are picked up next run
FIT_DELAY_S = 0.5           # pause between FIT downloads
VO2_LOOKBACK_DAYS = 28      # maxmet: days per request
VO2_MAX_AGE_DAYS = 180      # maxmet: give up looking for a value older than this
VO2_HISTORY_DAYS = 400      # how long to keep VO2 max history

# Per-request day limits from the Personal API spec (HRV has no stated
# limit, so it is chunked conservatively)
SLEEP_MAX_DAYS = 31
HRV_MAX_DAYS = 28
SUMMARY_MAX_DAYS = 365


def _today_local() -> dt.date:
    """Return today's date in the configured local timezone.

    Reads TIMEZONE environment variable (e.g. 'Australia/Sydney').
    Falls back to the machine's date if not set or invalid.
    """
    tz_name = os.environ.get("TIMEZONE", "Australia/Sydney")
    try:
        import zoneinfo
        return dt.datetime.now(zoneinfo.ZoneInfo(tz_name)).date()
    except Exception:
        return dt.date.today()


def _chunks(start: dt.date, end: dt.date, size: int):
    """Yield inclusive (start, end) windows of at most `size` days."""
    cur = start
    while cur <= end:
        stop = min(cur + dt.timedelta(days=size - 1), end)
        yield cur, stop
        cur = stop + dt.timedelta(days=1)


# ===========================================================================
# Source 1: Personal API
# ===========================================================================
def personal_api_client() -> GarminPersonalApiClient:
    """Exchange the API key for a bearer token and return a client.

    resolve_api_key() checks GARMIN_PERSONAL_API_KEY, then the key file
    ~/.config/garmin/connect-personal-api-key (handy locally, keeps the key
    out of shell history). This side is required: if it fails the run
    fails, and GitHub's failed-workflow email is the signal.
    """
    try:
        api_key = resolve_api_key()
    except GarminPersonalApiError:
        # Running by hand in a terminal: ask, like the probe scripts did.
        # Never prompts in Actions (no TTY there), so a missing secret
        # still fails the run loudly.
        if not sys.stdin.isatty() or os.environ.get("GITHUB_ACTIONS") == "true":
            raise
        api_key = getpass.getpass("Personal API key: ").strip()
    with PersonalApiAuthenticator() as auth:
        token = auth.obtain_token(api_key)
    print("Personal API: token obtained")
    return GarminPersonalApiClient(token.access_token)


def slim_activity(a: dict) -> dict:
    """Reduce a raw Garmin activity to whitelisted, non-identifying fields.

    anaerobic_te and te_label may be missing from the activity list; the
    FIT file fills them in (see enrich_from_fit).
    """
    return {
        "id": a.get("activityId"),
        "type": (a.get("activityType") or {}).get("typeKey"),
        "start": a.get("startTimeLocal"),           # local datetime, no timezone/location info
        "duration_s": a.get("duration"),
        "distance_m": a.get("distance"),
        "elev_gain_m": a.get("elevationGain"),
        "avg_hr": a.get("averageHR"),
        "max_hr": a.get("maxHR"),
        "avg_power": a.get("avgPower"),
        "norm_power": a.get("normPower"),
        "calories": a.get("calories"),
        "training_load": a.get("activityTrainingLoad"),  # Garmin's EPOC-based load
        "aerobic_te": a.get("aerobicTrainingEffect"),
        "anaerobic_te": a.get("anaerobicTrainingEffect"),
        "te_label": a.get("trainingEffectLabel"),        # e.g. AEROBIC_BASE, TEMPO, SPEED
    }


def fetch_activities(api: GarminPersonalApiClient, existing: list[dict], full: bool) -> list[dict]:
    """Fetch recent activities and merge into existing history.

    Full LOOKBACK_DAYS window on first run (or --backfill), otherwise the
    last SYNC_DAYS to pick up new activities and Garmin's retroactive load
    recalculations. Dedupes by ID (fresh wins) and trims to LOOKBACK_DAYS.
    """
    today = _today_local()
    fetch_days = LOOKBACK_DAYS if (full or not existing) else SYNC_DAYS
    start = today - dt.timedelta(days=fetch_days)

    # The search endpoint pages; 100 per page keeps it to one or two calls
    raw, offset = [], 0
    while True:
        page = api.search_activities(start=offset, limit=100,
                                     start_date=start, end_date=today) or []
        raw += page
        if len(page) < 100:
            break
        offset += 100

    fresh = [slim_activity(a) for a in raw]
    print(f"Fetched {len(fresh)} activities ({fetch_days}d window)")

    by_id = {a["id"]: a for a in existing}
    for a in fresh:
        old = by_id.get(a["id"], {})
        # Keep what earlier runs read from the FIT file, and don't let a
        # blank in the activity list overwrite a value the FIT supplied
        for k in FIT_KEYS:
            if a.get(k) is None and old.get(k) is not None:
                a[k] = old[k]
        by_id[a["id"]] = a

    cutoff = (today - dt.timedelta(days=LOOKBACK_DAYS)).isoformat()
    merged = [a for a in by_id.values() if (a.get("start") or "") >= cutoff]
    merged.sort(key=lambda x: x["start"] or "")
    print(f"Activities after merge: {len(merged)} (was {len(existing)})")
    return merged


def fetch_daily(api: GarminPersonalApiClient, existing: dict, full: bool) -> dict:
    """Per-day wellness from three range endpoints, merged by date.

    The old sync made 3 calls per day; range endpoints cover the whole
    window in a handful of calls. Window: SYNC_DAYS normally, LOOKBACK_DAYS
    on first run or --backfill. Days in the window with any data replace
    the stored entry; older days are left as they are.

    Output field names are unchanged. Where they now come from:
      resting_hr        v2 daily summary  heartRate.restingValue
      stress_avg        v2 daily summary  stress.avgLevel
      body_battery_high v2 daily summary  bodyBattery.maxValue
      body_battery_low  v2 daily summary  bodyBattery.minValue
      sleep_s           sleep summaries   sleepTimeSeconds
      sleep_score       sleep summaries   sleepScores.overall.value
      hrv_*             HRV summaries     lastNightAvg, weeklyAvg, status, baseline.*
    """
    today = _today_local()
    days = LOOKBACK_DAYS if (full or not existing) else SYNC_DAYS
    start = today - dt.timedelta(days=days)
    fresh: dict[str, dict] = {}

    def entry(day):
        return fresh.setdefault(day, {})

    # --- resting HR, stress, Body Battery ---
    for a, b in _chunks(start, today, SUMMARY_MAX_DAYS):
        resp = api.get_daily_summaries(a, b) or {}
        for s in resp.get("data") or []:
            day = s.get("calendarDate")
            if not day:
                continue
            e = entry(day)
            e["resting_hr"] = (s.get("heartRate") or {}).get("restingValue")
            e["stress_avg"] = (s.get("stress") or {}).get("avgLevel")
            bb = s.get("bodyBattery") or {}
            e["body_battery_high"] = bb.get("maxValue")
            e["body_battery_low"] = bb.get("minValue")

    # --- sleep ---
    for a, b in _chunks(start, today, SLEEP_MAX_DAYS):
        for s in api.get_daily_sleep_summaries(a, b) or []:
            day = s.get("calendarDate")
            if not day:                 # the API appends an undated "tonight" row
                continue
            e = entry(day)
            e["sleep_s"] = s.get("sleepTimeSeconds")
            e["sleep_score"] = ((s.get("sleepScores") or {}).get("overall") or {}).get("value")

    # --- HRV ---
    for a, b in _chunks(start, today, HRV_MAX_DAYS):
        resp = api.get_daily_hrv_summaries(a, b) or {}
        for h in resp.get("hrvSummaries") or []:
            day = h.get("calendarDate")
            if not day:
                continue
            e = entry(day)
            e["hrv_last_night"] = h.get("lastNightAvg")
            e["hrv_weekly_avg"] = h.get("weeklyAvg")
            e["hrv_status"] = h.get("status")
            # Personal "balanced" range, so the coach can compare against
            # the athlete's own baseline rather than population norms
            baseline = h.get("baseline") or {}
            e["hrv_baseline_low"] = baseline.get("balancedLow")
            e["hrv_baseline_high"] = baseline.get("balancedUpper")

    daily = dict(existing)
    for day, e in fresh.items():
        if any(v is not None for v in e.values()):
            daily[day] = e

    cutoff = (today - dt.timedelta(days=LOOKBACK_DAYS)).isoformat()
    daily = {k: v for k, v in daily.items() if k >= cutoff}
    print(f"Daily wellness: {len(fresh)} days fetched ({days}d window), {len(daily)} stored")
    return daily


def fetch_vo2_and_fitness_age(api: GarminPersonalApiClient) -> dict:
    """Newest VO2 max per sport, plus fitness age.

    Both sports are stored; the dashboard and VO2 history use generic
    (what Garmin Connect shows), with cycling kept for reference.

    maxmet/daily returns one entry per day with optional 'generic' and
    'cycling' blocks; each sport keeps its own newest value because they
    update on different days.
    """
    today = _today_local()
    out = {"vo2max_generic": None, "vo2max_cycling": None, "fitness_age": None}

    try:
        # Walk back in 28-day windows, newest first, until both sports have
        # a value. Garmin's old training status returned the most recent
        # value however old; cycling VO2 only updates on qualifying rides,
        # so after a break it can be weeks old. Usually this is one call.
        end = today
        oldest = today - dt.timedelta(days=VO2_MAX_AGE_DAYS)
        while end > oldest and None in (out["vo2max_generic"], out["vo2max_cycling"]):
            start = max(end - dt.timedelta(days=VO2_LOOKBACK_DAYS - 1), oldest)
            rows = api.get_daily_vo2_max(start, end) or []
            for sport in ("generic", "cycling"):
                if out[f"vo2max_{sport}"] is not None:
                    continue
                dated = [(r[sport].get("calendarDate") or "", r[sport].get("vo2MaxPreciseValue"))
                         for r in rows if isinstance(r.get(sport), dict)]
                dated = [d for d in dated if d[1] is not None]
                if dated:
                    newest_date, value = max(dated)
                    out[f"vo2max_{sport}"] = value
                    out[f"vo2max_{sport}_date"] = newest_date
            end = start - dt.timedelta(days=1)
    except Exception as e:
        print(f"vo2max fetch failed: {e}")

    try:
        fa = (api.get_fitness_age(today) or {}).get("fitnessAge")
        out["fitness_age"] = round(fa) if fa is not None else None
    except Exception as e:
        print(f"fitness_age fetch failed: {e}")

    print(f"VO2max: generic {out['vo2max_generic']} ({out.get('vo2max_generic_date')}) "
          f"cycling {out['vo2max_cycling']} ({out.get('vo2max_cycling_date')}) | "
          f"fitness age {out['fitness_age']}")
    return out


# ===========================================================================
# FIT files: anaerobic TE, recovery time, primary benefit
# ===========================================================================
FIT_KEYS = ("anaerobic_te", "te_label", "te_benefit", "recovery_time_min", "fit_checked")


def read_fit_metrics(zip_bytes: bytes) -> dict:
    """Pull the few values we want from an activity's original FIT file.

    session (msg 18) field 137   anaerobic training effect /10 (documented)
    msg 140 field 9              Garmin recovery time, minutes (undocumented)
    msg 140 field 41             primary benefit code (undocumented)

    Message 140 is reverse-engineered, so its fields are read by number.
    Garmin has stripped undocumented messages from API files before; if
    that happens again these come back as None and the rest still works.
    """
    out = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = [n for n in zf.namelist() if n.lower().endswith(".fit")]
        if not names:
            return out
        fit = zf.read(names[0])
    with fitdecode.FitReader(io.BytesIO(fit), check_crc=fitdecode.CrcCheck.WARN,
                             error_handling=fitdecode.ErrorHandling.WARN) as reader:
        for frame in reader:
            if not isinstance(frame, fitdecode.FitDataMessage):
                continue
            fields = {f.def_num: f.raw_value for f in frame.fields
                      if isinstance(f.raw_value, (int, float))}
            if frame.global_mesg_num == 18 and "anaerobic_te" not in out and 137 in fields:
                out["anaerobic_te"] = round(fields[137] / 10, 1)
            elif frame.global_mesg_num == 140 and "recovery_time_min" not in out:
                if 9 in fields:
                    out["recovery_time_min"] = int(fields[9])
                if fields.get(41):
                    out["te_benefit"] = int(fields[41])
    return out


def enrich_from_fit(api: GarminPersonalApiClient, activities: list[dict]) -> None:
    """Read FIT values for recent activities not yet checked. In place.

    Each activity is downloaded once (fit_checked marks it). A failed
    download is left unchecked and retried on the next run.
    """
    since = (_today_local() - dt.timedelta(days=FIT_DAYS)).isoformat()
    todo = [a for a in activities
            if (a.get("start") or "") >= since and not a.get("fit_checked") and a.get("id")]
    todo.sort(key=lambda a: a["start"], reverse=True)          # newest first
    done = 0
    for a in todo[:MAX_FIT_PER_RUN]:
        try:
            fit = read_fit_metrics(api.download_activity(a["id"]))
        except Exception as e:
            print(f"FIT {a['id']}: {type(e).__name__}: {e}")
            continue
        for k, v in fit.items():
            if a.get(k) is None:
                a[k] = v
        a["fit_checked"] = True
        done += 1
        time.sleep(FIT_DELAY_S)
    left = len(todo) - done
    rec = sum(1 for a in activities if a.get("recovery_time_min") is not None)
    print(f"FIT files read: {done} ({left} left for next run) | "
          f"activities with Garmin recovery time: {rec}")


# ===========================================================================
# Outputs
# ===========================================================================
def update_vo2_history(data_dir: Path, status: dict) -> dict:
    """Append today's VO2 max to the rolling history. Generic first,
    matching the dashboard and Garmin Connect; cycling only if there's no
    generic value. Returns the history dict."""
    path = data_dir / "vo2_history.json"
    history = json.loads(path.read_text()) if path.exists() else {}
    value = status.get("vo2max_generic") or status.get("vo2max_cycling")
    if value:
        today = _today_local()
        history[today.isoformat()] = round(float(value), 1)
        cutoff = (today - dt.timedelta(days=VO2_HISTORY_DAYS)).isoformat()
        history = {k: v for k, v in history.items() if k >= cutoff}
    return history


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--debug", action="store_true",
                    help="fetch everything and print a summary; write nothing")
    ap.add_argument("--out", type=Path,
                    help="write outputs here instead of docs/data (merge base is this folder)")
    ap.add_argument("--backfill", action="store_true",
                    help=f"fetch the full {LOOKBACK_DAYS}-day window, filling any gaps")
    args = ap.parse_args()

    data_dir = args.out or REPO_DATA_DIR
    data_dir.mkdir(parents=True, exist_ok=True)

    def load(name, default):
        p = data_dir / name
        return json.loads(p.read_text()) if p.exists() else default

    with personal_api_client() as api:
        activities = fetch_activities(api, load("activities.json", []), args.backfill)
        enrich_from_fit(api, activities)
        daily = fetch_daily(api, load("daily.json", {}), args.backfill)
        status = fetch_vo2_and_fitness_age(api)

    history = update_vo2_history(data_dir, status)
    # Rebuilt from scratch each run, so nothing from the old garminconnect
    # sync (readiness score, training status, Garmin targets) lingers
    status.update(assessment.compute(activities, daily, history))
    print(f"Assessment: acute {status.get('acute_load')} chronic {status.get('chronic_load')} "
          f"ACWR {status.get('acwr')} ({status.get('acwr_band')}) | "
          f"recovery {status.get('recovery_hours')} h | HRV {status.get('hrv_status')}")

    if args.debug:
        print("\n--debug: nothing written. Summary:")
        print(f"  activities: {len(activities)}, newest {activities[-1]['start'] if activities else None}")
        newest = max(daily) if daily else None
        print(f"  daily: {len(daily)} days, newest {newest}: {daily.get(newest)}")
        print(f"  training_status: {json.dumps(status, indent=1)}")
        return

    (data_dir / "activities.json").write_text(json.dumps(activities, indent=1))
    (data_dir / "daily.json").write_text(json.dumps(daily, indent=1, sort_keys=True))
    (data_dir / "training_status.json").write_text(json.dumps(status, indent=1))
    (data_dir / "vo2_history.json").write_text(json.dumps(history, indent=1, sort_keys=True))
    meta = {"synced_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    (data_dir / "meta.json").write_text(json.dumps(meta))
    print(f"Wrote outputs to {data_dir}")


if __name__ == "__main__":
    main()
