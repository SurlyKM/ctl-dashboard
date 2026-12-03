// Shared utilities used by both dashboard.js and plan.js
const $ = (id) => document.getElementById(id);

// Everything rendered via innerHTML that originates in data files (LLM plan
// text, Garmin strings) goes through esc() so a stray "<" or "&" can't break
// the layout or inject markup.
function esc(v) {
  return String(v == null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

const SPORT_LABELS = {
  cycling: "Cycling", mtb: "MTB", swim: "Swim", gym: "Gym",
  walk_hike: "Walk/hike", yoga: "Yoga", rest: "Rest", other: "Other",
};

const INTENSITY_PILL = {
  easy:     ["Easy",     "var(--fitness-bg)", "var(--fitness)"],
  moderate: ["Moderate", "var(--warn-bg)",    "var(--fatigue)"],
  hard:     ["Hard",     "var(--danger-bg)",  "var(--danger)"],
};

// "no-cache" revalidates with the ETag GitHub Pages sends, so an unchanged
// 120 KB activities file costs a 304 instead of a full download on mobile.
async function load(name) {
  const r = await fetch("data/" + name + ".json", { cache: "no-cache" });
  if (!r.ok) throw new Error(name + ".json " + r.status);
  return r.json();
}

// Sync runs several times a day. Past this, something is probably broken
// (expired API key, failed workflow) and the page should say so.
const STALE_HOURS = 12;

function renderSynced(meta) {
  const el = $("synced");
  if (!el || !meta?.synced_at) return;
  const t = new Date(meta.synced_at);
  const mins = Math.max(0, Math.round((Date.now() - t) / 60000));
  let txt;
  if (mins < 1) txt = "synced just now";
  else if (mins < 90) txt = "synced " + mins + " min ago";
  else if (mins < 48 * 60) txt = "synced " + Math.round(mins / 60) + " h ago";
  else txt = "synced " + Math.round(mins / 1440) + " days ago";
  el.textContent = txt;
  el.title = t.toLocaleString();
  el.classList.toggle("stale", mins > STALE_HOURS * 60);
}

// Mobile browsers (Chrome on iOS especially) keep tabs alive for days and
// restore them from memory without reloading. Re-run the page's render when
// it comes back to the foreground after a while so numbers aren't stale.
function refreshOnReturn(render, minAgeMs) {
  let last = Date.now();
  const maybe = () => {
    if (document.visibilityState !== "visible") return;
    if (Date.now() - last < (minAgeMs || 5 * 60000)) return;
    last = Date.now();
    render();
  };
  document.addEventListener("visibilitychange", maybe);
  window.addEventListener("pageshow", e => { if (e.persisted) maybe(); });
}

function showError(msg) {
  const host = document.querySelector("main") || document.body;
  let el = $("load-error");
  if (!el) {
    el = document.createElement("p");
    el.id = "load-error";
    el.className = "load-error";
    host.prepend(el);
  }
  el.textContent = msg;
}

function clearError() {
  const el = $("load-error");
  if (el) el.remove();
}

function tsbZone(tsb) {
  if (tsb < -25) return ["Overreached", "var(--danger-bg)",  "var(--danger)"];
  if (tsb < -10) return ["Fatigued",    "var(--warn-bg)",    "var(--fatigue)"];
  if (tsb <   5) return ["Neutral",     "var(--line)",       "var(--ink2)"];
  if (tsb <  20) return ["Fresh",       "var(--fitness-bg)", "var(--fitness)"];
  return                ["Detraining",  "var(--line)",       "var(--muted)"];
}

// Readiness inputs and load, computed by scripts/assessment.py from Garmin
// data. Garmin's own readiness score and training status aren't available
// from any official API, so the panel shows the inputs, not a score.
const HRV_COLORS = {
  BALANCED:   "var(--fitness)",
  UNBALANCED: "var(--fatigue)",
  LOW:        "var(--danger)",
  POOR:       "var(--danger)",
};
const ACWR_COLORS = {
  low:         "var(--fatigue)",
  optimal:     "var(--fitness)",
  high:        "var(--fatigue)",
  "very high": "var(--danger)",
};

function _kvRow(label, value, color) {
  return '<tr><td>' + label + '</td><td' + (color ? ' style="color:' + color + '"' : "") + '>' +
    (value == null || value === "" ? "–" : value) + '</td></tr>';
}

function renderGarminStatus(ts) {
  const el = $("garmin-status");
  if (!el) return;
  if (!ts || !Object.keys(ts).length) {
    el.innerHTML = '<span class="muted">No readiness data synced yet</span>';
    return;
  }
  const hrv = ts.hrv_status ? String(ts.hrv_status).toUpperCase() : null;
  const rec = ts.recovery_hours;
  const range = Array.isArray(ts.acute_optimal_range) ? ts.acute_optimal_range : null;
  const trendMap = {
    1: ["declining", "var(--danger)"],
    2: ["stable",    "var(--fatigue)"],
    3: ["improving", "var(--fitness)"],
  };
  const [trendLabel, trendColor] = trendMap[ts.fitness_trend] || [null, null];
  const vo2Change = ts.vo2_change != null
    ? (ts.vo2_change > 0 ? "+" : "") + ts.vo2_change + " over " + ts.vo2_change_days + " d" : null;

  el.innerHTML =
    '<table class="garmin-kv">' +
      _kvRow("Recovery remaining", rec != null ? esc(rec) + " h" : null,
             rec == null ? null : rec > 24 ? "var(--fatigue)" : "var(--fitness)") +
      _kvRow("HRV status", hrv ? esc(hrv.toLowerCase()) : null, HRV_COLORS[hrv]) +
      _kvRow("Sleep score last night", esc(ts.sleep_score_last ?? "")) +
      _kvRow("Sleep score 3-night avg", esc(ts.sleep_score_3n_avg ?? "")) +
      _kvRow("Stress 3-day avg", esc(ts.stress_3d_avg ?? "")) +
    '</table>' +
    '<table class="garmin-kv garmin-kv-sep">' +
      _kvRow("Load ratio (ACWR)", ts.acwr != null
               ? esc(ts.acwr.toFixed(2)) + (ts.acwr_band ? " · " + esc(ts.acwr_band) : "") : null,
             ACWR_COLORS[ts.acwr_band]) +
      _kvRow("Acute load", ts.acute_load != null
               ? esc(ts.acute_load) + (range ? ' <span class="muted">(optimal ' + esc(range[0]) + "–" + esc(range[1]) + ")</span>" : "")
               : null) +
      _kvRow("Chronic load", esc(ts.chronic_load ?? "")) +
      _kvRow("VO2 max trend", trendLabel ? esc(trendLabel) + (vo2Change ? ' <span class="muted">(' + esc(vo2Change) + ")</span>" : "") : null,
             trendColor) +
    '</table>' +
    '<div class="readiness-feedback">Computed from Garmin data. Recovery time is Garmin\'s, from the latest activity.</div>';
}

// 28-day split of Garmin training load. No target ranges: Garmin's aren't
// available, and made-up ones would look more certain than they are.
function renderLoadBalance(ts) {
  const el = $("load-balance");
  if (!el) return;
  const bands = [
    { name: "Aerobic low",  sub: "zone 1-2",          load: ts?.load_aerobic_low,  pct: ts?.load_aerobic_low_pct },
    { name: "Aerobic high", sub: "tempo / threshold", load: ts?.load_aerobic_high, pct: ts?.load_aerobic_high_pct },
    { name: "Anaerobic",    sub: "hard efforts",      load: ts?.load_anaerobic,    pct: ts?.load_anaerobic_pct },
  ].filter(b => b.load != null && b.pct != null);

  if (!bands.length) {
    el.innerHTML = '<span class="muted">No load balance data yet</span>';
    return;
  }
  el.innerHTML = bands.map(b =>
    '<div class="balance-row">' +
      '<div class="balance-head">' +
        '<span class="balance-name">' + b.name + ' <span class="balance-sub">(' + b.sub + ')</span></span>' +
        '<span class="balance-nums">' + esc(b.load) + " · " + esc(b.pct) + "%</span>" +
      "</div>" +
      '<div class="bar-track"><div class="bar-fill bal-ok" style="width:' + Math.max(0, Math.min(100, b.pct)) + '%"></div></div>' +
    "</div>"
  ).join("") +
  '<div class="balance-hint">Last 28 days, ' + esc(ts.load_balance_activities ?? 0) + " activities. No target ranges.</div>";
}

// Local-date helpers shared by both pages
function isoLocal(d) {
  return d.getFullYear() + "-" +
    String(d.getMonth() + 1).padStart(2, "0") + "-" +
    String(d.getDate()).padStart(2, "0");
}

function mondayOf(d) {
  const m = new Date(d);
  m.setHours(0, 0, 0, 0);
  m.setDate(m.getDate() - ((m.getDay() + 6) % 7));
  return m;
}

// Plan is "current" when its week_start is this week's Monday
function planIsCurrent(plan) {
  return !!plan?.week_start && plan.week_start === isoLocal(mondayOf(new Date()));
}
