#!/usr/bin/env python3
"""
metrics.py — derived athlete metrics computed at READ TIME from raw data.json.

Design (per METRICS_LAYER_SPEC.md):
  - data.json stays RAW. This module NEVER writes it (snapshot principle).
  - Pure read -> compute -> emit. Feeds the 08:30 briefing (text) and, later,
    a static dashboard (via --json).
  - stdlib only, matching the sync_garmin.py pipeline (no numpy/pandas).

P1 metrics implemented here:
  1. Banister CTL / ATL / Form   (load = Edwards summated-HR-zone TRIMP)
  2. Aerobic decoupling (Pa:HR)  per run, half-vs-half
  3. Efficiency-factor trend     (speed/HR on auto-detected easy runs)
  4. Rolling RHR / HRV baseline + SD band with N-day persistence flag

Usage:
  python3 metrics.py                 # human-readable report
  python3 metrics.py --brief         # signal-not-noise: only fired flags
  python3 metrics.py --json          # machine dict for the dashboard
  python3 metrics.py --data <path>   # override data.json location
"""
from __future__ import annotations
import argparse
import json
import math
import os
import statistics
from datetime import date, timedelta
from pathlib import Path

# Data location resolves from config so the engine is host-agnostic:
#   GARMIN_DATA (explicit file) → GARMIN_OUT_DIR/data.json → ./garmin/data.json.
if os.environ.get("GARMIN_DATA"):
    DEFAULT_DATA = Path(os.environ["GARMIN_DATA"])
elif os.environ.get("GARMIN_OUT_DIR"):
    DEFAULT_DATA = Path(os.environ["GARMIN_OUT_DIR"]) / "data.json"
else:
    DEFAULT_DATA = Path(__file__).resolve().parent / "garmin" / "data.json"

# Manual intent labels live beside data.json and are NEVER written by the
# pipeline (re-sync-proof). See intents.json._schema.
EASY_INTENTS = {"easy", "recovery"}
# Aerobic efforts where high decoupling is a genuine fault. On tempo/threshold/
# intervals/race, HR drift is expected by design, so decoupling is not graded.
AEROBIC_INTENTS = EASY_INTENTS | {"long"}

# Optional race anchor. Set RACE_DATE=YYYY-MM-DD (and optional RACE_NAME) via env
# or --race-date/--race-name to get a countdown header; unset → no countdown.
RACE_NAME = os.environ.get("RACE_NAME", "Race")
_race_env = os.environ.get("RACE_DATE")
RACE_DATE = date.fromisoformat(_race_env) if _race_env else None

# --- Load model -------------------------------------------------------------
# Edwards summated-HR-zone TRIMP: load = sum( minutes_in_zone_i * i ).
# Uses exactly what we store (hr_zones seconds); no running power needed.
ZONE_WEIGHTS = {1: 1.0, 2: 2.0, 3: 3.0, 4: 4.0, 5: 5.0}

CTL_TAU = 42  # chronic (fitness) time constant, days
ATL_TAU = 7   # acute (fatigue) time constant, days


# --------------------------------------------------------------------------- #
# Loading                                                                       #
# --------------------------------------------------------------------------- #
def load_data(path: Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def load_intents(data_path: Path) -> dict:
    """Read intents.json beside data.json. Returns {} if absent (graceful)."""
    p = data_path.parent / "intents.json"
    if not p.exists():
        return {}
    with open(p, encoding="utf-8") as fh:
        raw = json.load(fh)
    return {k: v for k, v in raw.items() if not k.startswith("_")}


def _d(s: str) -> str:
    """First 10 chars -> ISO date string."""
    return str(s or "")[:10]


# --------------------------------------------------------------------------- #
# 1. Banister CTL / ATL / Form                                                  #
# --------------------------------------------------------------------------- #
def activity_load(act: dict):
    """Edwards TRIMP for one activity, or None if no HR-zone data."""
    hz = act.get("hr_zones") or []
    if not hz:
        return None
    load = 0.0
    for z in hz:
        w = ZONE_WEIGHTS.get(z.get("zone"))
        if w:
            load += (z.get("secs") or 0) / 60.0 * w
    return round(load, 1)


def daily_loads(data: dict) -> dict:
    """date -> summed Edwards TRIMP across that day's activities."""
    loads: dict[str, float] = {}
    for act in data.get("activities", {}).values():
        if not isinstance(act, dict):
            continue
        d = _d(act.get("start_local"))
        L = activity_load(act)
        if not d or L is None:
            continue
        loads[d] = loads.get(d, 0.0) + L
    return loads


def banister(loads: dict, end: date | None = None) -> dict:
    """
    EWMA CTL/ATL over the continuous calendar range of the load series.
    Non-training days contribute load 0. The curve is decayed forward to `end`
    (default today) so the latest Form reflects CURRENT fatigue, not the fatigue
    on the last training day. Seeded at 0 -> the first ~CTL_TAU days ramp
    artificially; caller captions CTL as reliable only past ~42 days.
    """
    if not loads:
        return {}
    days = sorted(date.fromisoformat(k) for k in loads)
    d0 = days[0]
    d1 = max(days[-1], end or date.today())
    kc = 1 - math.exp(-1 / CTL_TAU)
    ka = 1 - math.exp(-1 / ATL_TAU)
    ctl = atl = 0.0
    out: dict[str, dict] = {}
    cur = d0
    while cur <= d1:
        L = loads.get(cur.isoformat(), 0.0)
        ctl += (L - ctl) * kc
        atl += (L - atl) * ka
        out[cur.isoformat()] = {
            "load": round(L, 1),
            "ctl": round(ctl, 1),
            "atl": round(atl, 1),
            "form": round(ctl - atl, 1),
        }
        cur += timedelta(days=1)
    return out


# --------------------------------------------------------------------------- #
# 2. Aerobic decoupling (Pa:HR), half vs half                                   #
# --------------------------------------------------------------------------- #
def decoupling(act: dict):
    """
    Split the effort in half by cumulative time; EF = avg_speed / avg_HR per
    half; decoupling% = (EF1 - EF2) / EF1 * 100.
    Trustworthiness gate: refuse rather than estimate if any split lacks HR.
    Returns dict, or {"skip": reason}, or None if not applicable.
    """
    sp = act.get("splits") or []
    if len(sp) < 2:
        # e.g. 20814897514 (2025-10-27): hr_zones present but splits[] empty in
        # the raw backfill. Explicit skip so a dashboard renders "n/a", never 0.
        return {"skip": "insufficient splits"}
    if any(not s.get("avg_hr") for s in sp):
        return {"skip": "missing split HR"}
    usable = [s for s in sp if s.get("duration_s") and s.get("distance_m")]
    if len(usable) < 2:
        return None

    total_t = sum(s["duration_s"] for s in usable)
    half = total_t / 2.0
    first, second, cum = [], [], 0.0
    for s in usable:
        mid = cum + s["duration_s"] / 2.0
        (first if mid <= half else second).append(s)
        cum += s["duration_s"]
    if not first or not second:
        return None

    def ef(group):
        dist = sum(s["distance_m"] for s in group)
        dur = sum(s["duration_s"] for s in group)
        hr = sum(s["avg_hr"] * s["duration_s"] for s in group) / dur
        return (dist / dur) / hr  # (m/s) per bpm

    ef1, ef2 = ef(first), ef(second)
    if ef1 == 0:
        return None
    dec = (ef1 - ef2) / ef1 * 100.0
    return {
        "decoupling_pct": round(dec, 1),
        "ef_first": round(ef1, 5),
        "ef_second": round(ef2, 5),
        "n_splits": len(usable),
    }


def decoupling_band(pct: float) -> str:
    # A large negative decoupling means EF *rose* sharply in the second half —
    # the two halves are not comparable (typically first-half climb / second-half
    # descent on trail), so the metric is invalid there, not evidence of fitness.
    if pct < -10:
        return "anomalous"
    if pct < 5:
        return "strong"
    if pct <= 8:
        return "fade"
    return "too-hard"


# --------------------------------------------------------------------------- #
# 3. Efficiency-factor trend on easy runs                                       #
# --------------------------------------------------------------------------- #
def easy_fraction(act: dict):
    """Fraction of HR-zone time in Z1+Z2 (proxy for 'easy' until manual intent labels exist)."""
    hz = act.get("hr_zones") or []
    tot = sum(z.get("secs", 0) for z in hz)
    if not tot:
        return None
    below = sum(z.get("secs", 0) for z in hz if z.get("zone") in (1, 2))
    return below / tot


def efficiency_factor(act: dict):
    dist, dur, hr = act.get("distance_m"), act.get("duration_s"), act.get("avg_hr")
    if not (dist and dur and hr):
        return None
    return (dist / dur) / hr


def ef_trend(data: dict, intents=None, easy_thresh=0.70,
             recent_days=14, prior_days=14):
    """
    EF (speed/HR) on EASY runs. Easy is selected by manual INTENT label
    (intents.json) when available — the correct signal, because on hilly
    terrain a genuinely-easy run still logs Z3 time, so zone-time can't select
    easy runs. Falls back to the zone proxy (>= easy_thresh in Z1+Z2) only when
    no intent labels exist at all. Compares mean EF of the last `recent_days`
    to the `prior_days` before, so rising EF = base building.
    """
    intents = intents or {}
    use_intent = bool(intents)
    runs = []
    runs_seen = 0
    for aid, act in data.get("activities", {}).items():
        if not isinstance(act, dict) or "run" not in str(act.get("type", "")):
            continue
        runs_seen += 1
        ef = efficiency_factor(act)
        if ef is None:
            continue
        if use_intent:
            it = (intents.get(str(aid)) or {}).get("intent")
            if it not in EASY_INTENTS:
                continue
        else:
            ez = easy_fraction(act)
            if ez is None or ez < easy_thresh:
                continue
        runs.append({"date": _d(act.get("start_local")), "ef": ef,
                     "name": act.get("name"),
                     "easy_frac": round(easy_fraction(act) or 0, 2)})
    runs.sort(key=lambda r: r["date"])
    empty = {"runs": [], "recent_mean": None, "recent_n": 0,
             "prior_mean": None, "prior_n": 0, "delta_pct": None,
             "runs_seen": runs_seen, "easy_thresh": easy_thresh,
             "selector": "intent" if use_intent else "zone-proxy",
             "span": None}
    if not runs:
        return empty

    # Whole-block trend: split the easy-run series in half by count (chronological)
    # and compare mean EF. More robust than fixed calendar windows when easy runs
    # cluster, and it answers the useful question — "more efficient now than at the
    # start of the block?". Needs >= 4 easy runs.
    rm = pm = delta = None
    if len(runs) >= 4:
        mid = len(runs) // 2
        older = [r["ef"] for r in runs[:mid]]
        newer = [r["ef"] for r in runs[mid:]]
        pm = statistics.mean(older)
        rm = statistics.mean(newer)
        delta = (rm - pm) / pm * 100.0
    return {
        "runs": runs,
        "recent_mean": rm, "recent_n": len(runs) - len(runs) // 2,
        "prior_mean": pm, "prior_n": len(runs) // 2,
        "delta_pct": round(delta, 1) if delta is not None else None,
        "runs_seen": runs_seen, "easy_thresh": easy_thresh,
        "selector": "intent" if use_intent else "zone-proxy",
        "span": (runs[0]["date"], runs[-1]["date"]),
    }


# --------------------------------------------------------------------------- #
# 4. Rolling RHR / HRV baseline + SD band                                       #
# --------------------------------------------------------------------------- #
def baseline_flag(data: dict, field: str, direction: str,
                  window=28, k=1.0, persist=3):
    """
    Rolling mean +/- k*SD over the trailing `window` CALENDAR days (excluding
    the day itself). direction='high_bad' (RHR) breaches above mean+k*SD;
    'low_bad' (HRV) breaches below mean-k*SD. Flag fires when the most-recent
    readings breach on >= `persist` CONSECUTIVE calendar days — a coverage gap
    (a missed night) breaks the streak, so a flag never spans a hole.
    """
    w = data.get("wellness", {})
    vals = [(d, w[d].get(field)) for d in sorted(w) if w[d].get(field) is not None]
    if len(vals) < 8:
        return None

    marks = []  # (date, value, mean, sd, z, breached)
    for i, (d, v) in enumerate(vals):
        cutoff = date.fromisoformat(d) - timedelta(days=window)
        prior = [x for pd, x in vals[:i] if date.fromisoformat(pd) >= cutoff]
        if len(prior) < 7:
            marks.append((d, v, None, None, None, False))
            continue
        m = statistics.mean(prior)
        sd = statistics.pstdev(prior) or 0.0
        z = (v - m) / sd if sd else 0.0
        br = (v > m + k * sd) if direction == "high_bad" else (v < m - k * sd)
        marks.append((d, v, m, sd, z, br))

    # Consecutive calendar days breaching, walking back from the latest reading.
    streak = 0
    prev_date = None
    for mk in reversed(marks):
        cur_date = date.fromisoformat(mk[0])
        if not mk[5]:
            break
        if prev_date is not None and (prev_date - cur_date).days != 1:
            break  # gap in coverage -> not consecutive days
        streak += 1
        prev_date = cur_date

    d, v, m, sd, z, br = marks[-1]
    return {
        "field": field,
        "direction": direction,
        "latest_date": d,
        "value": v,
        "baseline": round(m, 1) if m is not None else None,
        "sd": round(sd, 2) if sd is not None else None,
        "z": round(z, 2) if z is not None else None,
        "breached": br,
        "persist_days": streak,
        "flag": streak >= persist,
    }


# --------------------------------------------------------------------------- #
# Assembly                                                                       #
# --------------------------------------------------------------------------- #
def compute(data: dict, intents=None) -> dict:
    intents = intents or {}
    loads = daily_loads(data)
    ban = banister(loads)
    latest_ban = ban[max(ban)] if ban else None
    ban_days = len(ban)

    # per-run decoupling (runs only), most-recent first
    decs = []
    for aid, act in data.get("activities", {}).items():
        if not isinstance(act, dict) or "run" not in str(act.get("type", "")):
            continue
        r = decoupling(act)
        if not r or "skip" in r:
            continue
        decs.append({
            "date": _d(act.get("start_local")),
            "name": act.get("name"),
            "intent": (intents.get(str(aid)) or {}).get("intent"),
            "pct": r["decoupling_pct"],
            "band": decoupling_band(r["decoupling_pct"]),
            "n_splits": r["n_splits"],
        })
    decs.sort(key=lambda x: x["date"], reverse=True)

    return {
        "banister": {
            "latest": latest_ban,
            "history_days": ban_days,
            "ctl_reliable": ban_days >= CTL_TAU,
            "series": ban,
        },
        "decoupling": decs,
        "ef_trend": ef_trend(data, intents),
        "baselines": {
            "rhr": baseline_flag(data, "resting_hr", "high_bad"),
            "hrv": baseline_flag(data, "hrv_last_night", "low_bad"),
        },
        "days_to_race": ((RACE_DATE - date.today()).days if RACE_DATE else None),
        "last_sync": data.get("last_sync"),
    }


# --------------------------------------------------------------------------- #
# Rendering                                                                      #
# --------------------------------------------------------------------------- #
def _fmt_pace(ef):
    """EF (m/s per bpm) is not a pace; show raw for now."""
    return f"{ef:.5f}" if ef is not None else "n/a"


def render(m: dict, brief: bool = False) -> str:
    lines = []
    flags = []

    # Snapshot staleness: Form is decayed forward to today, so if data.json has
    # not synced recently, unobserved days count as rest and Form drifts falsely
    # positive. Surface it (spec §2: state snapshot semantics openly).
    stale_days = None
    ls = m.get("last_sync")
    if ls:
        try:
            stale_days = (date.today() - date.fromisoformat(str(ls)[:10])).days
        except ValueError:
            stale_days = None

    b = m["banister"]["latest"]
    rel = m["banister"]["ctl_reliable"]
    if b:
        cap = "" if rel else "  (CTL still ramping — <42d history)"
        if stale_days and stale_days > 1:
            cap += f"  [data {stale_days}d stale — Form decayed to today, not measured]"
        if not brief:
            lines.append(
                f"Load  CTL {b['ctl']}  ATL {b['atl']}  Form {b['form']}{cap}")
        if b["form"] <= -25:
            flags.append(f"⚠ Form {b['form']} — deep fatigue (CTL {b['ctl']} / ATL {b['atl']}).")
    if stale_days and stale_days > 1:
        flags.append(
            f"⚠ data {stale_days}d stale — Form/ATL unreliable "
            f"(missed days read as rest until the sync catches up).")

    for key, base in m["baselines"].items():
        if not base:
            continue
        name = "RHR" if key == "rhr" else "HRV"
        if not brief:
            arrow = "↑" if base["direction"] == "high_bad" else "↓"
            lines.append(
                f"{name:3}  {base['value']}  (base {base['baseline']} ±{base['sd']}, "
                f"z {base['z']}{arrow if base['breached'] else ''})")
        if base["flag"]:
            worse = "high" if base["direction"] == "high_bad" else "low"
            flags.append(
                f"⚠ {name} {worse} for {base['persist_days']}d "
                f"(now {base['value']} vs base {base['baseline']} ±{base['sd']}).")

    ef = m["ef_trend"]
    if not brief:
        if ef["recent_mean"] and ef["prior_mean"]:
            dp = ef["delta_pct"]
            trend = f"{dp:+.1f}%" if dp is not None else "n/a"
            s0, s1 = ef.get("span", ("", ""))
            lines.append(
                f"EF    easy-run efficiency {trend} over the block ({s0}–{s1}): "
                f"newer half {ef['recent_mean']:.5f} vs older {ef['prior_mean']:.5f}, "
                f"n={ef['prior_n']}+{ef['recent_n']}. "
                f"[terrain-confounded: mixes road+trail; GAP pending]")
        elif ef["runs"]:
            first, last = ef["runs"][0]["date"], ef["runs"][-1]["date"]
            allmean = sum(r["ef"] for r in ef["runs"]) / len(ef["runs"])
            lines.append(
                f"EF    baseline {allmean:.5f} over {len(ef['runs'])} easy runs "
                f"({first}–{last}) — trend pending: need easy runs spread over more time.")
        elif not ef["runs"]:
            if ef.get("selector") == "intent":
                lines.append(
                    f"EF    no easy runs labelled yet in intents.json "
                    f"({ef.get('runs_seen', 0)} runs seen) — label some 'easy' to compute.")
            else:
                thr = int(ef.get("easy_thresh", 0.70) * 100)
                lines.append(
                    f"EF    no easy runs detected — 0/{ef.get('runs_seen', 0)} runs reach "
                    f"{thr}% Z1+Z2 (HR runs hot). Add intents.json labels to compute.")

    if not brief and m["decoupling"]:
        recent = m["decoupling"][:3]
        lines.append("Decoupling (recent runs):")
        for d in recent:
            lines.append(f"  {d['date']}  {d['pct']:+.1f}%  {d['band']:8}  {d['name']}")

    # Flag the latest run's decoupling only when the effort was AEROBIC by intent
    # (easy/recovery/long) — on tempo/threshold/intervals/race, HR drift is by
    # design, so >8% is expected, not a fault. Unlabelled runs still flag.
    for d in m["decoupling"][:1]:
        it = d.get("intent")
        if d["band"] == "too-hard" and (it in AEROBIC_INTENTS or it is None):
            why = ("ran too hard for an easy run" if (it in EASY_INTENTS or it is None)
                   else "faded on a long run (durability/fuel)")
            flags.append(f"⚠ {d['date']} decoupling {d['pct']}% (>8%) — {why}.")

    header = (f"{RACE_NAME} in {m['days_to_race']}d"
              if m.get("days_to_race") is not None else "Training summary")
    if brief:
        if not flags:
            return ""  # signal-not-noise: silent when nothing fires
        return header + "\n" + "\n".join(flags)

    out = [header, ""] + lines
    if flags:
        out += ["", "FLAGS:"] + flags
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description="Derived athlete metrics (read-only).")
    ap.add_argument("--data", type=Path, default=DEFAULT_DATA)
    ap.add_argument("--json", action="store_true", help="emit machine JSON")
    ap.add_argument("--brief", action="store_true",
                    help="signal-not-noise: print only fired flags (empty if none)")
    ap.add_argument("--race-date", help="race anchor YYYY-MM-DD (overrides RACE_DATE env)")
    ap.add_argument("--race-name", help="race label for the header (overrides RACE_NAME env)")
    args = ap.parse_args()

    global RACE_DATE, RACE_NAME
    if args.race_date:
        RACE_DATE = date.fromisoformat(args.race_date)
    if args.race_name:
        RACE_NAME = args.race_name

    data = load_data(args.data)
    intents = load_intents(args.data)
    m = compute(data, intents)
    if args.json:
        # drop the full daily series from stdout unless asked — keep it in the object
        print(json.dumps(m, ensure_ascii=False, indent=2))
    else:
        print(render(m, brief=args.brief))


if __name__ == "__main__":
    main()
