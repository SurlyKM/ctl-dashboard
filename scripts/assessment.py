"""Readiness inputs, acute load and load balance, computed from synced data.

Replaces what the unofficial garminconnect login used to fetch (Garmin's
training readiness, training status and load balance). Garmin doesn't
expose those through any official API, so this works them out from data
the Personal API does give us. Nothing here is Garmin's own score, and
nothing is invented to look like one:

  Acute / chronic load, ACWR
      From each activity's Garmin training load (EPOC based), the same
      input Garmin uses. Acute load: each day's load counts in full, then
      fades linearly over 10 days, scaled to a 7-day window (Garmin's
      published description). Chronic load: 28-day average of acute load.
      Bands are Garmin's: low <0.8, optimal 0.8-1.4, high 1.5-1.9,
      very high 2.0+.

  Load balance (last 28 days, no targets)
      Each activity's load is split into anaerobic and aerobic parts by its
      anaerobic share of training effect (anTE / (aerTE + anTE), only when
      anTE >= 1.0). The aerobic part is then shared between low and high
      aerobic on a sliding scale of aerobic training effect: all low at
      HIGH_AEROBIC_FROM_TE, all high at HIGH_AEROBIC_FROM_TE + HIGH_AEROBIC_RAMP.
      Fitted to Garmin Connect's Load Focus for 5 Nov to 3 Dec 2026
      (Garmin 897 / 397 / 1128, this 931 / 364 / 1142). Garmin's target
      ranges are not available, so none are shown.

  Recovery time
      Garmin's own recovery time from the newest activity's FIT file
      (undocumented message 140, field 9), counted down by the hours since
      that activity ended. Blank if Garmin stops including it.

  Readiness inputs (no score)
      HRV status, last night's sleep score, 3-night sleep average and
      3-day stress average, straight from daily.json.

  VO2 max trend
      Newest VO2 max minus the oldest within the last 28 days of
      vo2_history.json. Stable within +/-VO2_STABLE_BAND.

Run on its own (sync_garmin.py also calls compute()):
    python scripts/assessment.py                     # docs/data, print only
    python scripts/assessment.py --data /tmp/new     # another folder
    python scripts/assessment.py --write             # update training_status.json
"""

import argparse
import datetime as dt
import json
import os
from collections import defaultdict
from pathlib import Path

REPO_DATA_DIR = Path(__file__).resolve().parent.parent / "docs" / "data"

ACUTE_FADE_DAYS = 10          # an activity's load fades to zero over this many days
ACUTE_WINDOW_DAYS = 7         # acute load is normalised to this window
CHRONIC_DAYS = 28
BALANCE_DAYS = 28             # Garmin's Load Focus shows 4 weeks (its range label spans 29 dates)
ANAEROBIC_TE_MIN = 1.0        # below this an activity adds no anaerobic load
HIGH_AEROBIC_FROM_TE = 2.4    # aerobic TE where the aerobic part starts counting as high
HIGH_AEROBIC_RAMP = 2.0       # ...and is all high by 2.4 + 2.0 = 4.4
VO2_TREND_DAYS = 28
VO2_MIN_SPAN_DAYS = 14        # need at least this much VO2 history in the window
VO2_STABLE_BAND = 0.5         # ml/kg/min; smaller changes count as stable

def _now_local() -> dt.datetime:
    """Naive local datetime, to compare with activity start times."""
    try:
        import zoneinfo
        tz = zoneinfo.ZoneInfo(os.environ.get("TIMEZONE") or "Australia/Sydney")
        return dt.datetime.now(tz).replace(tzinfo=None)
    except Exception:
        return dt.datetime.now()


def _mean(vals, nd=1):
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), nd) if vals else None


# ---------------------------------------------------------------------------
# Acute / chronic load
# ---------------------------------------------------------------------------
def daily_loads(activities: list[dict]) -> dict[dt.date, float]:
    """Garmin training load per day. Activities without one add nothing,
    as on the watch (no TRIMP fallback here, unlike compute_metrics)."""
    out: dict[dt.date, float] = defaultdict(float)
    for a in activities:
        if a.get("start") and a.get("training_load"):
            out[dt.date.fromisoformat(a["start"][:10])] += float(a["training_load"])
    return out


def acute_series(loads: dict[dt.date, float], days: list[dt.date]) -> dict[dt.date, float]:
    weights = [1 - k / ACUTE_FADE_DAYS for k in range(ACUTE_FADE_DAYS)]
    scale = ACUTE_WINDOW_DAYS / sum(weights)          # steady load L/day -> acute 7L
    return {d: scale * sum(loads.get(d - dt.timedelta(days=k), 0.0) * w
                           for k, w in enumerate(weights))
            for d in days}


def acwr_band(ratio: float) -> str:
    r = round(ratio, 1)               # Garmin shows and bands one decimal
    if r < 0.8:
        return "low"
    if r <= 1.4:
        return "optimal"
    if r <= 1.9:
        return "high"
    return "very high"


def load_block(activities: list[dict], today: dt.date) -> dict:
    loads = daily_loads(activities)
    if not loads:
        return {}
    first = min(loads)
    # Need the fade window plus the chronic window of history to be meaningful
    if (today - first).days < ACUTE_FADE_DAYS + CHRONIC_DAYS:
        return {"acwr_note": "not enough history yet"}
    days = [today - dt.timedelta(days=i) for i in range(CHRONIC_DAYS)]
    acute = acute_series(loads, days)
    a_now = acute[today]
    chronic = sum(acute.values()) / CHRONIC_DAYS
    out = {"acute_load": round(a_now), "chronic_load": round(chronic)}
    if chronic > 0:
        ratio = a_now / chronic
        out["acwr"] = round(ratio, 2)
        out["acwr_band"] = acwr_band(ratio)
        out["acute_optimal_range"] = [round(0.8 * chronic), round(1.4 * chronic)]
    return out


# ---------------------------------------------------------------------------
# Load balance
# ---------------------------------------------------------------------------
def balance_block(activities: list[dict], today: dt.date) -> dict:
    since = today - dt.timedelta(days=BALANCE_DAYS - 1)
    low = high = anaer = 0.0
    n = 0
    for a in activities:
        if not a.get("start") or not a.get("training_load"):
            continue
        if dt.date.fromisoformat(a["start"][:10]) < since:
            continue
        load = float(a["training_load"])
        aer, an = a.get("aerobic_te") or 0.0, a.get("anaerobic_te") or 0.0
        share = an / (aer + an) if an >= ANAEROBIC_TE_MIN and (aer + an) > 0 else 0.0
        anaer += load * share
        aerobic = load * (1 - share)
        high_frac = min(1.0, max(0.0, (aer - HIGH_AEROBIC_FROM_TE) / HIGH_AEROBIC_RAMP))
        high += aerobic * high_frac
        low += aerobic * (1 - high_frac)
        n += 1
    total = low + high + anaer
    if not n or total <= 0:
        return {}
    pct = lambda v: round(100 * v / total)
    return {
        "load_aerobic_low": round(low),
        "load_aerobic_high": round(high),
        "load_anaerobic": round(anaer),
        "load_aerobic_low_pct": pct(low),
        "load_aerobic_high_pct": pct(high),
        "load_anaerobic_pct": pct(anaer),
        "load_balance_activities": n,
        "load_balance_days": BALANCE_DAYS,
    }


# ---------------------------------------------------------------------------
# Recovery time
# ---------------------------------------------------------------------------
def recovery_block(activities: list[dict], now: dt.datetime) -> dict:
    with_rec = [a for a in activities
                if a.get("start") and a.get("recovery_time_min") is not None]
    if not with_rec:
        return {}
    a = max(with_rec, key=lambda x: x["start"])
    end = dt.datetime.fromisoformat(a["start"]) + dt.timedelta(seconds=a.get("duration_s") or 0)
    left = a["recovery_time_min"] / 60 - (now - end).total_seconds() / 3600
    return {"recovery_hours": max(0, round(left)), "recovery_from": a["start"][:10]}


# ---------------------------------------------------------------------------
# Readiness inputs
# ---------------------------------------------------------------------------
def readiness_inputs(daily: dict, today: dt.date) -> dict:
    days = sorted(k for k in daily if k <= today.isoformat())
    slept = [k for k in days if daily[k].get("sleep_score") is not None]
    # Today's stress average is partial, so use the 3 completed days
    past = [k for k in days if k < today.isoformat()][-3:]
    hrv = [k for k in days if daily[k].get("hrv_status")]
    return {
        "sleep_score_last": daily[slept[-1]]["sleep_score"] if slept else None,
        "sleep_score_3n_avg": _mean([daily[k]["sleep_score"] for k in slept[-3:]]),
        "stress_3d_avg": _mean([daily[k].get("stress_avg") for k in past]),
        "hrv_status": daily[hrv[-1]]["hrv_status"] if hrv else None,
    }


# ---------------------------------------------------------------------------
# VO2 max trend
# ---------------------------------------------------------------------------
def vo2_block(history: dict, today: dt.date) -> dict:
    """Newest VO2 max minus the oldest one inside the last 28 days.

    A plain difference rather than a fitted slope: Garmin's VO2 max moves in
    steps, and a slope over a short stretch of history extrapolates those
    steps into a bigger monthly change than actually happened. Needs at
    least VO2_MIN_SPAN_DAYS between the two values.
    """
    since = (today - dt.timedelta(days=VO2_TREND_DAYS)).isoformat()
    pts = sorted((k, v) for k, v in history.items() if k >= since and v is not None)
    if len(pts) < 2:
        return {}
    (d0, v0), (d1, v1) = pts[0], pts[-1]
    span = (dt.date.fromisoformat(d1) - dt.date.fromisoformat(d0)).days
    if span < VO2_MIN_SPAN_DAYS:
        return {}
    change = round(v1 - v0, 1)
    # Same coding the dashboard and plan already use: 1 declining, 2 stable, 3 improving
    trend = 3 if change >= VO2_STABLE_BAND else 1 if change <= -VO2_STABLE_BAND else 2
    return {"vo2_change": change, "vo2_change_days": span, "fitness_trend": trend}


# ---------------------------------------------------------------------------
def compute(activities: list[dict], daily: dict, vo2_history: dict,
            now: dt.datetime | None = None) -> dict:
    now = now or _now_local()
    today = now.date()
    out = {"assessment_source": "computed", "assessment_at": now.isoformat(timespec="minutes")}
    out.update(load_block(activities, today))
    out.update(balance_block(activities, today))
    out.update(recovery_block(activities, now))
    out.update(readiness_inputs(daily, today))
    out.update(vo2_block(vo2_history, today))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--data", type=Path, default=REPO_DATA_DIR)
    ap.add_argument("--write", action="store_true", help="merge into training_status.json")
    args = ap.parse_args()

    def load(name, default):
        p = args.data / name
        return json.loads(p.read_text()) if p.exists() else default

    result = compute(load("activities.json", []), load("daily.json", {}),
                     load("vo2_history.json", {}))
    print(json.dumps(result, indent=1))
    if args.write:
        status = load("training_status.json", {})
        # Drop anything a previous computed run or the old garminconnect sync
        # wrote, so stale Garmin readiness/status values can't linger
        keep = {k: v for k, v in status.items()
                if k.startswith(("vo2max_", "fitness_age"))}
        status = {**keep, **result}
        (args.data / "training_status.json").write_text(json.dumps(status, indent=1))
        print(f"Updated {args.data / 'training_status.json'}")


if __name__ == "__main__":
    main()
