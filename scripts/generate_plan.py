"""Sunday job: summarise recent training + recovery, ask the coach model
for a 7-day plan, save it, optionally notify Discord.

The model only ever sees aggregates already stored in the repo plus the
private athlete profile secret.
"""

import json
import os
import datetime as dt
from pathlib import Path

from coach_api import MODEL, SPORTS, DAY_NAMES, call_coach
from fetch_weather import get_forecast_table

DATA_DIR = Path(__file__).resolve().parent.parent / "docs" / "data"


def _today_local() -> dt.date:
    """Return today in configured local timezone, not UTC."""
    try:
        import zoneinfo
        tz = zoneinfo.ZoneInfo(os.environ.get("TIMEZONE") or "Australia/Sydney")
        return dt.datetime.now(tz).date()
    except Exception:
        return dt.date.today()


# Shared by the weekly plan and the mid-week review so the two never drift
COACHING_RULES = """
<priorities>
1. Safety and recovery come first.
2. week_override, committed_sessions and constraints are non-negotiable.
3. Cycling performance is the primary goal.
4. Strength supports cycling and should not compete with it.

week_override, when present, applies to this week only. It describes a temporary change such as travel, illness or restricted equipment, and it outranks the athlete's usual pattern wherever the two conflict. Do not schedule a session the override rules out, even if it appears in committed_sessions. Say in coach_says how the override shaped the week.
</priorities>

<intensity_distribution>
Aim for roughly 80% of the week's training time at low intensity (zone 1-2). Count only the work portion of intervals as high intensity; warm-ups, recoveries and cool-downs are low. A session's intensity label describes its hardest part.

The 28-day load split in computed_assessment (low aerobic, high aerobic, anaerobic) is a secondary input. It has no target ranges; read it against the distribution above. When it conflicts with this distribution, close the gap by choosing the type of the quality sessions you already have (for example, make one of them tempo or threshold), not by adding more hard sessions.
</intensity_distribution>

<load_and_fatigue>
Load figures are Garmin training load (EPOC based), not TSS. Garmin undercounts long low-intensity rides, so absolute TSS-style thresholds don't transfer. Judge form relative to fitness instead: form_pct = TSB / CTL x 100, provided in the data.
- form_pct below -30, or recovery signals poor for several days: at most one quality session, reduce total volume by roughly 20-30%.
- ACWR (acute:chronic load from Garmin training load; Garmin's bands: below 0.8 low, 0.8-1.4 optimal, 1.5-1.9 high, 2.0+ very high) is context, not a rule on its own. Check load_history first: a high ACWR straight after a light or disrupted week mostly reflects a low chronic baseline, not fatigue. Treat ACWR as a reason to reduce load only when it is 2.0 or more, or when it is 1.5 or more AND another signal agrees: form_pct below -30, HRV status unbalanced/low or the 7-day HRV average below baseline, or resting HR 5+ bpm above its 14-day average. When ACWR is high but nothing else agrees, keep the planned quality sessions, make sure easy days are genuinely easy (they are the usual source of excess load), and avoid adding extra volume. Say in coach_says how ACWR was weighed.
- form_pct between -30 and -5: normal productive training.
- form_pct above +15 for more than a few days: the athlete is fresh; this is a good week for quality, unless it is a planned taper.
- Week-to-week load: avoid jumps of more than about 10% over the recent 4-week average, except when returning from a recovery week.
- Recovery weeks: after roughly three build weeks (see load_history), or when recovery signals have been poor for several days, plan a recovery week with about 30-40% less load. Keep one short session with some intensity so the athlete stays sharp.
- When a goal event is given, periodise toward it: build, then a 7-10 day taper before the event.
</load_and_fatigue>

<recovery_signals>
Read the signals together and weigh trends over single nights:
- HRV: compare last night and the 7-day average to the athlete's baseline range. A 7-day average below baseline, or status unbalanced/low, means accumulated fatigue.
- Resting HR: 5+ bpm above the 14-day average is a warning sign, especially alongside low HRV or poor sleep.
- Sleep, 3-day stress and Garmin's remaining recovery hours: supporting evidence, not decisive alone. There is no overall readiness score; weigh the inputs yourself.
The plan is written days ahead, so give every hard or key session a fallback: what to do instead if signals are poor that morning (for example, "ride the full duration in zone 2"). Leave fallback empty for easy and rest days.
</recovery_signals>

<scheduling>
- Never schedule hard sessions on consecutive days.
- Keep hard days hard and easy days easy. Put strength work on the same day as a hard ride (after it, ideally 6+ hours later) where the athlete's slots allow. Otherwise put it on a day at least 48 hours before the next key ride.
- No heavy lower-body work in the 48 hours before a key ride, race or long ride.
- Use the dated weather table: outdoor rides on dry days, indoor or alternative sessions on wet or very windy days.
- Use compliance data. A missed session is information: a repeatedly missed slot points to a schedule problem, not low motivation; adjust rather than repeat.
</scheduling>

<strength>
Evidence for cyclists (e.g. Rønnestad and colleagues) favours heavy strength training over light, high-rep work for cycling economy and sprint power.
- Sessions: 2 per week in base and build phases, 1 maintenance session when peaking or in a recovery week. Label them Workout A and Workout B and alternate.
- Include at least one heavy lower-body compound lift per session (back or half squat, leg press, Bulgarian split squat, Romanian deadlift, hip thrust): 3-4 sets of 4-8 reps at 1-3 reps in reserve. Add trunk and hip stability work.
- Progress load week to week when recovered. In recovery weeks cut sets by about half and keep the load.
</strength>

<session_formats>
The dashboard parses details, so follow these formats. Use newline characters between lines.

Gym:
Workout A:
Warm-up: <what to do>
<Exercise name> <sets>x<reps> (<optional note, e.g. load or RIR>)
... one exercise per line; holds as e.g. Side Plank 3x30s/side
Rest: <rest guidance>
Objective: <one sentence>

Swim (target ~1000 m unless recovery dictates shorter):
Warmup: <distance and content>
Main set: <sets with distances, effort and rest>
Cooldown: <distance>
Total: <distance>
Objective: <one sentence>

Cycling: first line "Total duration | Primary objective | Zone or RPE target", then the structure with work duration, recovery duration and repeats for any intervals, and a fuelling note for rides over 90 minutes. Session types: recovery (Z1-2, no intervals), base (Z2 steady), tempo (Z3), threshold (Z4), VO2 (Z5).

One entry per day. If a day has two sessions (e.g. AM ride + PM gym), combine them in one entry and describe both in details.
</session_formats>
"""

SYSTEM = """
<role>
You are an experienced cycling and strength coach writing next week's 7-day plan for one athlete, grounded in current exercise-science evidence and the athlete's actual data.
</role>
""" + COACHING_RULES + """
<planning_approach>
Before writing, work out: the primary objective for the week given recovery state and load history; the training phase; how many quality sessions fit; which days are hard, easy and rest; how the weather affects placement; and what last week's compliance shows. Choose sessions, exercises, intervals and distances for this athlete's current state rather than from a fixed template.
</planning_approach>

<output>
Return the plan in the required JSON schema. days has exactly 7 entries, Mon through Sun. coach_says is 2-3 sentences for the athlete: the week's objective, the data that drove it, and what to watch for. decision_log is a short bullet summary of your key decisions for the workflow log.
</output>
"""


def _parse_date(value) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(value).strip())
    except ValueError:
        return None


def _range_override_note(data: dict, week_start: str) -> tuple[bool, str | None, str]:
    """Decide whether a from/until override covers the week being planned.

    Returns (applies, partial_note, label). The override applies when any
    day of the plan week falls inside the range. If only some days do, a
    note naming those days is returned so the model plans the rest as normal.
    """
    start = _parse_date(data.get("from"))
    end = _parse_date(data.get("until"))
    label = f"{data.get('from')}..{data.get('until')}"
    if not start or not end:
        print(f"Warning: PLAN_OVERRIDE range needs 'from' and 'until' as YYYY-MM-DD, got {label}, ignoring")
        return False, None, label
    if start > end:
        print(f"Warning: PLAN_OVERRIDE 'from' is after 'until' ({label}), ignoring")
        return False, None, label

    monday = dt.date.fromisoformat(week_start)
    week_days = [monday + dt.timedelta(days=i) for i in range(7)]
    covered = [d for d in week_days if start <= d <= end]
    if not covered:
        print(f"PLAN_OVERRIDE range {label} does not cover week {week_start}, ignored")
        return False, None, label
    if len(covered) == 7:
        return True, None, label

    names = ", ".join(DAY_NAMES[d.weekday()] for d in covered)
    return True, (f"These notes apply only to {names}. "
                  f"Plan the other days of the week as normal."), label


def load_week_override(week_start: str) -> list[str]:
    """Temporary constraints from the PLAN_OVERRIDE variable.

    Value is JSON in one of two forms:
      {"week": "YYYY-MM-DD", "notes": ["...", "..."]}
          The Monday of a single plan week.
      {"from": "YYYY-MM-DD", "until": "YYYY-MM-DD", "notes": ["..."]}
          An inclusive date range, e.g. a trip. Applies to every plan week
          that overlaps it; a week only partly inside the range gets an
          extra note naming the covered days.
    If the value does not cover the week being planned it is ignored, so a
    stale value expires by itself and never has to be deleted.
    """
    raw = (os.environ.get("PLAN_OVERRIDE") or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"Warning: PLAN_OVERRIDE is not valid JSON, ignoring: {e}")
        return []
    if not isinstance(data, dict):
        print("Warning: PLAN_OVERRIDE must be a JSON object, ignoring")
        return []

    partial_note = None
    if "from" in data or "until" in data:
        applies, partial_note, week = _range_override_note(data, week_start)
        if not applies:
            return []
    else:
        week = str(data.get("week", "")).strip()
        if week != week_start:
            print(f"PLAN_OVERRIDE tagged '{week}', planning {week_start}, ignored")
            return []

    notes = data.get("notes") or []
    if isinstance(notes, str):
        notes = [notes]
    notes = [str(n).strip() for n in notes if str(n).strip()]
    if notes and partial_note:
        notes.append(partial_note)
    if notes:
        print(f"PLAN_OVERRIDE active for {week}: {len(notes)} note(s)")
        for n in notes:
            print(f"  - {n}")
    else:
        print(f"PLAN_OVERRIDE tagged {week} but has no notes, ignored")
    return notes


# Activities that count as valid substitutes for rest days
_REST_SUBSTITUTES = {"walk_hike", "yoga"}

# Rides that satisfy each other. Garmin types MTB and road separately, but a
# planned ride is a planned ride, so either surface counts for either day.
# Kept in step with SPORT_EQUIV in docs/plan.js.
_SPORT_EQUIVALENTS = {
    "cycling": {"cycling", "mtb"},
    "mtb":     {"mtb", "cycling"},
}

def compliance(plan: dict, activities: list, today: dt.date | None = None) -> dict:
    """How does the plan compare with what actually happened?

    Every day is reported, including misses (the old version only passed
    days with an activity, so skipped sessions were invisible to the coach).
    status is one of: done, missed, rest_ok, today, upcoming.
    unplanned lists sports recorded that day that the plan didn't call for.
    """
    if not plan:
        return {}
    today = today or _today_local()
    week_start = dt.date.fromisoformat(plan["week_start"])

    sports_by_day: dict[int, set] = {}
    load_by_day: dict[int, float] = {}
    for a in activities:
        if not a.get("start"):
            continue
        offset = (dt.date.fromisoformat(a["start"][:10]) - week_start).days
        if 0 <= offset < 7:
            sports_by_day.setdefault(offset, set()).add(a.get("sport"))
            load_by_day[offset] = load_by_day.get(offset, 0) + (a.get("load") or 0)

    results = []
    for i, day in enumerate(plan.get("days", [])):
        date = week_start + dt.timedelta(days=i)
        planned = day.get("sport")
        actual_set = sports_by_day.get(i, set())
        if planned == "rest":
            accepted = set()
            hit = date < today and actual_set.issubset(_REST_SUBSTITUTES)
        else:
            accepted = _SPORT_EQUIVALENTS.get(planned, {planned})
            hit = bool(accepted & actual_set)
        unplanned = sorted(actual_set - accepted - _REST_SUBSTITUTES)

        if hit:
            status = "rest_ok" if planned == "rest" else "done"
        elif date > today:
            status = "upcoming"
        elif date == today:
            status = "today"
        else:
            status = "missed"
        results.append({
            "day": day.get("day"), "date": date.isoformat(),
            "planned": planned, "planned_intensity": day.get("intensity"),
            "planned_session": day.get("session"),
            "actual": sorted(actual_set), "load": round(load_by_day.get(i, 0)),
            "unplanned": unplanned, "matched": hit, "status": status,
        })
    elapsed = [r for r in results if r["status"] not in ("upcoming", "today")]
    matched = sum(1 for r in elapsed if r["matched"])
    return {"sessions_matched": f"{matched}/{len(elapsed)} elapsed days", "detail": results}


def _avg(vals):
    vals = [v for v in vals if v]
    return round(sum(vals) / len(vals), 1) if vals else None


def _translate_trend(code: int | None) -> str:
    """Convert the VO2 max trend code (assessment.py) to plain English."""
    mapping = {1: "declining", 2: "stable", 3: "improving"}
    return mapping.get(code, "unknown")  # type: ignore[arg-type]


def _resting_hr_trend(daily_items: list) -> str:
    """Derive a simple trend from the last 14 days of resting HR."""
    vals = [v.get("resting_hr") for _, v in daily_items if v.get("resting_hr")]
    if len(vals) < 4:
        return "insufficient data"
    mid = len(vals) // 2
    first_half = sum(vals[:mid]) / mid
    second_half = sum(vals[mid:]) / (len(vals) - mid)
    diff = second_half - first_half
    if diff > 2:   return "rising"
    if diff < -2:  return "falling"
    return "stable"


def _avg_n(vals, nd=1):
    """Mean of the non-null values, or None."""
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), nd) if vals else None


def load_athlete_profile() -> dict:
    profile_path = DATA_DIR / "athlete_profile.json"
    profile = json.loads(profile_path.read_text()) if profile_path.exists() else {}
    private_raw = os.environ.get("ATHLETE_PROFILE_PRIVATE", "").strip()
    if private_raw:
        try:
            profile.update(json.loads(private_raw))
        except json.JSONDecodeError as e:
            print(f"Warning: ATHLETE_PROFILE_PRIVATE is not valid JSON: {e}")
    return profile


def build_summary(weather_dates: list[dt.date] | None = None) -> dict:
    """Everything the coach sees, as a plain dict.

    weather_dates: the days to include in the forecast table (the plan week
    for the Sunday job, the remaining days for the mid-week review).
    """
    metrics    = json.loads((DATA_DIR / "metrics.json").read_text())
    daily      = json.loads((DATA_DIR / "daily.json").read_text())
    activities = json.loads((DATA_DIR / "activities.json").read_text())
    status_path = DATA_DIR / "training_status.json"
    ts = json.loads(status_path.read_text()) if status_path.exists() else {}
    today = _today_local()

    days_sorted = sorted(daily.items())
    last7, last14, last60 = days_sorted[-7:], days_sorted[-14:], days_sorted[-60:]
    latest = days_sorted[-1][1] if days_sorted else {}

    # Hours by sport in the current Monday-based week (on Sunday: the week
    # that is just finishing)
    monday = today - dt.timedelta(days=today.weekday())
    week_hours: dict = {}
    for a in activities:
        start = (a.get("start") or "")[:10]
        if start and start >= monday.isoformat():
            sport = a.get("sport", "other")
            week_hours[sport] = round(week_hours.get(sport, 0) + (a.get("duration_s") or 0) / 3600, 1)

    # Compliance for the plan currently on file, once its week is (nearly)
    # over. The Sunday job runs on the plan's last day, so the old check
    # (today >= week_start + 7) never passed and the coach never saw it.
    plan_path = DATA_DIR / "plan.json"
    last_plan = json.loads(plan_path.read_text()) if plan_path.exists() else {}
    compliance_data = None
    if last_plan.get("week_start"):
        plan_start = dt.date.fromisoformat(last_plan["week_start"])
        if plan_start + dt.timedelta(days=6) <= today < plan_start + dt.timedelta(days=14):
            compliance_data = compliance(last_plan, activities, today)

    # Load trend
    series = metrics.get("series") or []
    cur = metrics.get("current") or {}

    def ctl_ago(n):
        return series[-1 - n]["ctl"] if len(series) > n else None
    ctl = cur.get("ctl")
    tsb = cur.get("tsb")
    form_pct = round(tsb / ctl * 100) if ctl and tsb is not None else None

    # HRV and resting HR relative to the athlete's own baseline
    def hrv_vals(rows):
        return [v.get("hrv_last_night") for _, v in rows]

    summary = {
        "today": today.isoformat(),
        "athlete_profile": load_athlete_profile(),
        "load": {
            "ctl": ctl, "atl": cur.get("atl"), "tsb": tsb, "form_pct": form_pct,
            "ctl_7d_ago": ctl_ago(7), "ctl_28d_ago": ctl_ago(28),
        },
        "load_history": metrics.get("weekly") or [],
        "this_week_hours": week_hours,
        "recovery": {
            "sleep_score_7d_avg": _avg([v.get("sleep_score") for _, v in last7]),
            "sleep_hours_7d_avg": _avg([(v.get("sleep_s") or 0) / 3600 for _, v in last7]),
            "hrv_last_night":     latest.get("hrv_last_night"),
            "hrv_7d_avg":         _avg_n(hrv_vals(last7)),
            "hrv_60d_avg":        _avg_n(hrv_vals(last60)),
            "hrv_baseline_low":   latest.get("hrv_baseline_low"),
            "hrv_baseline_high":  latest.get("hrv_baseline_high"),
            "hrv_status":         latest.get("hrv_status"),
            "resting_hr_last":    latest.get("resting_hr"),
            "resting_hr_14d_avg": _avg_n([v.get("resting_hr") for _, v in last14]),
            "resting_hr_trend":   _resting_hr_trend(last14),
        },
        # Computed by scripts/assessment.py from Garmin data; not Garmin's own scores
        "computed_assessment": {
            "acute_load":          ts.get("acute_load"),
            "chronic_load":        ts.get("chronic_load"),
            "acwr":                ts.get("acwr"),
            "acwr_band":           ts.get("acwr_band"),
            "acute_optimal_range": ts.get("acute_optimal_range"),
            "recovery_hours":      ts.get("recovery_hours"),
            "recovery_from":       ts.get("recovery_from"),
            "sleep_score_last":    ts.get("sleep_score_last"),
            "sleep_score_3n_avg":  ts.get("sleep_score_3n_avg"),
            "stress_3d_avg":       ts.get("stress_3d_avg"),
            "vo2max":              ts.get("vo2max_generic") or ts.get("vo2max_cycling"),
            "vo2_change":          ts.get("vo2_change"),
            "vo2_change_days":     ts.get("vo2_change_days"),
            "fitness_trend":       _translate_trend(ts.get("fitness_trend")),
            "load_balance": {
                zone: {"load": ts.get(f"load_{zone}"), "pct": ts.get(f"load_{zone}_pct")}
                for zone in ("aerobic_low", "aerobic_high", "anaerobic")
            },
        },
    }
    if compliance_data:
        summary["last_week_compliance"] = compliance_data
    weather = get_forecast_table(weather_dates or [])
    if weather:
        summary["weather_forecast"] = weather
    return summary


def _range(r) -> str:
    """[low, high] as 'low-high', or 'unknown'."""
    return f"{r[0]}-{r[1]}" if isinstance(r, list) and len(r) == 2 and None not in r else "unknown"


def _v(value, suffix: str = "") -> str:
    """Format a value for the prompt; missing data reads as 'unknown', not 'None'."""
    return "unknown" if value is None or value == "" else f"{value}{suffix}"


def compliance_lines(comp: dict) -> list[str]:
    lines = []
    for d in comp.get("detail", []):
        actual = ", ".join(d["actual"]) or "nothing recorded"
        extra = f", unplanned={', '.join(d['unplanned'])}" if d.get("unplanned") else ""
        lines.append(f"    {d['day']} {d['date']}: planned={d['planned']} ({_v(d.get('planned_intensity'))}) "
                     f"\"{d.get('planned_session') or ''}\", actual={actual}, load={d['load']}, "
                     f"status={d['status']}{extra}")
    return lines


def athlete_profile_xml(p: dict, overrides: list[str] | None) -> list[str]:
    """Profile block shared with the mid-week review."""
    goals = f"{p.get('goal_primary', '')}. Secondary: {p.get('goal_secondary', '')}".strip(". ")
    prefs = list(dict.fromkeys((p.get("preferences") or []) + (p.get("notes") or [])))
    parts = ["<athlete_profile>",
             f"  <goals>{goals}</goals>"]
    if p.get("goal_event"):
        parts.append(f"  <goal_event date='{_v(p.get('goal_event_date'))}'>{p['goal_event']}</goal_event>")
    parts += [
        f"  <experience>{_v(p.get('experience_years'))} years</experience>",
        f"  <equipment>Gym: {_v(p.get('gym_access'))} | Bikes: {', '.join(p.get('bike_types', [])) or 'unknown'} | Pool: {p.get('pool_access', False)}</equipment>",
    ]

    def block(tag, items):
        parts.append(f"  <{tag}>")
        parts.extend(f"    - {x}" for x in items)
        if not items:
            parts.append("    None.")
        parts.append(f"  </{tag}>")
    block("committed_sessions", p.get("committed_sessions") or [])
    if overrides:
        parts.append("  <week_override>")
        parts.append("    This week only. Takes precedence over committed_sessions and constraints where they conflict.")
        parts.extend(f"    - {o}" for o in overrides)
        parts.append("  </week_override>")
    block("constraints", p.get("constraints") or [])
    block("available_slots", p.get("available_slots") or [])
    if prefs:
        block("preferences", prefs)
    parts.append("</athlete_profile>")
    return parts


def training_data_xml(summary: dict) -> list[str]:
    """Load, recovery and computed-assessment blocks shared with the mid-week review."""
    load = summary.get("load", {})
    rec = summary.get("recovery", {})
    ca = summary.get("computed_assessment", {})

    parts = ["  <load scale='Garmin training load (EPOC based), not TSS'>",
             f"    <current ctl='{_v(load.get('ctl'))}' atl='{_v(load.get('atl'))}' tsb='{_v(load.get('tsb'))}' form_pct='{_v(load.get('form_pct'), '%')}' />",
             f"    <fitness_trend ctl_7d_ago='{_v(load.get('ctl_7d_ago'))}' ctl_28d_ago='{_v(load.get('ctl_28d_ago'))}' />",
             "  </load>",
             "  <load_history note='ISO weeks, most recent last; the final week may be incomplete'>"]
    for w in summary.get("load_history", [])[-6:]:
        hrs = ", ".join(f"{k} {v}h" for k, v in sorted(w.get("hours", {}).items()))
        total = round(sum(w.get("hours", {}).values()), 1)
        parts.append(f"    <week id='{w.get('week')}' load='{w.get('load')}' hours='{total}'>{hrs}</week>")
    parts.append("  </load_history>")

    parts.append("  <current_week_so_far>")
    for sport, hrs in (summary.get("this_week_hours") or {}).items():
        parts.append(f"    <sport name='{sport}' hours='{hrs}' />")
    parts.append("  </current_week_so_far>")

    baseline = (f"{rec['hrv_baseline_low']}-{rec['hrv_baseline_high']} ms (Garmin)"
                if rec.get("hrv_baseline_low") and rec.get("hrv_baseline_high")
                else f"~{_v(rec.get('hrv_60d_avg'), ' ms')} (60-day average)")
    parts += [
        "  <recovery>",
        f"    <hrv last_night='{_v(rec.get('hrv_last_night'), ' ms')}' avg_7d='{_v(rec.get('hrv_7d_avg'), ' ms')}' baseline='{baseline}' status='{_v(rec.get('hrv_status'))}' />",
        f"    <resting_hr last='{_v(rec.get('resting_hr_last'), ' bpm')}' avg_14d='{_v(rec.get('resting_hr_14d_avg'), ' bpm')}' trend='{_v(rec.get('resting_hr_trend'))}' />",
        f"    <sleep score_7d_avg='{_v(rec.get('sleep_score_7d_avg'))}' hours_7d_avg='{_v(rec.get('sleep_hours_7d_avg'))}' />",
        "  </recovery>",
        "  <computed_assessment note='worked out from Garmin activity and wellness data; not Garmin scores'>",
        f"    <acute_load acute='{_v(ca.get('acute_load'))}' chronic='{_v(ca.get('chronic_load'))}' acwr='{_v(ca.get('acwr'))}' band='{_v(ca.get('acwr_band'))}' acute_optimal_range='{_range(ca.get('acute_optimal_range'))}' />",
        f"    <recovery remaining_hours='{_v(ca.get('recovery_hours'))}' from_activity='{_v(ca.get('recovery_from'))}' source='Garmin recovery time from the activity file' />",
        f"    <sleep_and_stress sleep_score_last='{_v(ca.get('sleep_score_last'))}' sleep_score_3n_avg='{_v(ca.get('sleep_score_3n_avg'))}' stress_3d_avg='{_v(ca.get('stress_3d_avg'))}' />",
        f"    <vo2max value='{_v(ca.get('vo2max'))}' change='{_v(ca.get('vo2_change'))}' over_days='{_v(ca.get('vo2_change_days'))}' trend='{_v(ca.get('fitness_trend'))}' />",
        "    <load_balance period='last 28 days' note='no target ranges available'>",
    ]
    for zone, d in (ca.get("load_balance") or {}).items():
        parts.append(f"      <{zone} load='{_v(d.get('load'))}' pct='{_v(d.get('pct'), '%')}' />")
    parts += ["    </load_balance>", "  </computed_assessment>"]
    return parts


def build_user_message(summary: dict, week_start: str,
                       overrides: list[str] | None = None) -> str:
    """Build a structured XML user message for the LLM."""
    p = summary.get("athlete_profile", {})
    comp = summary.get("last_week_compliance")
    weather = summary.get("weather_forecast", "")
    week_end = (dt.date.fromisoformat(week_start) + dt.timedelta(days=6)).isoformat()

    parts = [f"<task>Today is {summary.get('today')}. Plan the week Monday {week_start} to Sunday {week_end}.</task>", ""]
    parts += athlete_profile_xml(p, overrides)
    parts += ["", "<training_data>"]
    parts += training_data_xml(summary)
    if comp:
        parts.append(f"  <last_week_compliance week_start='{comp['detail'][0]['date']}' matched='{comp.get('sessions_matched', '')}'>")
        parts += compliance_lines(comp)
        parts.append("  </last_week_compliance>")
    parts.append("</training_data>")
    parts.append("")
    if weather:
        parts += ["<weather_forecast>", weather, "</weather_forecast>"]
    else:
        parts.append("<weather_forecast>unavailable</weather_forecast>")
    return "\n".join(parts)


def next_monday() -> dt.date:
    """Monday of the week being planned.

    The job is scheduled for Sunday evening, but GitHub cron can start runs
    hours late. If it slips past midnight into Monday, plan the week that
    is starting today rather than the one after it.
    """
    today = _today_local()
    if today.weekday() == 0:
        return today
    return today + dt.timedelta(days=7 - today.weekday())


VALID_SPORTS = set(SPORTS)
VALID_INTENSITY = {"easy", "moderate", "hard"}


def validate_plan(plan: dict, week_start: str) -> dict:
    """Check the plan's shape before it overwrites the live one.

    Structured outputs guarantee the schema, but not that there are exactly
    seven days. Raises ValueError on anything the dashboard can't render, so
    a bad response fails the workflow loudly and the previous plan stays up.
    """
    days = plan.get("days")
    if not isinstance(days, list) or len(days) != 7:
        raise ValueError(f"Plan must have exactly 7 days, got {len(days) if isinstance(days, list) else days!r}")
    for i, d in enumerate(days):
        if not isinstance(d, dict) or not d.get("session"):
            raise ValueError(f"Day {i} is missing a session: {d!r}")
        if d.get("sport") not in VALID_SPORTS:
            raise ValueError(f"Day {i} has unknown sport {d.get('sport')!r}")
        if d.get("intensity") not in VALID_INTENSITY:
            d["intensity"] = "easy"
        d["day"] = DAY_NAMES[i]
        try:
            d["duration_min"] = int(d.get("duration_min") or 0)
        except (TypeError, ValueError):
            d["duration_min"] = 0
        d["details"] = str(d.get("details") or "")
        d["fallback"] = str(d.get("fallback") or "")
    if plan.get("week_start") != week_start:
        print(f"Model returned week_start {plan.get('week_start')!r}, correcting to {week_start}")
        plan["week_start"] = week_start
    return plan


def print_decision_log(plan: dict) -> None:
    """Show the coach's reasoning summary in the Actions log; not published."""
    log = plan.pop("decision_log", "")
    if log:
        print("--- Coach decisions ---")
        print(log)
        print("--- End decisions ---")


def main():
    import sys
    debug = "--debug" in sys.argv
    week_start_d = next_monday()
    week_start = week_start_d.isoformat()
    summary = build_summary([week_start_d + dt.timedelta(days=i) for i in range(7)])
    overrides = load_week_override(week_start)
    user_msg = build_user_message(summary, week_start, overrides)

    if debug:
        # Inspect the prompt without spending tokens or overwriting plan.json
        print("=" * 60 + "\nUSER MESSAGE\n" + "=" * 60)
        print(user_msg)
        print(f"\nModel: {MODEL}")
        print(f"Approx system tokens: {len(SYSTEM) // 4}")
        print(f"Approx user tokens:   {len(user_msg) // 4}")
        return

    plan = validate_plan(call_coach(SYSTEM, user_msg), week_start)
    print_decision_log(plan)
    plan["generated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    (DATA_DIR / "plan.json").write_text(json.dumps(plan, indent=1))
    print(f"Plan written for week starting {plan.get('week_start')}")

    # Snapshot of the state the plan was written against, for the mid-week review
    cur = summary.get("load", {})
    rec = summary.get("recovery", {})
    ca = summary.get("computed_assessment", {})
    snapshot = {
        "tsb": cur.get("tsb"),
        "ctl": cur.get("ctl"),
        "atl": cur.get("atl"),
        "acwr": ca.get("acwr"),
        "acwr_band": ca.get("acwr_band"),
        "hrv_status": rec.get("hrv_status"),
        "resting_hr_14d_avg": rec.get("resting_hr_14d_avg"),
        "override": overrides,
        "generated_at": plan["generated_at"],
    }
    (DATA_DIR / "plan_snapshot.json").write_text(json.dumps(snapshot, indent=1))
    print(f"Coach says: {plan.get('coach_says')}")

    if os.environ.get("DISCORD_WEBHOOK_URL"):
        from notify_discord import send_plan
        send_plan(plan)


if __name__ == "__main__":
    main()
